"""Tool profile registration groups for Akosha MCP server.

Maps ToolProfile levels to specific register_*() call lists, controlling
which tools are exposed at startup based on the AKOSHA_TOOL_PROFILE
environment variable.

Profile tiers:
    MINIMAL:  Health probes only.
    STANDARD: Adds core Akosha memory aggregation tools.
    FULL:     Everything including Session-Buddy and PyCharm integration.

The dispatch surface (REGISTRATION_MAP + AKOSHA_MANDATORY_GROUPS) is
consumed by :func:`mcp_common.tools.dispatch._apply_tool_profile_async`
when called from :func:`akosha.mcp.server.create_app`'s lifespan.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from mcp_common.tools import ToolProfile

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


MINIMAL_REGISTRATIONS: list[str] = [
    "register_health_tools_akosha",
]

STANDARD_REGISTRATIONS: list[str] = [
    *MINIMAL_REGISTRATIONS,
    "register_akosha_tools",
    "register_skill_tools",
    "register_otel_span_tools",
]

FULL_REGISTRATIONS: list[str] = [
    *STANDARD_REGISTRATIONS,
    "register_session_buddy_tools",
    "register_pycharm_tools",
    "register_otel_query_tools",
    "register_otel_retention_tools",
    "register_fitness_tools",
    "register_eventbridge_tools",
    # Phase 1 cross-repo capability search
    "register_cross_repo_tools",
    # Phase 4 federation — akosha_list_ecosystem_skills aggregator
    "register_ecosystem_skills",
]

PROFILE_REGISTRATIONS: dict[ToolProfile, list[str]] = {
    ToolProfile.MINIMAL: MINIMAL_REGISTRATIONS,
    ToolProfile.STANDARD: STANDARD_REGISTRATIONS,
    ToolProfile.FULL: FULL_REGISTRATIONS,
}

REGISTRATION_DESCRIPTIONS: dict[str, str] = {
    "register_health_tools_akosha": "Liveness, readiness, and dependency health probes (always loaded)",
    "register_akosha_tools": "Core memory aggregation: embeddings, search, analytics, anomaly detection, knowledge graph",
    "register_session_buddy_tools": "Session-Buddy integration: in-process memory ingestion via shared hot store",
    "register_pycharm_tools": "IDE diagnostics, regex search, function-usage lookup, and import analysis via PyCharm",
    "register_otel_query_tools": "OTel trace queries by system_id and attribute filters (Bodai feedback loop)",
    "register_otel_span_tools": (
        "OTel substrate read path: keyset-paginated span search (R-2), "
        "per-pair health aggregate (R-3), and metrics_substrate point search"
    ),
    "register_otel_retention_tools": (
        "Retention sweep trigger, the one mutating operation on the spans "
        "substrate; kept at FULL so STANDARD stays read-only"
    ),
    "register_fitness_tools": "Fitness analysis for Bodai routing feedback loop (failure rate, p99 latency per task class)",
    "register_eventbridge_tools": "EventBridge publisher: emit Akosha analytics events to the unified Bodai queue",
    "register_cross_repo_tools": "Phase 1 cross-repo capability search (Bodai component adapter/tool/error catalog)",
    "register_skill_tools": "Phase 1 server-published skills (akosha_list_skills + akosha_get_skill, signed via skills_signer)",
    "register_agents_tools": (
        "Phase 3 server-published agents (akosha_list_agents + akosha_get_agent, signed via "
        "skills_signer; mandatory at every profile tier per plan §11 B-6)"
    ),
    "register_ecosystem_skills": (
        "Phase 4 federation: akosha_list_ecosystem_skills aggregator across all 5 "
        "Bodai servers (1s/server timeout, circuit breaker, file cache, pagination)"
    ),
}

REGISTRATION_TOOLS: dict[str, list[str]] = {
    "register_health_tools_akosha": [
        "get_liveness",
        "get_readiness",
        "health_check_service",
        "health_check_all",
        "wait_for_dependency",
        "wait_for_all_dependencies",
    ],
    "register_akosha_tools": [
        "akosha_generate_embedding",
        "akosha_generate_batch_embeddings",
        "akosha_search_all_systems",
        "akosha_detect_anomalies",
        "akosha_analyze_trends",
        "akosha_correlate_systems",
        "akosha_query_knowledge_graph",
        "akosha_get_system_metrics",
    ],
    "register_session_buddy_tools": [
        "akosha_store_memory",
        "akosha_batch_store_memories",
    ],
    "register_pycharm_tools": [
        "akosha_search_code_patterns",
        "akosha_get_code_problems",
        "akosha_find_function_usage",
        "akosha_analyze_imports",
        "pycharm_health",
    ],
    "register_otel_query_tools": ["query_local_traces"],
    "register_otel_span_tools": [
        "akosha_search_spans",
        "akosha_spans_summary",
        "akosha_search_metrics",
    ],
    "register_otel_retention_tools": ["akosha_force_retention_sweep"],
    "register_fitness_tools": [
        "akosha_run_fitness_analysis",
        "akosha_get_fitness_analyzer_status",
    ],
    "register_eventbridge_tools": ["akosha_publish_to_eventbridge"],
    "register_cross_repo_tools": ["akosha_cross_repo_capability_search"],
    "register_skill_tools": ["akosha_list_skills", "akosha_get_skill"],
    "register_agents_tools": ["akosha_list_agents", "akosha_get_agent"],
    "register_ecosystem_skills": ["akosha_list_ecosystem_skills"],
}


def get_active_profile(env_var: str = "AKOSHA_TOOL_PROFILE") -> ToolProfile:
    """Read the active tool profile from the environment."""
    return ToolProfile.from_env(env_var)


# ---------------------------------------------------------------------------
# W0 apply_tool_profile dispatch surface.
#
# REGISTRATION_MAP routes each group key from PROFILE_REGISTRATIONS to a
# per-group registration callable (taking the FastMCP app). AKOSHA_MANDATORY_GROUPS
# is a set of registration_map keys whose registrars run AFTER per-profile
# dispatch at every profile (always-on). Set to a subset of
# REGISTRATION_MAP.keys(); the W0 helper raises if a mandatory key is missing
# from the map.
# ---------------------------------------------------------------------------


# Lazy import to avoid pulling group_registers at module load — the per-group
# wrappers themselves lazy-import their inner modules.
# The callable parameters are variadic because ``mcp_common.tools.dispatch``
# types the server as the upstream ``fastmcp.FastMCP`` while the group
# registrars annotate the ``mcp_common.fastmcp.FastMCP`` subclass; the
# ellipsis keeps both assignable to the dispatch helper's ``RegisterFn``.
def _build_registration_map() -> dict[str, Callable[..., Awaitable[None] | None]]:
    """Build the {group_key: register_fn(app)} map.

    Local import keeps ``akosha.mcp.tools.profiles`` importable without the
    per-group register modules being fully resolved (avoids circular imports
    via the legacy ``register_all_tools`` path).
    """
    from akosha.mcp.tools.group_registers import (
        register_agents_tools_group,
        register_akosha_group,
        register_cross_repo_group,
        register_ecosystem_skills_group,
        register_eventbridge_group,
        register_fitness_group,
        register_health_akosha_group,
        register_otel_query_group,
        register_otel_retention_group,
        register_otel_span_group,
        register_pycharm_group,
        register_session_buddy_group,
        register_skill_tools_group,
    )

    return {
        "register_health_tools_akosha": register_health_akosha_group,
        "register_akosha_tools": register_akosha_group,
        "register_session_buddy_tools": register_session_buddy_group,
        "register_pycharm_tools": register_pycharm_group,
        "register_otel_query_tools": register_otel_query_group,
        "register_otel_span_tools": register_otel_span_group,
        "register_otel_retention_tools": register_otel_retention_group,
        "register_fitness_tools": register_fitness_group,
        "register_eventbridge_tools": register_eventbridge_group,
        "register_cross_repo_tools": register_cross_repo_group,
        "register_skill_tools": register_skill_tools_group,
        "register_agents_tools": register_agents_tools_group,
        "register_ecosystem_skills": register_ecosystem_skills_group,
    }


REGISTRATION_MAP: dict[str, Callable[..., Awaitable[None] | None]] = _build_registration_map()

# Always-on groups: registered at every profile level in addition to the
# per-profile list. Per plan §11 B-6, the Phase 3 ``register_agents_tools``
# group MUST be available at the MINIMAL tier — the installer reaches for
# ``akosha_list_agents`` / ``akosha_get_agent`` even when running in a stripped-down
# profile. The Phase 4 federation is also mandatory so orchestrators can
# discover skills via the federation path regardless of profile.
AKOSHA_MANDATORY_GROUPS: set[str] = {
    "register_health_tools_akosha",
    "register_ecosystem_skills",
    "register_agents_tools",
}


__all__ = [
    "AKOSHA_MANDATORY_GROUPS",
    "FULL_REGISTRATIONS",
    "MINIMAL_REGISTRATIONS",
    "PROFILE_REGISTRATIONS",
    "REGISTRATION_DESCRIPTIONS",
    "REGISTRATION_MAP",
    "REGISTRATION_TOOLS",
    "STANDARD_REGISTRATIONS",
    "get_active_profile",
]
