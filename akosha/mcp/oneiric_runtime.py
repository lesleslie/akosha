"""Boot push: report Akosha's runtime facts to Oneiric (Phase 3 Task 3.1).

Mirrors the Mahavishnu Phase 2 (Task 2.3) ``report_runtime_facts`` boot
push but in Akosha-flavored shape. The push is fire-and-forget: the
caller schedules the coroutine via ``asyncio.create_task`` from inside
the FastMCP lifespan, and the coroutine itself swallows every
exception so a degraded Oneiric instance never blocks Akosha boot.

Design contract:

* No oneiric imports. The push goes over the public MCP surface to
  ``http://127.0.0.1:8681/mcp`` (overridable via
  ``AKOSHA__ONBOARDING__ONEIRIC_URL``) through mcp-common's
  :class:`~mcp_common.clients.CommonMCPClient`, authenticated with the
  component-scoped bearer token that
  :func:`~mcp_common.auth.local_token.resolve_service_token` resolves for
  ``akosha``. The client refuses to attach that token to a non-loopback
  URL.
* One MCP session serves the whole boot loop; one report per static
  agent. Each report is wrapped in ``try/except`` so a single bad agent
  does not starve the others.
* The report tool takes exactly five arguments — ``domain``, ``key``,
  ``provider``, ``runtime_facts`` and ``caller_component``.
* The whole coroutine is wrapped in an outer ``try/except``
  belt-and-braces: the documented contract is "Oneiric unavailability
  MUST NOT block Akosha boot" — so we err on the side of logging and
  returning rather than raising into the lifespan.
* Structured log line: ``runtime-push component=akosha
  adapter=<key> status=ok|fail``. ``adapter`` is the agent name in
  the static catalog; ``status=ok`` is logged once the Oneiric report
  returns a non-error result; ``status=fail`` is logged for every other
  outcome (missing or unsafe token, timeout, connection refused, 5xx,
  protocol error, error result). The token and the request headers are
  never logged.
"""

from __future__ import annotations

import asyncio
import logging
import os
from time import time_ns
from typing import TYPE_CHECKING, Any

from mcp.shared.exceptions import MCPError
from mcp_common.auth.exceptions import (
    LocalTokenFilePermissionError,
    LocalTokenNotFoundError,
)
from mcp_common.auth.local_token import resolve_service_token
from mcp_common.clients import CommonMCPClient, MCPClientError, tool_result_payload

if TYPE_CHECKING:
    from mcp_common.fastmcp import FastMCP


logger = logging.getLogger("akosha.mcp.oneiric_runtime")


# Endpoint defaults — mirrors Mahavishnu Phase 2 (mahavishnu/core/app.py:1316).
ONEIRIC_MCP_URL: str = "http://127.0.0.1:8681/mcp"
ONEIRIC_ENV_VAR: str = "AKOSHA__ONBOARDING__ONEIRIC_URL"
ONEIRIC_TIMEOUT_ENV_VAR: str = "AKOSHA__ONBOARDING__ONEIRIC_TIMEOUT_SECONDS"
DEFAULT_PUSH_TIMEOUT_SECONDS: float = 5.0

# Caller component tag baked into the Oneiric report so downstream
# observability can group pushes by source. Kept in sync with the
# ``mahavishnu`` / ``session-buddy`` tags used in their own boot pushes.
CALLER_COMPONENT: str = "akosha"

# Phase tag for the Oneiric registry schema. Bump only on breaking
# changes to the report shape (additive changes keep the same tag).
PHASE_TAG: str = "plan1-phase3-task3"

# The Oneiric tool this module reports through.
REPORT_TOOL_NAME: str = "oneiric_report_runtime"

# Every failure channel the push absorbs: a missing or unsafe local token,
# an MCP protocol error, a client transport error (timeout, 5xx,
# connection) and the client's loopback guard ``ValueError``.
PUSH_ERRORS: tuple[type[BaseException], ...] = (
    LocalTokenNotFoundError,
    LocalTokenFilePermissionError,
    MCPError,
    MCPClientError,
    ValueError,
)


def _oneiric_url() -> str:
    """Resolve the Oneiric MCP endpoint URL from env (with default)."""
    return os.environ.get(ONEIRIC_ENV_VAR, ONEIRIC_MCP_URL)


def _push_timeout_seconds() -> float:
    """Resolve the per-push timeout in seconds (default 5s)."""
    raw = os.environ.get(ONEIRIC_TIMEOUT_ENV_VAR)
    if raw is None:
        return DEFAULT_PUSH_TIMEOUT_SECONDS
    try:
        return float(raw)
    except ValueError:
        logger.warning(
            "oneiric_runtime: invalid %s=%r; falling back to default %.1fs",
            ONEIRIC_TIMEOUT_ENV_VAR,
            raw,
            DEFAULT_PUSH_TIMEOUT_SECONDS,
        )
        return DEFAULT_PUSH_TIMEOUT_SECONDS


