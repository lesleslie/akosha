"""Health-feed count tests for the analytics-feeds slice.

Pins three behaviours:

* a raised count query is logged and surfaces as feed error state instead of
  being swallowed into ``entities_count == 0``;
* ``local_traces_feed`` counts both ``conversations`` and ``spans_substrate``
  (matching its ``source`` claim);
* the metrics feed is part of the aggregate ``data_feeds_ok`` rollup.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from mcp_common.health.feed import is_healthy

from akosha.mcp import server as server_mod
from akosha.mcp.server import (
    AGGREGATED_DATA_FEED_NAMES,
    _code_graphs_feed_state,
    _local_traces_feed_state,
    _mcp_tool_call_feed_state,
    _metrics_feed_state,
)
from akosha.models import HotRecord
from akosha.storage.hot_store import HotStore
from tests._support.spans_ddl import SPANS_SUBSTRATE_DDL

if TYPE_CHECKING:
    from collections.abc import AsyncIterator


@pytest.fixture
async def store() -> AsyncIterator[HotStore]:
    hs = HotStore(database_path=":memory:", embedding_dim=384)
    await hs.initialize()
    yield hs
    await hs.close()


def _receiver_feed(
    *,
    running: bool = True,
    cycles_total: int = 1,
    errors_total: int = 0,
    last_error_at: float | None = None,
):
    return server_mod._OtelReceiverFeed(
        running=running,
        cycles_total=cycles_total,
        batches_total=1,
        errors_total=errors_total,
        last_batch_at=None,
        last_error_at=last_error_at,
        http_port=None,
    )


def _metrics_receiver() -> SimpleNamespace:
    return SimpleNamespace(
        running=True,
        metrics_substrate_ready=True,
        metrics_cycles_total=1,
        metrics_rejected_total=0,
        metrics_insert_failed_total=0,
        metrics_last_batch_at=None,
        metrics_last_error_at=None,
    )


def _insert_span(store: HotStore, span_id: str) -> None:
    store.conn.execute(SPANS_SUBSTRATE_DDL)
    store.conn.execute(
        "INSERT INTO spans_substrate (span_id, trace_id, service_name, "
        "service_namespace, span_name, start_time_unix_nano, "
        "received_at_unix_nano, outcome, selector, task_class, latency_ms, "
        "attributes, resource) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            span_id,
            f"trace-{span_id}",
            "mahavishnu",
            "bodai",
            "dispatch",
            1,
            1_700_000_000_000_000_000,
            "success",
            "least_loaded",
            "code_generation",
            10.0,
            json.dumps({}),
            json.dumps({}),
        ],
    )


# ── local_traces_feed counts both tables ─────────────────────────────────


@pytest.mark.asyncio
async def test_local_traces_feed_counts_conversations_and_spans(
    store: HotStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server_mod, "_kg_refresh_cycles", 0)
    monkeypatch.setattr(server_mod, "_kg_refresh_errors", 0)
    monkeypatch.setattr(server_mod, "_kg_refresh_last_error_at", None)
    monkeypatch.setattr(server_mod, "_code_graph_ingester", None)
    monkeypatch.setattr(server_mod, "_otel_trace_ingester", None)

    await store.insert(
        HotRecord(
            system_id="mahavishnu",
            conversation_id="conv-1",
            content="x",
            embedding=[0.0] * 384,
            timestamp=datetime.now(UTC),
            metadata={},
        )
    )
    _insert_span(store, "span-1")

    state, count = await _local_traces_feed_state(store, True, _receiver_feed())

    assert count == 2
    assert state.entities_count == 2
    assert state.last_error_at is None
    assert state.errors_total == 0


@pytest.mark.asyncio
async def test_local_traces_feed_handles_missing_spans_table(
    store: HotStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server_mod, "_kg_refresh_cycles", 0)
    monkeypatch.setattr(server_mod, "_kg_refresh_errors", 0)
    monkeypatch.setattr(server_mod, "_kg_refresh_last_error_at", None)
    monkeypatch.setattr(server_mod, "_code_graph_ingester", None)
    monkeypatch.setattr(server_mod, "_otel_trace_ingester", None)

    await store.insert(
        HotRecord(
            system_id="mahavishnu",
            conversation_id="conv-1",
            content="x",
            embedding=[0.0] * 384,
            timestamp=datetime.now(UTC),
            metadata={},
        )
    )
    store.conn.execute("DROP TABLE IF EXISTS spans_substrate")

    state, count = await _local_traces_feed_state(store, True, _receiver_feed())

    assert count == 1
    assert state.entities_count == 1
    assert state.last_error_at is None


@pytest.mark.asyncio
async def test_local_traces_feed_timestamps_come_from_the_receiver_not_code_graphs(
    store: HotStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The feed's timestamp/error reflect the live trace producer.

    ``local_traces_feed`` is sourced from the OTLP receiver
    (``spans_substrate``) and the event subscriber (``conversations``). The
    code-graph ingester's poll time belongs to ``code_graphs_feed``; using it
    here made a stale trace feed look freshly updated whenever code graphs
    were still being indexed. The receiver's error time must also appear in
    ``last_error_at`` because its error count is in ``errors_total``.
    """
    monkeypatch.setattr(server_mod, "_kg_refresh_cycles", 0)
    monkeypatch.setattr(server_mod, "_kg_refresh_errors", 0)
    monkeypatch.setattr(server_mod, "_kg_refresh_last_error_at", None)
    monkeypatch.setattr(
        server_mod,
        "_code_graph_ingester",
        SimpleNamespace(_last_poll_at=999.0),
    )
    monkeypatch.setattr(server_mod, "_otel_trace_ingester", None)
    receiver = server_mod._OtelReceiverFeed(
        running=True,
        cycles_total=1,
        batches_total=1,
        errors_total=0,
        last_batch_at=1234.5,
        last_error_at=2345.5,
        http_port=None,
    )

    state, _count = await _local_traces_feed_state(store, True, receiver)

    assert state.last_updated_timestamp == 1234.5
    assert state.last_error_at == 2345.5


