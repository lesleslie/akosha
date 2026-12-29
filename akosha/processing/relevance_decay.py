"""Per-category relevance half-life decay for Akosha's derived records.

# req: REQ-FLEETMEM-003

Phase 3 of ``docs/plans/2026-11-20-fleet-memory-retrieval-quality.md``:
make ranking respect how fast a memory kind goes stale. Oneiric owns the
shared category -> half-life table (``oneiric.core.relevance_decay``;
ADR 020 §1), and this module is the Akosha consumer for derived records.
Operator-continuity records belong to Kit; the table is shared, not forked.

Ranking, not retention
----------------------
The score factor is ``0.5 ** (age / half_life)``. It multiplies a record's
ranking score and nothing else. It never deletes, expires, or hides a
record: correction and deletion stay with the semantic owner (ADR 020 §8),
and any retention policy is a separate, explicit decision. A decay pass
returns the same number of rows it was given.

Where the factor applies
------------------------
The factor applies **after fusion and before any importance weighting**::

    retrieve -> fuse -> relevance decay -> importance weighting -> top-k

Phase 2 (lexical + vector fusion) has not landed in Akosha yet, so today
"fusion" is the vector channel's retrieval list. :func:`apply_relevance_decay`
takes that post-fusion candidate list, multiplies each row's score (the
fused ``score`` when present, else the channel ``similarity``) by its
decay factor, and sorts by the decayed score **before** the rerank stage
truncates to ``top_k`` — otherwise an aged row could be dropped by the
truncation before its factor was ever considered. Akosha has no
importance-weighting step today; when one is added it must run *after*
this function so it multiplies the already decayed score. The order
changes results, so ``tests/test_relevance_decay.py`` asserts it.

Every returned row carries ``decay_policy_id`` (the shared table's
half-life id, e.g. ``sessions-5d``) and ``decay_factor``, so a score is
explainable after the fact.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from oneiric.core.relevance_decay import (
    HALF_LIFE_TABLE,
    HALF_LIFE_TABLE_VERSION,
    relevance_decay,
)

from akosha.observability.prometheus_metrics import record_decay_applied

__all__ = [
    "DECAY_APPLIED_METRIC",
    "DERIVED_RECORD_CATEGORY",
    "HALF_LIFE_TABLE",
    "HALF_LIFE_TABLE_VERSION",
    "apply_relevance_decay",
    "build_recall_decay_health",
    "resolve_decay_category",
]

#: Akosha's derived records are session evidence (ADR 020), so the default
#: category is the shared table's ``sessions`` entry.
DERIVED_RECORD_CATEGORY = "sessions"

#: Prometheus rendering of the plan's ``akosha.decay.applied{category}``
#: counter (a Counter gains the ``_total`` suffix).
DECAY_APPLIED_METRIC = "akosha_decay_applied_total"

#: Singular spellings a record may carry that name a shared plural category.
_CATEGORY_ALIASES: dict[str, str] = {
    "session": "sessions",
    "decision": "decisions",
    "preference": "preferences",
}


def resolve_decay_category(row: Mapping[str, Any]) -> str:
    """Resolve the shared half-life category for one Akosha derived record.

    Akosha's derived records are session evidence, so the default is
    ``sessions``. A record whose ``metadata["category"]`` names one of the
    shared table's categories (singular or plural) uses that category's
    half-life instead — e.g. a preference memory pushed from Session-Buddy
    gets the durable preferences half-life. Any other metadata value falls
    back to the derived-record default rather than inventing a half-life:
    the shared table stays the single source of truth.
    """
    metadata = row.get("metadata")
    declared: Any = metadata.get("category") if isinstance(metadata, Mapping) else None
    if not isinstance(declared, str) or not declared.strip():
        return DERIVED_RECORD_CATEGORY
    normalized = declared.strip().lower()
    normalized = _CATEGORY_ALIASES.get(normalized, normalized)
    if normalized in HALF_LIFE_TABLE:
        return normalized
    return DERIVED_RECORD_CATEGORY


def _as_utc(value: Any) -> datetime | None:
    """Parse a row timestamp (``datetime`` or ISO string) as aware UTC."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _numeric_score(row: Mapping[str, Any]) -> float | None:
    """Return the row's score: fused ``score`` first, else ``similarity``."""
    for key in ("score", "similarity"):
        value = row.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def _rank_key(row: Mapping[str, Any]) -> float:
    """Sort key: decayed score, with unscored rows pinned behind scored ones."""
    score = _numeric_score(row)
    return float("-inf") if score is None else score


def apply_relevance_decay(
    rows: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    category: str | None = None,
) -> list[dict[str, Any]]:
    """Apply the shared per-category half-life factor to post-fusion rows.

    Takes the candidate list after fusion (today: the vector channel's
    retrieval list) and returns copies with ``score`` decayed to
    ``raw_score * decay_factor``, ``decay_policy_id`` and ``decay_factor``
    recorded, sorted by the decayed score descending. Rows without a numeric
    score keep their input order behind the scored rows. No input row is
    mutated and no row is dropped.

    Args:
        rows: Candidate records after fusion. Each is read for ``score`` (the
            fused score) or ``similarity``, ``timestamp`` (created or last
            confirmed; missing means age zero), and optional
            ``metadata["category"]``.
        now: Clock for the age calculation; defaults to the current UTC time.
        category: Force one shared half-life category for every row. An
            unknown category raises ``KeyError`` from Oneiric's
            :func:`relevance_decay`; that strictness is inherited, not
            softened here.

    Returns:
        New row dicts, one per input row, ordered by decayed score.
    """
    if category is not None:
        # Validate even for an empty row list so an unknown category fails
        # loudly with Oneiric's own KeyError instead of silently doing nothing.
        relevance_decay(category, timedelta(0))

    clock = datetime.now(UTC) if now is None else now
    clock = clock.replace(tzinfo=UTC) if clock.tzinfo is None else clock.astimezone(UTC)

    decayed: list[dict[str, Any]] = []
    for row in rows:
        row_category = category if category is not None else resolve_decay_category(row)
        created = _as_utc(row.get("timestamp"))
        age = clock - created if created is not None else timedelta(0)
        policy = relevance_decay(row_category, age)
        updated = dict(row)
        raw_score = _numeric_score(row)
        updated["score"] = raw_score * policy.decay_factor if raw_score is not None else None
        updated["decay_policy_id"] = policy.decay_policy_id
        updated["decay_factor"] = policy.decay_factor
        record_decay_applied(row_category)
        decayed.append(updated)

    decayed.sort(key=_rank_key, reverse=True)
    return decayed


def build_recall_decay_health() -> dict[str, Any]:
    """Return the ``/health`` ``recall_decay`` entry.

    Reports the active shared policy table version and the half-life id for
    every category so an operator can see which policy ranked rows.
    Informational only: ``ok`` is always True — ranking never gates health.
    """
    return {
        "ok": True,
        "policy_table_version": HALF_LIFE_TABLE_VERSION,
        "ranking_only": True,
        "categories": {name: entry.half_life_id for name, entry in sorted(HALF_LIFE_TABLE.items())},
    }
