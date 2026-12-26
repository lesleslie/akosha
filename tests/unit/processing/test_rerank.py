"""Tests for the rerank stage contract in ``akosha.processing.rerank``.

Pins fleet standardisation §3.4: the ranker is a separately configured leg
with its own space id (never the index space), the stage is an honest
pass-through while no populator exists (``applied=False, reordered=False``,
no fabricated reordering), and the observability payloads (search response
metadata + ``/health`` retrieval check) report the index space and ranker
separately.
"""

from __future__ import annotations

from importlib import import_module
from types import SimpleNamespace
from typing import Any

import pytest

from akosha.processing.embedding_dim import (
    FLEET_EMBEDDING_DIM,
    FLEET_EMBEDDING_MODEL,
    FLEET_EMBEDDING_SPACE,
    EmbeddingSpace,
)
from akosha.processing.rerank import (
    DEFAULT_RERANK_DIMENSIONS,
    DEFAULT_RERANK_MODEL,
    RerankConfig,
    RerankStage,
    build_retrieval_health,
    default_ranker_space_id,
    resolve_index_space,
    resolve_rerank_config,
    resolve_rerank_stage,
)


def _candidates() -> list[dict[str, Any]]:
    return [
        {"conversation_id": "c0", "content": "first", "similarity": 0.9},
        {"conversation_id": "c1", "content": "second", "similarity": 0.8},
        {"conversation_id": "c2", "content": "third", "similarity": 0.7},
    ]


class TestRerankConfig:
    """The ranker leg is configured separately from the index space."""

    def test_defaults_match_fleet_model_but_own_space_id(self) -> None:
        cfg = RerankConfig()
        assert cfg.model == DEFAULT_RERANK_MODEL == FLEET_EMBEDDING_MODEL
        assert cfg.dimensions == DEFAULT_RERANK_DIMENSIONS == FLEET_EMBEDDING_DIM
        assert cfg.space_id == default_ranker_space_id(cfg.model, cfg.dimensions)
        assert cfg.space_id == f"rerank:{FLEET_EMBEDDING_MODEL}:{FLEET_EMBEDDING_DIM}"
        assert cfg.space_id != FLEET_EMBEDDING_SPACE

    def test_space_id_must_not_equal_index_space_id(self) -> None:
        with pytest.raises(ValueError, match="must not equal the index space"):
            RerankConfig(space_id=FLEET_EMBEDDING_SPACE)

    def test_custom_model_and_space_id_accepted(self) -> None:
        cfg = RerankConfig(model="cohere-rerank-v4", dimensions=0, space_id="rerank:cohere")
        assert cfg.model == "cohere-rerank-v4"
        assert cfg.dimensions == 0
        assert cfg.space_id == "rerank:cohere"

    def test_space_id_defaults_for_custom_model(self) -> None:
        cfg = RerankConfig(model="cross-encoder/ms-marco", dimensions=0)
        assert cfg.space_id == "rerank:cross-encoder/ms-marco:0"

    def test_model_is_stripped(self) -> None:
        cfg = RerankConfig(model="  text-embedding-3-large  ")
        assert cfg.model == "text-embedding-3-large"

    def test_blank_model_rejected(self) -> None:
        with pytest.raises(ValueError, match="non-empty string"):
            RerankConfig(model="   ")

    @pytest.mark.parametrize("bad_dim", [-1, -1024, True])
    def test_invalid_dimensions_rejected(self, bad_dim: object) -> None:
        with pytest.raises(ValueError, match="non-negative int"):
            RerankConfig(dimensions=bad_dim)  # ty: ignore[invalid-argument-type]

    def test_blank_space_id_falls_back_to_default(self) -> None:
        cfg = RerankConfig(space_id="   ")
        assert cfg.space_id == default_ranker_space_id(cfg.model, cfg.dimensions)


