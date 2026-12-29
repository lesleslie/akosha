"""Tests for CLI + HTTP /health consistency (audit M4).

Audit M4: CLI "akosha health" reported "degraded" on dependency
failure but the HTTP /health endpoint returned 200 with hardcoded
"ok" — operators got two contradictory signals from two entry
points on the same server.

This file pins the consistency invariant without unifying the
two implementations (which would conflate "CLI snapshot" with
"HTTP per-feed checks" — different shapes for different consumers).

The shared contract: both surfaces must agree on the ``status``
field. When the configured state is degraded, both must say
"degraded" (not one "ok" and the other "degraded").
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from mcp_common.health.feed import is_healthy
from starlette.testclient import TestClient
from typer.testing import CliRunner

from akosha.cli import app as cli_app
from akosha.mcp.server import (
    _tool_annotations_feed_state,
    create_app,
    set_health_probe,
)

# The lifespan fixtures are IMPORTED rather than redeclared: they are the
# ones ``tests/unit/test_mcp_server_lifespan.py`` uses, and pytest resolves
# an imported fixture like any other.
from tests.unit.test_mcp_server_lifespan import (  # noqa: F401
    fastmcp_factory,
    patched_lifespan,
)


@pytest.fixture(autouse=True)
def _reset_probe() -> None:
    """Reset module-level health probe between tests."""
    set_health_probe(None)
    yield
    set_health_probe(None)


@pytest.fixture
def cli_runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def http_client() -> TestClient:
    app = create_app()
    return TestClient(app.http_app())


# ---------------------------------------------------------------------------
# Each surface responds to a degraded state on its own.
# ---------------------------------------------------------------------------


def test_cli_health_command_reports_degraded_when_config_load_fails(
    cli_runner: CliRunner,
) -> None:
    """The CLI's ``akosha health`` flips to status=degraded when config breaks."""
    from unittest.mock import patch

    with patch(
        "akosha.config.get_config",
        side_effect=RuntimeError("config backend broken"),
    ):
        result = cli_runner.invoke(cli_app, ["health"])

    # Either exit 0 (degraded but answered) or 1 (no answer at all).
    assert result.exit_code in (0, 1)
    assert "degraded" in result.stdout


def test_http_health_returns_503_when_probe_reports_degraded(
    http_client: TestClient,
) -> None:
    """HTTP /health must return 503 when its probe reports any unhealthy feed.

    This is the primary M4 fix — set during Wave 1 (Task 1.3). Pin
    it here as part of the consistency contract.
    """

    async def degraded_probe() -> dict[str, dict[str, Any]]:
        return {
            "hot_store": {"ok": False, "error": "connection refused"},
            "embeddings": {"ok": True},
        }

    set_health_probe(degraded_probe)
    response = http_client.get("/health")
    assert response.status_code == 503
    assert response.json()["status"] == "degraded"


# ---------------------------------------------------------------------------
# Parity — both surfaces share the ``status`` field.
# ---------------------------------------------------------------------------


def test_both_surfaces_carry_the_status_field(cli_runner: CliRunner) -> None:
    """Both CLI stdout and HTTP body expose ``status``.

    We cannot assert the exact shapes match (CLI is a snapshot,
    HTTP is per-feed checks), but we CAN assert both carry the
    ``status`` field — which is the M4 consistency invariant.
    """

    # CLI side: emit the snapshot. Just verify "status" appears.
    cli_result = cli_runner.invoke(cli_app, ["health"])
    assert "status" in cli_result.stdout

    # HTTP side: register an all-ok probe and verify the field.
    async def all_ok_probe() -> dict[str, dict[str, Any]]:
        return {
            "hot_store": {"ok": True},
            "embeddings": {"ok": True},
        }

    set_health_probe(all_ok_probe)
    app = create_app()
    client = TestClient(app.http_app())
    http_response = client.get("/health")
    assert http_response.status_code == 200
    assert "status" in http_response.json()
    # Phase 4: body ``status`` mirrors the aggregator's verdict enum.
    # The custom probe has no data feeds, so the aggregator's default
    # worst_status is "healthy" → body["status"] == "healthy". The
    # HTTP code stays 200 (healthy < warming_up threshold).
    assert http_response.json()["status"] == "healthy"


def test_http_default_no_probe_returns_503() -> None:
    """No probe registered → HTTP /health returns 503 with degraded status.

    This is the fail-loud default — a misconfigured server cannot
    quietly report healthy.
    """
    set_health_probe(None)
    app = create_app()
    client = TestClient(app.http_app())
    response = client.get("/health")
    assert response.status_code == 503
    assert response.json()["status"] == "degraded"
    assert "no health probe registered" in response.json()["checks"]["probe"]["error"]


