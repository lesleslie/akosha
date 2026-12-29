"""Embedding service shim — delegates to ``oneiric``.

Akosha used to own its own mock-only ``EmbeddingService``. After the
hybrid-chain refactor in ``oneiric`` (see
``oneiric/docs/plans/2026-08-22-hybrid-embeddings-design.md``), Akosha
delegates here so callers can keep importing
``akosha.processing.embeddings`` while the actual implementation lives
in oneiric.

The shim exposes:

- ``EmbeddingService`` — subclass of oneiric's ``EmbeddingService`` that
  keeps the legacy akosha API surface (``generate_embedding``,
  ``generate_batch_embeddings``, ``compute_similarity``,
  ``rank_by_similarity``, ``_initialized`` flag) so downstream code
  doesn't need to change.
- ``get_embedding_service()`` — memoized factory that returns the
  singleton service for this process.

Why a shim rather than a direct migration of callers to oneiric?
The shim preserves the public import path for any external consumer
(tools, tests, third-party code that imports
``akosha.processing.embeddings``) without requiring coordinated
changes across the Bodai ecosystem.
"""

from __future__ import annotations

import os

import numpy as np
from oneiric.observability.embedding_settings import EmbeddingSettings
from oneiric.observability.embeddings import EmbeddingService as _OneiricEmbeddingService

__all__ = [
    "EmbeddingService",
    "EmbeddingSettings",
    "get_embedding_service",
]


def _load_operator_secrets() -> dict[str, str]:
    """Read operator secrets for launchd-spawned processes with no shell env."""
    try:
        from mcp_common.server.launcher import load_secrets
    except ImportError:
        return {}
    return load_secrets()


def _resolve_embedding_secret(name: str) -> str | None:
    """Resolve an embedding credential from the environment then secrets.env."""
    value = os.environ.get(name, "").strip()
    if value:
        return value
    value = _load_operator_secrets().get(name, "").strip()
    return value or None


def _default_embedding_settings() -> EmbeddingSettings:
    """Build settings for Oneiric's cloud-first embedding fallback chain.

    ``ONEIRIC__EMBEDDINGS__*`` wins when present. When no prefixed OpenAI or
    Voyage key is set, the fleet's conventional ``OPENAI_API_KEY`` and
    ``VOYAGE_API_KEY`` (environment or ``~/.config/secrets.env``) enable their
    legs. With a Voyage key present and no explicit ``backend`` configured,
    the Voyage leg is selected so Akosha's vectors stay in the Voyage space
    instead of probing OpenAI first.
    """
    settings = EmbeddingSettings.from_env()
    updates: dict[str, str] = {}
    if settings.openai_enabled and not settings.openai_api_key:
        openai_key = _resolve_embedding_secret("OPENAI_API_KEY")
        if openai_key:
            updates["openai_api_key"] = openai_key
    if settings.voyage_enabled and not settings.voyage_api_key:
        voyage_key = _resolve_embedding_secret("VOYAGE_API_KEY")
        if voyage_key:
            updates["voyage_api_key"] = voyage_key
            if settings.backend is None:
                updates["backend"] = "voyage"
    if updates:
        settings = settings.model_copy(update=updates)
    return settings


# ---------------------------------------------------------------------------
# Backwards-compatibility subclass
# ---------------------------------------------------------------------------


class EmbeddingService(_OneiricEmbeddingService):
    """Akosha-flavoured EmbeddingService that delegates to oneiric.

    Adds the legacy akosha async API (``generate_embedding``,
    ``generate_batch_embeddings``) and similarity helpers
    (``compute_similarity``, ``rank_by_similarity``) on top of oneiric's
    ``encode`` / ``encode_batch`` / ``embed_trace``. The ``_initialized``
    attribute is preserved for any legacy callers / fixtures that
    inspect it.

    Once ``await initialize()`` has been awaited, ``is_available()``
    reflects whether a real backend probed successfully (it used to
    always be ``False`` because the akosha implementation was mock-only).
    """

    def __init__(
        self,
        settings: EmbeddingSettings | None = None,
        model_name: str | None = None,
    ) -> None:
        resolved_settings = settings or _default_embedding_settings()
        super().__init__(settings=resolved_settings, model_name=model_name)
        # Legacy attribute: callers used to check this to know whether
        # ``initialize`` had been awaited. Now it reflects whether
        # ``initialize`` has actually completed (i.e. the chain has
        # been probed).
        self._initialized: bool = False

    async def initialize(self) -> None:
        """Probe the backend chain once and mark the service initialized."""
        if self._initialized:
            return
        await super().initialize()
        self._initialized = True

    # -- Legacy akosha API (delegating to the oneiric hybrid chain) -----

    async def generate_embedding(
        self,
        text: str,
    ) -> np.ndarray:
        """Legacy akosha alias for ``encode`` after backend initialization."""
        if not self._initialized:
            await self.initialize()
        return await self.encode(text)

    async def generate_batch_embeddings(
        self,
        texts: list[str],
        batch_size: int = 32,  # noqa: ARG002 - retained for API compatibility
    ) -> list[np.ndarray]:
        """Legacy akosha alias for ``encode_batch`` after initialization."""
        if not self._initialized:
            await self.initialize()
        if not texts:
            return []
        return await self.encode_batch(texts)

    async def compute_similarity(
        self,
        embedding1: np.ndarray,
        embedding2: np.ndarray,
    ) -> float:
        """Cosine similarity between two embeddings."""
        emb1 = np.asarray(embedding1, dtype=np.float32)
        emb2 = np.asarray(embedding2, dtype=np.float32)
        return float(np.dot(emb1, emb2))

    async def rank_by_similarity(
        self,
        query_embedding: np.ndarray,
        candidate_embeddings: list[np.ndarray],
        limit: int = 10,
    ) -> list[tuple[int, float]]:
        """Rank candidate embeddings by cosine similarity to the query."""
        if not candidate_embeddings:
            return []
        candidate_matrix = np.asarray(candidate_embeddings, dtype=np.float32)
        similarities = candidate_matrix @ np.asarray(query_embedding, dtype=np.float32)
        k = min(limit, len(similarities))
        top_k_indices = np.argpartition(-similarities, k - 1)[:k]
        top_k_indices = top_k_indices[np.argsort(-similarities[top_k_indices])]
        return [(int(idx), float(similarities[idx])) for idx in top_k_indices]


# ---------------------------------------------------------------------------
# Singleton factory — preserves the pre-refactor ``get_embedding_service``
# API so call sites don't have to change.
# ---------------------------------------------------------------------------

_embedding_service: EmbeddingService | None = None


def get_embedding_service() -> EmbeddingService:
    """Get the process-wide singleton EmbeddingService.

    The singleton is created on first call. ``initialize()`` is awaited
    by the akosha lifespan (``akosha.mcp.server``) after grabbing the
    instance via this factory.

    Returns:
        The singleton ``EmbeddingService``.
    """
    global _embedding_service
    if _embedding_service is None:
        _embedding_service = EmbeddingService()
    return _embedding_service
