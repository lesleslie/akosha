"""Tests for embedding-space identity on Akosha's stored vectors.

Plan: fleet standardisation §3.4 — "Carry the space id on every stored vector".
Covers the ``(embedding_model, embedding_dim)`` pair on the DuckDB hot/warm
tables, the pgvector metadata paths, the aging hot→warm copy, and the
idempotent legacy-schema migrations.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import duckdb
import pytest
from oneiric.adapters.vector.vector_types import VectorSearchResult

from akosha.models import HotRecord, WarmRecord
from akosha.processing.embedding_dim import (
    FLEET_EMBEDDING_DIM,
    FLEET_EMBEDDING_MODEL,
    EmbeddingSpace,
    EmbeddingSpaceMismatchError,
)
from akosha.storage import create_hot_store, create_warm_store
from akosha.storage.aging import AgingService
from akosha.storage.hot_store import HotStore
from akosha.storage.pgvector_hot_store import PgvectorHotStore
from akosha.storage.pgvector_warm_store import PgvectorWarmStore
from akosha.storage.warm_store import WarmStore

DIM = 4


def _hot_record(
    *,
    conversation_id: str = "conv-1",
    embedding: list[float] | None = None,
    timestamp: datetime | None = None,
    embedding_model: str | None = None,
    embedding_dim: int | None = None,
) -> HotRecord:
    return HotRecord(
        system_id="sys-1",
        conversation_id=conversation_id,
        content=f"content for {conversation_id}",
        embedding=embedding if embedding is not None else [0.5] * DIM,
        timestamp=timestamp if timestamp is not None else datetime.now(UTC),
        metadata={"k": "v"},
        embedding_model=embedding_model,
        embedding_dim=embedding_dim,
    )


def _warm_record(
    *,
    conversation_id: str = "conv-1",
    embedding_model: str | None = None,
    embedding_dim: int | None = None,
) -> WarmRecord:
    return WarmRecord(
        system_id="sys-1",
        conversation_id=conversation_id,
        embedding=[1] * DIM,
        summary="summary",
        timestamp=datetime.now(UTC),
        metadata={"k": "v"},
        embedding_model=embedding_model,
        embedding_dim=embedding_dim,
    )


def _create_legacy_hot_table(db_path: Path, *, width: int = DIM) -> None:
    """Create a pre-space-contract hot ``conversations`` table with one row."""
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute(
            f"""
            CREATE TABLE conversations (
                system_id VARCHAR,
                conversation_id VARCHAR PRIMARY KEY,
                content TEXT,
                embedding FLOAT[{width}],
                timestamp TIMESTAMP,
                metadata JSON,
                content_hash VARCHAR,
                uploaded_at TIMESTAMP DEFAULT NOW()
            )
            """
        )
        conn.execute(
            "INSERT INTO conversations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                "sys-legacy",
                "legacy-hot",
                "legacy content",
                [0.5] * width,
                datetime(2024, 1, 1),
                json.dumps({"k": "v"}),
                "legacy-hash",
                datetime(2024, 1, 1),
            ],
        )
    finally:
        conn.close()


def _create_legacy_warm_table(db_path: Path, *, width: int = DIM) -> None:
    """Create a pre-space-contract warm ``conversations`` table with one row."""
    conn = duckdb.connect(str(db_path))
    try:
        conn.execute(
            f"""
            CREATE TABLE conversations (
                system_id VARCHAR,
                conversation_id VARCHAR PRIMARY KEY,
                embedding INT8[{width}],
                summary TEXT,
                timestamp TIMESTAMP,
                metadata JSON,
                uploaded_at TIMESTAMP DEFAULT NOW()
            )
            """
        )
        conn.execute(
            "INSERT INTO conversations VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                "sys-legacy",
                "legacy-warm",
                [1] * width,
                "legacy summary",
                datetime(2024, 1, 1),
                json.dumps({"k": "v"}),
                datetime(2024, 1, 1),
            ],
        )
    finally:
        conn.close()


def _adapter_mock(**overrides: Any) -> MagicMock:
    adapter = MagicMock()
    adapter.init = AsyncMock(return_value=None)
    adapter.create_collection = AsyncMock(return_value=True)
    adapter.insert = AsyncMock(return_value=["id"])
    adapter.search = AsyncMock(return_value=[])
    adapter.get = AsyncMock(return_value=[])
    adapter.delete = AsyncMock(return_value=1)
    adapter.cleanup = AsyncMock(return_value=None)
    for name, value in overrides.items():
        setattr(adapter, name, value)
    return adapter


class _FakeConn:
    def __init__(self, tags: list[str] | str) -> None:
        self.tags = tags if isinstance(tags, list) else [tags]
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append((sql, args))
        if len(self.tags) > 1:
            return self.tags.pop(0)
        return self.tags[0]


class _FakeConnCM:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn

    async def __aenter__(self) -> _FakeConn:
        return self.conn

    async def __aexit__(self, *exc: object) -> bool:
        return False


def _migration_adapter(tags: list[str] | str) -> tuple[MagicMock, _FakeConn]:
    conn = _FakeConn(tags)
    adapter = _adapter_mock()
    adapter._qualified_collection = MagicMock(side_effect=lambda name: f'"public"."vectors_{name}"')
    adapter._connection = MagicMock(return_value=_FakeConnCM(conn))
    return adapter, conn


class _Router:
    num_shards = 1

    def get_shard(self, _system_id: str) -> int:
        return 0

    def get_target_shards(self, _system_id: str) -> list[int]:
        return [0]


# ---------------------------------------------------------------------------
# HotStore DuckDB tests
# ---------------------------------------------------------------------------


class TestHotStoreEmbeddingSpace:
    @pytest.mark.asyncio
    async def test_insert_stamps_pair_and_search_returns_it(self) -> None:
        store = HotStore(embedding_dim=DIM)
        await store.initialize()
        try:
            await store.insert(_hot_record())
            row = store.conn.execute(
                "SELECT embedding_model, embedding_dim FROM conversations"
            ).fetchone()
            assert row == (FLEET_EMBEDDING_MODEL, DIM)

            results = await store.search_similar([0.5] * DIM, threshold=0.0)
            assert len(results) == 1
            assert results[0]["embedding_model"] == FLEET_EMBEDDING_MODEL
            assert results[0]["embedding_dim"] == DIM
        finally:
            await store.close()

    @pytest.mark.asyncio
    async def test_custom_model_is_stamped(self) -> None:
        store = HotStore(embedding_dim=DIM, embedding_model="custom-model")
        await store.initialize()
        try:
            assert store.embedding_space == EmbeddingSpace(model="custom-model", dim=DIM)
            await store.insert(_hot_record())
            row = store.conn.execute(
                "SELECT embedding_model, embedding_dim FROM conversations"
            ).fetchone()
            assert row == ("custom-model", DIM)
        finally:
            await store.close()

    @pytest.mark.asyncio
    async def test_record_pair_mismatch_rejected(self) -> None:
        store = HotStore(embedding_dim=DIM)
        await store.initialize()
        try:
            with pytest.raises(EmbeddingSpaceMismatchError):
                await store.insert(_hot_record(embedding_model="other-model"))
            count = store.conn.execute("SELECT COUNT(*) FROM conversations").fetchone()
            assert count[0] == 0
        finally:
            await store.close()

    @pytest.mark.asyncio
    async def test_search_excludes_rows_from_another_space(self) -> None:
        store = HotStore(embedding_dim=DIM)
        await store.initialize()
        try:
            await store.insert(_hot_record(conversation_id="active"))
            await store.insert(_hot_record(conversation_id="stale"))
            store.conn.execute(
                "UPDATE conversations SET embedding_model = 'old-model' "
                "WHERE conversation_id = 'stale'"
            )

            results = await store.search_similar([0.5] * DIM, threshold=0.0)
            assert [r["conversation_id"] for r in results] == ["active"]
        finally:
            await store.close()

    @pytest.mark.asyncio
    async def test_legacy_table_migrated_idempotently(self, tmp_path: Path) -> None:
        db_path = tmp_path / "hot-legacy.db"
        _create_legacy_hot_table(db_path)

        store = HotStore(database_path=db_path, embedding_dim=DIM)
        await store.initialize()
        try:
            row = store.conn.execute(
                "SELECT embedding_model, embedding_dim FROM conversations "
                "WHERE conversation_id = 'legacy-hot'"
            ).fetchone()
            assert row == (None, DIM)

            # Legacy rows have no recorded model, so space-filtered search
            # excludes them rather than mixing spaces.
            legacy_results = await store.search_similar([0.5] * DIM, threshold=0.0)
            assert legacy_results == []

            await store.insert(_hot_record(conversation_id="new-row"))
            active_results = await store.search_similar([0.5] * DIM, threshold=0.0)
            assert [r["conversation_id"] for r in active_results] == ["new-row"]
        finally:
            await store.close()

        reopened = HotStore(database_path=db_path, embedding_dim=DIM)
        await reopened.initialize()
        try:
            row = reopened.conn.execute(
                "SELECT embedding_model, embedding_dim FROM conversations "
                "WHERE conversation_id = 'legacy-hot'"
            ).fetchone()
            assert row == (None, DIM)
            new_row = reopened.conn.execute(
                "SELECT embedding_model, embedding_dim FROM conversations "
                "WHERE conversation_id = 'new-row'"
            ).fetchone()
            assert new_row == (FLEET_EMBEDDING_MODEL, DIM)
        finally:
            await reopened.close()


# ---------------------------------------------------------------------------
# WarmStore DuckDB tests
# ---------------------------------------------------------------------------


class TestWarmStoreEmbeddingSpace:
    @pytest.mark.asyncio
    async def test_insert_and_batch_stamp_pair(self, tmp_path: Path) -> None:
        store = WarmStore(database_path=tmp_path / "warm.db", embedding_dimension=DIM)
        await store.initialize()
        try:
            await store.insert(_warm_record(conversation_id="conv-single"))
            await store.insert_batch([_warm_record(conversation_id="conv-batch")])

            rows = store.conn.execute(
                "SELECT conversation_id, embedding_model, embedding_dim "
                "FROM conversations ORDER BY conversation_id"
            ).fetchall()
            assert rows == [
                ("conv-batch", FLEET_EMBEDDING_MODEL, DIM),
                ("conv-single", FLEET_EMBEDDING_MODEL, DIM),
            ]

            fetched = await store.get_by_conversation_id("conv-single")
            assert fetched is not None
            assert fetched["embedding_model"] == FLEET_EMBEDDING_MODEL
            assert fetched["embedding_dim"] == DIM
        finally:
            await store.close()

    @pytest.mark.asyncio
    async def test_record_pair_mismatch_rejected(self, tmp_path: Path) -> None:
        store = WarmStore(database_path=tmp_path / "warm.db", embedding_dimension=DIM)
        await store.initialize()
        try:
            with pytest.raises(EmbeddingSpaceMismatchError):
                await store.insert(_warm_record(embedding_dim=DIM + 1))
            with pytest.raises(EmbeddingSpaceMismatchError):
                await store.insert_batch([_warm_record(embedding_model="other-model")])
        finally:
            await store.close()

    @pytest.mark.asyncio
    async def test_legacy_table_migrated_and_legacy_row_readable(self, tmp_path: Path) -> None:
        db_path = tmp_path / "warm-legacy.db"
        _create_legacy_warm_table(db_path)

        store = WarmStore(database_path=db_path, embedding_dimension=DIM)
        await store.initialize()
        try:
            fetched = await store.get_by_conversation_id("legacy-warm")
            assert fetched is not None
            assert fetched["embedding_model"] is None
            assert fetched["embedding_dim"] == DIM
        finally:
            await store.close()

        reopened = WarmStore(database_path=db_path, embedding_dimension=DIM)
        await reopened.initialize()
        try:
            row = reopened.conn.execute(
                "SELECT embedding_model, embedding_dim FROM conversations "
                "WHERE conversation_id = 'legacy-warm'"
            ).fetchone()
            assert row == (None, DIM)
        finally:
            await reopened.close()

    @pytest.mark.asyncio
    async def test_recorded_other_model_raises_on_read(self, tmp_path: Path) -> None:
        store = WarmStore(database_path=tmp_path / "warm.db", embedding_dimension=DIM)
        await store.initialize()
        try:
            await store.insert(_warm_record(conversation_id="conv-old"))
            store.conn.execute(
                "UPDATE conversations SET embedding_model = 'old-model' "
                "WHERE conversation_id = 'conv-old'"
            )
            with pytest.raises(EmbeddingSpaceMismatchError):
                await store.get_by_conversation_id("conv-old")
        finally:
            await store.close()

    @pytest.mark.asyncio
    async def test_custom_model_stamped(self, tmp_path: Path) -> None:
        store = WarmStore(
            database_path=tmp_path / "warm.db",
            embedding_dimension=DIM,
            embedding_model="custom-model",
        )
        await store.initialize()
        try:
            assert store.embedding_model == "custom-model"
            await store.insert(_warm_record())
            row = store.conn.execute(
                "SELECT embedding_model, embedding_dim FROM conversations"
            ).fetchone()
            assert row == ("custom-model", DIM)
        finally:
            await store.close()


# ---------------------------------------------------------------------------
# Aging service (hot -> warm)
# ---------------------------------------------------------------------------


class TestAgingPreservesEmbeddingSpace:
    @pytest.mark.asyncio
    async def test_hot_to_warm_copy_preserves_pair(self, tmp_path: Path) -> None:
        hot = HotStore(embedding_dim=DIM)
        await hot.initialize()
        warm = WarmStore(database_path=tmp_path / "warm.db", embedding_dimension=DIM)
        await warm.initialize()
        try:
            old_ts = datetime.now(UTC) - timedelta(days=10)
            await hot.insert(_hot_record(conversation_id="aged", timestamp=old_ts))

            aging = AgingService(hot_store=hot, warm_store=warm, embedding_dim=DIM)
            stats = await aging.migrate_hot_to_warm(cutoff_days=7)
            assert stats.records_migrated == 1
            assert stats.errors == 0

            row = warm.conn.execute(
                "SELECT embedding_model, embedding_dim FROM conversations "
                "WHERE conversation_id = 'aged'"
            ).fetchone()
            assert row == (FLEET_EMBEDDING_MODEL, DIM)
        finally:
            await warm.close()
            await hot.close()


# ---------------------------------------------------------------------------
# Pgvector warm store
# ---------------------------------------------------------------------------


class TestPgvectorWarmStoreEmbeddingSpace:
    def _store(self, monkeypatch: pytest.MonkeyPatch, adapter: MagicMock) -> PgvectorWarmStore:
        import akosha.storage.pgvector_warm_store as mod

        monkeypatch.setattr(mod, "PgvectorAdapter", lambda _settings: adapter)
        return PgvectorWarmStore(
            pg_url="postgresql://localhost:5432/akosha",
            embedding_dimension=DIM,
            shard_router=_Router(),
        )

    @pytest.mark.asyncio
    async def test_insert_writes_pair_and_search_filters_by_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = _adapter_mock()
        store = self._store(monkeypatch, adapter)
        await store.initialize()

        await store.insert(_warm_record())

        inserted = adapter.insert.await_args.args[1][0]
        assert inserted.metadata["embedding_model"] == FLEET_EMBEDDING_MODEL
        assert inserted.metadata["embedding_dim"] == DIM

        await store.search_similar([0.0] * DIM, system_id="sys-1")
        filter_expr = adapter.search.await_args.kwargs["filter_expr"]
        assert filter_expr == {
            "embedding_model": FLEET_EMBEDDING_MODEL,
            "embedding_dim": DIM,
            "system_id": "sys-1",
        }

    @pytest.mark.asyncio
    async def test_get_by_id_returns_pair_and_validates(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter = _adapter_mock()
        adapter.get = AsyncMock(
            return_value=[
                VectorSearchResult(
                    id="conv-1",
                    score=0.0,
                    metadata={
                        "system_id": "sys-1",
                        "summary": "s",
                        "timestamp": "t",
                        "embedding_model": FLEET_EMBEDDING_MODEL,
                        "embedding_dim": DIM,
                        "kept": "yes",
                    },
                )
            ]
        )
        store = self._store(monkeypatch, adapter)
        await store.initialize()

        result = await store.get_by_id("conv-1")
        assert result is not None
        assert result["embedding_model"] == FLEET_EMBEDDING_MODEL
        assert result["embedding_dim"] == DIM
        assert result["metadata"] == {"kept": "yes"}

        adapter.get = AsyncMock(
            return_value=[
                VectorSearchResult(
                    id="conv-old",
                    score=0.0,
                    metadata={
                        "system_id": "sys-1",
                        "embedding_model": "old-model",
                        "embedding_dim": DIM,
                    },
                )
            ]
        )
        with pytest.raises(EmbeddingSpaceMismatchError):
            await store.get_by_id("conv-old")

    @pytest.mark.asyncio
    async def test_search_validates_returned_rows(self, monkeypatch: pytest.MonkeyPatch) -> None:
        adapter = _adapter_mock()
        adapter.search = AsyncMock(
            return_value=[
                VectorSearchResult(
                    id="conv-old",
                    score=0.1,
                    metadata={
                        "system_id": "sys-1",
                        "embedding_model": "old-model",
                        "embedding_dim": DIM,
                    },
                )
            ]
        )
        store = self._store(monkeypatch, adapter)
        await store.initialize()

        with pytest.raises(EmbeddingSpaceMismatchError):
            await store.search_similar([0.0] * DIM)

    @pytest.mark.asyncio
    async def test_migrate_metadata_is_idempotent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        adapter = _adapter_mock()
        store = self._store(monkeypatch, adapter)
        await store.initialize()

        # First pass updates two legacy rows; the second pass finds none.
        tags = ["UPDATE 2"]
        conn = _FakeConn(tags)
        adapter._qualified_collection = MagicMock(
            return_value='"public"."vectors_akosha_warm_shard_000"'
        )
        adapter._connection = MagicMock(return_value=_FakeConnCM(conn))

        assert await store.migrate_embedding_space_metadata() == 2
        sql, args = conn.calls[0]
        assert "jsonb_build_object('embedding_dim'" in sql
        assert "? 'embedding_dim'" in sql
        assert '"public"."vectors_akosha_warm_shard_000"' in sql
        assert args == (DIM,)

        conn.tags = ["UPDATE 0"]
        assert await store.migrate_embedding_space_metadata() == 0

    @pytest.mark.asyncio
    async def test_migrate_requires_initialized(self) -> None:
        store = PgvectorWarmStore(
            pg_url="postgresql://localhost:5432/akosha",
            embedding_dimension=DIM,
            shard_router=_Router(),
        )
        with pytest.raises(RuntimeError, match="not initialized"):
            await store.migrate_embedding_space_metadata()


# ---------------------------------------------------------------------------
# Pgvector hot store (deprecated stub, kept coherent)
# ---------------------------------------------------------------------------


class TestPgvectorHotStoreEmbeddingSpace:
    def _store(self, monkeypatch: pytest.MonkeyPatch, adapter: MagicMock) -> PgvectorHotStore:
        import akosha.storage.pgvector_hot_store as mod

        monkeypatch.setattr(mod, "PgvectorAdapter", lambda _settings: adapter)
        return PgvectorHotStore(
            pg_url="postgresql://localhost:5432/akosha",
            embedding_dimension=DIM,
        )

    @pytest.mark.asyncio
    async def test_insert_search_and_get_carry_pair(self, monkeypatch: pytest.MonkeyPatch) -> None:
        adapter = _adapter_mock()
        store = self._store(monkeypatch, adapter)
        await store.initialize()

        await store.insert(_hot_record(conversation_id="conv-1"))
        inserted = adapter.insert.await_args.args[1][0]
        assert inserted.metadata["embedding_model"] == FLEET_EMBEDDING_MODEL
        assert inserted.metadata["embedding_dim"] == DIM

        adapter.search = AsyncMock(
            return_value=[
                VectorSearchResult(
                    id="conv-1",
                    score=0.1,
                    metadata={
                        "system_id": "sys-1",
                        "content": "c",
                        "timestamp": "t",
                        "embedding_model": FLEET_EMBEDDING_MODEL,
                        "embedding_dim": DIM,
                    },
                )
            ]
        )
        results = await store.search_similar([0.5] * DIM, system_id="sys-1")
        assert results[0]["embedding_model"] == FLEET_EMBEDDING_MODEL
        assert results[0]["embedding_dim"] == DIM
        filter_expr = adapter.search.await_args.kwargs["filter_expr"]
        assert filter_expr == {
            "embedding_model": FLEET_EMBEDDING_MODEL,
            "embedding_dim": DIM,
            "system_id": "sys-1",
        }

        adapter.get = AsyncMock(
            return_value=[
                VectorSearchResult(
                    id="conv-1",
                    score=0.0,
                    metadata={
                        "system_id": "sys-1",
                        "content": "c",
                        "timestamp": "t",
                        "embedding_model": FLEET_EMBEDDING_MODEL,
                        "embedding_dim": DIM,
                    },
                )
            ]
        )
        fetched = await store.get_by_id("conv-1")
        assert fetched is not None
        assert fetched["embedding_model"] == FLEET_EMBEDDING_MODEL
        assert fetched["embedding_dim"] == DIM

        adapter.get = AsyncMock(
            return_value=[
                VectorSearchResult(
                    id="conv-old",
                    score=0.0,
                    metadata={
                        "system_id": "sys-1",
                        "embedding_model": "old-model",
                        "embedding_dim": DIM,
                    },
                )
            ]
        )
        with pytest.raises(EmbeddingSpaceMismatchError):
            await store.get_by_id("conv-old")

    @pytest.mark.asyncio
    async def test_migrate_metadata_is_idempotent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        adapter = _adapter_mock()
        store = self._store(monkeypatch, adapter)
        await store.initialize()

        conn = _FakeConn(["UPDATE 1", "UPDATE 0"])
        adapter._qualified_collection = MagicMock(return_value='"public"."vectors_conversations"')
        adapter._connection = MagicMock(return_value=_FakeConnCM(conn))

        assert await store.migrate_embedding_space_metadata() == 1
        assert await store.migrate_embedding_space_metadata() == 0
        sql, args = conn.calls[0]
        assert "jsonb_build_object('embedding_dim'" in sql
        assert args == (DIM,)

    @pytest.mark.asyncio
    async def test_migrate_requires_initialized(self) -> None:
        store = PgvectorHotStore(
            pg_url="postgresql://localhost:5432/akosha",
            embedding_dimension=DIM,
        )
        with pytest.raises(RuntimeError, match="not initialized"):
            await store.migrate_embedding_space_metadata()


# ---------------------------------------------------------------------------
# Storage factories
# ---------------------------------------------------------------------------


class TestStorageFactoriesThreadEmbeddingModel:
    @pytest.mark.asyncio
    async def test_create_hot_store_threads_model(self) -> None:
        store = create_hot_store(
            embedding_dim=DIM, database_path=":memory:", embedding_model="factory-model"
        )
        assert store.embedding_space == EmbeddingSpace(model="factory-model", dim=DIM)
        await store.initialize()
        try:
            await store.insert(_hot_record())
            row = store.conn.execute(
                "SELECT embedding_model, embedding_dim FROM conversations"
            ).fetchone()
            assert row == ("factory-model", DIM)
        finally:
            await store.close()

    def test_create_warm_store_threads_model(self, tmp_path: Path) -> None:
        store = create_warm_store(
            backend="duckdb-ssd",
            database_path=tmp_path / "warm.db",
            embedding_dimension=DIM,
            embedding_model="factory-model",
        )
        assert isinstance(store, WarmStore)
        assert store.embedding_space == EmbeddingSpace(model="factory-model", dim=DIM)

    def test_default_fleet_space_pair(self) -> None:
        store = WarmStore(database_path=Path("/tmp/unused.db"))
        assert store.embedding_space == EmbeddingSpace(
            model=FLEET_EMBEDDING_MODEL, dim=FLEET_EMBEDDING_DIM
        )