@pytest.mark.asyncio
async def test_local_traces_feed_does_not_borrow_code_graph_poll_time(
    store: HotStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(server_mod, "_kg_refresh_cycles", 0)
    monkeypatch.setattr(server_mod, "_kg_refresh_errors", 0)
    monkeypatch.setattr(server_mod, "_kg_refresh_last_error_at", None)
    monkeypatch.setattr(
        server_mod,
        "_code_graph_ingester",
        SimpleNamespace(_last_poll_at=999.0),
    )
    monkeypatch.setattr(server_mod, "_otel_trace_ingester", None)

    state, _count = await _local_traces_feed_state(store, True, _receiver_feed())

    assert state.last_updated_timestamp is None


# ── raised feed counts are logged and surface as error state ─────────────


@pytest.mark.asyncio
async def test_metrics_feed_count_error_is_logged_and_degrades(
    store: HotStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        "akosha.storage.metrics_query.count_metrics_points",
        AsyncMock(side_effect=RuntimeError("metrics table gone")),
    )
    with caplog.at_level(logging.WARNING, logger="akosha.mcp.server"):
        state = await _metrics_feed_state(_metrics_receiver(), store)

    assert state.entities_count == 0
    assert state.errors_total >= 1
    assert state.last_error_at is not None
    healthy, status, _codes = is_healthy(state, halflife_seconds=300)
    assert not healthy
    assert status.value == "degraded"
    assert "metrics_feed count query failed" in caplog.text


@pytest.mark.asyncio
async def test_code_graphs_feed_count_error_is_logged_and_degrades(
    store: HotStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        store,
        "list_code_graphs",
        AsyncMock(side_effect=RuntimeError("duckdb unavailable")),
    )
    with caplog.at_level(logging.WARNING, logger="akosha.mcp.server"):
        state, _running = await _code_graphs_feed_state(store)

    assert state.entities_count == 0
    assert state.errors_total >= 1
    assert state.last_error_at is not None
    healthy, status, _codes = is_healthy(state, halflife_seconds=300)
    assert not healthy
    assert status.value == "degraded"
    assert "code_graphs_feed count query failed" in caplog.text


@pytest.mark.asyncio
async def test_local_traces_feed_count_error_is_logged_and_degrades(
    store: HotStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        "akosha.storage.conversation_count.count_conversations",
        AsyncMock(side_effect=RuntimeError("lock poisoned")),
    )
    with caplog.at_level(logging.WARNING, logger="akosha.mcp.server"):
        state, _count = await _local_traces_feed_state(store, True, _receiver_feed(cycles_total=1))

    assert state.entities_count == 0
    assert state.errors_total >= 1
    assert state.last_error_at is not None
    healthy, status, _codes = is_healthy(state, halflife_seconds=300)
    assert not healthy
    assert status.value == "degraded"
    assert "local_traces_feed count query failed" in caplog.text


@pytest.mark.asyncio
async def test_mcp_tool_call_feed_count_error_is_logged_and_degrades(
    store: HotStore,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        "akosha.storage.span_query.SpanQuery.count_by_task_class",
        AsyncMock(side_effect=RuntimeError("span count failed")),
    )
    with caplog.at_level(logging.WARNING, logger="akosha.mcp.server"):
        state, _count = await _mcp_tool_call_feed_state(store, _receiver_feed())

    assert state.entities_count == 0
    assert state.errors_total >= 1
    assert state.last_error_at is not None
    healthy, status, _codes = is_healthy(state, halflife_seconds=300)
    assert not healthy
    assert status.value == "degraded"
    assert "mcp_tool_call_feed count query failed" in caplog.text


def test_metrics_feed_is_part_of_aggregate_rollup() -> None:
    assert "metrics_feed" in AGGREGATED_DATA_FEED_NAMES


@pytest.mark.asyncio
async def test_empty_metrics_feed_is_warming_up(store: HotStore) -> None:
    """Sanity: a healthy receiver + empty substrate reads warming_up, not error."""
    state = await _metrics_feed_state(_metrics_receiver(), store)
    assert state.entities_count == 0
    assert state.errors_total == 0
    healthy, status, _codes = is_healthy(state, halflife_seconds=300)
    assert not healthy
    assert status.value == "warming_up"


@pytest.mark.asyncio
async def test_missing_metrics_substrate_table_is_a_valid_empty_state(
    store: HotStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A missing metrics_substrate table is zero persisted rows, not an error.

    ``count_metrics_points`` documents a missing table (older oneiric without
    the metrics substrate DDL) as a valid empty state; /health must not log a
    warning or count a read error on every probe for it.
    """
    store.conn.execute("DROP TABLE IF EXISTS metrics_substrate")

    with caplog.at_level(logging.WARNING, logger="akosha.mcp.server"):
        state = await _metrics_feed_state(_metrics_receiver(), store)

    assert state.entities_count == 0
    assert state.errors_total == 0
    assert state.last_error_at is None
    assert "metrics_feed count query failed" not in caplog.text