async def _push_one_agent(
    client: CommonMCPClient,
    *,
    name: str,
    metadata: dict[str, Any],
    runtime_meta: dict[str, Any],
    timeout_seconds: float,
) -> None:
    """Report a single agent's runtime facts to Oneiric over MCP.

    Raises on transport, protocol or result failure so the caller can log
    ``status=fail`` and continue. The ``client`` is shared so the whole
    boot loop reuses one session, and every call carries the resolved
    per-push timeout.
    """
    runtime_facts: dict[str, Any] = {
        "name": metadata.get("name", name),
        "title": metadata.get("title"),
        "version": metadata.get("version", "unknown"),
        "model": metadata.get("model", "unknown"),
        "tools": list(metadata.get("tools") or []),
        "tool_refs": list(metadata.get("tool_refs") or []),
        "category": metadata.get("category"),
        "owner": metadata.get("owner"),
        "status": metadata.get("status"),
        "last_reviewed": metadata.get("last_reviewed"),
        "scope": metadata.get("scope", "user-global"),
        "metadata": runtime_meta.copy(),
        "source": f"{CALLER_COMPONENT}.mcp.tools.agents_tools",
    }
    result = await client.call_tool(
        REPORT_TOOL_NAME,
        {
            "domain": "agent",
            "key": name,
            "provider": CALLER_COMPONENT,
            "runtime_facts": runtime_facts,
            "caller_component": CALLER_COMPONENT,
        },
        timeout=timeout_seconds,
    )
    ok, _payload = tool_result_payload(result)
    if not ok:
        # The payload is deliberately not echoed: only the tool and agent
        # are named, so nothing from the wire can reach a log record.
        raise MCPClientError(f"{REPORT_TOOL_NAME} reported a failure for agent {name!r}")


async def report_runtime_to_oneiric(app: FastMCP) -> None:
    """Push Akosha's static agent catalog to Oneiric as an MCP report.

    Iterates :class:`RuntimeFactsBuilder`'s output, reports each agent's
    metadata to the Oneiric MCP endpoint through one shared
    :class:`~mcp_common.clients.CommonMCPClient` session, and logs
    ``runtime-push component=akosha adapter=<name> status=ok|fail``
    per agent.

    Fail-soft contract: every report is wrapped in ``try/except`` so a
    single bad agent or transient Oneiric outage is logged but does not
    abort the loop. Token resolution and session open are wrapped too, so
    a missing token or an unreachable Oneiric costs one logged failure
    rather than the whole push. An outer ``try/except Exception``
    belt-and-braces guards against any unforeseen failure (e.g.
    ``_STATIC_AGENTS`` import error) so the lifespan can never observe an
    exception from this coroutine.

    Parameters
    ----------
    app : FastMCP
        The FastMCP application instance. Forwarded to
        :class:`RuntimeFactsBuilder` so the builder can read
        app-owned signing keys / catalog overrides (mirrors the
        Mahavishnu Phase 2 caller surface).
    """
    try:
        from .runtime_facts import RuntimeFactsBuilder

        builder = RuntimeFactsBuilder(app)
        facts = builder.build_all()

        oneiric_url = _oneiric_url()
        timeout_seconds = _push_timeout_seconds()

        runtime_meta: dict[str, Any] = {
            "generated_at_unix": time_ns() // 1_000_000_000,
            "caller_component": CALLER_COMPONENT,
            "phase": PHASE_TAG,
        }

        # Token resolution reads the filesystem; keep it off the event loop.
        token = await asyncio.to_thread(resolve_service_token, CALLER_COMPONENT)

        async with CommonMCPClient(oneiric_url, timeout=timeout_seconds, token=token) as client:
            for metadata in facts:
                # The ``name`` field is the agent identifier in the
                # registry; fall back to a synthetic key so a missing
                # name cannot crash the loop.
                name = str(metadata.get("name") or "unknown")
                try:
                    await _push_one_agent(
                        client,
                        name=name,
                        metadata=metadata,
                        runtime_meta=runtime_meta,
                        timeout_seconds=timeout_seconds,
                    )
                except PUSH_ERRORS:
                    logger.exception(
                        "runtime-push component=%s adapter=%s status=fail",
                        CALLER_COMPONENT,
                        name,
                    )
                    continue
                logger.info(
                    "runtime-push component=%s adapter=%s status=ok",
                    CALLER_COMPONENT,
                    name,
                )
    except PUSH_ERRORS:
        logger.exception("runtime-push component=%s outer-failure status=fail", CALLER_COMPONENT)
        return
    except Exception:
        logger.exception("runtime-push component=%s outer-failure status=fail", CALLER_COMPONENT)
        return
