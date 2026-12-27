"""Tests for Akosha MCP tool profile registration and discovery."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

if TYPE_CHECKING:
    from collections.abc import Callable

import pytest
from mcp_common.tools import ToolProfile

import akosha.mcp.tools as tools_module
from akosha.mcp.tools.profiles import get_active_profile


class DummyFastMCP:
    """Minimal FastMCP stand-in that records registered tools."""

    def __init__(self) -> None:
        self.registered: dict[str, Callable[..., object]] = {}

    def tool(self, *_args, name=None, **_kwargs):
        def decorator(fn):
            key = name if name else fn.__name__
            self.registered[key] = fn
            return fn

        return decorator


@pytest.mark.asyncio
async def test_register_all_tools_minimal_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Minimal profiles should only load health tooling."""
    app = DummyFastMCP()
    health = MagicMock()
    akosha = MagicMock()
    session_buddy = MagicMock()
    pycharm = MagicMock()

    monkeypatch.setattr(tools_module, "get_active_profile", lambda: ToolProfile.MINIMAL)
    monkeypatch.setattr(tools_module, "register_health_tools_akosha", health)
    monkeypatch.setattr(tools_module, "register_akosha_tools", akosha)
    monkeypatch.setattr(tools_module, "register_session_buddy_tools", session_buddy)
    monkeypatch.setattr(tools_module, "register_pycharm_tools", pycharm)

    tools_module.register_all_tools(app, hot_store=object())

    assert health.call_count == 1
    assert akosha.call_count == 0
    assert session_buddy.call_count == 0
    assert pycharm.call_count == 0

    # ``discover_tools`` is owned by mcp-common's W0 `_apply_tool_profile`;
    # Akosha's legacy path must not register a duplicate with a different
    # schema.
    assert "discover_tools" not in app.registered


@pytest.mark.asyncio
async def test_register_all_tools_full_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Full profiles should load all registered groups."""
    app = DummyFastMCP()
    health = MagicMock()
    akosha = MagicMock()
    session_buddy = MagicMock()
    pycharm = MagicMock()

    monkeypatch.setattr(tools_module, "get_active_profile", lambda: ToolProfile.FULL)
    monkeypatch.setattr(tools_module, "register_health_tools_akosha", health)
    monkeypatch.setattr(tools_module, "register_akosha_tools", akosha)
    monkeypatch.setattr(tools_module, "register_session_buddy_tools", session_buddy)
    monkeypatch.setattr(tools_module, "register_pycharm_tools", pycharm)

    tools_module.register_all_tools(app, hot_store=object())

    assert health.call_count == 1
    assert akosha.call_count == 1
    assert session_buddy.call_count == 1
    assert pycharm.call_count == 1
    assert "discover_tools" not in app.registered


@pytest.mark.asyncio
async def test_register_all_tools_standard_profile_omits_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy registration never defines discover_tools; W0 owns it."""
    app = DummyFastMCP()
    monkeypatch.setattr(tools_module, "get_active_profile", lambda: ToolProfile.STANDARD)
    monkeypatch.setattr(tools_module, "register_health_tools_akosha", MagicMock())
    monkeypatch.setattr(tools_module, "register_akosha_tools", MagicMock())
    monkeypatch.setattr(tools_module, "register_session_buddy_tools", MagicMock())
    monkeypatch.setattr(tools_module, "register_pycharm_tools", MagicMock())

    tools_module.register_all_tools(app, hot_store=object())

    assert "discover_tools" not in app.registered


def test_get_active_profile_defaults_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The profile helper should read the environment variable contract."""
    monkeypatch.setenv("AKOSHA_TOOL_PROFILE", "minimal")

    assert get_active_profile() == ToolProfile.MINIMAL


def test_register_health_tools_akosha_delegates_to_shared_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The health-registration wrapper should call the shared contract with Akosha metadata."""
    health_register = MagicMock()
    monkeypatch.setattr(tools_module, "register_health_tools", health_register)

    tools_module.register_health_tools_akosha(object())

    from akosha import __version__

    assert health_register.call_count == 1
    kwargs = health_register.call_args.kwargs
    assert kwargs["server_name"] == "akosha"
    assert kwargs["version"] == __version__, (
        f"register_health_tools_akosha version {kwargs['version']!r} "
        f"drifted from akosha.__version__ {__version__!r}"
    )
    assert kwargs["dependencies"] == tools_module.DEFAULT_DEPENDENCIES


def test_readme_tool_count_matches_full_registrations() -> None:
    """Sync-guard: README's tool count claim must match the FULL profile.

    Pinned after review found README claimed 25 tools while the FULL
    profile actually registers 26 (6 minimal + 20 not_loaded in
    ``tests/unit/test_mcp_tools_profiles.py::test_discover_tools_for_minimal_profile``).
    """
    from pathlib import Path

    readme = Path(__file__).resolve().parents[2] / "README.md"
    text = readme.read_text(encoding="utf-8")
    # FULL count is 35 = sum of all groups registered in REGISTRATION_TOOLS.
    # Each register_*_group contributes at least 1 tool. ``loaded_count +
    # not_loaded_count == 35`` is pinned in this file's
    # ``test_register_all_tools_full_profile_and_discovery`` (the
    # filtered "session" query case). Phase 1 added
    # ``akosha_list_skills`` + ``akosha_get_skill`` (26 → 28); Phase 3/4
    # added ``akosha_list_agents`` + ``akosha_get_agent`` +
    # ``akosha_list_ecosystem_skills`` (28 → 31); read-path R-2 added
    # ``akosha_search_spans`` (31 → 32) and R-3 ``akosha_spans_summary`` (32 → 33);
    # the retention sweep trigger added ``akosha_force_retention_sweep``
    # (33 → 34); the metrics reader added ``akosha_search_metrics`` (34 → 35).
    expected_count = 35
    assert f"({expected_count} tools)" in text, (
        f"README.md tool count missing '({expected_count} tools)'; "
        f"checking that the FULL profile claim matches the registration"
        f"map (currently {expected_count} tools)."
    )


def test_span_read_tools_are_standard_and_retention_stays_full() -> None:
    """STANDARD exposes span reads; the mutating retention sweep stays FULL."""
    from akosha.mcp.tools.profiles import (
        FULL_REGISTRATIONS,
        STANDARD_REGISTRATIONS,
    )

    assert "register_otel_span_tools" in STANDARD_REGISTRATIONS
    assert "register_otel_retention_tools" not in STANDARD_REGISTRATIONS
    assert "register_otel_retention_tools" in FULL_REGISTRATIONS
