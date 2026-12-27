"""Unit tests for the authenticated Oneiric runtime push (Plan #16 Task 10).

The boot push must:

* go through mcp-common's ``CommonMCPClient`` — never a hand-rolled
  JSON-RPC POST — with the component-scoped bearer token resolved by
  ``resolve_service_token("akosha")``;
* send exactly the five report arguments (``domain``, ``key``,
  ``provider``, ``runtime_facts``, ``caller_component``) and no envelope;
* pass the resolved per-push timeout to both the client constructor and
  every ``call_tool``;
* stay fail-soft on every error channel, and never put the token in a log
  record.
"""

from __future__ import annotations

import ast
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

from mcp.shared.exceptions import MCPError
from mcp.types import CallToolResult
from mcp_common.auth.exceptions import (
    LocalTokenFilePermissionError,
    LocalTokenNotFoundError,
)
from mcp_common.clients import (
    MCPClientConnectionError,
    MCPClientHTTPError,
    MCPClientTimeoutError,
)

from akosha.mcp import oneiric_runtime as runtime_module

if TYPE_CHECKING:
    import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = REPO_ROOT / "akosha" / "mcp" / "oneiric_runtime.py"

LOOPBACK_URL = "http://127.0.0.1:8681/mcp"
NON_LOOPBACK_URL = "http://example.com/mcp"
SENTINEL_TOKEN = "onr_sentinel_DO_NOT_LOG_THIS_SECRET"
REPORT_TOOL = "oneiric_report_runtime"
FIVE_ARGUMENTS = {"domain", "key", "provider", "runtime_facts", "caller_component"}

AGENTS: list[dict[str, Any]] = [
    {"name": "agent-alpha", "version": "1.0.0", "tools": ["akosha_search"]},
    {"name": "agent-beta", "version": "2.0.0", "tools": []},
]

#: Channels whose failure happens inside the per-agent loop: every agent is
#: still attempted, and each one logs ``status=fail``.
PER_CALL_CHANNELS = frozenset(
    {
        "result-is-error",
        "payload-success-false",
        "mcp-error",
        "client-timeout",
        "client-http",
        "client-connection",
    }
)

#: Channels that fail before the loop starts: no client call is made at all.
PRE_LOOP_CHANNELS = frozenset({"token-not-found", "token-permission"})


class _FakeBuilder:
    """Stand-in for ``RuntimeFactsBuilder`` with a fixed two-agent catalog."""

    def __init__(self, app: Any) -> None:
        self._app = app

    def build_all(self) -> list[dict[str, Any]]:
        return [dict(agent) for agent in AGENTS]


def _install_fake_client(
    monkeypatch: pytest.MonkeyPatch,
    records: dict[str, Any],
    *,
    call_result: Any = None,
    call_error: BaseException | None = None,
    open_error: BaseException | None = None,
) -> None:
    """Patch the module's ``CommonMCPClient`` with a recording double."""

    class _FakeClient:
        def __init__(self, base_url: str, timeout: float = 30.0, token: str | None = None) -> None:
            records["constructions"] = records.get("constructions", 0) + 1
            records["url"] = base_url
            records["timeout"] = timeout
            records["token"] = token

        async def __aenter__(self) -> _FakeClient:
            if open_error is not None:
                raise open_error
            records["opened"] = True
            return self

        async def __aexit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
            records["closed"] = True

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, Any],
            *,
            timeout: float | None = 5.0,
        ) -> Any:
            records["calls"].append({"name": name, "arguments": arguments, "timeout": timeout})
            if call_error is not None:
                raise call_error
            return call_result

    monkeypatch.setattr(runtime_module, "CommonMCPClient", _FakeClient)


def _install_token(
    monkeypatch: pytest.MonkeyPatch,
    records: dict[str, Any],
    *,
    error: BaseException | None = None,
) -> None:
    """Patch the module's ``resolve_service_token`` with a recording double."""

    def _resolver(component: str) -> str:
        records["token_component"] = component
        if error is not None:
            raise error
        return SENTINEL_TOKEN

    monkeypatch.setattr(runtime_module, "resolve_service_token", _resolver)


