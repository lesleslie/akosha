"""Per-category relevance half-life decay in Akosha (REQ-FLEETMEM-003).

Phase 3 of ``docs/plans/2026-11-20-fleet-memory-retrieval-quality.md``.
Oneiric owns the shared category -> half-life table; Akosha consumes it for
derived records and records the half-life id plus computed factor on every
returned row. This is ranking only: no record is ever removed or expired.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from oneiric.core.relevance_decay import HALF_LIFE_TABLE as ONEIRIC_HALF_LIFE_TABLE
from oneiric.core.relevance_decay import HALF_LIFE_TABLE_VERSION
from oneiric.core.relevance_decay import relevance_decay as oneiric_relevance_decay

from akosha.mcp.tools.akosha_tools import register_search_tools
from akosha.observability.prometheus_metrics import get_metrics_registry
from akosha.processing.embeddings import EmbeddingService
from akosha.processing.relevance_decay import (
    DECAY_APPLIED_METRIC,
    DERIVED_RECORD_CATEGORY,
    HALF_LIFE_TABLE,
    apply_relevance_decay,
    build_recall_decay_health,
    resolve_decay_category,
)
from akosha.processing.rerank import RerankConfig, RerankStage

pytestmark = [pytest.mark.unit, pytest.mark.req("REQ-FLEETMEM-003")]

NOW = datetime(2026, 12, 28, 12, 0, 0, tzinfo=UTC)


class Vector(list):
    """List subclass mimicking numpy.ndarray by exposing ``.tolist()``."""

    def tolist(self) -> list[float]:
        return list(self)


@dataclass
class CapturingRegistry:
    """Minimal registry that captures registered tools keyed by name."""

    tools: dict[str, Any]

    def __init__(self) -> None:
        self.tools = {}

    def register(self, metadata: Any) -> Any:
        def decorator(func: Any) -> Any:
            self.tools[metadata.name] = func
            return func

        return decorator


@pytest.fixture(autouse=True)
def _disable_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AKOSHA_API_TOKEN", raising=False)
    monkeypatch.setenv("AKOSHA_AUTH_ENABLED", "false")


def _row(
    conversation_id: str,
    *,
    similarity: float | None = 0.8,
    score: float | None = None,
    timestamp: datetime | str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "system_id": "mahavishnu",
        "conversation_id": conversation_id,
        "content": f"row {conversation_id}",
        "similarity": similarity,
        "timestamp": timestamp if timestamp is not None else NOW,
    }
    if score is not None:
        row["score"] = score
    if metadata is not None:
        row["metadata"] = metadata
    return row


def _embedding_service() -> MagicMock:
    service = MagicMock(spec=EmbeddingService)
    service.generate_embedding = AsyncMock(return_value=Vector([0.1] * 1024))
    return service


def _hot_store(rows: list[dict[str, Any]]) -> MagicMock:
    store = MagicMock()
    store.search_similar = AsyncMock(return_value=rows)
    return store


def _registered_search_tool(
    rows: list[dict[str, Any]] | None,
) -> Any:
    registry = CapturingRegistry()
    register_search_tools(
        registry,
        _embedding_service(),
        hot_store=_hot_store(rows) if rows is not None else None,
        rerank_stage=RerankStage(RerankConfig()),
    )
    return registry.tools["akosha_search_all_systems"]


def test_half_life_halves_score_and_order_is_decay_after_fusion() -> None:
    """One half-life old scores 0.5x; decay runs on the fused score, after fusion.

    The aged row's raw channel similarity is the highest in the set, but its
    fused (FTS + vector RRF) ``score`` is lower than the fresh row's. Decay
    must multiply the fused ``score`` — not the channel similarity, which
    would be decaying before fusion — and the decayed ordering must put the
    fresh row first even though raw similarity ranked the aged row first.
    """
    aged = _row(
        "aged",
        similarity=0.95,
        score=0.030,
        timestamp=NOW - timedelta(days=5),  # exactly one sessions half-life
    )
    fresh = _row("fresh", similarity=0.60, score=0.020, timestamp=NOW)

    # Fusion's own order (by fused score) puts the aged row first.
    assert (
        sorted([aged, fresh], key=lambda r: r["score"], reverse=True)[0]["conversation_id"]
        == "aged"
    )

    decayed = apply_relevance_decay([aged, fresh], now=NOW)

    by_id = {row["conversation_id"]: row for row in decayed}
    assert by_id["aged"]["decay_factor"] == pytest.approx(0.5)
    assert by_id["aged"]["decay_policy_id"] == "sessions-5d"
    # Decay applied to the fused score (0.030 * 0.5), not similarity (0.95 * 0.5).
    assert by_id["aged"]["score"] == pytest.approx(0.015)
    # Raw channel similarity is preserved for explainability.
    assert by_id["aged"]["similarity"] == 0.95

    assert by_id["fresh"]["decay_factor"] == pytest.approx(1.0)
    assert by_id["fresh"]["score"] == pytest.approx(0.020)

    # Decay after fusion changes the order: fresh outranks the aged row.
    assert [row["conversation_id"] for row in decayed] == ["fresh", "aged"]


@pytest.mark.parametrize(
    ("category", "half_life_days"),
    [("sessions", 5), ("decisions", 90), ("preferences", 365)],
)
def test_one_half_life_old_scores_half(category: str, half_life_days: int) -> None:
    row = _row(
        "aged",
        similarity=0.8,
        timestamp=NOW - timedelta(days=half_life_days),
    )
    [decayed] = apply_relevance_decay([row], now=NOW, category=category)
    assert decayed["decay_factor"] == pytest.approx(0.5)
    assert decayed["decay_policy_id"] == HALF_LIFE_TABLE[category].half_life_id
    assert decayed["score"] == pytest.approx(0.8 * 0.5)


def test_fresh_record_keeps_full_score() -> None:
    [decayed] = apply_relevance_decay([_row("fresh", similarity=0.7)], now=NOW)
    assert decayed["decay_factor"] == pytest.approx(1.0)
    assert decayed["decay_policy_id"] == "sessions-5d"
    assert decayed["score"] == pytest.approx(0.7)


def test_future_timestamp_never_amplifies_score() -> None:
    """Clock skew clamps age to zero; the factor never exceeds 1.0."""
    future = _row("future", similarity=0.5, timestamp=NOW + timedelta(days=3))
    [decayed] = apply_relevance_decay([future], now=NOW)
    assert decayed["decay_factor"] == 1.0
    assert decayed["score"] == pytest.approx(0.5)


def test_unknown_category_is_strict_from_oneiric() -> None:
    """Unknown categories raise Oneiric's KeyError; Akosha does not soften it."""
    with pytest.raises(KeyError):
        oneiric_relevance_decay("not-a-category", timedelta(0))
    with pytest.raises(KeyError):
        apply_relevance_decay([], now=NOW, category="not-a-category")
    with pytest.raises(KeyError):
        apply_relevance_decay([_row("any", timestamp=NOW)], now=NOW, category="not-a-category")


