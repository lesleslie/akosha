"""Search-response rerank metadata (fleet standardisation §3.4).

The search response must always carry ``rerank: {model, applied, reordered}``.
With the populator deferred the stage is a pass-through: results are
unchanged and ``applied``/``reordered`` are both False. A wired provider is
applied and its effect reported truthfully.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from akosha.mcp.tools.akosha_tools import register_search_tools
from akosha.processing.embeddings import EmbeddingService
from akosha.processing.rerank import RerankConfig, RerankStage


class Vector(list):
    def tolist(self) -> list[float]:
        return list(self)


@dataclass
class CapturingRegistry:
    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def register(self, metadata: Any) -> Any:
        def decorator(func: Any) -> Any:
            self.tools[metadata.name] = func
            return func

        return decorator


@pytest.fixture(autouse=True)
def _disable_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AKOSHA_API_TOKEN", raising=False)
    monkeypatch.setenv("AKOSHA_AUTH_ENABLED", "false")


def _embedding_service() -> MagicMock:
    service = MagicMock(spec=EmbeddingService)
    service.generate_embedding = AsyncMock(return_value=Vector([0.1] * 384))
    return service


def _rows() -> list[dict[str, Any]]:
    return [
        {
            "system_id": "mahavishnu",
            "conversation_id": f"c{i}",
            "content": f"row {i}",
            "similarity": 0.9 - i * 0.1,
            "timestamp": "2026-01-01T00:00:00+00:00",
        }
        for i in range(3)
    ]


def _hot_store(rows: list[dict[str, Any]]) -> MagicMock:
    store = MagicMock()
    store.search_similar = AsyncMock(return_value=rows)
    return store


class _ReversingProvider:
    async def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        *,
        top_k: int,
    ) -> list[dict[str, Any]]:
        del query
        return list(reversed(candidates))[:top_k]


@pytest.mark.asyncio
async def test_search_response_carries_pass_through_rerank_metadata() -> None:
    registry = CapturingRegistry()
    register_search_tools(
        registry,
        _embedding_service(),
        hot_store=_hot_store(_rows()),
        rerank_stage=RerankStage(RerankConfig()),
    )
    result = await registry.tools["akosha_search_all_systems"](query="JWT auth", limit=3)

    assert result["mode"] == "real"
    assert result["total_results"] == 3
    assert [r["conversation_id"] for r in result["results"]] == ["c0", "c1", "c2"]
    assert result["rerank"] == {
        "model": "text-embedding-3-large",
        "applied": False,
        "reordered": False,
    }


@pytest.mark.asyncio
async def test_search_resolves_configured_stage_when_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_stage = RerankStage(RerankConfig(model="configured-ranker", dimensions=0))
    monkeypatch.setattr("akosha.mcp.tools.akosha_tools.resolve_rerank_stage", lambda: custom_stage)
    registry = CapturingRegistry()
    register_search_tools(registry, _embedding_service(), hot_store=_hot_store(_rows()))
    result = await registry.tools["akosha_search_all_systems"](query="JWT auth", limit=2)

    assert result["total_results"] == 2
    assert result["rerank"] == {
        "model": "configured-ranker",
        "applied": False,
        "reordered": False,
    }


@pytest.mark.asyncio
async def test_provider_reorder_is_reported_on_search_response() -> None:
    registry = CapturingRegistry()
    register_search_tools(
        registry,
        _embedding_service(),
        hot_store=_hot_store(_rows()),
        rerank_stage=RerankStage(
            RerankConfig(model="test-ranker", dimensions=0),
            provider=_ReversingProvider(),
        ),
    )
    result = await registry.tools["akosha_search_all_systems"](query="JWT auth", limit=3)

    assert [r["conversation_id"] for r in result["results"]] == ["c2", "c1", "c0"]
    assert result["rerank"] == {
        "model": "test-ranker",
        "applied": True,
        "reordered": True,
    }


@pytest.mark.asyncio
async def test_fallback_response_still_carries_rerank_metadata() -> None:
    registry = CapturingRegistry()
    register_search_tools(
        registry,
        _embedding_service(),
        hot_store=None,
        rerank_stage=RerankStage(RerankConfig()),
    )
    result = await registry.tools["akosha_search_all_systems"](query="JWT auth", limit=5)

    assert result["mode"] == "fallback"
    assert result["total_results"] == 1
    assert result["rerank"] == {
        "model": "text-embedding-3-large",
        "applied": False,
        "reordered": False,
    }
