# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.32.0] - 2027-01-01

### Changed

- Feat/akosha-annotations-health-2026-12-29 -> main
- Feat/akosha-dry-run-2026-12-28 -> main
- Feat/akosha-harness-lineage-2026-12-28 -> main
- Feat/pa-phase-l-2026-12-29 -> main
- Feat/rank11-splitrail-2026-12-29 -> main

### Internal

- Raise structlog floor and collapse duplicate configure_logging call

## [0.31.1] - 2026-12-28

### Changed

- Feat/relevance-decay-2026-12-28 -> main
- Feat/tool-annotations-2026-12-28 -> main

### Build

- creosote: Exclude fastmcp and configure akosha scan path
- deps: Require Oneiric 0.44.0

## [0.31.0] - 2026-12-28

### Added

- Use Voyage AI for Akosha embeddings

### Changed

- embeddings: Keep embedding chain order for Voyage fallback

### Documentation

- schema: Add repo-local topic vocabulary supplement

### Internal

- hostint: Remove Claude merge adapter for Phase 5
- instructions: Remove repository-level CLAUDE.md/QWEN.md files

## [0.30.0] - 2026-12-27

### Changed

- deps: Update Oneiric observability imports and adapter names
- embedding: Source model contract from Oneiric
- events: Fold the eventbridge adapter module into the publisher (Plan 6 Phase 5.1)
- Exec-index/plan16-task10-runtime-client -> main
- Feat/akosha-feed-truthfulness -> main
- Feat/akosha-rerank-stage -> main
- Feat/akosha-vector-space-id -> main
- Feat/hostint-p1-merge-hook -> main
- Feat/hostint-p3-roots-akosha -> main
- Feat/hostint-p3-signer-akosha -> main
- Feat/hostint-p3-skills-akosha -> main
- Feat/hostint-p4-instructions -> main
- Fix/bounded-health-counts -> main
- Fix/fleet-akosha-analytics-feeds -> main
- Fix/fleet-akosha-redis-subscriber -> main
- Fix/fleet-akosha-server-wiring -> main
- Fix/fleet-akosha-store-memory -> main
- Fix/fleet-akosha-warm-width -> main
- Fix/retention-14-days -> main
- mcp: Expose OTel span reads in standard profile
- Rename shell adapter module to component (Plan 6 Phase 4)
- Ruff-phases-3-8 -> main

### Fixed

- Clear comprehensive hook findings (pyscn, betterleaks, creosote, refurb)
- embeddings: Use Oneiric cloud embedding chain with secrets.env wiring
- lint: Clear remaining BLE001 findings
- observability: Expose exponential histograms with all-zero negative buckets
- storage: Migrate persisted conversations table to active embedding width

### Documentation

- mcp: Update stale 384 embedding descriptions to the 1024 fleet width

### Build

- deps: Require Oneiric 0.42.2
- deps: Require Oneiric 0.42.3 and Crackerjack 0.97.1

### Internal

- deps: Raise oneiric floor to >=0.43.0
- gitignore: Ignore project-local .mcp.json and untrack it
- traceability: Stamp REQ-MCPTD-006 on akosha tool registrations

## [0.29.2] - 2026-12-19

### Changed

- Fix/fleet-health-feed-b -> main
- Ruff-ruf012-phase2 -> main

### Fixed

- observability: Accept OTLP metrics over HTTP on /v1/metrics

### Build

- deps: Require oneiric >=0.42.1

## [0.29.1] - 2026-12-19

### Changed

- Chore/remove-dead-cache-package -> main
- Fix/pgvector-round3 -> main
- Fix/pgvector-suite-census -> main
- Fix/pgvector-suite-census -> main

### Fixed

- deps: Hold duckdb to the stable 2.0.x line, and log queries on request
- storage: Bind the query-log path instead of interpolating it into SQL
- The SessionEnd hook merges but does not push

### Documentation

- Correct stale Claude Code configuration found by prompt audit
- Correct what the Crackerjack hooks run
- deps: Say what the duckdb policy achieves, not just what it prevents
- deps: Stop the duckdb comment reading as a tool.uv section header

### Internal

- Drop unused quality-tool dependencies and pin mcp-common/oneiric floors

## [0.29.0] - 2026-11-29

### Fixed

- auth: Lengthen the default dev JWT secret above PyJWT's 32-byte floor
- auth: Make require_role and require_permission factories, not coroutines
- models: Drop the deprecated Pydantic json_encoders key
- tests: Give the websocket mock an explicit absent user

### Testing

- Give the websocket and shell mocks the shape the code reads
- Stub the code-graph accessor and let the poll task take a step
- Widen the MCP entrypoint budget and stop the asyncio wrapper leaking coroutines

### Internal

- deps: Refresh the stale lock

## [0.28.2] - 2026-11-21

### Changed

- mcp: Update the remaining tool references to the component prefix
- mcp: Update tool references to the component prefix

### Fixed

- mcp: Pass server_name to register_health_tools

### Documentation

- Correct the retired embedding provider claims

## [0.28.1] - 2026-11-21

### Changed

- Docs/supersede-lazy-shard-init -> main
- docs: Format this repository's markdown for the first time
- Fix/duplicate-verification -> main
- Fix/event-pipeline-recovery -> main
- Fix/health-counters-and-timeout -> main
- Fix/recovery-script-socket-timeout -> main
- Fix/replay-identity -> main

### Documentation

- coverage: State the claim and the floor as two separate numbers
- plan: Record the verified preconditions for the recovery run

### Internal

- docs: Make the plan-index script a wrapper over the one renderer
- Re-point the ratchet at the live coverage measurement

## [0.28.0] - 2026-11-16

### Changed

- akosha: Move the package-internal tests and scripts to the project root
- Feat/component-prefix-sweep -> main
- Feat/mcp-tool-disambiguation -> main
- Feat/tool-refresh -> main
- Fix/dedupe-default-stores -> main
- mcp: Split the over-complex pycharm and OTLP paths

### Fixed

- akosha: Bring the MCP server back under the complexity ceiling
- akosha: Remove dead blanket type-ignores
- deps: Bump tornado past CVE-2026-126347
- deps: Keep redis on a stable release so fakeredis can construct its client
- lint: Rename stale ty ignore rules to their current names
- mcp: Use the renamed register_health_tools keyword
- release: Make the version stamper atomic and interpreter-agnostic
- release: Make the version stamper's --stage flag real

### Testing

- mcp: Make the path-traversal test actually run

### Build

- deps: Add a 7-day dependency cooldown with CVE and tooling carve-outs

### Internal

