---
title: Akosha Topic Vocabulary
status: active
role: canonical
topic: lifecycle
last_reviewed: 2026-12-27
---

# Topic Vocabulary v1

**Date:** 2026-12-27
**Status:** accepted <!-- legacy status — see YAML frontmatter -->

## Goal

Repo-local topic-vocabulary supplement for Akosha. The frontmatter validator
unions this `## Seed List` table with the packaged
`oneiric.schemas/topic-vocabulary-v1.md` seed list, so this file adds only the
topics Akosha documents that are not yet in the canonical list.

## Seed List

| Slug | Definition |
|------|------------|
| `akosha-event-pipeline-recovery` | Recovering the `bodai:events` to Akosha ingestion path after missed events. |
| `akosha-otel-feed-recovery` | Recovering the Akosha OpenTelemetry feed after missed events. |
| `cold-store-wiring` | Wiring the ColdStore GCS branch's missing `endpoint_url` from configuration. |
| `cold-tier-fake-gcs` | Using fake-gcs-server as the local cold-tier default and Cloudflare R2 for local XDG. |
| `cold-write-path` | Akosha's cold-tier write path. |
| `mcp-launcher-akosha` | Akosha launcher-mode dispatch discovery (Phase 4b). |
| `unified-pgvector-warm-tier` | Unifying Akosha's pgvector warm tier under fleet-standard embeddings. |
| `version-source-of-truth` | Keeping pyproject.toml as the single source of truth for version strings. |
| `warm-tier-storage` | The pgvector warm tier's storage layout and lazy shard initialization. |

## Contribution Workflow

Add a topic by editing this file's seed list table in a PR that names the slug,
a one-line definition, and the Akosha area it covers. Slugs are kebab-case
matching `^[a-z][a-z0-9-]{2,40}$`, unique, and not reserved words.

## Cross-Reference

See `oneiric.schemas/topic-vocabulary-v1.md` for the canonical vocabulary and
`document-frontmatter-v1.md` for the frontmatter contract that consumes it.
