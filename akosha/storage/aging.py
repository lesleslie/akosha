"""Tier aging service: Hot->Warm->Cold data migration."""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

import numpy as np

from akosha.json_utils import coerce_json_object
from akosha.processing.embedding_dim import resolve_embedding_dim

if TYPE_CHECKING:
    from akosha.storage.hot_store import HotStore
    from akosha.storage.warm_store import WarmStore

logger = logging.getLogger(__name__)

#: ``task_class`` vocabulary for rows in the shared ``conversations`` table.
#: Span/trace rows carry span task classes (e.g. ``"mcp_tool_call"``); memory
#: rows pushed by Session-Buddy carry :data:`TASK_CLASS_SESSION_MEMORY`.
TASK_CLASS_MCP_TOOL_CALL = "mcp_tool_call"
TASK_CLASS_SESSION_MEMORY = "session_memory"

#: Byte-accounting inputs for :func:`estimate_bytes_freed_per_record`.
AVG_CONTENT_BYTES = 2 * 1024
AVG_SUMMARY_BYTES = 500
FLOAT_EMBEDDING_BYTES_PER_DIM = 4
INT8_EMBEDDING_BYTES_PER_DIM = 1


def estimate_bytes_freed_per_record(embedding_dim: int) -> int:
    """Estimate bytes freed per hot->warm record at ``embedding_dim``.

    The hot record holds the full content plus a FLOAT embedding; the warm
    record holds a summary plus an INT8 embedding of the same width. A flat
    constant was accurate only for the legacy 384-wide schema and
    under-reported at the fleet width.
    """
    if embedding_dim < 0:
        raise ValueError(f"embedding_dim must be non-negative, got {embedding_dim}")
    return (
        AVG_CONTENT_BYTES
        + FLOAT_EMBEDDING_BYTES_PER_DIM * embedding_dim
        - INT8_EMBEDDING_BYTES_PER_DIM * embedding_dim
        - AVG_SUMMARY_BYTES
    )


def _resolve_embedding_width() -> int:
    """Resolve the active backend's embedding width via the shared contract."""
    from akosha.processing.embeddings import get_embedding_service

    return resolve_embedding_dim(get_embedding_service())


@dataclass
class MigrationStats:
    """Statistics for tier migration."""

    records_migrated: int = 0
    bytes_freed: int = 0
    errors: int = 0
    start_time: datetime | None = None
    end_time: datetime | None = None


