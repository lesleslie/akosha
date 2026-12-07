---
status: active
kind: decision
date: 2026-12-06
topic: duckdb-version-policy
---

# duckdb takes stable releases only, on the 2.0.x line

## Context

On 2026-12-06 at 22:56 the akosha MCP server aborted with a native heap
corruption. The crash report names the operator precisely: the frames run
`PhysicalBlockwiseNLJoin::ExecuteInternal` → `CrossProductExecutor::Execute`
→ `ColumnDataCollection::Scan` → `FlatVector::SetData`, on more than one
DuckDB worker thread, and macOS's allocator reported
`nanov2_guard_corruption_detected` (an overflow, detected at the next
allocation) in both `FlatVector::SetData` and
`VectorStringBuffer::CreateBuffer`.

The build in use was `duckdb 2.1.0.dev2611161157`, self-reported as
`v2.1.0-alpha55910`, source commit `6f053d3d8f` (2026-11-16T11:57:47Z).

Three facts make that build the problem rather than the symptom:

1. **The operator had a known defect, fixed seven days later.** Upstream
   commit `20f4fbf399` ("Synchronize blockwise outer-join match flags",
   2026-11-23T14:10:15Z) put a `lock_guard<mutex>` around the shared
   `gstate.right_outer` marker, which the pinned build writes from several
   pipeline threads with no synchronisation at all. The pinned build
   provably predates that fix — `6f053d3d8f` is 2026-11-16, the fix is
   2026-11-23.

2. **The line was abandoned.** The `2.1.0.dev*` builds stop at 2026-11-16;
   upstream went back to `2.0.x.dev` the next day and never published a
   2.1.0 wheel. So no published wheel carries the fix, and the alpha the
   fleet was pinned to could never have received it.

3. **The pin was accidental, not a considered choice.** Oneiric's
   `graph-duckdb-pgq` group declared `duckdb>=1.6.0.dev211` with no upper
   bound, and the repo-wide `prerelease = "allow"` let it float to the
   newest alpha. Akosha's `duckdb>=2.0.0.dev0` did the same. Nothing in
   either spec asked for an alpha.

The rest of the fleet already ran stable `duckdb 2.0.1`, and
mahavishnu's OTel ingester already runs oneiric's `DuckdbHotStore` substrate
on 2.0.1 — so the substrate is proven on the stable line.

## Decision rule

**duckdb takes no pre-releases, and stays on the stable 2.0.x line until
2.1.0 ships with the fix.**

Concretely, in both `akosha/pyproject.toml` and `oneiric/pyproject.toml`:

- the duckdb spec carries an upper bound (`<2.1`), so an alpha cannot be
  selected even when it is the newest build;
- `prerelease-package` carries `duckdb = "disallow"`, so the repo-wide
  `prerelease = "allow"` — which stays, because other packages in both
  locks are pre-releases — cannot adopt one either.

**The two repos must resolve the same duckdb version.** This is the whole
reason the carve-out exists: duckdb is resolved by the *importing* process,
not by the repo that owns the DDL, so a skew between akosha and oneiric
changes how the shared substrate behaves depending on which repo called it.
The skew is silent rather than loud — `result.rowcount` returns the
affected count on 2.x and `-1` on 1.5.6, and `-1` is a number, so nothing
raises.

**A routine `uv lock` must not undo this.** Both carve-outs are durable
half-measures, because `exclude-newer = "7 days"` is a rolling window: once
a pre-release ages past seven days it becomes eligible again. The
`prerelease-package` entry is what says "never", permanently.

## What to do when duckdb 2.1.0 ships

Re-check the operator before lifting the bound. The fix for the crash
(`20f4fbf399`) landed on `main` only — the `v2.0-cyanoptera` release branch
still lacks it as of 2026-12-05, so a 2.0.2 cut from that branch would
**not** carry it. When 2.1.0 ships:

1. confirm `physical_blockwise_nl_join.cpp` in the release has the mutex;
2. lift the `<2.1` bound and drop `duckdb = "disallow"` in both repos;
3. re-lock, and confirm both repos still resolve the same version.

## Diagnosing a recurrence

The crash report named the operator but **not the statement**, because
DuckDB does not log the statement it was running when the process died. A
static sweep of every SQL literal in akosha and oneiric (f-strings included,
parameters bound) produced no plan that uses `BLOCKWISE_NL_JOIN`, so the
trigger is inside DuckDB's own planning and cannot be found by reading the
source.

`akosha.storage.duckdb_query_log` closes that gap for next time: set
`AKOSHA_DUCKDB_QUERY_LOG_DIR` and DuckDB's native `log_query_path` records
every statement **at submission**, so the last line in the log before a
crash is the statement that was in flight. It is off by default — the log
grows without bound and is only wanted while chasing a recurrence.

## Status

Active. Applied 2026-12-06 to `akosha` and `oneiric`. The crash has not
recurred since; the server was restarted on 2.0.1 and reports every feed
healthy with the substrate under load (1000 entities, 233 refresh cycles,
0 errors).
