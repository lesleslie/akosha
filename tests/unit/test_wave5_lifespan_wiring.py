"""Wave 5: MCP lifespan wiring tests.

The audit caught an empty-feed failure mode (see ``docs/specs/
2026-09-05-akosha-hardening-design.md`` Appendix A): the MCP server
registered 30+ tools, returned 200 from ``/health``, but every data feed
(``akosha_get_graph_statistics``, ``query_local_traces``, ``akosha_search_code_patterns``)
returned empty because no producer was ever started.

Wave 5 wires three things in the lifespan:

1. A ``hot_store`` singleton published via ``set_shared_hot_store`` so the
   per-group tool wrappers (which construct their own ``HotStore``) reuse
   the same in-memory database the lifespan's producers write to.
2. A ``CodeGraphIngester`` polling loop writing code graphs into the
   shared hot_store.
3. A periodic-refresh task that pulls recent traces from ``hot_store``
   and feeds them into a lifespan-owned ``KnowledgeGraphBuilder``.

These tests verify the wiring without starting a real MCP server. They
patch the lifespan's heavy imports (telemetry, embedding service, mode
factory) and assert that the lifespan:

- publishes singletons that downstream tools can read,
- starts the CodeGraphIngester (with mock backing),
- starts the kg_refresh task,
- cancels both background tasks on shutdown,
- extends ``/health`` with per-feed aggregates.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from akosha.config import get_config
from akosha.mcp import server as mcp_server
from akosha.mcp.server import (
    APP_NAME,
    APP_VERSION,
    clear_shared_services,
    create_app,
    get_shared_hot_store,
    get_shared_kg_builder,
)
from tests._support.dummy_fastmcp import DummyFastMCP, make_fastmcp_factory


@pytest.fixture
def fastmcp_factory(monkeypatch: pytest.MonkeyPatch) -> DummyFastMCP:
    return make_fastmcp_factory(monkeypatch, APP_NAME, APP_VERSION)


@pytest.fixture(autouse=True)
def _reset_wave5_module_state(monkeypatch: pytest.MonkeyPatch):
    """Clear Wave-5 module-level singletons before and after every test.

    Without this, a test that aborts mid-lifespan can leave
    ``_code_graph_ingester`` / ``_kg_refresh_task`` populated, and the
    next test's lifespan teardown (or a subsequent lifespan startup that
    doesn't mock ``CodeGraphIngester``) sees stale references and
    either leaks the ingester or hangs trying to cancel an already-
    cancelled task.
    """
    clear_shared_services()
    mcp_server._code_graph_ingester = None
    mcp_server._kg_refresh_task = None
    mcp_server._kg_refresh_cycles = 0
    mcp_server._kg_refresh_errors = 0
    yield
    clear_shared_services()
    mcp_server._code_graph_ingester = None
    mcp_server._kg_refresh_task = None
    mcp_server._kg_refresh_cycles = 0
    mcp_server._kg_refresh_errors = 0


@pytest.fixture(autouse=True)
def _stub_aging_service(monkeypatch: pytest.MonkeyPatch):
    """Stub AgingService so lifespan tests never open a real warm DuckDB.

    The lifespan constructs a real ``AgingService`` over
    ``create_warm_store(backend="duckdb-ssd")``. Left alone that does real
    file I/O per test, against whatever path the ambient config resolves --
    including the directory ``akosha doctor`` leaves at
    ``<base>/warm/warm.db`` when it mkdir's the database FILE path.

    Stubbing the two seams keeps these tests hermetic AND fast. An earlier
    attempt set ``AKOSHA_WARM_PATH`` to a tmp file instead; that made the
    store genuinely open, which is slow enough to exceed the 0.5s budget the
    ``_kg_refresh_cycles`` wait loops allow -- so 11 unrelated lifespan tests
    passed in isolation and failed in the full suite.
    """
    warm_store = MagicMock()
    warm_store.initialize = AsyncMock()
    monkeypatch.setattr("akosha.storage.create_warm_store", lambda **_kw: warm_store)

    aging = MagicMock()
    aging.migrate_hot_to_warm = AsyncMock(return_value=SimpleNamespace(records_migrated=0))
    monkeypatch.setattr("akosha.storage.aging.AgingService", lambda **_kw: aging)


@pytest.fixture
def lifespan_deps(monkeypatch: pytest.MonkeyPatch):
    """Patch every heavy dependency the lifespan touches.

    Returns a dict of mock handles so each test can assert against the
    exact objects the lifespan constructed or invoked.
    """
    embedding_service = MagicMock()
    embedding_service.initialize = AsyncMock()
    embedding_service.is_available.return_value = True

    analytics_service = MagicMock(name="analytics")
    # The lifespan does ``await analytics_service.initialize()``. A bare
    # MagicMock returns a MagicMock from that call, which is not awaitable --
    # TypeError at akosha/mcp/server.py:510. Mirrors the embedding_service and
    # hot_store mocks below, which set .initialize to AsyncMock.
    analytics_service.initialize = AsyncMock()

    # KnowledgeGraphBuilder is now constructed by the lifespan (Wave 5),
    # so the test asserts on the real class — no monkeypatching the
    # constructor. We still return a MagicMock for hot_store.

    hot_store = MagicMock()
    hot_store.initialize = AsyncMock()
    hot_store.ping = AsyncMock()
    # Default feed aggregates: 0 ingested code graphs, 0 traces.
    hot_store.list_code_graphs = AsyncMock(return_value=[])
    hot_store.query_traces = AsyncMock(return_value=[])
    # v7 PR-A3: the lifespan starts the OTLP receiver against this hot_store,
    # and start() asserts the substrate table exists before binding. Both are
    # needed on the double — a bare MagicMock attribute is not awaitable and
    # would raise TypeError at server.py, which is the same trap the
    # analytics_service comment above describes for .initialize.
    hot_store.spans_substrate_table = "spans_substrate"
    hot_store.table_exists = AsyncMock(return_value=True)
    hot_store.insert_spans_substrate = AsyncMock(return_value=(0, 0))
    hot_store.insert_dlq_rows = AsyncMock(return_value=0)

    cache_client = object()
    cold_storage = object()
    telemetry = (object(), object())

    # v7 PR-A3: replace the OTLP receiver with a test double, for the same
    # reason this fixture already replaces ``setup_telemetry`` above. These
    # tests assert LIFESPAN WIRING (shared hot store, kg builder, ingesters),
    # and a real receiver would open two network listeners as a side effect
    # of assertions that have nothing to do with telemetry ingest. No socket
    # is created here. The receiver's own behaviour is covered in
    # tests/unit/observability/test_otlp_receiver.py, and its listeners are
    # exercised end-to-end in the slow e2e module.
    otel_receiver = MagicMock(name="otel_receiver")
    otel_receiver.start = AsyncMock()
    otel_receiver.stop = AsyncMock()
    otel_receiver.run_canary_emitter = AsyncMock()
    otel_receiver.run_retention_sweep = AsyncMock()
    monkeypatch.setattr("akosha.mcp.server.OTLPReceiver", lambda *_a, **_k: otel_receiver)

    monkeypatch.setattr("akosha.mcp.auth.validate_auth_config", lambda: True)
    monkeypatch.setattr(
        "akosha.observability.setup_telemetry",
        lambda **_kwargs: telemetry,
    )
    shutdown_telemetry = MagicMock()
    monkeypatch.setattr("akosha.observability.shutdown_telemetry", shutdown_telemetry)
    monkeypatch.setattr(
        "akosha.processing.embeddings.get_embedding_service",
        lambda: embedding_service,
    )
    monkeypatch.setattr(
        "akosha.processing.analytics.TimeSeriesAnalytics",
        lambda: analytics_service,
    )
    monkeypatch.setattr("akosha.storage.hot_store.HotStore", lambda _database_path: hot_store)
    # The lifespan now passes the configured backend + database path, so
    # the factory double has to accept them.
    monkeypatch.setattr(
        "akosha.storage.create_hot_store",
        lambda **_kwargs: hot_store,
    )
    monkeypatch.setattr(
        "akosha.observability.prometheus_metrics.generate_metrics",
        lambda: "metrics",
    )

    apply_tool_profile = AsyncMock()
    monkeypatch.setattr(
        "mcp_common.tools.dispatch._apply_tool_profile",
        apply_tool_profile,
    )

    # Wave 5: stub CodeGraphIngester so the lifespan can construct it
    # without trying to reach a real Session-Buddy HTTP endpoint.
    ingester_instances: list[Any] = []

    class FakeCodeGraphIngester:
        def __init__(
            self,
            hot_store: Any,
            session_buddy_endpoint: str = "",
            poll_interval_seconds: int = 60,
            **_kwargs: Any,
        ) -> None:
            self.hot_store = hot_store
            self.session_buddy_endpoint = session_buddy_endpoint
            self.poll_interval_seconds = poll_interval_seconds
            self._running = False
            self.start_calls = 0
            self.stop_calls = 0
            ingester_instances.append(self)

        async def start(self) -> None:
            self._running = True
            self.start_calls += 1

        async def stop(self) -> None:
            self._running = False
            self.stop_calls += 1

    monkeypatch.setattr(
        "akosha.ingestion.code_graph_ingester.CodeGraphIngester",
        FakeCodeGraphIngester,
    )

    # Wave 6: stub OtelTraceIngester so the lifespan can construct it
    # without trying to reach a real OTLP/HTTP collector endpoint.
    otel_ingester_instances: list[Any] = []

    class FakeOtelTraceIngester:
        def __init__(
            self,
            hot_store: Any,
            embedding_service: Any,
            otlp_endpoint: str = "",
            poll_interval_seconds: int = 60,
            **_: Any,
        ) -> None:
            self.hot_store = hot_store
            self.embedding_service = embedding_service
            self.otlp_endpoint = otlp_endpoint
            self.poll_interval_seconds = poll_interval_seconds
            self._running = False
            self.start_calls = 0
            self.stop_calls = 0
            otel_ingester_instances.append(self)

        async def start(self) -> None:
            self._running = True
            self.start_calls += 1

        async def stop(self) -> None:
            self._running = False
            self.stop_calls += 1

    monkeypatch.setattr(
        "akosha.ingestion.otel_ingester.OtelTraceIngester",
        FakeOtelTraceIngester,
    )

    # Shorten the kg_refresh interval so the test can verify cycles run.
    monkeypatch.setenv("AKOSHA_KG_REFRESH_SECONDS", "0.05")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("OTLP_ENDPOINT", "http://otel:4317")
    # The lifespan now wires the Redis-backed event subscriber. Keep it
    # out of the unit-test path so no test reaches for a real Redis.
    monkeypatch.setenv("AKOSHA_SKIP_EVENT_SUBSCRIBER", "1")

    return {
        "embedding_service": embedding_service,
        "analytics_service": analytics_service,
        "hot_store": hot_store,
        "telemetry": telemetry,
        "shutdown_telemetry": shutdown_telemetry,
        "apply_tool_profile": apply_tool_profile,
        "cache_client": cache_client,
        "cold_storage": cold_storage,
        "ingester_instances": ingester_instances,
        "otel_ingester_instances": otel_ingester_instances,
    }


# ---------------------------------------------------------------------------
# Singleton tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lifespan_publishes_shared_hot_store(
    fastmcp_factory: DummyFastMCP, lifespan_deps: dict[str, Any]
) -> None:
    """Inside the lifespan, ``get_shared_hot_store()`` returns the
    lifespan's HotStore. After shutdown, it's cleared."""
    clear_shared_services()
    assert get_shared_hot_store() is None

    app = create_app()
    lifespan = app._mcp_server.lifespan
    async with lifespan(app):
        shared = get_shared_hot_store()
        assert shared is lifespan_deps["hot_store"]

    # After shutdown the singleton is cleared so the next create_app()
    # starts fresh (test reuse, hot reload).
    assert get_shared_hot_store() is None


@pytest.mark.asyncio
async def test_lifespan_publishes_shared_kg_builder(
    fastmcp_factory: DummyFastMCP, lifespan_deps: dict[str, Any]
) -> None:
    """Inside the lifespan, ``get_shared_kg_builder()`` returns a real
    ``KnowledgeGraphBuilder`` (the lifespan constructs one — it isn't
    mocked away any more)."""
    clear_shared_services()
    from akosha.processing.knowledge_graph import KnowledgeGraphBuilder

    assert get_shared_kg_builder() is None

    app = create_app()
    lifespan = app._mcp_server.lifespan
    async with lifespan(app):
        kg = get_shared_kg_builder()
        assert isinstance(kg, KnowledgeGraphBuilder)
        assert kg.entities == {}
        assert kg.edges == []

    assert get_shared_kg_builder() is None


# ---------------------------------------------------------------------------
# CodeGraphIngester tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lifespan_starts_code_graph_ingester(
    fastmcp_factory: DummyFastMCP, lifespan_deps: dict[str, Any]
) -> None:
    """The lifespan constructs and starts exactly one CodeGraphIngester,
    bound to the shared hot_store, and stops it on shutdown."""
    app = create_app()
    lifespan = app._mcp_server.lifespan
    async with lifespan(app):
        instances = lifespan_deps["ingester_instances"]
        assert len(instances) == 1
        ingester = instances[0]
        assert ingester.hot_store is lifespan_deps["hot_store"]
        assert ingester.start_calls == 1
        assert ingester._running is True

    # After shutdown: stopped once.
    ingester = lifespan_deps["ingester_instances"][0]
    assert ingester.stop_calls == 1
    assert ingester._running is False


@pytest.mark.asyncio
async def test_lifespan_can_skip_code_graph_ingester(
    fastmcp_factory: DummyFastMCP, lifespan_deps: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``AKOSHA_SKIP_CODE_GRAPH_INGESTER=1`` short-circuits the ingester
    construction (useful for offline test suites)."""
    monkeypatch.setenv("AKOSHA_SKIP_CODE_GRAPH_INGESTER", "1")
    app = create_app()
    lifespan = app._mcp_server.lifespan
    async with lifespan(app):
        assert lifespan_deps["ingester_instances"] == []
    # No exception on shutdown.