class AgingService:
    """Service for migrating data between storage tiers."""

    def __init__(
        self,
        hot_store: HotStore,
        warm_store: WarmStore,
        *,
        embedding_dim: int | None = None,
    ) -> None:
        """Initialize aging service.

        Args:
            hot_store: Hot store instance (source)
            warm_store: Warm store instance (destination)
            embedding_dim: Optional explicit embedding width for byte
                accounting. When omitted, the width is resolved from the
                active embedding backend via
                :func:`akosha.processing.embedding_dim.resolve_embedding_dim`.
        """
        self.hot_store = hot_store
        self.warm_store = warm_store
        self._embedding_dim = embedding_dim
        logger.info("Aging service initialized")

    def _bytes_per_record(self) -> int:
        """Bytes freed per record at the resolved (or configured) width."""
        width = (
            self._embedding_dim if self._embedding_dim is not None else _resolve_embedding_width()
        )
        return estimate_bytes_freed_per_record(width)

    async def migrate_hot_to_warm(
        self,
        cutoff_days: int = 7,
        task_class: str | None = None,
    ) -> MigrationStats:
        """Migrate records from hot to warm tier.

        For records older than cutoff_days:
            1. Compress embedding: FLOAT[N] -> INT8[N]
            2. Generate 3-sentence summary
            3. Insert into warm store
            4. Verify checksum
            5. Delete from hot store

        Args:
            cutoff_days: Migrate records older than this many days.
            task_class: Optional filter on the metadata JSON ``task_class``
                field (REQ-FEED-001). When set, only rows whose top-level
                ``metadata.task_class`` (memory rows) or nested
                ``metadata.attributes.task_class`` (span rows) matches are
                migrated; when ``None``, the migration is unfiltered
                (backward-compatible).

        Returns:
            Migration statistics
        """
        start_time = datetime.now(UTC)
        stats = MigrationStats(start_time=start_time)
        # Naive UTC, not an aware datetime: DuckDB ``TIMESTAMP`` columns
        # store naive wall-clock values and the substrate's insert path
        # normalises to naive UTC, but a tz-aware value bound as a query
        # PARAMETER is shifted to the session's local time instead. An
        # aware cutoff therefore compares against the stored value with
        # the local UTC offset applied -- an eight-hour error in Pacific
        # time, which is exactly the size of the boundary this cutoff
        # draws.
        cutoff_date = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=cutoff_days)

        scope = f"task_class={task_class} " if task_class else "all-task_classes "
        logger.info(f"Starting hot->warm migration for {scope}records older than {cutoff_date}")

        # Get records to migrate
        records_to_migrate = await self._get_eligible_records(cutoff_date, task_class=task_class)
        total_records = len(records_to_migrate)

        if total_records == 0:
            logger.info("No records eligible for migration")
            stats.end_time = datetime.now(UTC)
            return stats

        logger.info(f"Found {total_records} records eligible for migration")

        bytes_per_record = self._bytes_per_record()

        # Feature flag for batch migration (default: true)
        use_batch_migration = os.getenv("USE_BATCH_MIGRATION", "true").lower() == "true"

        if use_batch_migration:
            # Batch processing: 20-50x faster than sequential
            return await self._migrate_batch(
                records_to_migrate,
                stats,
                start_time,
                bytes_per_record=bytes_per_record,
            )

        # Sequential processing (legacy, for comparison)
        for idx, hot_record in enumerate(records_to_migrate, 1):
            try:
                # Step 1: Compress embedding (FLOAT -> INT8)
                compressed_embedding = await self._quantize_embedding(hot_record["embedding"])

                # Step 2: Generate summary
                summary = await self._generate_summary(hot_record["content"])

                # Step 3: Insert into warm store
                from akosha.models import WarmRecord

                warm_record = WarmRecord(
                    system_id=hot_record["system_id"],
                    conversation_id=hot_record["conversation_id"],
                    embedding=compressed_embedding,
                    summary=summary,
                    timestamp=hot_record["timestamp"],
                    metadata=hot_record["metadata"],
                    embedding_model=hot_record.get("embedding_model"),
                    embedding_dim=hot_record.get("embedding_dim"),
                )
                await self.warm_store.insert(warm_record)

                # Step 4: Verify integrity (checksum comparison)
                hot_checksum = hot_record.get("content_hash", "")
                if hot_checksum:
                    warm_checksum = self._compute_checksum(summary)
                    if not self._verify_checksum_compatibility(hot_checksum, warm_checksum):
                        logger.warning(
                            f"Checksum mismatch for {hot_record['conversation_id']}, "
                            "continuing anyway"
                        )

                # Step 5: Delete from hot store
                await self._delete_from_hot_store(hot_record["conversation_id"])

                stats.records_migrated += 1

                # Approximate bytes freed: full content + FLOAT embedding
                # minus the warm INT8 embedding and summary, at the resolved width.
                stats.bytes_freed += bytes_per_record

                # Log progress every 100 records
                if idx % 100 == 0:
                    logger.info(f"Migration progress: {idx}/{total_records} records")

            except Exception as e:  # noqa: BLE001, RUF100 - background_task: per-record migration failure increments stats and continues
                stats.errors += 1
                logger.error(
                    f"Failed to migrate record {hot_record.get('conversation_id', 'unknown')}: {e}"
                )

        stats.end_time = datetime.now(UTC)
        duration = (stats.end_time - start_time).total_seconds()

        logger.info(
            f"Migration complete: {stats.records_migrated} records migrated, "
            f"{stats.errors} errors, {stats.bytes_freed / 1024 / 1024:.2f} MB freed "
            f"in {duration:.2f}s"
        )

        return stats

    async def _migrate_batch(
        self,
        records_to_migrate: list[dict[str, Any]],
        stats: MigrationStats,
        start_time: datetime,
        batch_size: int = 1000,
        bytes_per_record: int | None = None,
    ) -> MigrationStats:
        """Batch migration with vectorized operations and parallel processing.

        Performance optimizations:
        - Vectorized embedding quantization (numpy)
        - Parallel summary generation (asyncio.gather)
        - Batch insert/delete operations

        Args:
            records_to_migrate: List of hot records to migrate
            stats: Migration statistics tracker
            start_time: Migration start time
            batch_size: Records per batch (default: 1000)
            bytes_per_record: Optional byte-accounting estimate per record.
                Defaults to the value derived from the resolved width.

        Returns:
            Updated migration statistics
        """
        from akosha.models import WarmRecord

        if bytes_per_record is None:
            bytes_per_record = self._bytes_per_record()

        total_records = len(records_to_migrate)
        logger.info(f"Starting batch migration: {total_records} records in batches of {batch_size}")

        # Process in batches
        for batch_start in range(0, total_records, batch_size):
            batch_end = min(batch_start + batch_size, total_records)
            batch = records_to_migrate[batch_start:batch_end]

            logger.debug(f"Processing batch {batch_start // batch_size + 1}: {len(batch)} records")

            try:
                # Step 1: Vectorized batch quantization (10-100x faster than sequential)
                all_embeddings = np.array([r["embedding"] for r in batch], dtype=np.float32)

                # Scale embeddings to [-127, 126] range for INT8
                # Calculate max absolute value per embedding for proper scaling
                max_vals = np.max(np.abs(all_embeddings), axis=1, keepdims=True)
                # Avoid division by zero
                max_vals = np.where(max_vals == 0, 1.0, max_vals)

                # Scale, clip, and convert to INT8
                scaled_embeddings = all_embeddings * (127.0 / max_vals)
                scaled_embeddings = np.clip(scaled_embeddings, -127, 126).astype(np.int8)

                # Convert to list of lists for WarmRecord
                compressed_embeddings = [emb.tolist() for emb in scaled_embeddings]

                # Step 2: Parallel summary generation (concurrent with asyncio.gather)
                summaries = await asyncio.gather(
                    *[self._generate_summary(record["content"]) for record in batch]
                )

                # Step 3: Create WarmRecord objects in batch
                warm_records = [
                    WarmRecord(
                        system_id=batch[i]["system_id"],
                        conversation_id=batch[i]["conversation_id"],
                        embedding=compressed_embeddings[i],
                        summary=summaries[i],
                        timestamp=batch[i]["timestamp"],
                        metadata=batch[i]["metadata"],
                        embedding_model=batch[i].get("embedding_model"),
                        embedding_dim=batch[i].get("embedding_dim"),
                    )
                    for i in range(len(batch))
                ]

                # Step 4: Batch insert to warm store
                await self.warm_store.insert_batch(warm_records)

                # Step 5: Batch delete from hot store
                conversation_ids = [r["conversation_id"] for r in batch]
                await self._delete_batch_from_hot_store(conversation_ids)

                # Update stats
                stats.records_migrated += len(batch)
                stats.bytes_freed += len(batch) * bytes_per_record  # Approximate bytes freed

                # Log progress
                if batch_end % 5000 == 0 or batch_end == total_records:
                    logger.info(f"Migration progress: {batch_end}/{total_records} records")

            except Exception as e:  # noqa: BLE001, RUF100 - background_task: batch migration failure increments stats and continues
                stats.errors += len(batch)
                logger.error(f"Batch migration failed for records {batch_start}-{batch_end}: {e}")

        stats.end_time = datetime.now(UTC)
        duration = (stats.end_time - start_time).total_seconds()

        logger.info(
            f"Batch migration complete: {stats.records_migrated} records migrated, "
            f"{stats.errors} errors, {stats.bytes_freed / 1024 / 1024:.2f} MB freed "
            f"in {duration:.2f}s ({stats.records_migrated / duration:.1f} records/sec)"
        )

        return stats

    async def _get_eligible_records(
        self,
        cutoff_date: datetime,
        task_class: str | None = None,
    ) -> list[dict[str, Any]]:
        """Get records older than cutoff date from hot store.

        Args:
            cutoff_date: Cutoff datetime for migration eligibility.
            task_class: Optional ``task_class`` JSON-path filter
                (REQ-FEED-001). Matches memory rows carrying top-level
                ``metadata.task_class`` and span rows carrying
                ``metadata.attributes.task_class`` (the same two shapes
                ``HotStore.query_traces`` filters on). When ``None``, no
                filter is applied (backward-compatible).

        Returns:
            List of hot records ready for migration
        """
        if not self.hot_store.conn:
            raise RuntimeError("Hot store not initialized")

        # Query records older than cutoff date. When task_class is
        # supplied, narrow to the metadata JSON paths so the memory and
        # trace streams can be aged at different rates.
        # ``json_extract_string`` is used rather than ``->>`` to match
        # ``HotStore.query_traces`` and avoid DuckDB's JSON-type cast bug
        # when the predicate is ANDed with other WHERE conditions.
        if task_class:
            sql = """
                SELECT
                    system_id,
                    conversation_id,
                    content,
                    embedding,
                    timestamp,
                    metadata,
                    content_hash,
                    embedding_model,
                    embedding_dim
                FROM conversations
                WHERE timestamp < ?
                  AND (
                      json_extract_string(metadata, '$.task_class') = ?
                      OR json_extract_string(metadata, '$.attributes.task_class') = ?
                  )
                ORDER BY timestamp ASC
            """
            params: list[Any] = [cutoff_date, task_class, task_class]
        else:
            sql = """
                SELECT
                    system_id,
                    conversation_id,
                    content,
                    embedding,
                    timestamp,
                    metadata,
                    content_hash,
                    embedding_model,
                    embedding_dim
                FROM conversations
                WHERE timestamp < ?
                ORDER BY timestamp ASC
            """
            params = [cutoff_date]

        result = self.hot_store.conn.execute(sql, params).fetchall()

        records: list[dict[str, Any]] = []
        for row in result:
            # Older hot tables (and mocked rows in tests) may carry only the
            # original seven columns; the space pair is then unknown and the
            # warm store stamps its own active pair on the migrated row.
            embedding_model = row[7] if len(row) > 7 else None
            embedding_dim = row[8] if len(row) > 8 else None
            records.append(
                {
                    "system_id": row[0],
                    "conversation_id": row[1],
                    "content": row[2],
                    "embedding": row[3],
                    "timestamp": row[4],
                    # DuckDB returns a JSON column as TEXT, not as a mapping.
                    # ``WarmRecord.metadata`` is typed ``dict[str, Any]``, so
                    # the raw value raised a pydantic ValidationError inside
                    # ``_migrate_batch`` -- which swallowed it per batch. The
                    # migration reported ``errors=1`` in a log line and moved
                    # nothing, leaving the warm tier (and therefore the cold
                    # tier's only source) permanently empty.
                    "metadata": coerce_json_object(row[5]),
                    "content_hash": row[6],
                    "embedding_model": embedding_model,
                    "embedding_dim": embedding_dim,
                }
            )
        return records

    async def _quantize_embedding(self, float_embedding: list[float]) -> list[int]:
        """Quantize float embedding to INT8 (legacy ``list[int]`` return).

        Kept for backward compatibility with ``WarmRecord.embedding: list[int]``.
        New callers should use the module-level :func:`quantize_embedding`
        which returns a :class:`QuantizedVector` carrying the persisted
        scale factor — :func:`dequantize` needs the scale to invert.

        Args:
            float_embedding: FLOAT embedding

        Returns:
            INT8 quantized values clipped to ``[-127, 127]``.
        """
        q = quantize_embedding(float_embedding)
        return list(q.values)

    async def _generate_summary(self, content: str) -> str:
        """Generate 3-sentence extractive summary.

        TODO: Implement proper summarization:
            - Use extractive summarization (TextRank, LexRank)
            - Or abstractive (transformer model)
            - Ensure exactly 3 sentences
            - Preserve key information

        Args:
            content: Full content to summarize

        Returns:
            3-sentence summary
        """
        # Placeholder: return first 3 sentences
        sentences = [s.strip() for s in content.split(".") if s.strip()]
        if len(sentences) <= 3:
            return ". ".join(sentences)
        return ". ".join(sentences[:3])

    def _compute_checksum(self, content: str) -> str:
        """Compute SHA-256 checksum for verification.

        Args:
            content: Content to hash

        Returns:
            Hexadecimal checksum
        """
        import hashlib

        return hashlib.sha256(content.encode("utf-8")).hexdigest()

    def _verify_checksum_compatibility(self, hot_checksum: str, warm_checksum: str) -> bool:
        """Verify that warm record is derived from hot record.

        Note: Checksums won't match exactly (content vs summary),
        but we can verify format and prefix compatibility.

        Args:
            hot_checksum: Original hot store checksum
            warm_checksum: Warm store summary checksum

        Returns:
            True if checksums are compatible
        """
        # Placeholder: basic format validation
        # In production, this might verify:
        # - Both are valid SHA-256 hex strings
        # - Same system_id prefix in hash
        # - Compatible timestamp ranges
        return len(hot_checksum) == len(warm_checksum) == 64

    async def _delete_from_hot_store(self, conversation_id: str) -> None:
        """Delete migrated record from hot store.

        Args:
            conversation_id: Conversation ID to delete
        """
        if not self.hot_store.conn:
            raise RuntimeError("Hot store not initialized")

        self.hot_store.conn.execute(
            "DELETE FROM conversations WHERE conversation_id = ?",
            [conversation_id],
        )

    async def _delete_batch_from_hot_store(self, conversation_ids: list[str]) -> None:
        """Delete migrated records from hot store in batch.

        Args:
            conversation_ids: List of conversation IDs to delete
        """
        if not self.hot_store.conn:
            raise RuntimeError("Hot store not initialized")

        if not conversation_ids:
            return

        # Batch delete using executemany
        self.hot_store.conn.executemany(
            "DELETE FROM conversations WHERE conversation_id = ?",
            [(cid,) for cid in conversation_ids],
        )

        logger.debug(f"Deleted {len(conversation_ids)} records from hot store")

    async def get_migration_stats(self) -> dict[str, int]:
        """Get current statistics about tier sizes.

        Returns:
            Dictionary with record counts for each tier
        """
        hot_count = 0
        warm_count = 0

        if self.hot_store.conn:
            result = self.hot_store.conn.execute("SELECT COUNT(*) FROM conversations").fetchone()
            hot_count = result[0] if result else 0

        if self.warm_store.conn:
            result = self.warm_store.conn.execute("SELECT COUNT(*) FROM conversations").fetchone()
            warm_count = result[0] if result else 0

        return {
            "hot_records": hot_count,
            "warm_records": warm_count,
        }


