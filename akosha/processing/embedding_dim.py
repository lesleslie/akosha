"""Embedding space contract — the (model, dimension) pair every stored vector carries.

Used by :mod:`akosha.storage.hot_store`, :mod:`akosha.storage.warm_store`,
:mod:`akosha.storage.pgvector_hot_store`, and
:mod:`akosha.storage.pgvector_warm_store` to size their ``FLOAT[N]`` /
``INT8[N]`` / ``vector(N)`` schema at construction time, to stamp
``(embedding_model, embedding_dim)`` on every stored vector, and to validate
the pair on read/search. :meth:`akosha.main.AkoshaApplication.start` also wires
the resolved dim through ``create_hot_store(embedding_dim=N)`` so the schema is
built against the active backend's dim rather than the historical 384 mock
default.

Resolution order for the dimension:

1. ``embedding_service.dimension()`` (or its ``_backend_dim`` attribute)
   when the service has been initialized and probed a live backend.
2. :data:`FLEET_EMBEDDING_DIM` (1024) — the fleet width contract, adopted
   from Oneiric's ``FLEET_EMBEDDING_DIM`` when that release exports it and
   otherwise the same 1024 constant. There is no per-backend default
   table anymore: the backend-name lookup was what let the retired 384
   mock and the live 768 backend coexist without either being wrong on
   its own terms.
3. ``384`` only for an unprobed legacy ``EmbeddingService`` whose
   ``backend_name()`` is still ``"uninitialized"``. Existing hot-store
   fixtures construct ``HotStore()`` without awaiting ``initialize()``;
   this narrow compatibility fallback keeps those fixtures at their
   historical width while every resolved or fleet path uses the contract
   width.

The model name and space id come from Oneiric's fleet embedding-space contract
(``oneiric.observability.embedding_contract``, re-exported from
``oneiric.observability.embeddings``) when that release exports them;
otherwise Akosha carries the same constants as a fallback so its schema and
Oneiric's target agree.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from importlib import import_module
from typing import TYPE_CHECKING

from oneiric.observability.embedding_contract import (
    FLEET_EMBEDDING_MODEL as _FLEET_EMBEDDING_MODEL_FALLBACK,
)

if TYPE_CHECKING:
    from types import ModuleType

logger = logging.getLogger(__name__)

#: Fleet width contract. Oneiric's ``FLEET_EMBEDDING_DIM`` is authoritative
#: once the release carrying it is pinned; Akosha carries the same value as
#: a fallback so the fleet path never has to guess from a backend name.
_FLEET_EMBEDDING_DIM_FALLBACK: int = 1024


#: Historical width returned only when an explicit, unprobed legacy
#: ``EmbeddingService`` is passed (``backend_name() == "uninitialized"``).
#: Production callers initialize the service before resolving; tests that
#: construct stores without an embedding service rely on this.
_LEGACY_UNPROBED_DIMENSION: int = 384


def _load_oneiric_embedding_module() -> ModuleType | None:
    """Return Oneiric's embedding contract module, or ``None`` if absent.

    Oneiric main exposes the constants from
    ``oneiric.observability.embedding_contract`` and re-exports them
    on ``oneiric.observability.embeddings``. Try the contract module
    first so a consumer never depends on the re-export order.
    """
    for module_name in (
        "oneiric.observability.embedding_contract",
        "oneiric.observability.embeddings",
    ):
        try:
            return import_module(module_name)
        except ImportError:
            continue
    return None


def _adopt_fleet_embedding_dim(oneiric_embeddings: object | None = None) -> int:
    """Return the fleet embedding width, preferring Oneiric's declaration.

    Oneiric's Phase 0 contract exposes ``FLEET_EMBEDDING_DIM`` on
    ``oneiric.observability.embeddings`` (re-exported from
    ``embedding_contract``). Until the release that carries it is pinned here,
    fall back to the same 1024 constant so Akosha's schema and Oneiric's target
    agree.

    Args:
        oneiric_embeddings: Optional module-like object to inspect. Tests
            use this to verify adoption without reloading the real module.

    Returns:
        The positive integer fleet embedding width.
    """
    module: object | None = oneiric_embeddings
    if module is None:
        module = _load_oneiric_embedding_module()
        if module is None:
            logger.debug(
                "akosha.embedding_dim.oneiric_contract_unavailable",
                extra={"error": "no oneiric embedding module could be imported"},
            )
            return _FLEET_EMBEDDING_DIM_FALLBACK

    candidate = getattr(module, "FLEET_EMBEDDING_DIM", None)
    if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate > 0:
        return candidate
    return _FLEET_EMBEDDING_DIM_FALLBACK


def _adopt_fleet_embedding_model(oneiric_embeddings: object | None = None) -> str:
    """Return the fleet embedding model name, preferring Oneiric's declaration."""
    module: object | None = oneiric_embeddings
    if module is None:
        module = _load_oneiric_embedding_module()
        if module is None:
            return _FLEET_EMBEDDING_MODEL_FALLBACK

    candidate = getattr(module, "FLEET_EMBEDDING_MODEL", None)
    if isinstance(candidate, str) and candidate.strip():
        return candidate.strip()
    return _FLEET_EMBEDDING_MODEL_FALLBACK