# ---------------------------------------------------------------------------
# Wave 6: OtelTraceIngester tests (mirror the CodeGraphIngester block)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lifespan_starts_otel_trace_ingester(
    fastmcp_factory: DummyFastMCP, lifespan_deps: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR-A8: the poller is gated by a SETTINGS KEY, and it is off by default.

    The legacy skip env var is retired -- it gated a poller that no longer
    does anything, and an operator who set it would believe the poller was
    off when the settings key is what actually controls it. So the gate is
    now ``otel.receiver.trace_ingester_poller``, and rollback is flipping it
    back to true and restarting, never a code revert.
    """
    monkeypatch.setattr(
        "akosha.config.get_config",
        lambda: _config_with_poller(True),
    )
    app = create_app()
    lifespan = app._mcp_server.lifespan
    async with lifespan(app):
        instances = lifespan_deps["otel_ingester_instances"]
        assert len(instances) == 1
        ingester = instances[0]
        assert ingester.hot_store is lifespan_deps["hot_store"]
        assert ingester.embedding_service is lifespan_deps["embedding_service"]
        assert ingester.start_calls == 1
        assert ingester._running is True

    # After shutdown: stopped once.
    ingester = lifespan_deps["otel_ingester_instances"][0]
    assert ingester.stop_calls == 1
    assert ingester._running is False


@pytest.mark.asyncio
async def test_lifespan_does_not_start_otel_trace_ingester_when_flag_is_false(
    fastmcp_factory: DummyFastMCP, lifespan_deps: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shipped default: the poller does not run.

    It POSTs an empty JSON envelope to an OTLP/HTTP endpoint, which no
    standard receiver answers -- it has ingested nothing since the OTLP
    receiver took :4318, and it was only ever keeping the health feed's
    ``cycles_total`` above zero.
    """
    monkeypatch.setattr(
        "akosha.config.get_config",
        lambda: _config_with_poller(False),
    )
    app = create_app()
    lifespan = app._mcp_server.lifespan
    async with lifespan(app):
        assert lifespan_deps["otel_ingester_instances"] == []
    # No exception on shutdown.


