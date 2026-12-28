"""Akosha data models."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    # Pydantic resolves the (string) field annotations at class-creation
    # time, so ``datetime`` must stay importable at runtime as well.
    from datetime import datetime


@dataclass
class SystemMemoryUpload:
    """System memory upload from Session-Buddy."""

    system_id: str
    upload_id: str
    manifest: dict[str, Any]
    storage_prefix: str
    uploaded_at: datetime


class HotRecord(BaseModel):
    """Hot tier record with full embeddings.

    Pydantic v2 serialises a ``datetime`` field to ISO-8601 on its own, so
    the former ``json_encoders`` entry was a no-op that only raised a
    ``PydanticDeprecatedSince20`` warning at import time.

    # req: REQ-GREENBASE-005
    """

    system_id: str
    conversation_id: str
    content: str
    embedding: list[float]  # FLOAT[embedding_dim] (fleet width 1024)
    timestamp: datetime
    metadata: dict[str, Any]
    #: Optional embedding-space pair; when supplied it must agree with the
    #: store's active space and is stamped on the stored row by the store.
    embedding_model: str | None = None
    embedding_dim: int | None = None


class WarmRecord(BaseModel):
    """Warm tier record with compressed embeddings."""

    system_id: str
    conversation_id: str
    embedding: list[int]  # INT8[embedding_dim] (quantized)
    summary: str  # Extractive summary (3 sentences)
    timestamp: datetime
    metadata: dict[str, Any]
    #: Optional embedding-space pair; when supplied it must agree with the
    #: store's active space and is stamped on the stored row by the store.
    embedding_model: str | None = None
    embedding_dim: int | None = None


class ColdRecord(BaseModel):
    """Cold tier record with ultra-compressed data.

    This is the single definition site; ``akosha.storage.models`` re-exports it
    rather than defining a second class.

    ``fingerprint`` is a MinHash *list*, not bytes. A bytes payload does satisfy
    ``pa.list_(pa.int32())``, but only by being reinterpreted as a list of
    codepoints -- it round-trips and is no longer the MinHash value. ``metadata``
    is the JSON blob the exporter serializes, named the same as on
    HotRecord/WarmRecord so all three tiers present one shape to storage.
    """

    system_id: str
    conversation_id: str
    fingerprint: list[int]  # MinHash fingerprint for fuzzy deduplication
    ultra_summary: str  # Single-sentence summary
    timestamp: datetime
    metadata: dict[str, Any] = Field(default_factory=dict)  # Plain dict for JSON


#: The ``conversation_id`` the event subscriber reserves for its watermark
#: row in the hot tier's ``conversations`` table.
#:
#: The row is bookkeeping, not a conversation: it records how far the
#: ingestion pipeline has got. It is defined here rather than in either
#: of its two users -- the subscriber that writes it and the hot store
#: that must exclude it from every query -- so the two cannot drift
#: apart. A query that returned it would put a phantom entity in the
#: knowledge graph and let a "the pipeline produced something" check be
#: satisfied by a row that records no event.
RESERVED_WATERMARK_CONVERSATION_ID: str = "__bodai_subscriber_watermark__"
