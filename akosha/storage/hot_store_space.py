"""Embedding-space persistence and search helpers for :mod:`akosha.storage.hot_store`.

Kept out of ``hot_store.py`` so the HotStore module stays a thin subclass of
Oneiric's ``DuckdbHotStore`` (``tests/unit/test_hot_store_subclass.py`` caps
the module size). Akosha owns the embedding-space contract columns on the
substrate's ``conversations`` table: this module adds them idempotently,
stamps the active ``(embedding_model, embedding_dim)`` pair on every insert,
and scopes vector search to that pair.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Any

from oneiric.adapters.vector.duckdb_hot_store import _to_naive_utc

from akosha.processing.embedding_dim import (
    EmbeddingSpace,
    validate_record_embedding_space,
    validate_stored_embedding_space,
)

logger = logging.getLogger(__name__)

# DuckDB reports fixed-size array columns as e.g. ``FLOAT[1024]``.
_EMBEDDING_WIDTH_PATTERN = re.compile(r"\[(\d+)\]")


def strip_tz_suffix(s: str) -> str:
    """Strip ISO-8601 tz suffix off a timestamp string.

    DuckDB currently accepts the ``+00:00`` suffix against a
    ``TIMESTAMP`` column without complaint, but stripping it is defense
    in depth -- a DuckDB/ICU upgrade could regress this path, and
    query_traces is on the hot read-side of every Bodai component. The
    space-separator ``YYYY-MM-DD HH:MM:SS`` form is unchanged.
    """
    if "T" not in s:
        return s  # already space-separated, not ISO; leave as-is
    # Trailing "Z" → drop it.
    if s.endswith("Z"):
        return s[:-1]
    # Trailing "+HH:MM" or "-HH:MM" → drop it (only if it's a tz offset,
    # not a date-parsed value; ISO dates don't carry these suffixes).
    for sep in ("+", "-"):
        idx = s.rfind(sep)
        if idx > 10:  # past the date portion (YYYY-MM-DD)
            tail = s[idx:]
            if ":" in tail and len(tail) == 6:  # +HH:MM or -HH:MM form
                return s[:idx]
    return s


def is_zero_vector(v: list[float]) -> bool:
    """True iff every component of ``v`` is numerically ~zero.

    Used by :meth:`HotStore.search_similar` to detect callers that
    probe with a zero embedding. A zero query produces NULL cosine
    similarities against every row (``0 / 0 = NaN`` in DuckDB), and
    ``NULL >= threshold`` filters them out — so without this guard the
    substrate returns ``[]`` and silently breaks any caller that
    probes that way.

    Threshold ``1e-10`` matches the pre-Phase-5 akosha heuristic;
    tight enough to reject actual zero vectors but loose enough to
    not flag legitimate near-zero embeddings (which are extremely
    rare in practice for normalized embeddings).
    """
    return all(abs(x) < 1e-10 for x in v)


def _embedding_column_width(conn: Any) -> int | None:
    """Return ``conversations.embedding``'s declared width, or ``None``.

    DuckDB reports fixed-size array columns as ``FLOAT[1024]``; a missing
    table, an unsuffixed type, or a connection double that cannot answer
    ``pragma_table_info`` all return ``None``.
    """
    try:
        row: Any = conn.execute(
            "SELECT type FROM pragma_table_info('conversations') WHERE name = 'embedding'"
        ).fetchone()
    except Exception:  # noqa: BLE001, RUF100 - background_task: connection doubles without pragma support are treated as unknown width
        return None
    if row is None or not row[0]:
        return None
    match = _EMBEDDING_WIDTH_PATTERN.search(str(row[0]))
    return int(match.group(1)) if match is not None else None


def reconcile_embedding_width(store: Any, conn: Any) -> int | None:
    """Move a persisted ``conversations`` table aside when its width is stale.

    The substrate creates the table with ``CREATE TABLE IF NOT EXISTS``
    at its configured width, so a hot.db written at the retired 384
    width kept ``embedding FLOAT[384]`` after the fleet moved to 1024.
    Every insert of a 1024-wide vector then failed inside DuckDB with
    ``Conversion Error: Cannot cast list with length 1024 to array with
    length 384``, taking the Bodai event subscriber's indexing down.

    Renaming the old table preserves its rows -- their 384-wide vectors
    belong to a retired embedding space and cannot be searched by the
    active one anyway -- without rewriting a multi-GB database. The
    substrate's schema initializer then creates the table at the active
    width.

    Returns:
        The stale width that was moved aside, or ``None`` when the
        column already matches (or there is no table yet).
    """
    expected = int(store._embedding_dim)
    actual = _embedding_column_width(conn)
    if actual is None or actual == expected:
        return None
    legacy_table = f"conversations_legacy_{actual}"
    suffix = 1
    while conn.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name = ?",
        [legacy_table],
    ).fetchone():
        suffix += 1
        legacy_table = f"conversations_legacy_{actual}_{suffix}"
    logger.warning(
        "akosha.hot_store.embedding_width_migrated expected=%s found=%s legacy_table=%s",
        expected,
        actual,
        legacy_table,
    )
    # DuckDB refuses to rename a table while indexes depend on it; the
    # substrate's schema initializer recreates these on the new table.
    for index_name in (
        "embedding_hnsw_index",
        "system_id_index",
        "timestamp_index",
        "system_timestamp_index",
    ):
        conn.execute(f"DROP INDEX IF EXISTS {index_name}")
    conn.execute(f"ALTER TABLE conversations RENAME TO {legacy_table}")
    store._initialize_schema(conn)
    return actual


def ensure_embedding_space_columns(store: Any, conn: Any) -> None:
    """Idempotently add the embedding-space columns to an older table.

    Oneiric owns the substrate DDL and does not carry the pair, so Akosha
    adds the columns on initialize. Existing rows were written before the
    space contract existed: their schema width is truthful, so
    ``embedding_dim`` is backfilled from the live column type while
    ``embedding_model`` stays NULL (unknown) rather than guessed. Vector
    search filters on the active pair, so legacy rows are excluded until
    re-embedded.
    """
    conn.execute("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS embedding_model VARCHAR")
    conn.execute("ALTER TABLE conversations ADD COLUMN IF NOT EXISTS embedding_dim INTEGER")
    result = conn.execute(
        "SELECT type FROM pragma_table_info('conversations') WHERE name = 'embedding'"
    )
    row: Any = None
    try:
        row = result.fetchone()
    except Exception:  # noqa: BLE001, RUF100 - background_task: a connection double without a row result falls back to the configured width
        row = None
    width = store._embedding_dim
    if row is not None and row[0]:
        match = _EMBEDDING_WIDTH_PATTERN.search(str(row[0]))
        if match is not None:
            width = int(match.group(1))
    conn.execute(
        "UPDATE conversations SET embedding_dim = ? WHERE embedding_dim IS NULL",
        [width],
    )


async def insert_hot_record(store: Any, record: Any) -> None:
    """Insert a conversation record with its embedding-space pair.

    Mirrors :meth:`oneiric.adapters.vector.duckdb_hot_store.DuckdbHotStore.insert`
    (same fail-loud dim check) but names the columns so Akosha's added
    ``embedding_model`` / ``embedding_dim`` fields are stamped on every row.
    """
    actual_dim = len(record.embedding)
    if actual_dim != store._embedding_dim:
        logger.warning(
            "akosha.hot_store.dim_mismatch",
            extra={
                "expected": store._embedding_dim,
                "actual": actual_dim,
                "conversation_id": record.conversation_id,
            },
        )
        raise ValueError(
            f"DuckdbHotStore.insert: embedding dim mismatch "
            f"(expected {store._embedding_dim}, got {actual_dim})"
        )
    space: EmbeddingSpace = store._embedding_space
    validate_record_embedding_space(record, space)
    async with store._lock:
        await store._run_off_loop(
            lambda conn: conn.execute(
                """
                INSERT INTO conversations
                    (system_id, conversation_id, content, embedding,
                     timestamp, metadata, content_hash, uploaded_at,
                     embedding_model, embedding_dim)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    record.system_id,
                    record.conversation_id,
                    record.content,
                    record.embedding,
                    _to_naive_utc(record.timestamp),
                    record.metadata,
                    store._compute_content_hash(record.content),
                    datetime.now(UTC),
                    space.model,
                    space.dim,
                ],
            )
        )


