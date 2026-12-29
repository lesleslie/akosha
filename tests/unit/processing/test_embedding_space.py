"""Tests for the embedding-space contract in ``akosha.processing.embedding_dim``.

Pins the fleet ``(embedding_model, embedding_dim)`` pair adopted from Oneiric's
``embedding_contract`` (with an Akosha fallback), the ``EmbeddingSpace``
validation, and the stored/record pair checks used by every storage tier.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from akosha.processing import embedding_dim as embedding_dim_module
from akosha.processing.embedding_dim import (
    FLEET_EMBEDDING_DIM,
    FLEET_EMBEDDING_MODEL,
    FLEET_EMBEDDING_SPACE,
    EmbeddingSpace,
    EmbeddingSpaceMismatchError,
    record_embedding_space,
    resolve_embedding_space,
    validate_record_embedding_space,
    validate_stored_embedding_space,
)


class TestFleetSpaceContract:
    """The fleet model, width, and space id are adopted with Akosha fallbacks."""

    def test_fleet_constants(self) -> None:
        assert FLEET_EMBEDDING_MODEL == "text-embedding-3-large"
        assert FLEET_EMBEDDING_DIM == 1024
        expected_space = f"openai:{FLEET_EMBEDDING_MODEL}:{FLEET_EMBEDDING_DIM}"
        assert expected_space == FLEET_EMBEDDING_SPACE

    def test_adopts_oneiric_model_and_space_when_present(self) -> None:
        oneiric_module = SimpleNamespace(
            FLEET_EMBEDDING_MODEL="fleet-model-v2",
            FLEET_EMBEDDING_DIM=1536,
            FLEET_EMBEDDING_SPACE="openai:fleet-model-v2:1536",
        )
        assert embedding_dim_module._adopt_fleet_embedding_model(oneiric_module) == "fleet-model-v2"
        assert (
            embedding_dim_module._adopt_fleet_embedding_space(oneiric_module)
            == "openai:fleet-model-v2:1536"
        )

    def test_missing_or_invalid_oneiric_values_fall_back(self) -> None:
        assert (
            embedding_dim_module._adopt_fleet_embedding_model(SimpleNamespace())
            == "text-embedding-3-large"
        )
        assert (
            embedding_dim_module._adopt_fleet_embedding_model(
                SimpleNamespace(FLEET_EMBEDDING_MODEL="   ")
            )
            == "text-embedding-3-large"
        )
        assert embedding_dim_module._adopt_fleet_embedding_space(SimpleNamespace()) == (
            f"openai:{FLEET_EMBEDDING_MODEL}:{FLEET_EMBEDDING_DIM}"
        )
        assert (
            embedding_dim_module._adopt_fleet_embedding_space(
                SimpleNamespace(FLEET_EMBEDDING_SPACE=123)
            )
            == f"openai:{FLEET_EMBEDDING_MODEL}:{FLEET_EMBEDDING_DIM}"
        )


class TestEmbeddingSpace:
    """``EmbeddingSpace`` validates its pair and reports a readable id."""

    def test_fleet_pair_uses_fleet_space_id(self) -> None:
        space = EmbeddingSpace(model=FLEET_EMBEDDING_MODEL, dim=FLEET_EMBEDDING_DIM)
        assert space.space_id == FLEET_EMBEDDING_SPACE

    def test_custom_pair_uses_model_colon_dim(self) -> None:
        space = EmbeddingSpace(model="other-model", dim=768)
        assert space.space_id == "other-model:768"

    @pytest.mark.parametrize("bad_model", ["", "   ", None, 123])
    def test_invalid_model_rejected(self, bad_model: object) -> None:
        with pytest.raises(ValueError, match="model must be a non-empty str"):
            EmbeddingSpace(model=bad_model, dim=1024)  # ty: ignore[invalid-argument-type]

    @pytest.mark.parametrize("bad_dim", [0, -1, True, 1024.0, "1024"])
    def test_invalid_dim_rejected(self, bad_dim: object) -> None:
        with pytest.raises(ValueError, match="dim must be a positive int"):
            EmbeddingSpace(model="m", dim=bad_dim)  # ty: ignore[invalid-argument-type]

    def test_resolve_defaults_to_fleet_pair(self) -> None:
        space = resolve_embedding_space()
        assert space == EmbeddingSpace(model=FLEET_EMBEDDING_MODEL, dim=FLEET_EMBEDDING_DIM)

    def test_resolve_honours_explicit_overrides(self) -> None:
        space = resolve_embedding_space(embedding_dim=384, embedding_model="legacy-model")
        assert space.model == "legacy-model"
        assert space.dim == 384

    def test_resolve_uses_active_service_model(self) -> None:
        service = SimpleNamespace(model_name=lambda: "voyage-4")
        space = resolve_embedding_space(embedding_service=service)
        assert space == EmbeddingSpace(model="voyage-4", dim=FLEET_EMBEDDING_DIM)
        assert embedding_dim_module.resolve_embedding_model(service) == "voyage-4"

    def test_resolve_model_falls_back_when_service_has_none(self) -> None:
        assert (
            embedding_dim_module.resolve_embedding_model(SimpleNamespace()) == FLEET_EMBEDDING_MODEL
        )
        assert (
            embedding_dim_module.resolve_embedding_model(SimpleNamespace(model_name=lambda: "   "))
            == FLEET_EMBEDDING_MODEL
        )

        def _boom() -> str:
            raise RuntimeError("service not ready")

        assert (
            embedding_dim_module.resolve_embedding_model(SimpleNamespace(model_name=_boom))
            == FLEET_EMBEDDING_MODEL
        )

    def test_explicit_model_wins_over_active_service(self) -> None:
        service = SimpleNamespace(model_name=lambda: "voyage-4")
        space = resolve_embedding_space(embedding_model="explicit-model", embedding_service=service)
        assert space.model == "explicit-model"


class TestValidateStoredEmbeddingSpace:
    """Stored pairs are asserted; unknown (legacy) models are tolerated."""

    def test_matching_pair_passes(self) -> None:
        space = EmbeddingSpace(model="m", dim=1024)
        validate_stored_embedding_space(space, stored_model="m", stored_dim=1024, context="row")

    def test_recorded_model_mismatch_raises(self) -> None:
        space = EmbeddingSpace(model="m", dim=1024)
        with pytest.raises(EmbeddingSpaceMismatchError, match="Embedding space mismatch"):
            validate_stored_embedding_space(
                space, stored_model="old-model", stored_dim=1024, context="row"
            )

    def test_recorded_dim_mismatch_raises(self) -> None:
        space = EmbeddingSpace(model="m", dim=1024)
        with pytest.raises(EmbeddingSpaceMismatchError, match="dim=384"):
            validate_stored_embedding_space(space, stored_model="m", stored_dim=384, context="row")

    def test_legacy_null_model_with_matching_dim_passes(self) -> None:
        space = EmbeddingSpace(model="m", dim=1024)
        validate_stored_embedding_space(space, stored_model=None, stored_dim=1024, context="row")

    def test_legacy_null_model_with_wrong_dim_raises(self) -> None:
        space = EmbeddingSpace(model="m", dim=1024)
        with pytest.raises(EmbeddingSpaceMismatchError):
            validate_stored_embedding_space(space, stored_model=None, stored_dim=384, context="row")

    def test_unknown_dim_and_model_pass(self) -> None:
        space = EmbeddingSpace(model="m", dim=1024)
        validate_stored_embedding_space(space, stored_model=None, stored_dim=None, context="row")

    def test_mismatch_error_is_a_value_error(self) -> None:
        assert issubclass(EmbeddingSpaceMismatchError, ValueError)


class TestRecordEmbeddingSpace:
    """Records may carry an optional pair; only a real pair is validated."""

    def test_missing_fields_return_none(self) -> None:
        assert record_embedding_space(SimpleNamespace()) == (None, None)

    def test_magicmock_double_returns_none(self) -> None:
        assert record_embedding_space(MagicMock()) == (None, None)

    def test_reads_supplied_pair(self) -> None:
        record = SimpleNamespace(embedding_model="m", embedding_dim=768)
        assert record_embedding_space(record) == ("m", 768)

    def test_validate_record_accepts_matching_pair(self) -> None:
        space = EmbeddingSpace(model="m", dim=768)
        record = SimpleNamespace(conversation_id="c1", embedding_model="m", embedding_dim=768)
        validate_record_embedding_space(record, space)

    def test_validate_record_rejects_conflicting_pair(self) -> None:
        space = EmbeddingSpace(model="m", dim=768)
        record = SimpleNamespace(conversation_id="c1", embedding_model="old", embedding_dim=768)
        with pytest.raises(EmbeddingSpaceMismatchError, match="record 'c1'"):
            validate_record_embedding_space(record, space)
