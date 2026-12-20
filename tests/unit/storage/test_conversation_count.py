"""Tests for the bounded conversation count backing the /health feed."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from akosha.models import RESERVED_WATERMARK_CONVERSATION_ID, HotRecord
from akosha.storage.conversation_count import count_conversations
from akosha.storage.hot_store import HotStore


async def _make_store() -> HotStore:
    store = HotStore(database_path=":memory:", embedding_dim=384)
    await store.initialize()
    return store


async def _insert(store: HotStore, conversation_id: str) -> None:
    await store.insert(
        HotRecord(
            system_id="mahavishnu",
            conversation_id=conversation_id,
            content="x",
            embedding=[0.0] * 384,
            timestamp=datetime.now(UTC),
            metadata={},
        )
    )


@pytest.mark.asyncio
async def test_count_excludes_the_watermark_row() -> None:
    store = await _make_store()
    await _insert(store, "c1")
    await _insert(store, RESERVED_WATERMARK_CONVERSATION_ID)
    try:
        assert await count_conversations(store) == 1
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_count_is_bounded_by_limit() -> None:
    store = await _make_store()
    for i in range(4):
        await _insert(store, f"c{i}")
    try:
        assert await count_conversations(store, limit=2) == 2
    finally:
        await store.close()
