# Unified pgvector Warm Tier — Design

**Status:** Draft for review
**Date:** 2026-11-17
**Revised:** 2026-12-10 — the twenty-eighth review: the dimension-field
defaults (§7.6) say that *two* of the three move rather than all three,
and the "configured width" clause is scoped to the two fields that are
configured rather than requested; the `PgvectorAdapter` span (§7d.7) ends
at `:706`, not `:715`. Earlier: 2026-12-09 — the one-leg chain, the
per-leg width rule and the model landscape, re-checked against the
fleet-standardisation plan; the space identity moved into the schema
(D4, D5), and the 3-large MTEB figure is carried as a range (64.0–64.1)
because the two fleet documents that cite OpenAI's numbers disagree by
0.1 (§7.6)
**Repos touched:** `akosha` (primary), `oneiric` (adapter + embedding client + settings), `mahavishnu` (adapter fork), `session-buddy` (embedding chain), `crackerjack` (dimension bounds)
**Plan:** `docs/plans/2026-11-17-unified-pgvector-warm-tier.md` (Plan M — supersedes the architecture-first and feed-first plans)
**Supersedes:** the two-warm-store arrangement described in `akosha/mcp/server.py:1941-1943`

______________________________________________________________________

## 1. Intent and why

Akosha's warm tier is written by aging and searched by nothing.

Three facts establish this, all verified against the running system on 2026-11-17:

1. **Almost nothing reads the warm tier.** A repo-wide search finds **four**
   queries against the warm tier's `conversations` table, plus an update
   and a delete: `SELECT COUNT(*)` inside `AgingService.get_migration_stats`
   (`akosha/storage/aging.py:462`), the cold exporter's
   `SELECT … WHERE timestamp < ?` on `self._warm_store.conn`
   (`akosha/storage/cold_exporter.py:373-381`), the warm store's own two
   lookups (`akosha/storage/warm_store.py:185-188`, `:220-223`) and its
   `UPDATE` (`:198`), and the cold exporter's `DELETE`
   (`akosha/storage/cold_exporter.py:453-457`). The store's two lookups and
   its update go away with the store's deletion (plan §2.4); what remains
   is the count, the exporter's select and its delete. **No MCP tool
   searches it**, and `akosha/query/distributed.py` searches the *hot*
   tier. **Corrected 2026-12-09** — §7c had already caught the cold
   exporter; the count of one query was wrong, and the delete went
   unmentioned.
2. **Two warm stores exist.** `AkoshaApplication.warm_store`
   (`akosha/main.py:154`) can be pgvector and is never read. The MCP server's
   `aging_warm_store` (`akosha/mcp/server.py:1947`) is pinned to `duckdb-ssd`
   and is both written (aging) and read (cold export).
3. **The pgvector path is strictly dominated.** As written it stores
   INT8-quantized vectors widened back to float4 — the same bytes as float32 —
   and loses ~1.6% of top-10 recall. The DuckDB backend's `INT8[384]` column
   saves a real 4× on disk. The quantization was a DuckDB storage-format
   decision that becomes a pure loss the moment the tier moves to Postgres.

Meanwhile the current per-shard-collection design multiplies everything:
256 collections, 256 asyncpg pools (one per shard), and 256 IVFFlat indexes
created with `lists=100` — which need roughly 25M rows before they are
useful. The tier has 0 rows.

**The irreversibility.** Aging is a one-way lossy door. In
`AgingService._migrate_batch` (`akosha/storage/aging.py:204-242`) the float32
embedding is quantized to INT8, written to warm, and the hot row is deleted.
The cold tier keeps only a MinHash fingerprint and a one-sentence summary — no
embedding. Once a record ages into the DuckDB warm store, its float32
embedding cannot be recovered.

**That constraint governed the ordering until 2026-11-17, when the operator
retired it.** The fleet does not retain legacy records and does not require
backwards compatibility; records may be lost. The ordering question was only
ever "which records do we sacrifice," and the answer is now *all of them,
freely*. Section 8 is rewritten around what actually binds: the embedding
dimension.

______________________________________________________________________

## 2. Goals

- One warm store. One connection pool. One table. One vector index.
- A warm tier whose records can be searched semantically.
- The aging→cold chain and any query path read and write the *same* store.
- An embedding contract pinned in one place, so a model change is a
  migration rather than a silent dimension mismatch.
- **A fleet-wide embedding standard**: one model, one dimension, one client,
  one vector store technology. The fleet's own brief (2026-11-17) is
  "standardise embeddings, dbs, models and such as much as possible
  throughout the ecosystem for simplicity, standardisation and compatibility
  while still maintaining the flexibility the oneiric adapters give us as far
  as having multiple options available to us."

## 3. Non-goals

- Changing the cold store (R2/S3) or the cold tier's record shape.
- **Moving the hot tier's telemetry tables to Postgres.** `spans_substrate`
  (~362k rows) and `metrics_substrate` (~3.1M rows) are columnar
  observability data with no embedding column; DuckDB is the right tool for
  them and Postgres is not. What standardises is the *vector* store
  technology, not the telemetry store.
- Cross-component shared vector tables. The warm table is Akosha-scoped and
  default-deny (`caller_namespace='akosha'`, `cross_namespace_grant=False`).
- Replacing the OTel span ingestion path or the hot tier's telemetry schema.

## 4. Anti-goals

- Degrading to a different backend while a query path reads another. Today
  `create_warm_store` fails soft to DuckDB; under a unified tier that is a
  silent split brain.
- A second warm store.
- A config key that resolves but is never read (the class of bug that
  produced the `parents[2]` path defect, the `warm:` substrate strip,
  Mahavishnu's dead `embeddings:` YAML block and its dead committed
  `bifrost:` block). **Correction (2026-11-19):** Mahavishnu's
  `observability:` block is **not** in this class — it is read in four
  places, and it holds `tool_enrichment_enabled`, the flag that gates the
  `task_class` producer off. An earlier draft of this document wrongly
  listed it as dead.

______________________________________________________________________

## 5. Decisions

### D1 — One vector store technology: pgvector, halfvec precision

The DuckDB warm tier is retired, not migrated. With legacy retention and
backwards compatibility both out of scope, there is no reason to keep a
second vector store that stores INT8 and cannot do approximate nearest
neighbour search at all. What remains is a single choice of column type:

| Column | Payload bytes/row @ D=1024 | Top-10 recall vs float32 | Verdict |
|---|---|---|---|
| `vector(1024)` | 4096 | 1.0000 | rejected — 2× the bytes for no recall gain |
| **`halfvec(1024)`** | **2048** | **1.0000** | **chosen** |
| INT8 widened to float4 | 4096 | 0.9840 | rejected — same bytes as float32, strictly worse |
| `sparsevec` | n/a | n/a | rejected — different metric, needs its own index |