def test_metadata_category_uses_shared_table_and_unknown_falls_back() -> None:
    preference = _row(
        "pref",
        timestamp=NOW - timedelta(days=365),
        metadata={"category": "preferences"},
    )
    context = _row("ctx", timestamp=NOW, metadata={"category": "context"})

    assert resolve_decay_category(preference) == "preferences"
    assert resolve_decay_category(context) == DERIVED_RECORD_CATEGORY

    decayed = {
        row["conversation_id"]: row for row in apply_relevance_decay([preference, context], now=NOW)
    }
    assert decayed["pref"]["decay_policy_id"] == "preferences-365d"
    assert decayed["pref"]["decay_factor"] == pytest.approx(0.5)
    assert decayed["ctx"]["decay_policy_id"] == "sessions-5d"


def test_decay_never_removes_or_expires_a_record() -> None:
    """A decay pass is ranking only: every input row comes back."""
    rows = [
        _row("fresh", similarity=0.8, timestamp=NOW),
        _row("one-half-life", similarity=0.8, timestamp=NOW - timedelta(days=5)),
        _row("ancient", similarity=0.9, timestamp=NOW - timedelta(days=10_000)),
        _row("missing-timestamp", similarity=0.4, timestamp="not-a-timestamp"),
        _row("unscored", similarity=None, timestamp=NOW),
    ]

    decayed = apply_relevance_decay(rows, now=NOW)

    assert len(decayed) == len(rows)
    assert {row["conversation_id"] for row in decayed} == {
        "fresh",
        "one-half-life",
        "ancient",
        "missing-timestamp",
        "unscored",
    }
    # Every returned row carries an explainable policy id and factor.
    assert all("decay_policy_id" in row for row in decayed)
    assert all(isinstance(row["decay_factor"], float) for row in decayed)
    # Ancient rows are still present even though their factor is tiny.
    ancient = next(row for row in decayed if row["conversation_id"] == "ancient")
    assert ancient["decay_factor"] < 1e-9
    assert ancient["similarity"] == 0.9
    # Input rows are not mutated by the decay pass.
    assert all("decay_policy_id" not in row for row in rows)