def search_similar_in_space(
    store: Any,
    conn: Any,
    query_embedding: list[float],
    system_id: str | None,
    limit: int,
    threshold: float,
) -> list[dict[str, Any]]:
    """Run the vector similarity query scoped to the active embedding space.

    Rows recorded in a different space (or legacy rows whose model is
    unknown) are excluded by the ``WHERE`` predicate rather than mixed
    into the results; every returned row is also asserted against the
    active pair.
    """
    space: EmbeddingSpace = store._embedding_space
    conditions: list[str] = []
    where_params: list[Any] = []
    if system_id is not None:
        conditions.append("system_id = ?")
        where_params.append(system_id)
    conditions.append("embedding_model = ?")
    where_params.append(space.model)
    conditions.append("embedding_dim = ?")
    where_params.append(space.dim)
    conditions.append("list_cosine_similarity(embedding, ?) >= ?")
    where_params.extend((query_embedding.copy(), threshold))
    where_clause = " AND ".join(conditions)
    # Safe: where_clause interpolates only literal fragments; every caller
    # value is bound through a ? placeholder.
    rows = conn.execute(
        f"""
        SELECT system_id, conversation_id, content, timestamp, metadata,
               embedding_model, embedding_dim,
               list_cosine_similarity(embedding, ?) AS score
        FROM conversations
        WHERE {where_clause}
        ORDER BY score DESC
        LIMIT ?
        """,
        [query_embedding.copy(), *where_params, limit],
    ).fetchall()
    results: list[dict[str, Any]] = []
    for r in rows:
        validate_stored_embedding_space(
            space,
            stored_model=r[5],
            stored_dim=r[6],
            context=f"hot store conversation {r[1]!r}",
        )
        results.append(
            {
                "system_id": r[0],
                "conversation_id": r[1],
                "content": r[2],
                "timestamp": r[3],
                "metadata": r[4],
                "embedding_model": r[5],
                "embedding_dim": r[6],
                "score": float(r[7]),
            }
        )
    return results


__all__ = [
    "ensure_embedding_space_columns",
    "insert_hot_record",
    "is_zero_vector",
    "reconcile_embedding_width",
    "search_similar_in_space",
    "strip_tz_suffix",
]
