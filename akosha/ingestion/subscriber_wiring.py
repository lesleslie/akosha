"""Shared wiring for the event subscribers that feed the hot tier.

Both the standalone FastAPI application (``akosha/main.py``) and the
MCP server (``akosha/mcp/server.py``) need the same pair of
subscribers:

- ``BodaiToolInvocationSubscriber`` — the Redis-Streams push path
  (``bodai:events`` -> ``hot_store.insert``). This is the ONLY producer
  of the ``conversations`` table inside the MCP process.
- ``WebSocketInvocationsSubscriber`` — the orchestrator that owns
  ingestion for those rows.

Before this module existed, the subscribers were wired ONLY into the
standalone FastAPI application. The only Akosha process that actually
runs is ``python -m akosha mcp start`` (``akosha/cli.py:mcp_start``),
so the MCP process had no producer at all: the knowledge-graph refresh
loop read an empty ``conversations`` table on every cycle and the graph
stayed permanently empty.

Config is read through :func:`akosha.config.get_config` — the Oneiric
layered loader — so the operator's ``~/.config/akosha/local.yaml``
overlay is honoured. The previous implementation read
``<repo>/settings/akosha.yaml`` directly, which bypassed the XDG layer
entirely and made the overlay a no-op.
"""

from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from akosha.config import (
        BodaiToolInvocationSubscriberConfig,
        WebSocketInvocationsSubscriberConfig,
    )

logger = logging.getLogger(__name__)

#: Opt-out for offline test suites and for operators who deliberately
#: run Akosha without Redis. Mirrors the ``AKOSHA_SKIP_*`` family used by
#: the other lifespan-owned background producers.
SKIP_ENV_VAR = "AKOSHA_SKIP_EVENT_SUBSCRIBER"


def build_event_subscribers(
    hot_store: Any,
    *,
    websocket_cfg: WebSocketInvocationsSubscriberConfig,
    bodai_cfg: BodaiToolInvocationSubscriberConfig,
) -> Any | None:
    """Build the event-subscriber stack for a hot store.

    Args:
        hot_store: The lifespan-owned hot store the subscribers write to.
        websocket_cfg: The ``websocket_invocations_subscriber`` block.
        bodai_cfg: The ``bodai_tool_invocation_subscriber`` block.

    Returns:
        A started-or-startable ``WebSocketInvocationsSubscriber``, or
        ``None`` when the stack is disabled. The subscriber's own
        ``start()`` fails soft: if Redis is unreachable it logs a warning
        and stays not-running rather than taking the process down.
    """
    if os.getenv(SKIP_ENV_VAR, "").strip().lower() in {"1", "true", "yes", "on"}:
        logger.info(
            "%s is set; the event subscriber is not started",
            SKIP_ENV_VAR,
        )
        return None

    # EITHER flag builds the stack. The websocket subscriber's own
    # indexing path was removed on 2026-09-26 -- it now only
    # orchestrates the Redis push subscriber -- so the websocket flag
    # gates nothing. Gating the whole stack on it meant an operator who
    # enabled the producer and disabled the orchestrator got NO
    # producer at all: the conversations table stayed empty and the
    # knowledge graph stayed empty, with nothing in the logs to say
    # why. Do not "simplify" this back to the websocket flag alone.
    if not websocket_cfg.enabled and not bodai_cfg.enabled:
        logger.info(
            "both websocket_invocations_subscriber and "
            "bodai_tool_invocation_subscriber are disabled; the "
            "conversations table will not be populated and the knowledge "
            "graph stays empty"
        )
        return None

    try:
        from akosha.ingestion.bodai_event_subscriber import (
            BodaiToolInvocationSubscriber,
        )
        from akosha.ingestion.websocket_invocations_subscriber import (
            WebSocketInvocationsSubscriber,
        )
    except Exception as exc:  # noqa: BLE001, RUF100 - background_task: optional subscriber stack is disabled when its imports fail  # pragma: no cover - import-time failure
        logger.warning("Event subscriber imports failed (%s); subscriber disabled", exc)
        return None

    bodai_sub: Any | None = None
    if bodai_cfg.enabled:
        bodai_sub = BodaiToolInvocationSubscriber(
            redis_url=bodai_cfg.redis_url,
            consumer_group=bodai_cfg.consumer_group,
            hot_store=hot_store,
            xreadgroup_block_ms=bodai_cfg.xreadgroup_block_ms,
            per_event_timeout_seconds=bodai_cfg.per_event_timeout_seconds,
        )
    else:
        logger.info(
            "bodai_tool_invocation_subscriber disabled; no Redis-Streams "
            "producer will populate the conversations table"
        )

    return WebSocketInvocationsSubscriber(
        hot_store=hot_store,
        poll_interval_seconds=websocket_cfg.poll_interval_seconds,
        bodai_subscriber=bodai_sub,
    )


def _subscriber_running(subscriber: Any) -> bool:
    """Read the actual running state of the subscriber stack.

    ``WebSocketInvocationsSubscriber`` is an orchestrator: the read loop
    that does the work lives on its inner ``bodai_subscriber``. Prefer
    the inner subscriber's live boolean when one is present, and fall
    back to the stack's own attribute for simpler test doubles.

    Note: the MCP server stores the result of ``start_event_subscriber``
    once at lifespan startup, so the health flag is still a startup
    snapshot unless that caller re-reads this state per health request.
    """
    inner = getattr(subscriber, "_bodai_subscriber", None)
    if inner is not None:
        inner_running = getattr(inner, "running", None)
        if isinstance(inner_running, bool):
            return inner_running
    return bool(getattr(subscriber, "running", False))


async def start_event_subscriber(subscriber: Any | None) -> bool:
    """Start the subscriber stack, reporting whether it is running.

    Returns:
        ``True`` when the subscriber started and reports itself running,
        ``False`` otherwise. Never raises: a subscriber that cannot reach
        Redis must not take the server down.
    """
    if subscriber is None:
        return False
    try:
        await subscriber.start()
    except Exception as exc:  # noqa: BLE001, RUF100 - background_task: subscriber start must not take the server down
        logger.warning("Event subscriber start failed (%s)", exc)
        return False
    running = _subscriber_running(subscriber)
    if not running:
        logger.warning(
            "Event subscriber did not start (source=%s); the conversations "
            "table will stay empty and the knowledge graph will stay empty",
            getattr(subscriber, "source", None),
        )
    return running


async def stop_event_subscriber(subscriber: Any | None) -> None:
    """Stop the subscriber stack. Never raises."""
    if subscriber is None:
        return
    try:
        await subscriber.stop()
    except Exception as exc:  # noqa: BLE001, RUF100 - background_task: subscriber stop must never raise
        logger.warning("Event subscriber stop failed (%s)", exc)