These are **payload** bytes — 4 per dimension for `float32`, 2 for
`halfvec`. pgvector's stored row is 8 bytes larger: the type is
`{int32 vl_len_; int16 dim; int16 unused; float x[]}`
(`pgvector`'s `vector.h`), so the overhead is the 4-byte varlena header
plus the 4 bytes of `dim` and `unused` — `4 × dimensions + 8`, so
**4,104** at 1024, which is the figure the fleet-standardisation plan
quotes. The two documents measure different things; the comparison here is
payload against payload, and the ratio is the same either way.

Measured on 20,000 unit-norm 384-dim vectors across 200 tight clusters,
recall@10 against exact float32 neighbours:

```
float32  vector/4B              4   -7.90e-09     1.0000     1.0000
halfvec  halfvec/2B             2   -4.16e-09     1.0000     1.0000
INT8 as-float32 (today)         4    2.64e-05     0.9840     1.0000
```

`halfvec` is float16 — 10 explicit mantissa bits, ~4.9e-4 relative
precision — and is half the bytes of float32 with no measurable recall loss.
pgvector 0.8.6 supports `halfvec_cosine_ops` for HNSW (verified against the
live catalog).

**INT8 is removed from the pgvector path entirely**, not converted to
float32: it stores the same bytes as float32 while being strictly less
accurate. The DuckDB warm store's `INT8[384]` column is deleted rather than
widened, because the table it lived in is deleted.

Consequence: `WarmRecord.embedding: list[int]` cannot be the carrier for the
pgvector path. The aging service must hand the raw float32 to the backend and
let the backend choose its representation. This is **not** one model
change. The `WarmRecord` split alone is two — the class is defined twice
(§7a C2) — and D4's space identity adds two fields to **each** of the
four model classes involved: the two `HotRecord` definitions and the two
`WarmRecord` definitions.

**The width in the table header is now D=1024, but the measurement above was
run at 384.** The measurement is per-dimension — it establishes that halfvec's
*relative* precision loss is below the noise floor of recall@10 at that
width — and the conclusion transfers because the comparison is float32 vs
halfvec vs INT8 *at a fixed width*. At D=1024 the float32 reference is
exactly 2× the halfvec column — 4096 against 2048 bytes, per the table
above — and the halfvec mantissa is the same 10 bits.

**What the measurement does not cover is the ANN ranking.** It compared
against *exact* float32 neighbours, over 20,000 vectors at 384 dimensions.
Whether an approximate index returns the same ordering at 1024 dimensions,
and through a tenant filter, is an **assumption to re-verify**, not a
result — and D2's per-tenant predicate on one index makes it a different
question from per-dimension precision.

### D2 — One table, not 256 collections

A single table with `system_id` as an indexed column replaces the
per-shard-collection layout. Shard routing leaves the warm path entirely
(`ShardRouter` remains in use for the hot tier's per-system DuckDB files).

Rejected alternatives:

- **Partition by `system_id`** (LIST/HASH). Restores physical tenant
  isolation, but each partition gets its own index and its own training data
  — the small-index problem returns.
- **Keep per-shard collections.** Preserves the 256-pool and 256-index
  explosion.

Trade-off accepted: tenant isolation becomes a policy (an indexed predicate)
rather than a physical boundary. For a single-tenant internal deployment this
is acceptable; if it is not, D2 must be revisited.

**The filtered ANN path needs `hnsw.iterative_scan`.** D2 puts the tenant
boundary on an indexed predicate over **one** unpartitioned HNSW index, and
the live extension is pgvector 0.8.6. `hnsw.iterative_scan` (0.8.0 and
later) is what lets a filtered query keep scanning until it has filled the
`limit`, and it is **off by default**, so a selective tenant filter returns
short result sets. Turn it on (`relaxed_order` or `strict_order`) — and
check it on a *filtered* query: the unfiltered path is the easy case, and an
index scan in `EXPLAIN` is a plan, not a performance result.

### D3 — HNSW, not IVFFlat

HNSW is the correct index for a tier that starts empty.

- **IVFFlat needs a trained dataset.** With `lists=100` it needs ~100k rows
  before it clusters meaningfully. The Oneiric adapter hardcodes
  `lists=100`; across 256 shards that is ~25M rows. At 1 row the planner
  declines to use the index at all (verified: `Seq Scan` on the live
  `vectors_akosha_warm_shard_001`).
- **HNSW has no data floor.** It works from the first row and degrades
  gracefully.

Parameters come from the **substrate**, which already declares them and
which nothing reads today
(`oneiric/core/substrate_settings.py:120-145`):

| Field | Substrate default | Mahavishnu's fork default |
|---|---|---|
| `warm__hnsw_m` | 16 | 16 |
| `warm__hnsw_ef_construction` | **200** | 64 |
| `warm__hnsw_ef_search` | **64** | 40 |

The substrate's `ef_construction=200` is roughly 3× the build cost of 64 and
produces a materially different index. **The substrate is the source of
truth** — these fields exist precisely so that the warm tier's index
parameters are fleet-wide rather than adapter-local. **This design makes
them live**: the consolidated Oneiric adapter reads them, and the fork's
defaults are deleted with the fork.

**Two defects in the fork's HNSW implementation must not be carried across.**

1. **`ef_search` is applied by a statement that raises.** The fork runs
   `SET LOCAL hnsw.ef_search = $1`
   (`mahavishnu/adapters/pgvector_adapter.py:238`). PostgreSQL's `SET` is a
   utility statement and **does not accept bind parameters** — the portable
   form is `SELECT set_config('hnsw.ef_search', $1, true)`. The fork also
   runs the `SET` on one pooled connection (`:236`) and the query on another
   (`:259`), and `SET LOCAL` outside an explicit transaction is a no-op. The
   configured `ef_search` therefore **never reaches any query**; pgvector's
   built-in default of 40 applies instead, which is coincidentally the same
   number and hides the bug. No test covers it — the suite mocks the
   connection, which structurally cannot catch a SQL syntax error.
2. **`CREATE INDEX IF NOT EXISTS` matches on name only.** Changing `m`,
   `ef_construction` or `lists` in config has **no effect** on an existing
   table; the old definition silently wins with no warning. The consolidated
   adapter must compare the live index definition against the intended one
   and log a mismatch.

**One naming hazard.** The fork names its index `{table}_embedding_hnsw_idx`
(`:635`); Oneiric's names its IVFFlat `{table}_embedding_idx` (`:273`). They
never collide — which means switching a table from Oneiric to the fork
silently leaves **two** ANN indexes on one column, and PostgreSQL's planner
then picks one arbitrarily. The consolidated adapter must use a single index
name derived from the index method.

### D4 — Schema ownership

The table needs columns the Oneiric adapter's fixed schema
(`id TEXT PK, embedding vector(N), metadata JSONB`) cannot express:

```sql
CREATE TABLE akosha_warm (
    id            TEXT PRIMARY KEY,
    embedding     halfvec(<FLEET_EMBEDDING_DIM>),
    system_id     TEXT        NOT NULL,
    summary       TEXT,
    timestamp     TIMESTAMPTZ NOT NULL,
    model         TEXT        NOT NULL,
    space_version TEXT        NOT NULL,
    metadata      JSONB       DEFAULT '{}'::jsonb
);
CREATE INDEX akosha_warm_embedding_hnsw_idx
    ON akosha_warm USING hnsw (embedding halfvec_cosine_ops)
    WITH (m = 16, ef_construction = 200);
CREATE INDEX akosha_warm_timestamp_idx ON akosha_warm (timestamp);
CREATE INDEX akosha_warm_system_id_idx  ON akosha_warm (system_id);
```

**The space identity is in the schema, not only in the contract.** D5
refuses every write on a mismatch of `(model, dimensions, space_version)`,
so the store has to be able to say which space a row belongs to. The width
is already the column's type (`halfvec(<FLEET_EMBEDDING_DIM>)`); the two
new columns carry the other two legs of the triple. Without them the check
has nothing to compare against, and D5's criterion is unimplementable as
written.

**`id` carries the source row's `conversation_id`.** The table replaces
`conversations`, which is keyed on `conversation_id`
(`akosha/storage/warm_store.py:73-77`), and the cold exporter evicts by it
(`DELETE FROM conversations WHERE conversation_id IN (…)`,
`akosha/storage/cold_exporter.py:453-456`). A surrogate `id` would make
every eviction miss: the warm rows would never be deleted, and would be
re-exported on every cold sweep, silently.

**The values a row carries are stamped at production time, by the leg that
produced the vector.** The hot tier's `conversations` table has no model or
space column (`oneiric/adapters/vector/duckdb_hot_store.py:706-714`), and
the producer is the only thing that knows which leg made the vector — in
Akosha the producer generates it in-process
(`akosha/ingestion/bodai_event_subscriber.py:1377`) before the row is
written. So the producer stamps the model's name and the space version
onto the hot row — the width is the column's type — the row carries them
to the warm write, and the warm write compares the **record's** stamped
model and space version, and the width it holds, against the
**contract's** resolved triple (§7.7) and refuses the write on any
difference.

That is what makes the check meaningful rather than a tautology. Filling
the two columns from the contract at warm-write time would make both sides
equal by construction, and the check would prove nothing; stamping at
production time is what lets a row produced under a superseded contract be
detected — a re-embed — instead of silently mixed.

`<FLEET_EMBEDDING_DIM>` is a placeholder, not a literal. The dimension is
resolved from the contract (Section 7.7) at DDL time — **1024**, the width
the fleet has adopted since this sentence was written. It is never written
into a committed file as a number, because a number in a committed file is
a number that will disagree with the contract.
`ef_construction` is 200, the substrate's value, not the fork's 64 (D3).

Real columns, not JSONB extraction, because:

- the cold exporter's `ORDER BY timestamp ASC LIMIT ?` needs an indexable
  timestamp — with JSONB-only metadata that is a seq scan plus sort;
- the per-tenant filter needs an indexable `system_id` — the Oneiric
  adapter's `metadata @> $1::jsonb` has no index at all.

**Where the DDL lives.** The DDL is **owned by Oneiric's `PgvectorAdapter`**,
extended to support `halfvec` and HNSW. Akosha consumes a Oneiric adapter
and never owns SQL. Akosha must not depend on Mahavishnu.

The previous revision of this design said the adapter work should be ported
from Mahavishnu's "superset adapter" because it "is already the base class".
**Both halves of that are wrong.** Mahavishnu's
`mahavishnu/adapters/pgvector_adapter.py` is a standalone 715-line file
whose `PgvectorAdapter` starts at `:143` (imports at `:17-32`) with
**zero** `oneiric` imports — it does not
extend Oneiric's adapter and is not a superset of it. Oneiric's adapter has
**no HNSW at all** (IVFFlat only, `oneiric/adapters/vector/pgvector.py:271-278`),
and Mahavishnu's own design and decision documents assert the opposite
(`mahavishnu/docs/specs/2026-10-14-decision-adapter-category-design.md:617-619`,
`mahavishnu/docs/decisions/2026-10-14-decision-adapter-category.md:116-123`). Those claims
are false and must be corrected before the existing deletion plan is executed —
deleting the fork on that rationale would silently drop HNSW indexing.

What the fork *does* have, and what must not be carried across: HNSW
creation, the `m`/`ef_construction`/`ef_search` knobs, a GIN index on
metadata, and `created_at`/`updated_at`. What it gets wrong and must be
fixed rather than inherited: `ef_search` is applied by
`SET LOCAL hnsw.ef_search = $1`, which PostgreSQL rejects (a utility
statement does not take bind parameters) and which runs on a different pooled
connection from the query (§D3); the configured `ef_search` never reaches a
query at all; JSONB comes back from asyncpg as a `str`, which breaks the
search path in `mahavishnu/ingesters/otel_ingester.py:986` while the GET
path at `:1073-1078` works around it; and `health()` catches bare
`Exception` where Oneiric's catches only `(OSError, RuntimeError)`.

The fork has **no live production caller**: the MCP server constructs
`OtelIngester` without `storage_type` (so DuckDB is always used), and only
`create_otel_ingester()` — reached from examples and tests — honours the
configured `storage_type: "postgresql"`. Its tables (`vectors_otel_traces`)
are almost certainly absent from the live database. That removes the
blast-radius objection to consolidation.

**The sequence is two steps, not one.** Step 1: make the fork a true
subclass of Oneiric's adapter, overriding only what differs, and fix the
defects above — no Oneiric release, no version-pin bump, no change to
Akosha. Step 2: upstream the HNSW DDL into Oneiric's adapter as a separate
release, keeping IVFFlat the default so Akosha's collections are unaffected,
then delete the fork. The version bump is the operator's, per the standing
rule.

### D5 — The embedding contract is `(model, dimensions, space_version)`

Not a dimension. A dimension check cannot distinguish two vector spaces
(Section 7.5), and the fleet has already shipped a chain that admits a
*different model* at the same width — EmbeddingGemma-300M and
`text-embedding-3-large` (requested at `dimensions=768`) are both 768-wide
and are not interchangeable.

Every vector store carries all three values, and every write is refused on a
mismatch of any of them. The constants live in Oneiric
(`FLEET_EMBEDDING_MODEL` / `_DIM` / `_SPACE` / `_SOURCE`, Section 7.7);
each component
mirrors the width with its own module-level `int` so a cross-repo check can
read them without importing across repos.

**Who declares what.** The triple a write is checked against is declared by
the **producer** — the leg that generated the vector names the model, the
width and the space id it produced, and stamps the model and the space
version onto the record (D4); the width is the column's type — and it is
checked against the triple the **contract resolves to** (§7.7). A
right-width vector from the wrong model fails on the model leg; a vector
produced under a stale space fails on the space leg. The store's own columns
record the triple the row was produced under, so the check is not a
tautology: a record produced before a space bump carries the old space id,
the contract resolves the new one, and the write is refused. A check whose
two sides were both read from the contract at write time would prove
nothing.

**A row with no stamp is refused.** The stamp is not optional: a vector
whose space was never observed is the hazard this design exists to remove —
two spaces at one width are not interchangeable, and an unstamped row is
one whose space nobody can name. Rows written between the Phase 0 rebuild
and the Phase 2 columns arrive without one, and they do not age into the
warm tier; the operator's posture — records may be lost — accepts that,
and the alternative (filling the column from the contract at write time) is
the tautology this section rejects.

**The fourth constant is provenance, not identity.** The identity is the
triple `(model, dimensions, space_version)`; `FLEET_EMBEDDING_SOURCE`
names *which leg* produced a vector and does **not** take part in the
mismatch check. Two legs of one model — the pair this design started from,
`openai_gateway` and `openai_direct`, the gateway since retired (§7.8) —
share a model, a width and therefore a space id, and differ only in source.
The set is four and the identity is three, and
saying so matters: a reader who assumes the two sets match will reject a
write that is in fact in the right space.

The table's dimension is **derived** from the resolved embedding dimension,
never hardcoded in Akosha — and the substrate's `embedding__*` knobs are
either wired to this contract or deleted. A knob that resolves but is never
read is the defect class this whole document is about.

### D6 — Failure semantics

`create_warm_store` currently fails soft to DuckDB when the pgvector backend
is unavailable. Under a unified tier that is a split brain: aging writes
DuckDB, queries read pgvector, nothing errors. Under A:

- the backend is selected once, at startup, and the selection is logged;
- if the selected backend cannot initialise, **one** of two behaviours
  applies, and the choice is **explicitly open** — C8 records that three
  documents state it three ways and that one has to be chosen:
  **(i) startup fails loudly**, or **(ii) the whole tier is disabled,
  consistently**. Either way there is no mixed state. This design does not
  pick between them; the operator does.

### D7 — Store-level API, not raw SQL

The aging service and cold exporter currently speak DuckDB SQL against
`warm_store.conn`. Under A they call store methods:

| Method | Replaces |
|---|---|
| `insert_batch(records)` | DuckDB `executemany` |
| `count()` | `SELECT COUNT(*) FROM conversations` |
| `fetch_older_than(cutoff, limit)` | `SELECT ... WHERE timestamp < ? ORDER BY timestamp LIMIT ?` |
| `delete_by_ids(ids)` | `DELETE ... WHERE conversation_id IN (...)` |

`insert_batch` uses asyncpg's **text COPY** — `copy_to_table(format='text')` —
or a halfvec binary codec; it does **not** use `copy_records_to_table`, for
the reason below. The Oneiric adapter's
current `insert` is **one round trip per document**
(`oneiric/adapters/vector/pgvector.py:_write_documents` loops `fetchrow`), so
a 1000-record aging batch would be 1000 round trips through pgbouncer.

**The batch writer has to be able to write a `halfvec`.**
`copy_records_to_table` is **binary COPY only** — "using binary COPY", in
asyncpg's own docstring — so its values go in positionally, in the column's
own binary format, with no per-column cast slot. The working write path
needs exactly that slot: it casts explicitly —
`VALUES ($1, $2::vector, $3::jsonb)`
(`oneiric/adapters/vector/pgvector.py:513-514`). D1/D4 change
the column to `halfvec(N)`, so the adapter has to use
**`copy_to_table(format='text')`** — asyncpg's `copy_to_table` takes a
`format` — or register a halfvec binary codec. A float32 list is not a
`halfvec` value.

______________________________________________________________________

## 6. Operational inventory

### Schema and indexes

- [ ] `halfvec` support in Oneiric's `PgvectorAdapter` (new).
- [ ] HNSW support ported from Mahavishnu's adapter (new).
- [ ] Optional real columns + timestamp/system_id indexes. D4 puts the DDL
  in Oneiric's adapter: **Akosha never owns SQL.** (An earlier draft of
  this line offered "or a table Akosha owns outright (D4)", which
  contradicts D4's own rule and §8.1's "Akosha must not own SQL".)
- [ ] `CREATE EXTENSION IF NOT EXISTS vector` ownership.
- [ ] Drop the 25 orphaned `vectors_akosha_warm_shard_*` tables and the
  `vectors__probe_*` leftover in `akosha_pgvector`.

### Write path

- [ ] `insert_batch` via `copy_to_table(format='text')` — or a halfvec
  binary codec — not per-row `fetchrow`, and **not** via
  `copy_records_to_table`, which is binary COPY and cannot write a
  `halfvec(N)` column (D7).
- [ ] `WarmRecord` carries float32 alongside the INT8 form, or gains a
  float32 sibling (D1).
- [ ] Remove the INT8→float widening in `PgvectorWarmStore.insert`.

### Read path

- [ ] `fetch_older_than` / `delete_by_ids` / `count` on the store (D7).
- [ ] `ColdExporter` and `AgingService` stop touching `.conn`.
- [ ] `PgvectorWarmStore` gains no `.conn` — the DuckDB-shaped surface goes
  away rather than being emulated.

### Connections

- [ ] One pool per process. **Target** `min_size=1`, `max_size` ≈ 5–10. This
  is the intended size, not the current one: O1 measures the adapter
  passing only `{"dsn": ...}` on the DSN path, so asyncpg's defaults
  (`min_size=10, max_size=10`) apply today.
- [ ] pgbouncer `default_pool_size=20` covers both processes.
- [ ] `shard_count` becomes irrelevant to the warm tier; the 16-vs-256
  workaround is retired for this path.

### Configuration

- [ ] `resolve_warm_store_config()` must read the layered config, not bypass
  it. Today `~/.config/akosha/local.yaml`'s `warm:` block is loaded by
  Oneiric (verified) and then discarded twice: by
  `akosha/config.py:_strip_substrate_mapped` and by the resolver's own
  direct file read.
- [ ] Oneiric's `SubstrateSettings.warm__pg_url` default
  (`postgresql+psycopg://user:pass@localhost:5432/oneiric_substrate`)
  must become empty. A default DSN containing `user:pass` satisfies
  `if pg_url:` while pointing nowhere.
- [ ] `PgvectorSettings.dsn` is a plain `str`, not a `SecretStr` — the DSN
  is cleartext in the settings object.
- [ ] `ssl` default is `False`; a non-loopback DSN needs `sslmode=verify-full`
  (asyncpg honours `sslmode` in the DSN).
- [ ] `caller_namespace` / `cross_namespace_grant` stay default-deny and get
  documented.

### Data migration

- [ ] DuckDB warm → pgvector. Trivial today (the DuckDB warm store's
  `conversations` table holds 0 rows — measured 2026-12-09, read-only);
  expensive and lossy after aging has run.
- [ ] INT8 → float conversion can only carry the INT8 values forward.

### Observability

- [ ] A `warm_feed` health check. There is none today. `aging_feed` derives
  from the *hot* count, not the warm store.
- [ ] A warm-tier size gauge on the **served** registry — set
  `akosha_store_size_bytes{tier="warm"}`, which already exists
  (`akosha/observability/prometheus_metrics.py:404-410`) but is never set,
  because `update_store_sizes` (`:441`) has no production caller.
  `cold_store_size_bytes` is the wrong sibling: it sits on
  prometheus_client's default REGISTRY, and `/metrics`
  (`akosha/mcp/server.py:2616`) renders `get_metrics_registry()`.
- [ ] The effective backend is already logged; extend it to report the
  resolved dimension and the table name.

### Backup and restore

- [ ] `pg_dump` of the `akosha_pgvector` database, plus a restore runbook
  that recreates the extension and the indexes.

### Tests

- [ ] A warm-tier e2e: create table → `insert_batch` → search →
  `fetch_older_than` → `delete_by_ids` → close.
- [ ] The pgvector path has no file lock, so tests stop failing while the
  service runs. This is the known pre-existing failure
  (`Could not set lock on file .../hot/hot.db`, PID 72836).

### Cross-repo

- [ ] Oneiric release → version pin bump (operator).
- [ ] The DSN must reach the MCP launchd process (plist / `secrets.env`).

______________________________________________________________________

## 7. The embedding contract (prerequisite, not a warm-tier concern)

The warm table's dimension is fixed at DDL time, so the embedding contract
has to be settled before the table exists. This section was rewritten on
2026-11-17 after three independent reviews plus a fleet-wide survey. The
short version: **the fleet does not have an embedding contract, and the one
the substrate appears to declare is inert.**

### 7.1 The substrate declares a contract; almost nothing reads it

Oneiric's substrate declares five embedding knobs
(`oneiric/core/substrate_settings.py:198-230`). A fleet-wide grep for
readers, excluding the definition file and the tests:

| Field | Default | Production readers |
|---|---|---|
| `embedding__backend` | `"llama_server"` | **0** |
| `embedding__model` | `"nomic-embed-text"` | **1** — session-buddy's `search.embedding_model` default (`session_buddy/settings.py:334`) |
| `embedding__dim` | `384` | **0** |
| `embedding__normalize` | `True` | **0** |
| `warm__embedding_dim` | `384` | **0** |

Three further facts make the declaration actively misleading:

- **There are no validators.** The docstring at `substrate_settings.py:111-113`
  says a mismatch "triggers a hard substrate init error (REQ-WARM-DIM-001)".
  `grep -n "model_validator\|field_validator"` over the 354-line file returns
  nothing. The invariant at `:216-217` — "`embedding__dim` must equal
  `warm__embedding_dim`" — is documentation, not code.
- **The `Literal` omits the legs that actually run.**
  `embedding__backend: Literal["openai", "fastembed", "llama_server"]`
  (`:198`) does not include `minimax` or `model2vec`, which *are* legs of the
  live chain. The substrate's vocabulary and the runtime's vocabulary
  disagree in both directions.
- **Its own defaults are inconsistent.** `embedding__model` defaults to
  `nomic-embed-text` (768-dimensional natively) while `embedding__dim` and
  `warm__embedding_dim` both default to `384`.

The earlier draft of this document said the standardisation would be "a
config change to existing knobs". **That was wrong.** It is a *wiring*
change: the knobs exist, nothing reads them, and the value that is read
(`embedding__model`) does not reach the code that produces vectors.

### 7.2 There is no fleet width constant — there are four widths

The survey plan `session-buddy/docs/plans/2026-11-06-fleet-embedding-width-768.md`
states that the source of truth "should be" a module-level
`FLEET_EMBEDDING_DIM` in `oneiric/adapters/observability/embeddings.py`.
**That constant does not exist.** Each repo declares its own:

| Width | Where |
|---|---|
| **768** | `session_buddy/memory/embedding_dim.py:39`, `session_buddy/reflection/embeddings.py:81` |
| **384** | `akosha/processing/embedding_dim.py:57` (`DEFAULT_DIMENSION`), `oneiric/adapters/observability/settings.py:36`, `oneiric/adapters/vector/duckdb_hot_store.py:350`, `mahavishnu/core/repositories/embeddings.py:79`, `crackerjack/models/semantic_models.py:171` |
| **1536** | `oneiric/adapters/vector/vector_types.py:37` (`VectorBaseSettings.default_dimension`) |
| **1024** | the *upper bound* on **three** Pydantic dimension fields (`le=1024`) — oneiric ×1, mahavishnu ×1, crackerjack ×1. The substrate's two dimension fields are `le=4096`, and the other `le=1024` occurrences cap unrelated quantities (see §7.6) |

**Updated 2026-12-06.** The table is the fleet's state as surveyed on
2026-11-17, and it is unchanged in substance — but two of its rows now
name the fleet's *target* rather than a live value. **1024** is the width
the fleet has since adopted
(`mahavishnu/docs/plans/2026-11-19-fleet-standardisation.md` §1.1), and
**1536** is one of the fleet's retired widths. That is why the repair is
not a matter of raising the `le=1024` caps: they already admit the
target, and the two rows still naming a retired or wrong width are
exactly the two that have to move.

A fourth **occurrence of 384** is hardcoded in a comparison:
`oneiric/adapters/observability/queries.py:55` — `if embedding.shape != (384,):`
— which already rejects the 768 vectors Session-Buddy produces.

### 7.3 The chain is hardcoded, ends in a mock, and cannot reach a provider that requires credentials

`oneiric/adapters/observability/embeddings.py:110-112` probes:

```
llama_cpp → minimax → model2vec → mock
```

- **There is no `openai` leg**, even though `oneiric/adapters/embedding/openai.py`
  ships full `dimensions` support and is exercised only by Oneiric's own
  tests. No fleet component uses it.
- **The `llama_cpp` leg cannot authenticate.** `_encode_llama_cpp`
  (`:391-403`) POSTs `{"model": ..., "input": texts}` with **no headers and
  no `dimensions`**. Pointed at an endpoint that requires credentials, it
  returned `401 virtual_key_required` — measured against the Bifrost
  gateway on 2026-11-17, before that gateway was retired (§7.8) — so the
  probe returns `None` (`oneiric/adapters/observability/embeddings.py:378`,
  `:384`, `:385` — `:277-299` is `_probe_llama_cpp`, which returns `False`)
  and the service silently selects the
  **mock** backend. A system full of meaningless vectors, with no error
  anywhere.
- **The mock is 384** (`embedding_settings.py:67`) — *exactly* the width of
  Akosha's stale `INT8[384]` warm column. The mock's width is why the
  dimension defect was invisible while a local provider was down, and why it
  appeared the moment a real provider came up.

### 7.4 Akosha's hot-store schema width depends on the health of an unrelated service

`akosha/processing/embedding_dim.py:45-50` resolves the width as:

```python
BACKEND_DEFAULT_DIMS = {"mock": 384, "model2vec": 256, "llama_cpp": 768, "minimax": 1024}
```

falling back to `DEFAULT_DIMENSION = 384`. That value is interpolated into
`embedding FLOAT[{self._embedding_dim}]`
(`oneiric/adapters/vector/duckdb_hot_store.py:710`) under
`CREATE TABLE IF NOT EXISTS` (`:706`).

**So the width of a fixed-size DuckDB column is a function of which provider
happened to be reachable at the moment the file was first created.** A later
boot with a different provider finds the column unchanged — DuckDB never
alters it — and every insert then raises
`ValueError: DuckdbHotStore.insert: embedding dim mismatch (expected 384, got 768)`
(`duckdb_hot_store.py:1090-1091`).

**The mitigation was that the scope was small.** Only the `conversations`
table carries an embedding; `spans_substrate` (~362k rows) and
`metrics_substrate` (~3.1M rows) have no embedding column at all. On
2026-11-17 `conversations` held **0 rows**, so rebuilding it at a new
width was close to free. **It no longer does** — the Redis subscriber
writes it (§7d.8), and the running server's `kg_refresh` loop read a full
`query_traces(limit=100)` page out of it on every cycle on 2026-12-06.
The rebuild now discards real rows.

### 7.5 Width is not identity

A dimension check cannot tell you whether two vectors are comparable. The
live Session-Buddy chain proves it:

| Leg | Model | Width | Eligible at 768 |
|---|---|---|---|
| `openai_gateway` | `text-embedding-3-large` (`dimensions=768`) | 768 | ✅ |
| `openai_direct` | `text-embedding-3-large` (`dimensions=768`) | 768 | ✅ |
| `llama_embed` | **EmbeddingGemma-300M** (native) | 768 | ✅ |
| `llama_server` | Qwen3-8B (chat model) | 4096 | ❌ width mismatch |

This table is Session-Buddy's **live** chain: the `openai_gateway` leg is
still in that code (`session_buddy/reflection/embeddings.py:380`), and it
points at a gateway that no longer runs (§7.8). The design of record for
the fleet's warm tier has one leg and no gateway leg at all (§7.7) — this
table is the evidence for why the contract has to name every leg, not a
description of the target.

The model names are read from the source, not from a live call:
`session_buddy/reflection/embeddings.py:107-109` defaults
`_BIFROST_EMBEDDING_MODEL` to `text-embedding-3-large` and `:113-115`
defaults `_OPENAI_EMBEDDING_MODEL` to the same, both requested at
`"dimensions": OPENAI_EMBEDDING_DIM` (`:321-323`, `:337-339`).
`get_embedding_system_info()` (`:538-575`) returns `available`,
`initialized`, `model_dim`, `cache_size`, `active_provider`,
`eligible_providers`, `skipped_providers` and `http_providers` — **no
model field**, so it cannot have produced the model column above. The
widths (768 / 768 / 768 / 4096) are the load-bearing part and they are
correct.
The `llama_embed` leg is a **different model in a different vector space**
serving the **same width**, and it sits *below* the OpenAI legs in the
live chain — whose gateway leg points at a gateway that no longer runs, so
the conditional below describes the chain's shape rather than a reachable
state. If Bifrost is unreachable and no direct OpenAI key is present, the
chain falls to EmbeddingGemma — and every width check passes while the
vectors become mutually incomparable. `text-embedding-3-small` and
`text-embedding-3-large` have a mutual dot product of ≈0.01 for the same
text: different models are never interchangeable, even at equal width.

**The same trap exists inside one model.** `dimensions=768` selects a
*different point on the sphere* than the model's native width —
Matryoshka nesting means the 768-vector is the leading coordinates of the
native vector, renormalised. The model the table above names,
`text-embedding-3-large`, has a native width of 3072 (§7.6).
Vectors produced at different `dimensions` values do not belong in one
index.

**Therefore the contract is `(model, dimensions, space_version)`, not a
dimension.** Every vector store must carry all three, and a write must be
refused on a mismatch of any of them.

### 7.6 The dimension options

OpenAI's own MTEB numbers, from the 25 Jan 2024 launch post (the table is
client-rendered on the live page; the values below are from the 2 Feb 2024
server-rendered capture and are corroborated by the live docs for the
native-dimension column):