- akosha: Drop mypy configuration in favour of ty
- akosha: Re-tighten the ty ratchet test budget to 1750
- akosha: Remove bracketed mypy ignore directives
- akosha: Set measured ty ratchet budgets
- deps: Raise the mcp-common floor to 0.36.0
- Emit a JSON coverage report and refresh the ratchet
- pytest: Name the async fixture loop scope
- release: Stamp the README version and add the stamper that keeps it
- repo: Drop the pre-commit tool dep and refresh gate artifacts

## [0.27.0] - 2026-11-07

### Added

- config: Let Akosha own its cold prefix
- Give the cold tier a write path (F5)
- observability: Accept OTLP metrics on :4317 and expose them on :8682

### Fixed

- Address the security review of the cold write path
- akosha: Populate the knowledge graph and point the cold tier at R2
- docs: Quote the mermaid label that carries parentheses
- observability: Wrap the span substrate write so a DuckDB failure cannot drop the batch

### Documentation

- Design the cold tier write path (F5)
- plans: Regenerate the plan index for the cold write path

### Testing

- cold: Isolate the substrate contract and pin the component-scoped precedence
- Pin the cold-export lifespan wiring
- storage: Pin the naive-UTC cutoff and the undecodable-metadata row

### Internal

- envrc: Keep component configuration out of the direnv hook
- gitignore: Ignore the Understand-Anything knowledge graph

## [Unreleased]

### Internal

- tests: Pin the cold-export lifespan wiring — the configured age threshold, the warm store the exporter reads, and an export loop that actually moves rows

### Build

- deps: Add a 7-day dependency cooldown with CVE and tooling carve-outs
- deps: Hold redis on a stable release so fakeredis can construct its client

## [0.26.1] - 2026-11-01

### Changed

- Remove every Dhara reference from akosha

### Internal

- deps: Refresh uv.lock for mcp-common 0.34.0

## [0.26.0] - 2026-10-28

### Fixed

- observability: Close only the telemetry providers akosha installed

### Documentation

- readme: Sync the version stamp to 0.25.0

### Build

- deps: Raise the mcp-common floor to 0.33.1 for the ownership API

## [0.25.0] - 2026-10-28

### Added

- akosha: SpanQuery read surface over spans_substrate (R-1)
- fitness: Rewire the analyzer onto spans_substrate (R-6)
- mcp: Search_spans tool over spans_substrate (read-path R-2)
- mcp: Spans_summary aggregate over spans_substrate (read-path R-3)
- mcp: Wire the fitness analyzer to the substrate (R-6)
- mcp: Wire the OTLP receiver into the lifespan
- observability: Build the OTLP receiver
- observability: PR-A5 heartbeat watcher, PR-A6 resource validator, PR-A8 poller retirement
- otel: The operator can force a retention sweep now
- receiver: Label rejections by the field that failed
- receiver: Retention sweep, Prometheus counters, namespace fallback
- storage: Add the two substrate ingest writers
- The synthetic canary — the receiver proving it can still write

### Fixed

- A started receiver must report a cycle, or /health 503s it
- deps: Align DuckDB with oneiric; replace ->> JSON sugar with json_extract_string
- deps: Certifi 2026.10.18 -> 2026.10.19 (PYSEC-2026-4320, CRITICAL)
- deps: Uv 0.13.1 -> 0.13.5 (PYSEC-2026-4321)
- ingest: Accept dotted task.class; align 3 tests with the current contract
- knowledge-graph: Deterministic entity IDs; was breaking correlation
- mcp: Do not fall back to a fixed-name temp file in the skills cache
- mcp: Unblock 15 lifespan tests; three latent defects
- models: Consolidate duplicate ColdRecord; untrack data/ runtime dir
- observability: Promote span attributes into their substrate columns
- observability: The tracer provider that exports is the one registered
- observability: The ty and refurb gates pass on the OTel read path
- receiver: An array-valued attribute must not fail the whole Export RPC
- receiver: The canary's first emit lands at startup, not one interval later
- tests: Import httpx2 as httpx in test_mock_bodai_ecosystem
- tests: Stop test_pgvector_warm_store from poisoning sys.modules
- Zero the metrics in place instead of replacing the registry

### Performance

- The CLI does not import the application to parse argv
- The config singleton is resolved lazily, not built at import

### Documentation

- decisions: OTel producer migration runbook (read-path R-4)
- observability: Reconcile the PR-A8 flag decision and the retired poller
- observability: The substrate operator note, and the A5/A6/A8 changelog
- otel: The operator note covers the retention sweep trigger

### Testing

- fitness: Pin \_compute_signal arithmetic before the R-6 rewrite
- observability: PR-A8 poller retirement -- the spec-required file
- observability: The replica formula must not read the live config

## [Unreleased]

### Added

- akosha: `mcp__akosha__akosha_force_retention_sweep` — the operator can now run
  the retention sweep on demand instead of waiting out the 6-hour interval.
  §11.4a's operator-interface table had marked "force a sweep now" as *Not
  available*, which was honest but left a six-hour worst-case wait on the
  one operation where waiting hurts: the substrate is IN-MEMORY with a 1GB
  limit. The trigger is an MCP tool and not a CLI command because it has
  to be — the substrate lives in the running akosha process's memory and
  the receiver is a process-local singleton published by
  `set_shared_otel_receiver`, so a CLI subprocess has neither the rows nor
  the receiver. The tool **signals** rather than deletes: the sweep loop
  owns the single DuckDB connection and performs the DELETE, so a caller
  cannot race it. One pending request is one sweep (`already_pending: true` on a second call), and the response names
  `akosha_otlp_sweep_last_completed_unix_nano` for confirming it landed.
  Operator runbook: `docs/ops/OTEL_RETENTION.md`
- akosha: PR-A5 heartbeat watcher — a static roster of expected MCP servers is
  checked against the substrate on a 60s window; an absent producer and an
  empty roster are both P0
- akosha: PR-A6 resource-attribute validator — `service.namespace` is checked
  against an allowlist (`bodai`, `cli-tools`); the pre-flip `mcp-ecosystem`
  value is deliberately excluded so a producer that regresses is caught
- akosha: PR-A4 synthetic canary — the receiver writes a marker span into its
  own substrate every 30s, through the FULL production path (protobuf decode,
  conversion, validation, INSERT). A canary that shortcut into the INSERT
  would miss the bug class it exists to catch: the `ArrayValue` serializer
  defect of 2026-10-23 broke the conversion step for 223 Export RPCs while
  `/health` stayed green. New metrics: `akosha_otlp_canary_last_success_unix_nano`,
  `..._canary_writes_{attempted,succeeded,failed,rejected}_total`,
  `..._canary_rows_deleted_total`