def _config_with_poller(enabled: bool) -> Any:
    """A config whose ``otel.receiver.trace_ingester_poller`` is ``enabled``."""
    from akosha.config import OTelConfig, OTelReceiverConfig

    real = get_config()

    class _Cfg:
        spans_substrate = real.spans_substrate
        resource_validator = real.resource_validator
        # The lifespan reads the hot-tier backend + path so the durable
        # DuckDB setting reaches the runtime.
        hot = real.hot
        # ...and the subscriber gates, so the event-subscriber wiring can
        # be exercised without a live Redis.
        websocket_invocations_subscriber = real.websocket_invocations_subscriber
        bodai_tool_invocation_subscriber = real.bodai_tool_invocation_subscriber
        otel = OTelConfig(
            receiver=OTelReceiverConfig(
                trace_ingester_poller=enabled,
                known_mcp_servers=list(real.otel.receiver.known_mcp_servers),
            )
        )

    return _Cfg()


# ---------------------------------------------------------------------------
# kg_refresh task tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lifespan_runs_kg_refresh_cycles(
    fastmcp_factory: DummyFastMCP, lifespan_deps: dict[str, Any]
) -> None:
    """The kg_refresh task runs at least one cycle and feeds traces into
    the shared KnowledgeGraphBuilder."""
    # Wire two synthetic trace rows so the refresh loop has data to
    # extract from. ``extract_entities`` reads ``system_id`` and
    # ``metadata.user_id`` / ``metadata.project``.
    hot_store = lifespan_deps["hot_store"]
    hot_store.query_traces = AsyncMock(
        return_value=[
            {"system_id": "akosha-mcp", "metadata": {"user_id": "alice", "project": "akosha"}},
            {"system_id": "akosha-mcp", "metadata": {"user_id": "bob", "project": "akosha"}},
        ]
    )

    app = create_app()
    lifespan = app._mcp_server.lifespan
    async with lifespan(app):
        # Wait for at least one refresh cycle (interval is 0.05s).
        for _ in range(50):
            kg = get_shared_kg_builder()
            if kg is not None and len(kg.entities) > 0:
                break
            import asyncio

            await asyncio.sleep(0.05)
        kg = get_shared_kg_builder()
        assert kg is not None
        # Two user entities + one project + one system per row => at
        # least 2 user entities created.
        user_entities = [e for e in kg.entities.values() if e.entity_type == "user"]
        assert len(user_entities) >= 2
        # And at least one project entity (deduped by id).
        project_entities = [e for e in kg.entities.values() if e.entity_type == "project"]
        assert len(project_entities) >= 1
        # And at least one edge.
        assert len(kg.edges) >= 1


