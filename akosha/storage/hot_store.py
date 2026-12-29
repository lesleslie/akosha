"""AkoSHA HotStore — extends Oneiric DuckdbHotStore with code-graph overlay.

Post-Phase 5 follow-up (spec §Phase 5 follow-up). The
conversations-table surface is inherited from Oneiric's substrate;
AkoSHA retains only the code-graph overlay + ``query_traces`` (an
AkoSHA-specific JSON-path CTE query). Conversations-table DDL lives
in ``oneiric/adapters/vector/duckdb_hot_store.py`` — substrate is the
single source of truth. See commits ``93f60cd`` + ``198564e`` in
oneiric for the substrate lift.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from oneiric.adapters.vector.duckdb_hot_store import DuckdbHotStore

from akosha.json_utils import coerce_json_object
from akosha.models import RESERVED_WATERMARK_CONVERSATION_ID
from akosha.processing.embedding_dim import resolve_embedding_dim, resolve_embedding_space
from akosha.storage.hot_store_space import (
    ensure_embedding_space_columns,
    insert_hot_record,
    reconcile_embedding_width,
    search_similar_in_space,
)
from akosha.storage.hot_store_space import (
    is_zero_vector as _is_zero_vector,
)
from akosha.storage.hot_store_space import (
    strip_tz_suffix as _strip_tz_suffix,
)

logger = logging.getLogger(__name__)


class HotStore(DuckdbHotStore):
    """AkoSHA's HotStore: Oneiric DuckdbHotStore + code-graph overlay.

    The conversations-table surface (``__init__``, ``initialize``,
    ``insert``, ``search_similar``, ``close``,
    ``_compute_content_hash``) is inherited from substrate; AkoSHA
    adds the code-graph methods. Constructor delegates to
    ``DuckdbHotStore.__init__`` after resolving AkoSHA's
    :func:`resolve_embedding_dim` (queries the embedding service
    at runtime), so the schema dim matches the active backend.

    **Development/test backend only** — in-memory DuckDB loses
    rows on restart; file-backed DuckDB is not safe on ephemeral
    filesystems. Use :class:`akosha.storage.PgvectorHotStore` for
    production persistence.
    """

    def __init__(
        self,
        database_path: str | Path = ":memory:",
        embedding_dim: int | None = None,
        *,
        embedding_model: str | None = None,
    ) -> None:
        # Resolve AkoSHA's smarter embedding dim before delegating so
        # the schema dim matches the active backend.
        embedding_service = None
        if embedding_dim is None or embedding_model is None:
            from akosha.processing.embeddings import get_embedding_service

            embedding_service = get_embedding_service()
        if embedding_dim is None:
            # Pass the live embedding service so ``resolve_embedding_dim``
            # returns the post-init dim. Without it the resolver falls back
            # to DEFAULT_DIMENSION = 1024 and the schema is locked to the
            # wrong size, breaking OtelTraceIngester.insert.
            embedding_dim = resolve_embedding_dim(embedding_service)
        self._embedding_space = resolve_embedding_space(
            embedding_dim=embedding_dim,
            embedding_model=embedding_model,
            embedding_service=embedding_service,
        )
        super().__init__(
            database_path=database_path,
            embedding_dim=embedding_dim,
        )

    @property
    def embedding_space(self) -> Any:
        """The ``(embedding_model, embedding_dim)`` pair this store writes."""
        return self._embedding_space

    async def insert(self, record: Any) -> None:
        """Insert a conversation record stamped with the active embedding space."""
        await insert_hot_record(self, record)

    def _search_similar_sync(
        self,
        conn: Any,
        query_embedding: list[float],
        system_id: str | None,
        limit: int,
        threshold: float,
    ) -> list[dict[str, Any]]:
        """Vector search scoped to the active embedding-space pair."""
        return search_similar_in_space(self, conn, query_embedding, system_id, limit, threshold)

    async def search_similar(
        self,
        query_embedding: list[float],
        system_id: str | None = None,
        limit: int = 10,
        threshold: float = 0.7,
    ) -> list[dict[str, Any]]:
        """Search for similar conversations; returns ``similarity`` key.

        AkoSHA preserves its pre-substrate public API by mapping the
        substrate's ``score`` key to ``similarity``. Substrate's
        ``DuckdbHotStore.search_similar`` returns ``score`` (more
        generic — could be any metric); AkoSHA's consumers expect
        ``similarity`` (the metric this codebase actually computes).
        Delegates everything else to substrate.

        Vector similarity uses ``array_cosine_similarity(...)`` —
        no index required (HNSW skipped; see ``initialize``).

        Zero-vector fallback: a zero query vector produces NULL cosine
        similarities against every row (``0 / 0 = NaN`` in DuckDB), and
        ``NULL >= threshold`` filters them out -- so the substrate
        silently returns ``[]`` even though a caller probing with
        ``[0.0] * embedding_dim`` expects a time-ordered scan. This
        override preserves that pre-refactor contract.
        """
        if _is_zero_vector(query_embedding):
            return await self._search_recent(system_id=system_id, limit=limit)
        results = await super().search_similar(
            query_embedding=query_embedding,
            system_id=system_id,
            limit=limit,
            threshold=threshold,
        )
        # The subscriber's watermark row is bookkeeping, not a
        # conversation. It leaks badly: its embedding is the ZERO
        # VECTOR, so its similarity is NaN, and DuckDB orders NaN ABOVE
        # every number -- the threshold cannot filter it and the sort
        # puts it FIRST.
        return [
            {**r, "similarity": r["score"]}
            for r in results
            if r.get("conversation_id") != RESERVED_WATERMARK_CONVERSATION_ID
        ]

    async def _search_recent(
        self,
        *,
        system_id: str | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        """Zero-vector fallback: timestamp-ordered scan with ``similarity=None``.

        Returns the most-recent ``limit`` conversations, optionally
        filtered by ``system_id``. ``score`` is left absent (the
        AkoSHA override layer adds ``similarity=None``). Mirrors the
        pre-Phase-5 akosha behavior so callers probing with a zero
        embedding (e.g. watermark detection) keep getting a result
        set even after the substrate lift.
        """
        async with self._lock:
            if not self.conn:
                raise RuntimeError("Hot store not initialized")
            conditions: list[str] = []
            params: list[Any] = []
            if system_id is not None:
                conditions.append("system_id = ?")
                params.append(system_id)
            # Excluded here too, and this path leaks it WORSE: it is
            # time-ordered, and the watermark is usually the newest row.
            conditions.append("conversation_id != ?")
            params.append(RESERVED_WATERMARK_CONVERSATION_ID)
            where_clause = " AND ".join(conditions) if conditions else "TRUE"
            rows = self.conn.execute(
                f"""
                SELECT system_id, conversation_id, content, timestamp, metadata
                FROM conversations
                WHERE {where_clause}
                ORDER BY timestamp DESC
                LIMIT ?
                """,
                [*params, limit],
            ).fetchall()
            return [
                {
                    "system_id": r[0],
                    "conversation_id": r[1],
                    "content": r[2],
                    "timestamp": r[3],
                    "metadata": r[4],
                    "similarity": None,
                }
                for r in rows
            ]

    async def initialize(self) -> None:
        """Initialize conversations table (inherited) + code_graphs table (overlay).

        Preserves AkoSHA's intentional HNSW skip. Substrate's
        ``DuckdbHotStore.initialize()`` attempts HNSW index creation
        (always fails on DuckDB without the ``vss`` extension); the
        pre-Phase-5 akosha code documented this as 5x/cycle operator-UX
        noise with no useful index. We silence ONLY the HNSW message
        via a targeted filter, drop the failed index, and surface the
        akosha intent. Vector search uses brute-force
        ``array_cosine_similarity`` — no index required.

        When the hot tier is configured with a FILE path (the durable
        ``duckdb-ssd`` backend), the parent directory is created first —
        DuckDB will not create it, and a missing directory surfaces as
        an opaque ``IO Error: Cannot open file ... No such file or
        directory`` at connect time.
        """
        db_path = str(self.db_path)
        if db_path and db_path != ":memory:":
            parent = Path(db_path).expanduser().parent
            parent.mkdir(parents=True, exist_ok=True)

        class _HnswFilter(logging.Filter):
            def filter(self, record: logging.LogRecord) -> bool:
                return "HNSW index creation failed" not in record.getMessage()

        substrate_logger = logging.getLogger("oneiric.adapters.vector.duckdb_hot_store")
        hnsw_filter = _HnswFilter()
        substrate_logger.addFilter(hnsw_filter)
        try:
            await super().initialize()
        finally:
            substrate_logger.removeFilter(hnsw_filter)
        async with self._lock:
            await self._run_off_loop(lambda conn: reconcile_embedding_width(self, conn))
            await self._run_off_loop(lambda conn: ensure_embedding_space_columns(self, conn))
        if self.conn is not None:
            with contextlib.suppress(Exception):
                self.conn.execute("DROP INDEX IF EXISTS embedding_hnsw_index")
        logger.info(
            "HotStore: skipping HNSW index — DuckDB has no native HNSW; "
            "vector search uses array_cosine_similarity (brute-force). "
            "For ANN acceleration, install the `vss` extension."
        )
        await self.initialize_code_graphs_table()

    async def query_traces(
        self,
        system_id: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        task_class: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Query traces using SQL WHERE on metadata JSON attributes.

        AkoSHA-specific extension — DuckdbHotStore has no equivalent.
        Pushes attribute filters (task_class, time range) into the SQL
        WHERE clause rather than fetching all traces and filtering
        in Python. The HNSW index is NOT used for this query.

        The ``metadata`` column is declared ``JSON`` in the substrate
        DDL (``oneiric/adapters/vector/duckdb_hot_store.py``), and
        DuckDB's Python client returns a ``JSON`` column as its raw
        TEXT — not as a decoded Python object — whether the value was
        bound as a dict or as a JSON string. Returning that text would
        leak the column's storage type to every caller (the knowledge
        graph refresh loop crashed on ``metadata.get(...)`` because of
        it), so THE STORAGE BOUNDARY is where the decode happens:
        ``metadata`` is normalised to a ``dict`` here, via the single
        shared helper in :mod:`akosha.json_utils`.
        """
        async with self._lock:
            if not self.conn:
                raise RuntimeError("Hot store not initialized")

            common_conditions: list[str] = []
            params: list[Any] = []

            # The event subscriber's watermark row is bookkeeping, not a
            # conversation. It records how far the ingestion pipeline
            # has got, and it must never reach a caller: the knowledge
            # graph would grow a phantom entity for it, and a "the
            # pipeline produced something" check would be satisfied by a
            # row that records no event.
            common_conditions.append("conversation_id != ?")
            params.append(RESERVED_WATERMARK_CONVERSATION_ID)

            if system_id:
                common_conditions.append("system_id = ?")
                params.append(system_id)

            if start_time:
                # Strip tz offset so TIMESTAMP comparison is purely
                # naive-UTC-vs-naive-UTC; ``_strip_tz_suffix`` is a
                # no-op for already-naive strings.
                common_conditions.append("timestamp >= ?")
                params.append(_strip_tz_suffix(start_time))

            if end_time:
                common_conditions.append("timestamp <= ?")
                params.append(_strip_tz_suffix(end_time))

            select_cols = "system_id, conversation_id, content, timestamp, metadata"

            if task_class:
                # Filter on metadata JSON: top-level ``task_class`` OR
                # ``attributes.task_class``.
                #
                # Uses ``json_extract_string`` rather than the ``->>`` / ``->``
                # operator sugar, and drops the CTE + UNION ALL that used to
                # wrap it. Both were workarounds for a real bug and are now
                # themselves the bug:
                #
                #   * ``->>`` with a ``= ?`` predicate ANDed with other WHERE
                #     conditions miscomputes the JSON type on 1.5.6 --
                #     "ConversionException: Failed to cast value to numerical".
                #     Hence the CTE + UNION ALL.
                #   * That construct's two-level ``->'attributes'->>`` is
                #     rejected outright on 2.0.0-dev: "BinderException: No
                #     function matches ... 'json_extract(JSON, BOOLEAN)'".
                #
                # ``json_extract_string(metadata, '$....')`` returns VARCHAR on
                # both builds and needs no shape workaround, so the predicate
                # folds back into a single OR. Verified on 1.5.6 and
                # 2.0.0.dev2610192346.
                conditions = [
                    *common_conditions,
                    "(json_extract_string(metadata, '$.task_class') = ? "
                    "OR json_extract_string(metadata, '$.attributes.task_class') = ?)",
                ]
                where_clause = " AND ".join(conditions)
                query = (
                    f"SELECT {select_cols} FROM conversations "
                    f"WHERE {where_clause} "
                    f"ORDER BY timestamp DESC LIMIT ?"
                )
                params.extend([task_class, task_class, limit])
            else:
                where_clause = " AND ".join(common_conditions) if common_conditions else "1=1"
                query = (
                    f"SELECT {select_cols} FROM conversations "
                    f"WHERE {where_clause} "
                    f"ORDER BY timestamp DESC LIMIT ?"
                )
                params.append(limit)

            rows = self.conn.execute(query, params).fetchall()

            return [
                {
                    "system_id": r[0],
                    "conversation_id": r[1],
                    "content": r[2],
                    "timestamp": r[3],
                    "metadata": coerce_json_object(r[4]),
                }
                for r in rows
            ]

    async def initialize_code_graphs_table(self) -> None:
        """Initialize code_graphs table for cross-repo pattern analysis."""
        async with self._lock:
            if not self.conn:
                raise RuntimeError("Hot store not initialized")
            self._create_code_graphs_schema()

    def _create_code_graphs_schema(self) -> None:
        """Idempotent CREATE TABLE + indexes for the code_graphs table.

        The connection is the substrate's ``self.conn`` — a lock-
        serialized WRAPPER around the DuckDB connection, not a raw
        ``DuckDBPyConnection``. Reaching for the raw connection here
        would bypass the serialization the substrate installs for
        exactly this reason (a caller that uses ``conn.execute``
        directly).
        """
        conn = self.conn
        if conn is None:
            raise RuntimeError("Hot store not initialized")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS code_graphs (
                repo_path VARCHAR,
                commit_hash VARCHAR,
                nodes_count INTEGER,
                graph_data JSON,
                metadata JSON,
                ingested_at TIMESTAMP DEFAULT NOW(),
                PRIMARY KEY (repo_path, commit_hash)
            )""")
        for name, ddl in (
            (
                "code_graphs repo_path",
                "CREATE INDEX IF NOT EXISTS code_graphs_repo_index ON code_graphs (repo_path)",
            ),
            (
                "code_graphs nodes_count",
                "CREATE INDEX IF NOT EXISTS code_graphs_nodes_index "
                "ON code_graphs (nodes_count DESC)",
            ),
            (
                "code_graphs ingested_at",
                "CREATE INDEX IF NOT EXISTS code_graphs_ingested_index "
                "ON code_graphs (ingested_at DESC)",
            ),
        ):
            try:
                conn.execute(ddl)
                logger.info(f"Created {name} index")
            except Exception as e:  # noqa: BLE001, RUF100 - background_task: optional code-graph index creation is best-effort at store init
                logger.warning(f"{name} index creation failed: {e}")

    async def store_code_graph(
        self,
        repo_path: str,
        commit_hash: str,
        nodes_count: int,
        graph_data: dict[str, Any],
        metadata: dict[str, Any],
    ) -> None:
        """Insert or replace a code-graph snapshot."""
        async with self._lock:
            if not self.conn:
                raise RuntimeError("Hot store not initialized")
            import json

            self.conn.execute(
                """INSERT OR REPLACE INTO code_graphs
                       (repo_path, commit_hash, nodes_count, graph_data, metadata, ingested_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [
                    repo_path,
                    commit_hash,
                    nodes_count,
                    json.dumps(graph_data),
                    json.dumps(metadata),
                    datetime.now(UTC),
                ],
            )

    async def get_code_graph(
        self,
        repo_path: str,
        commit_hash: str,
    ) -> dict[str, Any] | None:
        """Fetch a code-graph snapshot, or None if missing."""
        import json

        async with self._lock:
            if not self.conn:
                raise RuntimeError("Hot store not initialized")
            row = self.conn.execute(
                """SELECT repo_path, commit_hash, nodes_count, graph_data, metadata, ingested_at
                  FROM code_graphs
                  WHERE repo_path = ? AND commit_hash = ?""",
                [repo_path, commit_hash],
            ).fetchone()
            if not row or len(row) < 6:
                return None
            graph_data = json.loads(row[3]) if row[3] else {}
            metadata = json.loads(row[4]) if row[4] else {}
            return {
                "repo_path": row[0],
                "commit_hash": row[1],
                "nodes_count": row[2],
                "graph_data": graph_data,
                "metadata": metadata,
                "ingested_at": row[5],
            }

    async def list_code_graphs(
        self,
        repo_path: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List code-graph snapshots, optionally filtered by repo_path."""
        async with self._lock:
            if not self.conn:
                raise RuntimeError("Hot store not initialized")
            if repo_path is not None:
                rows = self.conn.execute(
                    """SELECT repo_path, commit_hash, nodes_count, ingested_at
                      FROM code_graphs WHERE repo_path = ?
                      ORDER BY ingested_at DESC LIMIT ?""",
                    [repo_path, limit],
                ).fetchall()
            else:
                rows = self.conn.execute(
                    """SELECT repo_path, commit_hash, nodes_count, ingested_at
                      FROM code_graphs
                      ORDER BY ingested_at DESC LIMIT ?""",
                    [limit],
                ).fetchall()
            return [
                {
                    "repo_path": r[0],
                    "commit_hash": r[1],
                    "nodes_count": r[2],
                    "ingested_at": r[3],
                }
                for r in rows
            ]


__all__ = ["HotStore"]