- akosha: label `akosha_otlp_spans_rejected_total` by the field that failed.
  An unlabelled count is undiagnosable: "139 rejected" cannot be acted on,
  "139 rejected, all `field=service_namespace`" names the defect immediately
- akosha: operator note for the OTel substrate in `CLAUDE.md` — the receiver's
  ports, the three settings that matter, the canary, how to read the
  rejection metric, and how to force a retention sweep now

### Changed

- akosha: PR-A8 retires the legacy `OtelTraceIngester` poller behind
  `otel.receiver.trace_ingester_poller`, which ships `false`. The class is
  retained behind the flag so rollback is a flag flip plus a restart, never a
  code revert. The `AKOSHA_SKIP_OTEL_INGESTER` env var is retired and read
  nowhere
- akosha: the `/health` feed state is sourced from the OTLP receiver and
  `spans_substrate` rather than the retired poller's counters. With the
  poller gone, `mcp_tool_call_feed` had `entities_count=0`, `cycles_total=0`
  and `ingester_running=False` — which `mcp_common.health.feed.is_healthy`
  maps to FAILED, and severity 3 is a 503 on the `/health` route

### Fixed

- akosha: the tracer provider that actually exports is now the provider
  that gets registered. `setup_telemetry` built the `TracerProvider`
  twice — once to attach the span processors, and again to apply the
  sampler — and the second assignment replaced the first. The OTLP
  exporter was therefore attached to a provider nobody used, so akosha
  exported no spans at all, whatever `OTLP_ENDPOINT` said. The sampler
  belongs on the provider that does the exporting.
- akosha: `setup_telemetry` now reuses an already-installed provider
  instead of trying to replace it. The fleet launcher installs one before
  the server's lifespan runs, so akosha's spans inherit that provider and
  its resource — which carries the service name the receiver's heartbeat
  roster watches.
- akosha: the service name is `akosha`, not `akosha-mcp`. No roster
  entry matched the old value, so akosha's own spans could never have
  satisfied the watcher that exists to watch them.
- akosha: console span export is now opt-in (`AKOSHA_CONSOLE_SPAN_EXPORT`).
  It was switched on whenever `ENVIRONMENT` was unset — the normal case —
  but it never worked, because the provider carrying the console
  processor was the one the sampler rebuild discarded. Now that the
  provider bug is fixed it would work, and it would write every span to
  stderr, including the asyncio-instrumented task spans. The subprocess's
  stderr is the launchd log.
- akosha: the canary's FIRST emit now happens at startup rather than one
  interval later. `akosha_otlp_canary_last_success_unix_nano` starts at 0,
  and the P0-C rule reads `time() - canary_last_success > 60s` with
  `for: 30s` — so a receiver whose first canary waited out a 30-second
  interval would leave the gauge at 0 for half a minute on every boot,
  long enough for the rule to page on a receiver starting up perfectly
  normally. This is the same reasoning the receiver already applies to
  `cycles_total`: the startup IS the first cycle
- akosha: the CLI no longer imports the application to parse `argv`.
  `akosha/cli.py` pulled in `akosha.main`, `akosha.shell` and `akosha.mcp` at
  module scope, and `akosha.config` built the whole oneiric settings chain
  at import time. Importing the CLI now loads **two** akosha modules
  (`akosha.cli`, `akosha.constants`) instead of 27, and 1,967 modules instead
  of 2,563 — numpy is no longer loaded at all. `python -m akosha status`
  dropped from ~4.0–5.7s to ~3.0s, and from a 1.75s spread between runs to
  0.05s. The spread was the point: `tests/unit/test_main_entrypoints.py`
  asserts the CLI answers within 10s, and on a cold cache the old import
  graph took 10.4s, so the test was a coin flip
- akosha: `akosha.config.config` is resolved lazily (PEP 562) instead of
  being built by a module-scope `config = get_config()`. The old form made
  every import under `akosha.` pay for a configuration load nobody asked
  for. `from akosha.config import config` still works — the import machinery
  falls back to `getattr` on the module — and `get_config_singleton()` returns
  the same stable object the module attribute used to be. `get_config()`
  keeps its own contract: a fresh load per call
- akosha: `reset_all_metrics()` now zeroes metrics in place instead of
  replacing the shared `CollectorRegistry`. The old implementation
  re-registered only `prometheus_metrics.py`'s own metrics against the new
  registry, so every other module bound to it at import time — the OTLP
  metrics, the resource validator, the heartbeat watcher — was silently
  dropped from the `/metrics` exposition after a single reset

## [0.24.5] - 2026-10-20

### Fixed

- akosha: Remove stale cold defaults + uv.lock refresh for oneiric 0.33

### Internal

- deps: Bump oneiric>= to 0.33 (plan_index library floor)

## [0.24.4] - 2026-10-19

### Added

- akosha: Add MCP get_health tool; fold ty cleanups to clear gate
- akosha: Wire oneiric_report_runtime component-boot hook per oneiric-substrate umbrella Phase 3 (2026-10-18)

### Internal

- Akosha slice — drop ollama from embedding dim lookup (plan 5)
- deps: Bump crackerjack pin to >=0.89.2
- deps: Bump fastmcp pin to >=4.0.0,\<5 (operator correction 2026-10-18)

## [0.24.3] - 2026-10-17

### Testing

- config: Add substrate-via-oneiric contract tests

## [0.24.2] - 2026-10-17

### Changed

- akosha: Use mcp_common agents_tools factory

### Fixed

- /Users/les/Projects/akosha/docs: Remove stale archive reference
- /Users/les/Projects/akosha/docs: Remove stale archive reference
- akosha/docs: Point topic-vocabulary references at oneiric package source
- akosha: Bump cycles_total on init so /health reports HEALTHY
- akosha: Drop ollama from embedding backend dim table

### Internal

- akosha: Drop dead topic-vocabulary dict entry and update docstring
- akosha: Drop redundant topic-vocabulary-v1.md
- akosha: Untrack docs/archive/, keep historical on disk in docs/.archive/
- Regenerate PLAN_INDEX.md via plan_index_sync (git-aware)

## [0.24.1] - 2026-10-14

### Internal

- Untrack 25 historical archive files

## [0.24.0] - 2026-10-12

### Added

- akosha: Phase 3 — runtime facts builder + boot push to Oneiric (Plan 1)
- akosha: Surface canonical 4-field shape on /health + integration test (Plan 2 Phase E2 Task 5)
- akosha: UUID7-only substrate with lazy dual-write (Phase 4)

### Changed

- akosha: Adopt OneiricSettings.substrate for cache/warm/cold/auth/pool

### Internal

