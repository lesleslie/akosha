"""Rerank stage for Akosha's retrieval pipeline.

Fleet standardisation §3.4 fixes the retrieval pipeline shape as::

    retrieve (vector) -> fuse with FTS (RRF) -> rerank -> top-k

The rerank leg is a separately configured model with **its own** space id,
deliberately not the index space, so the ranker can be changed (or replaced
by a cross-encoder) without re-embedding the corpus.

Today the populator is deferred: a hosted cross-encoder needs a second
provider and a second credential, and a local model is not viable on the
deployment machine. So this module ships the contract and the observability
only — :class:`RerankStage` is a documented pass-through that reports its
configuration and never fabricates a reordering. A future populator plugs in
through :class:`RerankProvider`.

The search response carries ``rerank: {model, applied, reordered}`` and
``/health`` reports the index space and the ranker's model and space id
separately (see :func:`build_retrieval_health`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol, TypedDict

from pydantic import BaseModel, Field, field_validator, model_validator

from akosha.processing.embedding_dim import (
    FLEET_EMBEDDING_DIM,
    FLEET_EMBEDDING_MODEL,
    EmbeddingSpace,
    resolve_embedding_dim,
    resolve_embedding_space,
)

logger = logging.getLogger(__name__)

#: Default ranker model — today the same model as the index; the point of a
#: separately configured leg is that it *can* differ tomorrow.
DEFAULT_RERANK_MODEL: str = FLEET_EMBEDDING_MODEL

#: Default ranker width — today the same width as the index.
DEFAULT_RERANK_DIMENSIONS: int = FLEET_EMBEDDING_DIM


def default_ranker_space_id(model: str, dimensions: int) -> str:
    """Return the default ranker space id for ``(model, dimensions)``.

    Prefixed with ``rerank:`` so the ranker leg's space id is deliberately
    distinct from the index space id (``openai:<model>:<dim>``) even while
    both use the same model today.
    """
    return f"rerank:{model}:{dimensions}"


class RerankConfig(BaseModel):
    """Configuration for the rerank leg.

    The ranker is configured independently of the index space: its model,
    width and space id are its own. ``space_id`` defaults to
    ``rerank:<model>:<dimensions>`` and must not equal the index space id —
    a ranker that shared the index's space would gain nothing and would
    re-introduce the coupling the separate leg removes.
    """

    model: str = Field(
        default=DEFAULT_RERANK_MODEL,
        description=(
            "Ranker model name. Deliberately separate from the index model so "
            "the ranker can change without re-embedding the corpus."
        ),
    )
    dimensions: int = Field(
        default=DEFAULT_RERANK_DIMENSIONS,
        description="Ranker vector width (0 for a space-less cross-encoder provider).",
    )
    space_id: str | None = Field(
        default=None,
        description=(
            "Ranker embedding space id. Defaults to 'rerank:<model>:<dimensions>'. "
            "Must not equal the index space id."
        ),
    )

    @field_validator("dimensions", mode="before")
    @classmethod
    def reject_bool_dimensions(cls, value: object) -> object:
        """Reject booleans before Pydantic coerces them to 0/1."""
        if isinstance(value, bool):
            raise ValueError(f"rerank.dimensions must be a non-negative int, got {value!r}")
        return value

    @model_validator(mode="after")
    def validate_space(self) -> RerankConfig:
        """Normalise the model/space id and reject sharing the index space."""
        model = self.model.strip()
        if not model:
            raise ValueError("rerank.model must be a non-empty string")
        if isinstance(self.dimensions, bool) or self.dimensions < 0:
            raise ValueError(
                f"rerank.dimensions must be a non-negative int, got {self.dimensions!r}"
            )
        space_id = (self.space_id or "").strip() or default_ranker_space_id(model, self.dimensions)
        index_space_id = resolve_embedding_space().space_id
        if space_id == index_space_id:
            raise ValueError(
                "rerank.space_id must not equal the index space "
                f"({index_space_id!r}); the ranker leg needs its own space id"
            )
        self.model = model
        self.space_id = space_id
        return self


class RerankProvider(Protocol):
    """A ranker populator over fused candidates.

    A bi-encoder populator scores each candidate in the ranker's own space;
    a cross-encoder scores query and candidate together and needs no second
    space. No production provider is implemented yet (populator deferred).
    """

    async def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        *,
        top_k: int,
    ) -> list[dict[str, Any]]:
        """Return ``candidates`` in the provider's rank order."""
        ...


class RerankResponseMetadata(TypedDict):
    """The ``rerank`` block carried on every search response."""

    model: str
    applied: bool
    reordered: bool


@dataclass(frozen=True)
class RerankOutcome:
    """The rerank stage's result: candidates plus honest observability."""

    candidates: list[dict[str, Any]]
    model: str
    space_id: str
    applied: bool
    reordered: bool

    def metadata(self) -> RerankResponseMetadata:
        """Return the response-facing ``rerank`` metadata block."""
        return {
            "model": self.model,
            "applied": self.applied,
            "reordered": self.reordered,
        }