# ---------------------------------------------------------------------------
# INT8 quantization (audit H3 fix)
# ---------------------------------------------------------------------------
# The legacy `_quantize_embedding` returned ``int(v * 127)`` which:
#   - produced values outside the INT8 signed range (no clipping)
#   - used a fixed scale of 127 instead of normalizing to max(abs),
#     so two semantically similar vectors with different magnitudes
#     produced wildly different INT8 fingerprints
#   - threw away the scale factor, making round-trip dequantization
#     impossible
# The fix below normalizes by max-abs (so values fit INT8 cleanly),
# clips to [-127, 127], and persists the scale so callers can invert.


class QuantizedVector(NamedTuple):
    """An INT8-quantized embedding plus the scale needed to invert it.

    ``scale = 127 / max(abs(original))``. Dequantization is
    ``[v / scale for v in values]``. ``scale == 1.0`` is the sentinel
    for the all-zero edge case (where max-abs is 0 and the divisor
    would be undefined).
    """

    values: list[int]
    scale: float


def quantize_embedding(embedding: list[float]) -> QuantizedVector:
    """Quantize a float embedding to INT8 with clipping + scale persistence.

    Edge cases:
    - Empty embedding → ``QuantizedVector([], scale=1.0)``.
    - All-zero embedding → ``QuantizedVector([0] * n, scale=1.0)``; the
      sentinel scale is the only one that lets the caller round-trip
      back to all zeros without a divide-by-zero.
    """
    if not embedding:
        return QuantizedVector(values=[], scale=1.0)
    max_abs = max(abs(v) for v in embedding)
    if max_abs == 0.0:
        return QuantizedVector(values=[0] * len(embedding), scale=1.0)
    scale = 127.0 / max_abs
    values = [max(-127, min(127, round(v * scale))) for v in embedding]
    return QuantizedVector(values=values, scale=scale)


def dequantize(q: QuantizedVector) -> list[float]:
    """Reverse :func:`quantize_embedding` using the persisted scale."""
    return [v / q.scale for v in q.values]
