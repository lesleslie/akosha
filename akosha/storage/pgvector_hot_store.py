"""Pgvector-backed hot store for Akosha — implements HotStore interface via Oneiric PgvectorAdapter.

This is a drop-in replacement for HotStore (DuckDB) when AKOSHA__STORAGE__HOT__BACKEND=pgvector.

Key interface differences from HotStore (DuckDB):
- PgvectorAdapter is collection-based; all operations require a collection name
- Methods are async (PgvectorAdapter is async-native)
- `search_similar` threshold is applied post-query in Python (PgvectorAdapter doesn't have a threshold param)
- `get_by_id` takes a list of ids and returns list (PgvectorAdapter.get() is list-based)

Collection name: "conversations" (hardcoded, matches DuckDB HotStore table name).
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from oneiric.adapters.vector.pgvector import PgvectorAdapter, PgvectorSettings
from oneiric.adapters.vector.vector_types import VectorDocument

from akosha.processing.embedding_dim import (
    EmbeddingSpace,
    resolve_embedding_dim,
    resolve_embedding_space,
    validate_record_embedding_space,
    validate_stored_embedding_space,
)

if TYPE_CHECKING:
    from akosha.models import HotRecord

logger = logging.getLogger(__name__)

_COLLECTION_NAME = "conversations"
#: Sentinel for ``__init__``: ``None`` means "resolve via the
#: embedding_dim contract at construction time". The pre-fix default of
#: 384 is preserved as ``_DEFAULT_LEGACY_DIMENSION`` for any caller that
#: passes ``embedding_dimension=384`` explicitly (e.g. legacy tests).
_DEFAULT_LEGACY_DIMENSION = 384
_EMBEDDING_DIMENSION: int | None = None  # resolve at __init__ time


class PgvectorHotStore:
    """Pgvector-backed hot store — mirrors HotStore interface using Oneiric's PgvectorAdapter.

    Initialize with pgvector settings from config:
        adapter = PgvectorHotStore(pg_url="postgresql://localhost:5432/akosha")
        await adapter.initialize()
        await adapter.insert(record)
    """

    def __init__(
        self,
        pg_url: str,
        *,
        embedding_dimension: int | None = _EMBEDDING_DIMENSION,
        embedding_model: str | None = None,
    ) -> None:
        """Initialize PgvectorHotStore.

        Args:
            pg_url: PostgreSQL connection string (DSN format).
            embedding_dimension: Embedding vector dimension. ``None``
                (the default) resolves via
                :func:`akosha.processing.embedding_dim.resolve_embedding_dim`
                so the pgvector collection dim matches the active
                backend; pass an explicit ``int`` to pin it.
            embedding_model: Embedding model name recorded in each document's
                metadata. ``None`` resolves to the fleet embedding model
                contract.
        """
        self._pg_url = pg_url
        if embedding_dimension is None:
            self._embedding_dimension: int = resolve_embedding_dim()
        elif embedding_dimension == _DEFAULT_LEGACY_DIMENSION:
            # Honour explicit "384" the same way the historical default
            # did — operator chose to pin the legacy mock dim.
            self._embedding_dimension = _DEFAULT_LEGACY_DIMENSION
        else:
            self._embedding_dimension = embedding_dimension
        embedding_service = None
        if embedding_model is None:
            from akosha.processing.embeddings import get_embedding_service

            embedding_service = get_embedding_service()
        self._embedding_space: EmbeddingSpace = resolve_embedding_space(
            embedding_dim=self._embedding_dimension,
            embedding_model=embedding_model,
            embedding_service=embedding_service,
        )
        self._adapter: PgvectorAdapter | None = None
        self._lock = asyncio.Lock()

    @property
    def embedding_dimension(self) -> int:
        """Width of the pgvector collection and of the recorded pair."""
        return self._embedding_dimension

    @property
    def embedding_model(self) -> str:
        """Model name recorded on every document this store writes."""
        return self._embedding_space.model

    @property
    def embedding_space(self) -> EmbeddingSpace:
        """The ``(embedding_model, embedding_dim)`` pair this store writes."""
        return self._embedding_space

    async def initialize(self) -> None:
        """Initialize pgvector adapter and ensure collection exists."""
        async with self._lock:
            settings = PgvectorSettings(dsn=self._pg_url)
            self._adapter = PgvectorAdapter(settings)
            await self._adapter.init()

            # Ensure conversations collection exists with correct schema
            await self._adapter.create_collection(
                name=_COLLECTION_NAME,
                dimension=self._embedding_dimension,
                distance_metric="cosine",
            )
            logger.info("PgvectorHotStore initialized (collection=%s)", _COLLECTION_NAME)

    async def insert(self, record: HotRecord) -> None:
        """Insert a HotRecord into the conversations collection.

        Args:
            record: HotRecord with system_id, conversation_id, content, embedding, timestamp, metadata.

        Raises:
            ValueError: If ``len(record.embedding) != self._embedding_dimension``.
                Fail-loud contract mirrors ``HotStore.insert`` so the
                pgvector backend cannot silently accept a wrong-dim row.
        """
        if self._adapter is None:
            raise RuntimeError("PgvectorHotStore not initialized. Call initialize() first.")

        actual_dim = len(record.embedding)
        if actual_dim != self._embedding_dimension:
            logger.warning(
                "akosha.pgvector_hot_store.dim_mismatch",
                extra={
                    "expected": self._embedding_dimension,
                    "actual": actual_dim,
                    "conversation_id": record.conversation_id,
                },
            )
            raise ValueError(
                f"PgvectorHotStore.insert: embedding dim mismatch "
                f"(expected {self._embedding_dimension}, got {actual_dim})"
            )

        # Map HotRecord → VectorDocument
        validate_record_embedding_space(record, self._embedding_space)
        space = self._embedding_space
        doc = VectorDocument(
            id=record.conversation_id,
            metadata={
                "system_id": record.system_id,
                "content": record.content,
                "timestamp": record.timestamp.isoformat()
                if hasattr(record.timestamp, "isoformat")
                else str(record.timestamp),
            }
            | dict(record.metadata.items())
            | {"embedding_model": space.model, "embedding_dim": space.dim},
            vector=record.embedding,
        )

        await self._adapter.insert(_COLLECTION_NAME, [doc])

    async def migrate_embedding_space_metadata(self) -> int:
        """Idempotently record ``embedding_dim`` on legacy pgvector rows.

        Rows written before the embedding-space contract carry no
        ``embedding_dim`` in their metadata. The collection width is
        schema-enforced, so the width is recorded truthfully; the model is
        left absent (unknown) rather than guessed, so a space-filtered
        search excludes legacy rows until they are re-embedded. Re-running
        updates zero rows. Returns the number of rows backfilled.
        """
        if self._adapter is None:
            raise RuntimeError("PgvectorHotStore not initialized. Call initialize() first.")
        table = self._adapter._qualified_collection(_COLLECTION_NAME)
        async with self._adapter._connection() as conn:
            tag = await conn.execute(
                f"""
                UPDATE {table}
                SET metadata = COALESCE(metadata, '{{}}'::jsonb)
                    || jsonb_build_object('embedding_dim', $1::int)
                WHERE NOT (COALESCE(metadata, '{{}}'::jsonb) ? 'embedding_dim')
                """,
                self._embedding_dimension,
            )
        if not isinstance(tag, str):
            return 0
        parts = tag.split()
        if len(parts) == 2 and parts[0].upper() == "UPDATE" and parts[1].isdigit():
            return int(parts[1])
        return 0

    async def search_similar(
        self,
        query_embedding: list[float],
        system_id: str | None = None,
        limit: int = 10,
        threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        """Search for similar records by embedding.

        Args:
            query_embedding: Query vector.
            system_id: Optional filter — if set, only return records where metadata.system_id matches.
            limit: Maximum results to return.
            threshold: Minimum similarity score (0-1). Results below threshold are dropped.
                       Implemented as post-query filter (PgvectorAdapter.search() has no threshold param).

        Returns:
            List of matching records as dicts with: conversation_id, score, system_id, content, timestamp, metadata.
        """
        if self._adapter is None:
            raise RuntimeError("PgvectorHotStore not initialized. Call initialize() first.")

        # Build the filter expression: system_id when provided, plus the
        # active embedding-space pair so rows from another model/width are
        # never mixed into the result set.
        space = self._embedding_space
        filter_expr: dict[str, Any] = {
            "embedding_model": space.model,
            "embedding_dim": space.dim,
        }
        if system_id:
            filter_expr["system_id"] = system_id

        results = await self._adapter.search(
            collection=_COLLECTION_NAME,
            query_vector=query_embedding,
            limit=limit,
            filter_expr=filter_expr,
            include_vectors=False,
        )

        # Apply threshold filter post-query
        if threshold is not None:
            # score is distance; lower distance = higher similarity
            # PgvectorAdapter returns distance (cosine distance), not similarity score
            # We filter where distance <= (1 - threshold) for cosine distance
            max_distance = 1.0 - threshold
            results = [r for r in results if r.score <= max_distance]

        for r in results:
            validate_stored_embedding_space(
                space,
                stored_model=r.metadata.get("embedding_model"),
                stored_dim=r.metadata.get("embedding_dim"),
                context=f"pgvector hot record {r.id!r}",
            )

        return [
            {
                "conversation_id": r.id,
                "score": r.score,
                "system_id": r.metadata.get("system_id"),
                "content": r.metadata.get("content"),
                "timestamp": r.metadata.get("timestamp"),
                "embedding_model": r.metadata.get("embedding_model"),
                "embedding_dim": r.metadata.get("embedding_dim"),
                "metadata": {
                    k: v
                    for k, v in r.metadata.items()
                    if k
                    not in (
                        "system_id",
                        "content",
                        "timestamp",
                        "embedding_model",
                        "embedding_dim",
                    )
                },
            }
            for r in results
        ]

    async def get_by_id(self, conversation_id: str) -> dict[str, Any] | None:
        """Retrieve a single conversation by ID.

        Args:
            conversation_id: The conversation ID to look up.

        Returns:
            Record dict or None if not found.
        """
        if self._adapter is None:
            raise RuntimeError("PgvectorHotStore not initialized. Call initialize() first.")

        docs = await self._adapter.get(_COLLECTION_NAME, [conversation_id], include_vectors=False)
        if not docs:
            return None

        doc = docs[0]
        validate_stored_embedding_space(
            self._embedding_space,
            stored_model=doc.metadata.get("embedding_model"),
            stored_dim=doc.metadata.get("embedding_dim"),
            context=f"pgvector hot record {doc.id!r}",
        )
        return {
            "conversation_id": doc.id,
            "system_id": doc.metadata.get("system_id"),
            "content": doc.metadata.get("content"),
            "timestamp": doc.metadata.get("timestamp"),
            "embedding_model": doc.metadata.get("embedding_model"),
            "embedding_dim": doc.metadata.get("embedding_dim"),
            "metadata": {
                k: v
                for k, v in doc.metadata.items()
                if k
                not in (
                    "system_id",
                    "content",
                    "timestamp",
                    "embedding_model",
                    "embedding_dim",
                )
            },
        }

    async def delete(self, conversation_id: str) -> None:
        """Delete a conversation by ID.

        Args:
            conversation_id: The conversation ID to delete.
        """
        if self._adapter is None:
            raise RuntimeError("PgvectorHotStore not initialized. Call initialize() first.")

        await self._adapter.delete(_COLLECTION_NAME, [conversation_id])

    async def close(self) -> None:
        """Close the pgvector adapter connection."""
        if self._adapter is not None:
            await self._adapter.cleanup()
            self._adapter = None
            logger.info("PgvectorHotStore closed")
