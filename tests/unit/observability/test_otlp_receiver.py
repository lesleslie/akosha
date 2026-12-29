"""``OTLPReceiver`` — validation, ingest, DLQ, and the fail-loud boot.

Driven with real protobuf messages, not doubles. The mapping from
``ResourceSpans`` to a substrate row is where the two silent-wrongness bugs
this file pins actually live, and a hand-rolled fake would happily carry the
wrong field names through a test that passes.

The one thing deliberately NOT covered here is the port binding itself: that
needs a live listener and lands in the e2e module, which is marked ``slow``.
"""

from __future__ import annotations

import gzip
import json
from contextlib import suppress
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx2 as httpx
import pytest
from opentelemetry.proto.collector.trace.v1 import trace_service_pb2
from opentelemetry.proto.common.v1 import common_pb2
from opentelemetry.proto.resource.v1 import resource_pb2
from opentelemetry.proto.trace.v1 import trace_pb2

from akosha.observability import otlp_metrics
from akosha.observability import otlp_receiver as receiver_mod
from akosha.observability.otlp_receiver import (
    OTLPReceiver,
    RowValidationError,
    _as_cost,
    _drop_invalid_proto_ids,
    _hex_id_to_base64,
    _normalize_row_columns,
    _TraceServiceServicer,
    _translate_otlp_json,
)
from akosha.observability.resource_validator import ResourceAttributeValidator
from akosha.storage.hot_store import HotStore


@pytest.fixture
async def store() -> HotStore:
    hs = HotStore(database_path=":memory:", embedding_dim=384)
    await hs.initialize()
    return hs


@pytest.fixture
def receiver(store: HotStore) -> OTLPReceiver:
    return OTLPReceiver(store, grpc_port=0, http_port=0)


