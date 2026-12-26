"""Read-only query surface over ``metrics_substrate``.

Borrowed from :class:`~akosha.storage.hot_store.HotStore` the way
:class:`~akosha.storage.span_query.SpanQuery` borrows it: no second
connection, no ORM, and the store's own lock so a concurrent write cannot
tear the read. It lives in its own module because
``akosha/storage/hot_store.py`` is deliberately small — the CI test
``tests/unit/test_hot_store_subclass.py`` caps it at 500 lines, and the
module is "the code-graph overlay", not a query surface.

Why the count exists at all: the ``/health`` metrics feed reports
``entities_count``, and the DURABLE row count is the ground truth. The
Prometheus exposure is a separate path that keeps working when the
durable write does not, so a live series on ``/metrics`` says nothing
about whether anything is being stored. The count is what tells the two
apart.

:class:`MetricsQuery` is the matching read surface behind the
``akosha_search_metrics`` MCP tool: until it existed, the only reader of
``metrics_substrate`` was the health counter, so an operator could see
that rows were landing but not what they were.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from .hot_store import HotStore

__all__ = [
    "MetricPoint",
    "MetricsQuery",
    "count_metrics_points",
]


class MetricPoint(BaseModel):
    """One metric data point, as stored in ``metrics_substrate``."""

    ts: int
    service_name: str
    service_namespace: str
    scope_name: str
    metric_name: str
    data_type: str
    unit: str | None = None
    description: str | None = None
    value_sum: float | None = None
    value_count: int | None = None
    value_min: float | None = None
    value_max: float | None = None
    value_sum_of_squares: float | None = None
    is_monotonic: bool | None = None
    buckets_json: dict[str, Any] | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    resource: dict[str, Any] = Field(default_factory=dict)


_SELECT_COLS = (
    "ts, service_name, service_namespace, scope_name, metric_name, data_type, "
    "unit, description, value_sum, value_count, value_min, value_max, "
    "value_sum_of_squares, is_monotonic, buckets_json, attributes, resource"
)

# Newest first. The tiebreakers cover the whole UNIQUE key over service name,
# namespace, scope, metric name, ts and attributes, so the order is total even
# when one batch stamps several points at the same instant.
_ORDER = (
    "ORDER BY ts DESC, metric_name DESC, service_name DESC, "
    "service_namespace DESC, scope_name DESC, CAST(attributes AS VARCHAR) DESC"
)


def _coerce_json(value: Any) -> dict[str, Any]:
    """Normalise a JSON column to a dict.

    DuckDB's JSON type surfaces as ``str`` on some builds and as a decoded
    object on others, so the read path accepts either rather than binding
    the read path to one build's representation.
    """
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str | bytes):
        decoded = json.loads(value)
        return decoded if isinstance(decoded, dict) else {}
    return {}


def _coerce_optional_json(value: Any) -> dict[str, Any] | None:
    """Normalise a nullable JSON column (``buckets_json``) to a dict or None."""
    if value is None:
        return None
    return _coerce_json(value)


def _optional_float(value: Any) -> float | None:
    return None if value is None else float(value)


def _optional_int(value: Any) -> int | None:
    return None if value is None else int(value)


def _to_point(row: tuple[Any, ...]) -> MetricPoint:
    return MetricPoint(
        ts=int(row[0]),
        service_name=str(row[1]),
        service_namespace=str(row[2]),
        scope_name=str(row[3]),
        metric_name=str(row[4]),
        data_type=str(row[5]),
        unit=row[6],
        description=row[7],
        value_sum=_optional_float(row[8]),
        value_count=_optional_int(row[9]),
        value_min=_optional_float(row[10]),
        value_max=_optional_float(row[11]),
        value_sum_of_squares=_optional_float(row[12]),
        is_monotonic=None if row[13] is None else bool(row[13]),
        buckets_json=_coerce_optional_json(row[14]),
        attributes=_coerce_json(row[15]),
        resource=_coerce_json(row[16]),
    )


class MetricsQuery:
    """Read-only queries over ``metrics_substrate``.

    Borrows the receiver's HotStore. Does not open its own connection and
    never writes.
    """

    def __init__(self, hot_store: HotStore) -> None:
        self._store = hot_store

    @property
    def _table(self) -> str:
        return str(getattr(self._store, "metrics_substrate_table", "metrics_substrate"))

    def _table_exists(self) -> bool:
        conn = self._store.conn
        if conn is None:
            return False
        return bool(
            conn.execute(
                "SELECT 1 FROM duckdb_tables() WHERE table_name = ?",
                [self._table],
            ).fetchone()
        )

    async def search(
        self,
        *,
        metric_name: str | None = None,
        service_name: str | None = None,
        service_namespace: str | None = None,
        data_type: str | None = None,
        since_unix_nano: int | None = None,
        until_unix_nano: int | None = None,
        limit: int = 50,
    ) -> list[MetricPoint]:
        """Newest-first bounded page over stored metric points.

        Filters are exact-match and all optional. ``since_unix_nano`` is
        inclusive and ``until_unix_nano`` exclusive, both against ``ts`` —
        the producer's sample timestamp in Unix nanoseconds, NOT a server
        receive clock (unlike ``spans_substrate.received_at_unix_nano``).

        Returns ``[]`` when the table does not exist yet: the receiver's
        DDL owns it, so "not created" means "nothing has landed".
        """
        if limit < 1:
            raise ValueError(f"limit must be >= 1, got {limit}")
        if not self._table_exists():
            return []

        conditions: list[str] = []
        params: list[Any] = []
        if metric_name is not None:
            conditions.append("metric_name = ?")
            params.append(metric_name)
        if service_name is not None:
            conditions.append("service_name = ?")
            params.append(service_name)
        if service_namespace is not None:
            conditions.append("service_namespace = ?")
            params.append(service_namespace)
        if data_type is not None:
            conditions.append("data_type = ?")
            params.append(data_type)
        if since_unix_nano is not None:
            conditions.append("ts >= ?")
            params.append(int(since_unix_nano))
        if until_unix_nano is not None:
            conditions.append("ts < ?")
            params.append(int(until_unix_nano))

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        sql = f"SELECT {_SELECT_COLS} FROM {self._table} {where} {_ORDER} LIMIT ?"
        params.append(int(limit))

        async with self._store._lock:
            conn = self._store.conn
            if conn is None:
                return []
            rows = conn.execute(sql, params).fetchall()
        return [_to_point(r) for r in rows]


async def count_metrics_points(store: HotStore, limit: int = 1000) -> int:
    """The number of metric points currently persisted, bounded by ``limit``.

    Bounded for the same reason ``query_traces`` is: the health probe runs
    on the request path, and an unbounded COUNT over a table that grows
    for thirty days is a latency risk on ``/health``. Past the limit the
    count is a LOWER BOUND, which is what the feed needs — "is anything
    there", not "exactly how much".

    Raises when the table does not exist: a oneiric that predates the
    metrics substrate has no such table, and the caller treats that as
    "no metrics persisted" rather than as an outage of its own.
    """
    async with store._lock:
        if not store.conn:
            raise RuntimeError("Hot store not initialized")
        row = store.conn.execute(
            "SELECT count(*) FROM (SELECT 1 FROM metrics_substrate LIMIT ?)",
            [limit],
        ).fetchone()
        return int(row[0]) if row else 0
