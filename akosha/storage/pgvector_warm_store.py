"""Pgvector-backed warm store for Akosha — implements WarmStore interface via Oneiric PgvectorAdapter.

This is the warm-tier drop-in for ``WarmStore`` (DuckDB) when
``AKOSHA__STORAGE__WARM__BACKEND=pgvector``. Each shard from the existing
``ShardRouter`` (256 by default) maps 1:1 to a dedicated pgvector collection
named ``akosha_warm_shard_{N:03d}``. System ID is encoded as a metadata
filter (``metadata.system_id``) so the per-system query path stays close
to the existing DuckDB design.

Sharding design (option B from the 2026-09-27 design discussion):
- One collection per shard → small per-collection HNSW indexes (~400 MB at
  100 GB / 256 shards) keep inserts and searches fast.
- Parallel queries via ``asyncio.gather`` over all (or one) shard
  collections — the existing ``ShardRouter.get_target_shards(system_id)``
  returns the right list.
- Real tenant isolation (cross-system queries require explicit collection
  enumeration, not just WHERE-clause filter pushdown).

Quantization contract (matches ``WarmRecord`` from ``akosha/storage/models.py``):
``WarmRecord.embedding`` is ``list[int]`` quantized at the active embedding
width (fleet width 1024). When a hot record ages to warm, the aging service
re-quantizes FLOAT→INT8 once at age time and inserts the INT8 vector verbatim.
The pgvector warm collection has ``vector(dim)`` columns sized to that active
width (``vector(1024)`` at the fleet width) typed to ``float[]``; the quantized
ints are stored as ``metadata.quantized=true`` and converted to float on insert
(lossy round-trip matches today's DuckDB-on-disk behavior).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from itertools import chain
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

# NOTE: ``ShardRouter`` is imported lazily inside ``__init__`` to avoid the
# circular import chain ``akosha.config → akosha.storage.__init__ →
# akosha.storage.pgvector_warm_store → akosha.storage.sharding →
# akosha.config``. Same lazy-import pattern used elsewhere in this package.

if TYPE_CHECKING:
    from akosha.models import WarmRecord
    from akosha.storage.sharding import ShardRouter

logger = logging.getLogger(__name__)


def _redact_dsn(msg: str, pg_url: str | None) -> str:
    """Return ``msg`` with the configured DSN (if any) replaced by ``"***"``.

    asyncpg and PgvectorAdapter surface the connection string in many
    exception messages. Logging the raw message persists credentials to
    log sinks. Callers should pass every DSN they hold; this helper is
    a no-op when ``pg_url`` is empty or absent from ``msg``.
    """
    if not msg or not pg_url:
        return msg
    return msg.replace(pg_url, "***")


_COLLECTION_PREFIX = "akosha_warm_shard_"  # akosha_warm_shard_000 ... _255
_DISTANCE_METRIC = "cosine"

#: Sentinel for ``__init__``: ``None`` means "resolve via the embedding-dim
#: contract at construction time". The pre-fix default of 384 is preserved
#: as ``_DEFAULT_LEGACY_DIMENSION`` for callers that pass an explicit 384
#: (e.g. legacy tests).
_DEFAULT_LEGACY_DIMENSION = 384
_EMBEDDING_DIMENSION: int | None = None


def _collection_name(shard_id: int) -> str:
    """Map a shard id to its pgvector collection name."""
    return f"{_COLLECTION_PREFIX}{shard_id:03d}"


def _updated_row_count(tag: object) -> int:
    """Parse an asyncpg command tag (``UPDATE N``) into an integer count."""
    if not isinstance(tag, str):
        return 0
    parts = tag.split()
    if len(parts) == 2 and parts[0].upper() == "UPDATE" and parts[1].isdigit():
        return int(parts[1])
    return 0


class PgvectorWarmStore:
    """Pgvector-backed warm store — mirrors WarmStore interface using Oneiric's PgvectorAdapter.

    Initialize with pgvector settings from config:
        store = PgvectorWarmStore(pg_url="postgresql://localhost:5432/akosha", shard_count=256)
        await store.initialize()
        await store.insert(record)
        results = await store.search_similar(query_embedding, system_id="foo")
    """

    def __init__(
        self,
        pg_url: str,
        *,
        shard_count: int | None = None,
        embedding_dimension: int | None = _EMBEDDING_DIMENSION,
        embedding_model: str | None = None,
        shard_router: ShardRouter | None = None,
    ) -> None:
        """Initialize PgvectorWarmStore.

        Args:
            pg_url: PostgreSQL connection string (DSN format).
            shard_count: Number of shards to provision. ``None`` (default)
                reads ``akosha.config.config.shard_count`` via the
                default ShardRouter. Tests should pass explicitly.
            embedding_dimension: Embedding vector dimension. ``None``
                (default) resolves via
                :func:`akosha.processing.embedding_dim.resolve_embedding_dim`
                so the pgvector collection dim matches the active
                backend; pass an explicit ``int`` to pin it.
            embedding_model: Embedding model name recorded in each document's
                metadata. ``None`` resolves to the fleet embedding model
                contract.
            shard_router: Pre-built ShardRouter instance. When ``None`` a
                router is constructed from ``shard_count``.
        """
        self._pg_url = pg_url
        if embedding_dimension is None:
            self._embedding_dimension: int = resolve_embedding_dim()
        elif embedding_dimension == _DEFAULT_LEGACY_DIMENSION:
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
        self._shard_router = shard_router or self._build_default_router(shard_count)
        self._adapters: dict[int, PgvectorAdapter] = {}
        self._init_lock = asyncio.Lock()
        self._initialized = False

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

    @staticmethod
    def _build_default_router(num_shards: int | None) -> ShardRouter:
        """Build a ShardRouter from ``akosha.config.config.shard_count`` (lazy).

        Defers the ``akosha.storage.sharding`` import until the first
        ``PgvectorWarmStore`` is constructed — that's after the full
        ``akosha.config`` module has finished loading, which sidesteps
        the circular import (config → storage → pgvector_warm_store →
        sharding → config).
        """
        from akosha.storage.sharding import ShardRouter

        return ShardRouter(num_shards=num_shards)

    async def initialize(self) -> None:
        """Initialize pgvector adapters and ensure each shard's collection exists.

        Each shard gets its OWN ``PgvectorAdapter``, and each adapter owns
        an asyncpg pool. With a DSN — which is the only way this store is
        configured — asyncpg's own defaults apply (``min_size=10``,
        ``max_size=10``); the ``min_size=1`` figure belongs to oneiric's
        non-DSN branch. So the shard count multiplies the backend
        connection count by ten: at the default 256 shards that is 2,560
        connections, far past Postgres ``max_connections=100`` and
        pgbouncer's ``default_pool_size=20``. There is no warm-tier
        specific shard-count knob yet; the effective count comes from the
        global ``shard_count`` setting.

        A failure part-way through the loop used to leak every adapter
        already created — their pools stayed open against a store that
        never finished initializing. The adapters are now registered
        BEFORE they are used, and closed before the error propagates, so
        neither the shards that succeeded nor the shard that failed can
        leak its pool.
        """
        async with self._init_lock:
            if self._initialized:
                return
            settings = PgvectorSettings(dsn=self._pg_url)
            try:
                for shard_id in range(self._shard_router.num_shards):
                    adapter = PgvectorAdapter(settings)
                    # Register BEFORE use: if ``init()`` or
                    # ``create_collection()`` fails, the adapter still
                    # owns a pool and ``close()`` must be able to reach
                    # it. ``PgvectorAdapter.cleanup()`` no-ops when the
                    # pool was never created.
                    self._adapters[shard_id] = adapter
                    await adapter.init()
                    await adapter.create_collection(
                        name=_collection_name(shard_id),
                        dimension=self._embedding_dimension,
                        distance_metric=_DISTANCE_METRIC,
                    )
            except BaseException:
                # Close every adapter this loop touched so their pools do
                # not leak. ``close()`` is best-effort per adapter and
                # never raises, so the original exception still propagates.
                # ``BaseException`` because ``asyncio.CancelledError``
                # derives from it and not from ``Exception``: a shutdown
                # in the middle of this loop is exactly the path that
                # must not leave pools open against Postgres.
                try:
                    await self.close()
                except Exception:  # noqa: BLE001, RUF100 - background_task: best-effort pool cleanup while store init unwinds
                    logger.warning(
                        "akosha.pgvector_warm_store.close_failed: the adapters "
                        "this loop touched may still hold a Postgres pool",
                    )
                raise
            self._initialized = True
            logger.info(
                "PgvectorWarmStore initialized (shards=%d, dim=%d)",
                self._shard_router.num_shards,
                self._embedding_dimension,
            )

    async def insert(self, record: WarmRecord) -> None:
        """Insert a WarmRecord into the shard collection for ``record.system_id``.

        Args:
            record: WarmRecord with system_id, conversation_id, summary,
                INT8-quantized embedding, timestamp, metadata.

        Raises:
            ValueError: If ``len(record.embedding) != self._embedding_dimension``.
            RuntimeError: If ``initialize()`` has not been called.
        """
        if not self._initialized:
            raise RuntimeError("PgvectorWarmStore not initialized. Call initialize() first.")

        actual_dim = len(record.embedding)
        if actual_dim != self._embedding_dimension:
            logger.warning(
                "akosha.pgvector_warm_store.dim_mismatch",
                extra={
                    "expected": self._embedding_dimension,
                    "actual": actual_dim,
                    "conversation_id": record.conversation_id,
                },
            )
            raise ValueError(
                f"PgvectorWarmStore.insert: embedding dim mismatch "
                f"(expected {self._embedding_dimension}, got {actual_dim})"
            )

        shard_id = self._shard_router.get_shard(record.system_id)
        adapter = self._adapters[shard_id]
        validate_record_embedding_space(record, self._embedding_space)

        # INT8 quantized values are stored as metadata.quantized=true and
        # converted to float[] on insert. The lossy round-trip is by design
        # (matches the existing DuckDB warm-store INT8 storage contract).
        embedding_floats = [v / 127.0 for v in record.embedding]
        space = self._embedding_space

        doc = VectorDocument(
            id=record.conversation_id,
            metadata={
                "system_id": record.system_id,
                "summary": record.summary,
                "timestamp": record.timestamp.isoformat()
                if hasattr(record.timestamp, "isoformat")
                else str(record.timestamp),
                "quantized": True,
            }
            | dict(record.metadata.items())
            | {"embedding_model": space.model, "embedding_dim": space.dim},
            vector=embedding_floats,
        )
        await adapter.insert(_collection_name(shard_id), [doc])

    async def migrate_embedding_space_metadata(self) -> int:
        """Idempotently record ``embedding_dim`` on legacy pgvector rows.

        Rows written before the embedding-space contract carry no
        ``embedding_dim`` in their metadata. The collection width is
        schema-enforced, so the width is recorded truthfully; the model is
        left absent (unknown) rather than guessed, so a space-filtered
        search excludes legacy rows until they are re-embedded. Re-running
        updates zero rows. Returns the number of rows backfilled.
        """
        if not self._initialized:
            raise RuntimeError("PgvectorWarmStore not initialized. Call initialize() first.")
        updated = 0
        for shard_id, adapter in self._adapters.items():
            table = adapter._qualified_collection(_collection_name(shard_id))
            async with adapter._connection() as conn:
                tag = await conn.execute(
                    f"""
                    UPDATE {table}
                    SET metadata = COALESCE(metadata, '{{}}'::jsonb)
                        || jsonb_build_object('embedding_dim', $1::int)
                    WHERE NOT (COALESCE(metadata, '{{}}'::jsonb) ? 'embedding_dim')
                    """,
                    self._embedding_dimension,
                )
                updated += _updated_row_count(tag)
        return updated

    async def search_similar(
        self,
        query_embedding: list[float],
        system_id: str | None = None,
        limit: int = 10,
        threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        """Search for similar records across all (or one) shard collections.

        Args:
            query_embedding: Query vector.
            system_id: Optional system filter — restricts the search to the
                single shard owning this system_id, AND applies a metadata
                filter for that system within the shard.
            limit: Maximum results per shard (final results are merged and
                truncated to ``limit``).
            threshold: Minimum similarity score (0-1). Applied as a
                post-query cosine-distance filter, mirroring the hot-tier
                pgvector store's contract.

        Returns:
            List of matching records as dicts sorted by similarity.
        """
        if not self._initialized:
            raise RuntimeError("PgvectorWarmStore not initialized. Call initialize() first.")

        target_shards = self._shard_router.get_target_shards(system_id)
        space = self._embedding_space
        filter_expr: dict[str, Any] = {
            "embedding_model": space.model,
            "embedding_dim": space.dim,
        }
        if system_id:
            filter_expr["system_id"] = system_id

        async def _search_one(shard_id: int) -> list[Any]:
            adapter = self._adapters[shard_id]
            return await adapter.search(
                collection=_collection_name(shard_id),
                query_vector=query_embedding,
                limit=limit,
                filter_expr=filter_expr,
                include_vectors=False,
            )

        shard_results = await asyncio.gather(*(_search_one(s) for s in target_shards))
        flat = list(chain.from_iterable(shard_results))

        for r in flat:
            validate_stored_embedding_space(
                space,
                stored_model=r.metadata.get("embedding_model"),
                stored_dim=r.metadata.get("embedding_dim"),
                context=f"pgvector warm record {r.id!r}",
            )

        if threshold is not None:
            max_distance = 1.0 - threshold
            flat = [r for r in flat if r.score <= max_distance]

        flat.sort(key=lambda r: r.score)
        top = flat[:limit]

        return [
            {
                "conversation_id": r.id,
                "score": r.score,
                "system_id": r.metadata.get("system_id"),
                "summary": r.metadata.get("summary"),
                "timestamp": r.metadata.get("timestamp"),
                "embedding_model": r.metadata.get("embedding_model"),
                "embedding_dim": r.metadata.get("embedding_dim"),
                "metadata": {
                    k: v
                    for k, v in r.metadata.items()
                    if k
                    not in (
                        "system_id",
                        "summary",
                        "timestamp",
                        "quantized",
                        "embedding_model",
                        "embedding_dim",
                    )
                },
            }
            for r in top
        ]

    async def get_by_id(
        self, conversation_id: str, *, shard_id: int | None = None
    ) -> dict[str, Any] | None:
        """Retrieve a single conversation by ID.

        Searches across shards in parallel with early-exit on first hit.
        Pass ``shard_id`` to query a single known shard (cheaper — avoids
        the cross-shard fan-out amplification).

        Returns:
            Record dict or None if not found.
        """
        if not self._initialized:
            raise RuntimeError("PgvectorWarmStore not initialized. Call initialize() first.")

        target_shards = [shard_id] if shard_id is not None else list(self._adapters.keys())

        async def _get_one(shard: int) -> list[Any]:
            adapter = self._adapters[shard]
            return await adapter.get(
                _collection_name(shard), [conversation_id], include_vectors=False
            )

        # NOTE (2026-09-27 security review): ``as_completed`` + break-on-
        # first-hit avoids waiting for every shard's primary-key lookup
        # when the row lives on an early shard. Mitigates the
        # unauthenticated-amplification concern of always hitting all
        # 256 shards when only one is needed. Pending tasks are
        # explicitly cancelled on early-exit so the in-flight coros
        # don't keep running pointlessly (and don't show up as
        # "task exception was never retrieved" warnings in tests).
        tasks = [
            asyncio.create_task(_get_one(s), name=f"pgvector-warm-get-{s}") for s in target_shards
        ]
        try:
            for coro in asyncio.as_completed(tasks):
                docs = await coro
                if docs:
                    doc = docs[0]
                    validate_stored_embedding_space(
                        self._embedding_space,
                        stored_model=doc.metadata.get("embedding_model"),
                        stored_dim=doc.metadata.get("embedding_dim"),
                        context=f"pgvector warm record {doc.id!r}",
                    )
                    return {
                        "conversation_id": doc.id,
                        "system_id": doc.metadata.get("system_id"),
                        "summary": doc.metadata.get("summary"),
                        "timestamp": doc.metadata.get("timestamp"),
                        "embedding_model": doc.metadata.get("embedding_model"),
                        "embedding_dim": doc.metadata.get("embedding_dim"),
                        "metadata": {
                            k: v
                            for k, v in doc.metadata.items()
                            if k
                            not in (
                                "system_id",
                                "summary",
                                "timestamp",
                                "quantized",
                                "embedding_model",
                                "embedding_dim",
                            )
                        },
                    }
            return None
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            # Drain cancellations so the loop's "Task exception was
            # never retrieved" warning doesn't fire on shutdown.
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def delete(self, conversation_id: str, *, shard_id: int | None = None) -> None:
        """Delete a conversation by ID.

        With no ``shard_id``, fans out across shards in parallel with
        early-exit on first hit. Pass ``shard_id`` to delete from a single
        known shard (cheaper — avoids the cross-shard fan-out).
        """
        if not self._initialized:
            raise RuntimeError("PgvectorWarmStore not initialized. Call initialize() first.")

        target_shards = [shard_id] if shard_id is not None else list(self._adapters.keys())

        async def _delete_one(shard: int) -> bool:
            adapter = self._adapters[shard]
            # pgvector's delete returns the count of removed rows; treat
            # any positive count as a hit. The remaining shards share no
            # primary-key namespace, so first-hit is safe to stop on.
            removed = await adapter.delete(_collection_name(shard), [conversation_id])
            return bool(removed)

        # Same early-exit pattern as get_by_id: schedule every shard,
        # break on first hit, cancel the rest. See get_by_id for the
        # security rationale (2026-09-27 review).
        tasks = [
            asyncio.create_task(_delete_one(s), name=f"pgvector-warm-delete-{s}")
            for s in target_shards
        ]
        try:
            for coro in asyncio.as_completed(tasks):
                if await coro:
                    return
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    async def close(self) -> None:
        """Close all pgvector adapter connections.

        Best-effort per adapter: one adapter failing to clean up must not
        leave the others' pools open. ``BaseException`` is caught because
        a cancellation raised inside one adapter's ``cleanup()`` must not
        abort the loop and strand the remaining shards' pools.
        """
        for shard_id, adapter in self._adapters.items():
            try:
                await adapter.cleanup()
            except BaseException as e:  # noqa: BLE001, RUF100 - background_task: per-shard pool cleanup is best-effort and must not strand other shards  # pragma: no cover - cleanup best-effort
                # NOTE (2026-09-27 security review): str(e) may contain
                # the connection DSN — redact before logging.
                logger.warning(
                    "akosha.pgvector_warm_store.cleanup_failed",
                    extra={
                        "shard_id": shard_id,
                        "error_type": type(e).__name__,
                        "error": _redact_dsn(str(e), self._pg_url),
                    },
                )
        self._adapters.clear()
        self._initialized = False
        logger.info("PgvectorWarmStore closed")