- akosha: Drop make_ulid substrate-shim name + update warm_store docstring

## [0.23.1] - 2026-10-10

### Fixed

- Route search_code_patterns through \_sanitize_regex gate
- search: Reconstruct code-graph source from disk + signature fallback (with security hardening)

### Internal

- Remove akosha 1:1 wrapper slash commands

## [0.23.0] - 2026-10-09

### Changed

- akosha: Pre-existing test fix — lift oneiric lock 0.23.0 -> 0.26.4

### Fixed

- akosha: Phase 4 health-check enrichment + lazy warm-store path
- akosha: Search handler shape guard + 7th site + regression test
- Strip akosha\_ prefix from FastMCP tool names + REQ-001 inventory test

### Internal

- akosha: SessionEnd hook wire-up + push governance cross-link
- Remove tracked .gitignore.bak.\* backups

## [0.22.1] - 2026-10-03

### Internal

- akosha: Gitignore .superpowers/; archive exceptions for plans/specs
- akosha: Relocate plans to docs/plans/, specs to docs/specs/ + 25 in-repo refs

## [0.22.0] - 2026-09-29

### Added

- akosha: Add_eval_metric write-side MCP tool (Phase 1 REQ-MS-001/003/006)
- akosha: AgingService task_class filter for mcp_tool_call retention (REQ-FEED-001)
- akosha: Mcp_tool_call feed lifecycle Phase 2 (cron + pre-warm)
- akosha: TimeSeriesAnalytics SQLite persistence (REQ-MS-002/004/005)
- Dry_run parameter for akosha_query_local_traces

### Fixed

- akosha: Pass live embedding service to resolve_embedding_dim
- akosha: Publish shared hot_store BEFORE tool profile application
- akosha: Read task_class (underscore) and extract selector/outcome/duration_ms
- akosha: Resolve ty + refurb errors (3 sites)
- akosha: Sort __all__ in validation.py (RUF022)
- Test_register_all_tools: 10 -> 11 + add akosha_add_eval_metric

### Documentation

- akosha: Ticket — ColdStore GCS branch missing endpoint_url wiring
- akosha: Ticket — correct root cause to oneiric version bump

### Internal

- akosha: Bump uv.lock to reflect embedding service deps

## [0.21.0] - 2026-09-28

### Fixed

- akosha: Fast hooks — ruff + refurb + ty + plan-index links

## [0.20.0] - 2026-09-28

### Added

- akosha: ColdStorageConfig exposes 6 new fields + env bindings
- akosha: ColdStore gcs branch forwards endpoint_url
- akosha: ColdStore s3 branch forwards access_key_id + secret_access_key
- akosha: End-to-end cold tier via fake-gcs-server subprocess + Parquet schema fix
- akosha: Introduce CacheManager over MemoryCacheAdapter
- akosha: Migrate pgvector from hot tier to warm tier
- akosha: Single-source-of-truth version stamps via importlib.metadata
- akosha: StandardMode forwards cold-tier credentials
- akosha: Wire mcp_tool_call feed into /health aggregator (Phase 1 Task 1.5)

### Fixed

- akosha: Expose mcp_tool_call_feed per-feed dict in /health wire-out
- akosha: Patch substrate duckdb.connect for index-failure test
- akosha: Redact pgvector DSNs from logs, short-circuit shard fan-out
- scripts: Audit_empty_tests docstring filter missed string-Constant body

### Documentation

- akosha: Cold-tier operator quickstart
- akosha: Plan — cold-tier fake-gcs + R2 implementation
- akosha: Plan — fold 3-agent review feedback into cold-tier plan
- akosha: Plan — pyproject as single-source-of-truth for version strings
- akosha: Promote version SSO plan to active + regenerate PLAN_INDEX
- akosha: Spec — cold tier defaults to fake-gcs-server, R2 for local XDG
- akosha: Spec — incorporate 3-agent review feedback

### Testing

- Admin-granted Akosha read of sb.\* reflections works
- akosha: Cover ColdStorageConfig new fields + env bindings
- akosha: Cover ColdStore gcs branch forwards endpoint_url
- akosha: Rewrite pgvector test suite for warm-tier contract

### Internal

- akosha: Add Oneiric config-schema wiring audit script
- akosha: Register pytest req marker for Traceable Spec ID
- akosha: Sync version stamps to pyproject (0.17.5 → 0.19.1)

## [0.19.1] - 2026-09-27

### Documentation

- akosha: Add .claude/decisions/deployability-discipline.md pointer
- akosha: Add lite-schema frontmatter to deployability-discipline.md pointer

### Internal

- akosha: Apply Bodai .claude/ standard allowlist in .gitignore
- akosha: Remove tracked data/warm/warm.db + extend gitignore

## [0.19.0] - 2026-09-26

### Added

- Migrate launcher to mcp_common.server.launcher.launch()

### Fixed

- akosha: Clean up ruff-check blockers before publish
- HotStore.search_similar returns results for zero-vector queries

### Documentation

- akosha: Align launcher-discovery frontmatter role with Phase 4 peers
- akosha: Phase 4b launcher mode-dispatch discovery note (REQ-013)

### Internal

- akosha: Add GitHub FUNDING.yml sponsor declaration
- akosha: Drop unused deps + Python 3.16 ty deprecations
- akosha: Remove legacy storage-service imports (decommissioning)
- deps: Bump mcp-common floor to >=0.28.0 for launcher migration (Phase 4)

## [0.18.0] - 2026-09-21

### Added

- akosha: Wire pgvector hot-store + Postgres 16/17/18 CI matrix

### Changed

- akosha: Re-export canonical AgentMetadata/SkillMetadata aliases (Phase 10 task 4)

### Fixed

- akosha: Align mock ecosystem tests with streamable-HTTP rewrite
- akosha: Keep B-6 body-integrity via strict AgentMetadata subclass (Phase 10 task 4)
- akosha: Make SignerFeedState.signer optional for feed-state tests
- akosha: Regenerate full golden fixture for renamed ecosystem_skills tool
- akosha: Restore zero-vector fallback in HotStore.search_similar
- akosha: Sync version stamps to pyproject 0.17.5
- tests: Align /health body status assertion with Phase 4 verdict enum
- tests: Sync \_DOC_TOOLS + expected count to Phase 3/4 31-tool inventory
- tests: Sync profile counts to Phase 3/4 31-tool registry

### Build

- deps: Drop legacy storage dep from runtime + creosote exclude (Phase 8 T12)

## [0.17.5] - 2026-09-16

### Changed

- akosha: HotStore subclasses Oneiric DuckdbHotStore

## [0.17.4] - 2026-09-15

### Added