def _candidate_keys(candidates: list[dict[str, Any]]) -> list[object]:
    """Identify candidates for order comparison (conversation_id, else position)."""
    keys: list[object] = []
    for index, candidate in enumerate(candidates):
        key = candidate.get("conversation_id")
        keys.append(key if key is not None else ("position", index))
    return keys


class RerankStage:
    """Configured rerank stage boundary over the retrieval candidates.

    With no :class:`RerankProvider` (the current production state) the
    stage is a pass-through: it truncates to ``top_k`` without reordering
    and reports ``applied=False, reordered=False``. When a provider is
    supplied, the stage applies it and reports whether the top-k order
    actually changed.
    """

    def __init__(
        self,
        config: RerankConfig | None = None,
        *,
        provider: RerankProvider | None = None,
    ) -> None:
        self._config = config if config is not None else RerankConfig()
        self._provider = provider

    @property
    def config(self) -> RerankConfig:
        """The configured ranker leg."""
        return self._config

    @property
    def model(self) -> str:
        """The configured ranker model name."""
        return self._config.model

    @property
    def space_id(self) -> str:
        """The configured ranker space id (never the index space id)."""
        space_id = self._config.space_id
        if space_id is None:
            raise RuntimeError("RerankConfig.space_id was not normalised by its validator")
        return space_id

    @property
    def has_provider(self) -> bool:
        """True when a ranker populator is wired in."""
        return self._provider is not None

    async def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        *,
        top_k: int | None = None,
    ) -> RerankOutcome:
        """Rank ``candidates`` for ``query`` and return at most ``top_k``.

        Args:
            query: The original search query.
            candidates: Fused candidates in their current order.
            top_k: Maximum number of candidates to return; ``None`` keeps
                every candidate.

        Returns:
            A :class:`RerankOutcome` whose ``candidates`` preserve the
            input order exactly when no provider is configured.
        """
        limit = len(candidates) if top_k is None else max(0, top_k)
        if self._provider is None:
            return RerankOutcome(
                candidates=candidates[:limit].copy(),
                model=self.model,
                space_id=self.space_id,
                applied=False,
                reordered=False,
            )

        ranked = list(await self._provider.rerank(query, candidates.copy(), top_k=limit))
        selected = ranked[:limit]
        reordered = _candidate_keys(selected) != _candidate_keys(candidates[:limit])
        return RerankOutcome(
            candidates=selected,
            model=self.model,
            space_id=self.space_id,
            applied=True,
            reordered=reordered,
        )


def resolve_rerank_config() -> RerankConfig:
    """Resolve the rerank leg from layered config, falling back to defaults.

    Configuration loading must never take the search path or the health
    probe down: a broken config file degrades to the default pass-through
    leg and logs a warning.
    """
    try:
        from akosha.config import get_config

        return get_config().rerank
    except Exception as exc:  # noqa: BLE001, RUF100 - config fallback: rerank config load failure uses defaults
        logger.warning("rerank config load failed (%s); using defaults", exc)
        return RerankConfig()


def resolve_rerank_stage() -> RerankStage:
    """Return the configured pass-through rerank stage (no populator yet)."""
    return RerankStage(resolve_rerank_config())


def resolve_index_space(
    hot_store: Any | None = None,
    embedding_service: Any | None = None,
) -> EmbeddingSpace:
    """Resolve the active index embedding space for ``/health``.

    Prefers the live hot store's configured space and falls back to the
    embedding-service/fleet contract when no store exposes one.
    """
    space = getattr(hot_store, "embedding_space", None)
    if isinstance(space, EmbeddingSpace):
        return space
    return resolve_embedding_space(
        embedding_dim=resolve_embedding_dim(embedding_service),
        embedding_service=embedding_service,
    )


def build_retrieval_health(
    index_space: EmbeddingSpace,
    rerank_config: RerankConfig,
) -> dict[str, Any]:
    """Build the ``/health`` ``retrieval`` check body.

    Reports the index space and the ranker's model and space id separately
    so an operator can see that the ranker is a distinct leg; ``applied``
    is ``False`` while the stage is a pass-through.
    """
    return {
        "ok": True,
        "index_space": {
            "model": index_space.model,
            "dim": index_space.dim,
            "space_id": index_space.space_id,
        },
        "rerank": {
            "model": rerank_config.model,
            "dimensions": rerank_config.dimensions,
            "space_id": rerank_config.space_id,
            "applied": False,
            "pass_through": True,
        },
    }


__all__ = [
    "DEFAULT_RERANK_DIMENSIONS",
    "DEFAULT_RERANK_MODEL",
    "RerankConfig",
    "RerankOutcome",
    "RerankProvider",
    "RerankResponseMetadata",
    "RerankStage",
    "build_retrieval_health",
    "default_ranker_space_id",
    "resolve_index_space",
    "resolve_rerank_config",
    "resolve_rerank_stage",
]