| Model | Embedding size | Average MTEB | Cost / 1M tokens |
|---|---|---|---|
| ada-002 | 1536 | 61.0 | $0.10 |
| **text-embedding-3-small** | **512** | **61.6** | **$0.02** |
| **text-embedding-3-small** | **1536** | **62.3** | **$0.02** |
| text-embedding-3-large | 256 | 62.0 | $0.13 |
| text-embedding-3-large | 1024 | 64.1 | $0.13 |
| text-embedding-3-large | 3072 | 64.6 | $0.13 |

**The two fleet documents that cite OpenAI's figures differ by 0.1 on this
cell.** The launch-post table above gives **64.1** for 3-large at 1024; the
fleet-standardisation plan §1.1
(`mahavishnu/docs/plans/2026-11-19-fleet-standardisation.md`) gives **64.0**
for the same cell, attributing both numbers to "OpenAI's own MTEB
evaluation". The advantage of 1024 over 3-small at 1536 is therefore
**+1.8** on the launch-post figure and **+1.7** on the plan's. The two
documents in this repository quote different numbers for the same cell, so
the figure is carried here as a range. Nothing in this section turns on the
0.1: the argument below is that the quality difference is below what the
fleet's corpus can measure, so the width is settled on structure.

**OpenAI has published no MTEB for 768 or for 384 on any `text-embedding-3`
model.** The measured granularities are 512 and 1536 for 3-small, and 256,
1024 and 3072 for 3-large. The "trained granularities" list is community
inference (Supabase), not an OpenAI statement; the API schema itself accepts
any integer ≥ 1 and OpenAI's own example requests `dimensions: 3`.

The options for a fleet standard:

| Option | Model | Dim | MTEB | Storage (fp32 / halfvec) | Local fallback | Assessment |
|---|---|---|---|---|---|---|
| A | 3-small | 1536 | 62.3 (measured) | 6 KB / 3 KB | ❌ none eligible | superseded — 1536 is now one of the fleet's retired widths |
| B | 3-small | 768 | ~61.9–62.1 (*interpolated, not measured*) | 3 KB / 1.5 KB | ✅ EmbeddingGemma | rejected — unmeasured point; the width the existing fleet plan picked |
| **C** | **3-large** | **1024** | **64.0–64.1** (measured) | **4 KB / 2 KB** | ❌ | **CHOSEN (2026-12-06)** — a measured MRL width of 3-large, and the fleet's own decision |
| D | 3-small | 512 | 61.6 (measured) | 2 KB / 1 KB | ❌ | rejected — only 0.6 above ada-002, and throws away most of the reason to prefer 3-small |

**Option A was decided (operator, 2026-11-17) and is superseded.** The
fleet's own decision (`mahavishnu/docs/plans/2026-11-19-fleet-standardisation.md`
§1.1) settles on **option C** — `text-embedding-3-large` at 1024 — and
1536 is now one of the fleet's retired widths. The reason 768 was
originally chosen no longer holds either. The fleet-768 plan justifies its
width by the local tier: nomic-embed-text, bge-base-en-v1.5 and
EmbeddingGemma-300M are all natively 768. The operator has since ruled that
the fleet does not depend on the local llama-server ("due mostly to hardware
limitations, we are not depending on it"). With the local tier retired, 768
is an *unmeasured truncation* kept alive by a constraint that no longer
exists.

Additional reasons for A, and which of them C keeps:

- **It removes a parameter.** At native width the fleet never sends
  `dimensions`, so no component can drift into requesting a different
  truncation of the same model — the §7.5 trap, closed at the source.
  **C does not keep this one.** At 1024 the parameter is back and it is
  load-bearing: the OpenAI leg must send `dimensions: 1024` on every
  request it makes, or the provider answers its native 3072.
- **It makes the chain honest.** At 1024 no local model is width-eligible
  either, so the chain either reaches a real OpenAI endpoint or **fails
  loudly**. That is exactly the operator's stated position, and C keeps
  it.
- **The storage cost is negligible for this fleet.** halfvec(1024) is 2 KB
  per row, and the corpus that would fill it is small. Akosha's
  vector-bearing table is `conversations`, and it is **not** empty: the
  Redis subscriber writes it and the running server's `kg_refresh` loop
  reads a full `query_traces(limit=100)` page back out of it on every
  cycle (§7d.8). The rebuild in §8.2 step 7 therefore discards real rows.

**Is there really an advantage to 1024?** Yes — and the fleet has now
taken it. **The delta needs its baseline named.** Against **option A**
(3-small at 1536) the advantage is a measured +1.7 to +1.8 MTEB and 1 KB
less per row — that is what the table below compares. Against the fleet's
*live* chain it is much smaller: the live width is **3-large at 768**
(§7.5), and interpolating 3-large's MRL curve to 768 gives ≈63.4, so
**768 → 1024 is ≈ +0.6**, not +1.8. The two are not in conflict — they
are deltas from different baselines — and the decision does not turn on
either: the fleet-standardisation plan's §1.1 weighs the same three things
this section does: the quality difference is real, the storage saving is
real, and the token bill at fleet volume is a rounding error ($0.20 at
3-small against $1.30 at 3-large per 10M tokens/month).

| | 3-small @ 1536 | 3-large @ 1024 |
|---|---|---|
| MTEB | 62.3 | **64.0–64.1** (+1.7 to +1.8) |
| Storage, halfvec | 3 KB/row | 2 KB/row |
| Token cost | $0.02/1M | $0.13/1M ($1.30 at 10M tokens/month) |
| Truncation | none — 1536 is 3-small's native width | **yes** — 1024 truncates 3-large's native 3072, so `dimensions: 1024` is sent on every request (§7.7) |
| Model in the fleet | **not** 3-small — Session-Buddy's chain defaults to 3-large at 768 (`session_buddy/reflection/embeddings.py:107-115`, `:81`) | 3-large — the model that chain already names, at 1024 instead of 768 |
| Verdict (2026-12-06) | superseded | **adopted** |

**The migration is cheap and reversible in the way that matters.** The
contract in §7.5 carries `(model, dimensions, space_version)`, so moving to
3-large @ 1024 later is a re-embed plus a column rebuild — not a redesign.
**The decision has moved; the migration has not.** Nothing in the fleet is
at 1024 today — the fleet-standardisation plan's §1.1 records that
Session-Buddy serves 768 and that 1024 is a target rather than a current
state — and every implementation task in Plan M's Phase 0 is still
unchecked, so the `FLEET_EMBEDDING_*` constants of §7.7 do not exist in
Oneiric yet. The move, when it is made, should be driven by a measured
evaluation on the fleet's own corpus (a small labelled query set with
Recall@k), not by an MTEB average, which hides the code-identifier and
exact-term failures that matter for a code-search fleet.

**What the dimension choice does *not* fix.** At the retired 1536,
**three** Pydantic fields capped a dimension at 1024 and would have
rejected the target *at construction time* —
`oneiric/adapters/observability/settings.py:36`,
`mahavishnu/core/repositories/embeddings.py:79` and
`crackerjack/models/semantic_models.py:171`, all
`default=384, ge=128, le=1024` — and
`oneiric/adapters/observability/queries.py:55` hardcodes a `(384,)` shape
gate. The substrate's two dimension fields were never in that set: they
are `le=4096` (`oneiric/core/substrate_settings.py:106-109`
`warm__embedding_dim`, `:211-214` `embedding__dim`), so they never bound
anything at 1536 either. The other `le=1024` occurrences cap unrelated
quantities — `substrate_settings.py:132` (`warm__hnsw_ef_construction`),
`:141` (`warm__hnsw_ef_search`), `:230` (`embedding__batch_size`),
`mahavishnu/core/config.py:1846` (`max_concurrent_sessions`) and `:3340`
(`llamaindex_chunk_overlap`). An earlier draft of this section cited
`mahavishnu/core/config.py:1799` and `:3060`; neither line holds an
`le=1024` field.

**At 1024 the three dimension caps admit the target exactly, so none of
them has to be raised.** What two of them bound is the *configured* width:
a field declared `le=1024` refuses to be constructed at 3072, so a
misconfiguration fails at construction. The third,
`EmbeddingCreate.embedding_dim`
(`mahavishnu/core/repositories/embeddings.py:78-80`), bounds a *request*
width instead — it is the width a caller asks for, not one the fleet
configures. None of the three can reject a *response* —
no Pydantic field inspects a vector the provider returned. Rejecting a
wrong-width vector is the shape gate's job, and the `(384,)` gate at
`oneiric/adapters/observability/queries.py:55` is still wrong and still
part of the work.

Their **defaults** are a separate matter. All three default to `384`,
and the construction-time cross-check against `FLEET_EMBEDDING_DIM`
would then raise on a *default* construction — so **two of the three
defaults move** to the fleet width (`1024`), with the `ge=128` floor
unchanged. `SemanticConfig.embedding_dimension` is the third and keeps
its `384`: all five crackerjack
call sites pass `384` explicitly
(`cli/semantic_handlers.py:39,100,189,257`;
`mcp/tools/semantic_tools.py:566`), and its embedder is a SHA-256 digest
rather than a model output, so there is no fleet width for it to bind.

**The cross-check covers the *configured* widths, not the request model.**
`EmbeddingCreate.embedding_dim` is a request width: its default becomes
the fleet width, but it is not held to `FLEET_EMBEDDING_DIM` at
construction — a request that declares a width the contract does not hold
is refused by the store's space check (D5), not by the model, and the
cross-check applied to it would refuse
`mahavishnu/tests/unit/test_repositories.py:1177-1184`, which builds a
256-wide request. The fields that *are* configured widths —
`OTelStorageSettings.embedding_dimension` and the substrate's — are the
ones the cross-check holds to the contract (plan §0.4).

The **substrate's** two dimension fields — `warm__embedding_dim`
(`substrate_settings.py:106-109`) and `embedding__dim` (`:211-214`) — also
default to `384`, and if either stays wired (plan §0.5) its default
becomes `FLEET_EMBEDDING_DIM` too: `embedding__dim` reaches the store
constructors, so left at 384 it would freeze the warm column at 384
against a 1024 contract — the stale-schema defect of §7.4. The
cross-check is **scoped to the contract's own space**: a tier's width is
its own (§7.9), so a tier leg configured at its own width must not be held
to `FLEET_EMBEDDING_DIM`.

Raising a default also needs the field to *enforce* the width, or the
declared width floats free. `EmbeddingCreate`
(`mahavishnu/core/repositories/embeddings.py:73-86`) has no
`model_validator`: `embedding` is a required `list[float]` (128–1024) and
nothing ties `len(embedding)` to `embedding_dim`, so a
default-constructed request would declare 1024 for any 128–1024-float
vector — and there is no enforcement point for "reject a wrong-width
vector" besides the vector's own length. The default raise comes with a
`len(embedding) == embedding_dim` validator (plan §0.4).

### 7.7 The contract, stated

```python
# oneiric/adapters/observability/embeddings.py
FLEET_EMBEDDING_MODEL   = "text-embedding-3-large"
FLEET_EMBEDDING_DIM     = 1024
FLEET_EMBEDDING_SPACE   = "openai/text-embedding-3-large/v1"   # any change is a new space
FLEET_EMBEDDING_SOURCE  = "openai_direct"                      # the gateway leg is gone
```

**The chain, and the tiers that are not legs of it.**

| # | Leg | Endpoint | Auth | Width | Behaviour |
|---|---|---|---|---|---|
| 1 | `openai_direct` | `https://api.openai.com/v1/embeddings` | `OPENAI_API_KEY` | 1024 — `dimensions: 1024` on every request | the only provider leg |
| 2 | `llama_cpp` | — | — | — | **tier fallback, not provider failover** |
| 3 | `minimax` | — | — | — | **tier fallback, not provider failover** |
| 4 | `model2vec` | — | — | — | **tier fallback, not provider failover** |

