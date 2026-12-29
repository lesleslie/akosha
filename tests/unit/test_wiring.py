"""Verify akosha's mcp server is wired to the W0 apply_tool_profile() helper.

Five layers of coverage:

1. **AST guard** — ``akosha/mcp/server.py`` must call
   ``_apply_tool_profile`` (async entry) or ``apply_tool_profile``
   (sync wrapper) so all per-group registration goes through the
   single mcp-common dispatch surface.
2. **Golden fixture parity** — the tool set exposed at each
   ToolProfile level must match the golden fixture captured BEFORE
   the refactor (the contract this task wired in).
3. **Mandatory-groups invariant** — every registration_map key in
   ``AKOSHA_MANDATORY_GROUPS`` must be present in the map. The W0
   helper raises ``ValueError`` if a mandatory key is missing.
4. **Profile-registrations invariant** — every group key referenced
   in any ``PROFILE_REGISTRATIONS[profile]`` list must also be in
   ``REGISTRATION_MAP``. The W0 helper raises ``ValueError`` at
   server startup if such a key is referenced (catchable in unit
   tests by checking this invariant directly).
5. **W0 discover_tools schema** — the ``discover_tools`` meta-tool
   registered by the W0 helper returns a ``list[dict]`` payload
   (NOT the legacy dict{status, profile, loaded_count, ...} shape).
   Any caller hitting production routes through this schema, so
   it must be documented in test form here.

See ``scripts/capture_profile_fixtures.py`` for the pre-refactor
golden fixture capture flow.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
from mcp_common.tools import ToolProfile

ROOT = Path(__file__).resolve().parents[2]


def _server_path() -> Path:
    return ROOT / "akosha" / "mcp" / "server.py"


def _fixtures_dir() -> Path:
    return ROOT / "tests" / "fixtures"


def test_server_calls_apply_tool_profile() -> None:
    """akosha/mcp/server.py must call apply_tool_profile() (sync or async)."""
    server = _server_path()
    tree = ast.parse(server.read_text())
    found = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        # Match either ``_apply_tool_profile(...)`` or
        # ``apply_tool_profile(...)`` as a bare-name call OR an
        # attribute access (``mcp_common.tools.dispatch._apply_tool_profile``).
        name = getattr(func, "id", None)
        attr = getattr(func, "attr", None) if hasattr(func, "attr") else None
        if name in {"_apply_tool_profile", "apply_tool_profile"}:
            found = True
            break
        if attr in {"_apply_tool_profile", "apply_tool_profile"}:
            found = True
            break
    assert found, "akosha/mcp/server.py must call _apply_tool_profile() or apply_tool_profile()"


def test_server_imports_annotated_fastmcp() -> None:
    """akosha/mcp/server.py must construct mcp_common's annotated FastMCP.

    ``mcp_common.fastmcp.FastMCP`` installs ``ToolAnnotationsTransform`` so
    every served tool carries the four MCP ``ToolAnnotations`` hints. Importing
    upstream ``fastmcp.FastMCP`` at the construction site bypasses it.
    """
    tree = ast.parse(_server_path().read_text())
    modules = {
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and any(alias.name == "FastMCP" for alias in node.names)
    }
    assert "mcp_common.fastmcp" in modules
    assert "fastmcp" not in modules


@pytest.mark.parametrize(
    ("profile", "fixture_name"),
    [
        ("minimal", "minimal"),
        ("standard", "standard"),
        ("full", "full"),
    ],
)
@pytest.mark.asyncio
async def test_profile_matches_golden_fixture(
    profile: str, fixture_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tools at the given profile match the captured golden fixture.

    The capture script (``scripts/capture_profile_fixtures.py``) was
    run BEFORE the refactor to lock the legacy ``register_all_tools``
    output. After the W0 dispatch refactor, the same fixtures must
    hold — the refactor is byte-for-byte equivalent at the FastMCP
    ``list_tools()`` level once ``discover_tools`` (now owned by
    mcp-common's W0 helper) is excluded from the legacy path.
    """
    monkeypatch.setenv("AKOSHA_TOOL_PROFILE", profile)

    from mcp_common.fastmcp import FastMCP

    from akosha.mcp.tools import register_all_tools

    app = FastMCP(name=f"akosha-fixture-{profile}", version="0.0.0")
    register_all_tools(app)

    actual = sorted(t.name for t in await app.list_tools())
    fixture = _fixtures_dir() / fixture_name / "tool_names.json"
    expected = json.loads(fixture.read_text())
    assert actual == expected, (
        f"profile={profile} mismatch: "
        f"missing={sorted(set(expected) - set(actual))} "
        f"unexpected={sorted(set(actual) - set(expected))}"
    )


