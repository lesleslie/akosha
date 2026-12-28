# Repository Guidelines

This is the canonical instruction file for this repository, loaded by Pax and
other coding-agent hosts. Claude Code reads it through the `CLAUDE.md` pointer.

## Project Overview

This is **Akosha** (आकाश), a universal memory aggregation system for the Bodai ecosystem. It ingests, stores, analyzes, and provides cross-system intelligence from 100-10,000 Session-Buddy instances.

**Scale**: 10TB-1PB with 100M-1B vector embeddings
**Purpose**: Cross-system intelligence, trend analysis, distributed pattern recognition

## Project Structure & Module Organization

- `akosha/` contains the main package. The real sub-packages are:
  - `alerting/` — anomaly and composite alerting
  - `api/` — REST API surface
  - `cli/` — CLI command implementations (Typer)
  - `ingestion/` — pull-based ingestion pipeline
  - `mcp/` — FastMCP server, tool profiles, transport
  - `models/` — Pydantic / DTO models
  - `modes/` — lite / standard mode factories
  - `monitoring/` — metrics and health probes
  - `observability/` — OpenTelemetry setup, Prometheus exporters
  - `processing/` — embeddings, time-series analytics, knowledge graph
  - `query/` — query execution and ranking
  - `resilience/` — circuit breakers and retry policies
  - `scripts/` — operator / utility scripts
  - `shell/` — IPython admin shell
  - `storage/` — hot / warm / cold storage backends (cache config lives
    in `akosha/config.py::CacheConfig`, not in a `cache/` sub-package)
  - `websocket/` — realtime event broadcasting
- Keep tiered storage concerns separated: hot, warm, and cold path logic should stay in their respective modules instead of accumulating in shared utility files.
- Tests live in `tests/` and should mirror the package structure across unit, integration, and performance scenarios.
- Long-form architecture and operator guidance belong in `README.md`, `AGENTS.md`, and focused docs under `docs/` as features mature.

## Development Commands

### Installation & Setup

```bash
# Install all dependencies (development + production)
uv sync --group dev

# Configure environment variables for development
cp .env.example .env
# Edit .env to customize storage paths, Redis settings, and API ports as needed

# Run MCP server locally
python -m akosha.mcp

# Verify installation
python -c "from akosha.storage import HotStore; print('✅ Akosha ready')"
```

### Quick Start Development

```bash
# Complete development setup
uv sync --group dev && \
  pytest -m "not slow" && \
  python -m crackerjack run -f
```

### Code Quality & Linting

```bash
# Quality checks only (fast + comprehensive hooks)
python -m crackerjack run

# Quality checks plus the test suite
python -m crackerjack run -t

# Fast hooks only
python -m crackerjack run -f

# Comprehensive hooks only
python -m crackerjack run -c
```

- `uv sync --group dev` installs development and runtime dependencies.
- `uv run pytest` runs the full suite; `uv run pytest -m "not slow"` is the default fast iteration path.
- `uv run pytest tests/unit/` and `uv run pytest tests/integration/` split local debugging by test type.
- `uv run pytest --cov=akosha --cov-report=term-missing` checks coverage while you iterate.
- `uv run python -m crackerjack run` (quality hooks) and `uv run python -m crackerjack run -t` (hooks plus tests) cover the standard quality workflow.
- `uv run python -m akosha.mcp` is the primary MCP server smoke test.

### Testing & Development

```bash
# Run comprehensive test suite
pytest

# Quick smoke tests (exclude slow)
pytest -m "not slow"

# Run specific test categories
pytest tests/unit/                    # Unit tests only
pytest tests/integration/             # Integration tests only
pytest -m performance                 # Performance tests only

# Coverage reporting
pytest --cov=akosha --cov-report=term-missing

# Development debugging mode
pytest -v --tb=short
```

## Architecture Overview

### System Boundaries & Responsibilities

**Session-Buddy**:

- ✅ User memory collection per system
- ✅ Upload system memories to cloud storage (S3/Azure/GCS)
- ❌ Does NOT sync to Akosha directly (uses cloud as buffer)

