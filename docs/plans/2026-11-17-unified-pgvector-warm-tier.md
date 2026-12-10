---
status: draft
role: implementation
kind: plan
date: 2026-11-17
last_reviewed: 2026-12-10
topic: unified-pgvector-warm-tier
plan_kind: implementation
spec: docs/specs/2026-11-17-unified-pgvector-warm-tier-design.md
related_plans:
  - docs/plans/2026-10-05-lazy-warm-shard-init.md
  - docs/plans/2026-09-09-akosha-otel-feed-recovery.md
  - docs/plans/2026-11-05-akosha-cold-write-path.md
cross_repo_plans:
  - session-buddy/docs/plans/2026-11-06-fleet-embedding-width-768.md
  - mahavishnu/docs/plans/.archive/2026-10-14-decision-adapter-category.md
  - mahavishnu/docs/plans/2026-11-19-fleet-standardisation.md
---

# Plan M — Fleet-standard embeddings, unified pgvector warm tier

> **This plan is Akosha's share of the fleet spine.** The cross-repo
> sequencing — which repo does what, in what order, and where the release
> gate sits — is in
> `mahavishnu/docs/plans/2026-11-19-fleet-standardisation.md`.
> Two items live there rather than here because they are not Akosha's:
> the **eight-line change in `mcp_common/server/telemetry.py`** that makes
> every MCP server emit `task_class`/`selector`/`outcome` (the vocabulary
> Akosha's receiver already promotes and its feed already filters on), and
> the **Oneiric release** that carries the OpenAI legs this plan's Phase 0
> depends on. **The telemetry change has landed** —
> `mcp_common/server/telemetry.py:284-285` sets `task_class` and `selector`
> on every `tools/call` span and `_annotate_result` (`:295`) sets the
> outcome — so of the two, only the Oneiric release is outstanding.

**Goal:** one embedding model, one dimension, one client, one vector store
technology across the fleet; and a warm tier that is written by something,
read by something, and indexed for approximate search.

**This plan supersedes Plan A (`2026-11-17-unified-pgvector-warm-tier`,
architecture-first) and Plan B (`2026-11-17-warm-tier-feed-first`,
feed-first).** Both were written before three findings changed the shape of
the work:

1. The irreversibility constraint that separated A from B is **void** — the
   operator does not retain legacy records and does not require backwards
   compatibility. Records may be lost.
2. **The aging path's input was missing, and has since arrived.**
   `conversations`, the only table `AgingService` reads, held **0 rows** on
   2026-11-17, and its then-only writer was disabled by configuration
   (`settings/akosha.yaml:228`,
   `otel.receiver.trace_ingester_poller: false`). The poller could not have
   worked as written: it POSTs an empty `resourceSpans` envelope and expects
   the receiver to return the spans it holds
   (`akosha/ingestion/otel_ingester.py:258-265`), pointed at Akosha's own
   export-only receiver. **A warm tier with no writer is not a warm tier.**
   A writer now exists and is writing: the Redis subscriber indexes
   `bodai.hooks.*` envelopes into `conversations` (§3.1, §3.2). **This
   premise no longer holds, and §3.5's decision has been answered by the
   running system rather than by this plan.**
3. **The embedding contract is not a dimension, and there is no contract.**
   The substrate's five `embedding__*` knobs have **one** production reader
   across the whole fleet. There are four widths in use. The chain could
   not reach Bifrost — measured 2026-11-17, before the gateway was retired
   (2026-11-29 → 2026-12-06) — and its mock fallback is the same width as
   a stale schema, which is why the original defect was invisible.

> **Updated 2026-12-06 — the model, the width, and the chain's legs.**
> This plan was closed against `text-embedding-3-small` at its native
> 1536 (see "Closed by the operator" below). The fleet's own decision has
> since moved: `mahavishnu/docs/plans/2026-11-19-fleet-standardisation.md`
> §1.1 settles on `text-embedding-3-large` at **1024**, and 1536 is now
> one of the fleet's retired widths. Phase 0 is updated accordingly.
>
> One of this plan's arguments **inverts** at the new width, and the
> inversion is the point of the update. At 1536 the width was the model's
> *native* width, so no `dimensions` parameter was sent and no component
> could drift into a different truncation of the same model. At 1024 the
> width is one of the MRL widths the provider documents for 3-large
> rather than its native width (3072), so the OpenAI leg must
> send `dimensions` explicitly on every request — omit it and the provider
> answers 3072-wide vectors, which no width check catches. (The spec's
> §7.6 records that the "trained granularities" framing is community
> inference, not an OpenAI statement, and that the API accepts any integer
> ≥ 1 — so this is a documented width, not a trained one.)
>
> The Bifrost gateway leg is dead too. The gateway was retired **between
> 2026-11-29 and 2026-12-06**; nothing listens on 8471. (2026-11-27 is the
> date the *clients* were repointed, not the date the gateway stopped —
> `mahavishnu/docs/plans/2026-11-28-native-llm-routing-service-implementation.md:239-254`
> records the gateway still serving on 2026-11-29, PID 77793 on
> `127.0.0.1:8471` with `ai.bifrost.gateway` loaded, and Tasks 9 and 10
> unchecked.) The chain has **one** OpenAI leg, not two, and the
> virtual-key leg with it.

**Ordering:** embedding contract → adapter consolidation → unified warm
store → feed repair and the missing writer → enable aging.

**Why this order:** every fixed-width vector column in the fleet is frozen
at creation, so the width must be decided before any column exists. The
adapter consolidation must precede the warm tier because Akosha must not own
SQL. The feed repair runs in parallel with the first two — it is a
producer-side and wire-shape problem — **except for the one dimension
dependency it used to own**: Session-Buddy's width move
(`REQ-FLEETSTD-011`) is now a **Phase 0 prerequisite** (§0.7), because
the rebuild re-embeds through Session-Buddy. The rest of the feed repair
still has no dimension dependency — but it must land before aging is
enabled, because enabling aging on an
empty source table is a no-op and enabling it on a mock-embedded source
table is a silent corruption.

**Trade-off accepted:** the fleet rebuilds its vector columns once, during
Phase 0, rather than incrementally. In exchange, no component ever holds
vectors from two different models or two different widths at the same time.

## Global constraints

- `from __future__ import annotations` is the first non-comment line of every
  new or modified source file.
- stdlib `logging.getLogger(__name__)` with %-style formatting in
  `akosha/storage/`; the structlog keyword-argument spelling raises
  `TypeError` on a stdlib logger.
- No `assert` in production code; no `print()`.
- Line length ≤ 88 — except in Akosha, whose `ruff` configuration allows
  100 (`pyproject.toml:193`). Lint with `ruff`, type-check with
  `ty`. Both must pass.
- Tests: `/Users/les/Projects/akosha/.venv/bin/python -m pytest <paths> -q`.
  Any test opening the hot store fails while the MCP service runs (DuckDB
  file lock) — a known pre-existing condition.
- **Never bump a `pyproject.toml` version.** The operator owns version bumps
  and publishing.
- **A wrong-width vector is rejected, never coerced.** Zero-padding a
  narrower vector to the canonical width dilutes cosine by
  `sqrt(768/1024) ≈ 0.866` — a 13% systematic score deflation that would
  silently break every absolute similarity threshold ever set. Re-embed
  from source text.
- **Compatibility is checked on `(model, dimensions, space_version)`, not on
  width.** A dimension check cannot distinguish two vector spaces.
- **The mock must never reach a tier that holds semantic vectors.** It is a
  startup failure, not a per-request fallback.
- No DSN, key or credential is written into a committed file. Keys are read
  from the environment at call time.
- Cross-repo tasks are marked **[oneiric]**, **[mahavishnu]**,
  **[session-buddy]** or **[crackerjack]**. A task that changes another
  repo's public surface needs that repo's release before the consumer's pin
  can move, and the pin bump is the operator's.

______________________________________________________________________

## Phase 0 — The embedding contract

*Blocks every vector-shaped task in every repo. Nothing else can start.*

### 0.1 — [oneiric] The fleet constants

Add to `oneiric/adapters/observability/embeddings.py`:

```python
FLEET_EMBEDDING_MODEL = "text-embedding-3-large"
FLEET_EMBEDDING_DIM   = 1024      # a documented MRL width of 3-large, not its native 3072
FLEET_EMBEDDING_SPACE = "openai/text-embedding-3-large/v1"
FLEET_EMBEDDING_SOURCE = "openai_direct"   # the gateway leg is gone
```

- [ ] Add the four constants — the contract in spec §7.7 declares
  `FLEET_EMBEDDING_SOURCE` alongside the other three, and the two
  documents must agree on the set.
- [ ] `FLEET_EMBEDDING_DIM` is the fleet's width (**1024**), and it is one
  of the MRL widths the provider documents for `text-embedding-3-large`
  — not its native width (3072). The OpenAI leg therefore
  **must** send `dimensions` on every request it makes. This reverses the
  rule the 1536 closure established: at a native width the parameter was
  omitted, and at a width that is not the native one, omitting it returns
  3072-wide vectors that no client-side width check catches — the
  fixed-width column rejects them at insert, which is late and far from
  the request that caused it.
- [ ] **The width request is a per-leg declared capability, not a fleet
  constant.** `mahavishnu/docs/plans/2026-11-19-fleet-standardisation.md`
  settles the rule: the parameter is sent whenever the target width is not
  the leg's native width; the client decides from the **declared
  capability on the leg**, never from the model's name; and the capability
  names the field, because it is per-vendor — `dimensions` for OpenAI,
  `output_dimension` for Voyage and Cohere, `output_dimensionality` for
  Gemini. A leg that does not implement the parameter (llama.cpp) declares
  that, rather than being sent a field it will ignore.
- [ ] Export them from the module's `__all__`.
- [ ] Unit test: the constants are consistent (dim is a positive int; the
  space id contains the model name; and the OpenAI leg's declared
  capability names the width request at this dim). The test asserts the
  **capability**, never the model's native width — the client decides from
  the leg's declared capability, not from the model's name.

### 0.1a — [akosha] The spec's remaining references to the retired width, model and gateway

The **design of record** is updated: the constants (§0.1), the chain
(§0.2), the bounds (§0.4), the halfvec decision (spec D1), the contract
(spec §7.7), the gateway section (spec §7.8), the model landscape (spec
§7.9), the dimension options (spec §7.6) and the decision record (spec
§12) all now say 1024 / `text-embedding-3-large` / one OpenAI leg.

The spec's **observation log and its forward-looking sections** still
name 1536, `text-embedding-3-small` or the Bifrost gateway in places.
Each of those is either history — and should say so — or work — and
should be updated. Sweep them:

- [x] Spec §7.3's title and finding ("cannot speak to Bifrost") and the
  `llama_cpp_base_url` note under it. **Done 2026-12-09**: the title names
  "a provider that requires credentials" rather than a retired gateway, and
  the note's `401` is marked as measured on 2026-11-17, before the
  gateway was retired (§7.8).
- [x] Spec §7.5's leg-eligibility table (`openai_gateway` and
  `openai_direct` at `dimensions=768`). **Done 2026-12-06**: the model
  column now reads `text-embedding-3-large`, and the provenance paragraph
  under the table says the names are read from
  `session_buddy/reflection/embeddings.py:107-115` rather than from a live
  call. **2026-12-09**: a second paragraph under the table says whose
  chain the table is — Session-Buddy's **live** one, where the
  `openai_gateway` leg still exists and points at a gateway that no longer
  runs — so the table cannot be read as the design of record, which has one
  leg and no gateway leg (§7.7). The **width** column stays at 768 on
  purpose: it is the live chain's width today, and the table's evidence is
  three legs at *one* width spanning **two** vector spaces — 3-large twice
  and EmbeddingGemma-300M once — which is the hazard the plan removes. It
  moves to 1024 when Session-Buddy's own width moves — `REQ-FLEETSTD-011`
  in the fleet plan, which is a **Phase 0 prerequisite** (§0.7), not the
  Phase 3 push client (§3.9).
- [x] Spec §7.5's Matryoshka-nesting note, which still read
  "`dimensions=768` selects a *different point on the sphere* than native
  1536" — the table above it now names 3-large, whose native width is
  3072 (§7.6). **Done 2026-12-09**: the note says "than the model's native
  width" and names 3072.
- [x] Spec §7.6's pricing and MTEB tables (3-small at 512 and 1536).
  They are the measurements *behind* the decision table, so they stay —
  but the decision they supported has changed, and the section should say
  so. **Done 2026-12-06**: the tables stay as measurements, option A's
  row reads `superseded`, and the section names the fleet-standardisation
  plan's §1.1 as what settles on option C.
- [x] The findings in §7.1–§7.2. **Done 2026-12-06**: §7.2 carries an
  "Updated 2026-12-06" paragraph naming 1024 as the width the fleet has
  adopted and 1536 as retired. §7.1 names no retired width, model or
  gateway, so there is nothing to sweep there.
- [x] The spec's O11 observation log, which still said "the moment bifrost
  gets credits". **Done 2026-12-09**: the entry is marked as measured
  2026-11-17, before the gateway was retired (§7.8).
- [x] The spec's O12 observation log, which still quantified the padding
  penalty for the retired 384 → 768 pair (`sqrt(384/768) ≈ 0.707`, a 29%
  deflation) while the plan quantified it for the live 768 → 1024 pair
  (`sqrt(768/1024) ≈ 0.866`, 13%). The two records of the same load-bearing
  rule stated different numbers. **Done 2026-12-09**: O12 states the rule
  (`sqrt(w / fleet_width)`), keeps the old measurement as history, and
  names the live pair.
- [x] The spec's implementation phases (the virtual-key task, the Bifrost
  round-trip verification) and the width row of §10 "Verification".
  **Done 2026-12-06**: §8.2 step 2 removes the `openai_gateway` leg
  instead of adding it, and step 8's round trip names `openai_direct`.
  §10 has no width row — its width-adjacent row is
  `local_traces_feed.entities_count > 0 after the dimension repair`,
  which now carries the corroborating-signal note.
- [x] §7.8's "the gateway required a virtual key" decision. **Done
  2026-12-06**: §7.8 is now "The Bifrost side — retired", and the
  virtual-key finding is kept as a record of 2026-11-17 alongside the
  three general lessons that survive the gateway.
- [x] Spec §7d.3, which was titled "The chain cannot reach the provider the
  fleet has standardised on" and said the fleet's chosen provider — OpenAI
  via Bifrost — was unreachable. §7d carries no "as of 2026-11-17" marker
  while its siblings (§7d.8, §7d.10) were updated to the current state, so
  it read as current. **Done 2026-12-09**: §7d.3 is marked as measured
  2026-11-17, says which provider the fleet standardised on *then*, and
  names the one it standardised on now.
- [x] The spec's risk table (the Bifrost rows): the "Bifrost OpenAI route
  out of credits" row was still there, still describing a live route.
  **Done 2026-12-09**: the row is gone; §7.8 records the retirement. The
  row below it — the Oneiric release-cadence row — is `Medium`, and this
  branch did not touch it.
- [x] This plan's own round-trip and verification tasks, which still ask
  for a live Bifrost round trip and for the direct leg to be proven
  "when Bifrost is unreachable". **Done 2026-12-06**: §0.8 and the
  Verification gate now name the `openai_direct` leg, the same-space
  failover item is withdrawn, and the **three** Bifrost rows still live in
  the Risks table are retired — re-scoped to severity `None`, not removed.
  The allowlist row's severity was `Medium` before this branch; it is
  `None` now, because the gateway it described is gone.

### 0.1b — [akosha] The contradictions the ensemble's review found

The fourth review of this branch returned findings from all three
reviewers, each checked against the source it cites. All are fixed.

- [x] **The `conversations` writer was decided, and the spec said it was
  not.** §8.2 step 21 said "this design does not pick between (a), (b) and
  (d) ... that is the operator's call", while §8.4 said "(d) is the design
  of record, ratified 2026-12-06" and §12 said "Ratified: (d),
  2026-12-06". **Done 2026-12-09**: step 21 now records the ratification
  (Plan M step 3.5), §8.4's heading is "The decision that was made", §12's
  open list holds **four** questions — tenant isolation, the failure
  semantics D6 leaves open, the warm tier's timezone contract (§2.1), and
  who reads the warm tier — with the writer moved
  under "Closed by the operator's decisions", and §10 names (d).
- [x] **§8.2 step 19 still ordered work the plan records as done.** It
  asked for XAUTOCLAIM, for `_decode_envelope` to learn the live shape, for
  decode failures to be logged, and for a PEL read — all of which Plan M
  §3.2 records as done or moot ("Read the PEL, not `>`" — **Not a defect,
  the `>` read is correct**). **Done 2026-12-09**: step 19 says the
  subscriber's repairs are done, and names where each one lives.
- [x] **The chain order put the local legs in the same tuple as
  `openai_direct`.** Plan §0.2 and spec §7.7/§12 all had
  `openai_direct → llama_cpp → minimax → model2vec`, against the fleet
  standard (§1.1, §3.2: "llama-server, model2vec and the mock leave the
  semantic chain") and against the spec's own §7.9 and §7.7 ("rows 2–4
  are tier fallbacks, never a failover inside this space"). One probe
  tuple sets one backend for the whole space
  (`oneiric/adapters/observability/embeddings.py:98-128`), so a local leg
  there is a same-space failover at the wrong width — the §7.5 hazard.
  **Done 2026-12-09**: the chain for this space is `openai_direct` alone;
  the local legs are tiers in their own collections.
- [x] **The three dimension defaults did not all move.** Raising
  cracker's `SemanticConfig.embedding_dimension` to 1024 changes nothing —
  all five call sites pass 384 explicitly — and would make a
  default-constructed config emit 1024-wide SHA-256 digest vectors, a
  width no store holds, from an embedder that is not a model output at
  all. **Done 2026-12-09**: two of the three defaults move; the
  cracker's stays at 384 — in this plan (§0.4) and in the spec (§7.6).
- [x] **The spec claimed `~/.config/akosha/local.yaml` carries no
  `shard_count`.** It carries `shard_count: 256` at `:74`.
  **Done 2026-12-09**: §11 now says what is configured is 256, in both
  places.
- [x] **The defect class this plan exists to prevent had no offline
  guard.** "dimensions: 1024 on every request" is load-bearing, and the
  only proof was §0.8's live round trip — which needs a key, the network
  and paid quota. **Done 2026-12-09**: §0.2 now asks for a
  mocked-transport test that asserts the outbound body carries
  `dimensions: 1024`.

The **fifth** review returned nine more, on the same two documents and
the same class of defect. All are fixed.

- [x] **The substrate's two dimension defaults had no instruction.**
  `warm__embedding_dim` (`substrate_settings.py:106-109`) and
  `embedding__dim` (`:211-214`) both default to `384`, and §0.5 named them
  only under "wire it or delete it" — never that the default moves if the
  field stays. Since `embedding__dim` reaches the store constructors, left
  at 384 it freezes the warm column at 384 against a 1024 contract — the
  stale-schema defect of §7.4. **Done 2026-12-09**: §0.5 says "if a field
  stays, its default becomes `FLEET_EMBEDDING_DIM`", and §7.6 says the
  same.
- [x] **The cross-check was unscoped.** "Configured width equals
  `FLEET_EMBEDDING_DIM`" would have held a tier leg to the contract's
  width, while §7.7 and §7.9 give the tiers their own widths.
  **Done 2026-12-09**: §0.4 and §7.6 both scope the check to the
  contract's own space.
- [x] **The failure semantics were open in one place and decided in
  another.** D6 said the choice is "explicitly open — the operator does"
  and plan §2.3 mirrors it, but §9's risk row still read "D6 — fail loud"
  as if D6 had decided, and neither §12 nor this plan's register listed
  the question. **Done 2026-12-09**: §12 lists it (and the register counts
  **four** open questions — tenant isolation, the failure semantics D6
  leaves open, the timezone contract, and who reads the warm tier), this
  plan's register lists it, §9's mitigation reads "never fall back to a
  different backend; the operator picks (i) fail loud or (ii) disable the
  tier", and C8 points at both.
- [x] **§0.5 ordered the backend vocabulary *widened*.** It asked for the
  `Literal["openai", "fastembed", "llama_server"]` to be fixed by adding
  `minimax` and `model2vec`, "which *are* live legs" — but under §0.2
  those legs leave the chain, and §0.5's own first bullet says the
  vocabulary tracks the chain. **Done 2026-12-09**: the vocabulary is
  narrowed to the legs that run.
- [x] **The plan's register and §12 disagreed.** This plan listed the
  `conversations` writer as open item 1 while §12 had moved it to the
  closed list. **Done 2026-12-09**: the writer is under "Closed by the
  operator" here, and the open list holds the four questions the register
  names — tenant isolation, the failure semantics, the timezone contract
  and who reads the warm tier.
- [x] **§0.1a's §7.5 item claimed a sweep the width column had not had.**
  The table still reads "(dimensions=768)" and "Eligible at 768".
  **Done 2026-12-09**: the item records that the width column stays at
  768 on purpose — it is the live chain's width today, and the table's
  evidence is three legs at one width and **two** vector spaces, which is
  the hazard the plan removes. It moves to 1024 when Session-Buddy's own
  width moves (§3.9).
- [x] **Two citations pointed at the wrong line.** `akosha/mcp/server.py:1940`
  is a comment — the `create_warm_store(backend="duckdb-ssd")` call is
  `:1947` — and oneiric's `DEFAULT_EMBEDDING_DIM` is
  `duckdb_hot_store.py:350`, not `:343`. **Done 2026-12-09**: all five
  citations corrected, in both documents.

The **sixth** review returned three findings, all three from the one
verdict that was not a dispatch failure — the other two verdicts were
rate-limited dispatches and carry nothing about the diff. All three are
fixed.

- [x] **Raising a default without enforcing the width leaves the width
  free.** `EmbeddingCreate`
  (`mahavishnu/core/repositories/embeddings.py:73-86`) has no
  `model_validator`: `embedding` is a required `list[float]` (128–1024) and
  nothing ties `len(embedding)` to `embedding_dim`, so a
  default-constructed request would declare 1024 for any 128–1024-float
  vector — the free-floating declared width this plan exists to prevent,
  with no enforcement point for "reject a wrong-width vector".
  **Done 2026-12-09**: §0.4 and §7.6 both carry a
  `len(embedding) == embedding_dim` validator with the default raise.
- [x] **§7.7's table was headed "The chain" while three of its rows are
  tiers.** The prose beneath the table said they were not legs of this
  space and not probes in its tuple; the heading said otherwise, which is
  the same-space-failover confusion this round removed, re-presented one
  paragraph earlier. **Done 2026-12-09**: the table is headed "The chain,
  and the tiers that are not legs of it".
- [x] **§9 still carried a live Bifrost risk row** — "verify the route
  with a live call" — for a gateway retired between 2026-11-29 and
  2026-12-06, while the sweep item below this list claimed the rows were
  retired. **Done 2026-12-09**: the row is gone and the sweep item is
  ticked; §7.8 records the retirement.

The **seventh** review was dispatched at 15:13, and one of its three
reviewers hung: the worker logged `Executing task on worker` and never
logged a completion or a timeout, so the round wrote no verdict block for
64 minutes. Until it did, the three items §0.1a still carried open were
closed against the spec and the source rather than against a review. The
block landed at 16:17, when the hung worker was killed and the dispatch
unwound. Its verdict was computed against the tree as of 15:13 — before
the eighth round's fixes — so its citation findings were already closed
by that round's commit, and the findings below are the ones it added.

- [x] **The fork's size was wrong in three places.** The plan and the
  spec called `mahavishnu/adapters/pgvector_adapter.py` "a standalone
  716-line class". The file is 715 lines, and `PgvectorAdapter` runs from
  `:143` to `:706`. **Done 2026-12-09**: all three call sites say
  715-line file, and give the class's span. **2026-12-10 (twenty-eighth
  review)**: the span was wrong — `:709-715` is the module-level
  `__all__`, not the class. The class body ends at `:706`, every span
  claim now says so, and the Done clause's "all three call sites give
  the class's span" was itself too strong: one of the three gives only
  the start line.
- [x] **Two places named three of the four contract constants.** §7.7 and
  plan §0.1 declare `FLEET_EMBEDDING_MODEL` / `_DIM` / `_SPACE` /
  `_SOURCE`, but the spec's constant list in §7.2 and §8.2 step 1 named
  only the first three. **Done 2026-12-09**: both name all four.
- [x] **Two "was already `None`" claims were false.** The plan said the
  risk row below the removed Bifrost row "was already `None`" — it is
  `Medium` — and that "the allowlist row was already `None`" — it was
  `Medium` before this branch changed it. **Done 2026-12-09**: both say
  what the severities actually were, and what changed them.
- [x] **The sixth review's own summary contradicted itself.** It said the
  review "returned three findings (two of its three verdicts ... carry
  nothing)". **Done 2026-12-09**: it now says the three findings all came
  from the one verdict that was not a dispatch failure.
- [x] **The sweep that claims this class missed two of its members.**
  §0.1a tracks the spec's stale references to the retired width, model and
  gateway, but listed neither §7d.3's present-tense Bifrost claim nor
  O12's retired padding pair. **Done 2026-12-09**: both are swept and
  ticked.
- [x] **Two of the adapter-category citations pointed at the wrong lines.**
  Spec §7d.7 cited the design spec's `:596-598` and the decision record's
  `:81-88` for the "Oneiric's class has HNSW" claim; the claims are at
  `:617-619` and `:116-123`. **Done 2026-12-09**: both corrected, and
  §7d.7 now names the full cross-repo paths.

The **eighth** review returned findings from all three reviewers, each
checked against the source it cites. All are fixed. Every note was cut at
the reviewer's 1200-character limit, so this round fixed what the notes
name and the next round judges what the cut removed.