def test_mandatory_groups_subset_of_registration_map() -> None:
    """AKOSHA_MANDATORY_GROUPS must be a subset of REGISTRATION_MAP keys.

    The W0 helper's mandatory_groups dispatch (Step 2a in
    ``_apply_tool_profile_async``) raises ``ValueError`` if a mandatory
    key is missing from the registration map. This invariant must hold
    at all three profile levels (the helper is uniform across them).
    """
    from akosha.mcp.tools.profiles import (
        AKOSHA_MANDATORY_GROUPS,
        REGISTRATION_MAP,
    )

    map_keys = set(REGISTRATION_MAP.keys())
    mandatory = AKOSHA_MANDATORY_GROUPS
    missing = mandatory - map_keys
    assert missing == set(), (
        f"Aakosha mandatory groups not in REGISTRATION_MAP: "
        f"{sorted(missing)}. Add them via REGISTRATION_MAP or remove "
        f"from AKOSHA_MANDATORY_GROUPS."
    )


@pytest.mark.parametrize(
    "profile",
    [ToolProfile.MINIMAL, ToolProfile.STANDARD, ToolProfile.FULL],
)
def test_profile_registrations_subset_of_map(profile: ToolProfile) -> None:
    """Every name referenced in PROFILE_REGISTRATIONS[profile] must be
    a key in REGISTRATION_MAP.

    The W0 helper raises ``ValueError: Group <name> in registrations
    but not in registration_map`` at server startup if such a key is
    missing. Without this test, that regression is only catchable in
    production — not in unit tests. Caught before W1.3 review round 1
    where a future commit could have added a group to
    ``FULL_REGISTRATIONS`` without registering it.
    """
    from akosha.mcp.tools.profiles import (
        PROFILE_REGISTRATIONS,
        REGISTRATION_MAP,
    )

    map_keys = set(REGISTRATION_MAP.keys())
    referenced = set(PROFILE_REGISTRATIONS[profile])
    missing = referenced - map_keys
    assert missing == set(), (
        f"profile={profile.value}: group keys referenced in "
        f"PROFILE_REGISTRATIONS but missing from REGISTRATION_MAP: "
        f"{sorted(missing)}. Add a per-group wrapper to "
        f"akosha/mcp/tools/group_registers.py and register it in "
        f"REGISTRATION_MAP."
    )


