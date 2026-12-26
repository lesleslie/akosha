"""Tests for ``MetricsQuery`` — the read surface over ``metrics_substrate``.

The table is created by the HotStore/oneiric DDL, so the fixture writes rows
through ``insert_metrics_substrate`` — the same writer path the OTLP metrics
receiver uses.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from akosha.storage.hot_store import HotStore
from akosha.storage.metrics_query import MetricsQuery, count_metrics_points

if TYPE_CHECKING:
    from pathlib import Path

TS: int = 1_700_000_000_000_000_000


@pytest.fixture
async def store(tmp_path: Path) -> HotStore:
    hs = HotStore(database_path=tmp_path / "metrics.duckdb", embedding_dim=384)
    await hs.initialize()
    return hs


def _row(
    metric_name: str,
    *,
    ts: int = TS,
    service_name: str = "mahavishnu",
    service_namespace: str = "bodai",
    data_type: str = "sum",
    value: float = 1.0,
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "ts": ts,
        "service_name": service_name,
        "service_namespace": service_namespace,
        "scope_name": "akosha.test",
        "metric_name": metric_name,
        "data_type": data_type,
        "unit": None,
        "description": None,
        "value_sum": value,
        "value_count": 1,
        "value_min": value,
        "value_max": value,
        "value_sum_of_squares": None,
        "is_monotonic": True,
        "buckets_json": None,
        "attributes": attributes or {},
        "resource": {"service.name": service_name},
    }


async def test_search_returns_points_newest_first_with_json_coerced(
    store: HotStore,
) -> None:
    await store.insert_metrics_substrate(
        [
            _row("requests", ts=TS, value=1.0, attributes={"route": "/a"}),
            _row("requests", ts=TS + 10, value=2.0, attributes={"route": "/b"}),
        ]
    )

    points = await MetricsQuery(store).search(metric_name="requests", limit=10)

    assert [p.ts for p in points] == [TS + 10, TS]
    assert points[0].value_sum == 2.0
    assert points[0].attributes == {"route": "/b"}
    assert isinstance(points[0].attributes, dict)
    assert isinstance(points[0].resource, dict)


async def test_search_filters_exact_match(store: HotStore) -> None:
    await store.insert_metrics_substrate(
        [
            _row("requests", service_name="mahavishnu"),
            _row("latency", service_name="mahavishnu"),
            _row("requests", service_name="session-buddy"),
            _row("requests", service_name="mahavishnu", data_type="gauge", ts=TS + 1),
        ]
    )
    q = MetricsQuery(store)

    assert {p.metric_name for p in await q.search(metric_name="requests")} == {"requests"}
    assert {p.service_name for p in await q.search(service_name="session-buddy")} == {
        "session-buddy"
    }
    gauges = await q.search(metric_name="requests", data_type="gauge")
    assert len(gauges) == 1
    assert gauges[0].data_type == "gauge"


async def test_search_time_window_is_inclusive_then_exclusive(store: HotStore) -> None:
    await store.insert_metrics_substrate(
        [
            _row("m", ts=TS - 10),
            _row("m", ts=TS),
            _row("m", ts=TS + 10),
        ]
    )

    points = await MetricsQuery(store).search(
        since_unix_nano=TS,
        until_unix_nano=TS + 10,
    )

    assert [p.ts for p in points] == [TS]


async def test_search_missing_table_is_empty_not_error(store: HotStore) -> None:
    store.conn.execute("DROP TABLE IF EXISTS metrics_substrate")

    assert await MetricsQuery(store).search(limit=10) == []


async def test_uninitialized_store_reads_are_empty_not_errors(tmp_path: Path) -> None:
    hs = HotStore(database_path=tmp_path / "bare.duckdb", embedding_dim=384)
    assert hs.conn is None

    assert await MetricsQuery(hs).search(limit=10) == []


async def test_search_rejects_non_positive_limit(store: HotStore) -> None:
    with pytest.raises(ValueError):
        await MetricsQuery(store).search(limit=0)


async def test_count_metrics_points_is_bounded(store: HotStore) -> None:
    await store.insert_metrics_substrate([_row("m", ts=TS + i) for i in range(5)])

    assert await count_metrics_points(store) == 5
    assert await count_metrics_points(store, limit=3) == 3