async def test_report_uses_akosha_token_five_arguments_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One session, the akosha token, five arguments, and the push timeout."""
    records: dict[str, Any] = {"calls": []}
    _install_fake_client(
        monkeypatch,
        records,
        call_result=CallToolResult(content=[], structured_content={"success": True}),
    )
    _install_token(monkeypatch, records)
    monkeypatch.setattr("akosha.mcp.runtime_facts.RuntimeFactsBuilder", _FakeBuilder)
    monkeypatch.setenv("AKOSHA__ONBOARDING__ONEIRIC_URL", LOOPBACK_URL)
    monkeypatch.setenv("AKOSHA__ONBOARDING__ONEIRIC_TIMEOUT_SECONDS", "3.5")

    with caplog.at_level(logging.INFO, logger="akosha.mcp.oneiric_runtime"):
        await runtime_module.report_runtime_to_oneiric(MagicMock())

    # The token is akosha's, and one session serves the whole boot loop.
    assert records["token_component"] == "akosha"
    assert records["token"] == SENTINEL_TOKEN
    assert records["url"] == LOOPBACK_URL
    assert records["timeout"] == 3.5
    assert records["constructions"] == 1
    assert records["opened"] is True
    assert records["closed"] is True

    calls = records["calls"]
    assert [call["name"] for call in calls] == [REPORT_TOOL] * len(AGENTS)
    for call, agent in zip(calls, AGENTS, strict=True):
        arguments = call["arguments"]
        assert set(arguments) == FIVE_ARGUMENTS
        assert "envelope" not in arguments
        assert arguments["domain"] == "agent"
        assert arguments["key"] == agent["name"]
        assert arguments["provider"] == "akosha"
        assert arguments["caller_component"] == "akosha"
        assert isinstance(arguments["runtime_facts"], dict)
        assert call["timeout"] == 3.5

    ok_records = [rec for rec in caplog.records if "status=ok" in rec.getMessage()]
    assert len(ok_records) == len(AGENTS)
    assert SENTINEL_TOKEN not in caplog.text


async def test_report_fails_soft_on_all_error_channels(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Every failure channel logs ``status=fail``, never raises, never leaks."""
    channels = (
        "token-not-found",
        "token-permission",
        "result-is-error",
        "payload-success-false",
        "mcp-error",
        "client-timeout",
        "client-http",
        "client-connection",
        "non-loopback-url",
        "session-open",
    )

    for channel in channels:
        monkeypatch.undo()
        caplog.clear()
        records: dict[str, Any] = {"calls": []}
        monkeypatch.setattr("akosha.mcp.runtime_facts.RuntimeFactsBuilder", _FakeBuilder)
        monkeypatch.setenv("AKOSHA__ONBOARDING__ONEIRIC_URL", LOOPBACK_URL)
        monkeypatch.setenv("AKOSHA__ONBOARDING__ONEIRIC_TIMEOUT_SECONDS", "2.0")

        if channel == "token-not-found":
            _install_token(
                monkeypatch,
                records,
                error=LocalTokenNotFoundError("no local token for component 'akosha'"),
            )
            _install_fake_client(monkeypatch, records, call_result=CallToolResult(content=[]))
        elif channel == "token-permission":
            _install_token(
                monkeypatch,
                records,
                error=LocalTokenFilePermissionError("local token file is unsafe"),
            )
            _install_fake_client(monkeypatch, records, call_result=CallToolResult(content=[]))
        elif channel == "result-is-error":
            _install_token(monkeypatch, records)
            _install_fake_client(
                monkeypatch,
                records,
                call_result=CallToolResult(content=[], is_error=True),
            )
        elif channel == "payload-success-false":
            _install_token(monkeypatch, records)
            _install_fake_client(
                monkeypatch,
                records,
                call_result=CallToolResult(content=[], structured_content={"success": False}),
            )
        elif channel == "mcp-error":
            _install_token(monkeypatch, records)
            _install_fake_client(
                monkeypatch,
                records,
                call_error=MCPError(-32000, "oneiric rejected the report"),
            )
        elif channel == "client-timeout":
            _install_token(monkeypatch, records)
            _install_fake_client(
                monkeypatch,
                records,
                call_error=MCPClientTimeoutError("timed out after 2.0 seconds"),
            )
        elif channel == "client-http":
            _install_token(monkeypatch, records)
            _install_fake_client(
                monkeypatch,
                records,
                call_error=MCPClientHTTPError("MCP server returned HTTP 503", status_code=503),
            )
        elif channel == "client-connection":
            _install_token(monkeypatch, records)
            _install_fake_client(
                monkeypatch,
                records,
                call_error=MCPClientConnectionError("connection refused"),
            )
        elif channel == "non-loopback-url":
            # Real client: the loopback guard refuses to attach the token.
            _install_token(monkeypatch, records)
            monkeypatch.setenv("AKOSHA__ONBOARDING__ONEIRIC_URL", NON_LOOPBACK_URL)
        elif channel == "session-open":
            _install_token(monkeypatch, records)
            _install_fake_client(
                monkeypatch,
                records,
                open_error=MCPClientConnectionError("connect failed"),
            )
        else:  # pragma: no cover - guards the channel list above
            raise AssertionError(f"unhandled channel {channel!r}")

        with caplog.at_level(logging.DEBUG, logger="akosha.mcp.oneiric_runtime"):
            # Must not raise: Oneiric unavailability cannot block Akosha boot.
            await runtime_module.report_runtime_to_oneiric(MagicMock())

        failures = [rec for rec in caplog.records if "status=fail" in rec.getMessage()]
        assert failures, f"{channel}: expected a status=fail log record"
        assert SENTINEL_TOKEN not in caplog.text, f"{channel}: token leaked into a log record"
        if channel in PER_CALL_CHANNELS:
            assert len(records["calls"]) == len(AGENTS), (
                f"{channel}: the loop must continue past a failed agent"
            )
        if channel in PRE_LOOP_CHANNELS:
            assert records.get("constructions", 0) == 0, (
                f"{channel}: no client may be constructed without a token"
            )


def test_operations_use_common_mcp_client_no_raw_httpx() -> None:
    """The module talks MCP through ``CommonMCPClient``, not raw HTTP."""
    source = MODULE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)

    imported_roots: set[str] = set()
    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
                imported_names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            imported_roots.add((node.module or "").split(".")[0])
            for alias in node.names:
                imported_names.add(alias.asname or alias.name)

    assert "httpx" not in imported_roots
    assert "httpx2" not in imported_roots
    assert "CommonMCPClient" in imported_names

    string_constants = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    assert not any("tools/call" in value for value in string_constants), (
        "the module must not hand-build a JSON-RPC tool-call payload"
    )

    defined = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    assert "_build_jsonrpc_payload" not in defined
    assert "_build_envelope" not in defined
