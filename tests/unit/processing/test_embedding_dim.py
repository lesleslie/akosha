"""Tests for akosha/processing/embedding_dim.py — the embedding-dim resolver.

Pins the fleet width contract (1024): a live probed backend dimension wins,
the Oneiric fleet constant is adopted when exported, ``BACKEND_DEFAULT_DIMS``
is gone, and only an unprobed legacy service retains the historical 384
fixture width.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from akosha.processing import embedding_dim as embedding_dim_module
from akosha.processing.embedding_dim import (
    DEFAULT_DIMENSION,
    FLEET_EMBEDDING_DIM,
    resolve_embedding_dim,
)


class TestFleetWidthContract:
    """The fleet width is 1024 and no per-backend default table remains."""

    def test_fleet_width_is_1024(self) -> None:
        assert FLEET_EMBEDDING_DIM == 1024
        assert DEFAULT_DIMENSION == FLEET_EMBEDDING_DIM == 1024

    def test_backend_default_dims_table_is_deleted(self) -> None:
        assert not hasattr(embedding_dim_module, "BACKEND_DEFAULT_DIMS")

    def test_no_service_returns_fleet_width(self) -> None:
        assert resolve_embedding_dim() == FLEET_EMBEDDING_DIM
        assert resolve_embedding_dim(None) == FLEET_EMBEDDING_DIM == 1024

    def test_adopts_oneiric_contract_constant_when_present(self) -> None:
        oneiric_module = SimpleNamespace(FLEET_EMBEDDING_DIM=1536)
        assert embedding_dim_module._adopt_fleet_embedding_dim(oneiric_module) == 1536

    def test_adoption_falls_back_to_1024_when_constant_missing_or_invalid(self) -> None:
        assert embedding_dim_module._adopt_fleet_embedding_dim(SimpleNamespace()) == 1024
        assert (
            embedding_dim_module._adopt_fleet_embedding_dim(SimpleNamespace(FLEET_EMBEDDING_DIM=0))
            == 1024
        )
        assert (
            embedding_dim_module._adopt_fleet_embedding_dim(
                SimpleNamespace(FLEET_EMBEDDING_DIM="1024")
            )
            == 1024
        )


class TestResolveEmbeddingDimInitialized:
    """Service with a populated ``dimension()`` returns its reported value."""

    def test_initialized_backend_with_dim_768(self) -> None:
        """An initialized service's probed dimension wins."""
        service = MagicMock()
        service.dimension = MagicMock(return_value=768)
        service.backend_name = MagicMock(return_value="llama_cpp")
        service._backend_dim = 768

        assert resolve_embedding_dim(service) == 768

    def test_initialized_backend_with_dim_1024(self) -> None:
        service = MagicMock()
        service.dimension = MagicMock(return_value=1024)
        service.backend_name = MagicMock(return_value="openai_direct")
        service._backend_dim = 1024

        assert resolve_embedding_dim(service) == 1024

    def test_raw_dimension_and_backend_name_attributes_are_accepted(self) -> None:
        service = SimpleNamespace(dimension=1024, backend_name="openai_direct")

        assert resolve_embedding_dim(service) == 1024


class TestResolveEmbeddingDimUninitialized:
    """Unprobed services fall back to the fleet contract, not a backend table."""

    def test_uninitialized_service_with_unknown_backend_uses_fleet_width(self) -> None:
        service = SimpleNamespace(
            _backend_dim=None,
            dimension=lambda: None,
            backend_name=lambda: "mystery-backend",
        )

        assert resolve_embedding_dim(service) == FLEET_EMBEDDING_DIM == 1024

    def test_uninitialized_service_named_mock_uses_fleet_width_not_table(self) -> None:
        service = SimpleNamespace(
            _backend_dim=None,
            dimension=lambda: None,
            backend_name=lambda: "mock",
        )

        assert resolve_embedding_dim(service) == FLEET_EMBEDDING_DIM == 1024

    def test_uninitialized_service_named_llama_cpp_uses_fleet_width_not_table(self) -> None:
        service = SimpleNamespace(
            _backend_dim=None,
            dimension=lambda: None,
            backend_name=lambda: "llama_cpp",
        )

        assert resolve_embedding_dim(service) == FLEET_EMBEDDING_DIM == 1024

    def test_legacy_uninitialized_service_keeps_384_fixture_width(self) -> None:
        service = SimpleNamespace(
            _backend_dim=None,
            dimension=lambda: None,
            backend_name=lambda: "uninitialized",
        )

        assert resolve_embedding_dim(service) == 384


class TestResolveEmbeddingDimExceptionPaths:
    """Defensive paths resolve to a probed attribute or the fleet width."""

    def test_dimension_method_raises_falls_back_to_attribute(self) -> None:
        service = SimpleNamespace(
            _backend_dim=512,
            dimension=lambda: (_ for _ in ()).throw(RuntimeError("backend down")),
            backend_name=lambda: "mock",
        )

        assert resolve_embedding_dim(service) == 512

    def test_dimension_method_raises_and_no_attribute_uses_fleet_width(self) -> None:
        service = SimpleNamespace(
            dimension=lambda: (_ for _ in ()).throw(ConnectionError("nope")),
            backend_name=lambda: "llama_cpp",
        )

        assert resolve_embedding_dim(service) == FLEET_EMBEDDING_DIM == 1024

    def test_backend_name_raises_falls_back_to_fleet_width(self) -> None:
        service = SimpleNamespace(
            _backend_dim=None,
            dimension=lambda: None,
            backend_name=lambda: (_ for _ in ()).throw(RuntimeError("name lookup broke")),
        )

        assert resolve_embedding_dim(service) == FLEET_EMBEDDING_DIM == 1024

    def test_dimension_returns_non_int_falls_back_to_attribute(self) -> None:
        service = SimpleNamespace(
            _backend_dim=256,
            dimension=lambda: "not-an-int",
            backend_name=lambda: "mock",
        )

        assert resolve_embedding_dim(service) == 256

    def test_dimension_returns_non_int_no_attribute_uses_fleet_width(self) -> None:
        service = SimpleNamespace(
            dimension=lambda: ["also", "not", "int"],
            backend_name=lambda: "model2vec",
        )

        assert resolve_embedding_dim(service) == FLEET_EMBEDDING_DIM == 1024

    @pytest.mark.parametrize("bad_dim", [True, 0, -1])
    def test_invalid_probed_dimensions_are_ignored(self, bad_dim: int) -> None:
        service = SimpleNamespace(
            _backend_dim=bad_dim,
            dimension=lambda: bad_dim,
            backend_name=lambda: "openai_direct",
        )

        assert resolve_embedding_dim(service) == FLEET_EMBEDDING_DIM == 1024