- akosha: Emit health-aggregator metrics from /health probe

### Fixed

- akosha: Remove always-failing HNSW index attempt on DuckDB
- akosha: Wire cycles_total tracking in CodeGraphIngester polling loop

## [0.17.3] - 2026-09-15

### Added

- akosha: Unify /health aggregator to mcp-common contract

## [Unreleased]

### Changed

- akosha: Wire `mcp_common.health.metrics.update_health_metrics` into the `/health` probe body. The aggregator's `HealthSnapshot` is now published to the existing prometheus_client CollectorRegistry (the one the `/metrics` endpoint already exposes) so the four canonical health metrics fire live: `health_feed_status{repo, feed, status}`, `health_feed_errors_within_window{repo, feed}`, `mcp_common_health_halflife_seconds{repo}`, `mcp_common_health_aggregate_duration_ms{repo}` (histogram). These are exactly the names referenced by the PromQL alert rules at `mahavishnu/config/prometheus/health_aggregator_alerts.yml`. Phase 4 Observability + §11.4. Forward-compat: missing mcp_common.metrics module is silently no-op'd via `ImportError` catch.

### Fixed

- akosha: Remove the always-failing `CREATE INDEX ... USING HNSW (embedding)` attempt from `HotStore.initialize()`. DuckDB has no native HNSW support (its ANN path is the `vss` extension using ART); the prior code caught the resulting `Binder Error: Unknown index type: HNSW` on every poll cycle (5x per akosha cycle, 5x per kg_refresh, 5x per OTel ingester). The vestigial index was never functional — vector similarity queries use `array_cosine_similarity(...)` (brute-force scan, no index needed). Replace with an INFO log pointing operators at `INSTALL vss; LOAD vss;` for ANN acceleration. Also removes the dead `SET hnsw_ef_search = 100` call from `search_similar()` (Phase 5, tracked separately at `docs/followups/2026-09-14-akosha-hnsw-on-duckdb.md`).

- akosha: Wire `cycles_total` / `errors_total` / `last_poll_at` / `last_error_at` tracking in CodeGraphIngester's polling loop (plan §5 Phase 4 task 3 followup). Previously the ingester bumped nothing, so the aggregator's HNSW hardening always flagged `code_graphs_feed` as `degraded` with `feed_never_populated` (cycles_total == 0 + ingester_running). After this fix the first cycle flips the feed to `warming_up`; subsequent cycles with successful ingests land at `healthy`. Mirrors the existing OtelTraceIngester contract.

### Changed

- akosha: Replace `_default_health_probe` body with `mcp_common.health.aggregator.aggregate_feed_states` (plan §5 Phase 4 task 2). Each data feed (code_graphs, knowledge_graph, local_traces, skills_signer) becomes a HealthFeedState; the aggregator rolls them up into a worst-case `status` + per-feed verdicts. `/health` body now mirrors the aggregator's enum (`healthy` / `warming_up` / `degraded` / `failed`) instead of the legacy binary `ok` / `degraded`. HTTP code stays 200 for healthy + warming_up, 503 for degraded + failed.

### Fixed

- akosha: Wire `last_error_at` tracking in OtelTraceIngester and kg_refresh so the aggregator's time-bounded decay predicate can escalate DEGRADED for fresh errors (plan §5 Phase 4 task 3).
- akosha: Surfaces broken-before-first-success producers (cycles_total == 0 + ingester_running == True) as DEGRADED with `feed_never_populated` via HNSW hardening, replacing the previous warm-up masking.

### Added

- akosha: tests/integration/test_health_aggregator.py — end-to-end pin of the aggregator contract via the `/health` HTTP route (plan §5 Phase 4 task 1). Covers time-bounded decay, warming_up 200 contract, HNSW hardening, reason_codes population, and worst-case roll-up across mixed states.

## [0.17.2] - 2026-09-14

### Fixed

- akosha: HotStore.query_traces DuckDB OR-of-JSON-paths optimiser crash
- hot_store: Normalise tz-aware timestamps at insert and strip tz suffix from query strings

## [0.17.1] - 2026-09-14

### Added

- akosha: Migrate to CommonMCPClient + delete legacy ServiceRegistryClient (Phase 3 REQ-004)
- akosha: Migrate to mcp-common CommonMCPClient SDK

### Fixed

- akosha: Append /mcp to the default registration URL (Phase 2 REQ-005)
- Keep query_local_traces as Bodai-specific helper in akosha

### Documentation

- akosha: Document Phase 3 transport-unification changes in CHANGELOG

### Testing

- akosha: Rewrite MockSessionBuddyMCP for streamable-HTTP transport (Phase 3 REQ-009)

### Internal

- deps: Bump mcp-common floor to >=0.26.0,\<0.27.0 (Phase 2.5)

## [Unreleased]

### Changed

- **BREAKING (consumer-only, no published-API surface change): `_register_component_once` retry semantics.**
  4xx responses now reach the generic `except Exception` branch (categorized as `"retry"`); only 5xx responses trigger the explicit `"give_up"` branch.
  The previous `httpx.HTTPStatusError` catch (covering both 4xx and 5xx) was replaced by `mcp_common.clients.common_mcp_client.MCPClientHTTPError`, which is 5xx-only.
  Operational impact is rare — the registry's `put` should not return 4xx in normal operation — but operators relying on 4xx-as-give-up behavior will see a categorization change. `MCPClientHTTPError` continues to be raised on 5xx with the original HTTP `status_code` attached.

- **BREAKING (consumer-only): legacy `ServiceRegistryClient` class deleted.**
  Akosha no longer instantiates the legacy REST-style registry client.
  The single production caller (mcp/tools/__init__.py:241) was migrated to `CommonMCPClient.call_tool("...")`.
  As a side effect, `_populate_async` no longer auto-wraps bare-string `get()` responses as `{"url": "..."}` — the new `mcp_common` transport returns strings as-is per the MCP spec.
  Operators with bare-string records stored in the registry's KV (no documented use case but possible historical data) should migrate those records to dict form before upgrading, or update consumers to handle string returns.

- **Tests:** `tests/fixtures/mock_bodai_mcp.py:MockSessionBuddyMCP` rewritten to speak the streamable-HTTP transport that `CommonMCPClient` produces (POST `/mcp` JSON-RPC envelopes, GET `/mcp` SSE preamble, DELETE `/mcp` 204). Enables the REQ-009 cross-repo smoke test in `tests/integration/test_live_mcp_smoke.py` to run with the new transport.

### Known limitations (out of scope for this release)

