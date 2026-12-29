"""Tests for the ``akosha_search_metrics`` MCP tool.

The boundary work: registration, the empty-is-not-an-error contract, the
shared-store seam, filtering, and the limit clamp. Real ``FastMCP`` throughout
so a name FastMCP rejects or a type it cannot serialise fails here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from mcp_common.fastmcp import FastMCP

from akosha.mcp.server import clear_shared_services, set_shared_hot_store
from akosha.mcp.tools.otel_span_tools import MAX_PAGE_SIZE, register_otel_span_tools
from akosha.storage.hot_store import HotStore

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

TS: int = 1_700_000_000_000_000_000


@pytest.fixture(autouse=True)
def _no_leaked_shared_store() -> Iterator[None]:
    clear_shared_services()
    yield
    clear_shared_services()


@pytest.fixture
async def store(tmp_path: Path) -> HotStore:
    hs = HotStore(database_path=tmp_path / "m.duckdb", embedding_dim=384)
    await hs.initialize()
    set_shared_hot_store(hs)
    return hs


@pytest.fixture
def app() -> FastMCP:
    mcp = FastMCP("test-metrics")
    register_otel_span_tools(mcp)
    return mcp


def _row(metric_name: str, *, ts: int = TS, value: float = 1.0) -> dict[str, Any]:
    return {
        "ts": ts,
        "service_name": "mahavishnu",
        "service_namespace": "bodai",
        "scope_name": "akosha.test",
        "metric_name": metric_name,
        "data_type": "sum",
        "unit": None,
        "description": None,
        "value_sum": value,
        "value_count": 1,
        "value_min": value,
        "value_max": value,
        "value_sum_of_squares": None,
        "is_monotonic": True,
        "buckets_json": None,
        "attributes": {"route": "/a"},
        "resource": {"service.name": "mahavishnu"},
    }


async def _call(app: FastMCP, **kwargs: Any) -> list[dict[str, Any]]:
    result = await app.call_tool("akosha_search_metrics", kwargs)
    return list(result.structured_content["result"])


async def test_tool_is_registered(app: FastMCP) -> None:
    names = [t.name for t in await app.list_tools()]
    assert "akosha_search_metrics" in names


async def test_no_store_returns_empty_not_error(app: FastMCP) -> None:
    assert await _call(app) == []


async def test_missing_table_returns_empty_not_error(app: FastMCP, store: HotStore) -> None:
    store.conn.execute("DROP TABLE IF EXISTS metrics_substrate")
    assert await _call(app) == []


async def test_returns_stored_metric_points(app: FastMCP, store: HotStore) -> None:
    await store.insert_metrics_substrate([_row("requests", value=7.0)])

    points = await _call(app)

    assert len(points) == 1
    assert points[0]["metric_name"] == "requests"
    assert points[0]["value_sum"] == 7.0
    assert points[0]["attributes"] == {"route": "/a"}


async def test_filters_and_time_window_are_applied(app: FastMCP, store: HotStore) -> None:
    await store.insert_metrics_substrate(
        [
            _row("old", ts=TS - 10),
            _row("kept", ts=TS),
            _row("new", ts=TS + 10),
        ]
    )

    points = await _call(
        app,
        since_unix_nano=TS,
        until_unix_nano=TS + 10,
        metric_name="kept",
    )
    assert [p["metric_name"] for p in points] == ["kept"]


async def test_limit_is_clamped_to_the_ceiling(app: FastMCP, store: HotStore) -> None:
    await store.insert_metrics_substrate([_row("m", ts=TS + i) for i in range(3)])

    assert len(await _call(app, limit=10**9)) == 3
    assert len(await _call(app, limit=0)) == 1
    assert len(await _call(app, limit=-5)) == 1


def test_page_size_ceiling_is_positive() -> None:
    assert MAX_PAGE_SIZE >= 1