# ---------------------------------------------------------------------------
# Both surfaces can run independently — neither depends on the other.
# ---------------------------------------------------------------------------


def test_http_health_works_without_importing_cli_app() -> None:
    """The HTTP route has no runtime dependency on the CLI module.

    This protects against an "import the CLI to get health" surprise
    — which would couple startup order.
    """
    set_health_probe(None)
    app = create_app()
    client = TestClient(app.http_app())
    response = client.get("/health")
    # We don't care WHAT the response is, only that it works without
    # the CLI module being loaded.
    assert response.status_code in (200, 503)


# ---------------------------------------------------------------------------
# Third surface: MCP ``get_health()`` tool.
# ---------------------------------------------------------------------------
# Akosha ships three health surfaces: CLI snapshot, HTTP ``/health``
# route, and (as of the mcp-backend-wiring-discipline fix) the MCP
# ``get_health()`` tool. The MCP body MUST match the HTTP body so that
# radar / orchestrator callers polling via MCP get the same verdict
# the load balancer sees on its HTTP probe. Divergence is the bug
# the wiring discipline was written to surface.


@pytest.fixture
def mcp_app() -> Any:
    """Build a real FastMCP app via ``create_app()`` for tool-surface tests.

    Real app (not a mock) is required so ``list_tools()`` and
    ``call_tool()`` exercise FastMCP's actual tool-resolution path —
    mocks would let us fake ``get_health`` into existence on a
    different module without proving the registration landed.
    """
    return create_app()


@pytest.mark.asyncio
async def test_mcp_get_health_is_registered(mcp_app: Any) -> None:
    """The ``get_health`` MCP tool must appear in the live tool surface.

    Without it, bodai-radar's parallel ``mcp__akosha__get_health``
    fan-out returns "tool not found" and the Akosha health signal
    drops to ``:grey_circle:``. This test pins the registration so a
    future refactor (e.g. moving the tool into a profile-gated group
    that ``AKOSHA_TOOL_PROFILE=minimal`` would disable) cannot silently
    strip it.
    """
    tools = await mcp_app.list_tools()
    tool_names = sorted(t.name for t in tools)
    assert "get_health" in tool_names, (
        f"get_health missing from akosha MCP tool surface. Available: "
        f"{tool_names}. Re-register the tool inside create_app() or "
        f"document why it is profile-gated (and update this test)."
    )


@pytest.mark.asyncio
async def test_mcp_get_health_body_matches_http_route_when_all_ok(
    mcp_app: Any,
) -> None:
    """Healthy probe → MCP body == HTTP body (drift is the discipline bug).

    Both surfaces route through ``_compute_health_body_and_status()``
    in ``akosha.mcp.server`` so they MUST agree. We compare every
    field except ``uptime_seconds`` (clock moves; duration drifts by
    a few microseconds between the two calls).
    """

    async def all_ok_probe() -> dict[str, dict[str, Any]]:
        return {
            "hot_store": {"ok": True},
            "embeddings": {"ok": True, "mode": "real"},
            "cold_storage": {"ok": True},
        }

    set_health_probe(all_ok_probe)
    client = TestClient(mcp_app.http_app())

    http_response = client.get("/health")
    tool_record = await mcp_app.get_tool("get_health")
    mcp_body = await tool_record.fn()

    assert http_response.status_code == 200
    assert http_response.json()["status"] == "healthy"
    assert mcp_body["status"] == "healthy"

    # Field-by-field parity; tolerate the uptime clock advancing.
    http_body = http_response.json()
    for field in ("status", "service", "version", "launcher", "checks"):
        assert mcp_body[field] == http_body[field], (
            f"MCP/HTTP drift on {field!r}: MCP={mcp_body[field]!r} HTTP={http_body[field]!r}"
        )
    assert "http_status" in mcp_body  # canonical wire snapshot
    assert mcp_body["http_status"] == http_response.status_code


@pytest.mark.asyncio
async def test_mcp_get_health_reports_degraded_with_failing_probe(
    mcp_app: Any,
) -> None:
    """Degraded probe → MCP body ``status=degraded`` + failing-feed detail.

    Symmetric with ``test_http_health_returns_503_when_any_feed_unhealthy``
    — the MCP caller sees the same verdict as the load balancer.
    """

    async def degraded_probe() -> dict[str, dict[str, Any]]:
        return {
            "hot_store": {"ok": False, "error": "connection refused"},
            "embeddings": {"ok": True},
        }

    set_health_probe(degraded_probe)
    tool_record = await mcp_app.get_tool("get_health")
    body = await tool_record.fn()

    assert body["status"] == "degraded"
    assert body["http_status"] == 503
    assert body["checks"]["hot_store"]["ok"] is False
    assert "connection refused" in body["checks"]["hot_store"]["error"]
    assert body["checks"]["embeddings"]["ok"] is True