- `tests/integration/test_live_mcp_smoke.py::test_ecosystem_runs_both_ingesters_concurrently` surfaces a `RuntimeError: Attempted to exit cancel scope in a different task` warning when two `CommonMCPClient` instances are torn down inside `asyncio.gather`. Root cause is anyio TaskGroup task affinity in `mcp.client.streamable_http.streamable_http_client` clashing with asyncio's task model. Tracked separately.

## [0.17.0] - 2026-09-13

### Added

- mcp: Phase 1 server-published skills (list_skills + get_skill)
- mcp: Phase 3 server-published agents (list_agents + get_agent + AgentMetadata schema)
- mcp: Phase 4 federation - list_ecosystem_skills aggregator with circuit breaker + cache

### Changed

- mcp: Align init_signer_feed_state to parameterless signature
- skills_signer: Reformat manifest missing-fields raise to 2-line

### Fixed

- mcp: Drop str_strip_whitespace from AgentMetadata config (B-6 hash-pin)
- mcp: Prefix all 27 user-facing tool names with akosha\_

### Documentation

- Add docs/assets/images/ + .scratch/ convention

## [0.16.0] - 2026-09-10

### Added

- skills_signer: Phase 1.5 cryptographic core + /health wiring

### Fixed

- mcp-server: Tolerate running-but-empty kg_refresh producer
- mcp-server: Tolerate running-but-empty OTel producer
- mcp-server: Tolerate running-but-empty OTel producer
- otel-ingester: Use OTLP/HTTP POST + structured logging

### Documentation

- 5-agent parallel audit pass + 91 drift fixes (2026-09-09)
- ops+plan: OTel→Tempo hand-off + akosha-otel-feed-recovery plan

### Testing

- mcp-phase0: Expect canonical /mcp-suffixed registration URL
- mcp-server: Add parity tests for local_traces_ok
- otel-ingester: Migrate coverage tests to POST contract

### Internal

- gitignore: Apply Bodai canonical snippet

## [Unreleased] - 2026-09-09

Documentation audit pass — 5-agent parallel audit (MCP surface, ecosystem,
API endpoints, architecture, runbooks) found 91 drift items (31 HIGH, 34
MED, 26 LOW). Reports at `AKOSHA_DOCS_AUDIT_2026-09-09.md` and
`AKOSHA_ARCHITECTURE_AUDIT_2026-09-09.md`.

### Removed

- akosha: Drop Kubernetes deployment support ecosystem-wide — remove both
  `k8s/` (legacy pre-split layout, 21 files) and `kubernetes/` (split-component
  layout, 13 files). Supersedes the 2026-09-09 audit recommendation to archive
  one layout. Future deployments use environment-based config (Oneiric
  layered settings + `MAHAVISHNU_*` env vars). `akosha/scripts/generate_secrets.py`
  marked `.. deprecated::`; ruff `pyproject.toml` `k8s/**` exclude removed.

### Fixed

- akosha: Standardize Akosha port to **8682** across all docs and config
  (was 8000/3002 in 9 sites) — `settings/akosha.yaml`, `QUICKSTART.md`,
  `DEPLOYMENT_GUIDE.md`, `PHASE_3_PRODUCTION_HARDENING.md`, `README.md`,
  `akosha/CLAUDE.md`, `prometheus.yml`, `tests/performance/test_ingestion_load.py`
- akosha: Update `akosha/mcp/tools/profiles.py:REGISTRATION_TOOLS` to actual
  tool names (`store_memory`, `batch_store_memories`, `search_code_patterns`,
  `get_code_problems`, `find_function_usage`, `analyze_imports`) — previously
  listed 6 hallucinated names in both README and profile registry
- akosha: Update test assertions in `test_mcp_tools_profiles.py` and
  `test_mcp_tool_inventory.py` to match corrected tool names
- akosha: Update `akosha/scripts/generate_secrets.py` defaults from `k8s/`
  paths to `kubernetes/` (canonical deployment layout)
- akosha: Update `MEMORY_ARCHITECTURE.md` references — removed `find_usages`
  (hallucinated PyCharm tool name; real name is `find_function_usage`)

### Documentation

- akosha: Rewrite `docs/ARCHITECTURE.md` — 9 drift points fixed (version
  stamp 0.3.0→0.15.1, hot tier production guidance, removed
  `akosha/cache/layered_cache.py` reference for deleted module, MCP tool
  count 9/11→32–34, real `/health` response shape with 503 contract, env
  var bindings, configuration paths, production readiness score 100/100→95/100)
- akosha: Add new "API Contract (Current)" section to
  `docs/IMPLEMENTATION_GUIDE.md` — canonical `/health` shape and `/api/v1`
  versioning decision (no prefix, intentional)
- akosha: Tombstone `docs/runbooks/MILVUS_FAILURE.md` — entire file references
  non-existent Milvus infrastructure (`grep` confirms 0 matches)
- akosha: Tombstone `docs/IMPLEMENTATION_GUIDE.md` Week 4 API Layer section
  (references non-existent `akosha/api/routes.py`)
- akosha: Tombstone `docs/WARM_TIER_STORAGE_STRATEGY.md` Health Check
  Endpoints section (references non-existent `akosha/api/health.py`)
- akosha: Add "STUB NOTICE" banner to `docs/ADMIN_SHELL.md` — 5 intelligence
  commands (`aggregate`, `search`, `detect`, `graph`, `trends`) return
  `{"status": "stub", ...}` envelopes
- akosha: Mark `docs/QUICK_REFERENCE.md` as superseded — describes Oneiric
  adapter pattern that was never implemented
- akosha: Add "Recent Hardening (2026-09-05)" section to `README.md` —
  5-wave hardening effort that closed audit findings; previously unmentioned
  in user-facing docs
- akosha: Add hardening note to `docs/USER_GUIDE.md`
- akosha: Add stale notice to `docs/CURRENT_STATUS.md` (claimed v0.3.0;
  actual is v0.15.1)
- akosha: Create `config/README.md` tombstone — `config/` directory is
  legacy (pre-Oneiric configs use obsolete ports 8000/3001); canonical is
  `settings/akosha.yaml`
- akosha: Add legacy banner to `k8s/README.md` — `k8s/` is the pre-split
  deployment layout (port 3002, akosha-mcp); canonical is `kubernetes/` (port
  8682, split components)

## [0.15.1] - 2026-09-06

### Fixed

- akosha: Sync 5 version stamps + README to 0.15.0 (T1-T5)

### Build

- deps+fix: FastMCP v4 migration (akosha Phase 2 — pin lift + client.py transport fix)

## [0.15.0] - 2026-09-06

### Added