@pytest.mark.asyncio
async def test_running_tracks_start_and_stop(
    store: HotStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``running`` is False until start() succeeds and False again after stop()."""
    receiver = OTLPReceiver(store, grpc_port=0, http_port=0)
    assert receiver.running is False
    monkeypatch.setattr(receiver, "_start_grpc", AsyncMock())
    monkeypatch.setattr(receiver, "_start_http", AsyncMock())
    await receiver.start()
    assert receiver.running is True
    await receiver.stop()
    assert receiver.running is False


def _request(
    *,
    trace_id: bytes = b"\x01" * 16,
    span_id: bytes = b"\x02" * 8,
    service_name: str | None = "mahavishnu",
    service_namespace: str | None = "bodai",
    span_name: str = "unit-test-span",
    start: int = 1_000_000_000,
    end: int | None = None,
    status_code: int = 1,
    span_attrs: list[Any] | None = None,
) -> Any:
    """Build a real ``ExportTraceServiceRequest``."""
    resource_attrs = []
    if service_name is not None:
        resource_attrs.append(common_pb2.KeyValue(key="service.name", value=_sv(service_name)))
    if service_namespace is not None:
        resource_attrs.append(
            common_pb2.KeyValue(key="service.namespace", value=_sv(service_namespace))
        )
    return trace_service_pb2.ExportTraceServiceRequest(
        resource_spans=[
            trace_pb2.ResourceSpans(
                resource=resource_pb2.Resource(attributes=resource_attrs),
                scope_spans=[
                    trace_pb2.ScopeSpans(
                        spans=[
                            trace_pb2.Span(
                                trace_id=trace_id,
                                span_id=span_id,
                                name=span_name,
                                start_time_unix_nano=start,
                                end_time_unix_nano=start + 5_000_000 if end is None else end,
                                status=trace_pb2.Status(code=status_code),
                                attributes=span_attrs or [],
                            )
                        ]
                    )
                ],
            )
        ]
    )


def _sv(value: str) -> common_pb2.AnyValue:
    return common_pb2.AnyValue(string_value=value)


def _stored(receiver: OTLPReceiver, sql: str) -> list[tuple[Any, ...]]:
    return receiver._hot_store.conn.execute(sql).fetchall()


# ── pre_validate ─────────────────────────────────────────────────────────


def test_a_complete_row_passes(receiver: OTLPReceiver) -> None:
    assert (
        receiver.pre_validate(
            {
                "service_name": "m",
                "service_namespace": "b",
                "span_name": "s",
                "start_time_unix_nano": 1,
            }
        )
        is None
    )


@pytest.mark.parametrize(
    "missing", ["service_name", "service_namespace", "span_name", "start_time_unix_nano"]
)
def test_each_required_field_is_required(receiver: OTLPReceiver, missing: str) -> None:
    row = {
        "service_name": "m",
        "service_namespace": "b",
        "span_name": "s",
        "start_time_unix_nano": 1,
    }
    del row[missing]
    error = receiver.pre_validate(row)
    assert error is not None
    assert error.field == missing
    assert error.reason == "not_null"


def test_empty_string_counts_as_absent(receiver: OTLPReceiver) -> None:
    """``service_name=""`` is not a service.

    proto3 cannot distinguish an unset string from an empty one — both arrive
    as ``""`` — so treating empty as present would let every producer that
    omits the resource attribute write a span attributed to a nameless service,
    which is exactly what the "unknown" default in the proto mapping exists to
    prevent.
    """
    error = receiver.pre_validate(
        {"service_name": "", "service_namespace": "b", "span_name": "s", "start_time_unix_nano": 1}
    )
    assert error is not None
    assert error.field == "service_name"


def test_the_reported_field_is_deterministic(receiver: OTLPReceiver) -> None:
    """A row missing several required fields must name the same one every run.

    ``REQUIRED_FIELDS`` is a frozenset, and frozenset iteration order varies
    with the hash seed. A DLQ row whose ``field`` differs between two runs of
    the same batch cannot be diagnosed from its own evidence — and these are
    the rows that exist precisely because something went wrong.
    """
    empty: dict[str, Any] = {}
    reported = {receiver.pre_validate(empty).field for _ in range(200)}
    assert reported == {"service_name"}


def test_an_unknown_status_code_is_rejected(receiver: OTLPReceiver) -> None:
    error = receiver.pre_validate(
        {
            "service_name": "m",
            "service_namespace": "b",
            "span_name": "s",
            "start_time_unix_nano": 1,
            "status_code": "STATUS_CODE_WEIRD",
        }
    )
    assert error is not None
    assert (error.field, error.reason) == ("status_code", "enum")


def test_all_three_status_codes_are_accepted(receiver: OTLPReceiver) -> None:
    for code in ("STATUS_CODE_UNSET", "STATUS_CODE_OK", "STATUS_CODE_ERROR"):
        row = {
            "service_name": "m",
            "service_namespace": "b",
            "span_name": "s",
            "start_time_unix_nano": 1,
            "status_code": code,
        }
        assert receiver.pre_validate(row) is None


def test_a_null_status_code_is_allowed(receiver: OTLPReceiver) -> None:
    """Absent is not the same as invalid.

    ``status_code`` is nullable in the substrate, and a producer that sends no
    status at all should not have every one of its spans quarantined.
    """
    row = {
        "service_name": "m",
        "service_namespace": "b",
        "span_name": "s",
        "start_time_unix_nano": 1,
    }
    assert receiver.pre_validate(row) is None


def test_unserializable_attributes_are_rejected(receiver: OTLPReceiver) -> None:
    error = receiver.pre_validate(
        {
            "service_name": "m",
            "service_namespace": "b",
            "span_name": "s",
            "start_time_unix_nano": 1,
            "attributes": {"bad": object()},
        }
    )
    assert error is not None
    assert (error.field, error.reason) == ("attributes", "json")


# ── _handle_batch ingest ─────────────────────────────────────────────────


async def test_a_valid_span_lands_in_the_substrate(receiver: OTLPReceiver) -> None:
    result = await receiver._handle_batch(_request())
    assert result == {
        "inserted": 1,
        "deduped": 0,
        "rejected": 0,
        "error_message": "",
    }
    rows = _stored(receiver, "SELECT span_id, service_name, span_name FROM spans_substrate")
    assert len(rows) == 1
    assert rows[0][1] == "mahavishnu"


async def test_service_identity_comes_from_the_resource(receiver: OTLPReceiver) -> None:
    """The regression a Span-level lookup would have caused.

    In OTLP the service identity is a ``ResourceSpans`` attribute, and a Span
    message has no ``resource`` field at all. Reading one off the span finds
    nothing and falls through to the "unknown" default — so every row in the
    system would be attributed to a service literally named "unknown", and the
    read path's ``service_name`` filter would match nothing. The test asserts
    the real name, which is the only thing that distinguishes this from the
    broken version.
    """
    await receiver._handle_batch(_request())
    names = {r[0] for r in _stored(receiver, "SELECT service_name FROM spans_substrate")}
    assert names == {"mahavishnu"}


async def test_replaying_the_same_request_is_a_dedup(receiver: OTLPReceiver) -> None:
    request = _request()
    assert (await receiver._handle_batch(request))["inserted"] == 1
    second = await receiver._handle_batch(request)
    assert second == {
        "inserted": 0,
        "deduped": 1,
        "rejected": 0,
        "error_message": "",
    }
    assert len(_stored(receiver, "SELECT 1 FROM spans_substrate")) == 1


async def test_span_ids_are_hex_encoded(receiver: OTLPReceiver) -> None:
    """OTLP carries span_id as bytes; the substrate stores hex.

    Bytes stored raw would render as b'\\x01\\x02...' and correlate with
    nothing. Hex is also what the read path's callers pass back as a filter.
    """
    await receiver._handle_batch(_request(trace_id=b"\xab" * 16, span_id=b"\xcd" * 8))
    rows = _stored(receiver, "SELECT span_id, trace_id FROM spans_substrate")
    assert rows[0][0] == "cd" * 8
    assert rows[0][1] == "ab" * 16


async def test_a_root_span_has_a_null_parent(receiver: OTLPReceiver) -> None:
    """proto3 leaves ``parent_span_id`` empty for a root span, not zero.

    Mapping that to the string ``""`` would make every root span look like it
    had a parent named empty-string, and any query filtering on parent would
    treat the roots as children of nothing.
    """
    await receiver._handle_batch(_request())
    assert _stored(receiver, "SELECT parent_span_id FROM spans_substrate")[0][0] is None


async def test_duration_is_derived_from_the_span_timestamps(
    receiver: OTLPReceiver,
) -> None:
    await receiver._handle_batch(_request(start=1_000_000_000))
    got = _stored(receiver, "SELECT duration_ms FROM spans_substrate")[0][0]
    assert got == pytest.approx(5.0)


async def test_read_path_columns_are_populated_not_left_in_the_json_blob(
    receiver: OTLPReceiver,
) -> None:
    """The columns ``SpanQuery.summary`` filters on must be real columns.

    Leaving these in the ``attributes`` JSON alone makes the whole read path
    return empty while ingest looks perfectly healthy: rows are landing, the
    table is populated, and every query misses because it filters on
    ``task_class``/``selector``/``outcome`` columns that are all NULL. That
    is the failure mode the fitness analyzer would have shipped as "every
    pair is idle".
    """
    request = _request(
        span_attrs=[
            common_pb2.KeyValue(key="task_class", value=_sv("mcp_tool_call")),
            common_pb2.KeyValue(key="selector", value=_sv("pool_route_execute")),
            common_pb2.KeyValue(key="outcome", value=_sv("success")),
            common_pb2.KeyValue(key="duration_ms", value=_sv("42.5")),
        ]
    )
    await receiver._handle_batch(request)
    row = _stored(
        receiver,
        "SELECT task_class, selector, outcome, latency_ms FROM spans_substrate",
    )[0]
    assert row == ("mcp_tool_call", "pool_route_execute", "success", 42.5)


async def test_the_semconv_dotted_task_class_is_also_accepted(
    receiver: OTLPReceiver,
) -> None:
    """``task.class`` is the canonical spelling; ``task_class`` is our convention.

    Producers set both (mahavishnu's enricher writes both), but a producer
    that emits only the semconv name must not become silently invisible —
    which is exactly what happened to the conversations path once already.
    """
    request = _request(
        span_attrs=[
            common_pb2.KeyValue(key="task.class", value=_sv("code_generation")),
            common_pb2.KeyValue(key="selector", value=_sv("least_loaded")),
        ]
    )
    await receiver._handle_batch(request)
    assert _stored(receiver, "SELECT task_class FROM spans_substrate")[0][0] == ("code_generation")


async def test_latency_falls_back_to_the_span_duration_when_unparseable(
    receiver: OTLPReceiver,
) -> None:
    """A stringly-typed ``duration_ms`` must not NULL the whole p99.

    Falling back to the span's own timestamps beats storing NULL: the fitness
    analyzer reads a missing latency as "no data for this pair" when the
    number was sitting right there in start/end.
    """
    request = _request(
        start=1_000_000_000,
        span_attrs=[common_pb2.KeyValue(key="duration_ms", value=_sv("not-a-number"))],
    )
    await receiver._handle_batch(request)
    assert _stored(receiver, "SELECT latency_ms FROM spans_substrate")[0][0] == (pytest.approx(5.0))


async def test_gen_ai_columns_are_promoted_and_flagged(receiver: OTLPReceiver) -> None:
    """``has_gen_ai_attrs`` exists so the read path filters on a boolean,
    not a JSON scan over ``attributes``.

    A boolean the read path can filter on beats JSON-contains over every
    row ever ingested. DuckDB has no secondary index here; the filter is
    still a scan, but one that never parses the JSON blob.
    """
    request = _request(
        span_attrs=[
            common_pb2.KeyValue(key="gen_ai.request.model", value=_sv("minimax-M3")),
            common_pb2.KeyValue(
                key="gen_ai.usage.input_tokens",
                value=common_pb2.AnyValue(int_value=120),
            ),
        ]
    )
    await receiver._handle_batch(request)
    row = _stored(
        receiver,
        "SELECT gen_ai_request_model, gen_ai_usage_input_tokens, has_gen_ai_attrs "
        "FROM spans_substrate",
    )[0]
    assert row == ("minimax-M3", 120, True)


async def test_a_span_with_no_gen_ai_attrs_is_not_flagged(
    receiver: OTLPReceiver,
) -> None:
    """The flag must be False, not NULL — a NULL flag escapes both filters."""
    await receiver._handle_batch(_request())
    assert _stored(receiver, "SELECT has_gen_ai_attrs FROM spans_substrate")[0][0] is False


async def test_any_gen_ai_attribute_sets_the_flag(receiver: OTLPReceiver) -> None:
    """The flag follows ``gen_ai.*`` presence, not only the promoted columns.

    pydantic-ai's ``execute_tool``/``invoke_agent`` spans carry only
    ``gen_ai.operation.name`` / ``gen_ai.tool.name`` / ``gen_ai.agent.name``
    and no promotable value; they must still be selectable with
    ``has_gen_ai_attrs=True``.
    """
    request = _request(
        span_name="execute_tool search",
        span_attrs=[
            common_pb2.KeyValue(key="gen_ai.operation.name", value=_sv("execute_tool")),
            common_pb2.KeyValue(key="gen_ai.tool.name", value=_sv("search")),
        ],
    )
    await receiver._handle_batch(request)
    assert _stored(receiver, "SELECT has_gen_ai_attrs FROM spans_substrate")[0][0] is True


async def test_operation_cost_is_bridged_to_the_gen_ai_usage_cost_column(
    receiver: OTLPReceiver,
) -> None:
    """pydantic-ai emits ``operation.cost``; the column reads gen_ai.usage.cost.

    Bridged at ingest because the launchd path's TracerProvider belongs to
    mcp-common, so a producer-side SpanProcessor cannot reach it.
    """
    request = _request(
        span_name="chat minimax-M4",
        span_attrs=[
            common_pb2.KeyValue(
                key="operation.cost",
                value=common_pb2.AnyValue(double_value=0.0125),
            ),
        ],
    )
    await receiver._handle_batch(request)
    cost, flagged = _stored(
        receiver,
        "SELECT gen_ai_usage_cost, has_gen_ai_attrs FROM spans_substrate",
    )[0]
    assert float(cost) == pytest.approx(0.0125)
    assert flagged is True


async def test_gen_ai_usage_cost_wins_over_the_operation_cost_alias(
    receiver: OTLPReceiver,
) -> None:
    """An explicit gen_ai.usage.cost is never overwritten by the alias."""
    request = _request(
        span_name="chat minimax-M4",
        span_attrs=[
            common_pb2.KeyValue(
                key="gen_ai.usage.cost",
                value=common_pb2.AnyValue(double_value=0.5),
            ),
            common_pb2.KeyValue(
                key="operation.cost",
                value=common_pb2.AnyValue(double_value=0.1),
            ),
        ],
    )
    await receiver._handle_batch(request)
    cost = _stored(receiver, "SELECT gen_ai_usage_cost FROM spans_substrate")[0][0]
    assert float(cost) == pytest.approx(0.5)


async def test_invoke_agent_span_gets_agent_run_task_class_and_outcome(
    receiver: OTLPReceiver,
) -> None:
    """An agent run joins the summary vocabulary without producer help.

    pydantic-ai's ``invoke_agent <name>`` span carries neither ``task.class``
    nor ``outcome``; a failed run is recorded on the span status instead.
    """
    await receiver._handle_batch(_request(span_name="invoke_agent mahavishnu", status_code=1))
    await receiver._handle_batch(_request(span_name="chat minimax-M4", span_id=b"\x03" * 8))
    await receiver._handle_batch(
        _request(
            span_name="invoke_agent mahavishnu",
            span_id=b"\x04" * 8,
            status_code=2,
        )
    )
    rows = _stored(
        receiver,
        "SELECT span_name, task_class, outcome FROM spans_substrate ORDER BY span_id",
    )
    assert rows[0] == ("invoke_agent mahavishnu", "agent_run", "success")
    assert rows[1] == ("chat minimax-M4", None, None)
    assert rows[2] == ("invoke_agent mahavishnu", "agent_run", "error")


async def test_an_in_flight_invoke_agent_span_is_not_scored_success(
    receiver: OTLPReceiver,
) -> None:
    """An unsettled run (end == 0) is neither success nor error.

    Stamping ``success`` from status UNSET would count an in-flight run in
    ``akosha_spans_summary(scored_outcomes_only=True)``, and because the
    substrate dedups on span_id and skips existing rows, the completed
    export carrying status ERROR would be discarded for good.
    """
    await receiver._handle_batch(_request(span_name="invoke_agent mahavishnu", end=0))
    row = _stored(receiver, "SELECT task_class, outcome FROM spans_substrate")[0]
    assert row == ("agent_run", None)


async def test_the_read_path_sees_a_gen_ai_chat_span(
    receiver: OTLPReceiver,
) -> None:
    """End-to-end: receiver -> SpanQuery, for the gen_ai columns and flag.

    A producer's gen_ai.* attributes were write-only before SpanQuery
    projected them; "the columns are populated" was provable only by SQL.
    """
    from akosha.storage.span_query import SpanQuery

    request = _request(
        span_name="chat minimax-M4",
        span_attrs=[
            common_pb2.KeyValue(key="gen_ai.provider.name", value=_sv("minimax")),
            common_pb2.KeyValue(key="gen_ai.request.model", value=_sv("minimax-M4")),
            common_pb2.KeyValue(
                key="gen_ai.usage.input_tokens",
                value=common_pb2.AnyValue(int_value=120),
            ),
            common_pb2.KeyValue(
                key="gen_ai.usage.output_tokens",
                value=common_pb2.AnyValue(int_value=45),
            ),
            common_pb2.KeyValue(
                key="operation.cost",
                value=common_pb2.AnyValue(double_value=0.0125),
            ),
        ],
    )
    await receiver._handle_batch(request)

    hits = await SpanQuery(receiver._hot_store).search(has_gen_ai_attrs=True, limit=10)
    assert len(hits) == 1
    hit = hits[0]
    assert hit.span_name == "chat minimax-M4"
    assert hit.gen_ai_provider_name == "minimax"
    assert hit.gen_ai_request_model == "minimax-M4"
    assert hit.gen_ai_usage_input_tokens == 120
    assert hit.gen_ai_usage_output_tokens == 45
    assert hit.gen_ai_usage_cost == pytest.approx(0.0125)
    assert _stored(receiver, "SELECT count(*) FROM _dlq_rows")[0][0] == 0


def _multi_span_request(spans: list[trace_pb2.Span]) -> Any:
    """One Export RPC carrying several spans in a single ScopeSpans."""
    return trace_service_pb2.ExportTraceServiceRequest(
        resource_spans=[
            trace_pb2.ResourceSpans(
                resource=resource_pb2.Resource(
                    attributes=[
                        common_pb2.KeyValue(key="service.name", value=_sv("mahavishnu")),
                        common_pb2.KeyValue(key="service.namespace", value=_sv("bodai")),
                    ]
                ),
                scope_spans=[trace_pb2.ScopeSpans(spans=spans)],
            )
        ]
    )


def _span_message(
    span_id: bytes,
    name: str,
    attrs: list[Any] | None = None,
) -> trace_pb2.Span:
    return trace_pb2.Span(
        trace_id=b"\x01" * 16,
        span_id=span_id,
        name=name,
        start_time_unix_nano=1_000_000_000,
        end_time_unix_nano=1_005_000_000,
        status=trace_pb2.Status(code=1),
        attributes=attrs or [],
    )


async def test_a_mixed_batch_keeps_the_later_span_gen_ai_values(
    receiver: OTLPReceiver,
) -> None:
    """A batch's INSERT column list comes from ``rows[0]``.

    The substrate writer takes ``columns = list(rows[0].keys())`` and fills
    each row with ``row.get(c)``. A first span with no gen_ai attributes
    used to shrink the key set for the whole batch, silently dropping the
    second span's gen_ai_request_model / usage_* values while still writing
    its has_gen_ai_attrs=True.
    """
    from akosha.storage.span_query import SpanQuery

    plain = _span_message(b"\x10" * 8, "chat openai")
    gen_ai = _span_message(
        b"\x11" * 8,
        "chat minimax-M4",
        [
            common_pb2.KeyValue(key="gen_ai.provider.name", value=_sv("minimax")),
            common_pb2.KeyValue(key="gen_ai.request.model", value=_sv("minimax-M4")),
            common_pb2.KeyValue(
                key="gen_ai.usage.input_tokens", value=common_pb2.AnyValue(int_value=120)
            ),
            common_pb2.KeyValue(
                key="gen_ai.usage.output_tokens", value=common_pb2.AnyValue(int_value=45)
            ),
            common_pb2.KeyValue(
                key="operation.cost", value=common_pb2.AnyValue(double_value=0.0125)
            ),
        ],
    )
    result = await receiver._handle_batch(_multi_span_request([plain, gen_ai]))
    assert result["inserted"] == 2

    stored = _stored(
        receiver,
        "SELECT span_name, gen_ai_provider_name, gen_ai_request_model, "
        "gen_ai_usage_input_tokens, gen_ai_usage_output_tokens, "
        "gen_ai_usage_cost, has_gen_ai_attrs FROM spans_substrate ORDER BY span_id",
    )
    assert stored[0] == ("chat openai", None, None, None, None, None, False)
    assert stored[1][0] == "chat minimax-M4"
    assert stored[1][1] == "minimax"
    assert stored[1][2] == "minimax-M4"
    assert stored[1][3] == 120
    assert stored[1][4] == 45
    assert float(stored[1][5]) == pytest.approx(0.0125)
    assert stored[1][6] is True

    hits = await SpanQuery(receiver._hot_store).search(has_gen_ai_attrs=True, limit=10)
    assert [h.span_name for h in hits] == ["chat minimax-M4"]
    assert hits[0].gen_ai_request_model == "minimax-M4"


async def test_stringly_typed_gen_ai_values_do_not_fail_the_chunk_insert(
    receiver: OTLPReceiver,
) -> None:
    """A bad gen_ai value must not drop every span in the chunk.

    The substrate writes a chunk as ONE multi-row INSERT, so a string token
    counter or cost fails the whole chunk as ``rows_insert_failed``. Token
    counters are coerced through ``_as_int`` (garbage becomes NULL); cost
    goes through ``_as_cost`` (an invalid string is ignored, per
    REQ-SPLITRAIL-002) rather than failing the batch.
    """
    bad = _span_message(
        b"\x20" * 8,
        "chat minimax-M4",
        [
            common_pb2.KeyValue(key="gen_ai.usage.input_tokens", value=_sv("120")),
            common_pb2.KeyValue(key="gen_ai.usage.output_tokens", value=_sv("not-a-number")),
            common_pb2.KeyValue(key="gen_ai.usage.cost", value=_sv("0.0125")),
        ],
    )
    good = _span_message(
        b"\x21" * 8,
        "chat minimax-M4",
        [common_pb2.KeyValue(key="gen_ai.request.model", value=_sv("minimax-M4"))],
    )
    result = await receiver._handle_batch(_multi_span_request([bad, good]))
    assert result["inserted"] == 2
    rows = _stored(
        receiver,
        "SELECT gen_ai_usage_input_tokens, gen_ai_usage_output_tokens, "
        "gen_ai_usage_cost, gen_ai_request_model FROM spans_substrate ORDER BY span_id",
    )
    assert rows[0] == (120, None, None, None)
    assert rows[1] == (None, None, None, "minimax-M4")


async def test_an_open_span_stores_null_duration_instead_of_a_negative_one(
    receiver: OTLPReceiver,
) -> None:
    """An unfinished span arrives with ``end_time_unix_nano == 0``.

    ``(end - start)`` would be about -1.7e12 ms and poison every duration
    and latency aggregate; unknown duration is NULL, not a fabricated number.
    An explicit ``duration_ms`` attribute still wins.
    """
    await receiver._handle_batch(_request(end=0))
    await receiver._handle_batch(
        _request(
            span_id=b"\x04" * 8,
            end=0,
            span_attrs=[common_pb2.KeyValue(key="duration_ms", value=_sv("42.5"))],
        )
    )
    rows = _stored(
        receiver,
        "SELECT latency_ms, duration_ms FROM spans_substrate ORDER BY span_id",
    )
    assert rows[0] == (None, None)
    assert rows[1][0] == pytest.approx(42.5)
    assert rows[1][1] is None


async def test_the_http_traces_route_reports_a_store_write_failure(
    receiver: OTLPReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP producers must be told a lost batch, as gRPC producers are.

    The route used to discard ``_handle_http``'s result and return an empty
    ``ExportTraceServiceResponse`` with a clean 200, so an HTTP producer saw
    success while the receiver threw the span away.
    """
    from starlette.testclient import TestClient

    async def _boom(_rows: list[dict[str, Any]]) -> tuple[int, int]:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(receiver._hot_store, "insert_spans_substrate", _boom)
    client = TestClient(receiver._build_http_app())
    response = client.post(
        "/v1/traces",
        content=_request().SerializeToString(),
        headers={"content-type": "application/x-protobuf"},
    )
    assert response.status_code == 200
    payload = trace_service_pb2.ExportTraceServiceResponse()
    payload.ParseFromString(response.content)
    assert "spans substrate write failed" in payload.partial_success.error_message
    assert "database is locked" not in payload.partial_success.error_message


async def test_the_span_query_actually_finds_a_receiver_row(
    receiver: OTLPReceiver,
) -> None:
    """End-to-end: ingest then read, through the real SpanQuery.

    Every other test in this file asserts on SQL written here. This one goes
    through the class the fitness analyzer will actually call, so a column
    the receiver forgets to populate shows up as a failing read rather than as
    a quietly empty dashboard.
    """
    from akosha.storage.span_query import SpanQuery

    request = _request(
        span_attrs=[
            common_pb2.KeyValue(key="task_class", value=_sv("mcp_tool_call")),
            common_pb2.KeyValue(key="selector", value=_sv("pool_route_execute")),
            common_pb2.KeyValue(key="outcome", value=_sv("success")),
        ]
    )
    await receiver._handle_batch(request)

    summary = await SpanQuery(receiver._hot_store).summary(
        selector="pool_route_execute",
        task_class="mcp_tool_call",
        cutoff_unix_nano=0,
        scored_outcomes_only=False,
    )
    assert summary.span_count == 1
    assert summary.failure_count == 0
    assert summary.latency_p99_ms == pytest.approx(5.0)


async def test_received_at_comes_from_the_receiver_clock(
    receiver: OTLPReceiver,
) -> None:
    """§15's cardinal rule, pinned.

    Retention sweeps on ``received_at_unix_nano``. Deriving it from the
    producer's ``start_time_unix_nano`` makes two populations collapse: a
    producer with a fast clock has its spans deleted before anything ever
    reads them, and a producer with a slow clock has its spans outlive
    retention by exactly the skew. Both look like a retention bug and neither
    is. A batch replayed from a queue hours late is the same failure without
    any clock skew at all.
    """
    # A producer claiming to have started this span in 1970.
    await receiver._handle_batch(_request(start=0))
    got = _stored(receiver, "SELECT received_at_unix_nano FROM spans_substrate")[0][0]
    assert got > 1_600_000_000_000_000_000, "received_at must be a real wall-clock now()"


async def test_received_at_is_set_on_every_row(receiver: OTLPReceiver) -> None:
    """``NOT NULL`` with no server-side default — the receiver must supply it.

    Nothing in the OTLP wire format carries this value, so a mapping that
    omits it produces a row that the table rejects, and the rejection surfaces
    as a ConstraintException on the hot path rather than as a clear signal.
    """
    await receiver._handle_batch(_request())
    nulls = _stored(
        receiver, "SELECT count(*) FROM spans_substrate WHERE received_at_unix_nano IS NULL"
    )
    assert nulls[0][0] == 0


async def test_counters_accumulate_across_batches(receiver: OTLPReceiver) -> None:
    """All three counters, one batch each: fresh, replay, malformed.

    Sharing a receiver across batches is the normal case — batch processors
    flush on an interval and a flush can overlap a redelivery — so the three
    outcomes have to be distinguishable in one place rather than only in
    isolation.
    """
    await receiver._handle_batch(_request())
    await receiver._handle_batch(_request())  # same identity -> dedup
    await receiver._handle_batch(
        _request(service_name=None, span_id=b"\x09" * 8)
    )  # no service.name -> reject
    assert receiver.rows_inserted_total == 1
    assert receiver.rows_deduped_total == 1
    assert receiver.rows_rejected_total == 1


# ── DLQ ──────────────────────────────────────────────────────────────────


async def test_missing_service_identity_is_never_sentinel_filled(
    receiver: OTLPReceiver,
) -> None:
    """No ``"unknown"`` default for the REQUIRED_FIELDS at the mapping layer.

    A sentinel would make ``pre_validate`` unreachable: the mapping satisfies
    every required field on every row, so nothing is ever rejected and the DLQ
    stays permanently empty — while misconfigured producers write rows that no
    read-path filter can match. The absence has to survive into validation for
    an operator to have any chance of seeing it.
    """
    await receiver._handle_batch(_request(service_name=None))
    stored = _stored(receiver, "SELECT service_name FROM spans_substrate")
    assert stored == []
    quarantined = _stored(receiver, "SELECT field FROM _dlq_rows")
    assert quarantined == [("service_name",)]


async def test_a_span_with_no_name_is_rejected(receiver: OTLPReceiver) -> None:
    """``span_name`` is NOT NULL in the substrate and required at ingest.

    proto3 gives an unset string ``""``, which ``pre_validate`` treats as
    absent — so a nameless span is quarantined rather than stored under a
    sentinel that no downstream query would ever match.
    """
    result = await receiver._handle_batch(_request(span_name=""))
    assert result["rejected"] == 1
    assert _stored(receiver, "SELECT field FROM _dlq_rows") == [("span_name",)]


async def test_a_rejected_span_is_quarantined_not_inserted(
    receiver: OTLPReceiver,
) -> None:
    """Missing ``service.namespace`` must not become an "unknown" span.

    v4 added ``service_namespace`` to REQUIRED_FIELDS precisely because a
    defaulted namespace makes the substrate's tenancy story a fiction. A row
    that cannot satisfy it belongs in the DLQ where an operator can see it.
    """
    result = await receiver._handle_batch(_request(service_namespace=None))
    assert result["rejected"] == 1
    assert _stored(receiver, "SELECT 1 FROM spans_substrate") == []
    quarantined = _stored(receiver, "SELECT reason, field, span_id FROM _dlq_rows")
    assert len(quarantined) == 1
    assert (quarantined[0][0], quarantined[0][1]) == ("not_null", "service_namespace")
    assert quarantined[0][2] == "02" * 8


def _mixed_request() -> Any:
    """One request carrying a good resource and a namespace-less one.

    The two spans live in SEPARATE ``ResourceSpans`` because service identity
    is a resource attribute — appending a span to the same ResourceSpans
    would inherit its attributes, which is the bug this module pins rather
    than the behaviour under test here.
    """
    return trace_service_pb2.ExportTraceServiceRequest(
        resource_spans=[
            _resource_spans("mahavishnu", "bodai", span_id=b"\x03" * 8),
            _resource_spans(None, None, span_id=b"\x04" * 8),
        ]
    )


def _resource_spans(
    service_name: str | None,
    service_namespace: str | None,
    *,
    span_id: bytes,
) -> Any:
    attrs: list[Any] = []
    if service_name is not None:
        attrs.append(common_pb2.KeyValue(key="service.name", value=_sv(service_name)))
    if service_namespace is not None:
        attrs.append(common_pb2.KeyValue(key="service.namespace", value=_sv(service_namespace)))
    return trace_pb2.ResourceSpans(
        resource=resource_pb2.Resource(attributes=attrs),
        scope_spans=[
            trace_pb2.ScopeSpans(
                spans=[
                    trace_pb2.Span(
                        trace_id=b"\x03" * 16,
                        span_id=span_id,
                        name="mixed-span",
                        start_time_unix_nano=1_000_000_000,
                        end_time_unix_nano=2_000_000_000,
                    )
                ]
            )
        ],
    )


async def test_good_rows_land_even_when_a_bad_one_is_present(
    receiver: OTLPReceiver,
) -> None:
    """Validation is per row, not per batch.

    Rejecting the whole batch because one span in it was malformed would let a
    single bad producer stall every other producer's telemetry — and OTLP
    batches routinely mix services, since each producer flushes on its own
    schedule into a shared receiver.
    """
    result = await receiver._handle_batch(_mixed_request())
    assert (result["inserted"], result["rejected"]) == (1, 1)
    assert len(_stored(receiver, "SELECT 1 FROM spans_substrate")) == 1
    assert len(_stored(receiver, "SELECT 1 FROM _dlq_rows")) == 1


async def test_a_dlq_failure_does_not_abort_the_batch(
    receiver: OTLPReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§15's headline DLQ rule, and the reason the write is wrapped.

    A disk-full or locked substrate would otherwise turn a quarantine write
    into a batch-wide exception, and every good span in that batch would be
    lost to a failure that only concerned the rows that were already being
    thrown away.
    """

    async def _boom(_rows: list[dict[str, Any]]) -> int:
        raise RuntimeError("disk full")

    monkeypatch.setattr(receiver._hot_store, "insert_dlq_rows", _boom)

    result = await receiver._handle_batch(_mixed_request())
    assert result["inserted"] == 1
    assert result["rejected"] == 1
    assert len(_stored(receiver, "SELECT 1 FROM spans_substrate")) == 1
    assert receiver.dlq_insert_failed_total == 1


async def test_a_dlq_failure_still_advances_the_rejected_counter(
    receiver: OTLPReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rejection happened whether or not it was recorded.

    Without this the operator sees a DLQ failure counter climbing and a
    rejected counter frozen at zero, which reads as "the DLQ is broken but
    nothing is being rejected" — the opposite of the truth.
    """

    async def _boom(_rows: list[dict[str, Any]]) -> int:
        raise RuntimeError("disk full")

    monkeypatch.setattr(receiver._hot_store, "insert_dlq_rows", _boom)
    await receiver._handle_batch(_request(service_name=None))
    assert receiver.rows_rejected_total == 1
    assert receiver.dlq_insert_failed_total == 1


async def test_a_substrate_write_failure_does_not_escape_the_batch(
    receiver: OTLPReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store write is wrapped for the same reason the DLQ write is.

    A locked or full substrate would otherwise turn the store write into a
    batch-wide exception. The exception escapes the servicer, gRPC answers
    UNKNOWN, and the producer drops the WHOLE batch -- every span in it,
    not just the ones that failed. The rows are lost either way; what
    wrapping changes is whether the loss takes the producer's retry budget
    with it.
    """

    async def _boom(_rows: list[dict[str, Any]]) -> tuple[int, int]:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(receiver._hot_store, "insert_spans_substrate", _boom)

    result = await receiver._handle_batch(_request())
    assert result["inserted"] == 0
    assert result["error_message"], "the producer must be told the rows were lost"
    assert receiver.rows_insert_failed_total == 1


async def test_a_failed_store_write_still_quarantines_the_bad_rows(
    receiver: OTLPReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The quarantine write is DOWNSTREAM of the store write.

    One failure must not skip the other. If the store write raised out of
    the batch, the DLQ write below it never ran, and the evidence for why
    the good rows were rejected was lost alongside them.
    """

    async def _boom(_rows: list[dict[str, Any]]) -> tuple[int, int]:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(receiver._hot_store, "insert_spans_substrate", _boom)

    result = await receiver._handle_batch(_mixed_request())
    assert result["rejected"] == 1
    assert result["error_message"]
    assert len(_stored(receiver, "SELECT 1 FROM _dlq_rows")) == 1


async def test_the_trace_servicer_reports_a_store_write_failure(
    receiver: OTLPReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost batch must not reach the producer as a clean export.

    ``rejected_spans`` deliberately stays at the VALIDATION rejections: the
    two failure modes have different remedies, and conflating them would
    stop the counter meaning "this field failed to validate". The store
    write failure rides in ``error_message`` instead -- an empty message
    beside a successful export says "nothing to report" while the receiver
    is in fact throwing the data away.
    """

    async def _boom(_rows: list[dict[str, Any]]) -> tuple[int, int]:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(receiver._hot_store, "insert_spans_substrate", _boom)

    response = await _TraceServiceServicer(receiver).Export(_request(), None)
    assert response.partial_success.rejected_spans == 0
    assert "spans substrate write failed" in response.partial_success.error_message
    assert "database is locked" not in response.partial_success.error_message


async def test_a_clean_export_still_reports_an_empty_error_message(
    receiver: OTLPReceiver,
) -> None:
    """The new error_message must not leak into the normal path.

    A producer that reads a non-empty error_message logs it. If every
    successful export carried one, the signal that actually matters -- the
    substrate outage -- would be buried in routine noise.
    """
    response = await _TraceServiceServicer(receiver).Export(_request(), None)
    assert response.partial_success.rejected_spans == 0
    assert response.partial_success.error_message == ""


async def test_an_empty_export_is_a_noop(receiver: OTLPReceiver) -> None:
    empty = trace_service_pb2.ExportTraceServiceRequest()
    assert await receiver._handle_batch(empty) == {
        "inserted": 0,
        "deduped": 0,
        "rejected": 0,
        "error_message": "",
    }


# ── fail-loud boot ───────────────────────────────────────────────────────


async def test_start_raises_when_the_substrate_is_missing(
    store: HotStore, receiver: OTLPReceiver
) -> None:
    """A receiver that binds against an absent table looks perfectly healthy.

    It accepts connections, returns 200s, and stores nothing. The only symptom
    is a read path that quietly returns empty forever — which is precisely the
    failure this substrate exists to make impossible. So the absence is a hard
    boot failure, not a warning.
    """
    from oneiric.core.lifecycle import LifecycleError

    store.conn.execute("DROP TABLE spans_substrate")
    with pytest.raises(LifecycleError, match="spans_substrate_missing"):
        await receiver.start()


async def test_start_does_not_bind_when_the_substrate_is_missing(
    store: HotStore, receiver: OTLPReceiver
) -> None:
    """The assertion has to precede the bind, not follow it.

    Asserting after binding would leave listeners open on a port that will
    never receive a span, and the next start attempt would then fail with a
    port-in-use error that hides the real cause.
    """
    store.conn.execute("DROP TABLE spans_substrate")
    with suppress(Exception):
        await receiver.start()
    assert receiver._grpc_server is None


async def test_stop_is_safe_before_start(store: HotStore) -> None:
    """Lifespan teardown runs even when start() failed partway."""
    receiver = OTLPReceiver(store, grpc_port=0, http_port=0)
    await receiver.stop()


async def test_row_validation_error_is_hashable() -> None:
    """Used as a metric-label dedup key in PR-A4; frozen dataclass gives it that."""
    error = RowValidationError(field="service_name", reason="not_null")
    assert {error} == {RowValidationError(field="service_name", reason="not_null")}


# ── OTLP/HTTP JSON & Splitrail (# req: REQ-SPLITRAIL-001, REQ-SPLITRAIL-002) ──

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "otlp"


def _fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _undecodable_count() -> float:
    return otlp_metrics.http_body_undecodable_total._value.get()


async def test_splitrail_json_trace_payload_ingests_with_hex_ids_intact(
    receiver: OTLPReceiver,
) -> None:
    """# req: REQ-SPLITRAIL-004

    The fixture is shaped from a real ``splitrail otel export --dry-run``
    payload: hex trace/span IDs, string int64s, and no service.namespace on
    the resource. Every span lands, IDs round-trip to 16/8 bytes, and the
    missing namespace is defaulted to the allowlisted ``cli-tools``.
    """
    payload = _fixture_bytes("splitrail_trace.json")
    source = json.loads(payload)
    expected_trace = source["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["traceId"]
    result = await receiver._handle_http(payload, "application/json")
    assert result == {"inserted": 3, "deduped": 0, "rejected": 0, "error_message": ""}
    assert receiver.rows_rejected_total == 0
    assert receiver._resource_validator.drift_events_total == 0
    rows = _stored(
        receiver,
        "SELECT trace_id, span_id, parent_span_id, service_name, service_namespace "
        "FROM spans_substrate",
    )
    assert len(rows) == 3
    for trace_id, span_id, parent_span_id, service_name, service_namespace in rows:
        assert trace_id == expected_trace
        assert len(bytes.fromhex(trace_id)) == 16
        assert len(bytes.fromhex(span_id)) == 8
        assert parent_span_id is None or len(bytes.fromhex(parent_span_id)) == 8
        assert service_name == "splitrail"
        assert service_namespace == "cli-tools"
    ordered = _stored(
        receiver,
        "SELECT span_name, gen_ai_usage_cost, gen_ai_usage_input_tokens, "
        "gen_ai_request_model, has_gen_ai_attrs FROM spans_substrate "
        "ORDER BY start_time_unix_nano",
    )
    assert ordered[0][0] == "invoke_agent Claude Code"
    assert float(ordered[0][1]) == pytest.approx(0.012345)
    assert ordered[0][4] is True
    assert ordered[1][0] == "chat MiniMax-M3.1-Flash"
    assert float(ordered[1][1]) == pytest.approx(0.0105)
    assert ordered[1][2] == 1000
    assert ordered[1][3] == "MiniMax-M3.1-Flash"
    assert ordered[1][4] is True
    assert ordered[2][0] == "chat MiniMax-M3"
    assert ordered[2][1] is None
    assert ordered[2][4] is True
    leaf_chat = _stored(
        receiver,
        "SELECT count(*) FROM spans_substrate "
        "WHERE json_extract_string(attributes, '$.\"gen_ai.operation.name\"') = 'chat'",
    )
    assert leaf_chat == [(2,)]


async def test_otlp_json_content_type_with_charset_is_accepted(
    receiver: OTLPReceiver,
) -> None:
    result = await receiver._handle_http(
        _fixture_bytes("splitrail_trace.json"), "application/json; charset=utf-8"
    )
    assert result["inserted"] == 3


async def test_unknown_content_type_still_decodes_protobuf(receiver: OTLPReceiver) -> None:
    result = await receiver._handle_http(_request().SerializeToString(), "application/octet-stream")
    assert result["inserted"] == 1


async def test_malformed_json_body_counts_as_undecodable(receiver: OTLPReceiver) -> None:
    before = _undecodable_count()
    result = await receiver._handle_http(b"{not json", "application/json")
    assert result["inserted"] == result["deduped"] == result["rejected"] == 0
    assert "undecodable request body" in result["error_message"]
    assert _undecodable_count() == before + 1
    assert _stored(receiver, "SELECT count(*) FROM spans_substrate") == [(0,)]


@pytest.mark.parametrize(
    "payload",
    [
        _fixture_bytes("splitrail_malformed_hex.json"),
        _fixture_bytes("splitrail_trace.json").replace(
            b"0123456789abcdef0123456789abcdef", b"0123"
        ),
    ],
    ids=["non-hex", "wrong-length"],
)
async def test_malformed_hex_ids_drop_bad_spans_not_the_whole_body(
    receiver: OTLPReceiver, payload: bytes
) -> None:
    before = _undecodable_count()
    result = await receiver._handle_http(payload, "application/json")
    assert result["inserted"] == 0
    assert result["rejected"] >= 1
    assert "malformed trace/span ID" in result["error_message"]
    assert _undecodable_count() == before
    assert _stored(receiver, "SELECT count(*) FROM spans_substrate") == [(0,)]


async def test_malformed_span_id_drops_only_that_span(receiver: OTLPReceiver) -> None:
    payload = json.loads(_fixture_bytes("splitrail_trace.json"))
    payload["resourceSpans"][0]["scopeSpans"][0]["spans"][2]["traceId"] = (
        "zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"
    )
    before = _undecodable_count()
    received_before = otlp_metrics.spans_received_total._value.get()
    rejected_before = otlp_metrics.spans_rejected_total.labels(field="span")._value.get()
    result = await receiver._handle_http(json.dumps(payload).encode(), "application/json")
    assert result == {
        "inserted": 2,
        "deduped": 0,
        "rejected": 1,
        "error_message": "1 span(s) dropped: malformed trace/span ID",
    }
    assert _undecodable_count() == before
    # Pre-parse dropped spans count as received (rejected <= received) and
    # are written to the DLQ, not merely counted.
    assert otlp_metrics.spans_received_total._value.get() - received_before == 3
    assert (
        otlp_metrics.spans_rejected_total.labels(field="span")._value.get() - rejected_before == 1
    )
    assert _stored(receiver, "SELECT reason, field, trace_id, span_id FROM _dlq_rows") == [
        (
            "malformed_id",
            "span",
            "zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz",
            "3333333333333333",
        )
    ]
    span_ids = {row[0] for row in _stored(receiver, "SELECT span_id FROM spans_substrate")}
    assert span_ids == {"1111111111111111", "2222222222222222"}


@pytest.mark.parametrize(
    "bad_value",
    [
        "0123",
        "0123456789abcdef  0123456789abcd",
        "zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz",
    ],
    ids=["short", "whitespace", "non-hex"],
)
def test_hex_id_validation_rejects_malformed_values(bad_value: str) -> None:
    assert len(bad_value) in (4, 32)
    with pytest.raises(ValueError, match="traceId"):
        _hex_id_to_base64("traceId", bad_value, 32)


async def test_snake_case_id_fields_are_converted(receiver: OTLPReceiver) -> None:
    payload = json.loads(_fixture_bytes("splitrail_trace.json"))
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    for span in spans:
        for old, new in (
            ("traceId", "trace_id"),
            ("spanId", "span_id"),
            ("parentSpanId", "parent_span_id"),
        ):
            if old in span:
                span[new] = span.pop(old)
    result = await receiver._handle_http(json.dumps(payload).encode(), "application/json")
    assert result["inserted"] == 3
    rows = _stored(
        receiver,
        "SELECT trace_id, span_id, parent_span_id FROM spans_substrate "
        "WHERE span_id = '1111111111111111'",
    )
    assert rows == [("0123456789abcdef0123456789abcdef", "1111111111111111", None)]


async def test_unknown_json_fields_are_not_silently_ignored(receiver: OTLPReceiver) -> None:
    before = _undecodable_count()
    result = await receiver._handle_http(b'{"unknownField": 1}', "application/json")
    assert result["inserted"] == result["deduped"] == result["rejected"] == 0
    assert "undecodable request body" in result["error_message"]
    assert _undecodable_count() == before + 1
    assert _stored(receiver, "SELECT count(*) FROM spans_substrate") == [(0,)]


async def test_wrong_signal_json_payload_is_undecodable_on_traces(
    receiver: OTLPReceiver,
) -> None:
    before = _undecodable_count()
    result = await receiver._handle_http(
        _fixture_bytes("splitrail_metrics.json"), "application/json"
    )
    assert result["inserted"] == result["deduped"] == result["rejected"] == 0
    assert "undecodable request body" in result["error_message"]
    assert _undecodable_count() == before + 1


async def test_splitrail_namespace_default_applies_on_protobuf_path(
    receiver: OTLPReceiver,
) -> None:
    request = _request(service_name="splitrail", service_namespace=None)
    result = await receiver._handle_batch(request)
    assert result["inserted"] == 1
    assert result["rejected"] == 0
    assert receiver._resource_validator.drift_events_total == 0
    assert _stored(receiver, "SELECT service_name, service_namespace FROM spans_substrate") == [
        ("splitrail", "cli-tools")
    ]


async def test_splitrail_namespace_default_cannot_bypass_the_validator_allowlist(
    store: HotStore,
) -> None:
    """A receiver whose allowlist excludes cli-tools must quarantine the span."""
    validator = ResourceAttributeValidator(allowed_namespaces=frozenset({"bodai"}))
    receiver = OTLPReceiver(store, grpc_port=0, http_port=0, resource_validator=validator)
    request = _request(service_name="splitrail", service_namespace=None)
    result = await receiver._handle_batch(request)
    assert result["inserted"] == 0
    assert result["rejected"] == 1
    assert _stored(receiver, "SELECT count(*) FROM spans_substrate") == [(0,)]
    quarantined = _stored(receiver, "SELECT reason, field FROM _dlq_rows")
    assert quarantined == [("not_null", "service_namespace")]


def test_metric_exemplar_hex_ids_round_trip_to_bytes() -> None:
    from opentelemetry.proto.collector.metrics.v1 import metrics_service_pb2

    request = metrics_service_pb2.ExportMetricsServiceRequest()
    payload = json.loads(_fixture_bytes("splitrail_metrics_exemplar.json"))
    _translate_otlp_json(request, payload, signal="metrics")
    data_point = request.resource_metrics[0].scope_metrics[0].metrics[0].histogram.data_points[0]
    exemplar = data_point.exemplars[0]
    assert len(exemplar.trace_id) == 16
    assert exemplar.trace_id.hex() == "0123456789abcdef0123456789abcdef"
    assert len(exemplar.span_id) == 8
    assert exemplar.span_id.hex() == "2222222222222222"
    resource_attrs = {
        attr.key: attr.value.string_value
        for attr in request.resource_metrics[0].resource.attributes
    }
    assert "service.namespace" not in resource_attrs


async def test_splitrail_cost_attribute_maps_to_gen_ai_usage_cost(
    receiver: OTLPReceiver,
) -> None:
    """# req: REQ-SPLITRAIL-002

    Splitrail emits ``splitrail.cost.usd`` (``gen_ai.usage.cost`` is absent).
    A span whose only gen_ai meaning is the cost still lands flagged.
    """
    request = _request(
        span_attrs=[
            common_pb2.KeyValue(
                key="splitrail.cost.usd",
                value=common_pb2.AnyValue(double_value=0.42),
            ),
        ]
    )
    await receiver._handle_batch(request)
    row = _stored(receiver, "SELECT gen_ai_usage_cost, has_gen_ai_attrs FROM spans_substrate")[0]
    assert float(row[0]) == pytest.approx(0.42)
    assert row[1] is True


async def test_gen_ai_usage_cost_wins_over_splitrail_cost(receiver: OTLPReceiver) -> None:
    request = _request(
        span_attrs=[
            common_pb2.KeyValue(
                key="gen_ai.usage.cost",
                value=common_pb2.AnyValue(double_value=0.9),
            ),
            common_pb2.KeyValue(
                key="splitrail.cost.usd",
                value=common_pb2.AnyValue(double_value=0.2),
            ),
        ]
    )
    await receiver._handle_batch(request)
    cost = _stored(receiver, "SELECT gen_ai_usage_cost FROM spans_substrate")[0][0]
    assert float(cost) == pytest.approx(0.9)


async def test_splitrail_cost_used_when_gen_ai_cost_is_invalid(
    receiver: OTLPReceiver,
) -> None:
    request = _request(
        span_attrs=[
            common_pb2.KeyValue(
                key="gen_ai.usage.cost",
                value=common_pb2.AnyValue(string_value="not-a-number"),
            ),
            common_pb2.KeyValue(
                key="splitrail.cost.usd",
                value=common_pb2.AnyValue(double_value=0.25),
            ),
        ]
    )
    await receiver._handle_batch(request)
    cost = _stored(receiver, "SELECT gen_ai_usage_cost FROM spans_substrate")[0][0]
    assert float(cost) == pytest.approx(0.25)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0.0, 0.0),
        (0.42, 0.42),
        (3, 3.0),
        (float("nan"), None),
        (float("inf"), None),
        (-0.01, None),
        ("0.42", None),
        (True, None),
        (None, None),
    ],
)
def test_as_cost_validates_finite_non_negative_numbers(value: Any, expected: float | None) -> None:
    assert _as_cost(value) == expected


@pytest.mark.parametrize(
    "bad_value",
    [
        common_pb2.AnyValue(double_value=-0.01),
        common_pb2.AnyValue(string_value="0.42"),
    ],
    ids=["negative", "string"],
)
async def test_invalid_cost_values_are_ignored(
    receiver: OTLPReceiver, bad_value: common_pb2.AnyValue
) -> None:
    request = _request(
        span_attrs=[
            common_pb2.KeyValue(key="splitrail.cost.usd", value=bad_value),
        ]
    )
    await receiver._handle_batch(request)
    row = _stored(receiver, "SELECT gen_ai_usage_cost, has_gen_ai_attrs FROM spans_substrate")[0]
    assert row == (None, False)


async def test_json_routes_return_application_json_responses(
    receiver: OTLPReceiver,
) -> None:
    app = receiver._build_http_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        traces = await client.post(
            "/v1/traces",
            content=_fixture_bytes("splitrail_trace.json"),
            headers={"content-type": "application/json"},
        )
        metrics = await client.post(
            "/v1/metrics",
            content=_fixture_bytes("splitrail_metrics.json"),
            headers={"content-type": "application/json"},
        )
        proto = await client.post(
            "/v1/traces",
            content=_request().SerializeToString(),
            headers={"content-type": "application/x-protobuf"},
        )
    assert traces.status_code == 200
    assert traces.headers["content-type"].startswith("application/json")
    assert traces.json() == {}
    assert metrics.status_code == 200
    assert metrics.headers["content-type"].startswith("application/json")
    assert metrics.json() == {}
    assert proto.status_code == 200
    assert proto.headers["content-type"].startswith("application/x-protobuf")


async def test_http_routes_return_413_above_the_body_cap(
    receiver: OTLPReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(receiver_mod, "MAX_HTTP_BODY_BYTES", 16)
    app = receiver._build_http_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for route in ("/v1/traces", "/v1/metrics"):
            response = await client.post(
                route,
                content=_fixture_bytes("splitrail_trace.json"),
                headers={"content-type": "application/json"},
            )
            assert response.status_code == 413
    assert _stored(receiver, "SELECT count(*) FROM spans_substrate") == [(0,)]


class _ChunkedRequest:
    """A minimal Starlette-like request exposing only headers and ``stream()``."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.headers: dict[str, str] = {}
        self._chunks = chunks
        self.consumed = 0

    async def stream(self):
        for chunk in self._chunks:
            self.consumed += 1
            yield chunk


async def test_chunked_body_aborts_at_the_cap_without_buffering_the_rest(
    receiver: OTLPReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(receiver_mod, "MAX_HTTP_BODY_BYTES", 10)
    too_big = _ChunkedRequest([b"123456", b"abcdef", b"x"])
    assert await receiver._read_capped_body(too_big) is None
    assert too_big.consumed == 2
    within_cap = _ChunkedRequest([b"abc", b"def"])
    assert await receiver._read_capped_body(within_cap) == b"abcdef"


async def test_json_trace_route_reports_partial_success_for_a_dropped_span(
    receiver: OTLPReceiver,
) -> None:
    payload = json.loads(_fixture_bytes("splitrail_trace.json"))
    payload["resourceSpans"][0]["scopeSpans"][0]["spans"][2]["traceId"] = (
        "zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"
    )
    app = receiver._build_http_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/v1/traces",
            content=json.dumps(payload).encode(),
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 200
    partial = response.json()["partialSuccess"]
    assert partial["rejectedSpans"] == "1"
    assert "malformed trace/span ID" in partial["errorMessage"]


async def test_http_traces_json_batch_over_cap_reports_rejected_in_partial_success(
    receiver: OTLPReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(receiver, "MAX_BATCH_SIZE", 2)
    app = receiver._build_http_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/v1/traces",
            content=_fixture_bytes("splitrail_trace.json"),
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 200
    partial = response.json()["partialSuccess"]
    assert partial["rejectedSpans"] == "3"
    assert "MAX_BATCH_SIZE=2" in partial["errorMessage"]


async def test_http_json_route_surfaces_a_decode_error_in_partial_success(
    receiver: OTLPReceiver,
) -> None:
    before = _undecodable_count()
    app = receiver._build_http_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/v1/traces",
            content=b'{"unknownField": 1}',
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 200
    message = response.json()["partialSuccess"]["errorMessage"]
    assert "undecodable request body" in message
    assert _undecodable_count() == before + 1


async def test_recursion_error_from_deeply_nested_json_counts_as_undecodable(
    receiver: OTLPReceiver,
) -> None:
    before = _undecodable_count()
    nested = b"{" + b'"resourceSpans":' + b"[" * 1500 + b"]" * 1500 + b"}"
    result = await receiver._handle_http(nested, "application/json")
    assert result["inserted"] == result["deduped"] == result["rejected"] == 0
    assert "undecodable request body" in result["error_message"]
    assert _undecodable_count() == before + 1


async def test_decoded_batch_over_max_batch_size_is_rejected(
    receiver: OTLPReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An over-cap export reports its decoded count as rejected, not zero.

    The body decoded fine; throwing it away while answering ``rejected=0`` and
    booking it undecodable is the silent-loss shape this path exists to
    prevent.
    """
    monkeypatch.setattr(receiver, "MAX_BATCH_SIZE", 2)
    before = _undecodable_count()
    received_before = otlp_metrics.spans_received_total._value.get()
    rejected_before = otlp_metrics.spans_rejected_total.labels(field="batch_size")._value.get()
    result = await receiver._handle_http(_fixture_bytes("splitrail_trace.json"), "application/json")
    assert result["inserted"] == result["deduped"] == 0
    assert result["rejected"] == 3
    assert "MAX_BATCH_SIZE=2" in result["error_message"]
    assert _undecodable_count() == before
    assert otlp_metrics.spans_received_total._value.get() - received_before == 3
    assert (
        otlp_metrics.spans_rejected_total.labels(field="batch_size")._value.get() - rejected_before
        == 3
    )
    assert _stored(receiver, "SELECT count(*) FROM spans_substrate") == [(0,)]


async def test_protobuf_batch_over_max_batch_size_is_rejected_with_decoded_count(
    receiver: OTLPReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The protobuf/gRPC transport enforces the same cap as JSON."""
    monkeypatch.setattr(receiver, "MAX_BATCH_SIZE", 1)
    request = _request()
    second = trace_pb2.Span(
        trace_id=b"\x03" * 16,
        span_id=b"\x04" * 8,
        name="second",
        start_time_unix_nano=2_000_000_000,
        end_time_unix_nano=2_005_000_000,
    )
    request.resource_spans[0].scope_spans[0].spans.append(second)
    result = await receiver._handle_batch(request)
    assert result["inserted"] == result["deduped"] == 0
    assert result["rejected"] == 2
    assert "MAX_BATCH_SIZE=1" in result["error_message"]
    assert _stored(receiver, "SELECT count(*) FROM spans_substrate") == [(0,)]


@pytest.mark.parametrize("exc_type", [TypeError, ValueError])
async def test_sanitizer_bug_propagates_instead_of_reporting_undecodable(
    receiver: OTLPReceiver, monkeypatch: pytest.MonkeyPatch, exc_type: type[Exception]
) -> None:
    """Only decode/ParseDict failures are undecodable; sanitizer bugs fail loud."""

    def _boom(payload: dict[str, Any], dropped_rows: list[dict[str, Any]]) -> int:
        raise exc_type("sanitizer bug")

    monkeypatch.setattr(receiver_mod, "_sanitize_spans", _boom)
    before = _undecodable_count()
    with pytest.raises(exc_type, match="sanitizer bug"):
        await receiver._handle_http(_fixture_bytes("splitrail_trace.json"), "application/json")
    assert _undecodable_count() == before


async def test_dropped_span_dlq_restores_nested_link_ids(receiver: OTLPReceiver) -> None:
    """A dropped span's already-converted link IDs reach the DLQ as hex."""
    payload = json.loads(_fixture_bytes("splitrail_trace.json"))
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    span = spans[2]
    span["traceId"] = "0123456789abcdef0123456789abcdef"
    span["links"] = [
        {
            "traceId": "ffffffffffffffffffffffffffffffff",
            "spanId": "zzzzzzzzzzzzzzzz",
        }
    ]
    result = await receiver._handle_http(json.dumps(payload).encode(), "application/json")
    assert result["inserted"] == 2
    assert result["rejected"] == 1
    rows = _stored(receiver, "SELECT row_json FROM _dlq_rows")
    row = json.loads(rows[0][0])
    assert row["traceId"] == "0123456789abcdef0123456789abcdef"
    assert row["links"][0]["traceId"] == "ffffffffffffffffffffffffffffffff"
    assert row["links"][0]["spanId"] == "zzzzzzzzzzzzzzzz"


async def test_json_body_above_the_json_cap_returns_413(
    receiver: OTLPReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(receiver_mod, "MAX_JSON_BODY_BYTES", 100)
    app = receiver._build_http_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/v1/traces",
            content=_fixture_bytes("splitrail_trace.json"),
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 413
    assert _stored(receiver, "SELECT count(*) FROM spans_substrate") == [(0,)]


async def test_legacy_instrumentation_library_spans_payload_is_surfaced(
    receiver: OTLPReceiver,
) -> None:
    """A deprecated-field payload must not land wrong-length IDs silently."""
    payload = {
        "resourceSpans": [
            {
                "instrumentationLibrarySpans": [
                    {
                        "spans": [
                            {
                                "traceId": "0123456789abcdef0123456789abcdef",
                                "spanId": "1111111111111111",
                                "name": "legacy",
                                "startTimeUnixNano": "1000000000",
                            }
                        ]
                    }
                ]
            }
        ]
    }
    result = await receiver._handle_http(json.dumps(payload).encode(), "application/json")
    assert result["inserted"] == 0
    assert "undecodable request body" in result["error_message"]


def test_post_parse_invalid_id_lengths_are_dropped() -> None:
    from opentelemetry.proto.collector.metrics.v1 import metrics_service_pb2
    from opentelemetry.proto.metrics.v1 import metrics_pb2

    trace_request = trace_service_pb2.ExportTraceServiceRequest(
        resource_spans=[
            trace_pb2.ResourceSpans(
                scope_spans=[
                    trace_pb2.ScopeSpans(
                        spans=[
                            trace_pb2.Span(trace_id=b"\x01" * 16, span_id=b"\x02" * 8, name="ok"),
                            trace_pb2.Span(trace_id=b"\x01" * 24, span_id=b"\x02" * 8, name="bad"),
                        ]
                    )
                ]
            )
        ]
    )
    rows, exemplars = _drop_invalid_proto_ids(trace_request)
    assert [row["name"] for row in rows] == ["bad"]
    assert rows[0]["trace_id"] == "01" * 24
    assert rows[0]["span_id"] == "02" * 8
    assert exemplars == 0
    spans = trace_request.resource_spans[0].scope_spans[0].spans
    assert [span.name for span in spans] == ["ok"]

    metric_request = metrics_service_pb2.ExportMetricsServiceRequest(
        resource_metrics=[
            metrics_pb2.ResourceMetrics(
                scope_metrics=[
                    metrics_pb2.ScopeMetrics(
                        metrics=[
                            metrics_pb2.Metric(
                                name="m",
                                histogram=metrics_pb2.Histogram(
                                    data_points=[
                                        metrics_pb2.HistogramDataPoint(
                                            exemplars=[
                                                metrics_pb2.Exemplar(
                                                    trace_id=b"\x01" * 24,
                                                    span_id=b"\x02" * 8,
                                                ),
                                                metrics_pb2.Exemplar(
                                                    trace_id=b"\x01" * 16,
                                                    span_id=b"\x02" * 8,
                                                ),
                                            ]
                                        )
                                    ]
                                ),
                            )
                        ]
                    )
                ]
            )
        ]
    )
    metric_rows, metric_exemplars = _drop_invalid_proto_ids(metric_request)
    assert metric_rows == []
    assert metric_exemplars == 1
    remaining = metric_request.resource_metrics[0].scope_metrics[0].metrics[0]
    assert len(remaining.histogram.data_points[0].exemplars) == 1


async def test_gzip_content_encoding_is_decoded_on_json_routes(
    receiver: OTLPReceiver,
) -> None:
    app = receiver._build_http_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        traces = await client.post(
            "/v1/traces",
            content=gzip.compress(_fixture_bytes("splitrail_trace.json")),
            headers={"content-type": "application/json", "content-encoding": "gzip"},
        )
        metrics = await client.post(
            "/v1/metrics",
            content=gzip.compress(_fixture_bytes("splitrail_metrics.json")),
            headers={"content-type": "application/json", "content-encoding": "gzip"},
        )
    assert traces.status_code == 200
    assert traces.json() == {}
    assert metrics.status_code == 200
    assert metrics.json() == {}
    assert _stored(receiver, "SELECT count(*) FROM spans_substrate") == [(3,)]
    assert _stored(receiver, "SELECT count(*) FROM metrics_substrate") == [(2,)]


async def test_gzip_body_exceeding_the_cap_returns_413(
    receiver: OTLPReceiver, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(receiver_mod, "MAX_HTTP_BODY_BYTES", 200)
    compressed = gzip.compress(b" " * 5000)
    assert len(compressed) < 200
    app = receiver._build_http_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/v1/traces",
            content=compressed,
            headers={"content-type": "application/json", "content-encoding": "gzip"},
        )
    assert response.status_code == 413


async def test_unsupported_content_encoding_surfaces_an_error(
    receiver: OTLPReceiver,
) -> None:
    before = _undecodable_count()
    app = receiver._build_http_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            "/v1/traces",
            content=_fixture_bytes("splitrail_trace.json"),
            headers={"content-type": "application/json", "content-encoding": "br"},
        )
    assert response.status_code == 200
    message = response.json()["partialSuccess"]["errorMessage"]
    assert "unsupported Content-Encoding" in message
    assert _undecodable_count() == before + 1


def test_normalize_row_columns_fast_path_and_union() -> None:
    homogeneous = [{"a": 1, "b": None}, {"b": 2, "a": 3}]
    assert _normalize_row_columns(homogeneous) is homogeneous
    heterogeneous = [{"a": 1}, {"a": 2, "b": 3}]
    assert _normalize_row_columns(heterogeneous) == [
        {"a": 1, "b": None},
        {"a": 2, "b": 3},
    ]