#: Fleet embedding width (1024), adopted from Oneiric when available.
FLEET_EMBEDDING_DIM: int = _adopt_fleet_embedding_dim()

#: Fleet embedding model (``text-embedding-3-large``), adopted from Oneiric.
FLEET_EMBEDDING_MODEL: str = _adopt_fleet_embedding_model()


def _adopt_fleet_embedding_space(oneiric_embeddings: object | None = None) -> str:
    """Return the fleet embedding space id, preferring Oneiric's declaration."""
    module: object | None = oneiric_embeddings
    if module is None:
        module = _load_oneiric_embedding_module()
        if module is None:
            return f"openai:{FLEET_EMBEDDING_MODEL}:{FLEET_EMBEDDING_DIM}"

    candidate = getattr(module, "FLEET_EMBEDDING_SPACE", None)
    if isinstance(candidate, str) and candidate.strip():
        return candidate.strip()
    return f"openai:{FLEET_EMBEDDING_MODEL}:{FLEET_EMBEDDING_DIM}"


#: Fleet embedding space id (``openai:text-embedding-3-large:1024``).
FLEET_EMBEDDING_SPACE: str = _adopt_fleet_embedding_space()

#: Default dimension when no probed backend dimension is available.
DEFAULT_DIMENSION: int = FLEET_EMBEDDING_DIM


class EmbeddingSpaceMismatchError(ValueError):
    """A stored vector's recorded ``(model, dim)`` pair disagrees with the active space."""


@dataclass(frozen=True)
class EmbeddingSpace:
    """The ``(embedding_model, embedding_dim)`` pair that identifies an embedding space.

    Matches the per-row contract Crackerjack adopted: the model name and width
    are recorded separately (``embedding_model``, ``embedding_dim``) rather
    than as an opaque space version, so a stale-space row is a SQL ``WHERE``
    predicate rather than a guess.
    """

    model: str
    dim: int

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError(f"EmbeddingSpace: model must be a non-empty str, got {self.model!r}")
        if isinstance(self.dim, bool) or not isinstance(self.dim, int) or self.dim <= 0:
            raise ValueError(f"EmbeddingSpace: dim must be a positive int, got {self.dim!r}")

    @property
    def space_id(self) -> str:
        """Human-readable space identifier (the fleet space id when it matches)."""
        if self.model == FLEET_EMBEDDING_MODEL and self.dim == FLEET_EMBEDDING_DIM:
            return FLEET_EMBEDDING_SPACE
        return f"{self.model}:{self.dim}"


