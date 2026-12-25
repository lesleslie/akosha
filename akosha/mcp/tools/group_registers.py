"""Per-group registration wrappers for the W0 apply_tool_profile helper.

Each wrapper takes a single FastMCP app and registers its tool group,
creating any required services inline (lite-mode aware). The
PROFILE_REGISTRATIONS / REGISTRATION_MAP dispatch in
:mod:`akosha.mcp.tools.profiles` routes per-profile group lists to
these wrappers via the W0 mcp_common helper.

Groups that depend on services which are not initialized (lite mode)
log and skip — preserving the legacy ``register_all_tools`` semantics
where missing services dropped the affected groups rather than failing
the whole lifespan.
"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fastmcp import FastMCP

logger = logging.getLogger(__name__)


def register_health_akosha_group(app: FastMCP) -> None:
    """Register always-on health probes."""
    from akosha.mcp.tools import register_health_tools_akosha

    register_health_tools_akosha(app)
    logger.info("Registered health check tools")


async def register_akosha_group(app: FastMCP) -> None:
    """Register core Akosha memory-aggregation tools.

    Resolves services via the same factories the lifespan uses (see
    ``akosha.mcp.server`` ``lifespan``). This keeps registration aligned
    with what the lifespan already initialises — without this, every
    embedding / search / analytics / graph tool group is silently dropped
    because the W0 dispatch path passes only ``app`` to each group.

    Lite-mode handling is preserved: callers that explicitly want to skip
    the analytics subset can pass ``analytics_service=None`` via
    ``register_akosha_tools`` directly — this wrapper mirrors the
    pre-refactor ``register_all_tools`` behaviour of always wiring up
    services that the lifespan has initialised.

    Hot-store wiring (Sub-plan C): best-effort ``HotStore`` creation is
    threaded through to ``register_akosha_tools`` so
    ``akosha_search_all_systems`` reads real data instead of returning the
    legacy hard-coded mock. When creation fails (lite mode / DuckDB
    missing), ``hot_store`` is ``None`` and the tool falls back to an
    informational result.

    Wave 5: when the lifespan has published its HotStore and
    KnowledgeGraphBuilder via ``set_shared_*``, reuse those instances so
    the data the CodeGraphIngester writes and the kg_refresh task
    populates is visible to the tool handlers (they would otherwise read
    from a different in-memory DuckDB). The same applies to the initialized
    ``TimeSeriesAnalytics``: reusing the lifespan-owned instance is what lets
    the analytics tools see the durable ``metric_points`` rows loaded by
    ``initialize()``.
    """
    from akosha.mcp.tools.akosha_tools import register_akosha_tools
    from akosha.mcp.tools.tool_registry import FastMCPToolRegistry
    from akosha.processing.analytics import TimeSeriesAnalytics
    from akosha.processing.embeddings import get_embedding_service
    from akosha.processing.knowledge_graph import KnowledgeGraphBuilder

    # ``get_embedding_service`` returns a process-wide singleton that the
    # lifespan has already initialised — same instance as ``server.py``
    # passes through the lifespan context dict.
    embedding_service = get_embedding_service()
    # Prefer the lifespan-owned, initialized analytics service. Constructing
    # a fresh ``TimeSeriesAnalytics()`` here left its cache empty because the
    # durable SQLite rows are loaded only by ``initialize()``, so the four
    # analytics tools reported "Insufficient data" against a populated
    # metrics.db. The fallback preserves direct registration outside the
    # lifespan (tests) where no shared service has been published.
    analytics_service = _get_shared_analytics_service()
    if analytics_service is None:
        analytics_service = TimeSeriesAnalytics()
    # Wave 5: prefer the lifespan-owned KnowledgeGraphBuilder so the
    # periodic-refresh task populates the same instance the tools read.
    graph_builder = _get_shared_kg_builder() or KnowledgeGraphBuilder()

    # Best-effort HotStore creation via the shared async helper. Mirrors
    # the pattern used by ``register_session_buddy_group`` /
    # ``register_pycharm_group`` — when creation fails (lite mode /
    # DuckDB missing), ``hot_store`` ends up ``None`` and the tool falls
    # back to the informational branch. Wave 5: prefer the lifespan-
    # owned instance so the CodeGraphIngester's writes are visible here.
    hot_store = await _try_create_hot_store()

    registry = FastMCPToolRegistry(app)
    register_akosha_tools(
        registry,
        embedding_service=embedding_service,
        analytics_service=analytics_service,
        graph_builder=graph_builder,
        hot_store=hot_store,
    )
    logger.info("Registered Akosha core tools")


def register_cross_repo_group(app: FastMCP) -> None:
    """Register Phase 1 cross-repo capability search tools.

    The capability catalog is seeded at module import time and lives in
    ``akosha.mcp.tools.cross_repo_tools``. No service dependencies, no
    embedding-service required — registration is safe to run at any
    profile tier including lite mode.
    """
    from akosha.mcp.tools.cross_repo_tools import register_cross_repo_tools
    from akosha.mcp.tools.tool_registry import FastMCPToolRegistry

    registry = FastMCPToolRegistry(app)
    register_cross_repo_tools(registry)
    logger.info("Registered cross-repo capability search tools")


def register_skill_tools_group(app: FastMCP) -> None:
    """Register Phase 1 ``akosha_list_skills`` / ``akosha_get_skill`` MCP tools.

    No service dependencies — the tools read the static catalog from
    ``akosha/mcp/skills_catalog/`` and access the :class:`SkillsSigner`
    via the module-level singleton populated at lifespan startup
    (``akosha.mcp.signer_feed.init_signer_feed_state``). Both tools
    return informative error envelopes if the signer has not been
    initialized yet (pre-lifespan / lite mode).
    """
    from akosha.mcp.tools.skill_tools import register_skill_tools

    register_skill_tools(app)
    logger.info("Registered skill_tools (akosha_list_skills + akosha_get_skill)")


def register_agents_tools_group(app: FastMCP) -> None:
    """Register Phase 3 ``akosha_list_agents`` / ``akosha_get_agent`` MCP tools.

    Mirrors :func:`register_skill_tools_group`'s shape — no service
    dependencies, reads the static catalog from
    ``akosha/mcp/tools/agents/``, accesses the lifespan-owned
    :class:`SkillsSigner` via the module-level singleton. Both tools
    return informative error envelopes if the signer has not been
    initialized yet (pre-lifespan / lite mode).

    **B-6 critical contract**: the ``akosha_get_agent`` tool returns
    ``body == system_prompt``. Without this, the installer would ship
    non-functional agents. The end-to-end test
    ``tests/integration/test_get_agent_e2e.py`` asserts this invariant.
    """
    from akosha.mcp.tools.agents_tools import register_agents_tools

    register_agents_tools(app)
    logger.info("Registered agents_tools (akosha_list_agents + akosha_get_agent)")


def register_ecosystem_skills_group(app: FastMCP) -> None:
    """Register Phase 4 federation tool ``akosha_list_ecosystem_skills``.

    Aggregates ``mcp__<server>__list_skills`` responses from all 5 Bodai
    servers with a 1-second per-server timeout, per-server circuit
    breaker (3 failures in 30s → 60s skip), atomic file-cache at
    ``~/.akosha/cache/ecosystem_skills.json``, and cursor-based
    pagination. No service dependencies on lifespan-owned singletons;
    the cache and circuit-breaker registry are constructed inline.

    Federation is registered through the lifecycle via
    ``register_ecosystem_skills`` (kept distinct from the W0 wrapper for
    direct test access — the same callable is invoked here).
    """
    from akosha.mcp.tools.ecosystem_skills import register_ecosystem_skills

    register_ecosystem_skills(app)
    logger.info("Registered ecosystem_skills federation tool")


async def register_session_buddy_group(app: FastMCP) -> None:
    """Register Session-Buddy integration tools. Skipped if hot_store cannot be built."""
    from akosha.mcp.tools.session_buddy_tools import register_session_buddy_tools
    from akosha.mcp.tools.tool_registry import FastMCPToolRegistry

    hot_store = await _try_create_hot_store()
    if hot_store is None:
        logger.info("Skipping Session-Buddy tools: hot_store unavailable")
        return
    registry = FastMCPToolRegistry(app)
    register_session_buddy_tools(registry, hot_store)
    logger.info("Registered Session-Buddy integration tools")


async def register_pycharm_group(app: FastMCP) -> None:
    """Register PyCharm integration tools. Skipped if hot_store cannot be built."""
    from akosha.mcp.tools.pycharm_tools import register_pycharm_tools
    from akosha.mcp.tools.tool_registry import FastMCPToolRegistry

    hot_store = await _try_create_hot_store()
    if hot_store is None:
        logger.info("Skipping PyCharm tools: hot_store unavailable")
        return
    registry = FastMCPToolRegistry(app)
    register_pycharm_tools(registry, hot_store)
    logger.info("Registered PyCharm integration tools")


async def register_otel_query_group(app: FastMCP) -> None:
    """Register OTel trace query tools. Skipped if hot_store cannot be built."""
    from akosha.mcp.tools.otel_tools import register_otel_query_tools

    hot_store = await _try_create_hot_store()
    if hot_store is None:
        logger.info("Skipping OTel query tools: hot_store unavailable")
        return
    register_otel_query_tools(app, hot_store)
    logger.info("Registered OTel query tools")


def register_otel_span_group(app: FastMCP) -> None:
    """Register the ``spans_substrate`` browse tools (read-path R-2).

    Unlike ``register_otel_query_group`` this does NOT call
    ``_try_create_hot_store``. That helper falls back to *constructing* a
    store when the lifespan has not published one, which is precisely the
    second connection spec §4.1 forbids -- the receiver is the only writer of
    ``spans_substrate``, and a second handle would read whatever that handle
    happens to see.

    Registration therefore needs no store at all: ``akosha_search_spans`` resolves
    the shared one per call and returns ``[]`` when there is none, so the
    group registers cleanly at every profile tier and in lite mode.
    """
    from akosha.mcp.tools.otel_retention_tools import register_otel_retention_tools
    from akosha.mcp.tools.otel_span_tools import register_otel_span_tools

    register_otel_span_tools(app)
    # The retention trigger is the substrate's one mutating operation: it
    # asks the receiver's sweep loop to run a cycle now, and that cycle
    # DELETEs rows older than the retention horizon from `spans_substrate`
    # (plus the 24h canary and `_dlq_rows` sweeps). This is the operator
    # interface the operator selected -- the sweep is otherwise reachable
    # only by waiting out the interval (6h by default).
    #
    # The tool SIGNALS; it never deletes. The loop owns the single DuckDB
    # connection and performs the DELETE, so a caller cannot race it.
    register_otel_retention_tools(app)
    logger.info("Registered spans_substrate browse tools")


def register_fitness_group(app: FastMCP) -> None:
    """Register FitnessAnalyzer tools (failure-rate / p99 latency signals).

    Creates the analyzer, starts its periodic poll loop, and registers its
    tools. The analyzer keeps signals in memory only — the historical
    external populate step was removed in 2026-09-26.

    R-6 replaced the per-component HTTP fan-out with ``SpanQuery.summary``
    over ``spans_substrate``. PR-A3 wired the two together: the analyzer
    borrows the lifespan-owned HotStore through
    ``get_shared_hot_store()``, so its reads hit the same substrate the
    OTLP receiver writes to. Registering happens after
    ``set_shared_hot_store``, so the store is always available here.

    The declared ``(task_class, selector)`` inventory comes from
    ``spans_substrate.declared_pairs`` in settings. It is NOT derived from
    the rows being analysed: a pair that migrated and went quiet would then
    vanish rather than report zero, making "idle" indistinguishable from
    "broken". See
    ``docs/decisions/2026-10-21-fitness-analyzer-pair-inventory.md``.

    Do not declare the cross product (15 task classes x 5 selectors = 75
    pairs). That yields 75 rows of "configured but never emitted" — the
    same healthy-looking-zero defect, only louder. A pair belongs in the
    inventory only when a named emitter is expected to produce it.

    With no store available (a direct tool-registration call outside the
    lifespan) the analyzer is constructed inert rather than raising: the
    group must still register so ``akosha_run_fitness_analysis`` exists and can
    report why it has no signals.
    """
    import asyncio

    from akosha.mcp.tools.fitness_tools import init_fitness_analyzer, register_fitness_tools
    from akosha.processing.fitness_analyzer import FitnessAnalyzer
    from akosha.storage.span_query import SpanQuery

    store = _shared_store_only()
    span_query = SpanQuery(store) if store is not None else None
    declared = _declared_pairs()

    analyzer = FitnessAnalyzer(
        span_query=span_query,
        declared_pairs=declared,
    )
    init_fitness_analyzer(analyzer)

    if span_query is None or not declared:
        # Logged rather than silent: an inert analyzer and a broken one look
        # identical from the tool surface, and the difference is exactly
        # what an operator is being asked to debug at 3am.
        logger.info(
            "FitnessAnalyzer registered inert (span_query=%s declared_pairs=%d); "
            "akosha_run_fitness_analysis will report no signals",
            span_query is not None,
            len(declared),
        )

    try:
        loop = asyncio.get_running_loop()
        _fitness_loop_task = loop.create_task(analyzer.start())  # noqa: RUF006
    except RuntimeError:
        logger.debug("No running event loop; fitness analyzer poll loop not started")

    register_fitness_tools(app)
    logger.info("Registered fitness analysis tools")


def _shared_store_only() -> Any:
    """The lifespan-owned HotStore, or ``None``. Never constructs one.

    Deliberately unlike :func:`_try_create_hot_store`, which falls back to
    building a fresh store. That fallback is right for the search tools but
    catastrophic here: a freshly-constructed in-memory DuckDB is a
    DIFFERENT database from the one the OTLP receiver is writing spans
    into. The analyzer would query an empty substrate every cycle and report
    every declared pair as idle — a permanently-wrong number produced by
    infrastructure that looks correct.
    """
    with contextlib.suppress(Exception):
        from akosha.mcp.server import get_shared_hot_store

        return get_shared_hot_store()
    return None


def _declared_pairs() -> list[tuple[str, str]]:
    """Parse ``spans_substrate.declared_pairs`` into ``(task_class, selector)``.

    Entries are ``"task_class:selector"`` strings. A malformed entry is
    skipped with a warning rather than raising: one typo in a YAML list
    would otherwise take down every tool registration in the profile, which
    is a far worse failure than a pair quietly missing from a dashboard.

    A selector containing ``:`` is not supported — none of the enum values
    do, and supporting it would need a quoting convention nobody has asked
    for. The split is on the LAST colon so a future namespaced task_class
    still works.
    """
    try:
        from akosha.config import get_config

        raw = get_config().spans_substrate.declared_pairs
    except Exception as exc:  # noqa: BLE001, RUF100 - mcp_tool_handler: tool group registration falls back to no declared pairs when settings are unavailable  # pragma: no cover - settings unavailable
        logger.warning("spans_substrate.declared_pairs unavailable: %s", exc)
        return []
    if not raw:
        return []
    pairs: list[tuple[str, str]] = []
    for entry in raw:
        if not isinstance(entry, str) or ":" not in entry:
            logger.warning("spans_substrate.declared_pairs: skipping %r", entry)
            continue
        task_class, _, selector = entry.rpartition(":")
        if not task_class or not selector:
            logger.warning("spans_substrate.declared_pairs: skipping %r", entry)
            continue
        pairs.append((task_class, selector))
    return pairs


def register_eventbridge_group(app: FastMCP) -> None:
    """Register EventBridge publisher tool (always-on, disabled by config)."""
    from akosha.config import AkoshaConfig
    from akosha.mcp.tools.eventbridge_tools import register_eventbridge_tools

    # Per-call re-read: each tool invocation calls the lambda, which
    # constructs a fresh AkoshaConfig so operators can flip
    # AKOSHA_EVENTBRIDGE_ENABLED without restarting the MCP server.
    def _enabled_fn() -> bool:
        return AkoshaConfig().eventbridge.enabled

    register_eventbridge_tools(app, enabled_fn=_enabled_fn)
    logger.info("Registered EventBridge publisher tools")


async def _try_create_hot_store():
    """Best-effort hot-store creation + initialization matching the legacy skip-if-missing pattern.

    Returns an *initialised* ``HotStore`` (DuckDB connection opened, schema
    created). The pre-fix version constructed the store but never called
    ``.initialize()``, so every dependent tool (``akosha_search_code_patterns``,
    ``akosha_find_function_usage``, etc.) crashed at runtime with
    ``RuntimeError("Hot store not initialized")``.

    Wave 5: when the lifespan has published a shared HotStore via
    ``akosha.mcp.server.set_shared_hot_store``, return that instance
    directly so the tool handlers read from the same database the
    CodeGraphIngester writes to. Falls back to per-call construction
    when the lifespan hasn't run (e.g. tests bypassing the full
    lifespan path) — preserves the pre-Wave-5 behaviour.
    """
    shared: Any = None
    with contextlib.suppress(Exception):
        from akosha.mcp.server import get_shared_hot_store

        shared = get_shared_hot_store()
    # ``get_shared_hot_store`` may not be importable in some test
    # contexts (suppress catches the ImportError); fall through to
    # per-call construction when ``shared`` is still None.
    if shared is not None:
        return shared

    try:
        from akosha.storage import create_hot_store

        store = create_hot_store()
        await store.initialize()
        return store
    except Exception as exc:  # noqa: BLE001, RUF100 - mcp_tool_handler: shared hot-store fallback treats store creation failure as unavailable
        logger.debug("create_hot_store() failed: %s", exc)
        return None


def _get_shared_kg_builder():
    """Return the lifespan-owned KnowledgeGraphBuilder, or ``None``.

    Mirrors :func:`_try_create_hot_store`'s shared-instance preference.
    Used by :func:`register_akosha_group` so the graph the periodic-refresh
    task populates is the same instance the ``akosha_get_graph_statistics``
    tool reads.
    """
    try:
        from akosha.mcp.server import get_shared_kg_builder

        return get_shared_kg_builder()
    except Exception:  # noqa: BLE001, RUF100 - mcp_tool_handler: shared knowledge-graph builder lookup treats failure as unavailable
        return None


def _get_shared_analytics_service():
    """Return the lifespan-owned initialized TimeSeriesAnalytics, or ``None``.

    Mirrors :func:`_get_shared_kg_builder`. The lifespan loads the durable
    SQLite metric rows in ``initialize()``; reusing that instance is what makes
    ``akosha_get_system_metrics`` / ``akosha_analyze_trends`` /
    ``akosha_detect_anomalies`` / ``akosha_correlate_systems`` see real data.
    """
    try:
        from akosha.mcp.server import get_shared_analytics_service

        return get_shared_analytics_service()
    except Exception as exc:  # noqa: BLE001, RUF100 - mcp_tool_handler: shared analytics service lookup treats failure as unavailable
        logger.debug("Shared analytics service lookup failed: %s", exc)
        return None


__all__ = [
    "register_agents_tools_group",
    "register_akosha_group",
    "register_cross_repo_group",
    "register_ecosystem_skills_group",
    "register_eventbridge_group",
    "register_fitness_group",
    "register_health_akosha_group",
    "register_otel_query_group",
    "register_otel_span_group",
    "register_pycharm_group",
    "register_session_buddy_group",
    "register_skill_tools_group",
]