class TestRerankStagePassThrough:
    """No populator exists yet: the stage must pass through honestly."""

    @pytest.mark.asyncio
    async def test_pass_through_preserves_order_and_reports_not_applied(self) -> None:
        stage = RerankStage(RerankConfig())
        candidates = _candidates()
        outcome = await stage.rerank("query", candidates)

        assert outcome.candidates == candidates
        assert outcome.applied is False
        assert outcome.reordered is False
        assert outcome.model == FLEET_EMBEDDING_MODEL
        assert outcome.space_id == f"rerank:{FLEET_EMBEDDING_MODEL}:{FLEET_EMBEDDING_DIM}"
        assert stage.has_provider is False

    @pytest.mark.asyncio
    async def test_response_metadata_shape_is_exactly_three_fields(self) -> None:
        stage = RerankStage(RerankConfig())
        outcome = await stage.rerank("query", _candidates())
        metadata = outcome.metadata()

        assert metadata == {
            "model": FLEET_EMBEDDING_MODEL,
            "applied": False,
            "reordered": False,
        }
        assert set(metadata) == {"model", "applied", "reordered"}

    @pytest.mark.asyncio
    async def test_pass_through_truncates_to_top_k_without_claiming_reorder(self) -> None:
        stage = RerankStage(RerankConfig())
        outcome = await stage.rerank("query", _candidates(), top_k=2)

        assert [c["conversation_id"] for c in outcome.candidates] == ["c0", "c1"]
        assert outcome.applied is False
        assert outcome.reordered is False

    @pytest.mark.asyncio
    async def test_empty_candidates_pass_through(self) -> None:
        stage = RerankStage(RerankConfig())
        outcome = await stage.rerank("query", [], top_k=5)

        assert outcome.candidates == []
        assert outcome.metadata() == {
            "model": FLEET_EMBEDDING_MODEL,
            "applied": False,
            "reordered": False,
        }


class _ReversingProvider:
    """Test double proving the stage boundary applies and reports a ranker."""

    def __init__(self, *, reverse: bool = True) -> None:
        self.reverse = reverse

    async def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        *,
        top_k: int,
    ) -> list[dict[str, Any]]:
        del query
        ordered = list(reversed(candidates)) if self.reverse else list(candidates)
        return ordered[:top_k]


class TestRerankStageBoundary:
    """A configured provider is applied and its effect reported truthfully."""

    @pytest.mark.asyncio
    async def test_provider_reorder_sets_applied_and_reordered(self) -> None:
        stage = RerankStage(
            RerankConfig(model="test-ranker", dimensions=0), provider=_ReversingProvider()
        )
        outcome = await stage.rerank("query", _candidates())

        assert stage.has_provider is True
        assert outcome.applied is True
        assert outcome.reordered is True
        assert [c["conversation_id"] for c in outcome.candidates] == ["c2", "c1", "c0"]
        assert outcome.metadata() == {
            "model": "test-ranker",
            "applied": True,
            "reordered": True,
        }

    @pytest.mark.asyncio
    async def test_provider_same_order_reports_applied_but_not_reordered(self) -> None:
        stage = RerankStage(RerankConfig(), provider=_ReversingProvider(reverse=False))
        outcome = await stage.rerank("query", _candidates())

        assert outcome.applied is True
        assert outcome.reordered is False
        assert outcome.candidates == _candidates()

    @pytest.mark.asyncio
    async def test_top_k_single_candidate_cannot_be_reordered(self) -> None:
        stage = RerankStage(RerankConfig(), provider=_ReversingProvider())
        outcome = await stage.rerank("query", _candidates(), top_k=1)

        assert [c["conversation_id"] for c in outcome.candidates] == ["c2"]
        assert outcome.applied is True
        assert outcome.reordered is True

        same = await stage.rerank("query", [{"conversation_id": "only"}], top_k=1)
        assert same.applied is True
        assert same.reordered is False