def resolve_embedding_model(
    embedding_service: object | None = None,
) -> str:
    """Return the embedding model name for the active backend.

    Resolution order:

    1. ``embedding_service.model_name()`` when it returns a non-empty string
       (the live backend's configured model, e.g. ``voyage-4``).
    2. :data:`FLEET_EMBEDDING_MODEL`, the fleet model contract.

    Args:
        embedding_service: Optional service exposing ``model_name()``.
            ``None`` is the fleet default path.

    Returns:
        The resolved embedding model name.
    """
    if embedding_service is not None:
        model_name = getattr(embedding_service, "model_name", None)
        if callable(model_name):
            try:
                name = model_name()
            except Exception as exc:  # noqa: BLE001, RUF100 - background_task: probing the embedding service model falls back when the call raises
                logger.debug(
                    "akosha.embedding_dim.model_name_failed",
                    extra={"error": str(exc)},
                )
                name = None
            if isinstance(name, str) and name.strip():
                return name.strip()
    return FLEET_EMBEDDING_MODEL


def resolve_embedding_space(
    embedding_dim: int | None = None,
    embedding_model: str | None = None,
    embedding_service: object | None = None,
) -> EmbeddingSpace:
    """Return the active embedding space pair.

    Args:
        embedding_dim: Explicit width to pin; ``None`` uses the fleet width
            contract (:data:`DEFAULT_DIMENSION`).
        embedding_model: Explicit model name to pin; ``None`` uses the active
            embedding service's model when it exposes one, else the fleet
            model contract (:data:`FLEET_EMBEDDING_MODEL`).
        embedding_service: Optional service exposing ``model_name()``.

    Returns:
        The validated :class:`EmbeddingSpace` pair.
    """
    resolved_dim = embedding_dim if embedding_dim is not None else resolve_embedding_dim()
    resolved_model = (
        embedding_model
        if embedding_model is not None
        else resolve_embedding_model(embedding_service)
    )
    return EmbeddingSpace(model=resolved_model, dim=resolved_dim)


def _normalized_stored_model(stored_model: object) -> str | None:
    """Return a non-empty stored model string, else ``None`` (legacy / unknown)."""
    if isinstance(stored_model, str) and stored_model.strip():
        return stored_model.strip()
    return None


def _normalized_stored_dim(stored_dim: object) -> int | None:
    """Return a positive stored width, else ``None`` (legacy / unknown)."""
    if isinstance(stored_dim, bool) or not isinstance(stored_dim, int):
        return None
    return stored_dim if stored_dim > 0 else None


def validate_stored_embedding_space(
    space: EmbeddingSpace,
    *,
    stored_model: object,
    stored_dim: object,
    context: str,
) -> None:
    """Assert a stored vector's recorded pair matches ``space``.

    Legacy rows whose ``embedding_model`` is absent (``None`` / empty) carry an
    unknown model and are not treated as a mismatch; their recorded width, when
    present, is still checked. A recorded pair that disagrees with ``space``
    raises :class:`EmbeddingSpaceMismatchError`.
    """
    model = _normalized_stored_model(stored_model)
    dim = _normalized_stored_dim(stored_dim)
    model_mismatch = model is not None and model != space.model
    dim_mismatch = dim is not None and dim != space.dim
    if model_mismatch or dim_mismatch:
        raise EmbeddingSpaceMismatchError(
            f"Embedding space mismatch for {context}: stored model={stored_model!r} "
            f"dim={stored_dim!r}, expected model={space.model!r} dim={space.dim}. "
            "Re-embed the stored vector to move it into the active space."
        )


def record_embedding_space(record: object) -> tuple[str | None, int | None]:
    """Extract optional ``(embedding_model, embedding_dim)`` from a record.

    Returns ``(None, None)`` for shapes that do not carry the fields (e.g.
    MagicMock test doubles), so callers only validate a pair a caller actually
    supplied.
    """
    model = _normalized_stored_model(getattr(record, "embedding_model", None))
    dim = _normalized_stored_dim(getattr(record, "embedding_dim", None))
    return model, dim


def validate_record_embedding_space(record: object, space: EmbeddingSpace) -> None:
    """Reject a record whose supplied pair disagrees with the store's space."""
    model, dim = record_embedding_space(record)
    if model is None is dim:
        return
    validate_stored_embedding_space(
        space,
        stored_model=model,
        stored_dim=dim,
        context=f"record {getattr(record, 'conversation_id', '?')!r}",
    )