- akosha: OTel span fetch, normalize, and ingest pipeline
- akosha: OtelTraceIngester skeleton with start/stop lifecycle
- akosha: Wire CodeGraphIngester + kg population in MCP lifespan (Wave 5)
- akosha: Wire OtelTraceIngester into MCP lifespan (Wave 6)
- otel: Add per-feed counters + fix /health wiring (C2/C3/C4/M13/M14)
- otel: E2e test with mock OTLP collector + service.name extraction
- Populate metadata.otel.span_id + improve embedding format

### Changed

- akosha: Drop dead register_otel_query_tools from legacy path (M16)
- akosha: Extract \_env_truthy() helper to deduplicate opt-out env reads

### Fixed

- akosha: BootstrapOrchestrator.report_health does active ping (M3)
- akosha: Honor /health probe contract + delete Wave 3 dead code
- akosha: Make discover_tools hint profile-aware
- akosha: Restore 5 orphan methods to AgingService + flip 3 tests locked in audit bugs
- akosha: Wire documented env vars + sync README tool count (M10/M11/M12)
- audit: Scanner now recognizes 'with pytest.raises' as an assertion pattern
- otel: Harden service.name extraction + unwrap AnyValue variants (M3/M4)
- otel: Surface shutdown exceptions; drop redundant CancelledError wrapper

### Documentation

- akosha: Live MCP smoke test design spec
- akosha: Live MCP smoke test implementation plan
- akosha: Mark Wave 5 followups closed; OTel + smoke test deferred
- akosha: OTel trace ingester design spec
- akosha: OTel trace ingester implementation plan
- akosha: Populate Wave-5 investigation report in spec appendix A
- akosha: Reconcile Scope Notes drift — OTel half has shipped
- akosha: Wave 3 hardening feature-tracking entry
- akosha: Wave 4 hardening feature-tracking entry + bump to 0.14.7
- akosha: Wave 5 feature-tracking + spec marked complete
- otel: Align docstrings with global-watermark reality (C1/M1/M2)

### Testing

- akosha: Cover cold_store cleanup + adapter error paths (+5 tests)
- akosha: Cover storage HTTP client lifecycle + parse tolerance (+12 tests)
- akosha: Cover embedding_dim exception branches (+5 tests)
- akosha: Cover fitness_analyzer trace fetch + external write + DLQ paths (+10 tests)
- akosha: Dedupe mock + cancel \_poll_task + close CodeGraphIngester (M5/M6/M7)
- akosha: Drift test recognizes Wave 5 W0 group registration path
- akosha: Exact-path match in mock fixtures; update unit tests to match
- akosha: Guard against empty no-assert tests (Task 4.3)
- akosha: Live MCP smoke test against MockBodaiEcosystem
- akosha: MockBodaiEcosystem ephemeral-port fixture
- akosha: MockSessionBuddyMCP + MockOtelCollector ASGI apps
- akosha: Pin CLI + HTTP /health status parity (M4)
- akosha: Replace 59 vacuous test assertions with side-effect checks
- akosha: Replace 7 vacuous assert True with file-specific assertions
- akosha: Replace 8 remaining vacuous assert True with file-specific assertions
- akosha: Rewrite 38 empty prometheus_metrics tests with assertions (Task 4.2)
- akosha: Rewrite 38 empty tests with assertions across 14 files (Task 4.2)
- akosha: Tighten empty-test scanner + add regression coverage (M8/M9)
- akosha: Tool-level e2e for query_local_traces (C5)

### Internal

- akosha: AST scanner for empty no-assert tests (Task 4.1)
- akosha: Raise --cov-fail-under to 89.0 (Wave 3 ratchet)
- akosha: Sync 4 version stamps + 6 test constants to 0.14.7

## [0.14.0] - 2026-08-30

### Added

- akosha: Add cross_repo_capability_search MCP tool (Phase 1)
- akosha: Add embedding_dim resolver (Phase 1)
- akosha: Add WebSocketInvocationsSubscriber (Sub-plan B)
- akosha: BodaiToolInvocationSubscriber (Phase 2 push subscriber)
- akosha: HotStore dim validation + schema-size config (Phase 2)
- akosha: Initialise embedding service before HotStore (Phase 3)
- akosha: Orchestrator routes push vs poll (Phase 3 push subscriber)
- akosha: Subscriber comment + settings knob + feature-tracking (Phase 4)
- akosha: Thread backend+pg_url from settings into create_hot_store (Phase 1)
- akosha: Wire the storage HTTP client into subscriber (Followup 4)
- akosha: Wire HotStore into production bootstrap (Sub-plan A)
- akosha: Wire search_all_systems to hot_store (Sub-plan C)

### Fixed

- akosha: Silence ty/refurb warnings across six files

### Documentation

- akosha: Warn against file-backed DuckDB on serverless (Phase 3)
- feature-tracking: Add Akosha websocket-search adoption entry
- feature-tracking: Mark push-subscriber Followup 3 resolved

### Testing

- Pgvector e2e integration tests gated on AKOSHA_TEST_PGVECTOR_URL

### Internal

- akosha: Pin asyncpg + pgvector in vector-pg dependency group
- akosha: Silence ruff SIM105/ERA001/TC003 in three files

## [0.13.0] - 2026-08-29

### Added

- **BREAKING:** akosha: Rename BodaiCLIBase to OneiricCLIBase
- akosha: Gate 5 alpha shell commands behind config flag (Plan Task 3.2.1)

### Changed

- akosha: Bump oneiric floor to >=0.20 for OneiricCLIBase

### Fixed

- akosha: Add ipython direct dep (Plan Task 3.2.2)
- akosha: Resolve ty comprehensive-hook failures

## [Unreleased]

### Changed

- akosha: Rename `BodaiCLIBase` to `OneiricCLIBase` (hard cutover, no deprecation alias). Bumps `oneiric` floor to >=0.20.

## [0.12.2] - 2026-08-28

### Changed

- akosha: Use project_root= instead of path= in load_settings()

## [0.12.1] - 2026-08-28

### Added

- akosha: Adopt BodaiCLIBase + real doctor/health (Phase 3 Task 4.4)
- akosha: Bodai.apps entry-point (Phase 5.1)

### Fixed

- akosha: Anchor load_settings() path at package install location
- akosha: Anchor load_settings() project_root at package install location

### Documentation

- readme: Bump Python badge from 3.13+ to 3.14+

### Internal

- build: Standardize akosha on hatchling backend
- deps: Bump oneiric floor to >=0.19.1

## [0.12.0] - 2026-08-24

### Internal

- akosha: Uv python pin 3.14
- Bump requires-python to >=3.14
- claude-md: Add oneiric action-kit discovery breadcrumb

## [0.11.0] - 2026-08-22

### Added