def test_policy_table_is_oneiric_shared_not_forked() -> None:
    assert HALF_LIFE_TABLE is ONEIRIC_HALF_LIFE_TABLE


def test_recall_decay_health_reports_policy_table_version() -> None:
    health = build_recall_decay_health()
    assert health["ok"] is True
    assert health["ranking_only"] is True
    assert health["policy_table_version"] == HALF_LIFE_TABLE_VERSION
    assert health["categories"] == {
        "decisions": "decisions-90d",
        "preferences": "preferences-365d",
        "sessions": "sessions-5d",
    }


def test_decay_counter_is_incremented_per_category() -> None:
    registry = get_metrics_registry()
    before = registry.get_sample_value(DECAY_APPLIED_METRIC, {"category": "sessions"})
    apply_relevance_decay([_row("counted", timestamp=NOW)], now=NOW)
    after = registry.get_sample_value(DECAY_APPLIED_METRIC, {"category": "sessions"})
    assert before is not None
    assert after == before + 1


@pytest.mark.asyncio
async def test_search_all_systems_applies_decay_before_top_k_and_records_fields() -> None:
    """The MCP search path decays before rerank/top-k truncation.

    With ``limit=1`` the aged row has the higher raw similarity but the lower
    decayed score; a pipeline that truncated before decaying would return it.
    """
    # Timestamps relative to the real clock the search path reads.
    clock = datetime.now(UTC)
    rows = [
        _row(
            "aged",
            similarity=0.95,
            timestamp=clock - timedelta(days=5),
        ),
        _row("fresh", similarity=0.60, timestamp=clock),
    ]

    tool = _registered_search_tool(rows)
    result = await tool(query="anything", limit=1)

    assert result["mode"] == "real"
    assert result["total_results"] == 1
    returned = result["results"][0]
    assert returned["conversation_id"] == "fresh"
    assert returned["decay_policy_id"] == "sessions-5d"
    assert returned["decay_factor"] == pytest.approx(1.0, abs=1e-3)
    assert returned["similarity"] == pytest.approx(0.60)
    assert returned["score"] == pytest.approx(0.60, abs=1e-3)


@pytest.mark.asyncio
async def test_search_all_systems_returns_every_row_with_decay_fields() -> None:
    now = datetime.now(UTC)
    rows = [
        _row("aged", similarity=0.95, timestamp=now - timedelta(days=5)),
        _row("fresh", similarity=0.60, timestamp=now),
    ]
    tool = _registered_search_tool(rows)

    result = await tool(query="anything", limit=10)

    assert result["total_results"] == 2
    assert [r["conversation_id"] for r in result["results"]] == ["fresh", "aged"]
    aged = next(r for r in result["results"] if r["conversation_id"] == "aged")
    assert aged["decay_policy_id"] == "sessions-5d"
    assert aged["decay_factor"] == pytest.approx(0.5, abs=1e-3)
    assert aged["similarity"] == pytest.approx(0.95)
    assert aged["score"] == pytest.approx(0.95 * aged["decay_factor"])
    assert all("decay_policy_id" in row and "decay_factor" in row for row in result["results"])


@pytest.mark.asyncio
async def test_search_fallback_row_carries_decay_fields() -> None:
    tool = _registered_search_tool(None)
    result = await tool(query="anything", limit=5)

    assert result["mode"] == "fallback"
    assert result["total_results"] == 1
    fallback = result["results"][0]
    assert fallback["decay_policy_id"] == "sessions-5d"
    assert fallback["decay_factor"] == pytest.approx(1.0, abs=1e-3)