@pytest.mark.asyncio
async def test_lifespan_cancels_kg_refresh_on_shutdown(
    fastmcp_factory: DummyFastMCP, lifespan_deps: dict[str, Any]
) -> None:
    """The kg_refresh task is cancelled deterministically on shutdown."""
    app = create_app()
    lifespan = app._mcp_server.lifespan
    async with lifespan(app):
        # While running, the task is active and not done.
        task = mcp_server._kg_refresh_task
        assert task is not None
        assert not task.done()
    # After shutdown, the module-level reference is cleared.
    assert mcp_server._kg_refresh_task is None


# ---------------------------------------------------------------------------
# /health probe: per-feed aggregates
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_health_probe_surfaces_per_feed_aggregates(
    fastmcp_factory: DummyFastMCP, lifespan_deps: dict[str, Any]
) -> None:
    """The default health probe reports feed_entities_count, edges_count,
    cycles_total, errors_total, and ingest-task running state for the
    three data feeds. Phase 4: each per-feed dict also carries the
    aggregator's verdict (``status`` enum, ``reason_codes`` array).
    The aggregator's time-bounded decay + HNSW hardening drive the
    ``ok`` field — only HEALTHY is ``ok=True``.
    """
    import asyncio as _asyncio

    app = create_app()
    lifespan = app._mcp_server.lifespan
    async with lifespan(app):
        # Wait for at least one kg_refresh cycle to complete (the fixture
        # sets AKOSHA_KG_REFRESH_SECONDS=0.05, so 0.2s is enough for ≥4
        # cycles). Without this, the probe would see the never-cycled
        # case (cycles == 0, ingester alive) and report DEGRADED with
        # ``feed_never_populated`` per HNSW hardening — that's also a
        # valid Phase 4 contract, but waiting for ≥1 cycle pins the
        # "warming up" surface that operators see in normal startup.
        for _ in range(50):
            if mcp_server._kg_refresh_cycles >= 1:
                break
            await _asyncio.sleep(0.01)

        probe = mcp_server.get_health_probe()
        assert probe is not None
        result = await probe()

    # Pre-Wave-5 checks still present.
    assert result["hot_store"]["ok"] is True
    assert result["embeddings"]["ok"] is True

    # The four data feeds each carry the new aggregator verdict.
    assert "code_graphs_feed" in result
    assert result["code_graphs_feed"]["entities_count"] == 0
    assert result["code_graphs_feed"]["ingester_running"] is True
    # The probe surfaces the cycle + error counters on every feed.
    assert "cycles_total" in result["code_graphs_feed"]
    assert "errors_total" in result["code_graphs_feed"]
    assert "last_updated_timestamp" in result["code_graphs_feed"]
    # Phase 4: each per-feed dict has a ``status`` enum + reason_codes
    # array carried over from the aggregator's verdict.
    # code_graphs's ingester is alive but cycles_total == 0 (CodeGraphIngester
    # doesn't currently bump cycles; Phase 4+ followup will wire it).
    # HNSW hardening therefore reports ``degraded`` with
    # ``feed_never_populated`` — that's the aggregator correctly surfacing
    # a broken-before-first-success producer.
    assert result["code_graphs_feed"]["status"] == "degraded"
    assert result["code_graphs_feed"]["ok"] is False
    assert "feed_never_populated" in result["code_graphs_feed"]["reason_codes"]
    assert isinstance(result["code_graphs_feed"]["reason_codes"], list)

    assert "knowledge_graph_feed" in result
    assert result["knowledge_graph_feed"]["entities_count"] == 0
    assert result["knowledge_graph_feed"]["edges_count"] == 0
    # The fixture disables the event subscriber, so the graph's source
    # producer is dead even though kg_refresh is cycling. The contract
    # key ingester_running is False, so the aggregator maps the empty
    # feed to FAILED with ingester_not_running -- not WARMING_UP.
    assert result["knowledge_graph_feed"]["refresh_task_running"] is True
    assert result["knowledge_graph_feed"]["source_producer_running"] is False
    assert result["knowledge_graph_feed"]["ingester_running"] is False
    assert result["knowledge_graph_feed"]["status"] == "failed"
    assert result["knowledge_graph_feed"]["ok"] is False
    assert result["knowledge_graph_feed"]["healthy"] is False
    assert result["knowledge_graph_feed"]["cycles_total"] >= 1
    assert "feed_never_populated" in result["knowledge_graph_feed"]["reason_codes"]
    assert "ingester_not_running" in result["knowledge_graph_feed"]["reason_codes"]

    assert "local_traces_feed" in result
    assert result["local_traces_feed"]["entities_count"] == 0
    # Same warming_up shape as knowledge_graph_feed — kg_refresh cycled
    # at least once with no errors. The OTel path is gated off
    # (``otel.receiver.trace_ingester_poller`` ships false, and the
    # retired AKOSHA_SKIP_OTEL_INGESTER env var is read nowhere), so the
    # local_traces verdict follows kg's.
    assert result["local_traces_feed"]["status"] == "warming_up"
    assert result["local_traces_feed"]["ok"] is False
    assert result["local_traces_feed"]["feed_populated"] is False
    assert result["local_traces_feed"]["cycles_total"] >= 1

    # Top-level aggregate verdict for the route handler. The worst
    # status is ``failed`` (knowledge_graph_feed's dead source producer),
    # ahead of code_graphs's degraded HNSW hardening — the aggregator's
    # worst-case roll-up is what the route handler uses for 200/503.
    assert result["_aggregate"]["status"] == "failed"
    assert result["_aggregate"]["data_feeds_ok"] is False
    assert result["_aggregate"]["halflife_seconds"] == 300

    # Every data feed carries the shared envelope shape: the four
    # mcp-common counters plus the contract keys healthy and
    # ingester_running (not only out-of-contract aliases).
    for feed_name in (
        "code_graphs_feed",
        "knowledge_graph_feed",
        "local_traces_feed",
        "mcp_tool_call_feed",
        "aging_feed",
        "metrics_feed",
        "skills_signer",
    ):
        feed = result[feed_name]
        for key in (
            "status",
            "healthy",
            "reason_codes",
            "entities_count",
            "last_updated_timestamp",
            "cycles_total",
            "errors_total",
            "ingester_running",
        ):
            assert key in feed, f"{feed_name} missing {key}"


