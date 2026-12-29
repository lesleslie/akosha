"""Warm store: DuckDB on-disk for historical data."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid7

import duckdb
from oneiric.core.ids import is_uuid7

from akosha.processing.embedding_dim import (
    EmbeddingSpace,
    resolve_embedding_dim,
    resolve_embedding_space,
    validate_record_embedding_space,
    validate_stored_embedding_space,
)

if TYPE_CHECKING:
    from pathlib import Path

    from akosha.models import WarmRecord

logger = logging.getLogger(__name__)

# Slug-shaped conversation_ids (e.g. ``system:foo``, ``project:bar``) keep
# their existing shape and do not get a parallel ``uuid7_id`` value.
# The pattern matches the plan: ``^[a-z]+:[a-zA-Z0-9._-]+$``.
_SLUG_SHAPE = re.compile(r"^[a-z]+:[a-zA-Z0-9._-]+$")

# DuckDB reports fixed-size array columns as e.g. ``BIGINT[1024]``.
_EMBEDDING_WIDTH_PATTERN = re.compile(r"\[(\d+)\]")


def _derive_uuid7_id(conversation_id: str) -> str | None:
    """Return a parallel ``uuid7_id`` value for a new insert.

    Returns:
        - ``conversation_id`` if it is already a UUID7 hex string.
        - ``None`` if the conversation_id is slug-shaped (e.g. system:foo).
        - A fresh ``uuid7().hex`` for everything else (reserved watermarks like
          reserved watermarks like ``__bodai_subscriber_watermark__``,
          or composite ids from the otel_ingester that don't match
          the slug pattern).
    """
    if is_uuid7(conversation_id):
        return conversation_id
    if _SLUG_SHAPE.match(conversation_id):
        return None
    return uuid7().hex


class WarmStore:
    """Warm store with DuckDB on-disk storage."""

    def __init__(
        self,
        database_path: Path,
        embedding_dimension: int | None = None,
        *,
        embedding_dim: int | None = None,
        embedding_model: str | None = None,
    ) -> None:
        """Initialize warm store.

        Args:
            database_path: Path to DuckDB database file
            embedding_dimension: Width of the ``INT8[N]`` embedding column.
                ``None`` resolves via
                :func:`akosha.processing.embedding_dim.resolve_embedding_dim`
                (the fleet width contract, 1024), mirroring
                :class:`~akosha.storage.pgvector_warm_store.PgvectorWarmStore`.
            embedding_dim: Keyword alias for ``embedding_dimension``.
            embedding_model: Embedding model name recorded in each row's
                ``embedding_model`` column. ``None`` resolves to the fleet
                embedding model contract.
        """
        if embedding_dim is not None:
            if embedding_dimension is not None and embedding_dimension != embedding_dim:
                raise ValueError(
                    "WarmStore: embedding_dimension and embedding_dim disagree "
                    f"({embedding_dimension} != {embedding_dim})"
                )
            embedding_dimension = embedding_dim
        if embedding_dimension is None:
            embedding_dimension = resolve_embedding_dim()
        if (
            isinstance(embedding_dimension, bool)
            or not isinstance(embedding_dimension, int)
            or embedding_dimension <= 0
        ):
            raise ValueError(
                f"WarmStore: embedding dimension must be a positive int, got {embedding_dimension!r}"
            )

        self.db_path = database_path
        self._embedding_dimension: int = embedding_dimension
        embedding_service = None
        if embedding_model is None:
            from akosha.processing.embeddings import get_embedding_service

            embedding_service = get_embedding_service()
        self._embedding_space: EmbeddingSpace = resolve_embedding_space(
            embedding_dim=embedding_dimension,
            embedding_model=embedding_model,
            embedding_service=embedding_service,
        )
        self.conn: duckdb.DuckDBPyConnection | None = None
        self._lock = asyncio.Lock()

    @property
    def embedding_dimension(self) -> int:
        """Width of the warm ``embedding`` column."""
        return self._embedding_dimension

    @property
    def embedding_model(self) -> str:
        """Model name recorded on every warm row this store writes."""
        return self._embedding_space.model

    @property
    def embedding_space(self) -> EmbeddingSpace:
        """The ``(embedding_model, embedding_dim)`` pair this store writes."""
        return self._embedding_space

    def _validate_embedding_width(self, record: WarmRecord) -> None:
        """Fail loudly when a record does not fit the schema width."""
        actual_dim = len(record.embedding)
        if actual_dim != self._embedding_dimension:
            raise ValueError(
                f"WarmStore: embedding dim mismatch "
                f"(expected {self._embedding_dimension}, got {actual_dim})"
            )
        validate_record_embedding_space(record, self._embedding_space)

    @staticmethod
    def _conversations_ddl(embedding_width: int, *, if_not_exists: bool = True) -> str:
        """Return the canonical ``conversations`` DDL for ``embedding_width``.

        The ``uuid7_id`` column is the Phase 4 lazy dual-write anchor: new
        rows that carry a UUID7-shaped conversation_id get the same value in
        both columns; slug-shaped ids leave it NULL; reserved strings
        (slugs, watermarks) get a fresh UUID7 sibling. The unique index
        (NULLs do not conflict in DuckDB) enables index-only lookups once
        backfill is complete.
        """
        clause = "IF NOT EXISTS " if if_not_exists else ""
        return f"""
            CREATE TABLE {clause}conversations (
                system_id VARCHAR,
                conversation_id VARCHAR PRIMARY KEY,
                uuid7_id TEXT,
                embedding INT8[{embedding_width}],
                summary TEXT,
                timestamp TIMESTAMP,
                metadata JSON,
                embedding_model TEXT,
                embedding_dim INTEGER,
                uploaded_at TIMESTAMP DEFAULT NOW()
            )
        """

    def _embedding_column_type(self) -> str | None:
        """Return the actual ``conversations.embedding`` column type."""
        if not self.conn:
            return None
        row = self.conn.execute(
            """
            SELECT data_type
            FROM information_schema.columns
            WHERE table_name = 'conversations' AND column_name = 'embedding'
            """
        ).fetchone()
        return str(row[0]) if row is not None else None

    @staticmethod
    def _embedding_width_from_type(column_type: str | None) -> int | None:
        """Extract the fixed array width from a DuckDB column type."""
        if not column_type:
            return None
        match = _EMBEDDING_WIDTH_PATTERN.search(column_type)
        return int(match.group(1)) if match else None

    def _ensure_embedding_space_columns(self) -> None:
        """Idempotently add the embedding-space columns to an older table.

        Existing rows were written before the space contract existed. The
        schema width is truthful for them, so ``embedding_dim`` is backfilled
        from the live column type; the model is left NULL (unknown) rather
        than guessed, and vector searches filter on the active pair so legacy
        rows are excluded until re-embedded.
        """
        assert self.conn is not None
        self.conn.execute("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS embedding_model TEXT")
        self.conn.execute(
            "ALTER TABLE conversations ADD COLUMN IF NOT EXISTS embedding_dim INTEGER"
        )
        width = self._embedding_width_from_type(self._embedding_column_type())
        if width is not None:
            self.conn.execute(
                "UPDATE conversations SET embedding_dim = ? WHERE embedding_dim IS NULL",
                [width],
            )

    def _ensure_embedding_width(self) -> str:
        """Reconcile an existing table's embedding width with the config.

        After ``CREATE TABLE IF NOT EXISTS``, an existing ``conversations``
        table can still carry an older array width (e.g. the retired
        ``BIGINT[384]``). An empty table is rebuilt at the configured width
        in a transaction; a non-empty table raises a loud ``RuntimeError``
        with the file, widths and recovery steps, leaving the rows intact.
        """
        assert self.conn is not None
        expected = self._embedding_dimension
        column_type = self._embedding_column_type()
        actual = self._embedding_width_from_type(column_type)
        if actual == expected:
            return column_type or ""

        count_row = self.conn.execute("SELECT COUNT(*) FROM conversations").fetchone()
        row_count = int(count_row[0]) if count_row is not None else 0
        if row_count:
            message = (
                f"WarmStore: schema mismatch at {self.db_path}: "
                f"conversations.embedding is {column_type or 'missing'} "
                f"(width {actual}), expected width {expected}. "
                f"The table holds {row_count} rows and was left untouched. "
                f"Back up {self.db_path}, migrate or recreate the conversations "
                f"table at width {expected} (or point the warm store at a fresh "
                "database), then restart."
            )
            self.conn.close()
            self.conn = None
            raise RuntimeError(message)

        logger.warning(
            "WarmStore: rebuilding empty conversations table at %s (found %s, expected width %d)",
            self.db_path,
            column_type or "missing embedding column",
            expected,
        )
        self.conn.execute("BEGIN TRANSACTION")
        try:
            self.conn.execute("DROP TABLE conversations")
            self.conn.execute(self._conversations_ddl(expected, if_not_exists=False))
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        return self._embedding_column_type() or ""

    async def initialize(self) -> None:
        """Initialize database schema.

        Idempotent: an already-initialized store is a no-op, and an existing
        ``conversations`` table whose ``embedding`` width differs from the
        configured width is rebuilt in-place when empty or rejected loudly
        (without deleting rows) when non-empty.
        """
        async with self._lock:
            if self.conn is not None:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self.conn = duckdb.connect(str(self.db_path))

            # Create warm conversations table (compressed embeddings).
            self.conn.execute(self._conversations_ddl(self._embedding_dimension))

            # Reconcile the existing column width before adding columns and
            # indexes, so a rebuilt table is created with the full current
            # schema and its indexes are recreated below.
            self._ensure_embedding_width()

            # Idempotent column add: existing warm.dbs that predate Phase 4
            # do not have uuid7_id; ALTER TABLE ... ADD COLUMN adds it
            # with NULL for every existing row. Re-running is a no-op.
            self.conn.execute("""
                ALTER TABLE conversations
                ADD COLUMN IF NOT EXISTS uuid7_id TEXT
            """)

            # Idempotent column add for the embedding-space pair. Existing
            # warm.dbs predate it; legacy rows keep a NULL model (unknown)
            # and get their schema width recorded.
            self._ensure_embedding_space_columns()

            self.conn.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_conversations_uuid7_id
                ON conversations (uuid7_id)
            """)

            # Partition by date for efficient queries
            self.conn.execute("""
                CREATE INDEX IF NOT EXISTS date_partition_idx
                ON conversations (date_trunc('day', timestamp))
            """)

            column_type = self._embedding_column_type() or f"BIGINT[{self._embedding_dimension}]"
            logger.info(
                "Warm store initialized at %s (dim=%d, embedding=%s)",
                self.db_path,
                self._embedding_dimension,
                column_type,
            )

    async def insert(self, record: WarmRecord) -> None:
        """Insert conversation into warm store.

        Args:
            record: Warm record to insert
        """
        async with self._lock:
            if not self.conn:
                raise RuntimeError("Warm store not initialized")

            self._validate_embedding_width(record)
            self.conn.execute(
                """
                INSERT INTO conversations
                    (system_id, conversation_id, uuid7_id, embedding,
                     summary, timestamp, metadata, uploaded_at,
                     embedding_model, embedding_dim)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                [
                    record.system_id,
                    record.conversation_id,
                    _derive_uuid7_id(record.conversation_id),
                    record.embedding,
                    record.summary,
                    record.timestamp,
                    record.metadata,
                    datetime.now(UTC),
                    self._embedding_space.model,
                    self._embedding_space.dim,
                ],
            )

    async def insert_batch(self, records: list[WarmRecord]) -> None:
        """Insert multiple conversations into warm store in a single batch.

        Args:
            records: List of warm records to insert
        """
        async with self._lock:
            if not self.conn:
                raise RuntimeError("Warm store not initialized")

            if not records:
                return

            for record in records:
                self._validate_embedding_width(record)

            data = [
                (
                    record.system_id,
                    record.conversation_id,
                    _derive_uuid7_id(record.conversation_id),
                    record.embedding,
                    record.summary,
                    record.timestamp,
                    record.metadata,
                    datetime.now(UTC),
                    self._embedding_space.model,
                    self._embedding_space.dim,
                )
                for record in records
            ]

            self.conn.executemany(
                """
                INSERT INTO conversations
                    (system_id, conversation_id, uuid7_id, embedding,
                     summary, timestamp, metadata, uploaded_at,
                     embedding_model, embedding_dim)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                data,
            )

            logger.debug(f"Inserted {len(records)} records into warm store")

    async def backfill_uuid7_id(self, conversation_id: str) -> str | None:
        """Lazy dual-write: read-time UUID7 backfill for legacy rows.

        Looks up the row by ``conversation_id``; if its ``uuid7_id`` is
        NULL but the conversation_id is non-NULL, synthesize a UUID7,
        ``UPDATE`` the row in the same transaction, and return the
        new ``uuid7_id``. Slug-shaped conversation_ids are skipped
        (no parallel uuid7_id). Returns the row's ``uuid7_id`` value
        after the operation (which may be the existing value, the
        newly synthesized one, or None for slug rows).
        """
        async with self._lock:
            if not self.conn:
                raise RuntimeError("Warm store not initialized")

            row = self.conn.execute(
                "SELECT uuid7_id FROM conversations WHERE conversation_id = ?",
                [conversation_id],
            ).fetchone()
            if row is None:
                return None
            existing = row[0]
            if existing is not None:
                return existing
            if _SLUG_SHAPE.match(conversation_id):
                return None
            new_id = uuid7().hex
            self.conn.execute(
                "UPDATE conversations SET uuid7_id = ? WHERE conversation_id = ?",
                [new_id, conversation_id],
            )
            return new_id

    async def get_by_conversation_id(
        self,
        conversation_id: str,
    ) -> dict[str, object] | None:
        """Read with lazy UUID7 backfill.

        Fetches a conversation row by conversation_id; if the row's
        ``uuid7_id`` is NULL, calls :meth:`backfill_uuid7_id` first so
        the returned dict always carries a populated ``uuid7_id``
        when one is meaningful (i.e. the conversation_id is not a
        slug). Returns None if the row does not exist.
        """
        await self.backfill_uuid7_id(conversation_id)
        async with self._lock:
            if not self.conn:
                raise RuntimeError("Warm store not initialized")
            row = self.conn.execute(
                """
                SELECT system_id, conversation_id, uuid7_id, summary,
                       timestamp, metadata, uploaded_at,
                       embedding_model, embedding_dim
                FROM conversations WHERE conversation_id = ?
                """,
                [conversation_id],
            ).fetchone()
            if row is None:
                return None
            keys = (
                "system_id",
                "conversation_id",
                "uuid7_id",
                "summary",
                "timestamp",
                "metadata",
                "uploaded_at",
                "embedding_model",
                "embedding_dim",
            )
            result = dict(zip(keys, row, strict=True))
            validate_stored_embedding_space(
                self._embedding_space,
                stored_model=result.get("embedding_model"),
                stored_dim=result.get("embedding_dim"),
                context=f"warm store conversation {conversation_id!r}",
            )
            return result

    async def close(self) -> None:
        """Close database connection."""
        async with self._lock:
            if self.conn:
                self.conn.close()
                self.conn = None
                logger.info("Warm store closed")
