"""Bounded conversation count for the ``/health`` local-traces feed.

Borrows the :class:`~akosha.storage.hot_store.HotStore` lock and
connection the way :mod:`akosha.storage.metrics_query` does. It lives in
its own module because ``akosha/storage/hot_store.py`` is capped at its
current size by ``tests/unit/test_hot_store_subclass.py``.

Why the count exists: ``_local_traces_feed_state`` used
``len(await hot_store.query_traces(limit=1000))``, which materialises
content and metadata for 1,000 rows on every ``/health`` probe. On a
multi-gigabyte hot store that is slow and serialises concurrent probes
behind the store lock. The feed only needs to know whether anything has
landed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from akosha.models import RESERVED_WATERMARK_CONVERSATION_ID

if TYPE_CHECKING:
    from .hot_store import HotStore

__all__ = ["count_conversations"]


async def count_conversations(store: HotStore, limit: int = 1000) -> int:
    """The number of conversation rows, bounded by ``limit``.

    Mirrors ``HotStore.query_traces``'s watermark exclusion: the event
    subscriber's bookkeeping row is not a conversation and must not count
    as data. Past the limit the count is a lower bound, which is all the
    health feed needs.
    """
    async with store._lock:
        if not store.conn:
            raise RuntimeError("Hot store not initialized")
        row = store.conn.execute(
            "SELECT count(*) FROM (SELECT 1 FROM conversations WHERE conversation_id != ? LIMIT ?)",
            [RESERVED_WATERMARK_CONVERSATION_ID, limit],
        ).fetchone()
        return int(row[0]) if row else 0