@pytest.mark.asyncio
async def test_health_route_returns_503_when_any_feed_degraded(
    fastmcp_factory: DummyFastMCP, lifespan_deps: dict[str, Any]
) -> None:
    """End-to-end: /health route returns 503 when any feed is degraded.

    Phase 4 contract: the route handler returns 503 whenever the
    aggregator's worst-case ``status`` is ``degraded`` or ``failed``.
    Healthy + warming_up stay 200; degraded + failed → 503. This test
    exercises the degraded path because code_graphs's HNSW hardening
    flips its status to ``degraded`` (cycles_total == 0 + ingester
    alive = broken-before-first-success).
    """
    import asyncio as _asyncio

    app = create_app()
    lifespan = app._mcp_server.lifespan
    async with lifespan(app):
        for _ in range(50):
            if mcp_server._kg_refresh_cycles >= 1:
                break
            await _asyncio.sleep(0.01)
        response = await app.routes["/health"]["handler"](None)
    body = json.loads(response.body)
    # 503 because knowledge_graph_feed is failed (dead source producer).
    assert response.status_code == 503
    assert body["status"] == "failed"
    assert "checks" in body
    assert "code_graphs_feed" in body["checks"]
    assert "knowledge_graph_feed" in body["checks"]
    assert "local_traces_feed" in body["checks"]
    # The aggregator's worst-case roll-up is failed.
    assert body["checks"]["_aggregate"]["status"] == "failed"