The probe order for **this space** is `openai_direct` alone (plan §0.2).
Rows 2–4 are **not** legs of this space and are not probes in its tuple:
`EmbeddingService.initialize()` takes the first responder from **one**
probe tuple and sets **one** backend for the whole space
(`oneiric/adapters/observability/embeddings.py:98-128`), so a local leg
in that tuple is a same-space failover at the wrong width — the §7.5
hazard. A local model or a different provider at any width is a **tier**
in its own collection with the tier encoded in the name (§7.9), and the
fleet standard already says so:
`mahavishnu/docs/plans/2026-11-19-fleet-standardisation.md` §1.1 and §3.2
("llama-server, model2vec and the mock leave the semantic chain";
"Model2Vec (256) and the mock (384) leave the semantic chain"). The mock
is not in the chain at all — it is a startup failure in any tier holding
semantic vectors.

**Two changes, and one of them is not a number.** The width moved to the
fleet's 1024 and the model to `text-embedding-3-large`
(`mahavishnu/docs/plans/2026-11-19-fleet-standardisation.md` §1.1), and
at 1024 the `dimensions` parameter is **mandatory**: 1024 is one of the
MRL widths the provider documents for 3-large rather than its native
width, so a request that omits it returns 3072-wide vectors and the tier
holds two widths under one space id. (§7.6 records that the "trained
granularities" framing is community inference, not an OpenAI statement,
and that the API schema accepts any integer ≥ 1.)

The second change is the leg count. The `openai_gateway` leg is gone
with the Bifrost gateway (retired between 2026-11-29 and 2026-12-06),
and with it the chain's
provider failover: there is no second OpenAI endpoint left to fail over
to. A local model at any width is a **tier** fallback, not a provider
failover, and it belongs in a separate collection with the tier encoded
in the name.

The one kind of provider failover that would have been valid — a second
endpoint serving the *same model*, so the swap is transparent and the
vector space is unchanged — is exactly what the retired gateway leg
provided, and nothing has replaced it. With a single leg there is no
failover left in this space at all.

**The mock is removed from any tier that holds semantic vectors** and
becomes a **startup failure** (see O11 in §7b). The mock is what hid the
original dimension defect; it must not be able to hide the next one.

**Oneiric's existing `OpenAIEmbeddingAdapter`** (`oneiric/adapters/embedding/openai.py`)
already handles `dimensions`, credential resolution and batching. The chain
leg should **reuse** it rather than add a parallel implementation — this is
the fleet-768 plan's central design decision, and it is correct.

### 7.8 The Bifrost side — retired

**The gateway this section verified no longer exists.** Bifrost was
retired **between 2026-11-29 and 2026-12-06**: the launchd job
`ai.bifrost.gateway` is gone, nothing listens on `127.0.0.1:8471`, and
the *installed* plist that bound its runtime was deleted with it
(`mahavishnu/docs/plans/2026-11-28-native-llm-routing-service-implementation.md`,
Tasks 9 and 10 — both still unchecked). **2026-11-27 is not the
retirement date**: it is the date the *clients* were repointed at
`https://api.minimax.io/anthropic`. That plan's §4.1 (`:239-254`) records
the gateway **still serving** on 2026-11-29 — `bifrost-http-0` PID 77793
LISTENING on `127.0.0.1:8471`, `ai.bifrost.gateway` loaded in launchd as
PID 68811.

`config/bifrost/README.md` went with the installed plists, but the repo's
Bifrost artefacts all survive: `config/bifrost/config.template.json`,
`config/launchd/ai.bifrost.gateway.plist`,
`config/launchd/ai.bifrost.cache-sweep.plist`,
`mahavishnu/launchd_templates/ai.bifrost.*.plist`, the whole
`mahavishnu/bifrost/` package and `mahavishnu/cli/bifrost_cli.py` are
**still tracked on mahavishnu's `main`**. Nothing reads them now that no
gateway runs.

So the findings below are a **record of what was true on 2026-11-17**,
not a description of anything that runs today. They are kept because
three of them were the *reason* for the design's shape, and the shape is
still right:

- **The gateway required a virtual key** (`x-bf-vk`); a provider key was
  a hard `401 virtual_key_required`. The design's argument — that a
  failover serving the same model is a transparent swap, so it is the
  only kind of failover that is valid — did not depend on the gateway
  and still holds for whatever replaces it.
- **A wrong virtual key on an embeddings request returned a misleading
  `400 "could not auto resolve a provider"` rather than a 401.** That is
  a property of an error surface, not of the gateway's existence, and
  the "surface the error body verbatim" rule still applies to whichever
  endpoint holds the provider key now.
- **The gateway's semantic-cache plugin could not resolve local or custom
  embedding providers inside its `PreLLMHook`.** A tier fallback and a
  semantic cache cannot share a path — a general fact, and it survives
  the gateway.

What does **not** survive: the allowlist finding (there is no allowlist
left to amend), the `llama-server` provider restriction (the gateway's
provider set went with it), and the live probes. The 2026-11-17 proof
that `text-embedding-3-small` at native 1536 was reachable with no
`dimensions` parameter described the gateway's shape *and* the old
model's shape; neither is the shape being built now.

______________________________________________________________________

### 7.9 The model landscape at 1024

Choosing 1024 is not a bet that only OpenAI can reach it. Several other
providers land on exactly 1024, which means the fleet standard is not
hostage to a single vendor — and, importantly, that a *local* tier at the
same width is possible even though the local tier was retired from the
standard chain.

**OpenAI-API providers that serve 1024**

| Provider | Model | How it reaches 1024 | Price / 1M tok | API shape |
|---|---|---|---|---|
| OpenAI | `text-embedding-3-large` | `dimensions: 1024` (native 3072) | $0.13 | OpenAI |
| **Perplexity** | **`pplx-embed-v1-4b`** | `dimensions: 1024` (range 128–2560) | **$0.03** | OpenAI |
| **Perplexity** | **`pplx-embed-v1-0.6b`** | **caps at 1024** | below the 4b | OpenAI |
| Cohere | `embed-v4.0` | MRL 1024 (256/512/1024/1536) | $0.12 | Cohere-shaped |
| Google | `gemini-embedding-001` | MRL to 1024 (native 3072) | ~$0.025 | Google-shaped |
| Mistral | `codestral-embed` | `output_dimension: 1024` (up to 3072) | $0.15 | **not OpenAI** — the width field is `output_dimension` |
| **MiniMax** | **`embo-01`** | native 1536; **a 1024 truncation is not documented** | ~$0.069 (¥0.5) | **not OpenAI** — `{"texts":[…],"type":"db"\|"query"}`, `type` mandatory |
| Voyage | `voyage-3-large`, `voyage-3.5`, `voyage-4*` | `output_dimension: 1024` — the family's default (2048 / 1024 / 512 / 256) | — | **not OpenAI** — the width field is `output_dimension`, and 1536 is not a Voyage width |

Two of these are directly useful to this fleet:

- **Perplexity `pplx-embed-v1-4b` is OpenAI-compatible at 1024 for $0.03/1M**
  — a drop-in tier behind the direct OpenAI leg, at a price point that is
  still negligible. It is *not* the same model, so it is a **tier
  fallback** (its own collection), never a provider failover. The smaller
  `pplx-embed-v1-0.6b` caps at 1024 — so at the fleet's width it is
  eligible, where at 1536 it was not.
- **MiniMax `embo-01` is natively 1536 and not OpenAI-shaped** — and
  `minimax` is *already a leg* of Oneiric's chain. The fleet's
  `BACKEND_DEFAULT_DIMS` entry says `minimax: 1024`, which does not match
  MiniMax's own documentation for `embo-01`; that is one more reason to
  delete the table rather than extend it. At the fleet's 1024 the leg's
  eligibility is **unproven** rather than merely wrong — the documented
  output is 1536-wide and no truncation is documented. Note also that
  `embo-01` is documented on MiniMax's **China** platform; the
  international pricing page lists only M-series LLMs, so international
  availability must be confirmed before `embo-01` is used as anything
  other than an offline tier.

**Open-weights models at 1024 — the survey below does not carry over**

| Model | Native | MRL? | GGUF? | Notes |
|---|---|---|---|---|
| `gte-Qwen2-1.5B-instruct` | 1536 | **not documented** | yes — several community conversions | Apache-2.0, 32K ctx, `--pooling last`, MTEB 67.16 EN |

`gte-Qwen2-1.5B-instruct` was **the only open-weights model natively 1536
with a llama.cpp-servable GGUF** — and it is natively 1536, not 1024, and
its MRL is not documented, so it cannot reach the fleet's width either.
**Which open-weights model is natively 1024 with a servable GGUF has to
be surveyed again.** The table above is the 1536 survey, and it does not
answer the 1024 question.

The two caveats from the 1536 survey carry over to whatever is chosen:
every GGUF is community-made rather than publisher-published, and
llama.cpp issue #14234 reports ~20% retrieval-quality loss on the
Qwen3-Embedding GGUF path — so a known-answer cosine test against the
HuggingFace reference is mandatory, and it must be re-run after any
llama.cpp upgrade, because quantisation drift and pooling drift are both
silent.

**A fact that settles the width question for any local tier: llama.cpp does
not support the `dimensions` parameter at all.** Issue #25210 is open; the
implementing PR #24898 (`--embd-dimensions`) was closed unmerged. A
`dimensions: 128` request to a 768-dim model returns 768 floats. Any
truncation against a llama.cpp server must be done **client-side** (slice +
renormalise), which is exactly the kind of client-side arithmetic that
produces the "same width, different space" corruption §7.5 describes.

**This is now the binding constraint on the local tier.** The cloud legs
select a trained granularity server-side, at the provider. A local tier
cannot select one at all: it has to be natively 1024. That is a stronger
requirement than the one the 1536 design carried, where a local model
could at least be natively 1536 — and it is why the open-weights survey
has to be redone rather than adjusted.

**So the landscape is:**

- **Cloud, same model, provider failover:** there is none left. The
  gateway leg is gone and the direct OpenAI leg is the only provider
  leg, so there is nothing to fail over to. That was the only valid
  failover, and it went with the second endpoint.
- **Cloud, same width, different model:** Perplexity `pplx-embed-v1-4b`,
  Mistral `codestral-embed`, Cohere `embed-v4.0`. A **tier**, with its own
  collection and its own space id. `embo-01` joins them only if its 1024
  eligibility is confirmed.
- **Local, same width, different model:** **none surveyed.** A **tier** —
  and, as before, the space check is what protects it, not the width
  check.

The fleet standard therefore still has to be a **model**, not a dimension —
which is why §7.7's contract carries `(model, dimensions, space_version)`
and not a width. Whether some open-weights model also satisfies that
contract at 1024 is the open-weights survey's question, and it is open.

______________________________________________________________________

## 7a. Builder-check corrections

A builder check against the design and both plans surfaced eight technical
corrections. All eight are verified against the code; they change the task
lists, not the design's shape.

**C1 — The DuckDB warm store has a second dimension freeze.**
`akosha/storage/warm_store.py:77` hardcodes `embedding INT8[384]` in the
DDL, exactly like the hot store's `FLOAT[N]`. D1's table assumed
`INT8[768]` for the DuckDB backend but no task widens it. With a 768-dim
backend, the DuckDB warm store's `insert_batch` fails on array length even
after the float32 carrier change — which makes "fall back to the DuckDB
backend" an incoherent rollback. **Either the DuckDB warm store is widened
to the fleet dim, or it is retired and the pgvector backend is the only
one.** This is a decision, not a task.

**C2 — There are two `WarmRecord` classes.**
`akosha/models/__init__.py:46` (what `aging.py` imports) and
`akosha/storage/models.py:43` (what `akosha/storage/__init__.py`
re-exports). Both declare `embedding: list[int]` INT8[384]; they differ in
`metadata` and in the extra fields. D1 calls this "the one model change
this design requires" — it is two, and the split has to be resolved before
the carrier can change.

**C3 — The Oneiric adapter cannot express D4's schema.**
`create_collection` hardcodes `embedding vector({dimension})` and an
`ivfflat` index (`oneiric/adapters/vector/pgvector.py:263-278`), and
`_write_documents` hardcodes `$2::vector` (`:514`, inside the
`statement = f"""` opened at `:512`). It has no notion of
`halfvec`, typed columns, or `copy_records_to_table`. Two further wrinkles:

- Collection names get the `collection_prefix` (default `"vectors_"`,
  `:39`, `:462-465`), so a collection named `akosha_warm` becomes
  `public.vectors_akosha_warm`. The final table name — and therefore the
  orphaned-table cleanup list — depends on this.