- [x] **Sixteen `akosha/mcp/server.py` anchors had drifted.** Commit
  `2713728` (2026-12-07) added 11 lines to `server.py` after the
  documents' 2026-12-06 survey, so every anchor after the insertion point
  moved: `http_ok` `:303`→`:304`, `_aging_feed_state` `:891`→`:892`,
  `query_traces` `:758`→`:759`, the subscriber flags `:1208`/`:1212`→
  `:1215`/`:1219`, `_aging_loop` `:1954`→`:1965` and its `create_task`
  `:1995`→`:2006`, `migrate_hot_to_warm` `:2027`→`:2038`, `_aging_errors`
  `:1989`/`:2038`→`:2000`/`:2049`, `all_data_feeds_ok` `:2389`→`:2400`,
  and the three `AKOSHA_SKIP_AGING` gates `:1917`/`:1993`/`:1342`→
  `:1924`/`:2004`/`:1349`. Two now pointed at unrelated code — `:1954`
  is a comment and `:2027` is `apply_query_log` — and the analytics
  shutdown was cited as `:1479-1481`, which is the *subscriber* shutdown;
  it is `:1486-1490`. This is the defect class §0.1b claimed closed: the
  two anchors it corrected (`:1947`, `:350`) were right, and the rest
  were never re-derived. **Done 2026-12-09**: all twenty citations in the
  two documents re-derived against this branch's tree.

- [x] **The `embedding__backend` `Literal` could have been narrowed while
  its default stayed out of set.** `embedding__backend`
  (`oneiric/core/substrate_settings.py:198-206`) defaults to
  `"llama_server"`, and `model_config` (`:40-48`) sets no
  `validate_default` — Pydantic v2 does not validate a default, so
  narrowing the `Literal` leaves `"llama_server"` alive rather than
  raising. The bullet also kept the tiers as a concept without saying
  whether their names survive in the narrowed set. **Done 2026-12-09**:
  §0.5 now requires the change to name the surviving entries and move
  the default with them, and names the `llama_server`/`llama_cpp`
  spelling mismatch.

- [x] **`EmbeddingCreate`'s default raise had no call sites listed.**
  Raising `embedding_dim` to 1024 and adding the
  `len(embedding) == embedding_dim` validator breaks
  `tests/unit/test_repositories.py:946`, which constructs
  `EmbeddingCreate(..., embedding=[0.1] * 384)` with no `embedding_dim`.
  **Done 2026-12-09**: §0.4 lists all three call sites — `:946` breaks,
  `:1172` and `:1181` do not — and records that there are no production
  call sites.

- [x] **The padding penalty was quantified at two different pairs.** The
  plan computes `sqrt(768/1024) ≈ 0.866` at the fleet width; spec O12
  still quantified `sqrt(384/768) ≈ 0.707` for the retired pair, so the
  two documents named different hazards and the observation log named the
  one that no longer applies. **Done 2026-12-09**: O12 states the rule
  (`sqrt(w / fleet_width)`), keeps the old measurement as history, and
  names the live 768 → 1024 pair.

- [x] **Two passages still described Bifrost in the present tense.** Spec
  §7d.3 was titled "The chain cannot reach the provider the fleet has
  standardised on" and said the fleet's chosen provider — OpenAI via
  Bifrost — was unreachable. §7d carries no "as of 2026-11-17" marker
  while its siblings (§7d.8, §7d.10) were updated to the current state,
  so it read as current; the plan's own sweep-list finding on §7.3 said
  "The chain cannot reach Bifrost" the same way. **Done 2026-12-09**: §7d.3 is
  marked as measured 2026-11-17 and says which provider the fleet
  standardised on *then*; the plan's finding is marked the same way.

- [x] **One more, found while applying the round's fixes: the plan's MRL
  widths read as an exhaustive list.** The plan wrote "one of the MRL
  widths the provider documents for `text-embedding-3-large` (256 /
  1024)" — the parenthetical reads as the provider's complete list, and
  the same paragraph records that the API accepts any integer ≥ 1 and
  that the "trained granularities" framing is community inference.
  **Done 2026-12-09**: the enumeration is gone from both places; the
  claim is "one of the MRL widths the provider documents".

- [x] **One more of the same class, found while applying the round's
  fixes: a mahavishnu plan the spec still described as live.** The spec's
  §11 entry for `mahavishnu/docs/plans/2026-10-14-decision-adapter-category.md`
  read "Status `active` (`role: decision`)" — the plan was archived on
  2026-11-29 as superseded, never built, and the decision record reads
  `status: complete`, `role: superseded`. Two of its citations also
  pointed at the wrong lines: the HNSW rationale is at `:619`, not
  `:596-598`, and the "Expected: empty … Stop and migrate" precondition
  is at `:1146`, not `:1086-1089`. **Done 2026-12-09**: the entry names
  the archived path, the superseding decision, the record's real status,
  and both corrected anchors.

- [x] **§7.3's title and its `llama_cpp_base_url` note.** The title named
  a retired gateway; it now names "a provider that requires credentials",
  and the note's `401 virtual_key_required` is marked as measured on
  2026-11-17, before that gateway was retired (§7.8). The finding itself —
  no headers, no `dimensions`, so the probe returns `None` and the service
  silently selects the mock — is unchanged and still true.

- [x] **§7.5's Matryoshka-nesting note.** It read "than native 1536" while
  the table above it names 3-large, whose native width is 3072. The note
  now says "than the model's native width" and names 3072 (§7.6).

- [x] **The O11 observation log.** "The moment bifrost gets credits" is
  marked as measured 2026-11-17, before the gateway was retired (§7.8):
  that route is gone, and the mock's danger stands.

The **ninth** review returned findings from two of its three reviewers;
the third's dispatch failed when the server was restarted under it, and
carries nothing about the diff. All are fixed.

- [x] **The plan's `HNSWConfig` claim was wrong twice.** It said
  "`HNSWConfig` is instantiated by `VectorSearch.__init__` at
  `vector_search.py:118-120`". `VectorSearch.__init__` is at `:335-342`
  and builds a `VectorStore`; `:118-120` is `VectorIndex.__init__`, and
  `HNSWConfig()` is instantiated at `:120` inside it, reached from
  `VectorStore.__init__` (`:210`). **Done 2026-12-09**: the bullet names
  `VectorIndex.__init__` and the real call path.
- [x] **The same bullet's imperative contradicted its own explanation.**
  It opened "Delete the dead `config.py:1001` `HNSWIndexConfig`" and then
  said no class is dead as written — `HNSWIndexConfig` is the live
  `default_factory` type of `config.py:1109-1110`. An implementer
  following the imperative would delete a class that is in use.
  **Done 2026-12-09**: the imperative names the **field**, and says that
  deleting either class would break a live default.
- [x] **The §0.1a sweep counted three spaces where the table has two.**
  The three width-768 legs of spec §7.5 are `openai_gateway` (3-large),
  `openai_direct` (3-large) and `llama_embed` (EmbeddingGemma-300M) —
  two vector spaces, not three. **Done 2026-12-09**: the item says two
  spaces and names the models.
- [x] **Two of the three false claims cited the wrong lines.** The plan's
  §1.5 cites the adapter-category design spec's `:596-598` and the
  decision record's `:81-88`; the claims are at `:617-619` and
  `:116-123`. The third cited the shared-substrate design's `:479`, which
  is an adapter list — the `get_feed_state` claims are at `:43` and
  `:337`. **Done 2026-12-09**: all three corrected, with full cross-repo
  paths.
- [x] **Phase 0 had no task deciding the mock's fate at boot.**
  `akosha/main.py:198-204` swallows the embedding-service initialisation
  error, the hot store's construction (`:206-231`) sets
  `self.hot_store = None` on failure, and `resolve_embedding_dim`
  (`akosha/processing/embedding_dim.py:121-140`) falls back to the backend
  table and then to `DEFAULT_DIMENSION` (384). **The table is never
  absent**: `create_hot_store` returns a `HotStore` unconditionally
  (`akosha/storage/__init__.py:91-119`), and `HotStore.__init__`
  (`akosha/storage/hot_store.py:89-107`) hands the resolved width to
  `DuckdbHotStore.__init__`, which creates `conversations` with
  `embedding FLOAT[N]` at construction — so an unreachable provider yields
  a **384-wide** table, not no table. The silent modes are the ones the
  spec already names (§7.4, §7d.2): the chain serves the mock and the
  384-wide table fills with meaningless vectors that pass every width
  check, or the provider returns and real-width vectors raise "embedding
  dim mismatch (expected 384, got 768)". That is the opposite of O11 and
  D6, and load-bearing now that `api.openai.com` is the only provider.
  **Done 2026-12-09**: §0.3 carries an `[akosha]` task that names the
  three sites and requires the failure scope (tier or process) and the
  degraded mode for the non-semantic substrate.

The **tenth** review returned findings from all three reviewers, each
checked against the source it cites. All are fixed.

- [x] **The record's own tick was false.** §0.1b ticked "Done 2026-12-09:
  both corrected, and §7d.7 now names the full cross-repo paths" — and
  §7d.7 had been skipped. Spec §7d.7 still read
  `docs/specs/2026-10-14-decision-adapter-category-design.md:596-598`
  (wrong path, wrong lines: `:596-598` is about `AdapterBridge.use`,
  and the HNSW claim is at `:617-619`), while D4 and §11 *had* been
  corrected to full paths. A tick that says three were fixed when two
  were is the defect class this branch exists to close, in this
  document's own record. **Done 2026-12-09**: §7d.7's citation is
  corrected, and so is this record's claim.
- [x] **Spec §7c described a problem that no longer exists.** It said D1's
  table header reads "Bytes/row (D=768)" while its measurement note
  says "384-dim vectors" — but D1's header now reads "Bytes/row @
  D=1024" and the note records that the measurement ran at 384 and
  transfers per-dimension. §7c was stale, and the plan tracked no §7c
  reference at all. **Done 2026-12-09**: §7c records that the header
  mixing is closed, and the one correction it kept open — §1's count of
  one query — is closed too (see the next bullet).
- [x] **Spec §1's "Nothing reads the warm tier" was false, and §7c
  already said so.** §1 claimed a repo-wide search finds exactly one
  query against a warm store; the cold exporter's own
  `SELECT … WHERE timestamp < ?` on `self._warm_store.conn`
  (`akosha/storage/cold_exporter.py:373-381`) is the second. The same
  document contradicted itself. **Done 2026-12-09**: §1 says "almost
  nothing", names both queries, and says which section caught it — and
  §7c's closing paragraph, which still called the count "still wrong", now
  records that it is corrected.
- [x] **Phase 2 changed the carrier without resolving the carrier.** §2.4
  makes `_migrate_batch` hand raw float32 to the backend and deletes
  the quantisers, but the plan never names `WarmRecord` — which is
  defined **twice** (`akosha/models/__init__.py:46`, which `aging.py`
  imports at `:115` and `:190`; and `akosha/storage/models.py:43`), with
  `embedding: list[int]` in both. Pydantic v2 rejects float components on
  a `list[int]`, so a request keeping the old field type cannot be built
  at all. Spec C2 says the split must be resolved before the carrier
  changes; the plan never resolved it, and `aging.py:343`
  `_quantize_embedding` — a *second* quantiser, the one
  `WarmRecord.embedding: list[int]` exists to receive — was missing
  from the cleanup list. **Done 2026-12-09**: §2.4 names the surviving
  class, its module and its field type, and names `_quantize_embedding`.
- [x] **Phase 2 specified the store API's names but none of its
  semantics.** §2.1 creates a `TIMESTAMPTZ` column while the DuckDB
  warm column is a naive `TIMESTAMP` that `AgingService` and
  `ColdExporter` deliberately normalise to naive UTC, with an explicit
  comment about the 8-hour Pacific offset error
  (`akosha/storage/aging.py:74-82`;
  `akosha/storage/cold_exporter.py:65-82`); §2.2's `insert_batch` uses
  asyncpg's `copy_records_to_table`, which has no `ON CONFLICT`, so one
  repeated `conversation_id` fails the whole COPY where DuckDB's
  `executemany` failed per row; and `count()` has to be reconciled with
  `get_migration_stats`' two-store scope. The plan carried none of spec
  C7's four contracts. **Done 2026-12-09**: §2.1 states the timezone
  contract and §2.2 specifies the duplicate and count-scope contracts,
  each pointing at C7.
- [x] **Three new hard failures had no test.** The `EmbeddingCreate`
  validator is the plan's only enforcement point for "reject a
  wrong-width vector", and no test exercises a **mismatched** pair —
  `embedding_dim=1024` with a 384-float vector — so a
  `len(embedding) <= embedding_dim` implementation would pass every test
  the plan scopes and still not reject it. The substrate's construction
  time validator (REQ-WARM-DIM-001) and §0.4's width cross-check have
  none either, and §2.3's "no mixed state" rule has none. **Done
  2026-12-09**: three bullets require the rejection case, the accept
  case, and the substrate-validator and backend-invariant tests.

The **eleventh** review returned findings from two of three reviewers;
the third **passed**, having spot-checked ~35 factual claims across
akosha, oneiric, session-buddy, crackerjack and mahavishnu and found them
all accurate. All are fixed.

- [x] **This branch's own edit split a table in the spec.** The paragraph
  "**This table is the 2026-11-17 snapshot…**" was inserted *between* the
  `local_traces_feed` row and the `aging_feed` row of spec §7d.8's
  nine-row health-feed table. The five trailing rows then had no header
  and no delimiter row, so in GFM they rendered as pipe-separated text
  with no column labels — the table's meaning lost in the design of
  record. **Done 2026-12-09**: the paragraph now sits below the table.
- [x] **D5 stated the contract two ways.** Its heading names the identity
  as `(model, dimensions, space_version)` and it says "every vector store
  carries all three values" — while the constants it lists are **four**,
  including `FLEET_EMBEDDING_SOURCE`. Nothing said whether the source is
  part of the space identity or only provenance, so a reader could not
  tell whether two legs of one model share a space id. **Done 2026-12-09**:
  D5 says the identity is the triple and the source rides alongside it
  as provenance — the retired `openai_gateway` leg and `openai_direct`
  shared a model, a width and a space id, and differed only in source.
- [x] **A gate no task satisfies.** §0.8's Phase 0 gate requires a
  right-width/wrong-model vector to be rejected, and D5 refuses every
  write on a mismatch of the triple — but no Phase 0 task implemented a
  model/space check, and spec D4's `akosha_warm` DDL declared `id`,
  `embedding`, `system_id`, `summary`, `timestamp` and `metadata`, with
  **no column holding a model or a space id**. The criterion was
  unimplementable as written, and untestable. **Done 2026-12-09**: §2.1
  carries the two missing columns and a task that implements the check.
  **2026-12-09 (twelfth review)**: that fix had gone into the plan only —
  the spec's normative DDL and its verification list still lacked the
  columns, so the design of record still declared a schema the criterion
  cannot be enforced against. Both are now changed (spec D4, D5, §10).
- [x] **Oneiric's blast radius was unenumerated.** §0.4/§0.5 raise
  defaults and widen the `queries.py:55` shape gate, but the call-site
  list named only mahavishnu's three. Oneiric's own assertions break:
  `tests/test_llm_observability_coverage.py:1886`
  (`embedding_dimension == 384`), `tests/test_substrate_settings.py:36`
  and `:50` (`warm__embedding_dim == 384`, `embedding__dim == 384`), and
  `tests/adapters/observability/test_queries.py:118` against the 384-dim
  conftest fixture (`tests/adapters/observability/conftest.py:38`). And
  the write-side column is still `Vector(384)`
  (`oneiric/adapters/observability/models.py:31`), with the mock's
  `_generate_fallback_embedding`
  (`oneiric/adapters/observability/embeddings.py:254`) 384-wide — the
  plan's own premise is that a frozen column must be settled before
  Phase 0 exits. **Done 2026-12-09**: §0.4 lists all four assertions
  and the write-side column.
- [x] **Spec §7.5 kept a present-tense conditional in a section that
  says the gateway is gone.** "If Bifrost is unreachable…" describes the
  live chain's shape, not a reachable state. **Done 2026-12-09**: the
  sentence now says so.

The **twelfth** review returned findings from all three reviewers, each on
the same two documents and the same class of defect. All are fixed.

- [x] **The eleventh review's fix was half-applied.** It went into the
  plan — §2.1 gained the two columns and the check — while the **spec's
  normative DDL** (D4) and the spec's verification list (§10) were left
  alone, so the design of record still declared a table with no space
  columns and still omitted the gate the plan's §5 carries. The audit
  record ticked it closed, which made the half-fix invisible.
  **Done 2026-12-09**: D4's DDL declares `model TEXT NOT NULL` and
  `space_version TEXT NOT NULL`, D5 says who declares the triple and
  against what it is checked, and §10 carries the wrong-model gate. The
  eleventh-round bullet above records the correction.
- [x] **The space check had no write-path source.** §2.1 compared "the
  request's" triple "against the row's", but neither end had one: the hot
  store's DDL declares no space column
  (`oneiric/adapters/vector/duckdb_hot_store.py:706-714`), and the
  surviving `WarmRecord` names only the float embedding field. Filling
  both sides from the contract would have made the check a tautology and
  left §0.8's gate unsatisfiable. **Done 2026-12-09**: the triple is
  declared by the caller and carried by the carrier, the check compares
  the caller's declaration against the contract's resolved triple, and
  §2.1 says why that is not vacuous.
- [x] **The cross-check's scope did not cover crackerjack's digest
  embedder.** §0.4 bounds the check to "a tier leg at its own width",
  which is not what `SemanticConfig.embedding_dimension` is — its default
  stays at 384 and its embedder is a SHA-256 digest, so a cross-check
  over all three `le=1024` fields would make a default-constructed
  `SemanticConfig()` raise. **Done 2026-12-09**: §0.4 names the
  exclusion.
- [x] **The two fleet documents disagree on OpenAI's 3-large MTEB, and
  the spec carried one of them as if both agreed.** The spec's §7.6 table
  is OpenAI's launch-post table (64.1 at 1024); the fleet-standardisation
  plan §1.1 gives 64.0 for the same cell and 64.6 at 3072. The spec
  carried "64.1" and "+1.8" in seven places. **Done 2026-12-09**: §7.6
  records the 0.1 discrepancy and why it decides nothing, and the figure
  is carried as a range (64.0–64.1, +1.7 to +1.8).
- [x] **The risk row attributed the gateway's misleading 400 to the
  direct leg.** The `400 "could not auto resolve a provider"` was the
  *gateway's* error surface (spec §7.8); the direct leg authenticates
  with the provider key and has no measured misleading-400. Only the
  "surface the error body verbatim" rule survives. **Done 2026-12-09**:
  the row says which surface the 400 belonged to.
- [x] **One vector-space count survived the ninth review's fix.** The
  §0.1b bullet still said the §7.5 table's evidence spans "three vector
  spaces" where §0.1a and the ninth review both say **two** (3-large
  twice, EmbeddingGemma-300M once) — the same defect, fixed in one place
  and left in the other, and then ticked closed. **Done 2026-12-09**: the
  bullet reads two.
- [x] **The revision metadata understated the change.** The plan's
  `last_reviewed` and the spec's "Revised" both said 2026-12-06 while
  both bodies carried 2026-12-09 edits. **Done 2026-12-09**: both dates
  moved.
- [x] **Three formatting nits.** §2.1's first bullet listed the columns
  to create without `id`, the primary key D4 declares; one §0.1a
  paragraph carried an unreflowed 126-character line; and §2.2's
  `delete_by_ids` bullet had a run of spaces inside its inline SQL.
  **Done 2026-12-09**: all three corrected.

The **thirteenth** review returned findings from all three reviewers, each on
the same two documents and the same class of defect. All are fixed.

- [x] **The warm table's row identity was unbound.** D4's DDL declares
  `id TEXT PRIMARY KEY` and no `conversation_id`, while §2.2 requires
  `delete_by_ids(ids)` to replace
  `DELETE FROM conversations WHERE conversation_id IN (…)`
  (`akosha/storage/cold_exporter.py:453-456`) and treats `conversation_id`
  as the COPY key. Nothing said what `id` holds,
  and the table it replaces is keyed on `conversation_id`
  (`akosha/storage/warm_store.py:73-77`). A surrogate `id` makes every
  eviction miss: the warm rows are never deleted, and are re-exported on
  every cold sweep — and the gate asserted a table and an index, never
  that a row can be evicted. **Done 2026-12-09**: D4, §2.1 and §2.2 say
  `id` carries the source row's `conversation_id`, and the plan-wide gate
  asserts the warm row count falls by the exported count.
- [x] **The space check still had no write-path source — and the twelfth
  round's fix was the thing that was wrong.** The plan said the triple is
  "declared by the caller", but nothing carries the *producing leg's* space
  id to the warm write: the hot `conversations` DDL has no space column,
  the subscriber stamps `metadata=payload`, and aging is the only warm
  writer. Filling D4's two columns from the contract at warm-write time
  makes both sides equal by construction — the tautology the twelfth round
  claimed to have removed. **Done 2026-12-09**: the **producer** stamps the
  triple, because in Akosha the producer generates the vector in-process
  (`akosha/ingestion/bodai_event_subscriber.py:1377`); §2.1 names the three
  embed sites, the hot DDL's two new columns, `HotRecord`'s two fields and
  the carrier's two fields, and the check compares the **record's stamped**
  triple against the **contract's resolved** one.
- [x] **§0.8's Phase 0 gate depended on a Phase 2 task.** The gate
  demanded that a right-width vector from the wrong model be rejected, and
  the only implementing task — the space check — is Phase 2, downstream of
  "nothing else can start". **Done 2026-12-09**: §0.8 keeps the
  wrong-width half and points the wrong-model half at the plan-wide gate,
  where it belongs.
- [x] **Spec §7c still claimed a correction that no longer existed.** It
  opened "One consistency correction, and it is still open" and closed
  "§1's count of one query is **still wrong**" — but §1 was rewritten to
  "almost nothing reads the warm tier" and names **two** queries. The
  plan's §0.1b repeated the claim. **Done 2026-12-09**: §7c records both
  halves closed, and the plan's clause says so.
- [x] **The retired `openai_gateway` leg was cited in the present tense.**
  D5's "two legs of one model" example and the plan's §0.1b clause both
  read as if the gateway still runs, against §7.7 and §7.8. **Done
  2026-12-09**: both are marked as the pair the design started from, and
  the gateway's retirement is named.
- [x] **Two smaller items.** The plan's "Line length ≤ 88" contradicts
  Akosha's own `ruff` configuration, which allows 100
  (`pyproject.toml:193`); and §3.2's `XAUTOCLAIM` item was struck
  through and marked "Done" while its box stayed unchecked. **Done
  2026-12-09**: the line length notes Akosha's exception, and the box is
  checked.

The **fourteenth** review returned findings from two of three reviewers; the
third **passed**, having verified the design of record's space-identity work
against a dozen citations across akosha, oneiric, mahavishnu and
crackerjack. The other found two stale cross-references. All are fixed.

- [x] **§7c's A6 still carried the wording §1 was corrected away from.** It
  says the dead search path "is consistent with the design's own 'nothing
  reads the warm tier'", then names the cold exporter as a reader — the
  claim §1 was rewritten to "almost nothing reads the warm tier". The
  branch added §7c's "both halves closed" note one paragraph *below* A6,
  and the plan ticked it closed, so the stale sentence survived one
  paragraph above its own correction. **Done 2026-12-09**: A6 reads "almost
  nothing reads the warm tier", and says who reads and who deletes.
- [x] **§11 advised extending INT8 work on a path Phase 2 removes.** The
  `2026-09-05-akosha-hardening-impl.md` entry says "D1 keeps INT8 for the
  DuckDB backend, so this work stays relevant — but it should be extended
  to the batch path". D1 says the opposite: the DuckDB warm tier is
  retired, not migrated, and INT8 is deleted rather than widened because the
  table it lived in is deleted — and plan §2.4 deletes that store.
  **Done 2026-12-09**: the entry records that the INT8 half is moot, that
  the scale-persistence concern survives for any quantised carrier, and
  that the plan's float32 carrier (§2.4) is the resolution.
- [x] **§1 counted two warm-store statements where there are three.** The
  repo-wide search finds the `SELECT COUNT(*)`
  (`akosha/storage/aging.py:462`) and the cold exporter's `SELECT`
  (`cold_exporter.py:373-381`), but the cold exporter's `DELETE`
  (`cold_exporter.py:453-456`) touches the same table. **Done 2026-12-09**:
  §1 names the delete too, and says the tier has two readers and one
  deleter.
- [x] **Three smaller items.** Five code spans in the plan carried runs of
  spaces inside them — in `BACKEND_DEFAULT_DIMS`, the DuckDB cast error,
  the `CREATE INDEX IF NOT EXISTS` span, the FastMCP attribute set and the
  xreadgroup timeout line — of which the twelfth round fixed one and the
  sweep ticked the class closed. §0.1a said "the two Bifrost rows still
  live in the Risks table are retired" when **three** are live, re-scoped
  to severity `None` rather than removed. **Done 2026-12-09**: all five
  spans corrected, and the row count corrected.

The **sixteenth** review returned findings from all three reviewers, each on
the same two documents and the same class of defect. All are fixed.

- [x] **The space-identity work needed a Oneiric change that no phase
  owned.** §2.1 requires the hot `conversations` table to gain `model` and
  `space_version`, but that DDL
  (`oneiric/adapters/vector/duckdb_hot_store.py:706-714`) and its
  positional `INSERT … VALUES (?, ?, ?, ?, ?, ?, ?, ?)` (`:1098-1110`) are
  **Oneiric's** — Akosha's `HotStore` inherits both
  (`akosha/storage/hot_store.py:72`). The bullet carried no `[oneiric]`
  tag and no release step, against the plan's own cross-repo rule; spec
  §8.2 Phase 2 omitted it too; and `CREATE TABLE IF NOT EXISTS` never
  alters a live table, so the live **3.6 GiB** `hot.db` needs a *second*
  `EXPORT DATABASE` / `IMPORT DATABASE` rebuild — the width rebuild in
  §0.7 is Phase 0 and is a different one. **Done 2026-12-09**: §2.1
  carries an `[oneiric]` task and an `[akosha]` rebuild task, and spec
  §8.2 step 14 names both.