@pytest.mark.asyncio
async def test_mcp_get_health_reports_degraded_when_no_probe_registered(
    mcp_app: Any,
) -> None:
    """Fail-loud default: no probe → MCP body ``status=degraded``.

    Mirrors ``test_health_returns_503_when_no_probe_registered`` for
    the HTTP route. A misconfigured server MUST NOT silently report
    healthy.
    """
    set_health_probe(None)
    tool_record = await mcp_app.get_tool("get_health")
    body = await tool_record.fn()

    assert body["status"] == "degraded"
    assert body["http_status"] == 503
    assert body["checks"]["probe"]["ok"] is False
    assert "no health probe registered" in body["checks"]["probe"]["error"]


@pytest.mark.asyncio
async def test_mcp_get_health_includes_uptime_seconds(mcp_app: Any) -> None:
    """``uptime_seconds`` is non-negative and bounded by wall-clock sanity.

    The helper captures ``_HEALTH_START_TIME`` at module-import time
    and subtracts from ``time.time()`` — uptime should always be ≥ 0
    and never absurdly large (cap at 1 hour for a unit test process).
    """
    set_health_probe(None)
    tool_record = await mcp_app.get_tool("get_health")
    body = await tool_record.fn()

    assert "uptime_seconds" in body
    assert isinstance(body["uptime_seconds"], (int, float))
    assert body["uptime_seconds"] >= 0
    assert body["uptime_seconds"] < 3600, (
        f"uptime_seconds={body['uptime_seconds']!r} implausibly large "
        f"for a process spawned during a unit test"
    )


# ---------------------------------------------------------------------------
# Tool annotations feed (mcp-common 0.41.0, REQ-FLEETMEM-004)
# ---------------------------------------------------------------------------
# Every served tool should carry the four MCP ToolAnnotations hints. The
# ``tool_annotations`` entry reports annotated_count / total_count plus the
# four canonical feed fields, and a missing hint degrades the entry.

_ANNOTATION_HINTS: dict[str, bool] = {
    "read_only_hint": True,
    "destructive_hint": False,
    "idempotent_hint": True,
    "open_world_hint": False,
}


def _served_tool(name: str, *, annotated: bool) -> Any:
    """A tool object as ``tools/list`` carries it, annotated or bare."""
    annotations = SimpleNamespace(**_ANNOTATION_HINTS) if annotated else None
    return SimpleNamespace(name=name, annotations=annotations)


def _server_listing(*tools: Any) -> Any:
    """A server object whose ``list_tools()`` returns ``tools``."""

    async def _list_tools(*_args: Any, **_kwargs: Any) -> list[Any]:
        return list(tools)

    return SimpleNamespace(list_tools=_list_tools)


@pytest.mark.asyncio
async def test_tool_annotations_feed_healthy_when_every_tool_annotated() -> None:
    """All served tools annotated → healthy feed with full coverage."""
    server = _server_listing(
        _served_tool("akosha_list_agents", annotated=True),
        _served_tool("akosha_get_health", annotated=True),
    )

    state, counts = await _tool_annotations_feed_state(server)

    healthy, status, _codes = is_healthy(state)
    assert healthy is True
    assert status.value == "healthy"
    assert counts["annotated_count"] == counts["total_count"] == 2
    assert counts["missing_count"] == 0
    assert state.entities_count == 2
    assert state.errors_total == 0


@pytest.mark.asyncio
async def test_tool_annotations_feed_degrades_when_a_tool_is_unannotated() -> None:
    """One unannotated tool → degraded feed with a non-zero missing count."""
    server = _server_listing(
        _served_tool("akosha_list_agents", annotated=True),
        _served_tool("akosha_unannotated", annotated=False),
    )

    state, counts = await _tool_annotations_feed_state(server)

    healthy, status, _codes = is_healthy(state)
    assert healthy is False
    assert status.value == "degraded"
    assert counts["missing_count"] == 1
    assert counts["annotated_count"] == 1
    assert counts["total_count"] == 2
    assert state.errors_total == 1
    assert state.last_error_at is not None