- The only filter mechanism is `metadata @> $2::jsonb` (`:149`). A real
  indexed `system_id` column needs a **column-predicate API** the adapter
  does not have. Either the store duplicates `system_id` into JSONB (which
  defeats D2/D4's rationale) or the Oneiric port grows a new API.

So "port into Oneiric" is an **API design**, not three bounded changes.
That is the largest structural fork in the plan and it needs answering
before either plan's phase structure is final.

**C4 — Making the resolver read the layered config is a behaviour flip.**
Today `AkoshaConfig.warm.backend` reads the substrate (`"pgvector"`) while
`resolve_warm_store_config()["backend"]` reads the repo YAML
(`"duckdb-ssd"`). T5.1 makes them agree — and the XDG overlay says
`pgvector`. Against today's `PgvectorWarmStore`, which has neither
`insert_batch` nor `.conn`, that **breaks aging outright the moment it
lands**. T5.1 must not land before the unified store exists; this is a hard
ordering constraint, not a preference.

**C5 — The Redis backlog needs `XAUTOCLAIM`, not a restart.**
`XREADGROUP ... >` returns only entries never delivered to any consumer.
The group's lag is 0 and the 660 pending entries live in its PEL, attached
to the leaked per-uuid consumer names. A restart reads only *new* messages.
Replaying the 660 requires `XAUTOCLAIM`/`XCLAIM` or reading the consumer's
own PEL with id `0` — the code has neither. Separately: `XGROUP DELCONSUMER` per consumer preserves the group's position, while `XGROUP DESTROY` + recreate resets it and re-delivers the whole stream. The choice
decides whether the drain is 660 rows or 13,281.

**C6 — Rebuilding the hot store is a data operation, and the file holds
more than `conversations`.**
`hot.db` also carries `spans_substrate`, `metrics_substrate`,
`_akosha_otel_receiver_state` (the OTLP receiver's resume watermark) and
`_dlq_rows` (`oneiric/adapters/vector/duckdb_hot_store.py:78,181,313,324`),
plus Akosha's own `code_graphs` (`akosha/storage/hot_store.py:362`
`initialize_code_graphs_table`, `:369` `_create_code_graphs_schema`).
The DDL uses `CREATE TABLE IF NOT EXISTS` with the dimension interpolated at
construction (`:699`, `:619-620`), so a process booting at 768 against an
existing file does **not** change the column — the insert fails with an
opaque DuckDB array-length conversion error instead of the friendly
`ValueError`. Deleting the file loses the receiver watermark and re-triggers
a full span re-ingest. The rebuild needs a named procedure: delete the
file, `CREATE TABLE ... AS SELECT` into a new table, or a column-type
migration.

**C7 — The store-level API's semantics are not yet specified, and the two
backends will diverge.** Four open contracts:

- **Timezone.** The DuckDB warm column is a naive `TIMESTAMP`; both
  `AgingService` and `ColdExporter` deliberately normalise to naive UTC,
  with an explicit comment about the 8-hour Pacific-time error from binding
  an aware value (`akosha/storage/aging.py:74-82`;
  `akosha/storage/cold_exporter.py:65-82`). The proposed pgvector column is
  `TIMESTAMPTZ`. `fetch_older_than` must state one contract or the cold
  exporter's 90-day boundary moves by the session's local offset.
- **Duplicates.** `copy_records_to_table` has no `ON CONFLICT`, so one
  repeated `conversation_id` fails the entire COPY, where the DuckDB
  `executemany` path fails per row. Re-running aging over an already-aged
  row changes from partial to total loss.
- **Count scope.** `AgingService.get_migration_stats` returns
  `{"hot_records", "warm_records"}` from two stores. A protocol method
  named `count()` that means "rows in this store" has to be reconciled with
  that.
- **The carrier.** C2.

**C8 — The failure contract is stated three different ways.** D6 and the
anti-goals say *fail loud, never degrade to a different backend*. Plan A's
T4.4 says *the tier is disabled as a whole*. Plan A's Phase 3 Integration
Contract says *fall back to the DuckDB backend for the whole tier*. Per C1
the DuckDB fallback is not viable at the fleet width anyway. One behaviour
has to be chosen — D6 now frames that as an explicitly open choice for the
operator, and §12 lists it — and it decides whether `create_warm_store`'s
existing fail-soft (`akosha/storage/__init__.py:305`; `:276-300` is
`effective_warm_backend`) survives, dies, or becomes a "disable the tier"
path.

______________________________________________________________________

## 7b. Ops-review corrections

An operational review of both plans took read-only measurements of the live
machine and found thirteen more defects. All are verified.

**O1 — The adapter's pool is 10× bigger than documented.**
`PgvectorAdapter._connection_kwargs` returns **only** `{"dsn": ...}` when a
DSN is set (`oneiric/adapters/vector/pgvector.py:351-368`), so asyncpg's
defaults apply — `min_size=10, max_size=10` — not the `min_size=1` the
`PgvectorWarmStore` docstring claims. 256 shards × 10 = **2,560
connections** against pgbouncer's `default_pool_size=20`.
`statement_timeout_ms` is also silently ignored on the DSN path. This is
the real version of the connection bomb, and it is worse than the design
assumed.

**O2 — Changing the index type is a silent no-op.**
`create_collection` uses `CREATE INDEX IF NOT EXISTS {table_name}_embedding_idx`
(`pgvector.py:270-279`). The IVFFlat and HNSW DDL share that name, so
switching the method makes the new statement a no-op and **the old IVFFlat
index survives**. The adapter logs "hnsw"; the planner uses ivfflat.
Visible only in `pg_indexes`. The port must drop the index explicitly or
use a distinct name.

**O3 — `hot.db` is 3.6 GiB and holds more than `conversations`.**
Measured 2026-12-06: 3,885,772,800 bytes at
`~/Library/Application Support/akosha/hot/hot.db`, plus a ~7.4 MB WAL.
(An earlier draft of this observation said 894 MB, and the plan said
853 MB; both understate the file roughly 4.5×.) It carries
`spans_substrate` (the OTLP receiver's 14.5k batches),
`metrics_substrate`, `_akosha_otel_receiver_state` (the receiver's resume
watermark), `_dlq_rows`, and Akosha's `code_graphs` (24 repos). **A naive
`rm hot.db` destroys the OTel span history and the code-graph index** —
neither of which is in either plan's scope. `hot.db` and `hot.db.wal` must
be copied **together** (or `EXPORT DATABASE`), and the copy must be
verified open before the original is touched. Deleting the db but leaving
the WAL yields "WAL file exists but the database file is missing" and a
restart storm.

**O4 — `CREATE TABLE IF NOT EXISTS` never alters.** Editing the DuckDB DDL
alone does nothing to an existing `hot.db` or `warm.db`. A "rebuild" that
forgets to delete the file is a silent no-op, and the dimension error
returns verbatim — reading like "the rebuild didn't work" rather than "the
rebuild produced the wrong schema".

**O5 — `/health` returns HTTP 200 with four empty feeds.**
`http_ok = (worst_severity < 2) and not infra_failure` and `warming_up` is
severity 1 (`akosha/mcp/server.py:304`). **Every gate in either plan must
assert `entities_count`, never the HTTP status.** A gate written as "the
service is healthy" passes on a completely empty system.

**O6 — The split-brain warm store is live today.**
`AkoshaApplication.warm_store` (`akosha/main.py:240-266`) and the MCP
server's `aging_warm_store` (`akosha/mcp/server.py:1947`) are two objects
built from two config paths. A pgvector warm tier can be fully live, fully
green, and **never receive a single record**, because the aging service
writes to a DuckDB file on a different path while a `warm_feed` reads the
pgvector table. The gates must assert **store identity** — log and assert
`warm_store.backend` and `warm_store.table` at startup, and carry the same
identifiers in every aging-cycle log line.

**O7 — `aging_feed.entities_count` counts rows still in HOT.**
(`akosha/mcp/server.py:892` `_aging_feed_state`) It goes **down** as aging
works and can never report the warm tier's size. `cold_store_size_bytes`
is the only warm-adjacent gauge and it measures the cold tier. A
`warm_feed` is required, not optional.

**O8 — the DSN is already on the machine and already discarded.**
`~/.config/akosha/local.yaml` already carries
`warm: {backend: pgvector, pg_url: postgresql://…/akosha_pgvector}`. It
has no effect because it is stripped twice (Section 5, D5). The plist sets
only `AKOSHA_OTLP_ENDPOINT`, `AKOSHA_TOOL_PROFILE`, `MCP_PORT` and `PATH` —
**it does not source `~/.config/secrets.env`**, and neither does
`launch_with_healthcheck.sh`. A DSN added to `secrets.env` today reaches
nothing.

**O9 — `XGROUP DELCONSUMER` orphans pending entries invisibly.**
It does not return the PEL entries to the group; it strands them under a
deleted consumer, and `XPENDING` then reads **0** — so the loss looks like
a clean drain. The order must be: fix the leak, **XAUTOCLAIM the 660
pending entries first**, then delete the dead consumers in pages. Do not
`XGROUP DESTROY` — that loses the pending entries and the group's position
outright. This is a general Redis fact and it stands. **The 660 figure is
the 2026-11-17 measurement** — the raw `XINFO` in §7d.12 reports
`pending: 660`, and the 659 this section previously carried was a
transcription of it; measured again on 2026-12-06 the group holds
**1 consumer and 0 pending entries**, so there is nothing to reclaim today.

**O10 — the subscriber's insert path costs three statements per message.**
The record insert, `_update_watermark`'s `DELETE FROM conversations WHERE conversation_id = '__bodai_subscriber_watermark__'`, then a second insert
of the zero-vector watermark row. All serialized on the MCP server's event
loop, each autocommitting to the WAL, and the watermark churn runs on
**every** message, defeating batching. There is no batch path: the
subscriber calls `generate_embedding` once per message, serially. 13,281
messages ≈ 39,843 serialized DuckDB statements, delivered in 1–3 ms slices
that each look individually fine while the event loop is blocked.

**O11 — the mock must never reach the hot store.**
The fallback is deterministic, local, and has no rate limit, so it absorbs
a backlog at full speed and fills the tier with noise. The moment bifrost
gets credits, the identical code path becomes a 13,281-request burst
against a metered API. The mock must be a **startup** failure, not a
per-request fallback, whenever the tier is meant to hold semantic vectors.
*(Measured 2026-11-17; the gateway that burst would have run against was
retired between 2026-11-29 and 2026-12-06 — §7.8 — so that route is
gone, but the mock's danger stands.)*

**O12 — never pad a vector to the canonical width.** Zero-padding a
narrower vector contributes zero components that dilute cosine by
`sqrt(w / fleet_width)`: for the pair this fleet used before the contract
moved, `sqrt(384/768) ≈ 0.707` — a 29% systematic score deflation that
would silently break every absolute similarity threshold ever set. At the
fleet's current width the live pair is 768 → 1024:
`sqrt(768/1024) ≈ 0.866`, a 13% deflation (the plan's conventions, above
its Phase 0). Re-embed from source
text instead.

**O13 — Plan B's Phase 4 retention sweep is a trap.**
It is framed as "keep the window long enough that nothing is swept" or
"accept the loss knowingly". The first means unbounded growth; the second
means destroying exactly the float32 originals the plan exists to preserve.
Bound the hot tier by **size, not age** — the risk is volume (the OTel
span rate is ~17k rows/day), and a size cap bounds disk without touching
the newest rows.

______________________________________________________________________

## 7c. Adversarial-review corrections

A hostile audit attacked the design's load-bearing claims directly. Six
corrections survive verification.

**A1 — Porting Mahavishnu's adapter over Oneiric's would DROP the
namespace ACL.** Oneiric's `PgvectorAdapter` enforces
`caller_namespace` / `cross_namespace_grant` (default-deny —
`oneiric/adapters/vector/pgvector.py:48-62`, enforced at `:386-439`).
Mahavishnu's adapter has **zero** occurrences of either field (verified).
Mahavishnu's adapter also lacks write batching — its `insert` has the same
per-document `fetchrow` loop. So D4's own security sentence depends on
Oneiric's adapter, and the port must be *into* Oneiric, never *over* it.

**A2 — `ef_search` has never been applied to a query.**
Mahavishnu's `ef_search=40` (`mahavishnu/adapters/pgvector_adapter.py:59`)
is defined but never read. The `SET LOCAL hnsw.ef_search = $1` path
(`:236-238`) is broken twice over: PostgreSQL's `SET` does not accept bind
parameters, and the `SET` runs on one pooled connection while the query
runs on another (`:259-260`). The design cited 40 as a "validated"
default; it is a dead field. The substrate's
`warm__hnsw_ef_search=64` is the only value with any claim to being
intended.

**A3 — `ivfflat_lists` is a setting, not a hardcoded value.**
`ivfflat_lists: int = Field(default=100, ge=1)`
(`oneiric/adapters/vector/pgvector.py:43-47`). What is hardcoded is the
index *method* — the adapter creates **only** ivfflat; there is no `hnsw`
string in the file. The design's "hardcodes `lists=100`" overstated.

**A4 — the read side of the dimension mismatch is broken too.**
`akosha.err` carries `search_all_systems: hot_store query failed: HotStore.search_similar: query dim mismatch (expected 384, got 768)`. The
plans discuss the hot store as a write-side schema change and never
mention that the search path fails on the same stale dimension.

**A5 — the running system is not running the committed configuration.**
The committed plist sets `AKOSHA_OTLP_ENDPOINT = http://127.0.0.1:4318/v1/traces`;
the running poller uses `http://127.0.0.1:14318/v1/traces`. The running
PID is the one this design cites, so its "all verified against the running
system" claim was verified against a system whose effective config no
longer matches the repo's committed plist. The source of the override was
not traced.

**A6 — `PgvectorWarmStore.search_similar` has no caller anywhere.** The
only calls to `warm_store.insert` / `insert_batch` anywhere in the repo
are inside `AgingService` (`akosha/storage/aging.py:125`, `:238`).
`warm_store.search_similar` has none. The pgvector warm store's search
path is dead code — which is consistent with the design's own "almost
nothing reads the warm tier" (the cold exporter reads and deletes, and no
MCP tool searches), and with D7's `fetch_older_than` being required only by
the cold exporter.

**One consistency correction, and it is closed.** The design's §1
"Nothing reads the warm tier" contradicted D7, which lists
`fetch_older_than` as replacing the cold exporter's
`SELECT … WHERE timestamp < ?` (`akosha/storage/cold_exporter.py:373-381`).
The cold exporter is a reader *and* a deleter.

**Done 2026-12-09**: both halves of this section are now closed. D1's
table header mixing is corrected — the header reads "Bytes/row @
D=1024" (D1) and the measurement note records that the measurement ran at
384 and transfers per-dimension (D1). §1's count of one query is
corrected too: §1 now reads "almost nothing reads the warm tier", names
the two queries and the one delete that touch the table, and says which
section caught it.

**On the pgvector version.** The **live server** reports
`extversion = 0.8.6` for the `vector` extension (queried from the running
instance), and the live catalog exposes `halfvec_cosine_ops` for HNSW
alongside `vector_cosine_ops`, `bit_hamming_ops` and
`sparsevec_cosine_ops`. The Homebrew extension *files* on disk report
different default versions in different paths, so the live server's
reported version is the one that governs.

______________________________________________________________________

## 7d. Was the current arrangement optimal for the tasks?

**No — and the reason is structural, not accidental.** Each component was
individually reasonable and the composition was never sound. The evidence:

### 7d.1 The hot store's schema width depends on the health of an unrelated service

`CREATE TABLE IF NOT EXISTS conversations (embedding FLOAT[N])` with `N`
resolved from whichever provider happened to be reachable at the moment the
file was first created (§7.4). A fixed-size column whose width is a function
of runtime network state is not a design; it is a lottery. The
fail-loud `ValueError` on a later mismatch is the *good* outcome — the bad
outcome is a boot that silently succeeds with the wrong width.

### 7d.2 The fallback that hid the defect was also the wrong width

The mock's 384 dimensions exactly matched Akosha's stale `INT8[384]` warm
column. So the system was **self-consistent while broken**: with no provider
reachable, every component agreed on 384, and the aging path failed for a
*different* reason (the `ConversionException` on a 768-wide vector) that
looked like a schema bug rather than a provider-health bug.

The mock was never a safe fallback. It was a **width-compatible lie** that
made every downstream width check pass while the vectors were meaningless.

### 7d.3 The chain could not reach the provider the fleet had standardised on

*(Measured 2026-11-17.)* Oneiric's chain has no `openai` leg; the
`llama_cpp` leg sends no auth header and no `dimensions`; pointing it at
Bifrost returns 401 and falls through to the mock (§7.3). The fleet's
chosen provider — OpenAI via Bifrost — was **unreachable through the only
embedding client in the fleet**, and the failure was silent.

**The provider has changed since.** As of 2026-12-06 the fleet's standard
is `text-embedding-3-large` at 1024, reached through `openai_direct` at
`api.openai.com` — one leg, no gateway failover (§7.7) — and the gateway
this section measures was retired between 2026-11-29 and 2026-12-06
(§7.8). What is measured here is the arrangement of 2026-11-17, kept
because it is the diagnosis the rebuild answers.

### 7d.4 The width check was necessary but not sufficient

A chain that checks only width admits a different model at the same width
(§7.5). The live Session-Buddy chain does exactly that today. Every
dimension assertion in the fleet would pass while the vectors from two
different spaces share a table.

### 7d.5 The declared contract was inert, and its own defaults were wrong

Five substrate knobs, one production reader, no validators, a `Literal` that
omits the legs that actually run, and a model default (nomic-embed-text,
768\) that contradicts its dimension default (384) (§7.1). A contract that
resolves but is never read is worse than no contract, because it looks like
one in every review.

### 7d.6 There were four widths, one of them hardcoded in a comparison

768, 384, 1536 and a 1024 ceiling on three dimension fields, plus
`if embedding.shape != (384,)` in
the query path (§7.2). Nothing reconciled them. (The substrate's own two
dimension fields were capped at 4096, not 1024 — §7.6.)

### 7d.7 Two independent pgvector implementations, neither a subclass of the other

Mahavishnu's `PgvectorAdapter` — `:143-706` in a standalone 715-line file
(the file's last seven lines, `:709-715`, are the module-level `__all__`)
— claims in its own docstring to "extend Oneiric's PgvectorAdapter to
support HNSW". It does not — it is a standalone class with **zero**
`oneiric` imports (`pgvector_adapter.py:143`, imports at `:17-32`). Meanwhile Oneiric's adapter has **no HNSW at all**
(IVFFlat only, `:271-278`), and Mahavishnu's own design and decision
documents assert the opposite ("Oneiric's class supports HNSW per the
verified source" — `mahavishnu/docs/specs/2026-10-14-decision-adapter-category-design.md:617-619`).

**Deleting the fork on that stated rationale would silently drop HNSW
indexing from Mahavishnu's OTel path.** That claim is false and must be
corrected before anyone acts on the existing plan.

### 7d.8 The aging path had no source table — and now has one

This was the sharpest finding, and it was a configuration fact rather than
a code defect. **It has since been resolved by the running system.** The
table below is the 2026-11-17 state; the correction follows it.

| Table | Written by | Rows (2026-11-17) | Read by |
|---|---|---|---|
| `spans_substrate` | the OTLP receiver on `:4318` (alive) | ~362,644 | the health aggregator |
| `metrics_substrate` | the same receiver | ~3,100,000 | the metrics feeds |
| **`conversations`** | **nothing** | **0** | **`AgingService`** |

**Corrected 2026-12-06.** `conversations` now has a writer and rows. The
Redis subscriber indexes `bodai.hooks.post-tool-use` envelopes into it —
`akosha/ingestion/bodai_event_subscriber.py:74-76` (`INDEXED_CHANNELS`
includes the hook channel), `:1361` (`_index_envelope`) and `:1403` (the
hook-channel content branch) — and the running server's `kg_refresh` loop
reads a full `query_traces(limit=100)` page back out on every cycle
(`akosha.err`, 2026-12-06: `kg_refresh: cycle=… rows=100 entities=1 edges=0`, with no `rows=0` cycle in the recent log). The `/health`
`local_traces_feed.entities_count` read 1000, which is
`len(await hot_store.query_traces(limit=1000))` over `FROM conversations`
— that figure is the source-fidelity review's 2026-12-06 measurement and
could not be re-read for this pass, because `/health` was timing out.

Everything below describes the 2026-11-17 state and is kept because it is
the reason the design has the shape it has.

**The two tables are separate by design, and the separation is correct.** The
DDL makes the intent unambiguous:

| | `spans_substrate` | `conversations` |
|---|---|---|
| Key | `span_id` PK, `trace_id`, `parent_span_id` | `conversation_id` PK, `system_id` |
| Payload | `attributes JSON`, `events JSON`, `resource JSON` | `content TEXT`, `content_hash VARCHAR` |
| **Embedding** | **none** | **`embedding FLOAT[N]`** + an HNSW index |
| Enrichment columns | `task_class`, `selector`, `outcome`, `duration_ms`, `latency_ms`, `gen_ai_provider_name`, `gen_ai_request_model`, `gen_ai_usage_input_tokens`, `gen_ai_usage_cost`, `status_code`, `status_message` | none — enrichment lives in `metadata JSON` |
| Time | `start_time_unix_nano`, `end_time_unix_nano`, `received_at_unix_nano` | `timestamp`, `uploaded_at` |
| Written by | the OTLP receiver | the event subscriber and the Session-Buddy tools |
| Read by | the health aggregator, span queries | the knowledge graph refresh, aging, semantic search |

So: **`spans_substrate` is machine telemetry — richly enriched, never
embedded. `conversations` is the semantic corpus — embedded, vector-indexed,
and the input to the knowledge graph, the aging chain and the cold tier.**
The operator's recollection is right: `conversations` was designed to be the
collective corpus that every session store pushes to, and the knowledge
graph's own health feed names that path explicitly
(`"source_producer": "event_subscriber (Redis bodai:events -> conversations)"`).

**The separation is intact; the `conversations` side was never connected.**

Note also that `spans_substrate` has `task_class` as a **real indexed
column** (`idx_spans_selector_task_class_outcome`), alongside `selector`,
`outcome` and `duration_ms` — the exact fields Mahavishnu's enricher
produces. The schema was built for the enriched spans; the arriving spans
simply do not carry the attributes. That is a producer-side gap, not a
schema gap.

`settings/akosha.yaml:228` sets `otel.receiver.trace_ingester_poller: false`.
The `OtelTraceIngester` was the only writer of `conversations`
(`akosha/ingestion/otel_ingester.py:444` → `hot_store.insert(record)`), and
it is disabled by configuration — deliberately, in the PR-A8 migration that
re-pointed the health feeds at the receiver. The server's own comment says
it: *"the poller's cycles_total kept climbing while it ingested nothing at
all"* (`akosha/mcp/server.py:646-647`).

Worse, the poller could not have worked as written. It POSTs an **empty**
`resourceSpans` envelope and expects the receiver to **return the spans it
holds** (`otel_ingester.py:258-265`) — but it was pointed at
`http://127.0.0.1:4318/v1/traces`, which is *Akosha's own export-only
receiver*. A standard OTLP/HTTP receiver accepts spans and returns an empty
`ExportTraceServiceResponse`; it does not serve them back.

**So the unified pgvector warm tier, as designed in 2026-11-17, would have
been a tier with no input.** Neither plan contained a writer for
`conversations`, and both plans' verification gates asserted on
`mcp_tool_call_feed.entities_count`, which reads `spans_substrate` — the
wrong table. **The input now exists** (see the correction at the top of
this section); the wrong-table gate is still a defect and is fixed in §10.

**The live health endpoint confirms it, and widens the blast radius.** Read
from the running server on `:8682` (2026-11-17, akosha-mcp 0.27.0, 22.8h
uptime, top-level `status: "warming_up"`):

| Feed | entities | errors | cycles | Its actual source |
|---|---|---|---|---|
| `mcp_tool_call_feed` | **0** | 0 | 16,365 | `spans_substrate(task_class='mcp_tool_call')` |
| `local_traces_feed` | **0** | 0 | 17,687 | `hot_store.query_traces` → **`FROM conversations`** |
| `aging_feed` | **0** | 0 | 23 | `AgingService.migrate_hot_to_warm(task_class='mcp_tool_call')` → **`conversations`** |
| `knowledge_graph_feed` | **0** | 0 | 1,322 | **`event_subscriber (Redis bodai:events → conversations)`** — `source_producer_running: false` |
| `code_graphs_feed` | 24 | 0 | 1 | the 24 indexed repos |
| `metrics_feed` | 1000 | 0 | 1 | `metrics_substrate` (OTLP MetricsService receiver) |
| `skills_signer` | 1 | 0 | 1 | — |

**This table is the 2026-11-17 snapshot and `local_traces_feed` is no
longer 0.** On 2026-12-06 the source-fidelity review read
`local_traces_feed.entities_count: 1000` from the live `/health`, and the
`kg_refresh` loop's own log lines show `rows=100` per cycle out of
`conversations`. The other three empty feeds are unchanged in cause:
`mcp_tool_call_feed` still has no `task_class` producer.

**Three of the four empty feeds trace to `conversations` having no writer.**
`local_traces_feed`'s own `source` string claims it aggregates
`hot_store.query_traces` **plus** `spans_substrate`, but its count is
computed *only* from `query_traces`
(`akosha/mcp/server.py:759`, `len(await hot_store.query_traces(limit=1000))`),
and `query_traces` reads **`FROM conversations`**
(`akosha/storage/hot_store.py:335`, and `:343` on the unfiltered branch).
The `spans_substrate` half of the label is not reflected in the count. The
count is also wrapped in `with suppress(Exception)` (`server.py:757`), so a
raised query would read as zero rather than as an error.

The fourth, `mcp_tool_call_feed`, is empty for the separate reason already
established: no arriving span carries `task_class`.

**And the knowledge graph names its dead producer explicitly:**
`"source_producer": "event_subscriber (Redis bodai:events -> conversations)"`,
`"source_producer_running": false`, `"refresh_task_running": true`. That is
the intended architecture — Redis `bodai:events` → `conversations` →
knowledge graph → aging → warm tier → cold tier — and it is severed at the
first hop. The subscriber's own log shows why:

```
akosha.bodai_subscriber: xreadgroup error: Timeout reading from localhost:6379
akosha.bodai_subscriber.fallback_to_poll: xgroup_create failed: Timeout
```

**3,021 timeouts** in `akosha.err`. Live Redis on 2026-11-17 confirmed the
cause — the consumer group `akosha-tool-invocation-indexers` held
**405,790 consumers** and **660 pending entries**, against a stream of
13,506 entries:

```
name: akosha-tool-invocation-indexers
consumers: 405790
pending: 660
last-delivered-id: 1794934136216-0
entries-read: 17310
lag: 0
```

**Re-measured 2026-12-06: the group is clean.** `XINFO GROUPS bodai:events` reports **1 consumer** (`akosha-ce8ed3d59eca`), **0
pending**, `entries-read: 1097`, `lag: 0`, against a stream of 1,095
entries. The leak is not recurring and the XAUTOCLAIM / `XGROUP DELCONSUMER` steps have no target today.

The group *is* advancing (`last-delivered-id` current, `lag: 0`), so
messages are being read — and then dropped, because the decoder does not
understand the wire shape. Confirmed live from the newest stream entry:

```
1794934136216-0
  channel: bodai.hooks.post-tool-use
  payload: {"event": "PostToolUse", "harness": "claude", "session_id": "…", …}
  headers: …
```

That is `{channel, payload, headers}` — the shape
`_decode_envelope` (`akosha/ingestion/bodai_event_subscriber.py:1221`)
did not understand at the time. **It does now**: `_decode_envelope` is at
`:1221` and dispatches to `_decode_live_shape` on a string `channel`
field (`:1257-1259`), and decode failures are logged at WARNING
(`:1077-1081`) rather than dropped silently. The
`{topic, payload_json, headers_json}` triplet this section says it
understands was **removed** (`:1242-1248`).

**Redis persistence is also reporting a problem** — `MISCONF Redis is configured to save RDB snapshots, but it's currently unable to persist to disk` (12 occurrences). Disk has 67 GB free, so this is a path or
permissions issue rather than exhaustion, but it is worth a look: a Redis
that cannot persist is a Redis that loses the event stream on restart.

### 7d.9 The verdict

The individual choices were defensible: a deterministic fallback for
offline operation, a per-component dimension constant, a local index for a
local tier. The **composition** was not. Three defects — a width-compatible
mock, an unreachable standard provider, and a width-only compatibility check
— compounded into a system that was simultaneously dimension-broken,
model-blind, and quietly wrong.

**Standardising is not a simplification of a working system; it is the
repair of a system whose parts disagreed.** The three fixes below are what
"standardise" actually means in practice:

1. **One client, one chain, one model.** Oneiric's `EmbeddingService` gains
   the `openai_direct` leg and reuses its existing
   `OpenAIEmbeddingAdapter`. (The `openai_gateway` leg is **not** gained —
   it went with the Bifrost gateway, §7.8.)
2. **The mock stops being a fallback** in any tier that holds semantic
   vectors. It becomes a startup failure.
3. **Compatibility is checked on `(model, dimensions, space_version)`, not
   on width.**

### 7d.10 The conflict with the existing fleet plan — now resolved

`session-buddy/docs/plans/2026-11-06-fleet-embedding-width-768.md` is a
**draft** that has already passed an 8-agent multi-lens review with 29
findings folded in. It is close to what this design wants, and two of its
choices collide with the corrections above. Both must be resolved before
either plan executes.

| | Fleet-768 plan | This design |
|---|---|---|
| Width | **768**, `dimensions=768` (Matryoshka-shortened) | **1024**, `text-embedding-3-large` (MTEB 64.0–64.1, measured) — the fleet's adopted width (§7.6, option C) |
| Mock | "The `mock` fallback widens 384 → 768, so an offline deployment still writes fleet-width vectors" | The mock must be a **startup failure** in any tier holding semantic vectors (O11) |

The mock is the important one. The 768 plan widens the mock so an offline
deployment keeps writing; this design says the mock must never write at all,
because a mock vector in a semantic tier is a silent corruption that a width
check cannot detect — and because the mock is precisely what hid the
original dimension defect (§7d.2).

**The 768 plan's own reasoning for its width is also weakened.** It aligns
the fleet with the local tier (nomic-embed-text, bge-base-en-v1.5 and
EmbeddingGemma-300M are all natively 768). The operator has since ruled
that the fleet does not depend on the local llama-server. With that
constraint retired, 768 is an unmeasured truncation of a cloud model kept
alive by a requirement that no longer applies.

______________________________________________________________________

### 7d.11 What Akosha advertises versus what it does

A live audit of the running server (2026-11-17, akosha-mcp 0.27.0, 39 MCP
tools on the wire; the README claims 34) found **ten advertised capabilities
that are dead or permanently empty**, and one very large body of data that
is written but never read.

**What is actually live today:** the OTLP spans substrate
(`akosha_search_spans`, `akosha_spans_summary`, retention sweep), the
code-graph index (24 repos, 300+ regex hits), the embedding tools
(**returning the deterministic 384-dim mock** — `/health` reports
`embeddings.mode = "fallback"`), the signed skill and agent catalogues,
ecosystem skill federation, the health and metrics surfaces, and the three
aging crons.

**What is advertised and empty:**

| # | Advertised capability | Why it is empty |
|---|---|---|
| B-1 | Time-series analytics — trends, anomalies, correlation | `akosha/mcp/tools/group_registers.py:73` creates a **second** `TimeSeriesAnalytics()` that is never `initialize()`d, while the properly-initialised instance (`akosha/mcp/server.py:1030-1034`) is only used at shutdown (`:1486-1490`). The durable SQLite `~/.akosha/state/metrics.db` holds **53,167 rows** in `metric_points` (measured 2026-12-06) that the tool-side instance never loads — so `akosha_get_system_metrics` returns `total_metrics: 0` and the other three return "Insufficient data". |
| B-2 | `mcp_tool_call_feed` | No producer sets `task_class`. Sampling 200 live spans across all five services: `task_class = NULL` and `selector = NULL` for **every one**. The MCP middleware emits `rpc.system`/`rpc.method`/`mcp.*` attributes only. |
| B-3 | `local_traces_feed` | Its declared source claims `query_traces` **+** `spans_substrate`, but the count is computed only from `query_traces` — which reads `conversations`. |
| B-4 | "Subscriber not running" | **Was a false negative; fixed.** `akosha/ingestion/websocket_invocations_subscriber.py:99` now defines `running`, and its docstring (`:100-109`) records the defect: "The attribute did not exist, so `getattr(stack, "running", False)` was always `False`". The read is `running = bool(getattr(subscriber, "running", False))` at `subscriber_wiring.py:138` — `getattr`-guarded, so a missing property could never have raised. The inner subscriber's `running` is at `bodai_event_subscriber.py:413-421`. Both flags now report `true` while the consumer is alive. |
| B-5 | Redis → `conversations` | **Was empty; now wired.** `INDEXED_CHANNELS` (`akosha/ingestion/bodai_event_subscriber.py:74-76`) indexes `bodai.hooks.post-tool-use` alongside `websocket_tool_invocation`, so hook envelopes become `conversations` rows. The channel filter that XACKs everything else is at `:1092-1098`. What the module docstring records as removed in 2026-09-26 is the **poll fallback**, not the publisher — `:5-8` names Mahavishnu's producer (commit 7b2c498c) as live. |
| B-6 | Knowledge graph | Fed from `conversations` via `kg_refresh`. On 2026-11-17: 1,347 cycles, 0 rows, because the producer (B-5) wrote nothing. **On 2026-12-06 the loop logs `rows=100 entities=1 edges=0` per cycle** — it reads a full page out of `conversations` and extracts 1 entity and 0 edges. |
| B-7 | Session-Buddy → Akosha push | The push client POSTs to a route that does not exist (below). |
| B-8 | Session-Buddy → S3 → Akosha pull | `IngestionWorker` exists (`akosha/ingestion/worker.py`) but **is never instantiated** — `akosha/main.py:139` initialises an empty list and nothing appends to it. |
| B-9 | "Hot tier + Redis cache" | **Closed by `chore/remove-dead-cache-package`** — the whole top-level `akosha/cache/` package is gone, not just `akosha/cache/layered_cache.py`: `akosha/cache/__init__.py` and `akosha/cache/manager.py` are deleted with it. The same change corrects the claims that outlived them — `CLAUDE.md:116` no longer reads "Storage: DuckDB in-memory + Redis cache" but "Storage: DuckDB in-memory", `CLAUDE.md:191-193` says the rest of the package went with `layered_cache.py` and says not to reintroduce it, and `docs/ARCHITECTURE.md:91` drops the Redis cache from the hot tier's technology line while `:315-317` records that nothing in Akosha reads `cache.backend`. `CacheConfig` **stays** in `akosha/config.py:528` — `AGENTS.md:21` designates it as the home for cache configuration "not in a `cache/` sub-package". |
| B-10 | Profile-aware `discover_tools` | `register_all_tools` is never called by the server (the W0 profile dispatch replaced it). The live `discover_tools` is mcp-common's flat catalog, so the profile gating is invisible at runtime. |

**One more that is neither live nor dead: `metrics_substrate` holds ~3.1M
rows while `metrics_feed` reports `entities_count: 1000` — the feed's count
is capped, not the table's.** The table's feed reports healthy, and no MCP
tool reads it: the only reader is the health counter. It is also excluded
from `_aggregate.all_data_feeds_ok` (`akosha/mcp/server.py:2400`).

**The Session-Buddy push fails three independent ways** — each alone would
stop every row:

1. **Wrong URL.** The default is `AKOSHA_DEFAULT_URL = "http://localhost:8682/mcp"` (`session_buddy/storage/akosha_sync.py:77`,
   reached as `akosha_url` at `:191`) and the client appends `"/mcp/v1"`
   (`:1067`), producing `http://localhost:8682/mcp/mcp/v1`.
   Probed live: **404**. Only `/mcp` is mounted.
2. **Wrong tool name.** The client calls `batch_store_memories`;
   Akosha exposes `akosha_batch_store_memories`.
3. **Wrong width.** Session-Buddy sends 768-dim; Akosha's hot store bakes
   `FLOAT[384]` and raises
   `ValueError: DuckdbHotStore.insert: embedding dim mismatch (expected 384, got 768)`
   — exactly the break the November spec predicted.

**And a fourth, structural blocker:** `akosha_cloud_endpoint` is
**overloaded** — simultaneously the S3/R2 endpoint and the Akosha MCP base
URL. There is no setting for "the central Akosha's MCP URL", so pointing a
second machine at a central Akosha is not expressible in the current config.

**The metadata convention mismatch.** `AgingService` filters
`metadata->>'task_class' = 'mcp_tool_call'` — a **span** concept — over a
table that holds both spans and memories. The Session-Buddy push path sets
**no** `task_class` at all: `_build_memory_metadata`
(`akosha/mcp/tools/session_buddy_tools.py:26-42`) keeps only `source`,
`original_id`, `type` and `ingestion_method` — plus `correlation_id` when
the caller supplies one (`:40-41`) — discarding `category`,
`subcategory`, `importance_score`, `memory_tier`, `source_type`, `project`,
`namespace`, `session_id` and `user_id`. **Even a successful push would be
invisible** to `query_traces(task_class='mcp_tool_call')` and would never be
aged.

`★ Insight ─────────────────────────────────────`
This is the same failure shape as the embedding contract: a column, a filter
and a feed all agree on a vocabulary (`task_class = 'mcp_tool_call'`) that
only one producer ever speaks, and the second producer's metadata is
narrowed to four fields (five with `correlation_id`) on the way in. Two
producers, one table, two
incompatible conventions — and a dimension check cannot see it.
`─────────────────────────────────────────────────`

### 7d.12 The corpus is already on the stream

The central-store design the operator remembers **was real, canonical, and
never built.** `session-buddy/docs/specs/2026-11-05-conversation-transcript-ingestion-design.md`
(`status: draft`, `role: canonical`) states:

> "Session-Buddy is the fleet-wide session store: one queryable surface for
> session history reachable from any MCP harness, **including sessions that
> ran on machines whose local `~/.claude/projects` the querying host cannot
> see**."

and names the gap precisely:

> "The gap is the *producer*: nothing parses a Claude Code transcript and
> pushes turns. This spec builds that producer and the retrieval surface
> around it."

Its architecture is `Claude Code session (any machine) → Stop hook → transcript_ingest.py → POST ingest_turns → ┌─ Session-Buddy (central)`, with
the remote machine addressed by `SESSION_BUDDY_URL` (default
`http://localhost:8678`).

**None of it was built.** `grep -rn "ingest_turns"` returns **zero hits** in
the whole Session-Buddy repo. `SESSION_BUDDY_URL` returns zero hits.
`transcript_ingester.py`, `injection_guard.py`, `ingest_tools.py`,
`embed_worker.py`, `pruner.py` and `transcript_ingest.py` are all absent.
The spec and its plan are both still `status: draft`; the only commit is
`d80ebeb5 docs: add the conversation transcript ingestion and fleet embedding width plans`.

Worse, the November design **deliberately contradicted** the expectation
that raw turns reach Akosha:

> **"Raw turns never reach Akosha."** — plan Global Constraint L41
> **"No Akosha synchronization of raw turns."** — spec Non-goals L117

and it drew a boundary that the operator's recollection does not match:

> "Session-Buddy's `MemoryTier` is a **semantic** tier on a row — not a
> storage tier. **Akosha's hot/warm/cold are storage tiers.** They are
> orthogonal."

**So there are two different `conversations`, and the distinction matters:**

| | Akosha `conversations` | Session-Buddy `conversations_v2` |
|---|---|---|
| Holds | **memory items** — content, embedding, content_hash | **dialogue** — turns, with `turn_parent_id` for transcript chains |
| Embedded | yes | yes |
| Read by | aging, knowledge graph, semantic search | `search_conversations`, the sync client |

Akosha's `conversations` is a **misnomer** carried from the substrate: it is
the memory table.

**But the corpus is already on the Redis stream.** A read-only channel
histogram over the first 2,000 entries of `bodai:events`:

| channel | count |
|---|---|
| `bodai.hooks.user-prompt-submit` | 1218 |
| `bodai.hooks.post-tool-use` | 483 |
| `bodai.hooks.session-start` | 274 |
| `bodai.hooks.session-end` | 20 |
| `mcp.tool.call` | 4 |
| `websocket_tool_invocation` | **0** |

These are pushed by **Mahavishnu's** hook bridge
(`mahavishnu/mahavishnu/bodai_hook_bridge.py:379`), not Session-Buddy.
Session-Buddy's own publisher emits only `task.*` envelopes and a heartbeat
marker — **never a conversation**.

**And the payload carries what the unbuilt ingester needed.** Verified live
from the newest stream entry:

```
channel: bodai.hooks.post-tool-use
payload: {"event": "PostToolUse", "harness": "claude", "session_id": "8b9397e4-…",
          "cwd": "/Users/les/Projects/akosha", "tool_name": "mcp__tavily__tavily_search",
          "tool_input": {…}, "timestamp": "…",
          "raw": {"session_id": "…",
                  "transcript_path": "/Users/les/.claude/projects/…/8b9397e4-….jsonl",
                  "cwd": "…", "prompt_id": "…", "agent_id": "…",
                  "hook_event_name": "PostToolUse", "tool_name": "…", …}}
```

`transcript_path` and `session_id` are right there — the exact two fields
the November spec's `transcript_ingest.py` hook was designed to consume.
The transport exists; the Session-Buddy-side parser does not.

**Akosha's subscriber no longer drops these messages.** When this section
was written it could not decode the `{channel, payload, headers}` shape and
XACKed every hook event unread. It now decodes them
(`akosha/ingestion/bodai_event_subscriber.py:1221` `_decode_envelope` →
`_decode_live_shape`), indexes the `bodai.hooks.post-tool-use` channel
(`:74-76` `INDEXED_CHANNELS`), and writes the result into `conversations`
(`:1361` `_index_envelope`, `:1387` `hot_store.insert`). What it does **not**
do is parse `transcript_path`: the hook envelope becomes an audit row, not
a transcript turn. The gap this section identified has narrowed from "the
messages are dropped" to "the transcript parser was never built".

**This reframes the missing writer (§7d.8, §8.2 step 21).** The decision is
not "which of (a)/(b)/(c)" alone — it is that the fourth option, **(d)
decode the `bodai.hooks.*` events that are already flowing and use the
`transcript_path` they carry**, is the one that restores the operator's
original design intent: every machine's session content, pushed to a
central store, for collective processing. It needs no new transport, no
new producer, and no cross-repo hook — only a decoder for the shape that is
already on the wire and an index that is not filtered to death.

______________________________________________________________________

## 8. Ordering — after the standardisation decisions

Three reviews and the operator's decisions have changed what binds. The
irreversibility argument is retired (§1); the width question has replaced
it; and one of the two paths into the warm tier was found to have no input
(§7d.8).

The sequence below is executed as **Plan M**
(`docs/plans/2026-11-17-unified-pgvector-warm-tier.md`), which supersedes
both the architecture-first and the feed-first plans.

### 8.1 What actually binds now

1. **The dimension must be pinned before any vector column is created.**
   Every fixed-width column — Akosha's hot `conversations`, the pgvector
   warm table, Session-Buddy's `FLOAT[N]` pair, Mahavishnu's `VECTOR(384)`,
   Crackerjack's index — is frozen at creation. Changing the fleet width
   afterwards means a rebuild of each.
2. **A real embedding provider must be reachable before anything writes.**
   Otherwise the chain writes mock vectors that are indistinguishable from
   real ones by width.
3. **Akosha must not own SQL.** The adapter consolidation has to land in
   Oneiric before the warm tier can use it — and Oneiric's release is
   followed by an operator-owned version pin.
4. **The feed repair and the embedding work are independent.** The producer
   fix is about `task_class`; the decoder fix is about the Redis wire shape.
   Neither depends on a dimension — **except Session-Buddy's width move**
   (`REQ-FLEETSTD-011`), which the rebuild needs and which therefore
   belongs to Phase 0 (§8.2).

### 8.2 The sequence

**Phase 0 — the embedding contract** (blocks everything vector-shaped)

1. Oneiric: the `FLEET_EMBEDDING_MODEL` / `_DIM` / `_SPACE` / `_SOURCE`
   constants (§7.7).
2. Oneiric: the `openai_direct` leg, reusing
   `oneiric/adapters/embedding/openai.py`; `OPENAI_API_KEY` read at call
   time. The `openai_gateway` leg is removed, not added — the gateway was
   retired between 2026-11-29 and 2026-12-06. Each leg declares whether
   and how it requests a
   width (§7.6).
3. Oneiric: **remove the mock from the semantic-vector path** — startup
   failure, not a per-request fallback (O11).
4. Oneiric: keep the `le=1024` bounds — at 1024 they admit the target
   exactly, and what they bound is the configured width (§7.6); replace the
   `(384,)` shape gate in `queries.py:55` with the configured width.
5. Oneiric: either wire the substrate's `embedding__*` knobs so they are
   read, or delete them. A knob that resolves but is never read is the
   defect class this whole section is about.
6. Akosha: delete `BACKEND_DEFAULT_DIMS`. The probed dimension is the only
   source of truth — a hardcoded table per backend is exactly what let the
   mock's 384 and the live 768 coexist.
7. Akosha: rebuild `conversations` at the fleet width. It held 0 rows on
   2026-11-17, which made this free; the Redis subscriber writes it now
   (§7d.8), so the rebuild discards real rows and the backup is
   load-bearing. **The rebuild drops the vectors and the corpus has to be
   re-embedded**: the reference implementation copies every row "minus the
   vectors", so the embedding columns default to `NULL`, and the vectors
   come back only through a separate re-embed pass that embeds at
   **Session-Buddy's** width — 768 today — so a 768-wide vector cannot go
   into `FLOAT[1024]`. Session-Buddy's width constants must move first
   (`REQ-FLEETSTD-011` in the fleet plan), and the re-embed is part of
   this step, not a later phase. A row count alone does not prove the
   corpus is usable: the re-embed skips rows it cannot embed, and the
   row-count gates still pass.
8. **Verify:** a live `/v1/embeddings` round trip through the
   `openai_direct` leg returns
   vectors of the canonical width; `embeddings.mode == "real"`; the mock is
   unreachable in a semantic tier.

**Phase 1 — the adapter consolidation** (needs a Oneiric release)

09. Mahavishnu: make the fork a true subclass of Oneiric's adapter,
    overriding only `create_collection`, `search`, `_write_documents`,
    `health` and `_connection_kwargs`.
10. Fix `ef_search` with `SELECT set_config('hnsw.ef_search', $1, true)`
    on the **same connection**, inside an explicit transaction. Add a
    **real-Postgres** integration test — the mock-only harness structurally
    cannot catch a SQL syntax error.
11. Add `halfvec` support; derive the index name from the index method so a
    method change cannot leave two ANN indexes on one column.
12. Upstream HNSW into Oneiric's adapter as a separate release, keeping
    IVFFlat the default so Akosha's collections are unaffected.
13. Delete the fork; correct the false "Oneiric already supports HNSW"
    claims in the design and decision documents.

**Phase 2 — the unified pgvector warm tier**

14. `akosha_warm` with `embedding halfvec(<fleet_dim>)`, indexed with HNSW;
    `system_id` and `timestamp` as real, indexed columns, and `model` and
    `space_version` as real columns carrying the space identity (D4, D5).
    **The hot tier's `conversations` table gains `model` and
    `space_version` too, and that table is Oneiric's**
    (`oneiric/adapters/vector/duckdb_hot_store.py:706-714`); Akosha's
    `HotStore` inherits both its DDL and its positional `INSERT`
    (`akosha/storage/hot_store.py:72`). Two columns become **ten**
    placeholders, and `CREATE TABLE IF NOT EXISTS` never alters a live
    table, so the live **3.6 GiB** `hot.db` needs the `EXPORT DATABASE` /
    `IMPORT DATABASE` rebuild §0.7 does for the width — a *second* rebuild,
    on a table that now holds rows. It is an Oneiric change: it needs an
    Oneiric release, and the pin bump is the operator's.
15. `insert_batch` via `copy_to_table(format='text')` or a halfvec binary
    codec — **not** `copy_records_to_table`, which is binary COPY and
    cannot cast into a `halfvec(N)` column (D7). Oneiric's current
    `insert` is one round trip per document.
16. The store-level API: `count`, `fetch_older_than`, `delete_by_ids`.
    The cold exporter stops speaking DuckDB SQL against `warm_store.conn`.
17. Fail-loud backend selection (D6): no split brain between DuckDB and
    pgvector.

**Phase 3 — the feed repair and the missing writer** (independent of 0–2
except for Session-Buddy's width move, which is a **Phase 0 prerequisite**
— step 7's rebuild re-embeds through Session-Buddy — but must land before
aging is enabled)

18. Producer side: get `task_class` onto arriving spans, or change the feed's
    query. Cross-repo.

19. Redis: **done, nothing to do.** `XAUTOCLAIM` is implemented
    (`akosha/ingestion/bodai_event_subscriber.py:947`), `_decode_envelope`
    dispatches to the live `{channel, headers, payload}` shape (`:1221`,
    `:1257-1259`), decode failures are logged at WARNING (`:1077-1081`),
    and the `>` read is **correct** — a PEL read would reintroduce the
    deafness it avoids (Plan M §3.2). The consumer leak is not recurring:
    1 consumer, 0 pending, measured 2026-12-06.

20. Fix `aging_feed.errors_total` accounting — the loop logs `stats.errors`
    but never adds them to `_aging_errors`.

21. **Decide where `conversations` comes from.** This is the decision the
    two plans never made. Four options:

    - **(a) The OTLP receiver writes `conversations` as well as
      `spans_substrate`.** One ingestion path, one set of rows, and the
      receiver already receives every span. Cost: one embedding per span at
      ingest.
    - **(b) Aging embeds lazily at age time.** The metadata retains
      `otel.trace_id`/`span_id` (`akosha/ingestion/otel_ingester.py:414-417`),
      so the span can
      be re-fetched and re-embedded when it ages. Cost: one embedding per
      aged row instead of per ingested row; no embedding cost for rows that
      never age. The window between ingest and age is the natural place to
      batch this.
    - **(c) Re-enable the poller.** Rejected: its design (POST an empty
      envelope and expect the spans back) does not match OTLP/HTTP, and it
      was pointed at an export-only receiver.
    - **(d) Decode the `bodai.hooks.*` events already on the stream.**
      §7d.12. The corpus is already flowing and the payload carries
      `transcript_path` and `session_id`. No new transport, no new producer
      — only a decoder for the shape already on the wire.

    **(d) is the design of record, ratified by the operator on
    2026-12-06** (Plan M step 3.5; §12). The running system already
    implements the mechanism (d) describes — the Redis subscriber writes
    `conversations` from `bodai.hooks.post-tool-use` (§7d.8) — so the
    question was never "which writer do we build" but "do we ratify the
    one that is running". The operator answered: (d). Options (a)–(c) are
    the alternatives that were weighed; they are not open for selection.

**Phase 4 — enable aging**

22. Remove the hold-off knob (it is a transition guard, not a permanent
    feature — once the warm tier is pgvector and the input is float32, there
    is nothing left to guard).
23. Bound the hot tier by **size, not age** (O13). The OTel span rate is
    ~17k rows/day; a size cap bounds disk without touching the newest rows.
24. The cold exporter reads and deletes through the store API.

### 8.3 Why this sequence

**Phases 0 and 1 come first** because both are *blocking* and both are
cheap relative to what they unblock. Phase 0 decides the width, and every
fixed-width column in the fleet is frozen at creation — changing the width
after the tier is built means rebuilding the tier. Phase 1 decides which
SQL Akosha is allowed to own, and Akosha must not own it.

**Phase 3 runs in parallel.** The feed repair is a producer-side and
wire-shape problem. Nothing about it depends on a dimension, and nothing
about the dimension depends on it — **except Session-Buddy's width move**
(`REQ-FLEETSTD-011`), which step 7's rebuild needs and which therefore
belongs to Phase 0. Sequencing the rest of it would waste a cycle.

**Phase 4 last**, because aging with an empty source table is a no-op and
aging with a mock-embedded source table is a silent corruption. It should
be enabled only once Phase 0's provider and Phase 3's writer are both real.

**What changed from the two original plans.** The merged sequence in the
previous revision put the feed repair in Phase 1 and the pgvector build in
Phase 2, ordered by "the cost of being wrong". That tie-break no longer
applies — records are not sacred — and the real constraint is the frozen
column width, which is Phase 0's job. The hold-off knob, which existed to
protect records, becomes a transition guard and then disappears.

### 8.4 The decision that was made

**Where `conversations` comes from.** The width and the mock's fate are
decided (§12), and so is this: the source of the table aging consumes was
the open question, with the options `(a)` the OTLP receiver also writes
`conversations`, `(b)` aging embeds lazily at age time, `(c)` re-enable
the disabled poller (not recommended), or `(d)` decode the `bodai.hooks.*`
events already on the stream (§7d.12).

**(d) is the design of record, ratified by the operator on 2026-12-06.**
An earlier revision recommended (b). Since then the running system
acquired a writer: the Redis subscriber writes `conversations` from
`bodai.hooks.post-tool-use` (§7d.8), which is the mechanism (d)
describes. The operator ratified (d) as the design of record on
2026-12-06, so this section names it; the earlier (b) recommendation is
superseded. The decision is recorded in Plan M step 3.5 and in §12.

The width decision is revisited only on evidence. `text-embedding-3-large`
at 1024 scores **+1.7 to +1.8 MTEB** at *less* storage than 3-small at 1536,
and
the contract in §7.5 makes that a re-embed rather than a redesign — so the
switch should be driven by a measured Recall@k on the fleet's own corpus,
not by an MTEB average.

______________________________________________________________________

## 9. Risks

| Risk | Severity | Mitigation |
|---|---|---|
| Oneiric release cadence delays `halfvec`/HNSW | Medium | Wait for the release. D4 and §8.1 are unambiguous that Akosha never owns SQL, so "Akosha can own the table temporarily" is not an available mitigation — an earlier draft of this row offered it and it contradicts D4. If the delay is unacceptable, the mitigation is to sequence the warm tier behind the release, not to move the DDL into Akosha |
| Hot-tier growth while aging is held | Medium | Add a bounded retention sweep for `conversations` independent of aging, bound by **size, not age** — O13 records that an age-based sweep is a trap, because it destroys exactly the float32 originals the tier exists to hold |
| Dimension mismatch recurs on a model change | Medium | Derive the table dim from the resolved embedding dim; refuse to start on mismatch |
| Split brain from fail-soft | High | D6 — never fall back to a different backend; the operator picks (i) fail loud or (ii) disable the tier |
| 25 orphaned shard tables left in `akosha_pgvector` | Low | Drop during the migration |
| Consumer-group leak recurs | Medium | Fix `_auto_consumer_name` to be per-process; add a group-size guard |
| A multi-tenant deployment shares one index | Medium | D2 — the logical (indexed `system_id`) predicate keeps one table and one index, so every query must carry the tenant. The predicate is the boundary; a query without it sees every tenant's rows. Partition by `system_id` instead and give up the single-index property — the operator picks (§12) |

______________________________________________________________________

## 10. Verification

- [ ] `resolve_warm_store_config()` resolves from XDG and reports the source.
- [ ] A warm-tier e2e passes with the service running (no file lock).
- [ ] A wrong-width vector is rejected, and so is a right-width vector from
  the wrong model. The check compares the **record's stamped**
  `(model, dimensions, space_version)` — stamped at production time by the
  leg that generated the vector and carried on the record (D4) — against
  the triple the contract resolves to (§7.7). The `akosha_warm` row keeps
  the stamped pair in its `model` and `space_version` columns.
- [ ] **`conversations` row count > 0**, written by the path ratified in
  §8.2 step 21 — **(d)**, the `bodai.hooks.*` decoder (§7d.8). This is
  the assertion that matters: the feeds read
  `spans_substrate`, aging reads `conversations`, and a green feed does
  not mean aging has data (§7d.8).
- [ ] `mcp_tool_call_feed.entities_count > 0` after the feed repair — the
  separate `task_class`-on-spans problem, asserted on the feed because
  that is what the feed reads.
- [ ] `local_traces_feed.entities_count > 0` after the dimension repair.
  Note this feed already reads `conversations`, so it is a *corroborating*
  signal for the row-count assertion above, not a substitute for it.
- [ ] The consumer group holds one consumer, not 400,000. (Measured
  2026-12-06: 1 consumer, 0 pending — currently satisfied.)
- [ ] Aging moves records and the warm row count rises.
- [ ] The corpus is **re-embedded**, not merely re-counted: after the
  rebuild every row's embedding is non-NULL. The row count proves nothing
  on its own — the re-embed skips rows it cannot embed, so a NULL-embedded
  corpus still satisfies every row-count assertion (§8.2 step 7).
- [ ] A pgvector similarity query returns the aged record.
- [ ] The cold exporter evicts from the pgvector store, and the warm row
  count falls by the number of rows it exported. A table and an index are
  not an eviction: with a surrogate `id` every
  `DELETE … WHERE conversation_id IN (…)` misses, the warm rows survive,
  and the next cold sweep re-exports them.
- [ ] `pg_dump`/restore round-trips the warm table.

______________________________________________________________________

## 11. Existing plans and overlap

Checked against `docs/plans/PLAN_INDEX.md` (regenerated 2026-11-16).

### `2026-10-05-lazy-warm-shard-init.md` — **superseded by this design**

Status `draft`, topic `warm-tier-storage`. It attacks the same problem this
design does: *"The pgvector warm store creates one asyncpg connection pool
per shard… 256 × (1 to 10) connections"*, reproduced 2026-10-05 with
`TooManyConnectionsError` and pgbouncer's `ConnectionError: unexpected connection_lost() call`.

Two things follow.

**Its goal is achieved more completely by D2.** Lazy per-shard init defers
the connection bomb to first use, but the steady state still reaches 256
pools as shards are touched, and it leaves the IVFFlat-per-shard problem and
the two-store split in place. One table (D2) removes the problem at its root
rather than scheduling around it. **This plan should be marked superseded by
this design rather than implemented.**

**Its stated workaround is dead config.** The plan records *"Configured
workaround applied to XDG layer (`num_partitions: 16`)"*. `num_partitions`
is **never read** — `ShardRouter` takes its shard count from
`akosha.config.config.shard_count` (`akosha/storage/sharding.py:31-32`), which
is 256. The XDG overlay's `num_partitions: 16` has had no effect. The warm
store has been running with 256 shards. **The `shard_count: 16` this
section previously called "the value the operator script stages" could
not be located** — `grep -rn "shard_count: 16"` over `~/.config/akosha/`,
`settings/` and `scripts/` returns nothing. What is configured is **256**,
in both places: `settings/akosha.yaml:136` and
`~/.config/akosha/local.yaml:74`. The operator script that stages it is
not in any of the five checkouts. The `num_partitions: 16` key is **still
present** at `~/.config/akosha/local.yaml:45`.

The plan is now marked `role: superseded` with
`superseded_by: docs/plans/2026-11-17-unified-pgvector-warm-tier.md`, and the dead key has been removed
from the `warm:` block in `settings/akosha.yaml` — that block now carries
only `backend` and `pg_url`. The top-level `shard_count: 256` that the
store actually reads lives at `settings/akosha.yaml:136`.

### `2026-09-09-akosha-otel-feed-recovery.md` — **adjacent, and incomplete**

Status `draft`, topic `akosha-otel-feed-recovery`. It repairs the OTel
*transport* (a `GET` against an OTLP receiver that only answers `POST`, and
an Alloy pipeline that accepted traces and dropped them) and relaxes the
`local_traces_feed.ok` gate to tolerate an empty-but-healthy feed.

That is the same feed my Section 8 finding breaks, and **it does not mention
the embedding dimension mismatch** — the fourth bug. The feed it aims to
recover is still empty after its transport is fixed, because every insert
fails `DuckdbHotStore.insert: embedding dim mismatch (expected 384, got 768)`. This plan is **not superseded**; it is incomplete, and the dimension
repair has to be added to it or to a sibling plan.

### `2026-11-05-akosha-cold-write-path.md` — **affected**

Status `active`, topic `cold-write-path`. It builds the `ColdExporter` that
reads the warm tier, and its tech stack line reads *"DuckDB (warm tier)"*.
It assumes the DuckDB warm store and the `.conn` surface that D7 removes.
The exporter's *storage contract* (Parquet batches, `system_id/YYYY/MM/DD`
partitions, MinHash fingerprints) is unaffected; only its **source** changes
from DuckDB SQL to the store-level API.

### `2026-09-05-akosha-hardening-impl.md` — **partial overlap**

Status `draft`. It contains the audit-H3 work that rewrote
`akosha/storage/aging.py:_quantize_embedding` with scale persistence
(`quantize_embedding` / `dequantize`). Note that the *batch* write path
(`AgingService._migrate_batch`) still does its own inline numpy quantization
and **drops the scale**, so the persisted INT8 is still not round-trippable
on the path that actually writes. **The INT8 half of this is moot**: D1
retires the DuckDB warm tier rather than migrating it, and INT8 is removed
from the pgvector path entirely — deleted rather than widened, because the
table it lived in is deleted. What survives is the *scale-persistence*
concern for any quantised carrier, and the plan's float32 carrier (§2.4) is
the resolution, so this audit-H3 work does not need extending to the batch
path.

### `session-buddy/docs/plans/2026-11-06-fleet-embedding-width-768.md` — **overlapping, and it wins on scope**

Status `draft`, topic `embeddings`. **This is the fleet-wide embedding
standardisation plan**, already written and already reviewed — 8 agents ×
3 lenses plus a per-plan adversarial adjudicator, 29 findings folded in. It
is not an adjacent plan; it is *the* plan for the part of this design that
lives above the warm tier, and it should be treated as the primary source
for Phase 0.

What it already specifies, and what this design adopts:

- **Oneiric's `EmbeddingService` gains an OpenAI leg as the chain's only
  leg, reusing the `OpenAIEmbeddingAdapter` Oneiric already
  ships** — so credential resolution, `dimensions` handling, batching,
  retries and rate limiting are not re-implemented. The local legs leave
  the chain (`mahavishnu/docs/plans/2026-11-19-fleet-standardisation.md`
  §1.1, §3.2) and become tiers in their own collections.
- **The probe order for this space becomes `openai_direct` alone**, with
  the mock removed from any semantic tier and the local legs left as
  tiers — not probes in this tuple, since one tuple sets one backend for
  the whole space. The `openai_gateway` leg went with the
  gateway (retired between 2026-11-29 and 2026-12-06), so the chain has
  one provider leg and no
  same-space failover.
- **The direct leg authenticates with `OPENAI_API_KEY`**, read from the
  environment at call time. The gateway's virtual key went with the
  gateway: there is no `x-bf-vk` any more, and no `BIFROST_VIRTUAL_KEY`.
- **Wrong-width vectors are rejected, never coerced** — every component
  writing to a fixed-width column raises on a mismatch.
- **A base-URL convention stated once**: a base URL includes the API prefix
  and the embeddings endpoint is `{base}/embeddings`.
- **`FLEET_EMBEDDING_DIM` in `oneiric/adapters/observability/embeddings.py`
  as the source of truth**, mirrored by each repo's own module-level `int`.
- **Crackerjack's SHA-256 pseudo-vectors replaced with real vectors.**
- A per-repo lint and test gate table (which differs materially across the
  fleet — `BLE001` is selected in session-buddy and mahavishnu but not in
  oneiric, akosha or crackerjack).

**Two conflicts existed. Both are now resolved by the operator (2026-11-17),
and the fleet-768 plan must be *updated* to match — not merely reconciled.**

| | Fleet-768 plan | Resolved position |
|---|---|---|
| Width | **768**, `dimensions=768` | **1024**, `text-embedding-3-large` (MTEB 64.0–64.1, measured — Section 7.6, option C) |
| Mock | "The `mock` fallback widens 384 → 768, so an offline deployment still writes fleet-width vectors" | The mock must be a **startup failure** in any tier holding semantic vectors (O11) — operator decision |

The mock conflict is the substantive one. The 768 plan widens the mock so
an offline deployment keeps writing; this design says the mock must never
write at all, because a mock vector in a semantic tier is a silent
corruption that no width check can detect — and because the mock is
precisely what hid the original dimension defect (Section 7d.2).

The width conflict is a decision, not an error: 768 is an *unmeasured*
truncation point on OpenAI's MTEB curve, and the reason it was chosen (the
local tier is natively 768-wide) has been retired by the operator's decision
not to depend on the local llama-server.

**The width decision belongs to this plan, because this plan owns the
warm-tier column that the width fixes.** The fleet-768 plan should be
updated, not replaced.

### `mahavishnu/docs/plans/.archive/2026-10-14-decision-adapter-category.md` — **overlapping, and its stated rationale is false**

The plan was archived on 2026-11-29 — superseded, never built — by
`mahavishnu/docs/decisions/2026-11-27-native-llm-routing-service.md`
(`status: active`, `role: canonical`). The decision record it belonged to,
`mahavishnu/docs/decisions/2026-10-14-decision-adapter-category.md`, reads
`status: complete`, `role: superseded`, `kind: decision`. Its Task 4
deletes Mahavishnu's `pgvector_adapter.py`
(`mahavishnu/adapters/pgvector_adapter.py`) on the rationale that *"Oneiric's
class supports HNSW per the verified source"*
(`mahavishnu/docs/specs/2026-10-14-decision-adapter-category-design.md:619`).

**Oneiric's pgvector adapter has no HNSW.** Its only ANN index is IVFFlat
(`oneiric/adapters/vector/pgvector.py:271-278`). Deleting the fork on that
rationale would silently drop HNSW indexing from Mahavishnu's OTel path.

Its own precondition check is sound — *"Expected: empty. If anything is
found, that code path is a consumer of the fork and must be migrated before
deletion. Stop and migrate."*
(`mahavishnu/docs/plans/.archive/2026-10-14-decision-adapter-category.md:1146`)
— and the grep is **not** empty (`mahavishnu/ingesters/otel_ingester.py:638`
imports it), so the plan correctly says *stop and migrate*. What must change
is the justification, and the migration path becomes the two-step sequence in
D4.

### Not overlapping

`2026-09-28-cold-store-gcs-endpoint-url-wiring.md` (cold-store config),
`2026-09-27-pyproject-single-source-of-truth.md` (version strings),
`2026-09-06-otel-trace-ingester-impl.md` and its spec (the ingester that
produces the vectors — relevant as the source of the 768-dim values, but it
owns no warm-tier code).

______________________________________________________________________

## 12. Open decisions for the operator

Most of the questions this design originally opened are now closed by the
operator's decisions (2026-11-17) or by evidence. **Four remain.**

1. **Tenant isolation.** Accept a logical (indexed predicate) boundary in
   exchange for one table, or partition by `system_id` and give up the
   single-index property. Unchanged from the original design — and still a
   live question only if the deployment becomes multi-tenant.
2. **Failure semantics — D6.** Whether a warm tier that cannot initialise
   fails startup loudly **(i)** or is disabled as a whole **(ii)**. Both
   avoid the mixed state, and the choice is the operator's (D6, C8; plan
   §2.3). Either way the tier never falls back to a different backend.
3. **The warm tier's timezone contract.** The DuckDB warm column is a
   naive `TIMESTAMP` and both `AgingService` and `ColdExporter` normalise
   to naive UTC deliberately (`akosha/storage/aging.py:74-82`,
   `akosha/storage/cold_exporter.py:65-82`), while D4's pgvector column
   is `TIMESTAMPTZ`. Pick one: **naive UTC everywhere**, which makes the
   pgvector column a `TIMESTAMP` and keeps the deliberate normalisation;
   or **aware UTC everywhere**, which makes the DuckDB columns
   `TIMESTAMPTZ` and stops the normalisation. Left as they are, the cold
   exporter's 90-day boundary moves by the session's local offset (plan
   §2.1).
4. **Who reads the warm tier.** Give it a reader — a `search` method on
   the store and a caller that uses it — or move the search goal to a
   named follow-up plan and re-scope the ANN gate items to the index's own
   behaviour rather than to a product path. §1 says "searched by nothing"
   and §2's goal says the tier is "read by something"; only one of those
   is true today (plan §2.2). The gate items assume the first.

### Closed by the operator's decisions

- **Where `conversations` comes from — (d), ratified 2026-12-06.** On
  2026-11-17 the table aging reads had 0 rows and no writer: the only
  writer, the `OtelTraceIngester` poller, is disabled by configuration
  (`settings/akosha.yaml:228`) and could not have worked as written.
  **It has a writer now** — the Redis subscriber, §7d.8 — so the question
  was ratification, not construction, and it is answered. Options (a) the
  OTLP receiver also writes `conversations`, (b) aging embeds lazily at age
  time, (c) re-enable the poller (not recommended), (d) decode the
  `bodai.hooks.*` events already on the stream — the mechanism the running
  system uses. Section 8.2 step 21; Plan M step 3.5. **Ratified: (d),
  2026-12-06.**
- **The embedding width — 1024, via `text-embedding-3-large`.**
  Superseded 2026-12-06; the original closure is below. The width was
  1536: `text-embedding-3-small`'s native width, a measured MTEB point
  (62.3), no `dimensions` parameter, and no local model width-eligible —
  so the chain either reached a real provider or failed loudly. 768 was
  rejected as an unmeasured truncation whose justification (a local tier)
  had been retired; 1024 via `text-embedding-3-large` was rejected as
  buying a quality margin on a corpus that did not exist yet, with the
  migration kept cheap by the `(model, dimensions, space_version)`
  contract. **The fleet has since taken 1024**, and the contract did
  exactly what it was built to do: the move was a re-embed plus a column
  rebuild, not a redesign. Section 7.6.
- **The mock's fate in the semantic tiers — startup failure.** Not a
  per-request fallback, and not "widen it to the fleet width and keep
  writing". A width-compatible mock is a silent corruption no dimension
  check can detect, and the mock is what hid the original defect. This
  resolves the conflict with the fleet-768 plan recorded in Section 7d.10;
  that plan must be updated, not merely reconciled.
- **Ordering.** The feed-repair-first ordering was resolved by the
  discovery that the aging path has no input (Section 7d.8) and by the
  retirement of the irreversibility constraint (Section 1). Section 8 gives
  the resulting sequence.
- **Legacy retention and backwards compatibility.** Out of scope. Records may
  be lost; the DuckDB warm store is deleted rather than migrated.
- **The local llama-server.** Not depended upon. The chain's local legs are
  not fleet-width-safe at 1024 and are **tier fallbacks only, never the
  standard chain's provider leg** (§7.7).
- **Oneiric vs Akosha ownership of the DDL.** Oneiric owns it. D4 gives the
  two-step path and the corrections to the existing deletion plan.