@pytest.mark.asyncio
async def test_w0_discover_tools_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """discover_tools registered by the W0 helper returns ``list[dict]``
    with ``name``/``description``/``inputSchema``/``group`` keys.

    Production routes through the W0 helper (``_apply_tool_profile``
    in ``akosha/mcp/server.py``), which registers the canonical
    ``discover_tools`` meta-tool. Akosha's legacy ``register_all_tools``
    path no longer registers a duplicate with the old dict{status, profile,
    loaded_count, ...} schema; production callers see the W0 schema
    documented here.
    """
    monkeypatch.setenv("AKOSHA_TOOL_PROFILE", "minimal")

    from mcp_common.fastmcp import FastMCP
    from mcp_common.tools.dispatch import _apply_tool_profile

    from akosha.mcp.tools.profiles import REGISTRATION_MAP

    app = FastMCP(name="akosha-w0-schema", version="0.0.0")
    await _apply_tool_profile(
        app,
        profile_env_var="AKOSHA_TOOL_PROFILE",
        registrations={
            ToolProfile.MINIMAL: ["register_health_tools_akosha"],
            ToolProfile.STANDARD: [],
            ToolProfile.FULL: [],
        },
        registration_map=REGISTRATION_MAP,
        register_all_fn=None,
        mandatory_groups={"register_health_tools_akosha"},
        essential_tool_names=set(),
        discovery_fn=None,
        yaml_loader=None,
    )

    # Find the discover_tools Tool object and invoke its handler directly.
    tools = await app.list_tools()
    discover = next(t for t in tools if t.name == "discover_tools")

    # The input schema contract is mcp-common's: exactly one optional `query`
    # parameter, no advertised capability gate (mcp-common does not implement
    # the routable-worker snapshot) and no bypass parameter.
    schema = discover.parameters
    assert schema["type"] == "object"
    assert schema.get("additionalProperties") is False
    assert set(schema["properties"]) == {"query"}
    query_schema = schema["properties"]["query"]
    assert query_schema.get("default") is None
    assert {"type": "string"} in query_schema.get("anyOf", [])

    # The handler signature is (query: str | None) -> list[dict].
    # FastMCP Tool exposes ``fn`` for direct invocation.
    result = await discover.fn(query=None)

    assert isinstance(result, list), (
        f"discover_tools must return a list[dict]; got {type(result).__name__}. "
        f"If you see a dict payload here, the W0 helper did NOT register "
        f"the canonical discover_tools — check ``_local_provider.remove_tool`` "
        f"in mcp_common/tools/dispatch.py."
    )
    assert result, "discover_tools returned an empty list"
    first = result[0]
    assert isinstance(first, dict)
    for key in ("name", "description", "inputSchema", "group"):
        assert key in first, (
            f"discover_tools dict entries must include key '{key}' "
            f"(W0 schema); got keys: {sorted(first.keys())}"
        )


# ---------------------------------------------------------------------------
# The stall signal must be WIRED, not merely implemented
# ---------------------------------------------------------------------------
#
# ``apply_stall_status`` and ``apply_stall_status_to_aggregate`` are
# pure functions, and both have unit tests that call them with a
# hand-built dict. That proves the FUNCTIONS work; it does not prove
# the server calls them. Delete the call site in ``_default_health_probe``
# and the whole suite stays green while ``/health`` goes back to
# reporting a six-week starvation as ``warming_up``.
#
# The probe lives inside the lifespan and cannot be started in a test
# (the OTLP receiver binds the canonical :4318 unconditionally), so
# the wiring is pinned by reading the source with ``ast`` -- the same
# idiom this file already uses for the tool-profile guard.


def _stall_signal_targets() -> set[str]:
    """The feed dicts ``apply_stall_status`` is called on, by name."""
    tree = ast.parse(_server_path().read_text())
    targets: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if getattr(node.func, "id", None) != "apply_stall_status":
            continue
        for arg in node.args:
            if isinstance(arg, ast.Name):
                targets.add(arg.id)
    return targets


def test_the_stall_signal_is_applied_to_every_starved_feed() -> None:
    """The signal must reach the feeds whose producers are starving.

    ``knowledge_graph_feed`` has cycled 3,585 times with zero rows.
    ``local_traces_feed`` has cycled 46,571 times with zero rows while
    its OTLP receiver ingested 42,985 batches -- the same signature,
    and a six-week-old draft plan (``2026-09-09-akosha-otel-feed-recovery``)
    that does not address it.

    ``mcp_tool_call_feed`` is deliberately NOT in this set: its emptiness
    can be legitimate -- it counts spans carrying a ``task_class`` that
    no instrumented tool call may set -- and a false "degraded" on a
    healthy feed is worse than a missing signal.
    """
    assert _stall_signal_targets() == {"kg_dict", "lt_dict"}


def test_the_aggregate_is_told_about_the_stall() -> None:
    """The roll-up must be told, or it keeps saying ``warming_up``.

    ``warming_up`` answers 200. The per-feed correction is invisible to
    the 503 rule without this call.
    """
    tree = ast.parse(_server_path().read_text())
    called = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if getattr(node.func, "id", None) == "apply_stall_status_to_aggregate":
            called = True
            break
    assert called, (
        "akosha/mcp/server.py must call apply_stall_status_to_aggregate(checks) "
        "so the aggregate stops reporting a starved feed as warming_up"
    )