- [x] **The plan dropped the design of record's warm-tier observability.**
  `warm_feed` appears three times in the spec — §6 Observability, O6, O7
  ("required, not optional") — and **zero** times in the plan. O6 also
  requires `warm_store.backend` and `warm_store.table` to be asserted at
  startup and carried in every aging-cycle log line, and O7 notes that
  `aging_feed.entities_count` counts rows still in **hot**, so it goes
  *down* as aging works. The plan's gate had also dropped two of spec
  §10's items ("Aging moves records and the warm row count rises",
  "`pg_dump`/restore round-trips the warm table"), and there is no `pg_dump` of
  `akosha_pgvector` and no restore runbook. **Done 2026-12-09**: §3.3
  carries the `warm_feed`, the store-identity and the size-gauge tasks,
  and the gate carries the two missing items — plus two the spec's §10
  lacked ("A pgvector similarity query returns the aged record", "the
  consumer group holds one consumer"), which §10 now carries too.
- [x] **§2.2's duplicates contract offered a non-option.** "Either the
  table carries a unique constraint the COPY honours, or the batch path
  upserts" — a COPY honours no unique constraint; it aborts on the
  conflict, which is the failure restated. **Done 2026-12-09**: the
  contract names the three real choices and asks which one is taken.
- [x] **Two residues of the thirteenth and fourteenth rounds.** Spec §10
  still said the check compares "the caller's declared" triple — the
  wording the thirteenth review rejected — and §7c's closing note still
  said §1 "names both queries" after the fourteenth round added the third
  statement. **Done 2026-12-09**: §10 compares the record's stamped
  triple, and §7c names the two queries and the one delete.
- [x] **The plan dropped the design of record's operational inventory, and
  the gap was systemic.** The sixteenth review named one instance — the
  missing `warm_feed` — and the item-by-item cross-check of the spec's §6
  found **sixteen** items with no task in this plan: the
  `CREATE EXTENSION` ownership, the 25 orphaned `vectors_akosha_warm_shard_*`
  tables and the `vectors__probe_*` leftover, the INT8→float widening, the
  pool sizing, pgbouncer's `default_pool_size`, the layered-config read,
  `warm__pg_url`'s default DSN, `SecretStr`, `ssl`/`sslmode`, the ACL
  documentation, the two data-migration notes, the backend log line's
  dimension and table name, the warm-tier e2e, the file lock, and the DSN
  reaching the launchd process. **Done 2026-12-09**: §2.5, §2.6 and §2.7
  carry them, and §3.3 carries the log line.

The **seventeenth** review returned findings from two of three reviewers —
the third's verdict was a late flush from an earlier round, and two of its
points had already been fixed when it was computed. All are fixed.

- [x] **The space check had no test.** §0.8 and the gate defer the
  wrong-model half to §2.1, and §2.1's bullets described the check
  without asking for a test — while every other enforcement point this
  plan adds (§0.4, §0.5, §2.3) carries an explicit test bullet.
  **Done 2026-12-09**: §2.1 carries a test that builds a right-width,
  wrong-model vector and asserts the warm write refuses it, plus the
  stale-stamp case.
- [x] **The aging path drops the stamp.** `AgingService._get_eligible_records`
  selects a **fixed column list** (`akosha/storage/aging.py:291-302`, and
  again at `:307-320`) that does not include `model` or `space_version`,
  and `_migrate_batch` builds each `WarmRecord` from exactly those keys
  (`akosha/storage/aging.py:225-233`). Even once the hot table carries
  the stamp, the SELECT does not fetch it. **Done 2026-12-09**: §2.1
  carries the task.
- [x] **An unspecified case in the check: a row with no stamp.** D5
  reasoned only about a row carrying an *old* space id, which presumes
  every row carries a stamp — but the two columns arrive in Phase 2, after
  the Phase 0 rebuild, so the rows written in between carry none.
  **Done 2026-12-09**: D5 and §2.1 refuse a row with no stamp, and say
  what that costs: those rows do not age into the warm tier, which the
  operator's posture — records may be lost — accepts.
- [x] **`HotRecord` is defined twice** (`akosha/models/__init__.py:28`,
  `akosha/storage/models.py:29`) — the twin of the `WarmRecord`
  duplication §2.4 resolves — and §2.1 named neither class.
  **Done 2026-12-09**: §2.1 names both.
- [x] **A broken citation, asserted as fixed.** The plan cited
  `akosha/pyproject.toml:193` for Akosha's ruff line length; there is no
  `akosha/pyproject.toml` — the file is the repository root's
  `pyproject.toml`, where `:193` is indeed `line-length = 100`.
  **Done 2026-12-09**: the prefix is dropped in both places.
- [x] **Two stale line anchors.** The spec cited `:277-299` for a probe
  that returns `None` — that range is `_probe_llama_cpp`, which returns
  `False`; the `None` returns are at `:378`, `:384`, `:385`. And it cited
  `duckdb_hot_store.py:1061-1072` for the dimension-mismatch raise, which
  is at `:1090-1091`. **Done 2026-12-09**: both corrected.
- [x] **A trivial figure disagreement.** D1's table gives 4,096 bytes for
  `vector(1024)`; the fleet-standardisation plan gives 4,104. The spec's
  number is the **payload** (4 per dimension) and the plan's is the stored
  row (`4 × dimensions + 8`). **Done 2026-12-09**: the table's column is
  labelled "payload bytes", and the difference is stated.

The **eighteenth** review returned findings from two of three reviewers; the
third **passed**, having spot-verified ~30 code citations across five repos
and confirmed that the plan and the spec agree on the constants, the D4 DDL,
the producer-stamped check, the open failure-semantics question and both
gates. All are fixed.

- [x] **The MCP push path is a fourth writer with no stamped triple.**
  `akosha_store_memory` and `akosha_batch_store_memories` take a
  caller-supplied embedding and require one
  (`akosha/mcp/tools/session_buddy_tools.py:70-150`, `:229+`); no model or
  space id crosses the wire. Its docstring and its dimension check name
  **all-MiniLM-L6-v2 at 384** — a model the contract does not name and a
  width it does not use — and the check only **warns**, so a wrong-width
  vector is accepted into the store. **Done 2026-12-09**: §2.1 carries the
  task, with the two choices stated.
- [x] **Two rebuilds of a live 3.6 GiB database, and neither document
  weighed them.** §0.7 rebuilds for the width in Phase 0 and §2.1 rebuilds
  for the space columns in Phase 2; the second already waits on the
  Oneiric release that carries the columns, so one combined rebuild is
  available if that release lands first. **Done 2026-12-09**: §2.1 carries
  the weighing, because the sequencing is the decision.
- [x] **A stale count in the audit record.** It said §12's open list holds
  **one** question — tenant isolation — where the spec says "Two remain"
  (now **four**) and this plan's own register agrees: the second is the
  failure semantics D6 leaves open, the third is the warm tier's timezone
  contract (§2.1), and the fourth is who reads the warm tier. The same
  class the twelfth round fixed for "three vector spaces". **Done
  2026-12-09**: the count is **four** — the twenty-sixth round added the
  reader question — and all four are named.
- [x] **Two unchecked boxes on items that are not actionable.** §0.8's
  "Withdrawn — the same-space failover item" and §3.2's struck-through
  "Read the PEL, not `>`" kept `- [ ]` while their sibling — the same
  pattern the fourteenth round corrected — reads `- [x]`. **Done
  2026-12-09**: both checked.
- [x] **The gate and the spec's §10 had drifted the other way.** The plan's
  gate had two items the spec's §10 lacked. **Done 2026-12-09**: §10
  carries them, and the audit record says so.
- [x] **D1 said "the one model change this design requires".** It is not
  one: the `WarmRecord` split is two, and D4's space identity adds two
  fields to each of the four model classes involved. **Done 2026-12-09**:
  D1 says so.
- [x] **A nit that did not survive checking.** The review proposed that
  D1's bytes column omits pgvector's varlena header and should read
  4,100. pgvector's own header says otherwise: the type is
  `{int32 vl_len_; int16 dim; int16 unused; float x[]}`, so the overhead
  is the 4-byte varlena header plus 4 bytes of `dim` and `unused` —
  `4 × dimensions + 8`, so **4,104**, which is the figure the
  fleet-standardisation plan quotes. **Verified and left as it is**, with
  the header now cited so the arithmetic is checkable.

The **nineteenth** review was blocked by the pool, not by the documents: two
of its three reviewers were refused a dispatch with the pool's
`rate_limited` envelope, and the third **passed** — spot-verifying ~25
citations across four repos, confirming the load-bearing cross-repo claim
(3-large at 1024, MTEB 64.0, 4,104 B/row), and finding that the fourth
writer of hot `conversations` with no stamp is already carried as a §2.1
task. Its two residual nits are fixed.

- [x] **Spec §1 opened with the claim its own first fact contradicts.** It
  said the warm tier is "a write-only sink with no consumer", while fact
  1 counts two queries and a delete. **Done 2026-12-09**: §1 now says the
  tier "is written by aging and searched by nothing", which is what fact 1
  establishes.
- [x] **"The DuckDB warm store is effectively empty" was undated**, where
  its siblings carry a measurement. **Done 2026-12-09**: both documents
  say **0 rows**, measured 2026-12-09 read-only at `data/warm/warm.db`
  (whose mtime is 2026-10-21, because aging is held off until §4.1).

The **twentieth** review returned findings from all three reviewers, two of
them the same one. All are fixed.

- [x] **Spec §10 had two items twice.** The branch added the
  consumer-group and the similarity-query assertions without removing the
  originals, so the spec's verification list carried each twice — while the
  plan's own gate lists each once, which is what the sweep record claimed.
  **Done 2026-12-09**: the later copies are gone, and §10 is a 1:1 map of
  the assertions.
- [x] **Two rules for `EmbeddingCreate.embedding_dim`.** The cross-check
  that the configured width equals `FLEET_EMBEDDING_DIM` covers the request
  model as well as the settings, and
  `mahavishnu/tests/unit/test_repositories.py:1181` builds a 256-wide
  request — so under the cross-check it raises, while the plan's impact
  analysis said it was unaffected. **Done 2026-12-09**: the cross-check is
  scoped to the **configured** widths, which is what it is for; the request
  model's default still becomes the fleet width, and the plan now says why
  the test is unaffected and what refuses a wrong-width request instead.
- [x] **Raising the dimension left the model at 384.**
  `OTelStorageSettings.embedding_model` defaults to `all-MiniLM-L6-v2`
  (`oneiric/adapters/observability/settings.py:32-34`) and is live
  (`otel.py:31`, and hardcoded again at `:161`). A 1024-wide dimension
  beside a 384-wide model is the model/width impossibility §0.5 flags
  elsewhere. **Done 2026-12-09**: §0.4 carries the task.
- [x] **A stray-looking markdown escape.** `3072\.` in the sweep list —
  main has no backslash anywhere in that file. It is not stray: mdformat
  escapes a number-and-period at the start of a line because it reads as
  an ordered-list marker. **Done 2026-12-09**: the line is rewrapped so
  the number carries its section reference, and the escape is not needed.
- [x] **A stale open box in §3.5.** It read "Whichever is chosen, the
  verification gate must assert on `conversations` row count", but (d) was
  ratified on 2026-12-06 and the gate already asserts it. **Done
  2026-12-09**: the box is checked and names (d).
- [x] **A phrase that collided with its own section.** §7.2's "A fourth
  width is hardcoded in a comparison" names 384 — and the section is
  titled "there are four widths". **Done 2026-12-09**: it reads "a fourth
  **occurrence of 384**".

The **twenty-first** review returned findings from two of three reviewers —
the third was refused a dispatch by the pool's rate limit. One of the two
findings was computed against a tree that predates the twentieth round's
fix, and is already closed. All are fixed.

- [x] **Deleting the stores has no test task.** Four suites import
  `akosha.storage.warm_store` or reach through `warm.conn.execute(...)`:
  `tests/unit/test_warm_store.py`,
  `tests/unit/test_pgvector_warm_store.py`,
  `tests/unit/storage/test_aging_warm_roundtrip.py` (`:26`, `:68`, `:87`) and
  `tests/unit/storage/test_cold_exporter.py` (`:33`, `:205`). The gate
  asserts "`warm_store.conn` is no longer referenced anywhere", which is
  unachievable until each suite is ported or deleted. **Done 2026-12-09**:
  §2.4 carries the task and names the four suites. **2026-12-10
  (twenty-ninth review)**: four was this round's count, not the tree's —
  three more suites name the deleted classes, so §2.4 now names **seven**.
  **2026-12-10 (thirtieth review)**: seven was that round's count, not
  the tree's either. **2026-12-10 (follow-up review)**: "nine" was that
  round's count too, and it was wrong — the census is larger still,
  because `akosha/storage/__init__.py:28-29` imports the deleted classes
  at module scope, so the deletion breaks the package's whole import
  surface. §2.4 now states the counting rule and the measured figure.
- [x] **COPY has no per-column cast slot, and `halfvec` needs one.** The
  working write path casts explicitly —
  `VALUES ($1, $2::vector, $3::jsonb)`
  (`oneiric/adapters/vector/pgvector.py:513-514`) — but
  `copy_records_to_table` takes its values positionally in the column's own
  input format. D1/D4 change the column to `halfvec(N)`, so the adapter
  must emit pgvector's `[...]` literal, or register a codec, or give up
  the COPY. **Done 2026-12-09**: §2.2 carries the task.
- [x] **The gate dropped three of the spec's §10 items** —
  `resolve_warm_store_config()` resolving from XDG, the warm-tier e2e
  passing with the service running, and
  `local_traces_feed.entities_count > 0`. The *tasks* existed (§2.5, §2.7,
  §3.6) but the gate asserted none, which is the defect class an earlier
  round had already fixed. **Done 2026-12-09**: the gate carries all three.
- [x] **The warm table's physical name was unsettled.** Oneiric's
  `collection_prefix` (default `"vectors_"`) turns a collection named
  `akosha_warm` into `public.vectors_akosha_warm`, and the final name is
  what decides the orphan cleanup list (spec §7a C3) — so D4's DDL, the
  plan's collection, the gate and §2.6's orphan list could not all hold.
  **Done 2026-12-09**: §2.1 carries the task, with the two ways out named.
- [x] **Already closed: the two duplicated §10 bullets.** This review was
  dispatched before the twentieth round's fix landed, and a scan of both
  documents finds no duplicated checklist item. **Done 2026-12-10**: the
  scan was re-run over the tree at this round — **342** checklist items in
  the plan, **41** in the spec, **no duplicates**. (The twenty-second
  round recorded 293 and 40; the record's "now" did not survive the items
  rounds 22–27 added.)

The **twenty-second** review returned findings from all three reviewers, and
they are of three different kinds: a misquote, a gap that would have broken
the plan's own gates, and a performance premise nobody had written down.
All are fixed.

- [x] **The shape gate was misquoted.** Spec §7.4 said
  `if embedding.shape != (384):` — but `queries.py:55` is
  `if embedding.shape != (384,):`, a *tuple*. `(384)` is an int, so the
  quote reads "compare a shape tuple to an int" and misdescribes the gate
  the plan replaces, and it contradicted three sibling quotes of the same
  line. **Done 2026-12-09**: the comma is back.
- [x] **The rebuild drops the vectors, and nothing said so.** §0.7 widens
  `conversations.embedding` from FLOAT[384] to FLOAT[1024] through the
  reference script (`session-buddy/scripts/migrate_embedding_dim.py`), but
  that script copies every row "minus the vectors" — the vector columns are
  omitted so they default to NULL, "the old vectors belong to the old
  provider's space" (`:196-205`) — and restores them only through a separate
  `--re-embed` pass over the row text (`:268-276`). That pass cannot run
  until §0.2's `openai_direct` leg is live. Between the rebuild and the
  re-embed the rows carry NULL embeddings: aging selects `embedding`
  (`akosha/storage/aging.py:291-302`), so nothing ages, and
  `DuckdbHotStore.insert` raises `ValueError` on the width mismatch
  (`oneiric/adapters/vector/duckdb_hot_store.py:1081-1092`), so the
  subscriber's writes fail too — and two of the plan's own gate items fail
  with them. **Done 2026-12-09**: §0.7 carries the re-embed task and its
  ordering.
- [x] **COPY is binary-only, so the offered escape was unreachable.**
  `copy_records_to_table` is "binary COPY" (asyncpg's own docstring), so
  "emit pgvector's `[...]` literal" cannot go through it. **Done
  2026-12-09**: the task names `copy_to_table(format='text')` — which
  asyncpg's `copy_to_table` does take — or a halfvec binary codec.
- [x] **A filtered ANN query needs `hnsw.iterative_scan`.** D2/D4 put a
  per-tenant `system_id` predicate on one unpartitioned HNSW index, and
  the live extension is pgvector 0.8.6; `hnsw.iterative_scan` (0.8.0 and
  later) is what lets a filtered query fill its `limit`, and it is off by
  default. **Done 2026-12-09**: §2.1 carries the task and the gate
  carries it too.
- [x] **The gate checked a plan, not a performance.** `EXPLAIN` showing an
  index scan is not a result, and the query that matters is the *filtered*
  one. **Done 2026-12-09**: the gate now wants a full `limit` from a
  tenant-filtered top-10 and the repo's own targets of 50 ms p50 and
  200 ms p99 (`docs/ARCHITECTURE.md:397-398`).
- [x] **pgbouncer's mode and version were unstated.** `COPY FROM STDIN`
  inside a transaction-pooled session needs pgbouncer 1.21 or later, and
  the settings name only `default_pool_size=20`
  (`settings/akosha.yaml:66`); two processes at `max_size` 10 each is
  exactly 20, with no headroom on a per-user-and-database pool. **Done
  2026-12-09**: §2.5 carries the task.
- [x] **D1's recall table was extrapolated silently.** The measurement was
  against *exact* float32 neighbours over 20,000 vectors at 384 dimensions;
  per-component precision transfers, **ANN ranking may not**. **Done
  2026-12-09**: D1 marks the ANN ranking as an assumption to re-verify.
- [x] **The timezone contract was an operator choice in neither
  register.** The plan's §2.1 says to pick one, and the branch's own §0.1b
  requires D6-style choices to be in both. **Done 2026-12-09**: it was the
  third open question in the spec's §12 and in the plan's register, and
  the counts followed. The count is now **four** — the twenty-sixth round
  added the reader question — so this bullet's "third" is its state at
  that round, not the count today.

The **twenty-third** review returned findings from all three reviewers, and
two of them were mine: a false claim about the hot store's failure mode,
and another half-applied fix. All are fixed.

- [x] **A false claim, in two places.** The plan said an unreachable
  provider at boot "yields a hot store with no `conversations` table, and
  the subscriber's writes go nowhere". It does not: `create_hot_store`
  returns a `HotStore` unconditionally
  (`akosha/storage/__init__.py:91-119`), and `HotStore.__init__`
  (`akosha/storage/hot_store.py:89-107`) hands the resolved width to
  `DuckdbHotStore.__init__`, which creates `conversations` with
  `embedding FLOAT[N]` at construction. An unreachable provider yields a
  **384-wide** table, not no table — and the silent modes are the ones the
  spec already names (§7.4, §7d.2): the mock's meaningless vectors pass
  every width check, or real-width vectors raise "embedding dim mismatch
  (expected 384, got 768)". **Done 2026-12-09**: §0.1b and §0.3's premise
  say so.
- [x] **Another half-applied fix of mine.** The twentieth round scoped the
  `FLEET_EMBEDDING_DIM` cross-check to the *configured* widths and
  excluded `EmbeddingCreate` — but only in the plan. Spec §7.6 still
  said a default construction of `EmbeddingCreate()` "would fail to build
  at all", which is the wording that round rejected, so the spec's reason
  for raising that default was void. **Done 2026-12-09**: §7.6 now
  matches §0.4.
- [x] **The DDL's owner was unmarked.** The spec says three times that
  Akosha never owns SQL, and §2.1 assigned "Create `akosha_warm`" and its
  HNSW index as *unmarked* tasks — which, under the plan's own rule, means
  Akosha. This branch fixed the identical defect for the sibling hot-table
  DDL and missed it here. **Done 2026-12-09**: both tasks are marked
  `[oneiric]`.
- [x] **C3's typed-column API had no task.** Oneiric's `create_collection`
  hardcodes `embedding vector({dimension})` and an `ivfflat` index, and
  `_write_documents` hardcodes `$2::vector`; it has no `halfvec`, no typed
  columns, no `copy_records_to_table`, and its only filter is
  `metadata @> $2::jsonb`, so an indexed `system_id` needs a predicate API
  it does not have. Spec §7a's C3 calls that "an API design, not three
  bounded changes", and nothing in the plan owned it. **Done 2026-12-09**:
  §2.1 carries it.
- [x] **C4's ordering constraint was dropped.** The layered-config read
  "must not land before the unified store exists" (spec C4), and §2.5
  carried it unguarded. **Done 2026-12-09**: §2.5 names the constraint.

The **twenty-fourth** review was blocked by the pool for two of its three
reviewers; the third found two real defects, one of them in a fix this
branch made two rounds ago. All are fixed.

- [x] **The re-embed embeds at Session-Buddy's width, which is 768.** The
  script's `--re-embed` pass calls `generate_embedding(str(text))` with
  **no width argument** (`session-buddy/scripts/migrate_embedding_dim.py:310`),
  so the vectors come out at `DEFAULT_EMBEDDING_DIM = 768`
  (`session_buddy/memory/embedding_dim.py:39`) — and the OpenAI legs send
  `dimensions: OPENAI_EMBEDDING_DIM`
  (`session_buddy/reflection/embeddings.py:323`, `:339`). A 768-wide vector
  cannot go into `FLOAT[1024]`, so the re-embed §0.7 now requires would
  fail the very gates §0.7 names. **Done 2026-12-09**: §0.7 says the
  dependency is Session-Buddy's *width*, not §0.2's leg, and schedules the
  width move ahead of the rebuild — `generate_embedding` already takes a
  width (`session_buddy/reflection/embeddings.py:485`), so the re-embed
  passes `width=1024`.
- [x] **The MTEB delta's baseline was wrong.** §7.6's "the advantage is a
  measured +1.7 to +1.8 MTEB" is the advantage over **option A**
  (3-small at 1536); the fleet's live chain is **3-large at 768** (§7.5),
  and interpolating 3-large's MRL curve to 768 gives ≈63.4, so
  **768 → 1024 is ≈ +0.6**. **Done 2026-12-09**: §7.6 names the baseline
  for both.

The **twenty-fifth** review was degraded: one reviewer's response carried
no verdict block at all, and the two that ran were the same agent on
different passes. They found that **the plan has moved past the spec** —
three requirements live only in the plan — plus a prerequisite with no
owner. All are fixed.

- [x] **The design of record still mandates a batch writer that cannot
  write the column.** D7, §6 "Write path" and §8.2 step 15 all specify
  `insert_batch` via asyncpg's `copy_records_to_table`, which is binary
  COPY — no per-column cast slot, where the working write path casts
  explicitly (`VALUES ($1, $2::vector, $3::jsonb)`,
  `oneiric/adapters/vector/pgvector.py:513-514`). Against D4's
  `halfvec(N)` column the plan had already proved this unreachable and
  named `copy_to_table(format='text')` or a halfvec binary codec — but the
  spec never mentioned either. **Done 2026-12-09**: all three places in
  the spec carry the requirement.
- [x] **The spec never ratified `iterative_scan`,** so the plan's two new
  gate items asserted requirements the design of record had never made.
  **Done 2026-12-09**: D2 carries the requirement, including that the
  check is on a *filtered* query.
- [x] **The Phase-0 rebuild's new prerequisite had no owner.** §0.7
  depends on Session-Buddy's width constants moving to 1024, and the only
  mention was §3.9 — a Phase 3 section the plan calls independent of
  Phases 0–2. The owner exists elsewhere: `REQ-FLEETSTD-011` in
  mahavishnu's fleet plan ("Session-Buddy declares the embedding width
  once", `implementation_repo: session-buddy`), whose step is "Move 768 →
  1024 in both constants, atomically". **Done 2026-12-09**: §0.7 carries
  a `[session-buddy]` task naming it, and §0.1a and §3.9 point at it.
- [x] **The silent-failure shape was not stated.** With the legs declared
  768, `generate_embedding(text, width=1024)` returns `None` —
  `_eligible_legs` skips a leg whose declared width differs — so the
  re-embed skips every row and the corpus stays NULL-embedded **while the
  row-count gates still pass**. **Done 2026-12-09**: the plan and the spec
  both say so, and both gates now assert a non-NULL embedding, not just a
  row count.
- [x] **A misquote of D2.** The plan called the short filtered result set
  "the recall cliff D2's own trade-off accepts"; D2's trade-off is
  logical-versus-physical tenant isolation, not ANN recall. **Done
  2026-12-09**: corrected.

The **twenty-sixth** review returned findings from all three reviewers, and
the sharpest one was about this branch's own last commit: the requirement
was **appended beside the mandate** it invalidated. All are fixed.

- [x] **The design of record still mandated the batch writer the diff had
  just proved unusable.** §0.1b recorded the finding as closed because
  "all three places in the spec carry the requirement" — but D7 still
  *mandated* `copy_records_to_table`, and the new paragraph beside it
  said that method is binary-COPY-only and cannot write D4's `halfvec(N)`
  column. A requirement appended beside a mandate does not replace it.
  **Done 2026-12-09**: the four mandates (spec D7, §6 "Write path", §8.2
  step 15, plan §2.2) now *state* the three-way choice —
  `copy_to_table(format='text')`, a halfvec binary codec, or a per-row
  upsert — instead of naming the method the next paragraph disqualifies.
- [x] **Phase ownership of the width move contradicted itself.** The new
  §0.7 bullet calls `REQ-FLEETSTD-011` "a Phase 0 prerequisite, not a
  Phase 3 task" and §3.9 agrees — but the *adjacent* §0.7 bullet still
  said the move "is §3.9, a Phase 3 task this plan calls independent of
  Phases 0–2", and the spec's §8.2 still headed Phase 3 "independent of
  0–2" while the plan and §8.3 claimed Phase 3 had no dimension
  dependency. **Done 2026-12-09**: the stale sentence is gone, §3.9 says
  the move is Phase 0's, and both documents' Phase-3 statements carry
  the exception. **2026-12-10 (twenty-seventh review)**: that Done clause
  overclaimed — it was true of two of the five statements that assert
  Phase-3 independence, not of all five. The plan's Phase-3 heading and
  the spec's §8.1 item 4 were still unqualified; both now carry the
  exception, and the twenty-seventh round's bullet below enumerates the
  five.
- [x] **The open-question counts were stale again.** The plan's audit
  record still quoted §12 as "Two remain" and said "the count is two" —
  where the spec said three. **Done 2026-12-09**: the count is four (the
  reader question is new), and both registers agree.
- [x] **The warm tier has no reader, and the gate assumed one.** D7's API
  has no search method, `search_similar()` has no caller, and no MCP tool
  searches the warm tier — so §1's "searched by nothing" is true while
  the gate certifies a filtered ANN top-10 on an index with no product
  caller. **Done 2026-12-09**: the question is in both registers (it is
  the operator's scope call) and §2.2 carries the two ways out.
- [x] **Two gate items had no owning task.** The `pg_dump`/restore
  round-trip and its runbook, and `knowledge_graph_feed`'s
  `edges_count > 0` (the live cycle logs `edges=0`). **Done 2026-12-09**:
  §2.6 owns the runbook, and the gate names Phase 3's producer work as
  the owner of the edges.
- [x] **§1's count was short.** Four SELECTs touch the warm tier's
  `conversations` — the count, the exporter's select, and the warm
  store's own two lookups (`akosha/storage/warm_store.py:185-188`,
  `:220-223`) — plus its `UPDATE` (`:198`) and the exporter's `DELETE`.
  **Done 2026-12-09**: §1 names all six and says which go away with the
  store's deletion.

The **twenty-seventh** review returned findings from all three reviewers,
and all three named the same two classes: the open-question count and
Phase-3 independence. Both were classes this branch had already fixed
once and fixed only in part. All are fixed below, and both classes are now
**enumerated** — so the next round verifies a list instead of hunting for
instances.

- [x] **The open-question count was stale in four places, not the two the
  twenty-sixth round fixed.** The spec's §12 says **Four remain** and both
  registers list four, but four prose counts in this plan still read three
  or fewer: §0.1b's `conversations`-writer bullet ("the open list holds
  **three** questions"), §0.1b's failure-semantics bullet ("the register
  counts **three** open questions"), §0.1b's register-disagreement bullet
  ("the open list holds tenant isolation and the failure semantics" — no
  count at all), and §0.1b's stale-count bullet ("now **three**").
  **Done 2026-12-10**: all four read **four** and name the fourth — who
  reads the warm tier. §0.1b's timezone-contract bullet now marks its
  "third" as the state at that round, so the next reader cannot take it
  for the count today. **The count's two sources of truth are the spec's
  §12 and this plan's Open-decisions register**; every other mention of
  it in this plan is a restatement and must agree with them.
- [x] **Phase-3 independence was asserted in five places, and the
  twenty-sixth round fixed two of them.** Five statements assert that
  Phase 3 is independent of Phases 0–2: this plan's preamble, this plan's
  Phase-3 heading, the spec's §8.1 item 4, the spec's §8.2 Phase-3
  heading, and the spec's §8.3. The twenty-sixth round corrected the last
  two; the plan's Phase-3 heading and the spec's §8.1 item 4 were left
  unqualified, so a reader landing on either would still schedule
  Session-Buddy's width move in Phase 3 — and §0.7 records what that
  costs: the re-embed skips every row, the corpus stays NULL-embedded, and
  "the row-count gates still pass; that is what makes it silent."
  **Done 2026-12-10**: both carry the exception, and all five statements
  now name Session-Buddy's width move (`REQ-FLEETSTD-011`) as the Phase 0
  prerequisite. **All five are the complete set** — this plan's §3.9 and
  the spec's §8.2 step 7 state the exception directly, so they are not
  independence assertions and need no exception wording of their own.
- [x] **The twenty-sixth round's Done clause claimed both documents'
  Phase-3 statements carried the exception, and it was false.** The clause
  was true of two of five statements. **Done 2026-12-10**: the claim is
  corrected in place above, and the two statements it missed are fixed.

The **twenty-eighth** review returned findings from all three reviewers,
and the first thing they did was confirm the two recurring classes closed:
all five Phase-3 independence statements carry the exception, and the
open-question count reads four at both sources of truth with every prose
restatement agreeing. **The enumeration worked.** What the round found
instead were five statements that are false as written — in the classes
this branch has seen before: a deletion that names some dependents and not
all, a count in the audit record that has aged, a line span that measures
the file rather than the thing it names, and metadata that dates the
document before its last edit. All are fixed.

- [x] **The quantiser deletion named no test, and two suites break.** §2.4
  deletes `quantize_embedding`/`dequantize` (`aging.py:498-519`) and
  `_quantize_embedding` (`aging.py:343`) but named only the four suites
  that depend on the *store* deletion.
  `tests/unit/storage/test_aging.py` imports `QuantizedVector`,
  `dequantize` and `quantize_embedding` at **module scope** (`:21-25`) —
  a collection-time `ImportError` for the whole file, not a failing test —
  and it is a quantiser round-trip suite, so it is deleted with the
  quantiser. `tests/test_aging_service_coverage.py` imports
  `_quantize_embedding` (`:6`) and calls it five times (`:226`, `:232`,
  `:238`, `:244`, `:250`); that suite covers the service's methods rather
  than the quantiser, so the five calls go and the suite stays.
  `QuantizedVector` (`aging.py:485-495`) is then named only inside
  `aging.py` itself and is deleted with it. **Done 2026-12-10**: §2.4
  carries all three and says per file whether it is deleted or ported.
- [x] **The unified store had no owner after §2.4.** With both store
  classes deleted, `akosha/storage/__init__.py:305-310`'s
  `create_warm_store` still declared `-> WarmStore | PgvectorWarmStore`
  and returned one of them — an annotation naming two types that no longer
  exist. No bullet repointed the factory, `AgingService` or
  `ColdExporter` at Oneiric's adapter. **Done 2026-12-10**: §2.4 named
  the references across the files that name the deleted classes *as of
  that round* — `akosha/storage/__init__.py` (`:28-29`, `:75`, `:79`,
  `:276`, `:310`, `:356`, `:357`, `:362`), `akosha/main.py` (`:14`, `:20`,
  `:154`, `:241`, `:583`), `akosha/mcp/server.py` (`:35`) and
  `akosha/storage/cold_exporter.py` (`:29`). **2026-12-10 (thirteenth,
  fourteenth and fifteenth reviews)**: this box said "**every**
  reference, across all **four** files", and it was wrong twice over —
  **this box's own list** omitted `akosha/storage/aging.py` (`:18`,
  `:37`), which §2.4 named at that round, and "every reference" was a
  completeness claim from a snapshot. **The count in this box is now
  stated as what it is — the count at that round** — and the enumeration
  is a snapshot the implementer re-derives. §2.4 has since gained three
  further code sites (`akosha/mcp/server.py:1947`'s cast,
  `akosha/storage/__init__.py:297`'s isinstance,
  `akosha/storage/cold_exporter.py:240`'s annotation).
- [x] **`fetch_older_than` had no adapter to implement it.** D7's store API
  lists the method, but Oneiric's `PgvectorAdapter` exposes only `search`,
  `insert`, `upsert`, `delete`, `get`, `count`, `create_collection`,
  `delete_collection` and `list_collections`
  (`oneiric/adapters/vector/pgvector.py:65-303`) — **none of them
  time-bounded**. **Done 2026-12-10**: §2.2 carries the gap and the two
  ways out — the adapter gains the method, with `hnsw.iterative_scan`
  named because a time-filtered query over an HNSW index needs it, or the
  API drops the method and the exporter keeps its own query.
  `insert_batch` is now tagged **[oneiric]**: the store-level API is
  Oneiric's adapter, so the method that has to grow on it says so.
- [x] **Two counts in the audit record had aged.** The twenty-second
  round's "a scan of both documents now finds no duplicated checklist item
  — 293 in the plan, 40 in the spec" was true when written and false
  now: the tree the twenty-eighth round reviewed carried 342 plan items
  and 41 spec items, and the scan had not been re-run. **Done
  2026-12-10**: the scan was re-run over the tree this round commits
  (`cbdc2b2`) — **352** checklist items in the plan, **41** in the spec,
  **no duplicates** — and the twenty-second round's numbers are kept as
  the state at that round. **2026-12-10 (twenty-ninth review)**: the
  scan is re-run at every round, because **a plan that states its own
  checklist count changes the count when it says so** — this round's
  tree carries **361** plan items and **41** spec items, no duplicates.
  **Read the number as a property of the tree it was measured on**, not
  of the branch's tip; the commit is the anchor.
- [x] **The metadata understated the revision.** The plan's frontmatter
  `last_reviewed` and the spec's "Revised" line both read 2026-12-09,
  while the 2026-12-10 round had changed each file. **Done 2026-12-10**:
  both now read 2026-12-10 and name what that round changed.
- [x] **The class's span measured the file, not the class.**
  `PgvectorAdapter` was described as running from `:143` to `:715`, but
  `:709-715` is the module-level `__all__` — the class body ends at
  `:706`, confirmed with `ast` rather than by eye. **Done 2026-12-10**:
  all three span claims say `:143`–`:706` and name what the last seven
  lines are, and the eighth round's Done clause — which claimed "all
  three call sites ... give the class's span" when one of the three gives
  only the start line — is corrected in place.
- [x] **The spec said "all three defaults move" and then exempted one of
  the three.** §7.6 read "All three default to `384` ... so the defaults
  move to the fleet width (`1024`)", and two sentences later
  "`SemanticConfig.embedding_dimension` keeps its `384`" — one of the
  three exempted right after all three were moved. The plan had it right
  (§0.4: "Two of the three fields' defaults become the fleet width", with
  `SemanticConfig` kept at 384 in its own bullet). §7.6 also said the
  three caps bound "the *configured* width", but
  `EmbeddingCreate.embedding_dim`
  (`mahavishnu/core/repositories/embeddings.py:78-80`) bounds a *request*
  width — which §7.6 says itself, further down. **Done 2026-12-10**: §7.6
  says two of the three defaults move, names `SemanticConfig` as the
  third, and scopes the "configured width" clause to the two configured
  fields.

The **twenty-ninth** review returned findings from two of three reviewers —
the third was refused a dispatch, not a review — and the two that did
report found six things. **Two of the six were this branch's own**: a file
count taken from a truncated search, and a line citation taken from a
docstring instead of an import. All are fixed.

- [x] **The third reviewer was refused a dispatch, and its `block` verdict
  was about the dispatch, not the branch.** `python-pro` returned
  `block` — "No pool available that can honour task['cwd']" — because the
  pool registry was empty, so the dispatch had nowhere to land. **Done
  2026-12-10**: a `merge-review` pool is spawned (type mahavishnu,
  workers 1–10, worker type `terminal-claude`). The spawn is idempotent
  by name, so the next round's dispatch has somewhere to go.
- [x] **§2.4's file count was short, and the count came from a truncated
  search.** The twenty-eighth round's fix said "**four** files still name
  them" — and the search behind that number was cut off at twenty lines
  of forty. The file that fell off the end was `akosha/storage/aging.py`,
  which names the deleted classes twice: the import at `:18` and the
  `warm_store: WarmStore` annotation on `AgingService.__init__` at `:37`.
  It is **five** files — the count at that round. **Done 2026-12-10**:
  §2.4 named all five.
- [x] **Three more suites break than the four named.** The gate asserts
  "`warm_store.conn` is no longer referenced anywhere", and three suites
  that name the deleted classes were unnamed:
  `tests/unit/test_warm_store_config.py` (imports both at `:193`, `:205`,
  `:218`; asserts on the constructed class at `:200`, `:211`, `:225`),
  `tests/integration/test_full_integration.py:11` (a **module-scope**
  import, so a collection-time `ImportError`; it constructs one at `:23`),
  and `tests/unit/test_graceful_shutdown.py:296` (monkeypatches
  `main_module.WarmStore`, then calls `main_module.test_storage()`).
  **Done 2026-12-10**: §2.4 names **seven** suites, and the twenty-first
  round's "four" is marked as the count at that round. **2026-12-10
  (thirtieth review)**: seven was this round's count, not the tree's —
  `tests/scripts/test_data_ingestion.py` belongs in the list, and
  `tests/unit/test_aging.py` was added on the mistaken reading that a
  `warm_store.conn` text hit is a dependency. **2026-12-10 (follow-up
  review)**: §2.4's census is corrected to the **measured** figure with
  the counting rule stated, and the two earlier rounds' "four" and
  "seven" remain marked as the counts at those rounds.
- [x] **Two line citations were wrong, both mine.** The spec cited
  `oneiric/adapters/vector/duckdb_hot_store.py:703` for the interpolated
  `embedding FLOAT[{self._embedding_dim}]` column — `:703` is the
  comment `# raises.`; the column is at `:710`, under the
  `CREATE TABLE IF NOT EXISTS` at `:706`. And §2.4 said
  `tests/test_aging_service_coverage.py` "imports `_quantize_embedding`
  (`:6`)" — `:6` is where the module's **docstring** lists the name; the
  suite's only akosha import is `AgingService, MigrationStats` (`:19`),
  and it calls the method through the instance. **Done 2026-12-10**:
  both citations are corrected, and §2.4 now says the suite *calls* the
  method five times and imports nothing.
- [x] **One 2026-11-17 measurement was carried as two numbers.** The spec's
  C5 and O9 said "659 pending entries" while the raw `XINFO` it quotes in
  §7d.12 says `pending: 660` — and O9 asserted that "the 659 figure is
  the 2026-11-17 measurement", contradicting its own evidence. **Done
  2026-12-10**: every occurrence reads **660**, and O9 says where the
  number comes from.
- [x] **The preamble listed a change that has already landed.** The
  preamble carried the "eight-line change in
  `mcp_common/server/telemetry.py`" as outstanding. It is done:
  `mcp_common/server/telemetry.py:284-285` sets `task_class` and
  `selector` on every `tools/call` span, and `_annotate_result` (`:295`)
  sets the outcome. **Done 2026-12-10**: the preamble says so, and only
  the Oneiric release is left outstanding.
- [x] **The `warm_feed` had no producer contract.** Aging is off for the
  whole implementation window — §4.1's hold-off knob gates both the
  hourly loop (`akosha/mcp/server.py:1965`) and the boot pre-warm
  migration (`:2038`), and `AKOSHA_SKIP_AGING=1` removes the warm store
  entirely (`server.py:1924`) — so the warm tier's table holds **0 rows**
  (§2.6) through Phases 0–3. An empty feed is scored by `mcp_common`'s
  `is_healthy` (`mcp_common/health/feed.py:202-224`): DEGRADED when the
  producer is running and `cycles_total == 0`, FAILED when it is not,
  WARMING_UP only after a cycle. A DEGRADED or FAILED feed makes
  `worst_severity >= 2`, so `http_ok = (worst_severity < 2) and not infra_failure` (`akosha/mcp/server.py:304`) turns `/health` into **503**,
  and `data_feeds_ok` goes false (`server.py:2400-2410`). **Done
  2026-12-10**: §3.3 carries the contract — what `ingester_running` and
  `cycles_total` mean for a feed whose producer is the aging service, how
  a legitimately empty tier is told from O6's split brain (both have
  `entities_count == 0`), and what a feed whose backing table does not
  exist reports.
- [x] **The size gauge named the wrong sibling.** §3.3's task pointed at
  `cold_store_size_bytes`, which lives in `akosha/monitoring/metrics.py`
  — declared with no `registry=`, so on prometheus_client's **default
  REGISTRY** — while the served `/metrics` route
  (`akosha/mcp/server.py:2616`) renders `generate_metrics()`, which
  serialises `get_metrics_registry()`. The sibling is not scrapeable, and
  a new gauge beside it would not be either. The served registry already
  has `akosha_store_size_bytes{tier}`
  (`akosha/observability/prometheus_metrics.py:404-410`) and its setter
  accepts `warm_bytes` (`:466-470`), but `update_store_sizes` (`:441`) has
  **no production caller** — only two test files call it — so
  `akosha_store_size_bytes{tier="warm"}` is declared and never set.
  **Done 2026-12-10**: §3.3's task is to *call* `update_store_sizes` with
  the warm tier's bytes, not to declare a second gauge, and it says what
  happens to the never-set `akosha_warm_store_size_bytes` on the unserved
  registry. The spec's Observability checklist carries the same
  correction.

The **thirtieth** review **passed**: `python-pro` and `architecture-council`
both returned `pass`, `critical-audit-specialist` returned
`needs_adjustment`, and `aggregate_verdicts` returned *proceed* — no
block, two passes — so the branch **landed** on akosha's `main` as
`ccf2610`, with the gate clean and the push held back by the
consolidation gate because the branches behind it still carry unmerged
commits. The push is the operator's, and the gate's hold-back is the
gate doing its job.

The one finding the round left open is a census, and it is this branch's
own recurring class: §2.4's list of the suites that break when the
stores are deleted named **seven**, and the tree's answer is larger
still. It is fixed here, in a follow-up branch, rather than left standing
on `main`.

- [x] **The suite census was wrong, and two rounds of review found out
  which way.** §2.4 named seven suites; this branch's first correction
  said nine; the census is larger than both, because
  `akosha/storage/__init__.py:28-29` imports both deleted classes at
  module scope, unguarded — deleting the two modules breaks
  `akosha.storage` itself, and with it every suite that imports it. §2.4
  now states the counting rule and gives the **measured** figure: an AST
  walk of module-scope imports that follows **parent packages** and
  resolves relative imports finds **55 suites importing
  `akosha.storage*` directly** and **65 more reaching it indirectly** —
  120 at collection — and a further tier that reaches storage only
  through a *function-scope* import, so it breaks when the code runs
  rather than at collection.
  **The figure is a property of the import graph, so the implementer
  re-measures it**; independent walks have produced 87, 110 and 120
  because they follow different parent packages and count different
  scopes, and the remediation does not depend on which is right. **The
  walk's own bugs are the lesson here, three times**: the first version
  prefixed the package directory twice when resolving a module path, and
  so reported "none reach it indirectly" — a clean zero produced by a
  broken tool, not by a clean graph — the second forgot that
  importing `akosha.mcp.tools.foo` executes `akosha/mcp/__init__.py`, and
  the third applied a rule that ignored the very mechanism the same
  paragraph names: three suites (`test_group_registers_wiring.py:21`,
  `test_knowledge_graph_feed.py:42`, `test_mcp_server_lifespan.py:12`)
  were filed as function-scope breakers when all three import
  `akosha.mcp.*` at **module scope** and so break at collection like the
  rest. **The third tier is now stated as a measurement and not
  enumerated** — the enumeration was what carried the mistake, and
  its membership changes with the walk. **2026-12-10 (sixth review)**: the
  cross-tier fact this branch named was wrong too.
  `tests/unit/test_pgvector_warm_store.py` is **not** in the third tier:
  it loads the deleted module by path and `exec_module`s it at module
  scope (`:74`, `:156-162`, no try/except), so it raises
  `FileNotFoundError` at **collection** — while its function-scope
  `akosha.storage.sharding` imports (`:1191`, `:1216`) resolve through
  the `sys.modules` stub it installs (`:105-106`) and never reach the
  package. So it is in the seven, and repointing the package does not
  help it. **The gate's grep is scoped too**: §2.4 had called it a
  "repo-wide `warm_store.conn` text grep", but this plan and the spec
  both carry the literal themselves, so read literally the gate could
  never pass — the defect class this plan already records as "a gate no
  task satisfies". It now searches `akosha/` and `tests/`, and **the
  gate's rule is that the grep skips comment lines**, so the one
  `akosha/` hit that is not code — a **comment**, at
  `akosha/mcp/server.py:1931` — is not a reference. **2026-12-10
  (eighth review)**: that sentence was false, twice over, and both
  corrections matter. `akosha/` carries **five** `warm_store.conn`
  hits, not one — four are **code** (`akosha/storage/aging.py:461`,
  `:462`, `akosha/storage/cold_exporter.py:373`, `:449`), each already
  owned by a task (§2.4's `get_migration_stats` bullet, §4.3's exporter
  move). And the gate's `.conn` pattern **cannot see the failures the
  census is about**: the subject is *imports*, and seven module-path
  import lines carry no `.conn` text at all
  (`akosha/main.py:14`, `:20`, `akosha/mcp/server.py:35`,
  `akosha/storage/cold_exporter.py:29`, `akosha/storage/aging.py:18`,
  `akosha/storage/__init__.py:28`, `:29`). **The gate now greps the
  imports too**, and names the seven. **A gate can be satisfiable and
  still insufficient**, and the second failure is the worse one: the
  first blocks work, the second lets it through. **2026-12-10 (ninth
  review)**: two more corrections to that same text. The claim that all
  seven are "a collection-time `ImportError`" was false — four of them
  (`akosha/main.py:20`, `akosha/mcp/server.py:35`,
  `akosha/storage/cold_exporter.py:29`, `akosha/storage/aging.py:18`) sit under `if TYPE_CHECKING:` and never execute, so
  they break the **type checkers**, not collection; only `main.py:14`
  and `akosha/storage/__init__.py:28`, `:29` are module-scope. And the
  class-name pattern was unanchored, so a bare `WarmStore` also matched
  `class TestGetWarmStorePath:` — a surviving API, `get_warm_store_path`,
  re-exported at `akosha/storage/__init__.py:86` — a docstring, and the
  log lines at `akosha/main.py:257`, `:267` and `:563`, none of which
  §2.4 tasks. The pattern is now anchored (`\bWarmStore\b`) and the
  rule is stated once for both greps: **code only — no comments, no
  prose, no string literals.** **2026-12-10 (tenth review)**: one more
  suite was named nowhere while §2.4 asserted exclusivity — "**One more**
  breaks at collection and also needs an edit of its own".
  `tests/unit/test_main_lifecycle.py` is the sibling caller:
  `TestStorageHelper.test_storage_runs_and_cleans_up` (`:637-660`)
  imports `akosha.main.test_storage` (`:652`) and awaits it (`:659`), and
  `test_module_main_block_executes` (`:678`) asserts
  `"asyncio.run(test_storage())"` in `main.py`'s **source text** — so
  **deleting** `test_storage()` (`akosha/main.py:571`, whose `WarmStore` construction is at `:583`) breaks
  it with an `ImportError` at `:652`, and **repointing** it breaks it
  with a DSN failure — neither is a clean collection error. §2.4 now names it and drops the exclusive "one
  more". **The same review's second finding was checked and rejected**:
  it claimed `akosha/mcp/server.py` reaches `akosha.storage` at `:28-29`
  and that `:30` is blank. It is not — `:29` is
  `from akosha.storage.duckdb_query_log import apply_query_log` and
  `:30` is `from akosha.storage.hot_store import HotStore`, so the
  range is `:29-30` as the plan says, and `:31` is the blank line. The
  plan keeps `:29-30`. **2026-12-10 (eleventh review)**: the exclusion
  rule was still one notch too coarse, and it was the rule — not the
  enumeration — that was wrong. "No string literals" exempted
  `akosha/mcp/server.py:1947`'s
  `cast("WarmStore", create_warm_store(backend="duckdb-ssd"))`, which is
  a forward reference the type checkers resolve: once `WarmStore` is
  deleted it goes red, and the grep went green with it alive. The
  `monkeypatch.setattr` targets at
  `tests/unit/test_graceful_shutdown.py:296` and `:319` are the same
  kind of string. The enumeration was short too — four log-message
  strings, not three (`akosha/main.py:257`, `:267`, **`:558`**,
  `:563`). **The rule is now "excluded by enumeration, not by
  pattern"**, with the comments, the docstrings and the log strings
  listed, and **a string literal that names a symbol counts as code**.
  The gate greps and then resolves each remaining hit by hand, because
  no pattern tells a log message from a reference.
  **2026-12-10 (twelfth review)**: the enumeration was incomplete a
  third time — `akosha/main.py:234` (a comment) and
  `tests/unit/test_warm_store_config.py:234` (a docstring) were
  unlisted, so "everything else is a reference to repoint" misfiled
  them — and the `PgvectorWarmStore` side had no exclusion coverage at
  all. Three **code** sites were also missing from §2.4's repoint list:
  `akosha/mcp/server.py:1947`'s `cast("WarmStore", …)`,
  `akosha/storage/__init__.py:297`'s `isinstance` check, and
  `akosha/storage/cold_exporter.py:240`'s parameter annotation. **The
  durable fix is to stop claiming completeness from a list of a moving
  tree** — the same shape as the plan's own checklist count, which this
  branch already learned not to restate. **The rule binds** ("every hit
  is resolved by hand; comments, docstrings and log-message text are
  excluded, and everything else is a reference to repoint"), the
  excluded-hit list is explicitly a **snapshot of the tree at this
  round**, and the **code** references — the load-bearing list — live in
  §2.4. One more correction: `test_storage` is
  *defined* at `akosha/main.py:571`; `:583` is the `WarmStore` line
  inside it. **2026-12-10 (thirteenth review)**: the snapshot's fallback
  clause was pointed the **unsafe way**, and that is the finding that
  matters. "treats a hit it omits as one more exclusion" told the
  implementer to *skip* whatever the snapshot did not list — which is
  the false-green gate this branch exists to prevent, and it
  contradicted the rule two lines above ("everything else is a reference
  to repoint"). **The rule is now: an unclassified hit defaults to
  *reference*, never to exclusion**, and the snapshot is a reading aid,
  not a permission slip. A second finding was checked and **rejected**:
  it claimed `tests/unit/test_main_lifecycle.py` has no module-scope
  `akosha` import and so fails at run time. It does — `:31` is
  `from akosha.main import (` at **module scope**, the same anchor its
  sibling `test_graceful_shutdown.py:12` uses — so it breaks at
  collection, and §2.4's lead-in was right while its *mechanism* cited
  the function-local lines (`:652`, `:678`) instead of `:31`. §2.4 now
  cites `:31`, and names `akosha/main.py:12` for the chain. The
  completeness claim about §2.4's code list is withdrawn, and the path
  qualification in one parenthetical is now uniform.
  **2026-12-10 (fourteenth review)**: three more, all in the gate
  text. The completeness claim was still asserted in two places —
  the gate bullet said §2.4's list "is the load-bearing one", and the
  twenty-ninth round's audit box still said "§2.4 names every
  reference, across all **four** files", which was false on its own
  terms: §2.4 now names **five** files (`akosha/storage/aging.py`
  was missing) and three further code sites, and
  `tests/unit/test_warm_store_config.py`'s constructions at `:243`,
  `:251` and `:259` are code references to the deleted classes that
  §2.4 does not list at all. Both claims are now stated as what
  they are — a count at that round, and a snapshot to re-derive.
  "Seven module-path import lines exist today" was `akosha/`-scoped
  while the gate's scope is both trees, and `tests/` adds **eleven**
  more; both counts are now in the text. And **one reference has no
  greppable token at all**:
  `akosha/mcp/server.py:1952`'s
  `apply_query_log(getattr(aging_warm_store, "conn", None), "warm")`
  reaches the connection through `getattr`, so no grep for `.conn` or
  for the class names ever meets it. The runtime effect is benign
  (`apply_query_log` returns `None` for a `None` connection), but the
  plan's own rule calls it code, and the gate now carries it as a
  **named** site rather than a searched one — the first reference in
  this census that no pattern can reach.
  Sites §2.4 had been citing were
  dropped by this branch's rewrite and are cited again
  (`test_aging_warm_roundtrip.py` `:68` and `:87`), and
  `tests/unit/test_warm_store_config.py`'s six import sites (`:193`,
  `:205`, `:218`, `:241`, `:249`, `:257`) are all named.
  `test_warm_store.py`'s nineteen `warm_store.conn` reaches are all
  listed now, and `test_cold_exporter.py:205` is grouped with the
  `warm.conn.execute` sites — its only literal `warm_store.conn` hits
  are `:275` and `:291`, and the gate's text grep matches those two.
  `tests/unit/test_aging.py` is **not** a third tier of its own: its
  `warm_store.conn = None` line is a literal hit on a local `AsyncMock`
  (`:57`), but it imports `akosha.storage.aging` at module scope (`:11`)
  and so breaks like the rest, and
  `tests/unit/test_graceful_shutdown.py` breaks at collection too
  (through `akosha.main` at `:12`) *and* needs its own two monkeypatch
  edits (`:296`, `:319`).
  **The duplicate-item scan was re-run at this round — no duplicates**;
  the count itself is not restated here, because a plan that states its
  own checklist count changes the count when it says so.
- [x] **D2's tenant boundary was argued but absent from the risk table.**
  `architecture-council` passed the architecture and noted, as
  non-blocking, that D2's logical predicate is argued in **D2** and
  **D1** but no §9 row carries it — so the risk that a query without the
  predicate sees every tenant's rows is unlisted. **Done 2026-12-10**:
  the spec's §9 carries the row, and it names the operator's choice
  (§12) rather than deciding it.

### 0.2 — [oneiric] The OpenAI legs

- [ ] Add an `openai_direct` leg (api.openai.com) **as the only leg of the
  semantic chain** — the order for this space becomes `openai_direct`
  alone. `llama_cpp`, `minimax` and `model2vec` **leave the chain**:
  `mahavishnu/docs/plans/2026-11-19-fleet-standardisation.md` §1.1 and
  §3.2 already settled that ("llama-server, model2vec and the mock leave
  the semantic chain"; "Model2Vec (256) and the mock (384) leave the
  semantic chain"). They cannot be probes ahead of it either:
  `EmbeddingService.initialize()` takes the first responder from **one**
  probe tuple and sets **one** backend for the whole space
  (`oneiric/adapters/observability/embeddings.py:98-128`), so a local leg
  in that tuple is a same-space failover at the wrong width — the §7.5
  hazard. A local model that serves a warm tier is a **tier**: its own
  collection, the tier encoded in the name, its own width and space id
  (spec §7.7, §7.9).
- [ ] **The `openai_gateway` leg is removed, not added.** The Bifrost
  gateway was retired between 2026-11-29 and 2026-12-06 and nothing
  listens on 8471, so the virtual-key leg has no server to reach. The
  chain's provider failover
  is gone with it: there is no second OpenAI endpoint to fail over to,
  and a local model at any width is a **tier** fallback, not a provider
  failover.
- [ ] **Reuse the existing `oneiric/adapters/embedding/openai.py`
  `OpenAIEmbeddingAdapter`.** Do not write a parallel HTTP client — that
  adapter already handles `dimensions`, credential resolution, batching,
  retries and rate limiting. This is the central design decision of the
  fleet-768 plan and it is correct. One thing to change in it: the
  `dimensions` request is gated on the **model's name**
  (`model.startswith("text-embedding-3")`,
  `oneiric/adapters/embedding/openai.py:217`), which the fleet's
  `text-embedding-3-large` satisfies — but §0.1 settles that the client
  decides from the **leg's declared capability**, never from the model's
  name, and the retired `text-embedding-3-small` would satisfy the same
  gate. So the gate has to widen to the leg's declaration; the reuse
  stands, the model-name check does not.
- [ ] The direct leg authenticates with the **provider key**, read from
  `OPENAI_API_KEY` at call time. (The gateway leg's virtual key,
  `x-bf-vk` / `BIFROST_VIRTUAL_KEY`, went with the gateway when it was
  retired between 2026-11-29 and 2026-12-06.)
- [ ] The direct leg reads `OPENAI_API_KEY` from the environment at call
  time. Never inline a literal.
- [ ] Base-URL convention: the base URL **includes** the API prefix
  (`https://api.openai.com/v1`) and the
  endpoint is `{base}/embeddings`. The existing `llama_cpp` leg is the
  one exception (bare root + `/v1/embeddings`) — leave it, but do not
  copy the convention anywhere else. A base that already ends in `/v1`
  plus a `/v1/embeddings` suffix produces `/v1/v1/embeddings` and a
  guaranteed 404. (An earlier draft of this bullet used the Bifrost
  gateway's `http://127.0.0.1:8471/v1` as the second example; that
  endpoint is dead and is not a live illustration of the convention.)
- [ ] `backend_name()` returns `"openai"` for the OpenAI leg. The leg's
  declared width comes from the **contract** (`FLEET_EMBEDDING_DIM`),
  never from a per-backend table — §0.6 deletes
  `BACKEND_DEFAULT_DIMS`, and that table has no `"openai"` key anyway
  (it holds `mock` / `model2vec` / `llama_cpp` / `minimax`). Expose the
  specific leg separately as `EmbeddingService.backend_leg()`.
- [ ] **The direct leg is the only provider, so it must name the
  granularity explicitly.** It sends `dimensions: 1024` with every
  request. A request that omits the parameter returns a 3072-wide
  vector, and the chain would then hold vectors of two widths under one
  space id — the defect this whole plan exists to prevent.
- [ ] **That width request needs an offline guard, not only the live
  probe.** The only end-to-end proof is §0.8's round trip, and that needs
  `OPENAI_API_KEY`, the network and paid quota — a one-shot probe, not a
  gate. Add a **mocked-transport** test that captures the outbound
  request body and asserts it carries `dimensions: 1024`, so a regression
  that drops the parameter fails the suite offline rather than at the
  provider's bill.
- [ ] **The gateway is gone, so the 2026-11-17 live proof no longer
  applies.** It established that the gateway served `text-embedding-3-small`
  at its native 1536 with no `dimensions` parameter. That was the
  gateway's shape and the old model's shape; neither survives. The
  direct leg has to be probed against `text-embedding-3-large` at 1024
  before this phase is plumbing rather than provider access.

### 0.3 — [oneiric] The mock becomes a startup failure

- [ ] Remove the `mock` leg from any code path that feeds a semantic
  vector store. If a semantic tier cannot reach a real provider,
  **startup must fail** — not fall through.
- [ ] Keep the mock available for tests, behind an explicit opt-in, and
  label every vector it produces so a test cannot mistake it for a real
  one.
- [ ] **Do not widen the mock to the fleet width and keep writing.** That
  is the fleet-768 plan's position and this plan rejects it: the mock
  is precisely what hid the original dimension defect (a 384-wide mock
  matched a stale 384-wide schema), and a width-compatible mock is a
  silent corruption that no dimension check can detect.
- [ ] Expose the active leg and the space id on `/health`, so a tier can
  assert it is holding real vectors.
- [ ] **[akosha] Make the mock's fate at boot a decision, not a fallback.**
  `akosha/main.py:198-204` initialises the embedding service inside a
  `try`/`except` that logs a warning and continues, and the hot store's
  construction (`:206-231`) sits inside a second `try`/`except` that sets
  `self.hot_store = None` on failure. `resolve_embedding_dim`
  (`akosha/processing/embedding_dim.py:121-140`) falls back to the backend
  table and then to `DEFAULT_DIMENSION` (384). So an unreachable provider
  at boot yields a hot store whose `conversations` table is **384 wide**,
  not absent: `create_hot_store` returns a `HotStore` unconditionally
  (`akosha/storage/__init__.py:91-119`), and `DuckdbHotStore.__init__`
  creates `conversations` with `embedding FLOAT[N]` at construction
  (`oneiric/adapters/vector/duckdb_hot_store.py:704-717`). The table then
  fills with the mock's meaningless 384-wide vectors, which pass every
  width check — or, when the provider returns, real-width vectors raise
  "embedding dim mismatch (expected 384, got 768)". The first is silent;
  the second is loud but blames the width rather than the provider. §0.3
  and O11/D6
  require the opposite. **This diff makes that path load-bearing**: the
  gateway leg is gone, `api.openai.com` is the only provider, and no
  in-space failover remains. State the failure scope — the tier fails, or
  the process fails — and the degraded mode for the non-semantic
  substrate, which must keep serving without semantic vectors.

### 0.4 — [oneiric] The dimension bounds and the shape gate

**Three** Pydantic fields cap an embedding *dimension* at 1024. The
substrate's two dimension fields are capped at **4096**, not 1024, and
never bound anything at 1536 either:

- [ ] `oneiric/adapters/observability/settings.py:36`
  (`default=384, ge=128, le=1024`)
- [ ] `mahavishnu/core/repositories/embeddings.py:79` **[mahavishnu]**
  (`default=384, ge=128, le=1024`)
- [ ] `crackerjack/models/semantic_models.py:171` **[crackerjack]**
  (`default=384, ge=128, le=1024`)

The substrate's dimension fields are `le=4096`:
`oneiric/core/substrate_settings.py:106-109` (`warm__embedding_dim`) and
`:211-214` (`embedding__dim`). The remaining `le=1024` occurrences in the
fleet cap unrelated quantities —
`substrate_settings.py:132` (`warm__hnsw_ef_construction`), `:141`
(`warm__hnsw_ef_search`), `:230` (`embedding__batch_size`),
`mahavishnu/core/config.py:1846` (`max_concurrent_sessions`) and `:3340`
(`llamaindex_chunk_overlap`). `mahavishnu/core/config.py` has **no**
`le=1024` at `:1799` or `:3060` — an earlier draft of this list cited
both, and neither line holds such a field.

**At 1024 the three dimension caps are the fleet width, so none of them
has to be raised.** That is a change from the 1536 closure, where every
one of them had to be raised to admit the target. What the cap bounds is
the *configured* width: a field declared `le=1024` refuses to be
constructed at 3072, so a misconfiguration fails at construction. It
cannot reject a *response* — no Pydantic field inspects a vector the
provider returned. Rejecting a wrong-width vector is the shape gate's
job, and the `(384,)` gate below is still wrong. Keep the caps at 1024,
and add a **cross-check** that the configured width equals
`FLEET_EMBEDDING_DIM` — raising at construction rather than at first
insert. **The check is scoped to the contract's own space**: a tier's
width is its own (§0.2, §0.5), so a tier leg configured at its own width
must not be held to `FLEET_EMBEDDING_DIM`. **Crackerjack's
`SemanticConfig.embedding_dimension` is outside the scope for a different
reason**: its default stays at 384 (the bullet below) and its embedder is a
SHA-256 digest, not a model output, so there is no fleet width for it to
bind. A cross-check written over all three `le=1024` fields would make a
default-constructed `SemanticConfig()` raise — the same failure this
section warns of for the other two. **The cross-check covers the
*configured* widths only** — `OTelStorageSettings.embedding_dimension`, and
the substrate's — because that is what it is for: a misconfiguration caught
at startup rather than at the first insert. `EmbeddingCreate.embedding_dim`
is a **request** width, not a configured one: its *default* becomes the
fleet width, and the validator below keeps the declared width and the
vector's length in step, while a request that declares a width the
contract does not hold is refused by the store's space check (D5), not by
the model. The scoping is a decision and not an oversight: applied to
`EmbeddingCreate` as well, the cross-check would refuse
`test_embedding_create_valid`
(`mahavishnu/tests/unit/test_repositories.py:1177-1184`), which builds a
256-wide request.

- [ ] `oneiric/adapters/observability/queries.py:55` —
  `if embedding.shape != (384,):` — replace the hardcoded tuple with the
  configured width. This gate currently rejects the 768 vectors
  Session-Buddy already produces.
- [ ] **Two of the three fields' defaults become the fleet width.** They
  default to `384` today, and a cross-check against
  `FLEET_EMBEDDING_DIM` that raises at construction would then raise on
  a *default* construction. Raise the default to `1024` on
  `OTelStorageSettings.embedding_dimension` and
  `EmbeddingCreate.embedding_dim`, and leave the `ge=128` floor alone.
- [ ] **`embedding_model` moves with the dimension, or the pair is
  impossible.** `OTelStorageSettings.embedding_model` defaults to
  `all-MiniLM-L6-v2` (`oneiric/adapters/observability/settings.py:32-34`)
  — a **384-wide** model — and it is live: `otel.py:31` builds
  `EmbeddingService(model_name=settings.embedding_model)` from it, and
  `otel.py:161` hardcodes the same name a second time. Raising
  `embedding_dimension` to 1024 while the model stays 384-wide is exactly
  the model/width impossibility §0.5 flags for the substrate's
  `embedding__model`. The model's default becomes the contract's model
  (`text-embedding-3-large`), and both hardcoded sites follow it.
- [ ] **`EmbeddingCreate` gets a width validator with that default raise.**
  `mahavishnu/core/repositories/embeddings.py:73-86` has no
  `model_validator`: `embedding` is a required `list[float]` (128–1024)
  and nothing ties `len(embedding)` to `embedding_dim`, so a
  default-constructed request would declare 1024 for any 128–1024-float
  vector — a declared width that floats free, which is the defect this
  plan exists to prevent, and there is no enforcement point for "reject a
  wrong-width vector" besides the vector's own length. Add
  `len(embedding) == embedding_dim`.
  **The call sites are three tests, and one of them breaks.**
  `tests/unit/test_repositories.py:946` constructs
  `EmbeddingCreate(..., embedding=[0.1] * 384)` with **no**
  `embedding_dim`, so the default raise turns it into a validation error
  — it must pass `embedding_dim=384` or widen its vector.
  `tests/unit/test_repositories.py:1172` expects a `ValidationError` for
  a 127-float vector and is unaffected. `:1181` passes
  `embedding_dim=256` with a 256-float vector and is unaffected **— the
  cross-check is scoped to the configured widths, so a request model is not
  held to `FLEET_EMBEDDING_DIM`; the store's space check (D5) is what
  refuses a request at the wrong width**. There
  are no production call sites — the model is constructed only by those
  three tests.
- [ ] **Oneiric's own assertions break when these defaults move, and the
  call-site list above names only mahavishnu's.** The same repo the plan
  edits asserts the *old* widths:
  `tests/test_llm_observability_coverage.py:1886`
  (`assert s.embedding_dimension == 384`),
  `tests/test_substrate_settings.py:36`
  (`assert s.substrate.warm__embedding_dim == 384`) and `:50`
  (`assert s.substrate.embedding__dim == 384`), and
  `tests/adapters/observability/test_queries.py:118` builds a 384-float
  query embedding against the 384-dim conftest fixture
  (`tests/adapters/observability/conftest.py:38`). Each has to move with
  the default.
- [ ] **The write-side column is still `Vector(384)`.**
  `oneiric/adapters/observability/models.py:31` declares
  `embedding: Mapped[list[float] | None] = mapped_column(Vector(384), nullable=True)`,
  and the mock's `_generate_fallback_embedding`
  (`oneiric/adapters/observability/embeddings.py:254`) is 384-wide.
  Raising a *default* is not enough: a column's declared width is baked
  in at DDL time, and the plan's own premise is that a frozen column
  must be settled before Phase 0 exits. This is the write-side twin of
  the `queries.py:55` shape gate above.
- [ ] **Test the validator, or it is not an enforcement point.** The three
  call sites above do not exercise the case the validator exists for: a
  **mismatched** pair — `embedding_dim=1024` with a 384-float vector. A
  `len(embedding) <= embedding_dim` implementation would pass every test
  the plan scopes and still not reject it. The test must assert three
  things: a mismatched pair is **rejected**; a matching pair is
  **accepted**; and the default-constructed request now declares 1024 and
  therefore needs a 1024-float vector to build.
- [ ] **`SemanticConfig.embedding_dimension` keeps its `384` default.**
  All five crackerjack call sites pass `embedding_dimension=384`
  explicitly (`cli/semantic_handlers.py:39,100,189,257`;
  `mcp/tools/semantic_tools.py:566`), so raising the default would change
  nothing for them — and it would make a default-constructed config emit
  1024-wide SHA-256 digest vectors
  (`crackerjack/services/ai/embeddings.py:99-111`), a width no store
  holds. That embedder is a digest, not a model output, so there is no
  fleet width for it to bind.
- [ ] `oneiric/adapters/vector/vector_types.py:37` —
  `VectorBaseSettings.default_dimension = 1536` — align it with
  `FLEET_EMBEDDING_DIM`. It agreed with the old width by accident; at
  1024 it does not agree at all, and 1536 is one of the fleet's retired
  widths.
- [ ] `oneiric/adapters/vector/duckdb_hot_store.py:350`
  (`DEFAULT_EMBEDDING_DIM = 384`) — derive from the contract.

### 0.5 — [oneiric] The substrate contract is wired or deleted

- [ ] Decide per field: `embedding__backend`, `embedding__model`,
  `embedding__dim`, `embedding__normalize`, `warm__embedding_dim`.
- [ ] If a field stays, **wire it**: `embedding__backend` must actually
  select the chain's first leg, `embedding__dim` must reach the store
  constructors. Today all five have at most one production reader
  across the whole fleet.
- [ ] **If a field stays, its default becomes `FLEET_EMBEDDING_DIM`.**
  `warm__embedding_dim` (`substrate_settings.py:106-109`) and
  `embedding__dim` (`:211-214`) both default to `384` today. Left at 384
  they freeze the warm column at 384 against a 1024 contract — the
  stale-schema defect of §7.4 — and `embedding__dim` has to reach the
  store constructors, so its default is what the column would be built
  with.
- [ ] If a field cannot be wired, **delete it**. A knob that resolves but
  is never read is worse than no knob, because it looks like one in
  every review.
- [ ] If it stays, add the validator the docstring already promises:
  "mismatches trigger a hard substrate init error (REQ-WARM-DIM-001)".
  `substrate_settings.py` currently has no `model_validator` or
  `field_validator` at all.
- [ ] **Test that validator too.** It is a new construction-time hard
  failure — the first time this settings class raises on a dimension
  mismatch — and nothing exercises it. One unit test: a substrate whose
  warm dimension disagrees with `FLEET_EMBEDDING_DIM` **fails to
  construct**, and one whose dimensions agree constructs. The same applies
  to §0.4's width cross-check.
- [ ] **Narrow** the `Literal["openai", "fastembed", "llama_server"]`
  vocabulary to the legs that actually run. §0.2 makes `openai_direct`
  the chain's only leg, so the vocabulary is narrowed, not widened: the
  local legs are tiers in their own collections, not legs of this space
  (§0.2), and the mock is a startup failure rather than a fallback
  (§0.3).
  **Narrowing the `Literal` is not enough on its own.**
  `embedding__backend` (`oneiric/core/substrate_settings.py:198-206`)
  defaults to `"llama_server"`, and `model_config` (`:40-48`) sets no
  `validate_default` — Pydantic v2 does not validate a default, so a
  narrowed `Literal` leaves `"llama_server"` alive as an out-of-set
  default rather than raising. The change must therefore **name** the
  surviving entries and **move** the default with them. Note that the
  field's local spelling is `llama_server`, not the tier name `llama_cpp`
  (§0.2), and the tier backends are named in neither: if a tier still
  selects through this field, its name has to be in the surviving set
  rather than narrowed away.
- [ ] Resolve the internal inconsistency: `embedding__model` defaults to
  `nomic-embed-text` (768-wide) while `embedding__dim` and
  `warm__embedding_dim` default to `384`.

### 0.6 — [akosha] Delete the dimension table

- [ ] `akosha/processing/embedding_dim.py:45-50` — delete
  `BACKEND_DEFAULT_DIMS` (`mock 384, model2vec 256, llama_cpp 768, minimax 1024`). The **probed** dimension is the only source of truth.
  The table is what let the mock's 384 and the live 768 coexist without
  either being wrong on its own terms.
- [ ] `akosha/processing/embedding_dim.py:57` `DEFAULT_DIMENSION = 384` —
  derive from the contract, or fail rather than guess.
- [ ] `akosha/processing/embeddings.py` — expose the active leg, the model
  id and the space id, so `/health` can assert
  `embeddings.mode == "real"` and `embeddings.space == <expected>`.

### 0.7 — [akosha] Rebuild the hot store's `conversations` table

- [ ] `conversations` is the only embedding-bearing table in the hot store
  (`spans_substrate` and `metrics_substrate` have no embedding column). It
  held **0 rows** on 2026-11-17, which made the rebuild close to free. It
  no longer does: the Redis subscriber writes it (§3.1), and on 2026-12-06
  the running server's `kg_refresh` loop logged `rows=100` — a full
  `query_traces(limit=100)` page — on every cycle, with no `rows=0` cycle
  in the recent log. The rebuild now discards real rows, so it is no
  longer free and the backup below is load-bearing rather than
  precautionary.
- [ ] DuckDB cannot change a fixed-size ARRAY's width in place
  (`Conversion Error: Cannot cast array of size 384 to array of size 1024`). Use the `EXPORT DATABASE` / `IMPORT DATABASE` route, as
  `session-buddy/scripts/migrate_embedding_dim.py` already does — that
  script takes `--to-dim` and is the fleet's reference implementation.
- [ ] **[session-buddy] Session-Buddy's width constants move to 1024
  *before* anything is rebuilt.** The fleet plan owns this as
  `REQ-FLEETSTD-011` ("Session-Buddy declares the embedding width once",
  `mahavishnu/docs/plans/2026-11-19-fleet-standardisation.md:45-47`), and
  its step is "Move 768 → 1024 in both constants, atomically"
  (`memory/embedding_dim.py:39` **and** `reflection/embeddings.py:81`)
  (`:1422-1423`). It is a **Phase 0 prerequisite**, not a Phase 3 task:
  the rebuild below re-embeds through Session-Buddy, and
  `generate_embedding(text, width=1024)` returns **None** while the legs
  are declared 768 — `_eligible_legs` skips a leg whose declared width
  differs (`session_buddy/reflection/embeddings.py:392-396`) — so the
  re-embed skips every row and the corpus stays NULL-embedded. The
  row-count gates still pass; that is what makes it silent.
- [ ] **The rebuild drops the vectors, and the corpus has to be
  re-embedded.** The reference implementation
  (`session-buddy/scripts/migrate_embedding_dim.py`) does not carry the old
  vectors across: its export copies every row "minus the vectors", and
  the vector columns are omitted so they default to `NULL` — "the old
  vectors belong to the old provider's space" (`:196-205`). They come back
  only through the script's separate `--re-embed` pass over the row text
  (`:268-276`), which calls
  `session_buddy.reflection.embeddings.generate_embedding(str(text))` —
  **with no width argument** (`:310`). So the re-embed embeds at
  **Session-Buddy's** width: `DEFAULT_EMBEDDING_DIM = 768`
  (`session_buddy/memory/embedding_dim.py:39`), and the OpenAI legs send
  `dimensions: OPENAI_EMBEDDING_DIM`
  (`session_buddy/reflection/embeddings.py:323`, `:339`). A 768-wide vector
  cannot go into `FLOAT[1024]`.
  `generate_embedding` *does* take a width
  (`session_buddy/reflection/embeddings.py:485`), but the leg is pinned to
  768, so the width has to move first — and that is `REQ-FLEETSTD-011`,
  which the bullet above puts in **Phase 0**. **Schedule the dependency**:
  move Session-Buddy's width constants *ahead of* §0.7 (they are the
  fleet's width, and Phase 0 settles the contract), and pass
  `width=1024` to the re-embed. §0.2's `openai_direct` leg is not the
  gate here — Session-Buddy's width is.
  Between the rebuild and the re-embed the rows carry `NULL` embeddings,
  and that state breaks the plan's own gates: aging selects `embedding`
  (`akosha/storage/aging.py:291-302`), so nothing ages, and
  `DuckdbHotStore.insert` raises `ValueError` on the width mismatch
  (`oneiric/adapters/vector/duckdb_hot_store.py:1081-1092`), so the
  subscriber's writes fail too. "Aging moves records and the warm row
  count rises" and "`local_traces_feed.entities_count > 0` after the
  dimension repair" both fail until the re-embed has run. Say whether the
  corpus is re-embedded or allowed to re-fill from new writes.
- [ ] **Back up `hot.db` *and* `hot.db.wal` together.** The file is
  **3.6 GiB** (3,885,772,800 bytes at
  `~/Library/Application Support/akosha/hot/hot.db`, measured 2026-12-06)
  plus a ~7.4 MB WAL, and it carries `spans_substrate`,
  `metrics_substrate`, `_akosha_otel_receiver_state` (the receiver's
  resume watermark), `_dlq_rows` and Akosha's `code_graphs`. A copy of the
  `.db` without the `.wal` is not a copy. Deleting the db but leaving the
  WAL yields "WAL file exists but the database file is missing" and a
  restart storm.
- [ ] Stop the Akosha server first — DuckDB is single-writer and the file
  must not be held open.
- [ ] After the rebuild, verify the live table's column type is
  `FLOAT[<fleet_dim>]`.

### 0.8 — Phase 0 verification gate

- [ ] A live `/v1/embeddings` round trip through the `openai_direct` leg
  returns vectors of exactly `FLEET_EMBEDDING_DIM` and a unit L2 norm.
- [x] **Withdrawn — the same-space failover item.** §0.2 removed the
  gateway leg, so the chain has one provider leg and there is no second
  endpoint serving the same model to fail over to. A local model or a
  different provider is a **tier** fallback in its own collection, never a
  failover inside this space, so there is nothing here to prove.
- [ ] The mock is **not** reachable in any semantic tier — attempting it
  fails at startup, not at first insert.
- [ ] `/health` reports the active leg, the model id and the space id.
- [ ] A vector of the wrong width is **rejected**. The wrong-**model** half of
  this criterion — a right-width vector from a different model — is refused
  by the **space check**, and the space check needs the warm table's `model`
  and `space_version` columns, so it is **Phase 2** work (§2.1) and it is
  gated in the plan-wide gate below, not here. A Phase 0 gate cannot depend
  on a Phase 2 task.

______________________________________________________________________

## Phase 1 — The adapter consolidation

*Needs a Oneiric release before Akosha can use it. The version pin bump is
the operator's.*

### 1.1 — [mahavishnu] Make the fork a true subclass

`mahavishnu/adapters/pgvector_adapter.py` is a standalone 715-line file
whose `PgvectorAdapter` runs from `:143` to `:706` (the file's last seven
lines, `:709-715`, are the module-level `__all__`), with zero `oneiric`
imports. Its docstring at `:3` claims it
"Extends Oneiric's PgvectorAdapter to support HNSW". It does not.

- [ ] `class PgvectorAdapter(OneiricPgvectorAdapter)`, importing from
  `oneiric.adapters.vector.pgvector`.
- [ ] `PgvectorSettings(OneiricPgvectorSettings)` adding `index_type`,
  `hnsw_config` (m / ef_construction / ef_search), `ivfflat_config`
  (lists) and `min_connections`.
- [ ] Override only: `create_collection` (port the fork's HNSW/IVFFlat
  branch, GIN metadata index and `created_at`/`updated_at` DDL
  **verbatim**, so the emitted SQL is byte-identical to today),
  `search`, `_write_documents`, `health`, `_connection_kwargs`.
- [ ] Oneiric needs **no** change in this step. `oneiric>=0.39.0` already
  provides the ACL, the JSONB decode, the `VectorBase` base class, the
  registry entry and the injectable pool factory.

### 1.2 — [mahavishnu] Fix `ef_search`

- [ ] Replace `SET LOCAL hnsw.ef_search = $1` (`:238`) with
  `SELECT set_config('hnsw.ef_search', $1, true)`. PostgreSQL's `SET` is
  a utility statement and **does not accept bind parameters**; the
  current code raises `PostgresSyntaxError` when the override is used.
- [ ] Run it on the **same pooled connection** as the query (`:236` and
  `:259` currently take two different connections) and **inside an
  explicit transaction** — `SET LOCAL` outside one is a no-op.
- [ ] Apply the **configured** `hnsw_config.ef_search` to every query. It
  is currently never applied to any query at all; pgvector's built-in
  default of 40 applies instead, coincidentally the same number, which
  is why the bug is invisible.
- [ ] Add a **real-Postgres integration test** for the `ef_search` path.
  The existing `AsyncMock` harness structurally cannot catch a SQL
  syntax error — that is the whole reason the bug survived.

### 1.3 — [mahavishnu] Fix the metadata decode and the health contract

- [ ] `pgvector_adapter.py:266` and `:353` — route metadata through
  Oneiric's `_decode_metadata` (`oneiric/adapters/vector/pgvector.py:487-503`).
  asyncpg returns JSONB as a
  **`str`** by default, and `register_vector` registers no jsonb codec.
  This is a **live bug**: `mahavishnu/ingesters/otel_ingester.py:986`
  does `result["metadata"].get(...)` on a `str` and raises
  `AttributeError`, which the MCP tool's broad `except Exception`
  swallows into an empty result list. The GET path at `:1073-1078`
  already works around it.
- [ ] `health()` — catch `asyncpg.PostgresError` as well, so an auth
  failure returns `False` rather than propagating out of `/health`.
  Oneiric's version catches only `(OSError, RuntimeError)`.

### 1.4 — [oneiric] Upstream HNSW and `halfvec`

- [ ] Add `halfvec` support and HNSW index creation to Oneiric's
  `PgvectorAdapter`.
- [ ] **Keep IVFFlat the default** so Akosha's existing collections are
  unaffected by the release. Mahavishnu passes `index_type="hnsw"`
  explicitly.
- [ ] **Derive the index name from the index method.** The fork names its
  index `{table}_embedding_hnsw_idx` (`:635`); Oneiric names its IVFFlat
  `{table}_embedding_idx` (`:273`). They never collide — which means
  switching a table from Oneiric to the fork silently leaves **two** ANN
  indexes on one column, and PostgreSQL's planner then picks one
  arbitrarily.
- [ ] **Detect and log a build-parameter mismatch.** `CREATE INDEX IF NOT EXISTS` matches on name only, so changing `m`, `ef_construction` or
  `lists` in config has **no effect** on an existing table and the old
  definition silently wins.
- [ ] Read `warm__hnsw_m` / `warm__hnsw_ef_construction` /
  `warm__hnsw_ef_search` from the substrate. They are declared today and
  read by nothing.
- [ ] Oneiric release → the operator bumps the pin.

### 1.5 — [mahavishnu] Delete the fork and correct the records

- [ ] Delete `mahavishnu/adapters/pgvector_adapter.py` once 1.4 has shipped
  and the pin has moved.
- [ ] `mahavishnu/ingesters/otel_ingester.py:638-647` — import Oneiric's
  adapter.
- [ ] `otel_ingester.py:821-830` — build `VectorDocument` objects
  (Oneiric reads `doc.id` / `doc.vector` / `doc.metadata`; a plain dict
  raises `AttributeError`).
- [ ] `otel_ingester.py:969-991` and `:1065-1085` — `result["score"]` →
  `result.score`; Oneiric returns `VectorSearchResult`.
- [ ] **Delete the dead `hnsw` field**, not the classes. No consumer reads
  `settings.otel_storage.hnsw`. `HNSWIndexConfig`
  (`mahavishnu/core/config.py:1001`) is the live type and the
  `default_factory` of that field (`config.py:1109-1110`,
  `hnsw: HNSWIndexConfig = Field(default_factory=HNSWIndexConfig,`), and
  `HNSWConfig` (`mahavishnu/core/vector_search.py:53-72`) is instantiated
  at `vector_search.py:120`, inside `VectorIndex.__init__` (`:118`) and
  reached from `VectorStore.__init__` (`:210`). `VectorSearch.__init__`
  (`:335-342`) builds the `VectorStore` and touches neither class.
  Deleting either class would break a live default. Separately, decide
  whether `VectorSearch` itself has callers.
- [ ] **Correct the false claims:**
  `pgvector_adapter.py:3` ("Extends Oneiric's PgvectorAdapter"),
  `mahavishnu/docs/specs/2026-10-14-decision-adapter-category-design.md:617-619`
  ("Oneiric's class supports HNSW per the verified source"),
  `mahavishnu/docs/decisions/2026-10-14-decision-adapter-category.md:116-123`, and
  `mahavishnu/docs/specs/2026-09-27-shared-bodai-substrate-design.md:43,337`
  (a `get_feed_state` that does not exist anywhere in Oneiric).
  **Deleting the fork on the stated rationale would silently drop HNSW
  indexing.**
- [ ] `mahavishnu/scripts/setup_otel_storage.sh` is an **empty file**
  (0 bytes) and is referenced by three docs — either fill it in or
  remove the references.

______________________________________________________________________

## Phase 2 — The unified pgvector warm tier

### 2.1 — The table

- [ ] **[oneiric] Create `akosha_warm`** with `id`, `embedding halfvec(<FLEET_EMBEDDING_DIM>)`,
  `system_id`, `summary`, `timestamp`, `model`, `space_version` and
  `metadata JSONB` — the columns D4 declares. **`id` carries the source
  row's `conversation_id`**, because the cold exporter evicts by it
  (`DELETE FROM conversations WHERE conversation_id IN (…)`,
  `akosha/storage/cold_exporter.py:453-456`) and the table it replaces is
  keyed on it (`akosha/storage/warm_store.py:73-77`). A surrogate `id`
  would make every eviction miss: the warm rows would never be deleted and
  would be re-exported on every cold sweep.
- [ ] Real columns, not JSONB extraction: the cold exporter's
  `ORDER BY timestamp ASC LIMIT ?` needs an indexable timestamp, and the
  per-tenant filter needs an indexable `system_id`. Oneiric's
  `metadata @> $1::jsonb` has **no index at all**.
- [ ] **[oneiric] HNSW index** with `m = 16, ef_construction = 200` (the
  substrate's value, not the fork's 64), plus indexes on `timestamp` and
  `system_id`.
- [ ] **[oneiric] C3's typed-column API — the largest structural fork, and
  it has no task.** Oneiric's `create_collection` hardcodes
  `embedding vector({dimension})` and an `ivfflat` index
  (`oneiric/adapters/vector/pgvector.py:263-278`), and `_write_documents`
  hardcodes `$2::vector` (`:514`). It has no notion of `halfvec`, typed
  columns, or `copy_records_to_table`; and its only filter mechanism is
  `metadata @> $2::jsonb` (`:149`), so a real indexed `system_id` column
  needs a **column-predicate API** the adapter does not have. Spec §7a's
  C3 calls this "an API design, not three bounded changes", and nothing in
  this plan owned it. §1.4 adds `halfvec` and HNSW; the typed-column
  `create_collection`, the COPY write path and the predicate API are the
  rest of it, and they are what D4's schema and D7's store methods
  require. Akosha never owns SQL (D4, §8.1), so this is Oneiric's.
- [ ] **`hnsw.iterative_scan` is enabled for the filtered ANN path.** D2
  and D4 put a per-tenant `system_id` predicate on one unpartitioned
  HNSW index, and the live extension is pgvector 0.8.6 — `hnsw.iterative_scan`
  (0.8.0 and later) is what lets a filtered ANN query keep scanning until
  it has filled the `limit`. It is **off by default**, so a selective
  tenant filter returns short result sets. D2's trade-off is
  logical-versus-physical tenant isolation — the predicate is the price of
  one index — and a short filtered result set is that price paid in
  recall. `hnsw.iterative_scan` is what keeps it from being paid. Turn it
  on (`relaxed_order` or `strict_order`) and put it in the gate.
- [ ] **One table, not 256 collections.** Shard routing leaves the warm
  path entirely.
- [ ] **[oneiric] The warm table's physical name is settled before
  Phase 2 writes to it.** Oneiric's adapter prefixes every collection with
  `collection_prefix` (default `"vectors_"`,
  `oneiric/adapters/vector/pgvector.py:39`, `:462-465`), so a collection
  named `akosha_warm` becomes `public.vectors_akosha_warm` — and the final
  name is also what decides the orphaned-table cleanup list (spec §7a C3).
  Three conventions are in play and they cannot all hold: D4's DDL says
  `CREATE TABLE akosha_warm`, the plan creates the collection
  `akosha_warm`, the gate asserts "`akosha_warm` exists", and §2.6's
  orphan list is `vectors_akosha_warm_shard_*`. Either set
  `collection_prefix=''` for this collection — an Oneiric change — or use
  the prefixed name in the DDL, the gate and the orphan list. Say which;
  the gate and the DDL have to agree before a row is written.
- [ ] **State the timezone contract** (spec C7). The DuckDB warm column is
  a naive `TIMESTAMP`, and both `AgingService` and `ColdExporter`
  deliberately normalise to naive UTC, with an explicit comment about the
  8-hour Pacific-time error from binding an aware value
  (`akosha/storage/aging.py:74-82`;
  `akosha/storage/cold_exporter.py:65-82`). The pgvector column is
  `TIMESTAMPTZ`. Pick one contract and write it down: if the two
  disagree, `fetch_older_than` moves the cold exporter's 90-day boundary
  by the session's local offset.
- [ ] **Carry the space identity in the table, or the space check has
  nothing to compare against.** D5 refuses every write on a mismatch of
  `(model, dimensions, space_version)`, and §0.8's gate requires a
  right-width/wrong-model vector to be rejected — but D4's DDL declared
  `id`, `embedding`, `system_id`, `summary`, `timestamp` and `metadata`,
  and **no column held a model or a space id**. **Done in the spec
  (2026-12-09)**: D4's normative DDL now declares `model TEXT NOT NULL`
  and `space_version TEXT NOT NULL`; the width is already the column's
  type. Without them the criterion is unimplementable as written, and
  untestable.
- [ ] **Implement the space check, and say where the request side comes
  from.** Nothing does it today, and the request side has no source: the
  write path is aging (`conversations` → `WarmRecord` → warm), the hot
  store's DDL declares `system_id`, `conversation_id`, `content`,
  `embedding`, `timestamp`, `metadata`, `content_hash` and `uploaded_at`
  (`oneiric/adapters/vector/duckdb_hot_store.py:706-714`) and **no space
  column**, and both `WarmRecord` classes name six fields — `system_id`,
  `conversation_id`, `embedding`, `summary`, `timestamp`, `metadata`
  (`akosha/models/__init__.py:46`, `akosha/storage/models.py:43`) — none of
  which carries a model or a space id, and the embedding is the quantised
  `list[int]`, not the float §2.4 requires.
- [ ] **The producer stamps the space id; nobody else can.** The leg that
  generated the vector is the only thing that knows which space produced
  it, and in Akosha the producer generates it in-process: the subscriber
  calls `get_embedding_service().generate_embedding(content)`
  (`akosha/ingestion/bodai_event_subscriber.py:1377`) before it builds the
  hot row. The other two embed sites are
  `akosha/ingestion/otel_ingester.py:442` and
  `akosha/ingestion/websocket_invocations_subscriber.py:251`. The three
  producers stamp the model and space id from the embedding service that
  produced the vector, and the carrier carries them hot → warm.
  **Both `HotRecord` classes gain the two fields** —
  `akosha/models/__init__.py:28` and `akosha/storage/models.py:29`, the
  twin of the `WarmRecord` duplication §2.4 resolves; the subscriber
  imports one and the tests exercise the other. **Both `WarmRecord`
  classes must gain them too** — §2.4 resolves the embedding's field
  type, not these.
  The warm write then compares the **record's stamped** model and space
  version — and the width it holds — against the **contract's resolved**
  triple (§7.7) and refuses the write on any
  difference — a row produced before a space bump carries the old space
  id, the contract resolves the new one, and the write is refused. Filling
  the two columns from the contract at warm-write time would make both
  sides equal by construction, and the check would prove nothing. This is
  the only thing that makes D5's "every write is refused on a mismatch"
  true rather than aspirational.
- [ ] **A row with no stamp is refused** (spec D5). The stamp is not
  optional: a vector whose space was never observed is the hazard the
  design exists to remove. Rows written between the Phase 0 rebuild and
  the Phase 2 columns arrive without one and do not age into the warm
  tier — the operator's posture, records may be lost, accepts that.
- [ ] **The aging path has to carry the stamp, and today it drops it.**
  `AgingService._get_eligible_records` selects a **fixed column list**
  (`akosha/storage/aging.py:291-302`, and again at `:307-320`) that does
  not include `model` or `space_version`, and `_migrate_batch` builds each
  `WarmRecord` from exactly those keys
  (`akosha/storage/aging.py:225-233`). So even once the hot table carries
  the stamp, the SELECT does not fetch it and the carrier cannot forward
  it. Widen the column list, and the `WarmRecord` construction with it.
- [ ] **Test the space check, or it is not an enforcement point.** §0.4,
  §0.5 and §2.3 each carry an explicit test bullet for the enforcement
  point they add; §2.1's did not. The test must build a **right-width,
  wrong-model** vector and assert the warm write **refuses** it — and a
  second case for a row whose stamp is stale, since that is the case the
  check exists for.
- [ ] **[akosha] The MCP push path is a fourth writer, and the one with
  no stamp to give.** `akosha_store_memory` and
  `akosha_batch_store_memories` take a **caller-supplied** embedding and
  require one (`akosha/mcp/tools/session_buddy_tools.py:70-150`, `:229+`):
  `embedding=None` returns "failed" — "Embedding is required: must be a
  384-dimensional vector" (`:146-148`). No model or space id crosses the
  wire, so the row has no stamped triple to carry. Worse, the tool's own
  docstring (`:84`) and its dimension check (`:137-143`) name
  **all-MiniLM-L6-v2 at 384** — a model §7.9's landscape does not list and
  a width the contract does not use — and the check only **warns** when
  the width is wrong, so a wrong-width vector is accepted into the store.
  §3.9's width fix moves Session-Buddy's end to 1024; this tool's end has
  to move with it. Decide which of two things it does: **re-embeds the
  text under the fleet contract**, or **declares the contract's triple and
  refuses** a caller-supplied vector whose width is not the contract's.
  Either way the "expected 384 for all-MiniLM-L6-v2" text and the
  warn-only check go, and the pushed row carries the stamped triple like
  every other row.
- [ ] **[akosha] Weigh one rebuild against two.** §0.7 rebuilds the hot
  store's `conversations` table for the **width**, in Phase 0, and the
  task above rebuilds it again for the **space columns**, in Phase 2.
  Each is an `EXPORT DATABASE` / `IMPORT DATABASE` of a live **3.6 GiB**
  `hot.db` that now holds rows. The second rebuild already waits on the
  Oneiric release that carries the columns, so **one combined rebuild** is
  available if that release lands first — and Phase 0 is the phase that
  blocks everything else, so the sequencing is the decision. Two rebuilds
  cost two stops, two backups and two rollbacks; one costs a Phase 0 that
  waits on a release. Say which, and say what happens to the hot tier's
  rows in the meantime.
- [ ] **[oneiric] The hot `conversations` table gains the two space
  columns, and its shape is frozen.** The DDL is
  `oneiric/adapters/vector/duckdb_hot_store.py:706-714` and the write is
  the positional `INSERT INTO conversations VALUES (?, ?, ?, ?, ?, ?, ?, ?)`
  (`:1098-1110`); Akosha's `HotStore` inherits both
  (`akosha/storage/hot_store.py:72`). Two columns become **ten**
  placeholders, and `CREATE TABLE IF NOT EXISTS` never alters a live
  table — so this is a change to Oneiric's adapter, it needs an Oneiric
  release, and **the pin bump is the operator's** (the cross-repo rule
  above). This is the "column frozen at DDL time" trap §7.4 warns about,
  and the plan was about to make that table a carrier.
- [ ] **[akosha] The live `hot.db` needs a second rebuild.** §0.7 rebuilds
  the hot store's `conversations` table for the **width**, in Phase 0.
  The two space columns are a different rebuild, and `hot.db` is
  **3.6 GiB** with rows in it (measured 2026-12-06) — so it is the
  `EXPORT DATABASE` / `IMPORT DATABASE` route again, with `hot.db` and
  `hot.db.wal` backed up together and the server stopped.

### 2.2 — The store-level API

The aging service and cold exporter currently speak DuckDB SQL against
`warm_store.conn`. They call store methods instead:

- [ ] **[oneiric] `insert_batch(records)` — the store-level API is Oneiric's
  adapter, so this is the method that has to grow on it.** Via asyncpg's
  `copy_to_table(format='text')`, or a halfvec binary codec; **not** via
  `copy_records_to_table`, which is binary COPY and cannot write a
  `halfvec(N)` column.
  Oneiric's current `insert` is **one round trip per document**
  (`oneiric/adapters/vector/pgvector.py:524-533`), so a 1000-record
  aging batch would be 1000 round trips through pgbouncer.
- [ ] **[oneiric] COPY has no per-column cast slot, and `halfvec` needs
  one.** The working write path casts explicitly —
  `VALUES ($1, $2::vector, $3::jsonb)`
  (`oneiric/adapters/vector/pgvector.py:513-514`) — but
  `copy_records_to_table` is **binary COPY only**: its values go in
  positionally in the column's own binary format, with nowhere to put a
  cast, and "emit pgvector's `[...]` literal" is **not reachable through
  it**. D1/D4 change the column from `vector(N)` to `halfvec(N)`, so the
  adapter has to use **`copy_to_table(format='text')`** (asyncpg's
  `copy_to_table` takes a `format`), or register a halfvec binary codec,
  or give up the COPY. Say which — a float32 list is not a `halfvec`
  value, and the batch path is the whole point of the store API.
- [ ] `count()` — replaces `SELECT COUNT(*) FROM conversations`.
- [ ] `fetch_older_than(cutoff, limit)` — replaces the cold exporter's
  `SELECT ... WHERE timestamp < ? ORDER BY timestamp LIMIT ?`
  (`akosha/storage/cold_exporter.py:373-381`).
- [ ] `delete_by_ids(ids)` — replaces `DELETE ... WHERE conversation_id IN (...)`
  (`akosha/storage/cold_exporter.py:438`, `_evict`; the DELETE statement is at
  `:454`). **The ids are `conversation_id` values, and they are the warm
  table's `id`** (D4) — the parameter and the primary key are the same
  value, so the eviction matches or it silently does not.
  **Note this is lossy**: the cold record keeps only a MinHash
  fingerprint, a one-sentence summary and metadata — **no embedding**
  (`cold_exporter.py:432-433`, `:435`).
- [ ] **`fetch_older_than` has no adapter to implement it.** D7's store API
  lists the method, but Oneiric's `PgvectorAdapter` exposes only `search`,
  `insert`, `upsert`, `delete`, `get`, `count`, `create_collection`,
  `delete_collection` and `list_collections`
  (`oneiric/adapters/vector/pgvector.py:65-303`) — **none of them
  time-bounded**, and the adapter has no timestamp column to bound a
  window with. Either the adapter gains the method (and the plan says
  which index it reads, because a time-filtered query over an HNSW index
  needs `hnsw.iterative_scan`), or the cold exporter keeps its own query
  and the store API drops the method. **It cannot stay as it is**: the
  cold exporter's own query is exactly what the method was to replace —
  `SELECT ... WHERE timestamp < ? ORDER BY timestamp LIMIT ?`
  (`akosha/storage/cold_exporter.py:373-381`) — so a method left in the
  API and unimplemented pushes the exporter back to speaking SQL against
  the connection, which is the gap the deleted DuckDB store had.
- [ ] `search_similar()` — note it currently has **no caller anywhere**
  (`akosha/storage/pgvector_warm_store.py`). Either wire it or drop it.
- [ ] **The warm tier has no reader, and the design of record's goal says
  it should.** D7's store API has no `search` method, `akosha/query/distributed.py`
  searches the *hot* tier, and no MCP tool searches the warm one — so the
  tier stays "searched by nothing" (§1) while the gate certifies a
  filtered ANN top-10 and a p50 under 50 ms on an index with no product
  caller. Either this plan gives the tier a reader — a `search` method on
  the store and a caller that uses it — or the search goal moves to a
  named follow-up plan and the ANN gate items are re-scoped to the index's
  own behaviour (a direct filtered query in a test) rather than to a
  product path. **Record it in the Open-decisions register** — it is the
  operator's scope call, and "either wire it or drop it" is a decision
  nobody has made, while the ANN gates assume an answer.
- [ ] **Specify the API's semantics, not only its names** (spec C7).
  Three contracts are open, and the two backends will diverge without
  them:
  - **Duplicates.** `copy_records_to_table` has no `ON CONFLICT`, so one
    repeated `conversation_id` fails the **entire** COPY, where the DuckDB
    `executemany` path fails per row. Re-running aging over an already-aged
    row changes from partial to total loss. A unique constraint is **not**
    an option the COPY honours — it is the same failure restated, because
    the COPY aborts on the conflict rather than skipping it. The real
    choices are: the batch path **de-duplicates before the COPY** (keep
    the last record per id), or the COPY is **preceded by a DELETE** of
    the ids in the batch, or the store API drops `insert_batch` for a
    per-row upsert. Pick one and say which.
  - **Count scope.** `AgingService.get_migration_stats` returns
    `{"hot_records", "warm_records"}` from two stores. A protocol method
    named `count()` that means "rows in this store" has to be reconciled
    with that.
  - **The carrier.** C2 — resolved in §2.4.

### 2.3 — Fail-loud backend selection

- [ ] `create_warm_store` currently fails soft to DuckDB when the pgvector
  backend is unavailable. Under a unified tier that is a split brain:
  aging writes DuckDB, queries read pgvector, nothing errors.
- [ ] The backend is selected **once, at startup**, and the selection is
  logged.
- [ ] If the selected backend cannot initialise, **one** of two behaviours
  applies, and the choice is **explicitly open** (spec D6 / C8):
  **(i) startup fails loudly**, or **(ii) the whole tier is disabled,
  consistently**. No mixed state either way. This plan does not pick; the
  operator does. It is listed in this plan's Open decisions register and in
  the spec's §12, so the two documents carry the same question.
- [ ] **Test whichever behaviour is chosen, and test the invariant either
  way.** The choice is open, but "no mixed state" is not: under (i) the
  process does not come up, and under (ii) the tier is uniformly absent.
  What must not be possible is a tier that half-writes to one backend
  while queries read another. One test per chosen behaviour, plus one
  that asserts the mixed state is unreachable.

### 2.4 — The DuckDB warm store is deleted

- [ ] `akosha/storage/warm_store.py` (`embedding INT8[384]`) and
  `akosha/storage/pgvector_warm_store.py` (one asyncpg pool per shard,
  no `insert_batch`, no `.conn`) are removed once 2.2 is live.
- [ ] **Every reference to the two deleted classes is repointed, not just
  the factory.** With `WarmStore` and `PgvectorWarmStore` gone, **five
  files in `akosha/`** still name them, and the suites below add their
  own in `tests/`. `akosha/storage/__init__.py` owns most of it:
  the imports (`:28-29`), the `__all__` entries (`:75`, `:79`), the
  `effective_warm_backend` annotation (`:276`), the `create_warm_store`
  return type (`:310`) and the three constructions (`:356`, `:357`,
  `:362`). `akosha/main.py` imports `WarmStore` (`:14`) and
  `PgvectorWarmStore` (`:20`, under `TYPE_CHECKING`), annotates
  `self.warm_store` (`:154`), calls the factory (`:241`) and constructs a
  `WarmStore` directly inside its `test_storage` smoke test (`:583`, the
  function at `:571`). `akosha/mcp/server.py` imports `WarmStore` under
  `TYPE_CHECKING` (`:35`) **and casts to it in a string**
  (`cast("WarmStore", create_warm_store(backend="duckdb-ssd"))`,
  `:1947`) — a forward reference the type checkers resolve, so it goes
  red when the class is deleted; **and it reaches the warm store's
  connection without a `.conn` token at all**
  (`apply_query_log(getattr(aging_warm_store, "conn", None), "warm")`,
  `:1952`), which no grep for `.conn` or for the class names can
  surface — so it is named here;
  `akosha/storage/cold_exporter.py` imports
  it the same way (`:29`) and annotates its parameter with it (`:240`);
  and `akosha/storage/aging.py` does too — the import at `:18` (under
  `TYPE_CHECKING`) and the `warm_store: WarmStore` annotation on
  `AgingService.__init__` (`:37`). `akosha/storage/__init__.py` also
  *tests* the class with `isinstance` (`:297`). Say what each site
  receives once the store is Oneiric's adapter — and what
  `create_warm_store` returns, since its annotation names two types that
  will not exist.
- [ ] `akosha/mcp/server.py:1947`'s `create_warm_store(backend="duckdb-ssd")`
  hardcode is removed.
- [ ] `akosha/storage/aging.py:461-462` (`get_migration_stats` reads
  `warm_store.conn`) uses the store API.
- [ ] `akosha/storage/aging.py:204-242` (`_migrate_batch`) hands the raw
  float32 to the backend. The inline numpy quantisation that **drops
  the scale** is deleted; `quantize_embedding`/`dequantize`
  (`aging.py:498-519`) go with it.
- [ ] **`aging.py:343` `_quantize_embedding` goes too.** It is a *second*
  quantiser, not the one the bullet above names: it takes a
  `list[float]` and returns `list[int]`
  (`async def _quantize_embedding(self, float_embedding: list[float]) -> list[int]`),
  and it is the function `WarmRecord.embedding: list[int]` exists to
  receive.
- [ ] **The quantiser's own suites go with it — two more than the store
  list below names.** Deleting `quantize_embedding`/`dequantize`
  (`aging.py:498-519`) and `_quantize_embedding` (`aging.py:343`) breaks
  two suites the store-deleting list below does not cover.
  `tests/unit/storage/test_aging.py:21-25` imports `QuantizedVector`,
  `dequantize` and `quantize_embedding` at **module scope**, so the
  failure is a collection-time `ImportError` for the whole file rather
  than a failing test — and the file is a quantiser round-trip suite, so
  it is **deleted** with the quantiser rather than ported.
  `tests/test_aging_service_coverage.py` calls `svc._quantize_embedding`
  five times (`:226`, `:232`, `:238`, `:244`, `:250`); it does **not**
  import the name — `:6` is where the module's docstring lists it, and the
  suite's only akosha import is `AgingService, MigrationStats` (`:19`) —
  so the five calls are **removed** and the suite keeps the rest.
  `QuantizedVector` (`aging.py:485-495`) then has **no user left in
  `akosha/`** — it is named only inside `aging.py` itself — so it is
  deleted with the quantiser rather than left dangling. Say per file:
  deleted or ported.
- [ ] **Resolve the `WarmRecord` split before the carrier changes** (spec
  C2). `WarmRecord` is defined **twice** —
  `akosha/models/__init__.py:46` (what `aging.py` imports, `:115` and
  `:190`) and `akosha/storage/models.py:43` (what
  `akosha/storage/__init__.py` re-exports). Both declare
  `embedding: list[int]` (INT8[384]); they differ in `metadata` and in the
  extra fields. The plan hands raw float32 to the backend, so **one**
  `WarmRecord` must survive with a float-typed embedding — and Pydantic v2
  rejects float components on a `list[int]`, so a request that keeps the
  old field type cannot be built at all. D1 calls this "the one model
  change this design requires"; it is two. Name the surviving class, its
  module, and its field type.
- [ ] **Deleting the stores has no test task, and the blast radius is a
  measurement, not seven.** **The counting rule first**, because several
  figures are defensible. A suite breaks *at collection* if importing it
  at module scope reaches `akosha.storage`; it breaks *when the code
  runs* if it reaches storage only through a function-scope import; and
  it is a **literal hit only** if it merely mentions the names. **Two
  mechanisms make the reach wider than it looks.** Importing *any*
  `akosha.storage` submodule executes `akosha/storage/__init__.py`, and
  importing *any* `akosha.mcp.*` submodule executes
  `akosha/mcp/__init__.py:10`, which imports `akosha.mcp.server`, which
  imports `akosha.storage` at `:29-30`. And
  **`akosha/storage/__init__.py:28-29` imports both deleted classes at
  module scope, unguarded** — so the deletion breaks the package's whole
  import surface, not the suites that name it. **Measured** by an AST
  walk of `tests/` over module-scope imports, following parent packages
  and resolving relative imports: **55 suites import `akosha.storage*`
  directly** and **65 more reach it indirectly** — **120 at collection**
  — and a further tier reaches storage only through a *function-scope*
  import, so it breaks when the code runs rather than at collection:
  **16** by the same walk (an independent walk puts it at 15). **That
  third tier is a measurement, not a list** — its membership depends on
  the same walk, so the implementer re-derives it rather than trusting
  the figure or any enumeration of it. **The figures are a property of
  the import graph, so the implementer re-measures the sweep they
  actually need rather than trusting these ones**: independent walks
  have produced 87, 110 and 120 for the collection tier, because they
  follow different parent packages and count different scopes. **The
  remediation does not depend on the number** — repointing
  `akosha/storage/__init__.py` collapses the *indirect* tier at once,
  but it does **not** reach the direct importers: `akosha/main.py:14`
  imports `WarmStore` at module scope, not under `TYPE_CHECKING`, so the
  seven below need their own edits whatever the package does. **Seven
  suites import the deleted modules directly** and need their own edit
  — six of them are among the 55,
  and `tests/unit/test_pgvector_warm_store.py` is a seventh on its own,
  because it loads the module **by path** (`:74`, `:156-162`) and says
  so in its own docstring — "not the package's `__init__.py`" (`:37-38`)
  — so it never reaches the package: it installs a `sys.modules` stub
  for `akosha.storage` (`:105-106`), and its own function-scope
  `akosha.storage.sharding` imports (`:1191`, `:1216`) resolve through
  that stub. **It still breaks at collection** — `exec_module` at `:162`
  raises `FileNotFoundError` once the file is gone — and repointing the
  package does not help it:
  `tests/unit/test_warm_store.py` (`:14`; **nineteen** `warm_store.conn`
  reaches at `:33`, `:37`, `:74`, `:112`, `:135`, `:175`, `:215`, `:249`,
  `:268`, `:318`, `:340`, `:381`, `:389`, `:450`, `:470`, `:489`, `:512`,
  `:540`, `:592`),
  `tests/unit/storage/test_aging_warm_roundtrip.py` (`:26`;
  `warm.conn.execute` at `:68`, `:87`),
  `tests/unit/storage/test_cold_exporter.py` (`:33`;
  `warm.conn.execute` at `:205`, `:324`, `:384`, `:505`, `:524`, and the
  file's only literal `warm_store.conn.execute` hits at `:275`, `:291`),
  `tests/unit/test_warm_store_config.py` (imports at `:193`, `:205`,
  `:218`, `:241`, `:249`, `:257`; asserts at `:200`, `:211`, `:225`;
  constructs at `:243`, `:251`, `:259`),
  `tests/integration/test_full_integration.py` (`:11`, **module scope**;
  constructs one at `:23`), and
  `tests/scripts/test_data_ingestion.py` (`:26`, also **module scope**;
  `warm_store.conn.execute("SHOW TABLES")` at `:121` —
  `pyproject.toml:227`'s `testpaths = ["tests"]` collects
  `tests/scripts/`). **Two more break at collection and need an edit of
  their own.** `tests/unit/test_graceful_shutdown.py` imports `akosha.main` at
  **module scope** (`:12`) — and `akosha/main.py:12` imports
  `akosha.storage` — so it dies at collection like the rest, *and* it
  patches
  `main_module.WarmStore` at `:296` and `:319`, which are edits of their
  own. `tests/unit/test_main_lifecycle.py` is its **sibling**, and was
  named nowhere: it imports `akosha.main` at **module scope** (`:31`) — so
  it dies at collection for the same reason — and
  `TestStorageHelper.test_storage_runs_and_cleans_up` (`:637-660`)
  imports `akosha.main.test_storage` (`:652`) and awaits it (`:659`), and `test_module_main_block_executes` (`:678`) asserts
  `"asyncio.run(test_storage())"` in `main.py`'s **source text** — so
  **deleting** `test_storage()` (`akosha/main.py:571`, whose `WarmStore` construction is at `:583`) breaks
  this suite too, with an `ImportError` at `:652`, and **repointing** it
  breaks it with a DSN failure — neither is a clean collection error. It needs the same treatment as
  the monkeypatches above. **One carries a literal hit on top of a real
  dependency**:
  `tests/unit/test_aging.py:61` sets `warm_store.conn = None` on a local
  `AsyncMock` (`:57`), so the line is no dependency — but the suite
  imports `akosha.storage.aging` at module scope (`:11`), so it breaks
  anyway, and the gate's `warm_store.conn` **text** grep matches the
  line whether or not the suite breaks. **That grep has to be scoped**:
  it is a search over `akosha/` and `tests/`, not the whole repository,
  because this plan and the spec both carry the literal themselves — read
  literally as repo-wide, the gate could never pass, which is the
  defect class this plan already records as "a gate no task satisfies".
  `akosha/` carries **five** `warm_store.conn` hits, and four of them
  are **code** — `akosha/storage/aging.py:461`, `:462` and
  `akosha/storage/cold_exporter.py:373`, `:449` — each already owned by
  a task below (§2.4's `get_migration_stats` bullet and §4.3's exporter
  move). The fifth is a **comment**, at `akosha/mcp/server.py:1931`
  ("reads `warm_store.conn` (a DuckDB cursor)"), and **the gate's rule
  is that the grep skips comment lines** — so a comment is not a
  reference. **The task's shape follows
  from the mechanism, not the number**: the suites that break only
  because the *package* imports the deleted classes are fixed by
  repointing `akosha/storage/__init__.py` — one import — not by editing
  each of them. Say which is done, per suite.

### 2.5 — The pool, the DSN and the configuration reads

The design of record's §6 "Connections" and "Configuration" carry items this
plan had no task for. They are the difference between a tier that is
*configured* and one that is *reachable*.

- [ ] **[oneiric] One pool per process, sized deliberately.** The adapter
  passes only `{"dsn": ...}` on the DSN path, so asyncpg's defaults
  (`min_size=10, max_size=10`) apply today. The target is `min_size=1` and
  `max_size` ≈ 5–10 per process.
- [ ] **pgbouncer's `default_pool_size=20` covers both processes** — the
  Akosha application and the MCP server each hold one pool.
- [ ] **pgbouncer's mode and version are stated, and the COPY path is
  checked against them.** `COPY FROM STDIN` inside a transaction-pooled
  session needs **pgbouncer 1.21 or later**, and the settings name only
  `default_pool_size=20` (`settings/akosha.yaml:66`) — no `pool_mode`, no
  version. Two processes at `max_size` 10 each is exactly 20, which leaves
  no headroom on a pool that is per-user-and-database. Name the mode, the
  version, and the headroom; the batch path this plan mandates *is* a COPY.
- [ ] **`resolve_warm_store_config()` must read the layered config, not
  bypass it.** Today `~/.config/akosha/local.yaml`'s `warm:` block is
  loaded by Oneiric and then discarded twice — by
  `akosha/config.py:_strip_substrate_mapped`, and by the resolver's own
  direct file read. **Ordering (spec C4): the layered-config read must
  not land before the unified store exists.** C4 calls that a hard
  ordering constraint, and it is one — a resolver that reads a pgvector
  backend before the store can use one points at a store that does not
  exist yet. Land it after §2.1's table and §2.2's store API.
- [ ] **[oneiric] `SubstrateSettings.warm__pg_url`'s default must become
  empty.** It is
  `postgresql+psycopg://user:pass@localhost:5432/oneiric_substrate`, and a
  default DSN containing `user:pass` satisfies `if pg_url:` while
  pointing nowhere.
- [ ] **`PgvectorSettings.dsn` is a plain `str`, not a `SecretStr`** — the
  DSN is cleartext in the settings object.
- [ ] **`ssl` defaults to `False`**, so a non-loopback DSN needs
  `sslmode=verify-full` (asyncpg honours `sslmode` in the DSN).
- [ ] **The DSN must reach the MCP launchd process** — the plist or
  `secrets.env`, not a shell profile the launchd job does not read.
- [ ] **The ACL stays default-deny and is documented**:
  `caller_namespace='akosha'`, `cross_namespace_grant=False`. The plan's
  Non-goals say it; the settings need it too.

### 2.6 — The extension, the orphans and the migration

- [ ] **`CREATE EXTENSION IF NOT EXISTS vector` ownership.** The extension
  has to exist in `akosha_pgvector` before the adapter creates anything
  in it, and whoever creates it owns it.
- [ ] **Drop the 25 orphaned `vectors_akosha_warm_shard_*` tables and the
  `vectors__probe_*` leftover** in `akosha_pgvector`. They are the residue
  of the 256-shard design this plan removes.
- [ ] **The `pg_dump` and the restore runbook are written here, with the
  table.** The gate asserts a `pg_dump`/restore round-trip of the warm
  table, and spec §6 "Backup and restore" asks for a runbook that
  recreates the extension and the indexes; neither had an owning task.
  It belongs with the table's lifecycle: a `pg_dump` of `akosha_pgvector`,
  a restore that recreates the extension and the indexes, and the runbook
  that says so.
- [ ] **Remove the INT8→float widening in `PgvectorWarmStore.insert`.** The
  pgvector path stores the same bytes as float32 while being strictly less
  accurate (D1).
- [ ] **The DuckDB warm → pgvector migration is trivial today, and lossy
  later.** The DuckDB warm store's `conversations` table holds **0 rows**
  (measured 2026-12-09, read-only, at `data/warm/warm.db`; its mtime is
  2026-10-21, because aging is held off until §4.1 turns it on), so §2.4's
  deletion loses nothing now; once aging has run it is neither free nor
  lossless.
- [ ] **INT8 → float conversion carries only the INT8 values forward.** A
  row that was quantised cannot be widened back to the vector it was made
  from — which is the other reason the carrier is float32 from the start
  (§2.4).

### 2.7 — The warm-tier e2e

- [ ] **A warm-tier e2e**: create table → `insert_batch` → search →
  `fetch_older_than` → `delete_by_ids` → close. It is the only test that
  exercises the store API the design of record specifies (D7).
- [ ] **The pgvector path has no file lock, so the tests stop failing while
  the service runs.** `Could not set lock on file .../hot/hot.db` is the
  known pre-existing failure, and it is a DuckDB hot-store lock — on the
  pgvector path there is no file to lock.

______________________________________________________________________

## Phase 3 — The feed repair and the missing writer

*Independent of Phases 0–2, except for Session-Buddy's width move
(`REQ-FLEETSTD-011`), which is a Phase 0 prerequisite (§0.7). Runs in
parallel with the rest. Must land before aging is enabled.*

### 3.1 — The producer

- [ ] Get `task_class` onto arriving spans, or change the feed's query.
  Every one of the ~362k rows in `spans_substrate` has
  `task_class IS NULL`, and the 34,400 `tools/call` spans arriving are
  FastMCP transport-seam spans carrying only `{fastmcp.span.seam, mcp.method.name, fastmcp.server.name, mcp.protocol.version}`.
- [ ] `mahavishnu/mcp/tool_call_enricher.py:97-100` sets
  `task_class`/`selector`/`outcome`/`duration_ms`, but it is **not in
  the path of the spans that arrive**. **[mahavishnu]**
- [ ] Cross-repo: this is the one task that cannot be done inside Akosha.
- [ ] **The subscriber's channel filter is no longer the blocker.**
  `INDEXED_CHANNELS` (`akosha/ingestion/bodai_event_subscriber.py:74-76`)
  indexes `bodai.hooks.post-tool-use` alongside
  `websocket_tool_invocation`, so hook envelopes become `conversations`
  rows; the filter that XACKs everything else is at `:1092-1098`. What
  the module docstring records as removed in 2026-09-26 is the **poll
  fallback**, not the publisher — the docstring at `:5-8` names
  Mahavishnu's producer (commit 7b2c498c) as live. The remaining gap is
  the producer of `task_class` on *spans*: either re-create it or make
  the OTLP receiver persist `task_class` into `spans_substrate`. Until
  one exists, `mcp_tool_call_feed.entities_count` cannot be non-zero.

### 3.2 — The Redis subscriber

> **Status 2026-11-20, re-checked 2026-12-06: the code half of this task
> is DONE**, by
> `docs/plans/2026-11-20-akosha-event-pipeline-recovery.md` (commits
> `a26ee1e`, `4ae9ef6`). `_decode_envelope` (`:1221`) accepts the live
> `{channel, headers, payload}` shape; `bodai.hooks.post-tool-use` is
> indexed alongside `websocket_tool_invocation` (`:74-76`); decode
> failures are logged (`:1077-1081`) instead of silently dropped;
> **XAUTOCLAIM is implemented** — `_claim_cursor` (`:408`), the sweep at
> `:947`, `_next_cursor` (`:997`), `RETRY_CLAIM_MIN_IDLE_MS` (`:108`).
> The consumer is released on stop, but only when it owns no pending
> messages (`_release_consumer`, `:581-625`).
>
> **Two of this note's earlier claims were wrong and are corrected
> below.** It said the consumer name "is now per-process" — the
> *function* `_auto_consumer_name` (`:990-995`) still returns a fresh uuid
> per call, but both call sites memoise it onto `self._consumer_name`
> (`:536`, `:855-856`), so one process gets one name. It also said
> "what remains open is the XAUTOCLAIM step and the PEL read fix" — the
> XAUTOCLAIM step is implemented, and the PEL read is not a fix but a
> regression the module docstring (`:36-42`) explains.
>
> **The live consumer group is clean.** Measured 2026-12-06:
> `XINFO GROUPS bodai:events` reports `akosha-tool-invocation-indexers`
> with **1 consumer**, **0 pending**, `entries-read: 1097`, `lag: 0`,
> against a stream of 1,095 entries. The 2026-11-17 figures quoted below
> (405,790 consumers / 660 pending / 13,506 entries) are history and are
> labelled as such. The XAUTOCLAIM and `XGROUP DELCONSUMER` steps below
> therefore have no target today.

- [ ] `_auto_consumer_name()`
  (`akosha/ingestion/bodai_event_subscriber.py:990-995`) still returns a
  **fresh uuid per call**. The leak it caused is closed by memoisation —
  both call sites write the result to `self._consumer_name` (`:536`,
  `:855-856`) — so a process holds one name and live Redis shows one
  consumer. What remains is the hazard: the function is per-call, so any
  *new* call site that does not memoise reopens the leak. Make the
  function itself per-process, or make the memoisation explicit.
- [x] ~~**XAUTOCLAIM the pending entries before deleting any consumer.**~~
  **Done** — `XAUTOCLAIM` is implemented at `:947`, with
  `RETRY_CLAIM_MIN_IDLE_MS` (`:108`) spacing the retries and the
  `_claim_cursor` / `_next_cursor` pair (`:408`, `:997`) resuming the
  sweep. The `XGROUP DELCONSUMER` reasoning below still holds as a
  general Redis fact: it does not return PEL entries to the group — it
  strands them under the deleted consumer, and `XPENDING` then reads
  **0**, so the loss looks like a clean drain. **Do not `XGROUP DESTROY`** — that loses the pending entries and the group's position
  outright.
- [ ] **The 2026-11-17 measurement, now history.** On 2026-11-17 there
  were **405,790 consumers** on the group
  `akosha-tool-invocation-indexers` and **660 pending entries**, against
  a stream of 13,506 entries — which is why `XGROUP CREATE` timed out
  and the subscriber could not start at all, and why `akosha.err` holds
  **3,021** `xreadgroup error: Timeout reading from localhost:6379` lines. Measured
  again on 2026-12-06: **1 consumer, 0 pending, 1,095 entries**. The
  leak is not recurring.
- [x] Teach `_decode_envelope` the live wire shape
  `{channel, headers, payload}` (documented by
  `session_buddy/mcp/events/bodai_events_publisher.py:65-67`). **Done** —
  `_decode_envelope` (`:1221`) dispatches to `_decode_live_shape` on a
  string `channel` field (`:1257-1259`). The
  `{topic, payload_json, headers_json}` triplet it used to accept was
  **removed** (`:1242-1248`): nothing in the fleet writes it, and the
  end-to-end suite was running on it instead of the real shape.
- [x] **Log decode failures.** **Done** — `:1077-1081` logs
  `failed to decode envelope (message_id=…)` at WARNING, and counts the
  entry as a candidate (`:1076`) so the health feed can tell "dropping
  everything" from "never switched on".
- [x] ~~Read the **PEL**, not `>`.~~ **Not a defect — the `>` read is
  correct.** The module docstring (`:36-42`) states the opposite of what
  this item assumed: a message that fails to index "is redelivered by the
  reclaim sweep — `XAUTOCLAIM` … and **NOT** by the next `xreadgroup`: a
  `>` read never returns a pending entry", and an explicit read id "can
  only replay the calling consumer's own pending entries and can never
  deliver a message nobody has seen — so a restart would go permanently
  deaf" (`:20-24`). Switching to a PEL read would reintroduce the
  deafness the `>` read avoids.

### 3.3 — Observability accounting

- [ ] The aging loop logs `stats.errors` but never adds them to
  `_aging_errors` (`akosha/mcp/server.py:2000` in the loop, `:2049` in
  the pre-warm), so a per-batch insert failure is invisible in `/health`.
- [ ] `/health` returns HTTP 200 with four empty feeds
  (`http_ok = (worst_severity < 2) and not infra_failure`, `server.py:304`).
  A feed with zero entities is not healthy.
- [ ] **A `warm_feed` health check — required, not optional.** The design
  of record asks for one (spec §6 Observability, O6, O7) and the plan had
  **no task for it**: `warm_feed` appeared in the spec three times and in
  the plan not at all. `aging_feed.entities_count` counts rows still in
  **hot** (`akosha/mcp/server.py:892` `_aging_feed_state`), so it goes
  *down* as aging works and can never report the warm tier's size, and
  `cold_store_size_bytes` — the only warm-adjacent gauge — measures the
  cold tier. The feed reads the **pgvector** table, and it has to be in
  `/health`'s aggregate: `data_feeds_ok` covers six feeds today
  (`akosha/mcp/server.py:2400-2408`), none of them the warm tier. Without
  it, the plan's final gate cannot see O6's split brain — a live, green
  warm tier that never receives a record.
- [ ] **The `warm_feed` needs a producer contract, or an empty warm tier
  503s the service.** Aging is **off** for the whole implementation
  window: §4.1's hold-off knob gates both the hourly loop
  (`akosha/mcp/server.py:1965`) and the boot pre-warm migration
  (`:2038`), and `AKOSHA_SKIP_AGING=1` removes the warm store entirely
  (`server.py:1924`) — so the warm tier's `conversations` table holds
  **0 rows** (§2.6) through Phases 0–3. A feed with `entities_count == 0`
  is scored by `mcp_common`'s `is_healthy`
  (`mcp_common/health/feed.py:202-224`): with `cycles_total == 0` and
  the producer running it is **DEGRADED** (`FEED_NEVER_POPULATED`), with
  the producer not running it is **FAILED**
  (`FEED_NEVER_POPULATED`, `INGESTER_NOT_RUNNING`), and only a producer
  that has cycled at least once reads **WARMING_UP**. A DEGRADED or
  FAILED feed makes `worst_severity >= 2`, so
  `http_ok = (worst_severity < 2) and not infra_failure`
  (`akosha/mcp/server.py:304`) turns `/health` into **503**, and
  `data_feeds_ok` goes false (`server.py:2400-2410`). The plan must say
  three things: **what `ingester_running` and `cycles_total` mean** for a
  feed whose producer is the aging service rather than an ingester loop;
  **how a legitimately empty tier is told from O6's split brain** — both
  have `entities_count == 0`, and only the store's identity tells them
  apart; and **what a feed whose backing table does not exist reports**,
  which is not the same thing as a feed that is merely empty.
- [ ] **The store's identity is asserted at startup and carried in every
  aging-cycle log line** (spec O6). `AkoshaApplication.warm_store`
  (`akosha/main.py:240-266`) and the MCP server's `aging_warm_store`
  (`akosha/mcp/server.py:1947`) are two objects built from two config
  paths, so a pgvector warm tier can be fully live, fully green, and never
  receive a record. Log and assert `warm_store.backend` and
  `warm_store.table` at startup, and carry the same two identifiers in
  every aging-cycle log line.
- [ ] **A warm-tier size gauge — on the registry that is actually served.**
  The sibling this bullet names is the wrong one. `cold_store_size_bytes`
  lives in `akosha/monitoring/metrics.py`, whose gauges are declared with
  no `registry=` argument and so sit on prometheus_client's **default
  REGISTRY** — but the served `/metrics` route
  (`akosha/mcp/server.py:2616`) renders `generate_metrics()`, which
  serialises `get_metrics_registry()`. So `cold_store_size_bytes` is not
  scrapeable from the canonical endpoint, and a new gauge beside it would
  not be either. The served registry already carries the gauge this plan
  wants: `akosha_store_size_bytes{tier}`
  (`akosha/observability/prometheus_metrics.py:404-410`), whose setter
  accepts a `warm_bytes` argument (`:466-470`) — but `update_store_sizes`
  (`:441`) has **no production caller** (only
  `tests/unit/test_prometheus_metrics.py` and
  `tests/test_prometheus_metrics_coverage.py` call it), so
  `akosha_store_size_bytes{tier="warm"}` is declared and never set. The
  task is therefore to **call `update_store_sizes` with the warm tier's
  bytes**, not to declare a second gauge — and to say what happens to
  `akosha/monitoring/metrics.py:96`'s `akosha_warm_store_size_bytes`,
  which is declared on the unserved registry and never set either.
- [ ] **The backend log line reports the resolved dimension and the table
  name**, not just the backend (spec §6 Observability). The selection is
  already logged (§2.3); extend that line rather than adding a second
  one.

### 3.4 — The aging filter reads the wrong shape

- [ ] `AgingService._get_eligible_records` filters
  `WHERE timestamp < ? AND metadata->>'task_class' = ?` — **top-level
  only** (`akosha/storage/aging.py:286-304`, the predicate at `:301`).
  Neither producer writes `task_class` at the top level: the OTel ingester
  nests it under `attributes` (`akosha/ingestion/otel_ingester.py:405-412`)
  and the Redis subscriber stores the raw wire payload
  (`akosha/ingestion/bodai_event_subscriber.py:1385`, `metadata=payload`).
- [ ] The **read** path was already fixed for this and the aging path was
  not — `HotStore.query_traces` filters on top-level **or**
  `attributes.task_class` (`akosha/storage/hot_store.py:330-331`).
  Match it.
- [ ] This is independent of 3.1. Even with `task_class` arriving, aging
  would still miss every row nested under `attributes`.

### 3.5 — **The missing writer** — the decision this plan exists to surface

`conversations` held 0 rows on 2026-11-17, and aging reads only
`conversations`. Its then-only writer, the `OtelTraceIngester` poller, is
disabled by configuration (`settings/akosha.yaml:228`) and could not have
worked as written.

> **Resolved by the running system, not by this plan (2026-12-06).** A
> writer now exists and is writing. The Redis subscriber indexes
> `bodai.hooks.post-tool-use` envelopes into `conversations`:
> `akosha/ingestion/bodai_event_subscriber.py:74-76` (`INDEXED_CHANNELS`
> includes the hook channel), `:1361` (`_index_envelope`) and `:1403`
> (the hook-channel content branch). The live `kg_refresh` loop reads a
> full page back out of the table on every cycle (measured 2026-12-06,
> `akosha.err`: `kg_refresh: cycle=… rows=100 entities=1 edges=0`, with no
> `rows=0` cycle in the recent log).
>
> **(d) is the design of record, ratified 2026-12-06.** It is the
> mechanism the running system already uses, and the operator ratified it
> on that date. The four options below stay listed as the alternatives
> that were weighed; (a)–(c) are not open for selection. The *premise*
> had already stopped being open: the table has a writer, so "decide
> which of (a)–(d) is the source of truth" was never a question about a
> table with no input.

- [x] **Decide** which of these is the source of truth for aging —
  **decided: (d)**, ratified by the operator 2026-12-06:

  **(a) The OTLP receiver writes `conversations` as well as
  `spans_substrate`.** One ingestion path, one set of rows. The receiver
  already receives every span. Cost: one embedding per span at ingest.

  **(b) Aging embeds lazily at age time.** The metadata retains
  `otel.trace_id`/`span_id` (`akosha/ingestion/otel_ingester.py:414-417`),
  so the span can be re-fetched and re-embedded when it ages. Cost: one
  embedding per **aged** row rather than per ingested row, and no embedding
  cost at all for rows that never age. The window between ingest and age is
  the natural place to batch this.

  **(c) Re-enable the poller.** **Not recommended.** Its design — POST an
  empty `resourceSpans` envelope and expect the receiver to return the
  spans it holds — does not match OTLP/HTTP, and it was pointed at an
  export-only receiver.

  **(d) Decode the `bodai.hooks.*` events already on the stream.** The
  corpus is already flowing: `bodai.hooks.user-prompt-submit` (1,218),
  `post-tool-use` (483), `session-start` (274), `session-end` (20) in the
  first 2,000 entries — pushed by Mahavishnu's hook bridge. The payload
  carries **`transcript_path` and `session_id`**, the exact two fields the
  unbuilt November transcript ingester was designed to consume. This needs
  no new transport and no new producer — only a decoder for the shape that
  is already on the wire, plus removing the topic filter that discards
  every message. **This is the option that restores the operator's original
  design intent** (every machine's session content, pushed centrally, for
  collective processing) rather than working around its absence.

- [x] Whichever is chosen, the verification gate must assert on
  **`conversations` row count**, not on `mcp_tool_call_feed.entities_count`.
  The feeds read `spans_substrate`; aging reads `conversations`. A green
  feed does not mean aging has data — that mistake is baked into both
  superseded plans. **Done 2026-12-09**: the choice was made — **(d)**, the
  `bodai.hooks.*` decoder, ratified by the operator on 2026-12-06 — and the
  gate carries both assertions: `conversations` has rows *and* the row count
  of the table aging reads is greater than zero.

### 3.6 — The `/health` flags that lie

- [x] ~~`akosha/ingestion/subscriber_wiring.py:128` reads `.running` off the
  **orchestrator** `WebSocketInvocationsSubscriber`, which has no such
  property.~~ **Fixed — the property exists.**
  `akosha/ingestion/websocket_invocations_subscriber.py:99` defines
  `running`, and its own docstring (`:100-109`) records the defect this
  item described: "The attribute did not exist, so
  `getattr(stack, "running", False)` was always `False` — and the health
  surface reported 'not producing' for a producer that was running." The
  read is `running = bool(getattr(subscriber, "running", False))` at
  `subscriber_wiring.py:138` — `getattr`-guarded, so a missing property
  could never have raised; `:131` is the `if subscriber is None: return False` guard. The inner subscriber's own `running` property is at
  `bodai_event_subscriber.py:413-421`, not `:154-155`. `server.py:1215`
  assigns the result and `:1219` is the `= False` failure branch. Both
  flags therefore report `true` when the consumer is alive, which is what
  the live `/health` shows — this item's gate is satisfied.
- [ ] `local_traces_feed`'s declared source claims `query_traces` **plus**
  `spans_substrate`, but `entities_count` is computed **only** from
  `query_traces` (`server.py:757-759`), which reads `conversations`.
  Either count both or stop claiming to.
- [ ] The count is wrapped in `with suppress(Exception)` (`server.py:757`),
  so a raised query reads as zero rather than as an error. Surface the
  exception.

### 3.7 — The analytics instance that is never initialised

- [ ] `akosha/mcp/tools/group_registers.py:73` creates a **second**
  `TimeSeriesAnalytics()` that is never `initialize()`d, while the
  properly-initialised instance (`akosha/mcp/server.py:1030-1034`,
  `_lifespan_init_analytics`) is only used at shutdown (`:1486-1490`).
- [ ] The durable SQLite `~/.akosha/state/metrics.db` holds **53,167
  rows** in `metric_points` (measured 2026-12-06; the file is 5,328,896
  bytes, last written 2026-11-22) that the tool-side instance never
  loads — so `akosha_get_system_metrics` returns `total_metrics: 0` and
  `akosha_detect_anomalies`, `akosha_analyze_trends` and
  `akosha_correlate_systems` all return "Insufficient data".
- [ ] Fix by registering the tools against the **initialised** instance.
  This is a one-line wiring fix that turns four permanently-empty
  advertised tools into working ones.

### 3.8 — The metadata conventions must match

- [ ] `_build_memory_metadata` (`akosha/mcp/tools/session_buddy_tools.py:26-42`)
  keeps only `source`, `original_id`, `type` and `ingestion_method` —
  plus `correlation_id` when the caller supplies one (`:40-41`) —
  discarding `category`, `subcategory`, `importance_score`,
  `memory_tier`, `source_type`, `project`, `namespace`, `session_id` and
  `user_id`. Preserve the lineage.
- [ ] It sets **no `task_class`**, so even a successful push would be
  invisible to `query_traces(task_class='mcp_tool_call')` and would
  never be aged by `AgingService`'s
  `metadata->>'task_class' = ?` filter (`akosha/storage/aging.py:289-320`).
- [ ] **The vocabulary must be settled before the writer is built.**
  `task_class = 'mcp_tool_call'` is a *span* concept, applied over a
  table that holds both spans and memories. Either the memory path
  gets its own `task_class` values, or the aging filter stops
  filtering on `task_class` at all. A writer built against the wrong
  vocabulary produces rows that no consumer can see — which is what
  happened to the span path.
- [ ] `akosha_search_all_systems` hard-filters `system_id="mahavishnu"`
  (`akosha/mcp/tools/akosha_tools.py:387`) while `akosha_store_memory`
  writes `system_id = metadata["source"]`. Pushed memories from another
  host are invisible to search unless the caller passes
  `source: "mahavishnu"`. Make the filter the caller's choice.

### 3.9 — The Session-Buddy push client, if it is kept

Three independent defects, each of which alone stops every row:

- [ ] **Wrong URL.** The default is `AKOSHA_DEFAULT_URL = "http://localhost:8682/mcp"` (`session_buddy/storage/akosha_sync.py:77`,
  reached as `akosha_url` at `:191`) and the client appends `"/mcp/v1"`
  (`:1067`) → `http://localhost:8682/mcp/mcp/v1`. Probed
  live: **404**. Only `/mcp` is mounted.
- [ ] **Wrong tool name.** The client calls `batch_store_memories`;
  Akosha exposes `akosha_batch_store_memories`.
- [ ] **Wrong width.** Session-Buddy sends 768-dim; Akosha's hot store
  bakes `FLOAT[384]`. Resolved by Phase 0's dimension change — and
  Session-Buddy's own width has to move to the fleet's 1024 first, or
  the two ends still disagree. **That width move is Phase 0's, not this
  section's**: it is `REQ-FLEETSTD-011` in the fleet plan (§0.7), and
  this push client is downstream of it.

And a structural blocker that needs a config change, not a code change:

- [ ] `akosha_cloud_endpoint` is **overloaded** — simultaneously the S3/R2
  endpoint and the Akosha MCP base URL. There is no setting for "the
  central Akosha's MCP URL", so pointing a second machine at a central
  Akosha is **not expressible in the current config**. Split them.

### 3.10 — The other unwired producers

- [ ] `IngestionWorker` (`akosha/ingestion/worker.py`) — the S3/R2 pull
  path, and the **surviving relative of the operator's original
  multi-machine design** (Session-Buddy uploads its whole
  `reflection.duckdb` to `systems/{hostname}/uploads/{upload_id}/` and
  Akosha pulls it) — **is never instantiated**.
  `akosha/main.py:139` initialises `self.ingestion_workers: list[Any] = []`
  and nothing appends to it. Either wire it or delete it.
- [ ] `spans_substrate.declared_pairs` is not set in any settings file, so
  the fitness analyzer has no `(task_class, selector)` pairs and
  `akosha_run_fitness_analysis` returns `no_data`.
- [ ] `metrics_substrate` holds **~3.1M rows**, while `metrics_feed`
  reports `entities_count: 1000` — the feed's count is capped, not the
  table's. The table's feed reports healthy, but **no MCP tool reads it** —
  the only reader is the health counter. It is also excluded from
  `_aggregate.all_data_feeds_ok` (`akosha/mcp/server.py:2400`).
- [x] ~~`_index_envelope` (`bodai_event_subscriber.py:589`) additionally
  requires `payload["version"] == "1.0.0"`.~~ **Not a defect.**
  `_index_envelope` is at `:1361`, and its version gate is
  `version = payload.get("version")` / `if version is not None and version != SUPPORTED_SCHEMA_VERSION: return False` (`:1370-1371`) — a
  payload with **no** `version` field is accepted, so the live hook
  payloads pass. The channel filter it was paired with is relaxed too
  (§3.1).
- [ ] `discover_tools` on the live server is mcp-common's flat catalog, not
  Akosha's profile-aware one: `register_all_tools`
  (`akosha/mcp/tools/__init__.py:84`) is never called by the server. The
  profile gating is invisible at runtime.

______________________________________________________________________

## Phase 4 — Enable aging

### 4.1 — The hold-off knob

- [ ] The aging hold-off knob gates **both** the hourly loop
  (`akosha/mcp/server.py:1965` `_aging_loop`, created at `:2006`) and the
  **boot pre-warm migration** (`:2038` `migrate_hot_to_warm`), which runs
  synchronously at every boot. A service restart alone is enough to age
  rows.
- [ ] `AKOSHA_SKIP_AGING=1` is not usable: it removes the warm store
  entirely and takes the cold exporter down with it
  (`server.py:1924` gates the store, `:2004` gates the loop task, `:1349`
  the cold-export path). The knob must skip **only** the aging
  migration loop.
- [ ] It was introduced to protect the float32 originals. Once the warm
  tier is pgvector and the input is float32, there is nothing left to
  protect — **remove it** rather than leaving a permanent off-switch.
  Until Phase 4 it stays on.

### 4.2 — Bound the hot tier by size, not age

- [ ] The OTel span rate is ~17k rows/day. A size cap bounds disk without
  touching the newest rows. An age-based sweep destroys exactly the
  float32 originals the tier exists to hold.

### 4.3 — The cold exporter moves to the store API

- [ ] `akosha/storage/cold_exporter.py:373-381` (`_fetch_expired_rows`) and
  `:438` (`_evict`) read `self._warm_store.conn` with DuckDB SQL.
  They call `fetch_older_than` and `delete_by_ids` instead.
- [ ] The cold record's shape (Parquet batches, `system_id/YYYY/MM/DD`
  partitions, MinHash fingerprints) is unaffected — only the **source**
  changes.

______________________________________________________________________

## Verification gate

The whole plan is done when all of these hold, and **none of them is an
HTTP status code**:

- [ ] `embeddings.mode == "real"` on `/health`, with the model id and the
  space id matching the contract.
- [ ] `resolve_warm_store_config()` resolves from XDG and reports the
  source.
- [ ] A live `openai_direct` `/v1/embeddings` round trip returns vectors of
  exactly `FLEET_EMBEDDING_DIM`, unit-norm, in the contract's space id.
- [ ] A wrong-width vector is rejected; so is a right-width vector from the
  wrong model.
- [ ] The mock is unreachable in any semantic tier — a startup failure, not
  a fallback.
- [ ] `akosha_warm` exists with `halfvec(<fleet_dim>)` and an HNSW index;
  the planner uses it (`EXPLAIN` shows an index scan, not a seq scan).
- [ ] **The filtered ANN query returns a full `limit`, and it is fast.**
  `hnsw.iterative_scan` is on, a tenant-filtered top-10 returns ten rows
  rather than a short set, and the p50 is **under 50 ms** with a p99
  **under 200 ms** (the repo's own targets,
  `docs/ARCHITECTURE.md:397-398`). An index scan
  in `EXPLAIN` is not a performance result, and the query that matters is
  the *filtered* one — the unfiltered path is the easy case.
- [ ] **Eviction actually evicts.** The warm row count falls by the number
  of rows the cold exporter exported. A table and an index are not an
  eviction: with a surrogate `id` the export's
  `DELETE … WHERE conversation_id IN (…)` misses every row, the warm rows
  survive, and the next cold sweep re-exports them — a failure that looks
  like nothing at all.
- [ ] `conversations` has rows, and they were written by the path chosen in
  3.5 — **not** by `spans_substrate`'s row count.
- [ ] `mcp_tool_call_feed.entities_count > 0` **and** the row count of the
  table aging actually reads is greater than zero. Both, not either.
- [ ] `local_traces_feed.entities_count > 0` after the dimension repair —
  a *corroborating* signal for the row count, not a substitute for it.
- [ ] A pgvector similarity query returns the aged record.
- [ ] The consumer group holds one consumer, not 400,000 (measured
  2026-12-06: 1 consumer, 0 pending — the gate asserts it stays that
  way).
- [ ] `akosha_search_all_systems` returns **real rows**, not the
  hard-coded "No websocket invocations indexed yet" placeholder. The
  response must not carry `mode: "fallback"`.
- [ ] `akosha_get_system_metrics` returns a non-zero `total_metrics` —
  proving the tool reads the *initialised* analytics instance, not a
  second one that was never initialised.
- [ ] `event_subscriber_running` is **accurate** in both directions: true
  when the consumer is alive, false when it is not. **The false negative
  is fixed** — `websocket_invocations_subscriber.py:99` now defines
  `running`, so this gate is satisfied and asserts the flag stays honest
  rather than that it gets repaired.
- [ ] `knowledge_graph_feed` reports `entities_count > 0` and
  `edges_count > 0`. **Owned by Phase 3's producer work (§3.1)** — the KG
  is fed by `kg_refresh` from `conversations`, and the live cycle logs
  `entities=1 edges=0`, so this cannot pass until real conversation turns
  reach the store (`REQ-FLEETSTD-012` in the fleet plan).
- [ ] `aging_feed.errors_total` is non-zero when a batch fails — proven by
  a deliberate failure, not by inspection.
- [ ] Aging moves records and the warm row count rises.
- [ ] The corpus is **re-embedded**, not merely re-counted: after the
  rebuild every row's embedding is non-NULL. The row count proves nothing
  on its own — the re-embed skips rows it cannot embed, so a NULL-embedded
  corpus still satisfies every row-count assertion (§0.7).
- [ ] The warm-tier e2e passes with the service running (no file lock).
- [ ] `pg_dump`/restore round-trips the warm table, and the restore
  runbook that recreates the extension and the indexes exists (spec §6
  "Backup and restore" — there is no `pg_dump` of `akosha_pgvector` and
  no runbook today). **Owned by §2.6**, with the table's lifecycle.
- [ ] The DuckDB warm store is gone and `warm_store.conn` is no longer
  referenced anywhere **in code** — the gate's grep skips comment lines,
  so the one comment hit (`akosha/mcp/server.py:1931`) does not count.
  **The gate also greps the imports**, because a `.conn` pattern cannot
  see them: the module paths `akosha.storage.warm_store` and
  `akosha.storage.pgvector_warm_store`, and the class names `WarmStore`
  and `PgvectorWarmStore`, must have no reference left in `akosha/` or
  `tests/`. **Seven module-path import lines exist today in `akosha/`** —
  `akosha/main.py:14`, `:20`, `akosha/mcp/server.py:35`,
  `akosha/storage/cold_exporter.py:29`, `akosha/storage/aging.py:18` and
  `akosha/storage/__init__.py:28`, `:29` — and `tests/` adds **eleven**
  more, so the gate's scope is both trees and both counts are part of
  the sweep. **Only three of the seven break at collection**: `akosha/main.py:14` and
  `akosha/storage/__init__.py:28`, `:29` are module-scope. The other
  four (`akosha/main.py:20`, `akosha/mcp/server.py:35`,
  `akosha/storage/cold_exporter.py:29`, `akosha/storage/aging.py:18`) sit under `if TYPE_CHECKING:` and never execute, so
  they break the **type checkers** instead — which is why §2.4 labels
  each of them that way. **A gate that greps only `.conn` would pass
  while all seven remain**, which is the defect this whole census exists
  to close: the subject is *imports*, and the pattern has to reach them.
  **The class-name pattern is anchored** (`\bWarmStore\b` and
  `\bPgvectorWarmStore\b`), so it stops matching
  `class TestGetWarmStorePath:` — a surviving API, `get_warm_store_path`,
  re-exported at `akosha/storage/__init__.py:86`. **The rule is what
  binds, and it is short: every hit the grep returns is resolved by
  hand — comments, docstrings and log-message text are excluded, and
  everything else is a reference to repoint.** No pattern tells a log
  message from a symbol reference, so the rule is applied by a person,
  not by a flag. **The excluded-hit list is a snapshot of the tree at
  this round, not a claim of completeness** — this branch has already
  found three hits a hand-written list missed (`akosha/main.py:558`,
  `akosha/main.py:234`,
  `tests/unit/test_warm_store_config.py:234`), so the implementer
  re-derives the list, and **treats each hit the snapshot omits as one
  more item to adjudicate by hand — an unclassified hit defaults to
  *reference*, never to exclusion.** The snapshot is a reading aid, not
  a permission slip: skipping what it does not list is the false-green
  gate this branch exists to prevent. **One reference has no greppable
  token at all**, so it can only be named rather than found:
  `akosha/mcp/server.py:1952`'s
  `apply_query_log(getattr(aging_warm_store, "conn", None), "warm")`
  reaches the warm store's connection through `getattr`, so neither the
  `.conn` grep nor the class-name greps ever meet it. The plan's own
  rule calls it code — the runtime effect is benign, `apply_query_log`
  returns `None` for a `None` connection — and the gate carries it as a
  **named** site rather than a searched one.
  **§2.4 names the code references**, and that enumeration is a
  snapshot too — adjudicate every grep hit by hand.
- [ ] `/health` `_aggregate.status` is `ok` with `data_feeds_ok: true` —
  not `warming_up`.

## Risks

| Risk | Severity | Mitigation |
|---|---|---|
| The width decision changes after Phase 0 | High | The contract is `(model, dimensions, space_version)`, so a later change is a re-embed, not a redesign. But every column is frozen at creation — decide before Phase 0 exits. |
| The Bifrost virtual key is missing or wrong | None | The gateway was retired between 2026-11-29 and 2026-12-06, so there is no virtual key left to be missing. The misleading `400 "could not auto resolve a provider"` was the **gateway's** error surface (spec §7.8), measured 2026-11-17 — a property of that error surface, not of a provider key, and not measured for the direct leg, which authenticates with the provider key. What survives is the rule: surface the endpoint's error body verbatim — now the direct leg's |
| The gateway's `openai` provider key does not allowlist `text-embedding-3-large` | None | The gateway was retired between 2026-11-29 and 2026-12-06, so there is no allowlist left to amend, and the direct leg authenticates with the provider key against `api.openai.com`. The retirement did **not** remove the repo's Bifrost artefacts: `config/bifrost/config.template.json`, `config/launchd/ai.bifrost.gateway.plist`, `config/launchd/ai.bifrost.cache-sweep.plist`, `mahavishnu/launchd_templates/ai.bifrost.*.plist` and the whole `mahavishnu/bifrost/` package are **still tracked on mahavishnu's `main`**. Only the *installed* `~/Library/LaunchAgents/ai.bifrost.*` plists are gone, and `config/bifrost/README.md` with them |
| Bifrost's semantic-cache plugin cannot resolve the embedding provider | None | The gateway and its plugin were retired between 2026-11-29 and 2026-12-06, so there is no plugin left to resolve anything. The general rule survives: a semantic cache and a tier fallback cannot share a path |
| Deleting the fork drops HNSW indexing | High | 1.4 upstream first; 1.5 deletes last. Correct the false "Oneiric already supports HNSW" claims in the same change. |
| Akosha's `hot.db` rebuild loses telemetry | Medium | Back up `hot.db` **and** `hot.db.wal` together; stop the server first; the file is **3.6 GiB** (measured 2026-12-06) and `conversations` now holds rows, so the rebuild is no longer free. |
| The mock reaches a semantic tier | High | Startup failure (0.3) plus `/health` exposing the active leg and space id. |
| The feed stays empty after the producer fix | Medium | The feed reads `spans_substrate`; aging reads `conversations`. Assert on both. |
| Oneiric's release is not published before the pin moves | Medium | The pin bump is the operator's. Phases 2–4 wait on it; Phase 0 does not. |

## Out of scope

- Moving `spans_substrate` or `metrics_substrate` to Postgres. They are
  columnar observability data with no embedding column; DuckDB is the right
  tool and Postgres is not. What standardises is the **vector** store
  technology.
- The cold store (R2/S3) and the cold tier's record shape.
- Cross-component shared vector tables. The warm table is Akosha-scoped and
  default-deny (`caller_namespace='akosha'`, `cross_namespace_grant=False`).
- Legacy record retention and backwards-compatibility shims. Pre-1.0:
  replace, do not extend.

## Open decisions

Carried from the design (§12):

1. **Tenant isolation** — logical predicate or physical partition.
2. **Failure semantics** — whether a warm tier that cannot initialise
   fails startup loudly **(i)** or is disabled as a whole **(ii)** (spec
   D6, C8; §2.3). Both avoid the mixed state, and neither falls back to a
   different backend. The operator picks.
3. **The warm tier's timezone contract** — naive UTC everywhere (the
   pgvector column becomes a `TIMESTAMP`) or aware UTC everywhere (the
   DuckDB columns become `TIMESTAMPTZ` and the services stop normalising).
   The two services normalise to naive UTC deliberately
   (`akosha/storage/aging.py:74-82`, `akosha/storage/cold_exporter.py:65-82`)
   and D4's pgvector column is `TIMESTAMPTZ`, so the two ends disagree
   about what a timestamp means (§2.1). The operator picks.
4. **Who reads the warm tier** — give it a `search` method on the store
   and a caller that uses it, or move the search goal to a named
   follow-up plan and re-scope the ANN gate items to the index's own
   behaviour. §1 says "searched by nothing" and §2's goal says the tier
   is "read by something"; only one of those is true today (§2.2), and
   the gate items assume the first. The operator picks the scope.

### Closed by the operator (2026-11-17), and superseded on width (2026-12-06)

- **Where `conversations` comes from — (d), ratified 2026-12-06.** 3.5(a),
  (b), (c) or **(d)**. Option (d) — decoding the `bodai.hooks.*` events
  already on the Redis stream, which carry `transcript_path` and
  `session_id` — is the one that restores the operator's original design
  intent: every machine's session content, pushed centrally, for
  collective processing. **The premise changed before the decision did.**
  The table already had a writer and rows (§3.5), and the mechanism the
  running system uses is the one (d) describes — so this was never a
  question about a table with no input. The operator ratified (d) as the
  design of record on 2026-12-06, which closes it.

- **Width: 1536.** `text-embedding-3-small`'s native width. A measured MTEB
  point (62.3). No `dimensions` parameter, so no component can drift into a
  different truncation of the same model. No local model is width-eligible,
  so the chain either reaches a real provider or fails loudly. The
  `(model, dimensions, space_version)` contract keeps a later move to
  `text-embedding-3-large` @ 1024 a re-embed rather than a redesign.

  **That later move has now happened.** The fleet's own decision
  (`mahavishnu/docs/plans/2026-11-19-fleet-standardisation.md` §1.1)
  settles on `text-embedding-3-large` at 1024, and 1536 is now one of the
  fleet's retired widths. The reasoning above is *why* that move was
  affordable: the contract was built for it, so it is a re-embed and not
  a redesign. What does **not** survive is the "no `dimensions`
  parameter" half — at 1024 the parameter is mandatory on the OpenAI
  leg, and each leg declares whether and how it requests a width (§0.1).
  The closure's other two clauses stand: no local model is
  width-eligible, and the chain either reaches a real provider or fails
  loudly.

- **The mock: startup failure.** Not a per-request fallback, and not
  "widen it to the fleet width and keep writing" as the fleet-768 plan
  proposes. The fleet-768 plan must be updated to match.
