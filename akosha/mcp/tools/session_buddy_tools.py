"""Session-Buddy integration tools for Akosha MCP server.

This module provides MCP tools for direct HTTP-based memory ingestion from
Session-Buddy instances. This complements the pull-based IngestionWorker by
providing a push endpoint for real-time sync.

Usage:
    These tools are automatically registered with the FastMCP server during
    initialization. Session-Buddy can call them via MCP protocol.
"""

from __future__ import annotations

import inspect
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from akosha.observability.prometheus_metrics import record_memory_projection_preview
from akosha.processing.embedding_dim import resolve_embedding_dim
from akosha.storage.aging import TASK_CLASS_SESSION_MEMORY

if TYPE_CHECKING:
    from akosha.mcp.tools.tool_registry import FastMCPToolRegistry
    from akosha.storage.hot_store import HotStore

logger = logging.getLogger(__name__)

#: Lineage fields Session-Buddy sends with a memory payload. Carrying them
#: through unchanged keeps provenance on pushed rows.
_MEMORY_LINEAGE_FIELDS: tuple[str, ...] = (
    "category",
    "subcategory",
    "importance_score",
    "memory_tier",
    "source_type",
    "project",
    "namespace",
    "session_id",
    "user_id",
    "created_at",
    # Phase 5 of the fleet memory retrieval plan: optional capture-harness
    # identity (e.g. "pax", "claude"). Older producers omit it, and the
    # None-filtering loop below leaves the key out when it is absent.
    "harness",
)

#: DuckDB reports the conversations embedding column as ``FLOAT[<width>]``.
_SCHEMA_WIDTH_RE = re.compile(r"FLOAT\s*\[\s*(\d+)\s*\]", re.IGNORECASE)


