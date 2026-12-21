"""Tests for the W0 per-group register_* wrappers.

Regression suite for the embedding-service / hot-store wiring bug surfaced
on 2026-08-22: ``register_akosha_group`` was hardcoding ``embedding_service=None``
so the lifespan's real services never reached the tools. Likewise
``_try_create_hot_store`` was returning an uninitialized store. And the
``code_graphs`` table was never created during ``HotStore.initialize``.

These tests pin the expected behaviour so the wiring cannot silently regress
again.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

if TYPE_CHECKING:
    from collections.abc import Callable

import pytest

from akosha.mcp.tools.group_registers import (
    _try_create_hot_store,
    register_akosha_group,
)


class _DummyFastMCP:
    """Minimal FastMCP stand-in that records ``tool()`` registrations."""

    def __init__(self) -> None:
        self.registered: dict[str, Callable[..., Any]] = {}

    def tool(
        self,
        *_args: Any,
        name: str | None = None,
        **_kwargs: Any,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            key = name if name else fn.__name__
            self.registered[key] = fn
            return fn

        return decorator


def _make_embedding_service_stub() -> MagicMock:
    """Build an EmbeddingService-shaped mock that the registry will accept."""
    service = MagicMock()
    service.generate_embedding = AsyncMock(return_value=[0.0] * 384)
    service.generate_batch_embeddings = AsyncMock(return_value=[[0.0] * 384])
    service.is_available = MagicMock(return_value=False)
    return service


@pytest.mark.asyncio
async def test_register_akosha_group_wires_embedding_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """register_akosha_group must reach register_akosha_tools with a real
    EmbeddingService — not ``None`` — so that embedding, search, and graph
    tools get registered instead of being silently dropped."""
    app = _DummyFastMCP()
    embedding_stub = _make_embedding_service_stub()
    analytics_stub = MagicMock()
    graph_stub = MagicMock()

    monkeypatch.setattr(
        "akosha.processing.embeddings.get_embedding_service",
        lambda: embedding_stub,
    )
    monkeypatch.setattr(
        "akosha.processing.analytics.TimeSeriesAnalytics",
        lambda: analytics_stub,
    )
    monkeypatch.setattr(
        "akosha.processing.knowledge_graph.KnowledgeGraphBuilder",
        lambda: graph_stub,
    )

    await register_akosha_group(app)

    # The hardcoded ``None`` regression made every tool group skip registration.
    # After the fix, embedding tools must appear in the registry.
    assert "akosha_generate_embedding" in app.registered, (
        "register_akosha_group hardcoded embedding_service=None; "
        "embedding tools were silently skipped at startup."
    )


@pytest.mark.asyncio
async def test_register_akosha_group_wires_analytics_and_graph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """register_akosha_group must also pass analytics_service and graph_builder
    so that analytics and knowledge-graph tools register too."""
    app = _DummyFastMCP()
    embedding_stub = _make_embedding_service_stub()
    analytics_stub = MagicMock()
    graph_stub = MagicMock()

    monkeypatch.setattr(
        "akosha.processing.embeddings.get_embedding_service",
        lambda: embedding_stub,
    )
    monkeypatch.setattr(
        "akosha.processing.analytics.TimeSeriesAnalytics",
        lambda: analytics_stub,
    )
    monkeypatch.setattr(
        "akosha.processing.knowledge_graph.KnowledgeGraphBuilder",
        lambda: graph_stub,
    )

    await register_akosha_group(app)

    # akosha_detect_anomalies comes from register_analytics_tools; akosha_query_knowledge_graph
    # comes from register_graph_tools. Both should be present when services wire.
    assert "akosha_detect_anomalies" in app.registered, (
        "analytics tools skipped — analytics_service never reached register_akosha_tools"
    )
    assert "akosha_query_knowledge_graph" in app.registered, (
        "graph tools skipped — graph_builder never reached register_akosha_tools"
    )


@pytest.mark.asyncio
async def test_try_create_hot_store_returns_initialized_store() -> None:
    """_try_create_hot_store must call ``.initialize()`` on the returned store.

    The pre-fix version returned a freshly-constructed ``HotStore`` whose
    ``conn`` attribute was still ``None`` — causing every dependent tool
    (``akosha_search_code_patterns``, ``akosha_find_function_usage``, etc.) to raise
    ``RuntimeError("Hot store not initialized")`` at runtime."""
    with patch("akosha.storage.create_hot_store") as create_mock:
        store_instance = MagicMock()
        store_instance.initialize = AsyncMock()
        create_mock.return_value = store_instance

        result = await _try_create_hot_store()

    assert result is store_instance
    store_instance.initialize.assert_awaited_once()


@pytest.mark.asyncio
async def test_hot_store_initialize_creates_code_graphs_table() -> None:
    """``HotStore.initialize()`` must also create the ``code_graphs`` table.

    ``initialize_code_graphs_table`` exists at ``hot_store.py:325`` but was
    never called anywhere in the codebase — so ``akosha_search_code_patterns``
    failed with ``table not found`` even when the store itself was
    initialized. Calling ``list_code_graphs`` post-initialize must succeed."""
    from akosha.storage.hot_store import HotStore

    store = HotStore(database_path=":memory:")
    await store.initialize()

    # Should not raise — previously raised RuntimeError or duckdb "table not found".
    result = await store.list_code_graphs(limit=10)
    assert isinstance(result, list)


@pytest.mark.asyncio
async def test_register_akosha_group_reuses_shared_analytics_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The group wrapper must pass the lifespan-owned analytics instance.

    Constructing a fresh ``TimeSeriesAnalytics()`` here skips ``initialize()``,
    so every analytics tool reads an empty cache even when ``metrics.db`` is
    populated.
    """
    from akosha.mcp import server as server_mod

    app = _DummyFastMCP()
    shared = MagicMock(name="shared_analytics")
    embedding_stub = _make_embedding_service_stub()
    graph_stub = MagicMock()

    monkeypatch.setattr(
        "akosha.processing.embeddings.get_embedding_service",
        lambda: embedding_stub,
    )
    monkeypatch.setattr(
        "akosha.processing.analytics.TimeSeriesAnalytics",
        lambda: pytest.fail("register_akosha_group constructed a second analytics instance"),
    )
    monkeypatch.setattr(
        "akosha.processing.knowledge_graph.KnowledgeGraphBuilder",
        lambda: graph_stub,
    )
    monkeypatch.setattr(
        "akosha.mcp.tools.group_registers._try_create_hot_store",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "akosha.mcp.tools.group_registers._get_shared_kg_builder",
        lambda: graph_stub,
    )

    captured: dict[str, Any] = {}

    def _capture(_registry: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    monkeypatch.setattr(
        "akosha.mcp.tools.akosha_tools.register_akosha_tools",
        _capture,
    )

    server_mod.set_shared_analytics_service(shared)
    try:
        await register_akosha_group(app)
    finally:
        server_mod.set_shared_analytics_service(None)

    assert captured["analytics_service"] is shared


@pytest.mark.asyncio
async def test_shared_analytics_service_setter_and_clear() -> None:
    from akosha.mcp import server as server_mod

    shared = MagicMock(name="analytics")
    server_mod.set_shared_analytics_service(shared)
    try:
        assert server_mod.get_shared_analytics_service() is shared
        server_mod.clear_shared_services()
        assert server_mod.get_shared_analytics_service() is None
    finally:
        server_mod.set_shared_analytics_service(None)


@pytest.mark.asyncio
async def test_analytics_tools_see_data_loaded_from_initialized_shared_service(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """An initialized shared analytics service makes the tools read real metrics."""
    from datetime import UTC, datetime, timedelta

    from akosha.mcp import server as server_mod
    from akosha.processing.analytics import TimeSeriesAnalytics

    db_path = tmp_path / "metrics.db"
    writer = TimeSeriesAnalytics(db_path=str(db_path))
    await writer.initialize()
    now = datetime.now(UTC)
    await writer.add_metric(
        metric_name="conversation_count",
        value=10.0,
        system_id="system-1",
        timestamp=now - timedelta(hours=1),
    )
    await writer.add_metric(
        metric_name="conversation_count",
        value=20.0,
        system_id="system-1",
        timestamp=now,
    )
    await writer.aclose()

    loaded = TimeSeriesAnalytics(db_path=str(db_path))
    assert loaded.get_metric_names() == []
    await loaded.initialize()

    app = _DummyFastMCP()
    monkeypatch.setattr(
        "akosha.processing.embeddings.get_embedding_service",
        lambda: _make_embedding_service_stub(),
    )
    monkeypatch.setattr(
        "akosha.processing.knowledge_graph.KnowledgeGraphBuilder",
        lambda: MagicMock(),
    )
    monkeypatch.setattr(
        "akosha.mcp.tools.group_registers._try_create_hot_store",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "akosha.mcp.tools.group_registers._get_shared_kg_builder",
        lambda: MagicMock(),
    )

    server_mod.set_shared_analytics_service(loaded)
    try:
        await register_akosha_group(app)

        metrics = await app.registered["akosha_get_system_metrics"]()
        assert "conversation_count" in metrics["metric_names"]

        trend = await app.registered["akosha_analyze_trends"](
            metric_name="conversation_count",
            system_id="system-1",
            time_window_days=7,
        )
        assert "error" not in trend
        assert trend["trend_direction"] == "increasing"
    finally:
        await loaded.aclose()
        server_mod.set_shared_analytics_service(None)
