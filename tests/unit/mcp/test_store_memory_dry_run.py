"""``dry_run`` previews for Akosha's memory-store MCP tools.

Phase 2 of ``docs/plans/2026-11-20-fleet-memory-retrieval-quality.md``
(previewable projection writes): ``akosha_store_memory`` and
``akosha_batch_store_memories`` accept ``dry_run=True``, which runs the same
validation as a write and returns the rows it *would* write
(``preview_rows`` / ``would_write_rows``) without touching the hot store.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from akosha.mcp.tools.session_buddy_tools import register_session_buddy_tools
from akosha.mcp.tools.tool_registry import FastMCPToolRegistry
from akosha.observability.prometheus_metrics import (
    MEMORY_PROJECTION_PREVIEW_METRIC,
    get_metrics_registry,
)
from akosha.storage.hot_store import HotStore

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = [pytest.mark.unit, pytest.mark.req("REQ-FLEETMEM-002")]

#: The deterministic mock embedding service resolves to 384 dimensions.
_DIM384 = [0.1] * 384


def _make_registry() -> FastMCPToolRegistry:
    """Create a real FastMCPToolRegistry with a mock app."""
    app = MagicMock()

    def tool_decorator(*args: Any, **kwargs: Any) -> Any:
        def deco(func: Any) -> Any:
            return func

        return deco

    app.tool = tool_decorator
    return FastMCPToolRegistry(app)


def _row_count(store: HotStore) -> int:
    row = store.conn.execute("SELECT COUNT(*) FROM conversations").fetchone()
    assert row is not None
    return int(row[0])


def _metric_value(tool: str) -> float:
    value = get_metrics_registry().get_sample_value(
        MEMORY_PROJECTION_PREVIEW_METRIC, {"tool": tool}
    )
    return 0.0 if value is None else float(value)


@pytest.fixture
async def hot_store(tmp_path: Path) -> AsyncIterator[HotStore]:
    """A real HotStore on disk so row-count checks reflect actual writes."""
    store = HotStore(database_path=tmp_path / "hot.duckdb", embedding_dim=384)
    await store.initialize()
    try:
        yield store
    finally:
        await store.close()


class TestStoreMemoryDryRun:
    @pytest.mark.asyncio
    async def test_dry_run_returns_preview_and_leaves_row_count_unchanged(
        self, hot_store: HotStore
    ) -> None:
        registry = _make_registry()
        register_session_buddy_tools(registry, hot_store)

        store_func = registry.tools["akosha_store_memory"].decorated
        before = _row_count(hot_store)
        result = await store_func(
            memory_id="mem_dry_1",
            text="preview this memory",
            embedding=_DIM384,
            metadata={"source": "http://localhost:8678", "type": "session_memory"},
            dry_run=True,
        )

        assert result["status"] == "dry_run"
        assert result["dry_run"] is True
        assert result["memory_id"] == "mem_dry_1"
        assert result["would_write_rows"] == 1
        assert len(result["preview_rows"]) == 1
        row = result["preview_rows"][0]
        assert row["conversation_id"] == "mem_dry_1"
        assert row["system_id"] == "http://localhost:8678"
        assert row["content"] == "preview this memory"
        assert row["embedding_dim"] == 384
        assert row["metadata"]["type"] == "session_memory"
        assert row["metadata"]["ingestion_method"] == "http_push"
        assert "embedding" not in row
        assert _row_count(hot_store) == before

    @pytest.mark.asyncio
    async def test_dry_run_still_validates_embedding_dimension(self, hot_store: HotStore) -> None:
        registry = _make_registry()
        register_session_buddy_tools(registry, hot_store)

        store_func = registry.tools["akosha_store_memory"].decorated
        before = _row_count(hot_store)
        result = await store_func(
            memory_id="mem_bad",
            text="bad width",
            embedding=[0.1] * 128,
            dry_run=True,
        )

        assert result["status"] == "failed"
        assert "expected 384" in result["error"]
        assert _row_count(hot_store) == before

    @pytest.mark.asyncio
    async def test_default_path_still_stores(self, hot_store: HotStore) -> None:
        registry = _make_registry()
        register_session_buddy_tools(registry, hot_store)

        store_func = registry.tools["akosha_store_memory"].decorated
        before = _row_count(hot_store)
        result = await store_func(
            memory_id="mem_real_1",
            text="store this memory",
            embedding=_DIM384,
            metadata={"source": "http://localhost:8678"},
        )

        assert result["status"] == "stored"
        assert "preview_rows" not in result
        assert _row_count(hot_store) == before + 1


class TestMemoryHarnessMetadata:
    @pytest.mark.asyncio
    async def test_harness_lineage_field_survives_store_memory(self, hot_store: HotStore) -> None:
        """Phase 5: the optional ``harness`` tag is persisted on pushed memories.

        Older producers do not send it, so the key stays absent rather than
        being stamped as ``None``.
        """
        registry = _make_registry()
        register_session_buddy_tools(registry, hot_store)

        store_func = registry.tools["akosha_store_memory"].decorated
        await store_func(
            memory_id="mem_pax",
            text="captured under pax",
            embedding=_DIM384,
            metadata={"source": "http://localhost:8678", "harness": "pax"},
        )
        await store_func(
            memory_id="mem_legacy",
            text="captured by an older producer",
            embedding=_DIM384,
            metadata={"source": "http://localhost:8678"},
        )

        rows = dict(
            hot_store.conn.execute(
                "SELECT conversation_id, metadata FROM conversations "
                "WHERE conversation_id IN ('mem_pax', 'mem_legacy')"
            ).fetchall()
        )
        pax_metadata = rows["mem_pax"]
        if isinstance(pax_metadata, str):
            pax_metadata = json.loads(pax_metadata)
        legacy_metadata = rows["mem_legacy"]
        if isinstance(legacy_metadata, str):
            legacy_metadata = json.loads(legacy_metadata)

        assert pax_metadata["harness"] == "pax"
        assert "harness" not in legacy_metadata


class TestBatchStoreMemoriesDryRun:
    @pytest.mark.asyncio
    async def test_batch_dry_run_previews_without_writing(self, hot_store: HotStore) -> None:
        registry = _make_registry()
        register_session_buddy_tools(registry, hot_store)

        batch_func = registry.tools["akosha_batch_store_memories"].decorated
        before = _row_count(hot_store)
        result = await batch_func(
            memories=[
                {"memory_id": "mem_1", "text": "First", "embedding": _DIM384},
                {
                    "memory_id": "mem_2",
                    "text": "Second",
                    "embedding": _DIM384,
                    "metadata": {"source": "http://localhost:8678"},
                },
                {"memory_id": "mem_3"},  # missing text -> rejected, not previewed
            ],
            dry_run=True,
        )

        assert result["status"] == "partial"
        assert result["dry_run"] is True
        assert result["total"] == 3
        assert result["stored"] == 0
        assert result["would_write_rows"] == 2
        assert [row["conversation_id"] for row in result["preview_rows"]] == [
            "mem_1",
            "mem_2",
        ]
        assert result["failed"] == 1
        assert result["errors"][0]["memory_id"] == "mem_3"
        assert _row_count(hot_store) == before

    @pytest.mark.asyncio
    async def test_batch_dry_run_all_valid_reports_dry_run(self, hot_store: HotStore) -> None:
        registry = _make_registry()
        register_session_buddy_tools(registry, hot_store)

        batch_func = registry.tools["akosha_batch_store_memories"].decorated
        before = _row_count(hot_store)
        result = await batch_func(
            memories=[
                {"memory_id": "mem_1", "text": "First", "embedding": _DIM384},
                {"memory_id": "mem_2", "text": "Second", "embedding": _DIM384},
            ],
            dry_run=True,
        )

        assert result["status"] == "dry_run"
        assert result["would_write_rows"] == 2
        assert result["failed"] == 0
        assert result["errors"] == []
        assert _row_count(hot_store) == before

    @pytest.mark.asyncio
    async def test_batch_default_path_still_stores(self, hot_store: HotStore) -> None:
        registry = _make_registry()
        register_session_buddy_tools(registry, hot_store)

        batch_func = registry.tools["akosha_batch_store_memories"].decorated
        before = _row_count(hot_store)
        result = await batch_func(
            memories=[
                {"memory_id": "mem_1", "text": "First", "embedding": _DIM384},
                {"memory_id": "mem_2", "text": "Second", "embedding": _DIM384},
            ]
        )

        assert result["status"] == "completed"
        assert result["stored"] == 2
        assert "preview_rows" not in result
        assert _row_count(hot_store) == before + 2


class TestDryRunMetric:
    @pytest.mark.asyncio
    async def test_dry_run_calls_increment_memory_projection_preview(
        self, hot_store: HotStore
    ) -> None:
        registry = _make_registry()
        register_session_buddy_tools(registry, hot_store)

        store_func = registry.tools["akosha_store_memory"].decorated
        batch_func = registry.tools["akosha_batch_store_memories"].decorated
        single_before = _metric_value("akosha_store_memory")
        batch_before = _metric_value("akosha_batch_store_memories")

        await store_func(
            memory_id="mem_preview",
            text="preview",
            embedding=_DIM384,
            dry_run=True,
        )
        await batch_func(
            memories=[{"memory_id": "mem_batch_preview", "text": "x", "embedding": _DIM384}],
            dry_run=True,
        )

        assert _metric_value("akosha_store_memory") == single_before + 1
        assert _metric_value("akosha_batch_store_memories") == batch_before + 1

    @pytest.mark.asyncio
    async def test_default_path_does_not_increment_preview_metric(
        self, hot_store: HotStore
    ) -> None:
        registry = _make_registry()
        register_session_buddy_tools(registry, hot_store)

        store_func = registry.tools["akosha_store_memory"].decorated
        before = _metric_value("akosha_store_memory")

        await store_func(
            memory_id="mem_no_preview",
            text="store",
            embedding=_DIM384,
        )

        assert _metric_value("akosha_store_memory") == before