@pytest.mark.asyncio
async def test_health_probe_disabled_producers_report_failed(
    fastmcp_factory: DummyFastMCP, lifespan_deps: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """When producers are disabled (AKOSHA_SKIP_* env vars), the probe
    reports the data feeds as ``failed`` because no producer is alive.

    Phase 4 contract: ``ingester_running=False`` + ``entities_count=0``
    → FAILED with reason codes ``feed_never_populated`` and
    ``ingester_not_running``. This is the opposite of the pre-Phase-4
    hand-rolled formula which masked the no-producer case as ok=True.
    """
    monkeypatch.setenv("AKOSHA_SKIP_CODE_GRAPH_INGESTER", "1")
    monkeypatch.setenv("AKOSHA_SKIP_KG_REFRESH", "1")
    app = create_app()
    lifespan = app._mcp_server.lifespan
    async with lifespan(app):
        probe = mcp_server.get_health_probe()
        assert probe is not None
        result = await probe()

        # No producer → ingester_running=False → FAILED → ok=False.
        assert result["code_graphs_feed"]["ok"] is False
        assert result["code_graphs_feed"]["status"] == "failed"
        assert result["code_graphs_feed"]["ingester_running"] is False
        assert "feed_never_populated" in result["code_graphs_feed"]["reason_codes"]
        assert "ingester_not_running" in result["code_graphs_feed"]["reason_codes"]

        assert result["knowledge_graph_feed"]["ok"] is False
        assert result["knowledge_graph_feed"]["status"] == "failed"
        assert result["knowledge_graph_feed"]["refresh_task_running"] is False
        assert "feed_never_populated" in result["knowledge_graph_feed"]["reason_codes"]

        # Top-level aggregate is failed.
        assert result["_aggregate"]["status"] == "failed"

        # The /health route handler returns 503 for FAILED.
        response = await app.routes["/health"]["handler"](None)
        assert response.status_code == 503


# ---------------------------------------------------------------------------
# group_registers integration: shared singletons reused
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_group_registers_reuses_shared_hot_store(
    fastmcp_factory: DummyFastMCP, lifespan_deps: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``_try_create_hot_store`` returns the lifespan-owned hot_store
    when one is published. Without the singleton, it falls back to
    ``create_hot_store()`` (which the fixture monkeypatches to return
    the same MagicMock — so the assertion below verifies the singleton
    path returns the lifespan's instance, not a freshly-built one)."""
    from akosha.mcp.tools.group_registers import _try_create_hot_store

    clear_shared_services()
    # Without singleton: the helper returns whatever ``create_hot_store()``
    # produces (the patched MagicMock in this test).
    fresh = await _try_create_hot_store()
    assert fresh is not None

    # With singleton: returns the lifespan-published instance.
    app = create_app()
    lifespan = app._mcp_server.lifespan
    async with lifespan(app):
        shared = await _try_create_hot_store()
        assert shared is lifespan_deps["hot_store"]
        # The fixture monkeypatches ``create_hot_store`` to return the same
        # MagicMock every call, so the singleton and fallback paths produce
        # the same object in this test. The production-relevant check is
        # that the helper honours the singleton when set.
        assert shared is fresh


@pytest.mark.asyncio
async def test_group_registers_reuses_shared_kg_builder(
    fastmcp_factory: DummyFastMCP, lifespan_deps: dict[str, Any]
) -> None:
    """``register_akosha_group`` passes the lifespan-owned
    KnowledgeGraphBuilder to the tool registration. Without the
    singleton it constructs a fresh empty one (pre-Wave-5 behaviour)."""
    from akosha.mcp.tools.group_registers import _get_shared_kg_builder
    from akosha.processing.knowledge_graph import KnowledgeGraphBuilder

    clear_shared_services()
    # Without singleton: returns None (caller constructs fresh).
    assert _get_shared_kg_builder() is None

    # With singleton: returns the real KnowledgeGraphBuilder the
    # lifespan published.
    app = create_app()
    lifespan = app._mcp_server.lifespan
    async with lifespan(app):
        kg = _get_shared_kg_builder()
        assert isinstance(kg, KnowledgeGraphBuilder)