def _probed_dimension(embedding_service: object) -> int | None:
    """Return the live probed dimension if the service exposes a usable int."""
    dim_attr = getattr(embedding_service, "dimension", None)
    live_dim: object = None
    if callable(dim_attr):
        try:
            live_dim = dim_attr()
        except Exception as exc:  # noqa: BLE001, RUF100 - background_task: probing the embedding service dimension falls back when the call raises
            logger.debug(
                "akosha.embedding_dim.dimension_call_failed",
                extra={"error": str(exc)},
            )
            live_dim = None
    elif isinstance(dim_attr, int):
        live_dim = dim_attr
    if isinstance(live_dim, int) and not isinstance(live_dim, bool) and live_dim > 0:
        return live_dim
    backend_dim = getattr(embedding_service, "_backend_dim", None)
    if isinstance(backend_dim, int) and not isinstance(backend_dim, bool) and backend_dim > 0:
        return backend_dim
    return None


def _backend_name(embedding_service: object) -> str | None:
    """Return the backend name if the service exposes one, else ``None``."""
    backend_name = getattr(embedding_service, "backend_name", None)
    if isinstance(backend_name, str):
        return backend_name
    if not callable(backend_name):
        return None
    try:
        name = backend_name()
    except Exception as exc:  # noqa: BLE001, RUF100 - background_task: probing the embedding service backend name falls back when the call raises
        logger.debug(
            "akosha.embedding_dim.backend_name_failed",
            extra={"error": str(exc)},
        )
        return None
    return name if isinstance(name, str) else None


def resolve_embedding_dim(
    embedding_service: object | None = None,
) -> int:
    """Return the embedding vector dimension for the active backend.

    Resolution order:

    1. The probed dimension from ``embedding_service.dimension()`` or
       ``embedding_service._backend_dim`` when it is a positive int.
    2. ``384`` for an explicit legacy service whose ``backend_name()`` is
       still ``"uninitialized"`` (test-fixture compatibility).
    3. :data:`FLEET_EMBEDDING_DIM` (1024), the fleet width contract.

    Args:
        embedding_service: Optional service exposing ``dimension()`` and
            ``backend_name()``. ``None`` is the fleet default path.

    Returns:
        The resolved embedding vector dimension. Always a positive ``int``.
    """
    if embedding_service is None:
        logger.info(
            "akosha.embedding_dim.resolved",
            extra={
                "backend_name": None,
                "backend_dim": DEFAULT_DIMENSION,
                "source": "fleet_contract",
            },
        )
        return DEFAULT_DIMENSION

    probed = _probed_dimension(embedding_service)
    backend_name = _backend_name(embedding_service)
    if probed is not None:
        logger.info(
            "akosha.embedding_dim.resolved",
            extra={
                "backend_name": backend_name,
                "backend_dim": probed,
                "source": "backend_dim",
            },
        )
        return probed

    if backend_name == "uninitialized":
        logger.debug(
            "akosha.embedding_dim.resolved",
            extra={
                "backend_name": backend_name,
                "backend_dim": _LEGACY_UNPROBED_DIMENSION,
                "source": "legacy_uninitialized_service",
            },
        )
        return _LEGACY_UNPROBED_DIMENSION

    logger.info(
        "akosha.embedding_dim.resolved",
        extra={
            "backend_name": backend_name,
            "backend_dim": DEFAULT_DIMENSION,
            "source": "fleet_contract",
        },
    )
    return DEFAULT_DIMENSION


__all__ = [
    "DEFAULT_DIMENSION",
    "FLEET_EMBEDDING_DIM",
    "FLEET_EMBEDDING_MODEL",
    "FLEET_EMBEDDING_SPACE",
    "EmbeddingSpace",
    "EmbeddingSpaceMismatchError",
    "record_embedding_space",
    "resolve_embedding_dim",
    "resolve_embedding_model",
    "resolve_embedding_space",
    "validate_record_embedding_space",
    "validate_stored_embedding_space",
]