**Mahavishnu**:

- ✅ Orchestrates Akosha workflows via MCP
- ✅ Schedules ingestion jobs and health checks
- ✅ Scales Akosha pods based on backlog metrics
- ❌ Does NOT execute ingestion logic

**Oneiric**:

- ✅ Universal storage abstraction (multi-cloud)
- ✅ Storage adapters: file, S3, Azure, GCS, Redis
- ❌ Does NOT handle memory processing

**Akosha**:

- ✅ Ingests system memories from cloud storage (pull model)
- ✅ Cross-system deduplication (exact + fuzzy)
- ✅ Vector indexing with HNSW
- ✅ Time-series aggregation
- ✅ Knowledge graph construction
- ✅ Serves queries (MCP + REST APIs)
- ❌ Does NOT schedule its own workflows (Mahavishnu handles)

### Three-Tier Storage Architecture

**Hot Tier (0-7 days)**:

- Storage: DuckDB in-memory
- Purpose: Real-time search, recent analytics
- Characteristics: Full embeddings, sub-100ms latency
- Access: Most frequent queries

**Warm Tier (7-90 days)**:

- Storage: DuckDB on-disk (NVMe SSD)
- Purpose: Historical analytics, trend analysis
- Characteristics: Compressed embeddings (INT8), 100-500ms latency
- Access: Aggregations and historical queries

**Cold Tier (90+ days)**:

- Storage: Parquet files in S3/Azure/GCS
- Purpose: Compliance, archival, deep analytics
- Characteristics: Summaries only, no embeddings, cost-optimized
- Access: Rare archival queries

### Technology Evolution Path

**Phase 1** (0-100 systems, \<10M embeddings):

- Vector: DuckDB with HNSW
- Time-Series: DuckDB
- Knowledge Graph: DuckDB + Redis

**Phase 2** (100-1,000 systems, 10M-100M embeddings):

- Vector: Add Milvus for warm tier
- Time-Series: Add TimescaleDB
- Knowledge Graph: DuckDB + Redis

**Phase 3** (1,000-10,000 systems, 100M-1B embeddings):

- Vector: Milvus cluster
- Time-Series: TimescaleDB + read replicas
- Knowledge Graph: Add Neo4j

**Phase 4** (10,000+ systems, 1B+ embeddings):

- Consider cloud-native services (AWS OpenSearch, Azure AI Search)

## Core Components

### Storage Layer (`akosha/storage/`)

