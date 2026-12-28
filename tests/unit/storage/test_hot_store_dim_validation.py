"""Tests for HotStore embedding-dim validation.

Plan: docs/plans/2026-08-29-embedding-dim-fix.md (Phase 2). Pins the
fail-loud contract: schema dim equals ``embedding_dim``; insert() and
search_similar() raise ``ValueError`` on dim mismatch.

The legacy ``TestPgvectorHotStoreConfiguredDim`` class was deleted
2026-09-27 when pgvector migrated from the hot tier to the warm tier.
Warm-tier pgvector dim-validation coverage now lives in
``tests/unit/test_pgvector_warm_store.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from akosha.storage.hot_store import HotStore

if TYPE_CHECKING:
    from pathlib import Path


def _record(
    *,
    conversation_id: str = "conv-1",
    embedding: list[float] | None = None,
) -> MagicMock:
    """Build a HotRecord-shaped MagicMock with a controllable embedding."""
    rec = MagicMock()
    rec.system_id = "sys1"
    rec.conversation_id = conversation_id
    rec.content = "hello"
    rec.embedding = embedding if embedding is not None else [0.1] * 384
    rec.timestamp = datetime(2024, 1, 1, tzinfo=UTC)
    rec.metadata = {"k": "v"}
    return rec


class TestHotStoreAcceptsConfiguredDim:
    """``HotStore(embedding_dim=N)`` builds a schema sized for N."""

    @pytest.mark.asyncio
    async def test_hot_store_accepts_configured_dim(self) -> None:
        """A 768-dim record inserts cleanly into a 768-dim store."""
        hs = HotStore(embedding_dim=768)
        await hs.initialize()

        record = _record(embedding=[0.1] * 768)
        # Should not raises.
        await hs.insert(record)

        result = hs.conn.execute("SELECT COUNT(*) FROM conversations").fetchone()
        assert result[0] == 1
        await hs.close()

    @pytest.mark.asyncio
    async def test_hot_store_default_dim_is_384(self) -> None:
        """Without an embedding service, default falls back to 384."""
        hs = HotStore()
        await hs.initialize()

        # Public attribute must be 384 so existing 384-dim fixtures work.
        assert hs._embedding_dim == 384

        record = _record(embedding=[0.1] * 384)
        await hs.insert(record)
        await hs.close()


class TestHotStoreRejectsMismatchedDim:
    """``insert()`` raises ``ValueError`` on dim mismatch (fail-loud)."""

    @pytest.mark.asyncio
    async def test_hot_store_rejects_mismatched_dim(self) -> None:
        """384 schema rejects a 768-dim record with ValueError."""
        hs = HotStore(embedding_dim=384)
        await hs.initialize()

        bad_record = _record(embedding=[0.1] * 768)
        with pytest.raises(ValueError, match="dim mismatch"):
            await hs.insert(bad_record)
        await hs.close()

    @pytest.mark.asyncio
    async def test_hot_store_768_rejects_384_record(self) -> None:
        """The mirror case — 768 schema rejects a 384-dim record."""
        hs = HotStore(embedding_dim=768)
        await hs.initialize()

        bad_record = _record(embedding=[0.1] * 384)
        with pytest.raises(ValueError, match="dim mismatch"):
            await hs.insert(bad_record)
        await hs.close()


class TestHotStoreSearchRejectsMismatchedQueryDim:
    """``search_similar()`` raises ``ValueError`` on dim mismatch."""

    @pytest.mark.asyncio
    async def test_hot_store_search_rejects_mismatched_query_dim(self) -> None:
        """768-dim store rejects a 384-dim query."""
        hs = HotStore(embedding_dim=768)
        await hs.initialize()

        with pytest.raises(ValueError, match="query dim mismatch"):
            await hs.search_similar([0.1] * 384)
        await hs.close()

    @pytest.mark.asyncio
    async def test_hot_store_384_search_rejects_768_query(self) -> None:
        """Mirror: 384-dim store rejects a 768-dim query."""
        hs = HotStore(embedding_dim=384)
        await hs.initialize()

        with pytest.raises(ValueError, match="query dim mismatch"):
            await hs.search_similar([0.1] * 768)
        await hs.close()


class TestPersistedSchemaWidthMigration:
    """A hot.db written at a retired width is moved aside and rebuilt.

    The substrate's ``CREATE TABLE IF NOT EXISTS`` leaves an existing
    ``embedding FLOAT[384]`` column alone when the store is constructed at
    the active 1024 width, so writes failed inside DuckDB with
    ``Cannot cast list with length 1024 to array with length 384``.
    """

    @pytest.mark.asyncio
    async def test_stale_384_table_is_migrated_to_active_width(self, tmp_path: Path) -> None:
        db_path = tmp_path / "hot.db"
        old = HotStore(database_path=db_path, embedding_dim=384)
        await old.initialize()
        await old.insert(_record(conversation_id="legacy-1", embedding=[0.1] * 384))
        await old.close()

        migrated = HotStore(database_path=db_path, embedding_dim=1024)
        await migrated.initialize()
        try:
            column = migrated.conn.execute(
                "SELECT type FROM pragma_table_info('conversations') WHERE name = 'embedding'"
            ).fetchone()
            assert column is not None
            assert column[0] == "FLOAT[1024]"

            legacy = migrated.conn.execute(
                "SELECT COUNT(*) FROM conversations_legacy_384"
            ).fetchone()
            assert legacy is not None
            assert legacy[0] == 1

            await migrated.insert(_record(conversation_id="fresh-1", embedding=[0.1] * 1024))
            fresh = migrated.conn.execute(
                "SELECT COUNT(*) FROM conversations WHERE conversation_id = 'fresh-1'"
            ).fetchone()
            assert fresh is not None
            assert fresh[0] == 1
        finally:
            await migrated.close()

    @pytest.mark.asyncio
    async def test_matching_width_is_left_alone(self, tmp_path: Path) -> None:
        db_path = tmp_path / "hot.db"
        first = HotStore(database_path=db_path, embedding_dim=1024)
        await first.initialize()
        await first.insert(_record(conversation_id="kept-1", embedding=[0.1] * 1024))
        await first.close()

        reopened = HotStore(database_path=db_path, embedding_dim=1024)
        await reopened.initialize()
        try:
            tables = {
                row[0]
                for row in reopened.conn.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_name LIKE 'conversations_legacy%'"
                ).fetchall()
            }
            assert tables == set()
            rows = reopened.conn.execute(
                "SELECT COUNT(*) FROM conversations WHERE conversation_id = 'kept-1'"
            ).fetchone()
            assert rows is not None
            assert rows[0] == 1
        finally:
            await reopened.close()
