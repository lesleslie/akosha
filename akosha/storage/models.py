"""Storage models for Akosha.

Defines Pydantic models for conversation records, uploads, and metadata.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from akosha.models import ColdRecord as ColdRecord

if TYPE_CHECKING:
    from datetime import datetime


class ConversationMetadata(BaseModel):
    """Metadata for a conversation."""

    source: str | None = None
    tags: list[str] = Field(default_factory=list)
    system_version: str | None = None
    language: str | None = None
    extra: dict[str, Any] = Field(default_factory=dict)


class HotRecord(BaseModel):
    """Record for hot tier storage (0-7 days).

    Contains full content with FLOAT embeddings at the active width
    (fleet width 1024) for vector search.
    """

    system_id: str
    conversation_id: str
    content: str
    embedding: list[float]  # FLOAT[embedding_dim] (fleet width 1024) for vector similarity search
    timestamp: datetime
    metadata: dict[str, Any] = Field(default_factory=dict)  # Plain dict for DuckDB JSON
    #: Optional embedding-space pair; when supplied it must agree with the
    #: store's active space and is stamped on the stored row by the store.
    embedding_model: str | None = None
    embedding_dim: int | None = None


class WarmRecord(BaseModel):
    """Record for warm tier storage (7-90 days).

    Contains compressed INT8 embeddings at the active width (fleet width
    1024) and a 3-sentence summary.
    """

    system_id: str
    conversation_id: str
    embedding: list[int]  # INT8[embedding_dim] quantized (fleet width 1024; 75% size reduction)
    summary: str  # Extractive summary (3 sentences)
    timestamp: datetime
    metadata: dict[str, Any] = Field(default_factory=dict)  # Plain dict for DuckDB JSON
    #: Optional embedding-space pair; when supplied it must agree with the
    #: store's active space and is stamped on the stored row by the store.
    embedding_model: str | None = None
    embedding_dim: int | None = None


class SystemMemoryUpload(BaseModel):
    """Metadata for a Session-Buddy system memory upload.

    Represents an uploaded database from a Session-Buddy instance.
    """

    system_id: str
    upload_id: str
    conversation_count: int
    timestamp: datetime
    manifest_path: str  # Path to manifest.json in cloud storage
    checksum: str | None = None  # SHA-256 checksum for validation
    size_bytes: int | None = None  # Total upload size


# Pydantic v2: resolve datetime forward references before any instantiation
SystemMemoryUpload.model_rebuild()


class IngestionStats(BaseModel):
    """Statistics for ingestion operations."""

    uploads_processed: int = 0
    conversations_ingested: int = 0
    duplicates_skipped: int = 0
    errors_count: int = 0
    processing_time_seconds: float = 0.0


class CodeGraphMetadata(BaseModel):
    """Metadata for a code graph."""

    repo_path: str
    commit_hash: str
    branch: str | None = None
    nodes_count: int
    edges_count: int = 0
    languages: list[str] = Field(default_factory=list)
    ingested_at: datetime
    extra: dict[str, Any] = Field(default_factory=dict)