- **hot_store.py**: DuckDB in-memory for recent data
- **warm_store.py**: DuckDB on-disk for historical data
- **cold_store.py**: Oneiric-based Parquet export for archival
- **cold_exporter.py**: Warm→Cold aging service (the cold tier's write path)
- **sharding.py**: Consistent hashing router (256 shards)
- **aging.py**: Hot→Warm tier migration service

### Ingestion Pipeline (`akosha/ingestion/`)

- **worker.py**: Pull-based ingestion from cloud storage
- **orchestrator.py**: Multi-worker coordinator
- **code_graph_ingester.py**: Code-graph ingestion from local repos

### Processing Services (`akosha/processing/`)

- **deduplication.py**: Exact SHA-256 + MinHash fuzzy matching
- **embeddings.py**: Deterministic mock embeddings (384-dim, no native ONNX runtime)
- **analytics.py**: Time-series trend detection, anomaly spotting, cross-system correlation
- **fitness_analyzer.py**: Per-task-class rolling fitness signals
- **knowledge_graph.py**: Entity extraction and relationship linking

### Query Layer (`akosha/query/`)

- **distributed.py**: Fan-out query engine across shards
- **aggregator.py**: Result merging and re-ranking

### Cache Layer

- L1 in-process cache via DuckDB hot-store; L2 Redis is currently disabled.
  The historical `akosha/cache/layered_cache.py` module was removed, and
  the rest of the top-level `akosha/cache/` package with it; do not
  reintroduce that package.

### API Layer (`akosha/api/`)

- **middleware.py**: Authentication, logging, rate limiting
  (no FastAPI router module ships today; REST routes are wired inside
  the FastAPI app factory, not under `akosha/api/routes.py`).

## Configuration

**Environment Variables:**

Copy `.env.example` to `.env` and customize for your development environment:

```bash
cp .env.example .env
```

Akosha requires configuration for:

- **Storage**: Hot/warm/cold tier paths and cloud buckets
- **Cache**: Redis connection settings
- **API**: Port configuration for REST and MCP servers

**Configuration Files:**

> **Updated 2026-09-27** — Akosha's layered config lives in
> `settings/akosha.yaml` (canonical) + `settings/local.yaml` (gitignored).
> The legacy preset files `config/akosha.yaml`, `config/akosha_storage.yaml`,
> `config/akosha_secrets.yaml` do NOT exist; the `config/` directory was
> deleted. See `akosha/config.py:get_config()` for the actual loader.

## OTel Substrate (operator note)

Since 2026-10-23 this repo is the **substrate owner**: it holds the OTLP
receiver and the tables every Bodai producer writes into. Oneiric owns the
DDL; the read path (`akosha_search_spans`, `akosha_spans_summary`) lives here too.

### The receiver

| | |
|---|---|
| gRPC | `127.0.0.1:4317` (`ExportTraceServiceRequest`) |
| HTTP | `127.0.0.1:4318` (`POST /v1/traces`) |
| Code | `akosha/observability/otlp_receiver.py` |

These are the canonical OTLP ports and **they are not negotiable** — Grafana
Alloy used to hold them. A producer that "successfully" exports to a
collector that then drops the spans is the classic way to conclude the
substrate is broken when it has no writer. There is now a writer.

Tables (all DuckDB, owned here):

- `spans_substrate` — 28 typed columns, the read path's source
- `_dlq_rows` — rejected spans, quarantined not dropped
- `_akosha_otel_receiver_state` — receiver bookkeeping

### The three settings that matter

```yaml
otel:
  receiver:
    trace_ingester_poller: false   # legacy poller; see below
    known_mcp_servers: [mahavishnu, akosha, session-buddy, oneiric, crackerjack]
resource_validator:
  allowed_namespaces: [bodai, cli-tools]
```

**`trace_ingester_poller` ships `false` and the legacy
`AKOSHA_SKIP_OTEL_INGESTER` env var is retired — it is read nowhere.** The
poller POSTs empty JSON envelopes to an OTLP/HTTP endpoint, which no standard
receiver answers; it has ingested nothing since the receiver took `:4318`.
The `OtelTraceIngester` class is **retained behind the flag on purpose**:
rollback is setting this to `true` and restarting, never a code revert. Do
not delete the class — that turns the flag into a settings key pointing at
deleted code.

**`known_mcp_servers` must be non-empty.** An empty roster is a P0 in
itself, not an all-clear: the heartbeat watcher has nothing to check.

**`allowed_namespaces` deliberately excludes `mcp-ecosystem`.** The fleet
default is `bodai`; keeping the pre-flip value would permit a producer that
has regressed, which is the entire reason the validator exists. A rejected
span is quarantined to `_dlq_rows` and counted, never dropped silently.

### When a producer is rejected

`akosha_otlp_spans_rejected_total` is **labelled by the field that failed**
(`sum(akosha_otlp_spans_rejected_total)` for the total). An unlabelled count
is undiagnosable — "139 rejected" cannot be acted on, "139 rejected, all
`field=service_namespace`" names the defect immediately. Cardinality is
bounded: labels come from `REQUIRED_FIELDS`/`ENUM_FIELDS`, never from
values.

Most common rejection: a producer emits no `service.namespace` at all.
`REQUIRED_FIELDS` catches that before the allowlist does. Fix the producer.

### Metrics

On the existing `/metrics` route (`:8682`) — the receiver has **no port of
its own**; `OTLPReceiver.PROMETHEUS_PORT = 9464` is dead code and 9464 is
Alloy's `otelcol.exporter.prometheus` default.

`akosha_otlp_{spans_received,spans_inserted,spans_deduped,spans_rejected, dlq_inserts,dlq_insert_failed,http_body_undecodable,retention_sweep_failed, dlq_rows_deleted,canary_writes_attempted,canary_writes_succeeded, canary_writes_failed,canary_writes_rejected,canary_rows_deleted}_total`, plus
`akosha_otlp_sweep_{last_completed,first_started}_unix_nano`,
`akosha_otlp_sweep_duration_seconds` and
`akosha_otlp_canary_last_success_unix_nano`.

`spans_rejected_total` (`field`), `retention_sweep_failed_total` (`table`)
and `canary_writes_failed_total` (`reason`) carry labels; the rest do not.

### The synthetic canary

The receiver writes a marker span into its own substrate every 30s
(`service.name = _receiver_canary`, `service.namespace = bodai`), through
the **full production path** — protobuf decode, conversion, validation,
INSERT. That is deliberate: a canary that shortcut into the INSERT would
miss exactly the bug class it exists to catch. The `ArrayValue` serializer
defect of 2026-10-23 broke the conversion step for 223 Export RPCs while
`/health` stayed green.

`akosha_otlp_canary_last_success_unix_nano` is the receiver's clock at the
last successful write. **Stale by 60s is a P0** — the receiver accepts
spans and then fails to write them, which no health probe would otherwise
catch. The Prometheus rule is `OtelReceiverCanaryStale` in
`mahavishnu/config/prometheus/health_aggregator_alerts.yml`.

Three outcomes stay distinct, and the counters are how you tell them
apart: `canary_writes_succeeded_total` (one row inserted, nothing
deduped), `canary_writes_rejected_total` (the UNIQUE constraint rejected
it — another pod got there first; the write path worked), and
`canary_writes_failed_total{reason}` (the write path is broken).

Canary rows are swept at **24h**, not at the substrate's `retention_days`.
At one row per 30 seconds that is 86,400 rows a day, and the substrate is
in-memory — on the normal horizon the canary would fill the table it is
measuring.

### Retention

Filters on **`received_at_unix_nano`** (the receiver's clock), never
`start_time_unix_nano` (the producer's). A producer with a skewed clock
would otherwise pin rows past their expiry, or delete live rows.

Sweep leader-election is deferred — single-pod only today.

### Forcing a sweep now

The sweep runs every `spans_substrate.retention_sweep_interval_hours`
(6 by default), so the worst-case wait for space to be reclaimed is six
hours. The substrate is **in-memory** with a 1GB limit, so that wait is
sometimes the thing that hurts.

```
mcp__akosha__akosha_force_retention_sweep()
  -> {"requested": true, "already_pending": false,
      "interval_s": 21600,
      "watch": "akosha_otlp_sweep_last_completed_unix_nano"}
```

The call **queues** the request and returns; the sweep runs on the loop's
next turn. Confirm it landed on `akosha_otlp_sweep_last_completed_unix_nano`.

Two things it deliberately does NOT do:

- **It does not delete.** The sweep loop owns the single DuckDB connection
  to the substrate; the tool signals and the loop — the sole writer —
  performs the DELETE. A tool that deleted on the caller's behalf would
  race the loop's own DELETE on that connection.
- **It does not queue a second sweep.** A second call while one is pending
  reports `already_pending: true`.

This is an MCP tool and not a CLI command because it has to be: the
substrate is IN-MEMORY inside the running akosha process, and the receiver
is a process-local singleton published by `set_shared_otel_receiver`. A CLI
subprocess is a different process and has neither.

The full operator runbook is `docs/ops/OTEL_RETENTION.md`.

### Where to read more

- `docs/ops/OTEL_TEMPO_HOOK.md` — the Alloy/Tempo pipeline, and the
  retirement of the old poller
- `docs/ops/OTEL_RETENTION.md` — the retention model, and the sweep trigger
- `docs/decisions/2026-10-21-otel-producer-migration.md` — how to move a
  producer onto the substrate
- `CHANGELOG.md` — PR-A5/A6/A8 entries

## Coding Style & Naming Conventions

- Use explicit typing, clear Pydantic or DTO-style models, and small service boundaries for ingestion, enrichment, deduplication, vector indexing, and query aggregation.
- Keep module names snake_case, classes PascalCase, and storage or processing abstractions explicit about ownership and performance assumptions.
- Preserve the existing pull-based ingestion and tiered-storage architecture instead of introducing shortcut code paths that bypass sharding, caching, or lifecycle rules.

### Type Safety

- **Always use comprehensive type hints** with modern Python 3.13+ syntax
- Import typing as `import typing as t` and prefix all typing references
- Use built-in collection types: `list[str]` instead of `t.List[str]`
- Use pipe operator for unions: `str | None` instead of `Optional[str]`

### Async/Await Patterns

- **Always use async/await** for database and storage operations
- Use executor threads for blocking I/O operations
- Follow the hybrid pattern: async signature, sync operation internally

```python
async def store_conversation(content: str) -> str:
    """Async signature for API consistency."""
    # Fast local operation (<1ms)
    conn = self._get_conn()  # Sync connection
    conn.execute("INSERT INTO conversations ...")  # Sync operation
    return conversation_id
```

### Error Handling

- **Never suppress exceptions silently**
- Use structured error messages with context
- Implement graceful degradation with fallbacks
- Log all errors with structured logging

## Testing Guidelines

- Add tests with every substantive change, especially for ingestion correctness, deduplication behavior, query ranking, and tier migration logic.
- Prefer deterministic fixtures and synthetic datasets for vector, cache, and aggregation tests so behavior remains stable across environments.
- Use performance markers only where justified and keep correctness tests separate from scale or throughput measurements.
- Review coverage output after larger changes to catch missed branches in storage movement, shard routing, and API error handling.

### Testing Patterns

- **Unit tests**: Test individual functions in isolation
- **Integration tests**: Test component interactions
- **Performance tests**: Benchmark critical paths
- **Test coverage**: Maintain >91% coverage (the 91% claim is the whole point above the measured 90.99%; the enforced floor is 90%, the whole point below it)

## Key Design Patterns

### Ingestion Pattern (Pull Model)

```python
# 1. Session-Buddy uploads to cloud (no Akosha dependency)
await oneiric_storage.upload(
    bucket="session-buddy-memories", path=f"systems/{system_id}/memory.db", data=memory_db
)

# 2. Akosha worker pulls from cloud (independent)
uploads = await oneiric_storage.list_prefixes(
    bucket="session-buddy-memories", prefix=f"systems/{system_id}/"
)
await process_uploads(uploads)
```

### Tier Aging Pattern

```python
# Hot → Warm: Compress and summarize
warm_record = WarmRecord(
    embedding=quantize_to_int8(hot_record.embedding),  # FLOAT → INT8
    summary=extractive_summary(hot_record.content, num_sentences=3),
)

# Warm → Cold: Ultra-compress for archival
cold_record = ColdRecord(
    fingerprint=minhash_fingerprint(warm_record.summary),
    ultra_summary=single_sentence_summary(warm_record.summary),
)
```

### Distributed Query Pattern

```python
# Fan-out to shards
tasks = [search_shard(shard_id, query) for shard_id in target_shards]
results = await asyncio.gather(*tasks)

# Merge and re-rank
all_results = merge_results(results)
all_results.sort(key=lambda r: r["similarity"], reverse=True)
return all_results[:limit]
```

## Troubleshooting

### Common Issues

**Issue**: Ingestion backlog growing

```bash
# Check backlog size
curl http://localhost:8682/metrics | grep akosha_backlog_count

# Scale up pods
kubectl scale deployment akosha-ingestion --replicas=10
```

**Issue**: Search latency high

```bash
# Check hot store health
curl http://akosha:8682/health

# Check cache hit rate
curl http://localhost:8682/metrics | grep akosha_cache_hit_rate
```

**Issue**: Memory usage high

```bash
# Check hot store size
du -sh /data/akosha/hot
```

## Integration with Ecosystem

### Session-Buddy Integration

Akosha automatically ingests from Session-Buddy uploads:

```text
Session-Buddy → S3://session-buddy-memories/systems/{id}/
                                  ↓
                            Akosha Worker (polls)
                                  ↓
                           Hot Store → Warm Store → Cold Store
SB Push (akosha_store_memory) → Hot Store
```

### Mahavishnu Integration

Akosha registers workflows with Mahavishnu:

```python
# Akosha startup
await register_with_mahavishnu(
    workflows=[
        "akosha-daily-ingest",
        "akosha-tier-transition",
        "akosha-health-check",
    ]
)
```

### Oneiric Integration

Akosha uses Oneiric storage adapters:

```python
from oneiric.adapters import StorageAdapter

# Resolve storage backend via Oneiric
storage = await bridge.use("storage-s3-cold")
await storage.instance.upload(bucket="akosha-cold", path="conversations/...", data=parquet_bytes)
```

### Ecosystem Notes

- Akosha is the intelligence and memory aggregation layer in the Bodai ecosystem and commonly interacts with Session-Buddy, Mahavishnu, Oneiric, and downstream storage systems.
- Workflow scheduling belongs outside Akosha; preserve the current boundary where orchestration is handled by Mahavishnu and storage abstraction by Oneiric or underlying services.

## Performance Benchmarks

### Target Metrics

| Metric | Target | Measurement |
|--------|--------|-------------|
| **Ingestion Throughput** | 1000 uploads/minute | `pytest tests/performance/test_ingestion_load.py` |
| **Search Latency (p50)** | \<50ms | No dedicated benchmark ships; measure through the query layer |
| **Search Latency (p99)** | \<200ms | No dedicated benchmark ships; measure through the query layer |
| **Hot→Warm Aging** | \<1 hour for 1TB | Aging service benchmark |
| **Cache Hit Rate** | >50% | Production metrics |

## Architecture Decision Records

All major architectural decisions are documented in:

- **[ADR-001: Architecture Decisions](docs/ADR_001_ARCHITECTURE_DECISIONS.md)**

## References

- **Architecture Decisions**: [ADR-001](docs/ADR_001_ARCHITECTURE_DECISIONS.md)
- **Implementation Guide**: [IMPLEMENTATION_GUIDE.md](docs/IMPLEMENTATION_GUIDE.md)
- **Session-Buddy**: https://github.com/lesleslie/session-buddy
- **Mahavishnu**: https://github.com/lesleslie/mahavishnu
- **Oneiric**: https://github.com/lesleslie/oneiric

<!-- CRACKERJACK_START -->

## Crackerjack Quality Gates

This project uses **Crackerjack** for automated quality checks and AI-powered code improvement.

### Available Commands

```bash
# Quality checks only (fast + comprehensive hooks)
python -m crackerjack run

# Quality checks plus the test suite
python -m crackerjack run -t

# Fast hooks only
python -m crackerjack run -f

# Comprehensive hooks only
python -m crackerjack run -c
```

### AI-Powered Auto-Fix

Crackerjack can automatically fix many issues:

```bash
# Quality checks only (fast + comprehensive hooks)
python -m crackerjack run

# Quality checks plus the test suite
python -m crackerjack run -t
```

### Quality Tools Configured

- **Ruff**: Fast Python linter and formatter (line-length: 100)
- **Pytest**: Testing framework with a 90% enforced coverage floor (`--cov-fail-under` in `pyproject.toml`; the 91% claim in the line above is the whole point above the measured 90.99%)
- **ty**: Type checker, run in the comprehensive stage (diagnostic-count ratchet in `pyproject.toml`)
- **Semgrep**: Security scanning (comprehensive stage)
- **betterleaks**: Secrets detection (comprehensive stage; `gitleaks` is the disabled fallback)
- **Codespell**: Catch common typos
- **Refurb**: Modernize Python code
- **pyscn**: Complexity analysis (comprehensive stage; `complexipy` is disabled in the gate)
- **Creosote**: Detect unused dependencies

### Test Markers

Use pytest markers to categorize tests:

```python
@pytest.mark.slow
def test_slow_operation():
    """Mark slow tests that can be skipped during development."""
    pass


@pytest.mark.integration
def test_with_external_services():
    """Integration tests requiring external services."""
    pass


@pytest.mark.unit
def test_specific_function():
    """Fast unit tests."""
    pass
```

### Pre-Commit Quality

Run before committing:

```bash
# Full quality gate (fails on issues)
python -m crackerjack run -t

# Fast hooks only
python -m crackerjack run -f
```

<!-- CRACKERJACK_END -->

## Oneiric action kits

Before writing common primitives (HMAC, token gen, schema validation,
retries, redaction, HTTP probing, serialization, compression, hashing,
data transforms), check `oneiric.actions` — catalog lives at
`docs/action-kits.md` in the oneiric project. Discovery hint:
`mahavishnu/docs/decisions/promote-oneiric-action-kits.md`.

## MCP Backend Wiring Discipline (Bodai-wide)

Every Bodai MCP server's `/health` endpoint must aggregate per-feed state
(`healthy | degraded | dead`) and return 503 when any feed is not healthy.
Every registered tool must have a working data feed exposing
`feed.entities_count`, `feed.last_updated_timestamp`, `feed.errors_total`,
`feed.cycles_total`. Every tool registration requires
`tests/integration/test_<tool>_e2e.py` asserting non-empty results.
End-to-end smoke tests in CI must spin up the server and assert non-empty
responses per tool. Monthly Bodai-wide audit cadence.

Canonical rule: `docs/decisions/mcp-backend-wiring-discipline.md` in the mahavishnu repo
(lives in the mahavishnu repo and is cross-referenced for the ecosystem).

When adding any new MCP tool to this repo:

- [ ] Tool registration includes `tests/integration/test_<tool>_e2e.py`.
- [ ] Data feed exposes the four mandatory metrics.
- [ ] `/health` aggregator includes this feed's state.
- [ ] CI smoke test calls this tool and asserts non-empty response.

## Merge workflow

The shared merge entry point is `python -m mahavishnu.core.merge_hook`
(invoked by Pax's `session_end` hook in mahavishnu); the per-repository
Claude Code `agent-merge-on-end.py` SessionEnd adapter was removed in
host-integration Phase 5. When the active worktree is on a feature branch
and the merge workflow contract is satisfied, the trigger squashes the
branch into local `main` and clears the worktree. The orchestration module
(`mahavishnu.core.merge_to_main`) and the `mahavishnu_merge_to_main` MCP tool
live in the mahavishnu repo. See
`docs/decisions/2026-10-03-trunk-based-agent-review.md` in the mahavishnu
repo for the full contract and the rationale.

**Push governance:** This repo retains user-controlled push. `git push origin main`
is governed by the user; see
`/Users/les/Projects/mahavishnu/docs/decisions/2026-10-03-mainautopush.md`
for the auto-push pattern that mahavishnu adopted (mahavishnu is the only
Bodai repo with auto-push; this repo does not). Until the user replicates
the decision locally, no `git push` is to be performed by automation.

## Commit & Pull Request Guidelines

- Use focused commits such as `feat(query): add shard-aware reranking` or `fix(ingestion): handle duplicate upload manifests`.
- PRs should describe the affected tier or subsystem, commands run for validation, and any operator-visible behavior changes.
- Include benchmark notes, trace snippets, or example queries when changing performance-sensitive paths.

## Security & Configuration Tips

- Never hard-code buckets, credentials, Redis endpoints, or internal service URLs.
- Validate ingestion metadata, query filters, and API inputs strictly to avoid malformed cross-system data poisoning the index or analytics layers.
