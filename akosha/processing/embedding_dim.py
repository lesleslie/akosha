"""Embedding dimension contract — single source of truth for "what dim does this backend produce".

Used by :mod:`akosha.storage.hot_store`, :mod:`akosha.storage.warm_store`,
and :mod:`akosha.storage.pgvector_warm_store` to size their ``FLOAT[N]`` /
``INT8[N]`` / ``vector(N)`` schema at construction time, and by
:meth:`akosha.main.AkoshaApplication.start` to wire the resolved dim
through ``create_hot_store(embedding_dim=N)`` so the schema is built
against the active backend's dim rather than the historical 384 mock
default.

Resolution order:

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
"""

from __future__ import annotations

import logging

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


def _adopt_fleet_embedding_dim(oneiric_embeddings: object | None = None) -> int:
    """Return the fleet embedding width, preferring Oneiric's declaration.

    Oneiric's Phase 0 contract exposes ``FLEET_EMBEDDING_DIM`` on
    ``oneiric.adapters.observability.embeddings``. Until the release that
    carries it is pinned here, fall back to the same 1024 constant so
    Akosha's schema and Oneiric's target agree.

    Args:
        oneiric_embeddings: Optional module-like object to inspect. Tests
            use this to verify adoption without reloading the real module.

    Returns:
        The positive integer fleet embedding width.
    """
    module: object | None = oneiric_embeddings
    if module is None:
        try:
            from oneiric.adapters.observability import embeddings as module
        except ImportError as exc:
            logger.debug(
                "akosha.embedding_dim.oneiric_contract_unavailable",
                extra={"error": str(exc)},
            )
            return _FLEET_EMBEDDING_DIM_FALLBACK

    candidate = getattr(module, "FLEET_EMBEDDING_DIM", None)
    if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate > 0:
        return candidate
    return _FLEET_EMBEDDING_DIM_FALLBACK


#: Fleet embedding width (1024), adopted from Oneiric when available.
FLEET_EMBEDDING_DIM: int = _adopt_fleet_embedding_dim()

#: Default dimension when no probed backend dimension is available.
DEFAULT_DIMENSION: int = FLEET_EMBEDDING_DIM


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
    "resolve_embedding_dim",
]
