"""Tests for Akosha's embedding shim and cloud-first Oneiric wiring."""

from __future__ import annotations

import numpy as np
import pytest
from oneiric.core.lifecycle import LifecycleError

import akosha.processing.embeddings as embeddings_module
from akosha.processing.embeddings import (
    EmbeddingService,
    EmbeddingSettings,
    get_embedding_service,
)


def _patch_probe(
    monkeypatch: pytest.MonkeyPatch,
    service: EmbeddingService,
    *,
    backend: str = "openai_direct",
    ok: bool = True,
) -> None:
    async def probe() -> bool:
        return ok

    monkeypatch.setattr(service, "_probe_order", lambda: ((backend, probe),))


class TestEmbeddingSettingsWiring:
    """Default settings enable Oneiric's cloud first leg from fleet secrets."""

    def test_default_settings_use_openai_env_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-env")
        monkeypatch.delenv("ONEIRIC__EMBEDDINGS__OPENAI_API_KEY", raising=False)
        monkeypatch.setattr(embeddings_module, "_load_operator_secrets", lambda: {})

        service = EmbeddingService()

        assert service._settings.openai_api_key == "sk-test-env"

    def test_oneiric_env_override_wins_over_openai_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-env")
        monkeypatch.setenv("ONEIRIC__EMBEDDINGS__OPENAI_API_KEY", "sk-oneiric")

        service = EmbeddingService()

        assert service._settings.openai_api_key == "sk-oneiric"

    def test_default_settings_fall_back_to_secrets_store(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("ONEIRIC__EMBEDDINGS__OPENAI_API_KEY", raising=False)
        monkeypatch.setattr(
            embeddings_module,
            "_load_operator_secrets",
            lambda: {"OPENAI_API_KEY": "sk-store"},
        )

        service = EmbeddingService()

        assert service._settings.openai_api_key == "sk-store"

    def test_default_settings_use_voyage_key_without_forcing_backend(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VOYAGE_API_KEY", "pa-test-env")
        for name in (
            "ONEIRIC__EMBEDDINGS__VOYAGE_API_KEY",
            "ONEIRIC__EMBEDDINGS__BACKEND",
        ):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(embeddings_module, "_load_operator_secrets", lambda: {})

        service = EmbeddingService()

        assert service._settings.voyage_api_key == "pa-test-env"
        assert service._settings.backend is None
        assert [name for name, _ in service._probe_order()] == [
            "openai_direct",
            "voyage",
            "llama_cpp",
        ]

    def test_explicit_oneiric_backend_wins_over_voyage_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("VOYAGE_API_KEY", "pa-test-env")
        monkeypatch.setenv("ONEIRIC__EMBEDDINGS__BACKEND", "openai_direct")
        monkeypatch.delenv("ONEIRIC__EMBEDDINGS__VOYAGE_API_KEY", raising=False)
        monkeypatch.setattr(embeddings_module, "_load_operator_secrets", lambda: {})

        service = EmbeddingService()

        assert service._settings.voyage_api_key == "pa-test-env"
        assert service._settings.backend == "openai_direct"


class TestEmbeddingService:
    """Tests for the Akosha embedding shim."""

    @pytest.fixture
    def service(self) -> EmbeddingService:
        return EmbeddingService(settings=EmbeddingSettings())

    async def test_initialization_selects_backend(
        self,
        service: EmbeddingService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_probe(monkeypatch, service)

        assert not service._initialized
        assert service.backend_name() == "uninitialized"

        await service.initialize()

        assert service._initialized
        assert service.is_available()
        assert service.backend_name() == "openai_direct"

    async def test_initialization_fails_without_backend(
        self,
        service: EmbeddingService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_probe(monkeypatch, service, ok=False)

        with pytest.raises(LifecycleError):
            await service.initialize()

        assert not service._initialized

    async def test_singleton(self) -> None:
        svc1 = get_embedding_service()
        svc2 = get_embedding_service()

        assert svc1 is svc2

    async def test_generate_embedding_delegates_to_encode(
        self,
        service: EmbeddingService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        service._initialized = True
        expected = np.array([1.0, 0.0, 0.0], dtype=np.float32)

        async def fake_encode(_text: str) -> np.ndarray:
            return expected

        monkeypatch.setattr(service, "encode", fake_encode)

        embedding = await service.generate_embedding("test text")

        np.testing.assert_array_equal(embedding, expected)

    async def test_batch_embeddings_delegate_to_encode_batch(
        self,
        service: EmbeddingService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        service._initialized = True
        expected = [
            np.ones(4, dtype=np.float32),
            np.zeros(4, dtype=np.float32),
        ]

        async def fake_encode_batch(_texts: list[str]) -> list[np.ndarray]:
            return expected

        monkeypatch.setattr(service, "encode_batch", fake_encode_batch)

        embeddings = await service.generate_batch_embeddings(["first", "second"])

        assert len(embeddings) == 2
        np.testing.assert_array_equal(embeddings[0], expected[0])
        np.testing.assert_array_equal(embeddings[1], expected[1])

    async def test_batch_embeddings_empty(self, service: EmbeddingService) -> None:
        service._initialized = True

        assert await service.generate_batch_embeddings([]) == []

    async def test_initialize_returns_early_when_already_initialized(
        self,
        service: EmbeddingService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        calls = 0

        async def probe() -> bool:
            nonlocal calls
            calls += 1
            return True

        monkeypatch.setattr(service, "_probe_order", lambda: (("openai_direct", probe),))

        await service.initialize()
        await service.initialize()

        assert calls == 1
        assert service.backend_name() == "openai_direct"

    async def test_generate_methods_auto_initialize_when_needed(
        self,
        service: EmbeddingService,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _patch_probe(monkeypatch, service)
        expected = np.ones(4, dtype=np.float32)

        async def fake_encode(_text: str) -> np.ndarray:
            return expected

        monkeypatch.setattr(service, "encode", fake_encode)

        embedding = await service.generate_embedding("lazy-init")

        assert service._initialized
        np.testing.assert_array_equal(embedding, expected)

    async def test_compute_similarity(self, service: EmbeddingService) -> None:
        emb1 = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        emb2 = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        emb3 = np.array([0.0, 1.0, 0.0], dtype=np.float32)

        assert abs(await service.compute_similarity(emb1, emb2) - 1.0) < 0.01
        assert abs(await service.compute_similarity(emb1, emb3) - 0.0) < 0.01

    async def test_rank_by_similarity(self, service: EmbeddingService) -> None:
        query = np.array([1.0, 0.0], dtype=np.float32)
        candidates = [
            np.array([0.9, 0.1], dtype=np.float32),
            np.array([0.1, 0.9], dtype=np.float32),
            np.array([0.7, 0.3], dtype=np.float32),
        ]

        results = await service.rank_by_similarity(query, candidates, limit=2)

        assert len(results) == 2
        assert results[0][0] == 0
        assert results[1][0] == 2
        assert results[0][1] > results[1][1]

    async def test_rank_by_similarity_empty(self, service: EmbeddingService) -> None:
        query = np.array([1.0, 0.0], dtype=np.float32)

        assert await service.rank_by_similarity(query, []) == []