class TestResolvers:
    """Config/index resolution fails soft and prefers live state."""

    def test_resolve_rerank_config_reads_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        custom = RerankConfig(model="custom-ranker", dimensions=0, space_id="rerank:custom")
        config_module = import_module("akosha.config")
        monkeypatch.setattr(
            config_module,
            "get_config",
            lambda: SimpleNamespace(rerank=custom),
        )
        assert resolve_rerank_config() is custom

    def test_resolve_rerank_config_falls_back_to_defaults(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom() -> Any:
            raise RuntimeError("config unavailable")

        config_module = import_module("akosha.config")
        monkeypatch.setattr(config_module, "get_config", boom)
        cfg = resolve_rerank_config()
        assert cfg.model == DEFAULT_RERANK_MODEL
        assert cfg.space_id == default_ranker_space_id(cfg.model, cfg.dimensions)

    def test_resolve_rerank_stage_is_pass_through(self) -> None:
        stage = resolve_rerank_stage()
        assert isinstance(stage, RerankStage)
        assert stage.has_provider is False

    def test_resolve_index_space_prefers_hot_store_space(self) -> None:
        store_space = EmbeddingSpace(model="store-model", dim=768)
        hot_store = SimpleNamespace(embedding_space=store_space)
        assert resolve_index_space(hot_store, None) is store_space

    def test_resolve_index_space_falls_back_to_embedding_service(self) -> None:
        service = SimpleNamespace(dimension=lambda: 768, backend_name=lambda: "openai")
        space = resolve_index_space(None, service)
        assert space == EmbeddingSpace(model=FLEET_EMBEDDING_MODEL, dim=768)

    def test_resolve_index_space_with_no_inputs_uses_fleet_contract(self) -> None:
        space = resolve_index_space(None, None)
        assert space == EmbeddingSpace(model=FLEET_EMBEDDING_MODEL, dim=FLEET_EMBEDDING_DIM)
        assert space.space_id == FLEET_EMBEDDING_SPACE


class TestRetrievalHealth:
    """/health reports the index space and ranker model/space id separately."""

    def test_reports_both_spaces_distinctly(self) -> None:
        index_space = EmbeddingSpace(model=FLEET_EMBEDDING_MODEL, dim=FLEET_EMBEDDING_DIM)
        rerank_cfg = RerankConfig()
        health = build_retrieval_health(index_space, rerank_cfg)

        assert health["ok"] is True
        assert health["index_space"] == {
            "model": FLEET_EMBEDDING_MODEL,
            "dim": FLEET_EMBEDDING_DIM,
            "space_id": FLEET_EMBEDDING_SPACE,
        }
        assert health["rerank"]["model"] == rerank_cfg.model
        assert health["rerank"]["space_id"] == rerank_cfg.space_id
        assert health["rerank"]["dimensions"] == rerank_cfg.dimensions
        assert health["rerank"]["space_id"] != health["index_space"]["space_id"]
        assert health["rerank"]["applied"] is False
        assert health["rerank"]["pass_through"] is True


class TestConfigIntegration:
    """The rerank leg is declared on AkoshaConfig so YAML keys survive."""

    def test_rerank_declared_on_akosha_config(self) -> None:
        from akosha.config import AkoshaConfig
        from akosha.config import RerankConfig as ConfigRerank

        assert ConfigRerank is RerankConfig
        assert "rerank" in AkoshaConfig.model_fields
        cfg = AkoshaConfig(rerank={"model": "custom-ranker", "dimensions": 0})
        assert cfg.rerank.model == "custom-ranker"
        assert cfg.rerank.space_id == "rerank:custom-ranker:0"

    def test_default_config_rerank_leg_is_pass_through_ready(self) -> None:
        from akosha.config import AkoshaConfig

        cfg = AkoshaConfig()
        assert cfg.rerank.model == DEFAULT_RERANK_MODEL
        assert cfg.rerank.space_id == default_ranker_space_id(
            cfg.rerank.model, cfg.rerank.dimensions
        )