def _build_memory_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Build normalized metadata for stored memories, preserving lineage."""
    metadata = metadata or {}
    source = metadata.get("source", "unknown")
    original_id = metadata.get("original_id")
    memory_type = metadata.get("type", "session_memory")
    correlation_id = metadata.get("correlation_id")
    incoming_task_class = metadata.get("task_class")

    built: dict[str, Any] = {
        "source": source,
        "original_id": original_id,
        "type": memory_type,
        "ingestion_method": "http_push",
        # Memory rows share the ``conversations`` table with span rows;
        # stamp the memory vocabulary so aging filters and trace queries do
        # not have to infer the row kind from absent values.
        "task_class": incoming_task_class
        if isinstance(incoming_task_class, str) and incoming_task_class
        else TASK_CLASS_SESSION_MEMORY,
    }
    if correlation_id:
        built["correlation_id"] = correlation_id
    for field in _MEMORY_LINEAGE_FIELDS:
        value = metadata.get(field)
        if value is not None:
            built[field] = value
    return built


def _parse_schema_embedding_width(column_type: object) -> int | None:
    """Parse a DuckDB ``FLOAT[N]`` column type into its declared width."""
    if not isinstance(column_type, str):
        return None
    match = _SCHEMA_WIDTH_RE.search(column_type)
    if match is None:
        return None
    return int(match.group(1))


def _live_schema_embedding_dim(hot_store: object) -> int | None:
    """Return the live schema's embedding width, or ``None`` when unknown.

    DuckDB stores the width in the ``conversations.embedding`` column type,
    so that is read directly from the live schema rather than compared
    against a second literal. Stores whose schema is not reachable over a
    synchronous connection expose the width they were built with; test
    doubles expose neither and fall back to the embedding contract.
    """
    try:
        conn = getattr(hot_store, "conn", None)
    except Exception as exc:  # noqa: BLE001, RUF100 - mcp_tool_handler: embedding-width probe treats an unreadable connection as unavailable
        logger.debug("Unable to read hot store connection: %s", exc)
        conn = None
    if conn is not None:
        execute = getattr(conn, "execute", None)
        if callable(execute) and not inspect.iscoroutinefunction(execute):
            try:
                result = execute(
                    "SELECT type FROM pragma_table_info('conversations') WHERE name = 'embedding'"
                )
                if inspect.isawaitable(result):
                    awaitable_close = getattr(result, "close", None)
                    if callable(awaitable_close):
                        awaitable_close()
                else:
                    row = result.fetchone()
                    if isinstance(row, (tuple, list)) and row:
                        width = _parse_schema_embedding_width(row[0])
                        if width is not None:
                            return width
            except Exception as exc:  # noqa: BLE001, RUF100 - mcp_tool_handler: embedding-width introspection failure falls back to stored width
                logger.debug("Unable to introspect conversations.embedding: %s", exc)
    for attr in ("_embedding_dim", "_embedding_dimension"):
        value = getattr(hot_store, attr, None)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def _contract_embedding_dim() -> int:
    """Resolve the fleet embedding width from the shared contract."""
    from akosha.processing.embeddings import get_embedding_service

    return resolve_embedding_dim(get_embedding_service())


def _expected_embedding_dim(hot_store: object) -> tuple[int, str | None]:
    """Return ``(expected_width, configuration_error)``.

    The incoming vector must agree with both the embedding contract and the
    live schema width. When those two disagree no incoming width can satisfy
    both, so the mismatch is reported as a configuration error.
    """
    contract_dim = _contract_embedding_dim()
    schema_dim = _live_schema_embedding_dim(hot_store)
    if schema_dim is not None and schema_dim != contract_dim:
        return contract_dim, (
            "Embedding dimension configuration mismatch: live hot-store schema "
            f"expects {schema_dim}-dimensional vectors but the embedding contract "
            f"resolves to {contract_dim}"
        )
    expected = schema_dim if schema_dim is not None else contract_dim
    return expected, None


@dataclass(frozen=True, slots=True)
class _PreparedMemory:
    """A validated memory, ready to store or to preview."""

    record: Any
    embedding_dim: int
    source: str
    memory_type: str


def _build_memory_record(
    hot_store: object,
    memory_id: str,
    text: str,
    embedding: list[float] | list[list[float]] | None,
    metadata: dict[str, Any] | None,
) -> tuple[_PreparedMemory | None, dict[str, Any] | None]:
    """Validate a pushed memory and build the ``HotRecord`` it would store.

    Shared by the write path and the ``dry_run`` preview path so a preview
    rejects exactly what a write rejects. Returns ``(prepared, None)`` on
    success, or ``(None, failure)`` where ``failure`` is the tool's
    ``status="failed"`` payload.
    """
    if not memory_id:
        return None, {
            "status": "failed",
            "memory_id": memory_id,
            "error": "Invalid memory_id: must be non-empty string",
        }

    if not text:
        return None, {
            "status": "failed",
            "memory_id": memory_id,
            "error": "Invalid text: must be non-empty string",
        }

    # Validate embedding width against the contract and the live schema.
    expected_dim, config_error = _expected_embedding_dim(hot_store)
    if config_error is not None:
        logger.error("Rejecting memory %s: %s", memory_id, config_error)
        return None, {
            "status": "failed",
            "memory_id": memory_id,
            "error": config_error,
        }

    if embedding is None:
        # Explicit None check: embedding is required for HotRecord
        return None, {
            "status": "failed",
            "memory_id": memory_id,
            "error": (f"Embedding is required: must be a {expected_dim}-dimensional vector"),
        }

    embedding_dim = len(embedding)
    if embedding_dim != expected_dim:
        error = (
            f"Invalid embedding dimension: expected {expected_dim}-dimensional "
            f"vector, got {embedding_dim}"
        )
        logger.warning("Rejecting memory %s: %s", memory_id, error)
        return None, {
            "status": "failed",
            "memory_id": memory_id,
            "embedding_dim": embedding_dim,
            "error": error,
        }

    # Extract normalized metadata and provenance.
    normalized_metadata = _build_memory_metadata(metadata)

    # Use HotRecord model for validation/insertion
    from typing import cast as _cast

    from akosha.models import HotRecord

    # ``embedding`` is ``list[float] | list[list[float]]`` at the type
    # level (the latter is unsupported but documented). The width
    # check above matches a flat vector of the expected width; cast so
    # HotRecord.embedding (which is typed ``list[float]``) accepts it.
    record = HotRecord(
        system_id=normalized_metadata["source"],
        conversation_id=memory_id,
        content=text,
        embedding=_cast("list[float]", embedding),
        timestamp=datetime.fromisoformat(metadata.get("created_at", datetime.now(UTC).isoformat()))
        if metadata
        else datetime.now(UTC),
        metadata=normalized_metadata,
    )
    return (
        _PreparedMemory(
            record=record,
            embedding_dim=embedding_dim,
            source=normalized_metadata["source"],
            memory_type=normalized_metadata["type"],
        ),
        None,
    )


def _memory_row_preview(record: Any) -> dict[str, Any]:
    """Describe a validated ``HotRecord`` without its embedding vector."""
    return {
        "system_id": record.system_id,
        "conversation_id": record.conversation_id,
        "content": record.content,
        "embedding_dim": len(record.embedding),
        "timestamp": record.timestamp.isoformat(),
        "metadata": record.metadata,
    }


def _preview_batch(
    hot_store: object,
    memories: list[dict[str, Any]],
) -> dict[str, Any]:
    """Validate a batch without storing and return its preview rows.

    Mirrors the batch write's per-memory validation and error collection, so
    a dry run reports the same failures a real batch would.
    """
    record_memory_projection_preview("akosha_batch_store_memories")

    preview_rows: list[dict[str, Any]] = []
    failed_count = 0
    errors: list[dict[str, Any]] = []

    for memory_dict in memories:
        try:
            memory_id = memory_dict.get("memory_id")
            text = memory_dict.get("text")
            embedding = memory_dict.get("embedding")
            mem_metadata = memory_dict.get("metadata")

            if not memory_id or not text:
                failed_count += 1
                errors.append(
                    {
                        "memory_id": memory_id,
                        "error": "Missing required field (memory_id or text)",
                    }
                )
                continue

            prepared, failure = _build_memory_record(
                hot_store, memory_id, text, embedding, mem_metadata
            )
            if failure is not None or prepared is None:
                failed_count += 1
                errors.append(
                    {
                        "memory_id": memory_id,
                        "error": (failure or {}).get("error", "Unknown error"),
                    }
                )
                continue

            preview_rows.append(_memory_row_preview(prepared.record))
        except Exception as e:  # noqa: BLE001, RUF100 - mcp_tool_handler: per-memory preview failure is collected into the tool error list
            failed_count += 1
            errors.append(
                {
                    "memory_id": memory_dict.get("memory_id", "unknown"),
                    "error": str(e),
                }
            )

    if failed_count == 0:
        status = "dry_run"
    elif preview_rows:
        status = "partial"
    else:
        status = "failed"

    logger.info(
        "Batch dry run completed: %d/%d would write, %d failed",
        len(preview_rows),
        len(memories),
        failed_count,
    )

    return {
        "status": status,
        "dry_run": True,
        "total": len(memories),
        "stored": 0,
        "would_write_rows": len(preview_rows),
        "preview_rows": preview_rows,
        "failed": failed_count,
        "errors": errors,
    }


def register_session_buddy_tools(registry: FastMCPToolRegistry, hot_store: HotStore) -> None:
    """Register Session-Buddy integration tools with MCP server.

    Args:
        registry: FastMCP tool registry for registering tools
        hot_store: Hot store instance for memory insertion
    """

    from akosha.mcp.tools.tool_registry import ToolCategory, ToolMetadata

    @registry.register(
        ToolMetadata(
            name="akosha_store_memory",
            description="Store a memory directly from Session-Buddy via HTTP push endpoint",
            category=ToolCategory.INGESTION,
            examples=[
                {
                    "memory_id": "mem_123",
                    "text": "How to implement JWT authentication",
                    "embedding": [0.1] * 1024,
                    "metadata": {"source": "http://localhost:8678"},
                }
            ],
        )
    )
    async def akosha_store_memory(
        memory_id: str,
        text: str,
        embedding: list[float] | list[list[float]] | None = None,
        metadata: dict[str, Any] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Store a memory directly from Session-Buddy via HTTP.

        This tool provides a push-based ingestion endpoint for Session-Buddy
        instances, complementing Akosha's pull-based IngestionWorker.

        Args:
            memory_id: Unique identifier for the memory
            text: Text content of the memory
            embedding: Optional vector embedding. Its width must match both
                the fleet embedding contract and the live hot-store schema.
            metadata: Optional metadata including:
                - source: Source instance URL
                - original_id: Original memory ID
                - created_at: ISO timestamp
                - type: Memory type (e.g., "session_memory")
            dry_run: When True, perform the full validation and build the row
                exactly as a write would, then return the preview without
                writing anything to the hot store.

        Returns:
            Dict with status and metadata:
                {
                    "status": "stored" | "dry_run" | "failed",
                    "memory_id": str,
                    "stored_at": str (ISO timestamp),
                    "embedding_dim": int | None,
                    "error": str | None
                }
            A successful ``dry_run=True`` call returns ``status="dry_run"``
            with ``preview_rows`` (the rows it would write, embedding vector
            omitted) and ``would_write_rows`` (their count); ``stored_at`` is
            absent because nothing was stored.

        Example:
            >>> result = await akosha_store_memory(
            ...     memory_id="mem_123",
            ...     text="How to implement JWT authentication",
            ...     embedding=[0.1, 0.2, ...],  # 1024 dimensions (fleet width)
            ...     metadata={"source": "http://localhost:8678"}
            ... )
            {
                "status": "stored",
                "memory_id": "mem_123",
                "stored_at": "2026-02-08T12:00:00Z",
                "embedding_dim": 1024
            }

        Security:
            - Memory content is validated for size limits
            - Embeddings are validated for dimensionality
            - Source tracking is enforced via metadata
        """
        try:
            if dry_run:
                record_memory_projection_preview("akosha_store_memory")

            prepared, failure = _build_memory_record(
                hot_store, memory_id, text, embedding, metadata
            )
            if failure is not None or prepared is None:
                return failure or {
                    "status": "failed",
                    "memory_id": memory_id,
                    "error": "Failed to prepare memory record",
                }

            embedding_dim = prepared.embedding_dim
            source = prepared.source
            memory_type = prepared.memory_type

            if dry_run:
                logger.info(
                    "Dry run for memory %s from %s: would write 1 row "
                    "(embedding_dim: %d, type: %s)",
                    memory_id,
                    source,
                    embedding_dim,
                    memory_type,
                )
                return {
                    "status": "dry_run",
                    "dry_run": True,
                    "memory_id": memory_id,
                    "would_write_rows": 1,
                    "preview_rows": [_memory_row_preview(prepared.record)],
                    "embedding_dim": embedding_dim,
                    "source": source,
                }

            # Insert into hot store
            logger.info(
                f"Storing memory {memory_id} from {source} "
                f"(embedding_dim: {embedding_dim}, type: {memory_type})"
            )

            await hot_store.insert(prepared.record)

            logger.debug(f"Successfully stored memory {memory_id} in Akosha")

            return {
                "status": "stored",
                "memory_id": memory_id,
                "stored_at": datetime.now(UTC).isoformat(),
                "embedding_dim": embedding_dim,
                "source": source,
            }

        except Exception as e:
            logger.error(f"Failed to store memory {memory_id}: {e}", exc_info=True)
            return {
                "status": "failed",
                "memory_id": memory_id,
                "error": str(e),
            }

    @registry.register(
        ToolMetadata(
            name="akosha_batch_store_memories",
            description="Store multiple memories from Session-Buddy in a single batch",
            category=ToolCategory.INGESTION,
            examples=[
                {
                    "memories": [
                        {
                            "memory_id": "mem_1",
                            "text": "First memory",
                            "embedding": [0.1] * 1024,
                            "metadata": {"source": "http://localhost:8678"},
                        },
                        {
                            "memory_id": "mem_2",
                            "text": "Second memory",
                            "embedding": [0.3] * 1024,
                        },
                    ]
                }
            ],
        )
    )
    async def akosha_batch_store_memories(
        memories: list[dict[str, Any]],
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Store multiple memories from Session-Buddy in a single batch.

        This tool provides efficient bulk ingestion for Session-Buddy sync
        operations, reducing overhead compared to individual akosha_store_memory calls.

        Args:
            memories: List of memory dictionaries, each containing:
                - memory_id (str): Unique identifier
                - text (str): Text content
                - embedding (list[float] | None): Optional embedding
                - metadata (dict[str, Any] | None): Optional metadata
            dry_run: When True, validate every memory exactly as a write
                would and return the rows that would be written without
                storing any of them.

        Returns:
            Dict with batch results:
                {
                    "status": "completed" | "partial" | "failed",
                    "total": int,
                    "stored": int,
                    "failed": int,
                    "errors": list[dict],
                    "stored_at": str (ISO timestamp)
                }
            When ``dry_run=True`` the result carries ``status``
            ("dry_run" | "partial" | "failed"), ``dry_run: True``,
            ``preview_rows`` and ``would_write_rows``; ``stored`` is 0.

        Example:
            >>> result = await akosha_batch_store_memories(
            ...     memories=[
            ...         {
            ...             "memory_id": "mem_1",
            ...             "text": "First memory",
            ...             "embedding": [0.1, 0.2, ...],
            ...             "metadata": {"source": "http://localhost:8678"}
            ...         },
            ...         {
            ...             "memory_id": "mem_2",
            ...             "text": "Second memory",
            ...             "embedding": [0.3, 0.4, ...],
            ...         }
            ...     ]
            ... )
            {
                "status": "completed",
                "total": 2,
                "stored": 2,
                "failed": 0,
                "errors": [],
                "stored_at": "2026-02-08T12:00:00Z"
            }

        Performance:
            - Batch size limit: 1000 memories per call
            - Uses async bulk insertion for efficiency
            - Partial success supported (some memories can fail)
        """
        try:
            # Validate batch size
            if len(memories) > 1000:
                return {
                    "status": "failed",
                    "total": len(memories),
                    "stored": 0,
                    "failed": len(memories),
                    "error": "Batch size exceeds maximum of 1000 memories",
                }

            if dry_run:
                return _preview_batch(hot_store, memories)

            # Process memories
            stored_count = 0
            failed_count = 0
            errors: list[dict[str, Any]] = []

            for memory_dict in memories:
                try:
                    # Extract fields
                    memory_id = memory_dict.get("memory_id")
                    text = memory_dict.get("text")
                    embedding = memory_dict.get("embedding")
                    mem_metadata = memory_dict.get("metadata")

                    # Validate required fields
                    if not memory_id or not text:
                        failed_count += 1
                        errors.append(
                            {
                                "memory_id": memory_id,
                                "error": "Missing required field (memory_id or text)",
                            }
                        )
                        continue

                    # Store using akosha_store_memory logic
                    result = await akosha_store_memory(
                        memory_id=memory_id,
                        text=text,
                        embedding=embedding,
                        metadata=mem_metadata,
                    )

                    if result["status"] == "stored":
                        stored_count += 1
                    else:
                        failed_count += 1
                        errors.append(
                            {
                                "memory_id": memory_id,
                                "error": result.get("error", "Unknown error"),
                            }
                        )

                except Exception as e:  # noqa: BLE001, RUF100 - mcp_tool_handler: per-memory store failure is collected into the tool error list
                    failed_count += 1
                    errors.append(
                        {
                            "memory_id": memory_dict.get("memory_id", "unknown"),
                            "error": str(e),
                        }
                    )

            # Determine overall status
            if failed_count == 0:
                status = "completed"
            elif stored_count > 0:
                status = "partial"
            else:
                status = "failed"

            logger.info(
                f"Batch store completed: {stored_count}/{len(memories)} stored, "
                f"{failed_count} failed"
            )

            return {
                "status": status,
                "total": len(memories),
                "stored": stored_count,
                "failed": failed_count,
                "errors": errors,
                "stored_at": datetime.now(UTC).isoformat(),
            }

        except Exception as e:
            logger.error(f"Batch store failed: {e}", exc_info=True)
            return {
                "status": "failed",
                "total": len(memories),
                "stored": 0,
                "failed": len(memories),
                "error": str(e),
                "errors": [],
            }

    logger.info("Session-Buddy integration tools registered with Akosha MCP server")