- w3: Adopt workflow.audit + data.sanitize action kits

### Fixed

- akosha: Migrate embeddings.py to delegate to oneiric
- mcp: Wire services through register_akosha_group + initialize hot store
- w3: Close case-sensitive redaction gap for HTTP headers

## [0.10.0] - 2026-08-21

### Added

- akosha: Apply ToolProfile dispatch via mcp-common 0.18.0

### Fixed

- akosha: Mcp_server_lifespan + changepoint_analytics + graceful_shutdown — 22 tests
- akosha: Sync port defaults (2026-08-19)
- akosha: Sync version stamps (2026-08-19)
- akosha: Test_mcp_tool_inventory.py — 3 tests
- akosha: Wire fitness external populate + profile subsets + W0 schema
- docs+code(akosha): fix MCP-tool-hallucination audit findings (2026-08-19)

### Documentation

- akosha: Fix documented-but-not-wired audit findings (2026-08-19)

### Testing

- akosha: Add doc-drift CI guard (2026-08-19)

## [0.9.5] - 2026-08-17

### Added

- akosha: Mirror wave-11 mermaid CI guard from crackerjack

### Fixed

- akosha: Align CLAUDE.md Core Components with actual files
- akosha: Annotate L1 cache as in-process DuckDB in query flow
- akosha: Delete dead sentence-transformers runtime from EmbeddingService
- akosha: Mark real-embedding row as not-used in this process
- akosha: Remove dead embeddings install path from README
- akosha: Remove Redis L2 sidecar from K8s deployment diagram
- akosha: Rename EMB participant to EmbeddingService (mock)
- akosha: Update embedding table to reflect mock-only EmbeddingService
- Rename wave-11 mirror references from 'crackerjack' to 'akosha'

### Documentation

- Add SB push path to Session-Buddy → Akosha ASCII flow
- akosha: Add Contract 5.2 note to Phase 0 sequence diagram
- akosha: Fix 3 README contradictions from wave-1 verifier
- audit: Apply 2026-08-12 drift fixes

### Internal

- gitignore: Add .coverage\* + untrack .coverage-ratchet.json (bodai 2026-08-17)
- gitignore: Ignore docs/archive/test-artifacts/, untrack coverage dumps

## [0.9.4] - 2026-08-12

### Internal

- Adopt coverage-ratchet at 87.62% (baseline)

## [0.9.3] - 2026-08-11

### Fixed

- akosha: Unblock test suite + layered config precedence

## [0.9.2] - 2026-07-27

### Fixed

- storage: Add missing datetime import for pydantic annotations

### Documentation

- readme: Add Bodai Ecosystem Role section

### Internal

- Bump oneiric dep to >=0.16.0
- deps: Bump crackerjack>=0.70.0; remove duplicated validator script
- Normalize LICENSE attribution to Robert Leslie and Wedgwood Web Works
- pyproject: Add [project.scripts] entry for akosha CLI

## [0.9.1] - 2026-07-21

### Added

- Initial akosha plugin manifest + starter commands

### Fixed

- akosha: Move datetime import out of TYPE_CHECKING (Pydantic v2 forward-ref resolution)

### Documentation

- akosha: Apply plan-lifecycle-unification playbook (P7.B)
- plans: Reconcile stale-done items and module-rename drift
- plans: Reconcile stale-done items and module-rename drift
- plans: Reconcile stale-done items and module-rename drift
- plans: Reconcile stale-done items and module-rename drift
- plans: Reconcile stale-done items and module-rename drift
- plans: Tick shipped checkboxes in akosha eventbridge-publisher

### Internal

- akosha: Remove LICENSE (consolidated to root-level LICENSE)
- akosha: Sync uv.lock to pyproject.toml (0.9.0)

## [0.9.0] - 2026-07-14

### Added

- Add EventBridgeConfig Pydantic model
- Add EventBridgePublisher adapter
- eventbridge: Add Akosha analytics-event publisher
- Expose publish_to_eventbridge MCP tool
- settings: Add eventbridge block to akosha.yaml
- Wire EventBridgePublisher at akosha app startup
- Wire publish\_\* into AkoshaWebSocketServer.broadcast\_\*

### Changed

- settings: Migrate AkoshaConfig to OneiricMCPConfig

### Fixed

- mcp: Re-read eventbridge.enabled per call instead of closure capture
- mcp: Return no_publisher status when publisher unwired

### Testing

- eventbridge: Add end-to-end round-trip integration tests
- eventbridge: Drop brittle private-attr assertion in Akosha adapter test
- eventbridge: Fix mid-flight coroutine test to actually drive failure path
- eventbridge: Real Oneiric transport round-trip integration tests
- eventbridge: Resolve ty complaints in Akosha unit tests

### Internal

- lint: Fix ruff complaints introduced by eventbridge module

## [0.8.4] - 2026-07-05

### Fixed

- mcp: Gate analytics tools when service is None + add changepoint analytics

### Internal

- akosha: Migrate [project.optional-dependencies] → [dependency-groups]
- gitignore: Untrack .lycheecache + add \*.backup.json rule

## [0.8.3] - 2026-06-15

### Internal

- gitignore: Add backup file patterns to silence checkpoint tool artifacts
- Untrack and delete 62 historical *.backup/*.bak files

## [0.7.0] - 2026-05-31

### Changed

- Akosha (quality: 66/100) - 2026-05-31 03:53:44

## [0.4.2] - 2026-05-02

### Added

- Delegate MCP auth to mcp_common.auth, keep MCPAuthError backward compat

### Fixed

- Address code quality issues in Akosha MCP auth wrapper
- auth: Remove \_reset_config from __all__ — private helpers not exported

## [0.4.1] - 2026-04-14

### Internal

- repo: Ignore coverage artifacts

## [0.4.0] - 2026-04-03

### Changed

- Update config, core, deps, docs
- Update configuration

### Internal

- Bump version to 0.3.2
- Bump version to 0.3.3

## [0.3.2] - 2026-04-03

### Added

- Add health check tools using mcp-common
- Add PyCharm MCP tools for cross-repo code analysis

### Changed

- Update core, deps

### Internal

- Add archive/backup directories to gitignore
- Update LICENSE copyright to 2026
- Update mcp-common to 0.9.5

## [0.3.1] - 2026-02-17

### Fixed

- **BREAKING:** Default AUTH_ENABLED to false and clean git cache

### Internal

- Remove remaining oneiric_cache file from git

## [0.3.0] - 2026-02-12

### Added

- Add JWT authentication to Akosha WebSocket
- Add TLS/WSS support to Akosha WebSocket server

### Changed

- Update config, core, deps, docs
