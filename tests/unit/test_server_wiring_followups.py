"""Server-wiring follow-ups from the Batch 8 Akosha slices.

Pins four behaviours in ``akosha.mcp.server``:

* the lifespan threads the live embedding width into ``create_warm_store``;
* a non-empty warm schema width mismatch fails startup and clears the
  published analytics singleton;
* an ordinary warm-store failure stays optional/soft;
* the aging cron ages both the span (``mcp_tool_call``) and memory
  (``session_memory``) task classes, and the health source strings describe
  the event-subscriber ownership and both task classes.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from akosha.mcp.server import (
    _migrate_aging_task_classes,
    clear_shared_services,
    create_app,
    get_health_probe,
    get_shared_analytics_service,
)
from akosha.storage.aging import (
    TASK_CLASS_MCP_TOOL_CALL,
    TASK_CLASS_SESSION_MEMORY,
)

# Reuse the canonical lifespan doubles instead of maintaining a second copy.
from tests.unit.test_mcp_server_lifespan import (  # noqa: F401
    fastmcp_factory,
    patched_lifespan,
)

# The imported fixtures are resolved through ``request.getfixturevalue`` so
# their names are not redefined as function parameters (F811).
_LIFESPAN_FIXTURES = ("fastmcp_factory", "patched_lifespan")


@pytest.fixture(autouse=True)
def _reset_shared_services():
    clear_shared_services()
    yield
    clear_shared_services()


def _recording_aging_service(
    calls: list[str | None],
    **stats: Any,
) -> type:
    """Build an AgingService double that records each ``task_class`` call."""
    default_stats = SimpleNamespace(records_migrated=0, errors=0, **stats)

    class RecordingAgingService:
        def __init__(self, hot_store: Any = None, warm_store: Any = None, **_kw: Any) -> None:
            self.hot_store = hot_store
            self.warm_store = warm_store

        async def migrate_hot_to_warm(
            self,
            *,
            cutoff_days: int = 7,
            task_class: str | None = None,
        ) -> Any:
            del cutoff_days
            calls.append(task_class)
            return default_stats

    return RecordingAgingService


def _fake_warm_store(initialize: AsyncMock | None = None) -> MagicMock:
    store = MagicMock()
    store.initialize = initialize or AsyncMock()
    return store


def _lifespan_doubles(request: pytest.FixtureRequest) -> dict[str, Any]:
    for name in _LIFESPAN_FIXTURES:
        request.getfixturevalue(name)
    return request.getfixturevalue("patched_lifespan")


@pytest.mark.asyncio
async def test_lifespan_threads_live_embedding_dim_into_warm_store(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The aging warm store is created at the initialized service's width."""
    patched = _lifespan_doubles(request)
    patched["embedding_service"].dimension.return_value = 768
    warm_store = _fake_warm_store()
    captured: dict[str, Any] = {}

    def fake_create_warm_store(**kwargs: Any) -> MagicMock:
        captured.update(kwargs)
        return warm_store

    monkeypatch.setattr("akosha.storage.create_warm_store", fake_create_warm_store)
    monkeypatch.setattr(
        "akosha.storage.aging.AgingService",
        _recording_aging_service([]),
    )

    app = create_app()
    async with app._mcp_server.lifespan(app):
        pass

    assert captured["backend"] == "duckdb-ssd"
    assert captured["embedding_dimension"] == 768
    warm_store.initialize.assert_awaited_once()


@pytest.mark.asyncio
async def test_lifespan_surfaces_warm_schema_mismatch_and_clears_analytics(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A non-empty warm width mismatch fails startup and clears analytics."""
    _lifespan_doubles(request)
    mismatch = RuntimeError(
        "WarmStore: schema mismatch at /tmp/warm.db: conversations.embedding is "
        "BIGINT[384] (width 384), expected width 1024. The table holds 2 rows "
        "and was left untouched."
    )
    warm_store = _fake_warm_store(AsyncMock(side_effect=mismatch))
    monkeypatch.setattr("akosha.storage.create_warm_store", lambda **_kw: warm_store)

    app = create_app()
    with (
        caplog.at_level(logging.ERROR, logger="akosha.mcp.server"),
        pytest.raises(RuntimeError, match="schema mismatch"),
    ):
        async with app._mcp_server.lifespan(app):
            pass

    assert get_shared_analytics_service() is None
    assert "warm store schema mismatch" in caplog.text.lower()


@pytest.mark.asyncio
async def test_lifespan_keeps_optional_warm_store_failure_soft(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ordinary warm-store failures stay warning-only and aging disabled."""
    _lifespan_doubles(request)
    warm_store = _fake_warm_store(AsyncMock(side_effect=RuntimeError("disk full")))
    monkeypatch.setattr("akosha.storage.create_warm_store", lambda **_kw: warm_store)

    app = create_app()
    with caplog.at_level(logging.WARNING, logger="akosha.mcp.server"):
        async with app._mcp_server.lifespan(app) as context:
            assert context["akosha_ready"] is True

    assert "AgingService init failed" in caplog.text
    assert "schema mismatch" not in caplog.text.lower()


@pytest.mark.asyncio
async def test_aging_cron_ages_spans_and_memories(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pre-warm pass runs for both shared task classes."""
    _lifespan_doubles(request)
    calls: list[str | None] = []
    monkeypatch.setattr("akosha.storage.create_warm_store", lambda **_kw: _fake_warm_store())
    monkeypatch.setattr(
        "akosha.storage.aging.AgingService",
        _recording_aging_service(calls),
    )

    app = create_app()
    async with app._mcp_server.lifespan(app):
        pass

    assert calls == [TASK_CLASS_MCP_TOOL_CALL, TASK_CLASS_SESSION_MEMORY]


@pytest.mark.asyncio
async def test_migrate_aging_task_classes_sums_both_vocabularies() -> None:
    """Migration stats are summed across the span and memory passes."""

    class FakeAgingService:
        async def migrate_hot_to_warm(
            self,
            *,
            cutoff_days: int = 7,
            task_class: str | None = None,
        ) -> SimpleNamespace:
            assert cutoff_days == 7
            if task_class == TASK_CLASS_MCP_TOOL_CALL:
                return SimpleNamespace(records_migrated=2, errors=1)
            return SimpleNamespace(records_migrated=3, errors=0)

    migrated, errors = await _migrate_aging_task_classes(FakeAgingService(), 7)
    assert (migrated, errors) == (5, 1)


@pytest.mark.asyncio
async def test_health_sources_report_event_subscriber_and_both_aging_classes(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Health source strings match the live producers and aging vocabulary."""
    _lifespan_doubles(request)
    monkeypatch.setattr("akosha.storage.create_warm_store", lambda **_kw: _fake_warm_store())
    monkeypatch.setattr(
        "akosha.storage.aging.AgingService",
        _recording_aging_service([]),
    )

    app = create_app()
    async with app._mcp_server.lifespan(app):
        probe = get_health_probe()
        assert probe is not None
        checks = await probe()

    traces_source = checks["local_traces_feed"]["source"]
    assert "event subscriber" in traces_source
    assert "kg_refresh" not in traces_source
    assert "bounded lower bound at 1000" in traces_source

    aging_source = checks["aging_feed"]["source"]
    assert TASK_CLASS_MCP_TOOL_CALL in aging_source
    assert TASK_CLASS_SESSION_MEMORY in aging_source