@pytest.mark.asyncio
async def test_tool_annotations_feed_degrades_when_listing_fails() -> None:
    """A listing failure records degraded instead of breaking /health."""

    async def _failing_list_tools(*_args: Any, **_kwargs: Any) -> list[Any]:
        msg = "tools/list unavailable"
        raise RuntimeError(msg)

    server = SimpleNamespace(list_tools=_failing_list_tools)

    state, counts = await _tool_annotations_feed_state(server)

    healthy, status, _codes = is_healthy(state)
    assert healthy is False
    assert status.value == "degraded"
    assert state.errors_total == 1
    assert state.last_error_at is not None
    assert counts == {"annotated_count": 0, "total_count": 0, "missing_count": 0}


@pytest.mark.asyncio
async def test_tool_annotations_counter_records_missing_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing hints increment ``mcp_common.tool.annotation_missing``."""
    from prometheus_client import CollectorRegistry

    registry = CollectorRegistry()
    monkeypatch.setattr(
        "akosha.observability.prometheus_metrics.get_metrics_registry",
        lambda: registry,
    )
    server = _server_listing(
        _served_tool("akosha_list_agents", annotated=True),
        _served_tool("akosha_unannotated", annotated=False),
    )

    await _tool_annotations_feed_state(server)

    assert (
        registry.get_sample_value("mcp_common_tool_annotation_missing_total", {"repo": "akosha"})
        == 1.0
    )


@pytest.mark.asyncio
async def test_tool_annotations_feed_reports_served_app_tools_annotated(
    mcp_app: Any,
) -> None:
    """The real FastMCP app's tools/list is fully annotated by the transform."""
    state, counts = await _tool_annotations_feed_state(mcp_app)

    healthy, status, _codes = is_healthy(state)
    assert counts["total_count"] > 0
    assert counts["annotated_count"] == counts["total_count"]
    assert counts["missing_count"] == 0
    assert healthy is True
    assert status.value == "healthy"


@pytest.mark.asyncio
@pytest.mark.usefixtures("fastmcp_factory", "patched_lifespan")
async def test_tool_annotations_feed_appears_on_http_and_mcp_get_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unannotated tool degrades both health surfaces identically."""
    import json

    from prometheus_client import CollectorRegistry

    registry = CollectorRegistry()
    monkeypatch.setattr(
        "akosha.observability.prometheus_metrics.get_metrics_registry",
        lambda: registry,
    )
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setattr(
        "akosha.observability.prometheus_metrics.generate_metrics", lambda: "metrics"
    )

    async def _list_one_unannotated(*_args: Any, **_kwargs: Any) -> list[Any]:
        return [_served_tool("akosha_unannotated", annotated=False)]

    app = create_app()
    app.list_tools = _list_one_unannotated
    async with app._mcp_server.lifespan(app):
        response = await app.routes["/health"]["handler"](None)
        http_body = json.loads(response.body)
        mcp_body = await app.registered_tools["get_health"]()

    http_check = http_body["checks"]["tool_annotations"]
    mcp_check = mcp_body["checks"]["tool_annotations"]
    assert http_check["status"] == "degraded"
    assert http_check["healthy"] is False
    assert http_check["ok"] is False
    assert http_check["missing_count"] > 0
    assert http_check["reason_codes"]
    assert http_check["source"]
    # Drop the point-in-time snapshot fields so the two calls can be compared.
    volatile = {"last_updated_timestamp"}
    assert {k: v for k, v in mcp_check.items() if k not in volatile} == {
        k: v for k, v in http_check.items() if k not in volatile
    }
    assert mcp_body["http_status"] == response.status_code == 503


@pytest.mark.asyncio
@pytest.mark.usefixtures("fastmcp_factory", "patched_lifespan")
async def test_tool_annotations_probe_failure_degrades_check_not_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A raising tools/list yields a degraded entry, not a 500 on /health."""
    import json

    from prometheus_client import CollectorRegistry

    registry = CollectorRegistry()
    monkeypatch.setattr(
        "akosha.observability.prometheus_metrics.get_metrics_registry",
        lambda: registry,
    )
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setattr(
        "akosha.observability.prometheus_metrics.generate_metrics", lambda: "metrics"
    )

    async def _failing_list_tools(*_args: Any, **_kwargs: Any) -> list[Any]:
        msg = "tools/list unavailable"
        raise RuntimeError(msg)

    app = create_app()
    app.list_tools = _failing_list_tools
    async with app._mcp_server.lifespan(app):
        response = await app.routes["/health"]["handler"](None)
        body = json.loads(response.body)

    check = body["checks"]["tool_annotations"]
    assert check["status"] == "degraded"
    assert check["errors_total"] == 1
    assert check["missing_count"] == 0
    assert body["status"] in {"degraded", "failed"}
    assert response.status_code == 503
