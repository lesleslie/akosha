"""Akosha configuration management using Oneiric MCPBaseSettings pattern.

This module provides centralized configuration management following the
Oneiric pattern with layered configuration loading:
- Defaults in field definitions
- settings/akosha.yaml (committed)
- settings/local.yaml (gitignored)
- Environment variables AKOSHA_*
- **Substrate fields via ``ONEIRIC__SUBSTRATE__*``** (Plan 2 Phase E2).
  Cache/warm/cold/auth/pool settings adopt the shared Bodai substrate
  (see ``oneiric.core.substrate_settings.SubstrateSettings``). Field
  names use the canonical double-underscore convention
  (``cache__max_entries``, ``warm__pg_url``, ``auth__enabled``, etc.)
  matching the env-var form ``ONEIRIC__SUBSTRATE__CACHE__MAX_ENTRIES``.

Configuration loading order (later overrides earlier):
1. Default values in field definitions (substrate defaults for substrate
   fields)
2. settings/akosha.yaml (committed, for production defaults)
3. settings/local.yaml (gitignored, for development)
4. Environment variables ``ONEIRIC__SUBSTRATE__*`` for substrate fields
5. Environment variables ``AKOSHA_{FIELD}`` for Akosha-specific fields

For nested storage configs (HotStorageConfig, etc.), environment variables
use AKOSHA_{FIELD}__{SUBFIELD} format. Substrate fields use
``ONEIRIC__SUBSTRATE__<DOUBLE_UNDERSCORE_FIELD>``.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, model_validator

if TYPE_CHECKING:
    # Type-checker only: import the real base class so ``class AkoshaConfig``
    # sees a single concrete base (no MRO ambiguity).
    from oneiric.core.config import OneiricMCPConfig
else:
    try:
        from oneiric.core.config import OneiricMCPConfig
    except ImportError:
        # Fallback if oneiric is not installed. Defining an empty subclass of
        # BaseModel keeps ``OneiricMCPConfig`` a single class for the type checker,
        # instead of a ``OneiricMCPConfig | BaseModel`` union which would break
        # ``class AkoshaConfig(OneiricMCPConfig)``. The ``TYPE_CHECKING`` branch
        # above shadows this fallback for the type checker.
        class OneiricMCPConfig(BaseModel):
            """Fallback base class when ``oneiric`` is unavailable."""


from akosha.constants import DEFAULT_MCP_PORT
from akosha.processing.rerank import RerankConfig

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_MCP_PORT",
    "AkoshaConfig",
    "CacheConfig",
    "ColdStorageConfig",
    "EventBridgeConfig",
    "HotStorageConfig",
    "OTelConfig",
    "OTelReceiverConfig",
    "RerankConfig",
    "ResourceValidatorConfig",
    "SpansSubstrateConfig",
    "WarmStorageConfig",
    "config",
    "get_config",
    "get_config_singleton",
    "load_config_from_file",
    "validate_storage_config",
]


def _substrate_field(field_name: str) -> Any:
    """Lazy accessor for ``OneiricSettings.substrate.<field_name>``.

    Plan 2 Phase E2 atomic per-file adoption. Reads fresh at instance
    creation time so env vars set between module import and config
    construction are honored (avoids module-load snapshot drift).

    ``load_settings`` is invoked lazily so the oneiric import is not
    forced at module-load (preserves the existing fallback path when
    oneiric is unavailable — the ``OneiricMCPConfig`` shim above).
    """
    from oneiric.core.config import load_settings as _oneiric_load

    return getattr(_oneiric_load().substrate, field_name)


#: Plan 2 Phase E2 — the canonical list of AkoshaConfig fields that have
#: been adopted from ``OneiricSettings.substrate``. The ``get_config``
#: merger strips these from YAML-loaded data so per-class
#: ``default_factory`` lambdas (which read from substrate) take effect.
_SUBSTRATE_MAPPED_TOP_LEVEL: frozenset[str] = frozenset(
    {
        "auth_enabled",
        "auth_loopback_trusted",
        "pool_workers_per_instance",
    },
)
_SUBSTRATE_MAPPED_NESTED: dict[str, frozenset[str]] = {
    "cache": frozenset({"backend", "max_entries", "default_ttl_seconds"}),
    "warm": frozenset({"backend", "pg_url", "pg_pool_size"}),
    "cold": frozenset({"backend", "bucket", "prefix", "compression"}),
}


def _strip_substrate_mapped(data: dict[str, Any]) -> dict[str, Any]:
    """Remove substrate-mapped fields from a config-init dict.

    The substrate settings object is the canonical source of truth for
    these fields (Plan 2 Phase E2). Without this strip, YAML-loaded
    values (e.g. ``warm.pg_url: ""`` from ``settings/akosha.yaml``)
    would silently win over ``ONEIRIC__SUBSTRATE__WARM__PG_URL``
    env-var overrides — breaking the atomic per-file rule that says
    substrate wins.

    The strip is shallow + per-nested-config: top-level substrate fields
    are popped from the dict, and nested substrate fields are popped
    from their respective nested dicts.
    """
    out: dict[str, Any] = {k: v for k, v in data.items() if k not in _SUBSTRATE_MAPPED_TOP_LEVEL}
    for prefix, fields in _SUBSTRATE_MAPPED_NESTED.items():
        nested = out.get(prefix)
        if isinstance(nested, dict):
            out[prefix] = {k: v for k, v in nested.items() if k not in fields}
    return out


def _resolve_hot_store_path(raw_path: str, resolver: Any) -> str:
    """Resolve the configured hot-store path to an absolute DuckDB path.

    Rules:

    - ``":memory:"`` (or an empty value) stays ``":memory:"`` — the
      in-memory DuckDB backend. Nothing to resolve.
    - An absolute path is returned unchanged.
    - A relative path is resolved against the storage BASE directory
      (``<XDG data dir>/akosha``), so a setting like ``hot/hot.db`` is
      portable across machines instead of depending on the process CWD.

    The storage base directory is the same one the warm tier uses
    (``StoragePathResolver.get_warm_store_path``), so the hot and warm
    tiers live side by side under one root.
    """
    text = raw_path.strip()
    if not text or text == ":memory:":
        return ":memory:"
    candidate = Path(text).expanduser()
    if candidate.is_absolute():
        return str(candidate)
    return str(resolver.base_path / candidate)


class HotStorageConfig(BaseModel):
    """Hot storage configuration.

    Attributes:
        backend: Storage backend type (duckdb-memory or duckdb-ssd)
        path: Path to hot storage (usually ":memory:" for in-memory)
        write_ahead_log: Enable write-ahead logging
        wal_path: Path to WAL directory

    Configuration can be set via:
    1. settings/akosha.yaml under hot
    2. settings/local.yaml
    3. Environment variable: AKOSHA__STORAGE__HOT__BACKEND

    NOTE (2026-09-27 audit): ``pgvector`` was a valid hot backend; it was
    removed because pgvector is now a warm-tier-only backend. The DuckDB
    in-memory store is the only hot-tier implementation; the pg_url field
    and AKOSHA__STORAGE__HOT__PG_URL env var were removed in the same pass.
    Migrate any ``backend=pgvector`` hot-tier configs to warm-tier:
    ``AKOSHA__STORAGE__WARM__BACKEND=pgvector`` and
    ``AKOSHA__STORAGE__WARM__PG_URL=<your_dsn>``.

    DURABILITY: ``duckdb-memory`` (``:memory:``) loses every row on
    restart. The durable variant is ``duckdb-ssd`` with a FILE path —
    the hot tier then survives a restart, so the ``conversations`` table
    (and therefore the knowledge graph's source rows) is not wiped on
    every deploy. A relative ``path`` is resolved against the storage
    base directory (XDG data dir) so the setting is portable across
    machines; an absolute path is used as-is.
    """

    backend: str = Field(
        default="duckdb-memory",
        description=(
            "Storage backend: 'duckdb-memory' or 'duckdb-ssd'. "
            "Set via AKOSHA__STORAGE__HOT__BACKEND"
        ),
    )
    path: str = Field(
        default=":memory:",
        description=(
            "DuckDB database path for the hot tier. ':memory:' for the "
            "in-memory backend; a file path (absolute, or relative to the "
            "storage base directory) for the durable 'duckdb-ssd' backend."
        ),
    )
    write_ahead_log: bool = Field(default=True)
    wal_path: Path | None = None  # Will be resolved by model_validator

    def __init__(self, **data: Any) -> None:
        # Honor AKOSHA__STORAGE__HOT__BACKEND
        _env_backend = os.getenv("AKOSHA__STORAGE__HOT__BACKEND", "")
        if _env_backend and "backend" not in data:
            data["backend"] = _env_backend
        super().__init__(**data)

    @model_validator(mode="after")
    def resolve_paths(self) -> HotStorageConfig:
        """Resolve the database path and WAL path using StoragePathResolver."""
        # Imported here, not at module scope: the resolver lives in
        # ``akosha.storage``, which drags in ``akosha.storage.aging``
        # and therefore numpy. Importing the config module must not
        # pay for the storage stack.
        from akosha.storage.path_resolver import StoragePathResolver

        resolver = StoragePathResolver()
        if self.wal_path is None:
            self.wal_path = resolver.get_hot_store_wal_path()
        self.path = _resolve_hot_store_path(self.path, resolver)
        return self


class WarmStorageConfig(BaseModel):
    """Warm storage configuration.

    Attributes:
        backend: Storage backend. Adopted from substrate (``warm__backend``)
            per Plan 2 Phase E2 — substrate defaults to ``pgvector``.
        path: Path to warm storage directory
        pg_url: PostgreSQL connection string for pgvector backend.
            Adopted from substrate (``warm__pg_url``).
        pg_pool_size: SQLAlchemy connection pool size. Adopted from substrate
            (``warm__pg_pool_size``).

    Configuration can be set via:
    1. settings/akosha.yaml under warm
    2. settings/local.yaml
    3. Environment variables: ONEIRIC__SUBSTRATE__WARM__BACKEND,
       ONEIRIC__SUBSTRATE__WARM__PG_URL, ONEIRIC__SUBSTRATE__WARM__PG_POOL_SIZE.
       (Legacy AKOSHA__STORAGE__WARM__* still honored via the ``__init__``
       fallback for one release.)
    """

    backend: str = Field(
        default_factory=lambda: _substrate_field("warm__backend"),
        description=(
            "Storage backend. Adopted from substrate; default 'pgvector'. "
            "Override via ONEIRIC__SUBSTRATE__WARM__BACKEND."
        ),
    )
    path: Path | None = None  # Will be resolved by model_validator
    pg_url: str = Field(
        default_factory=lambda: _substrate_field("warm__pg_url"),
        description=(
            "PostgreSQL connection string for pgvector-backed warm storage. "
            "Required when backend='pgvector'. "
            "Override via ONEIRIC__SUBSTRATE__WARM__PG_URL."
        ),
    )
    pg_pool_size: int = Field(
        default_factory=lambda: _substrate_field("warm__pg_pool_size"),
        description="SQLAlchemy connection pool size (from substrate).",
    )

    def __init__(self, **data: Any) -> None:
        # Legacy ``AKOSHA__STORAGE__WARM__*`` env vars remain honored as a
        # one-release fallback. New code should use ONEIRIC__SUBSTRATE__*
        # (Plan 2 Phase E2).
        _env_backend = os.getenv("AKOSHA__STORAGE__WARM__BACKEND", "")
        _env_pg_url = os.getenv("AKOSHA__STORAGE__WARM__PG_URL", "")
        if _env_backend and "backend" not in data:
            data["backend"] = _env_backend
        if _env_pg_url and "pg_url" not in data:
            data["pg_url"] = _env_pg_url
        if "num_partitions" in data:
            # This knob used to be declared here and read by no production
            # code: the warm store sizes its shards from the top-level
            # ``shard_count`` setting (``akosha/storage/sharding.py``).
            # Pydantic ignores unknown keys silently, so an operator whose
            # overlay still carried it would see no change and no
            # explanation. Say so instead.
            logger.warning(
                "akosha.config.warm.num_partitions_ignored: 'warm.num_partitions' "
                "is not read. The warm tier's shard count comes from the "
                "top-level 'shard_count' setting; set that instead."
            )
        super().__init__(**data)

    @model_validator(mode="after")
    def resolve_paths(self) -> WarmStorageConfig:
        """Resolve warm storage path using StoragePathResolver."""
        if self.path is None:
            # Imported here, not at module scope -- see ``HotStorageConfig.
            # resolve_paths`` for why.
            from akosha.storage.path_resolver import StoragePathResolver

            resolver = StoragePathResolver()
            self.path = resolver.get_warm_store_path()
        return self


# Component-scoped cold-tier overrides. These outrank the fleet-wide
# substrate values (``ONEIRIC__SUBSTRATE__COLD__*``) because each
# component owns its own key space inside its own bucket.
#
# ``backend``, ``bucket`` and ``prefix`` are SUBSTRATE-mapped, so
# ``_strip_substrate_mapped`` removes them from the YAML data and
# ``data`` never carries them. That left
# ``AKOSHA__STORAGE__COLD__BACKEND`` / ``_BUCKET`` / ``_PREFIX`` as
# documented but UNREAD knobs. They are component-scoped (Akosha-specific)
# overrides, so they take precedence over the fleet-wide substrate
# values, exactly like the other ``AKOSHA__STORAGE__COLD__*`` knobs.
#
# ``_PREFIX`` was the one substrate-mapped field with NO component-scoped
# override. That is what made the substrate's shared-bucket design
# unusable: the substrate isolates per-component data by prefix, but the
# prefix was only settable through the FLEET-WIDE
# ``ONEIRIC__SUBSTRATE__COLD__PREFIX``, so every component that read the
# substrate got the same prefix. With a component-scoped prefix, each
# component owns its own key space inside its own bucket and the
# fleet-wide prefix stops being a cross-component contract.
_COLD_NESTED_ENV: tuple[tuple[str, str], ...] = (
    ("AKOSHA__STORAGE__COLD__ENDPOINT_URL", "endpoint_url"),
    ("AKOSHA__STORAGE__COLD__PROJECT", "project"),
    ("AKOSHA__STORAGE__COLD__ACCESS_KEY_ID", "access_key_id"),
    ("AKOSHA__STORAGE__COLD__SECRET_ACCESS_KEY", "secret_access_key"),
    ("AKOSHA__STORAGE__COLD__REGION", "region"),
    ("AKOSHA__STORAGE__COLD__BACKEND", "backend"),
    ("AKOSHA__STORAGE__COLD__BUCKET", "bucket"),
    ("AKOSHA__STORAGE__COLD__PREFIX", "prefix"),
)

# Flat legacy env vars — the FALLBACK for the nested form. Each entry is
# (legacy var, nested var, config key): the legacy var applies only when
# its nested counterpart is unset. Matches the AKOSHA_COLD_* convention
# used in QUICKSTART.md and older settings/local.yaml files.
_COLD_LEGACY_ENV: tuple[tuple[str, str, str], ...] = (
    ("AKOSHA_COLD_ENDPOINT", "AKOSHA__STORAGE__COLD__ENDPOINT_URL", "endpoint_url"),
    ("AKOSHA_COLD_REGION", "AKOSHA__STORAGE__COLD__REGION", "region"),
)


def _apply_cold_env_overrides(data: dict[str, Any]) -> None:
    """Apply the component-scoped cold env vars.

    The environment is the TOP layer of the config stack (see the module
    docstring's loading order), so a var set here overrides whatever the
    operator's ``cold:`` block resolved to.

    Only ``backend``, ``bucket``, ``prefix`` and ``compression`` are
    substrate-mapped; every other field's YAML value reaches ``data``
    intact. A ``"<key>" not in data`` guard would therefore silently
    discard the operator's override — the knob would look settable and
    do nothing.
    """
    for env_name, key in _COLD_NESTED_ENV:
        value = os.getenv(env_name, "")
        if value:
            data[key] = value

    anonymous = os.getenv("AKOSHA__STORAGE__COLD__ANONYMOUS_CREDENTIALS", "")
    if anonymous:
        data["anonymous_credentials"] = anonymous.lower() in ("true", "1", "yes")

    raw_age = os.getenv("AKOSHA__STORAGE__COLD__AGE_THRESHOLD_DAYS", "")
    if raw_age:
        try:
            data["age_threshold_days"] = int(raw_age)
        except ValueError as exc:
            raise ValueError(
                f"AKOSHA__STORAGE__COLD__AGE_THRESHOLD_DAYS must be an integer, got {raw_age!r}"
            ) from exc


def _apply_cold_legacy_env_overrides(data: dict[str, Any]) -> None:
    """Apply the flat legacy cold env vars.

    These are the FALLBACK for the nested form, so they apply only when
    their nested counterpart is unset.
    """
    for legacy_name, nested_name, key in _COLD_LEGACY_ENV:
        if os.getenv(nested_name, ""):
            continue
        value = os.getenv(legacy_name, "")
        if value:
            data[key] = value


class ColdStorageConfig(BaseModel):
    """Cold storage configuration.

    Attributes:
        backend: Storage backend type. Adopted from substrate
            (``cold__backend``) per Plan 2 Phase E2 — substrate defaults to
            ``r2``.
        bucket: Bucket name for cloud storage. Adopted from substrate
            (``cold__bucket``).
        prefix: Object-key prefix. Adopted from substrate
            (``cold__prefix``).
        compression: Compression codec at write time. Adopted from substrate
            (``cold__compression``).
        format: File format (parquet)
        region: Cloud region (S3/R2: 'auto' for R2)
        endpoint_url: Override the API endpoint (fake-gcs-server in dev, R2 in prod)
        project: GCP project ID (gcs backend only; ignored on s3)
        anonymous_credentials: Use anonymous GCS credentials (fake-gcs-server only)
        access_key_id: S3 access key ID (Cloudflare R2 etc.)
        secret_access_key: S3 secret access key
        age_threshold_days: Age at which a warm-tier record ages out to
            the cold tier (default 90, the documented cold-tier boundary).
            Akosha-local policy -- NOT substrate-mapped, so it is settable
            in the nested ``cold:`` block and via
            ``AKOSHA__STORAGE__COLD__AGE_THRESHOLD_DAYS``.

    Configuration can be set via, in DECREASING precedence:
    1. Environment variables (component-scoped — HIGHEST precedence; a var
       set here overrides the ``cold:`` block below):
       AKOSHA__STORAGE__COLD__BACKEND,
       AKOSHA__STORAGE__COLD__BUCKET,
       AKOSHA__STORAGE__COLD__PREFIX,
       AKOSHA__STORAGE__COLD__ENDPOINT_URL,
       AKOSHA__STORAGE__COLD__PROJECT,
       AKOSHA__STORAGE__COLD__ANONYMOUS_CREDENTIALS,
       AKOSHA__STORAGE__COLD__ACCESS_KEY_ID,
       AKOSHA__STORAGE__COLD__SECRET_ACCESS_KEY,
       AKOSHA__STORAGE__COLD__REGION,
       AKOSHA__STORAGE__COLD__AGE_THRESHOLD_DAYS.
       The flat legacy forms (``AKOSHA_COLD_ENDPOINT``,
       ``AKOSHA_COLD_REGION``) are the FALLBACK for the nested form: they
       apply only when their nested counterpart is unset.
    2. Environment variables (substrate, fleet-wide):
       ONEIRIC__SUBSTRATE__COLD__BACKEND, ONEIRIC__SUBSTRATE__COLD__BUCKET,
       ONEIRIC__SUBSTRATE__COLD__PREFIX, ONEIRIC__SUBSTRATE__COLD__COMPRESSION
    3. The operator's XDG overlay, ~/.config/akosha/local.yaml, under the
       ``cold:`` block — for the NON-substrate-mapped keys only
       (``region``, ``endpoint_url``, ``format``, ``project``, ...).
    4. The committed repo defaults, settings/akosha.yaml.

    PER-COMPONENT BUCKETS: each component that has a cold tier owns its
    OWN bucket, so the bucket name and the key prefix are component
    settings, not fleet settings. The substrate's fleet-wide
    ``ONEIRIC__SUBSTRATE__COLD__BUCKET`` / ``_PREFIX`` remain as
    fleet-wide DEFAULTS for a component that has not overridden them,
    but they must not be set to one component's values: the prefix is
    the substrate's isolation mechanism, and it is only settable
    fleet-wide, so two components sharing a bucket would share a prefix
    and overwrite each other's objects. See
    ``docs/decisions/2026-11-05-per-component-cold-storage-buckets.md``
    in the mahavishnu repo.

    IMPORTANT — the YAML ``cold:`` block is NOT the source of truth for
    ``backend`` / ``bucket`` / ``prefix`` / ``compression``:
    ``_strip_substrate_mapped`` removes those four keys from the YAML
    data before the config is built, because the substrate owns them.
    A ``cold.backend:`` line in either YAML file therefore has NO effect
    (it is stripped silently). Use ``AKOSHA__STORAGE__COLD__BACKEND`` or
    ``ONEIRIC__SUBSTRATE__COLD__BACKEND`` to choose the backend.

    BACKEND NAMES: ``r2`` (Cloudflare) is the substrate's default and is
    accepted; it is translated to the ``s3`` adapter at the adapter
    boundary because R2 speaks the S3 API (see
    :func:`akosha.storage.cold_store.resolve_storage_backend`). R2
    additionally requires ``region="auto"`` and explicit credentials —
    the AWS default credential chain does NOT authenticate against R2.
    """

    backend: str = Field(default_factory=lambda: _substrate_field("cold__backend"))
    bucket: str = Field(default_factory=lambda: _substrate_field("cold__bucket"))
    prefix: str = Field(default_factory=lambda: _substrate_field("cold__prefix"))
    compression: str = Field(default_factory=lambda: _substrate_field("cold__compression"))
    format: str = "parquet"
    region: str | None = Field(
        default_factory=lambda: os.getenv("AKOSHA_COLD_REGION", "auto"),
        description=(
            "Cloud region. The default is 'auto' — Cloudflare R2 REQUIRES "
            "'auto' and rejects any other value. 'auto' is also accepted by "
            "the S3-compatible gateways the fleet uses. An operator on a "
            "real AWS region sets it explicitly (AKOSHA_COLD_REGION or "
            "AKOSHA__STORAGE__COLD__REGION). The previous default "
            "('us-west-2') was wrong for R2: it made the cold tier fail to "
            "authenticate against the bucket whenever the XDG layer that "
            "supplies 'auto' was missing."
        ),
    )
    endpoint_url: str | None = None
    project: str | None = None
    anonymous_credentials: bool = False
    access_key_id: str | None = None
    secret_access_key: str | None = None
    age_threshold_days: int = Field(
        default=90,
        ge=1,
        le=36500,
        description=(
            "Age at which a warm-tier record ages out to the cold tier. "
            "The documented cold tier starts at 90 days, and that is the "
            "default. This is an Akosha-local policy, NOT a substrate "
            "field: it is deliberately absent from "
            "_SUBSTRATE_MAPPED_NESTED['cold'] so it survives the "
            "substrate strip and can be set per component (in the "
            "nested ``cold:`` block, or via "
            "AKOSHA__STORAGE__COLD__AGE_THRESHOLD_DAYS). "
            "Bounded to 1..36500 days: this threshold drives IRREVERSIBLE "
            "eviction from the warm tier, so a zero or negative value "
            "would age out the entire tier on the first cycle."
        ),
    )

    def __init__(self, **data: Any) -> None:
        # Nested component-scoped env vars (preferred form). The
        # environment is the top layer of the config stack, so these
        # override whatever ``data`` resolved to.
        _apply_cold_env_overrides(data)
        # Flat legacy env vars (fallback only when nested form unset).
        _apply_cold_legacy_env_overrides(data)
        super().__init__(**data)


class CacheConfig(BaseModel):
    """Cache configuration.

    Attributes:
        backend: Cache backend (redis, memory, multitier, persistent_kv).
            Adopted from substrate (``cache__backend``) per Plan 2 Phase E2.
        max_entries: Maximum entries held by the L1 cache.
            Adopted from substrate (``cache__max_entries``).
        default_ttl_seconds: Default TTL applied to cache entries.
            Adopted from substrate (``cache__default_ttl_seconds``).
        host: Redis hostname
        port: Redis port
        db: Redis database number
        local_ttl_seconds: TTL for in-memory cache
        redis_ttl_seconds: TTL for Redis cache
    """

    backend: str = Field(default_factory=lambda: _substrate_field("cache__backend"))
    max_entries: int | None = Field(
        default_factory=lambda: _substrate_field("cache__max_entries"),
    )
    default_ttl_seconds: float | None = Field(
        default_factory=lambda: _substrate_field("cache__default_ttl_seconds"),
    )
    host: str = Field(default_factory=lambda: os.getenv("AKOSHA_REDIS_HOST", "localhost"))
    port: int = Field(default_factory=lambda: int(os.getenv("AKOSHA_REDIS_PORT", "6379")))
    db: int = 0
    local_ttl_seconds: int = 60
    redis_ttl_seconds: int = 3600


class EventBridgeConfig(BaseModel):
    """EventBridge publisher configuration.

    Attributes:
        enabled: Master toggle for the Akosha-side EventBridge publisher.
        default_topic: Default topic suffix when callers omit one.
        default_source: Producer identifier (``akosha``).
        endpoint: Optional external EventBridge ingestion URL.
        max_concurrency: Max concurrent publishes (reserved).
        timeout_seconds: Per-publish HTTP timeout (reserved).
        dry_run: When True, envelopes are logged but not transmitted.

    Configuration can be set via:
    1. settings/akosha.yaml under eventbridge
    2. settings/local.yaml
    3. Environment variables: AKOSHA_EVENTBRIDGE_ENABLED,
       AKOSHA_EVENTBRIDGE_DRY_RUN, AKOSHA_EVENTBRIDGE_ENDPOINT.
    """

    enabled: bool = Field(
        default=False,
        description=(
            "Master toggle for the EventBridge publisher. Set to True to "
            "begin emitting analytics events to the Bodai EventBridge. "
            "Set via AKOSHA_EVENTBRIDGE_ENABLED."
        ),
    )
    default_topic: str = Field(default="analytics.default")
    default_source: str = Field(default="akosha")
    endpoint: str | None = Field(
        default=None,
        description=(
            "Optional external EventBridge ingestion URL. Reserved for "
            "future AWS PutEvents integration; not consumed by the "
            "current Oneiric dispatcher transport."
        ),
    )
    max_concurrency: int = Field(default=5, ge=1, le=100)
    timeout_seconds: float = Field(default=5.0, gt=0.0)
    dry_run: bool = Field(
        default=True,
        description=(
            "When True, envelopes are logged but not transmitted. Operators "
            "must explicitly set dry_run=False (or AKOSHA_EVENTBRIDGE_DRY_RUN=false) "
            "to actually emit events."
        ),
    )

    def __init__(self, **data: Any) -> None:
        # MCPBaseSettings does not auto-bind nested env vars; mirror the
        # HotStorageConfig pattern (above). Only fills fields not already
        # explicitly passed via ``data``.
        _env_enabled = os.getenv("AKOSHA_EVENTBRIDGE_ENABLED", "")
        _env_dry_run = os.getenv("AKOSHA_EVENTBRIDGE_DRY_RUN", "")
        _env_endpoint = os.getenv("AKOSHA_EVENTBRIDGE_ENDPOINT", "")
        if _env_enabled and "enabled" not in data:
            data["enabled"] = _env_enabled.lower() in ("true", "1", "yes")
        if _env_dry_run and "dry_run" not in data:
            data["dry_run"] = _env_dry_run.lower() in ("true", "1", "yes")
        if _env_endpoint and "endpoint" not in data:
            data["endpoint"] = _env_endpoint
        super().__init__(**data)


class SpansSubstrateConfig(BaseModel):
    """Settings for the OTel span substrate and its receiver.

    v7 §6.4. The port defaults are the canonical OTLP ports, which the
    substrate OWNS per docs/decisions/2026-10-21-otel-substrate-port-ownership.md
    — Grafana Alloy moves to :14317/:14318 at cutover. These exist as real
    fields rather than a defensive ``settings.get(...)`` lookup because
    ``get_config`` strips any key not declared on ``AkoshaConfig``: an
    undeclared key is dropped silently, so the operator sets it, the value
    vanishes, and the receiver binds the canonical ports anyway with nothing
    in the logs to say why.
    """

    receiver_grpc_port: int = Field(
        default=4317,
        description="OTLP/gRPC listen port. Owned by the substrate, not Alloy.",
    )
    receiver_http_port: int = Field(
        default=4318,
        description="OTLP/HTTP listen port. Owned by the substrate, not Alloy.",
    )
    retention_days: int = Field(
        default=14,
        description="Days a span is retained before the §8.1 sweep removes it.",
    )
    retention_sweep_interval_hours: int = Field(
        default=6,
        description="Hours between retention sweeps. PR-A3 ships the task; PR-A4 the body.",
    )
    declared_pairs: list[str] = Field(
        default_factory=list,
        description=(
            "Curated '(task_class:selector)' inventory the FitnessAnalyzer reports on. "
            "NOT derived from observed rows — a pair that went quiet must still be "
            "listed so 'idle' stays distinguishable from 'broken'. Never populate this "
            "with the cross product: 15 task classes x 5 selectors yields 75 rows of "
            "'configured but never emitted', which is the same healthy-looking-zero "
            "defect, only louder. A pair belongs here only when a named emitter is "
            "expected to produce it."
        ),
    )


class ResourceValidatorConfig(BaseModel):
    """Resource-attribute validator settings (v7 §13.2).

    ``allowed_namespaces`` is the allowlist of permitted ``service.namespace``
    values. PR-A7 flipped the fleet default to ``bodai``; ``cli-tools`` is
    the namespace the CLI producers (Claude Code, Codex, Qwen) use. The
    pre-flip ``mcp-ecosystem`` value is deliberately NOT on the list: keeping
    it would permit a producer that has regressed to the old default, which
    is precisely what this validator exists to catch.
    """

    allowed_namespaces: list[str] = Field(
        default_factory=lambda: ["bodai", "cli-tools"],
        description="Permitted service.namespace values (§13.2 allowlist).",
    )
    startup_grace_seconds: int = Field(
        default=300,
        description=(
            "Seconds after construction during which drift does not raise an "
            "alert. The spans are still REJECTED during the grace — the grace "
            "suppresses the alarm, not the rejection. Without it, a "
            "misconfigured producer emitting several namespaces in the first "
            "seconds after bind would page on every restart."
        ),
    )
    rolling_window_seconds: int = Field(
        default=300,
        description="Window for the rate-based (P1 spike) drift track.",
    )
    spike_threshold: int = Field(
        default=3,
        description="Distinct drifted values per producer in the window before P1.",
    )
    sustained_threshold_per_hour: float = Field(
        default=0.5,
        description="Distinct drifted values per hour per producer before P2.",
    )


class OTelReceiverConfig(BaseModel):
    """Settings for the OTLP receiver and the tooling around it.

    v7 §11.4 / §13.6. Two things live here:

    ``known_mcp_servers`` is the static roster the heartbeat watcher checks
    for presence. It is a roster of *expected* producers, not a discovered
    list -- an empty roster means "we do not know who is supposed to be
    reporting", which is a P0 in itself, not a quiet all-clear.

    ``trace_ingester_poller`` gates the legacy ``OtelTraceIngester``. PR-A8
    flips it to ``false``; rollback is a flip back to ``true`` plus a restart,
    never a code revert. The class is retained behind the flag rather than
    deleted so that rollback stays a flag flip, and so the flag never becomes
    "a settings key that maps to deleted code" -- which is a documentation
    lie that outlives the code.

    The retired ``AKOSHA_SKIP_OTEL_INGESTER`` env var is NOT honoured: it
    gates nothing, and an operator who set it would otherwise believe the
    poller is off when the flag is what actually controls it.
    """

    trace_ingester_poller: bool = Field(
        default=True,
        description=(
            "Run the legacy OtelTraceIngester poller. PR-A8 sets this to false: "
            "the poller POSTs empty JSON envelopes to an OTLP/HTTP endpoint, "
            "which no standard receiver answers -- it has ingested nothing "
            "since the OTLP receiver took :4318. Rollback is setting this back "
            "to true and restarting."
        ),
    )
    known_mcp_servers: list[str] = Field(
        default_factory=list,
        description=(
            "Static roster of MCP servers expected to be producing spans. An "
            "EMPTY roster is a P0: the watcher has nothing to check, which is "
            "a misconfiguration, not 'everything is fine'. Names are matched "
            "against the service name on incoming spans."
        ),
    )


class WebSocketInvocationsSubscriberConfig(BaseModel):
    """Settings for the ``websocket_invocations_subscriber`` block.

    This block gates the ORCHESTRATOR: the subscriber that drives the
    ingestion of Mahavishnu's tool-invocation rows into HotStore
    records. It does not index anything by itself — its own indexing
    path was removed on 2026-09-26, and it now only owns the Redis
    push subscriber.

    The producer of the ``conversations`` table that the
    knowledge-graph refresh loop reads is the
    ``bodai_tool_invocation_subscriber`` block. Turning THIS block off
    does not stop the producer; the stack is built when either flag is
    on.

    Declared on ``AkoshaConfig`` so it survives ``get_config()`` — that
    function drops any key that is not an ``AkoshaConfig`` field, and it
    drops it SILENTLY. Before this model existed, the operator's
    ``~/.config/akosha/local.yaml`` overlay
    (``websocket_invocations_subscriber.enabled: true``) was read by
    Oneiric's layered loader and then thrown away by ``get_config()``,
    so the repo default (``enabled: false``) was the only thing that
    ever reached the runtime.
    """

    enabled: bool = Field(
        default=False,
        description=(
            "Run the websocket-invocations subscriber. Off by default; flip "
            "to true (in the XDG overlay) to ingest Mahavishnu tool-call "
            "rows into the hot tier."
        ),
    )
    poll_interval_seconds: float = Field(
        default=5.0,
        description="Reserved for compatibility with the retired poll path.",
    )


class BodaiToolInvocationSubscriberConfig(BaseModel):
    """Settings for the ``bodai_tool_invocation_subscriber`` block.

    The Redis-Streams push path: ``bodai:events`` ->
    ``BodaiToolInvocationSubscriber`` -> ``hot_store.insert``. This is
    the ingestion path that actually populates the ``conversations``
    table in the MCP process; without it the knowledge graph has no
    source rows at all.

    Same declaration rationale as
    :class:`WebSocketInvocationsSubscriberConfig`: an undeclared block
    is dropped from ``get_config()`` without a log line.
    """

    enabled: bool = Field(
        default=False,
        description=(
            "Run the Redis-Streams subscriber. Off by default; flip to true "
            "(in the XDG overlay) once Mahavishnu's producer is publishing "
            "to the ``bodai:events`` stream."
        ),
    )
    redis_url: str = Field(
        default="redis://localhost:6379/0",
        description="Redis connection string for the bodai:events stream.",
    )
    consumer_group: str = Field(
        default="akosha-tool-invocation-indexers",
        description="Redis-Streams consumer group name.",
    )
    xreadgroup_block_ms: int = Field(
        default=1500,
        description="Block timeout passed to XREADGROUP.",
    )
    per_event_timeout_seconds: float = Field(
        default=30.0,
        description="Per-message decode + embed + insert timeout.",
    )


class OTelConfig(BaseModel):
    """Top-level ``otel:`` block. v7 §11.4.

    Three-level nesting (``otel.receiver.*``) has no precedent in akosha --
    every other nested config is two-level. That is why ``otel`` must be
    declared on ``AkoshaConfig``: ``get_config`` drops any key not present in
    ``AkoshaConfig.model_fields``, so an undeclared ``otel:`` block vanishes
    from the settings file with nothing in the logs to say why.
    """

    receiver: OTelReceiverConfig = Field(default_factory=OTelReceiverConfig)


class AkoshaConfig(OneiricMCPConfig):
    """Main Akosha configuration using Oneiric MCPBaseSettings pattern.

    Configuration loading order (later overrides earlier):
    1. Default values in field definitions
    2. settings/akosha.yaml (committed, for production defaults)
    3. settings/local.yaml (gitignored, for development)
    4. Environment variables AKOSHA_{FIELD}

    Attributes:
        server_name: Display name for the MCP server
        mode: Operational mode (lite, standard)
        hot: Hot storage configuration
        warm: Warm storage configuration
        cold: Cold storage configuration
        cache: Cache configuration
        api_port: API server port
        mcp_port: MCP server port
        debug: Enable debug mode
        ingestion_workers: Number of ingestion workers
        max_concurrent_ingests: Maximum concurrent ingestions
        shard_count: Number of shards for distributed queries
    """

    server_name: str = Field(
        default="Akosha Seer",
        description="Display name for Akosha server",
    )
    server_description: str = Field(
        default="Cross-system intelligence and embeddings for the Bodai ecosystem",
        description="Brief description of server functionality",
    )

    # Mode
    mode: str = Field(default_factory=lambda: os.getenv("AKOSHA_MODE", "lite"))

    # Storage
    hot: HotStorageConfig = Field(default_factory=HotStorageConfig)
    warm: WarmStorageConfig = Field(default_factory=WarmStorageConfig)
    cold: ColdStorageConfig = Field(default_factory=ColdStorageConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)
    eventbridge: EventBridgeConfig = Field(default_factory=EventBridgeConfig)
    spans_substrate: SpansSubstrateConfig = Field(default_factory=SpansSubstrateConfig)
    otel: OTelConfig = Field(
        default_factory=OTelConfig,
        description=(
            "OTLP receiver tooling: the heartbeat watcher's producer roster "
            "and the legacy trace-ingester poller gate. Declared here because "
            "get_config drops any key absent from AkoshaConfig.model_fields, "
            "silently."
        ),
    )
    rerank: RerankConfig = Field(
        default_factory=RerankConfig,
        description=(
            "Rerank leg of the retrieval pipeline (fleet standardisation "
            "§3.4). Configured separately from the index space so the ranker "
            "can change without re-embedding the corpus; the stage is a "
            "pass-through while the populator is deferred."
        ),
    )
    resource_validator: ResourceValidatorConfig = Field(
        default_factory=ResourceValidatorConfig,
        description=(
            "Resource-attribute validator settings (§13.2). Lives here rather "
            "than under otel.receiver because it configures the receiver's "
            "ingest path, not the receiver's listener."
        ),
    )
    websocket_invocations_subscriber: WebSocketInvocationsSubscriberConfig = Field(
        default_factory=WebSocketInvocationsSubscriberConfig,
        description=(
            "Websocket-invocations subscriber gate. Declared here because "
            "get_config drops any key absent from AkoshaConfig.model_fields, "
            "silently — which is how the operator's XDG overlay "
            "(~/.config/akosha/local.yaml) went unread."
        ),
    )
    bodai_tool_invocation_subscriber: BodaiToolInvocationSubscriberConfig = Field(
        default_factory=BodaiToolInvocationSubscriberConfig,
        description=(
            "Redis-Streams (bodai:events) subscriber gate — the ONLY producer "
            "of the conversations table in the MCP process. Same declaration "
            "rationale as websocket_invocations_subscriber."
        ),
    )

    # API
    api_port: int = Field(
        default_factory=lambda: int(os.getenv("AKOSHA_API_PORT", str(DEFAULT_MCP_PORT)))
    )
    mcp_port: int = Field(
        default_factory=lambda: int(os.getenv("AKOSHA_MCP_PORT", str(DEFAULT_MCP_PORT)))
    )
    debug: bool = False
    log_level: str = Field(default_factory=lambda: os.getenv("AKOSHA_LOG_LEVEL", "INFO"))

    # Processing
    ingestion_workers: int = Field(
        default_factory=lambda: int(os.getenv("AKOSHA_INGESTION_WORKERS", "3"))
    )
    max_concurrent_ingests: int = 100
    shard_count: int = 256

    # Monitoring
    metrics_enabled: bool = True
    prometheus_port: int = Field(
        default_factory=lambda: int(os.getenv("AKOSHA_PROMETHEUS_PORT", "9090"))
    )

    # Environment
    environment: str = Field(default_factory=lambda: os.getenv("AKOSHA_ENVIRONMENT", "development"))

    # ---- Plan 2 Phase E2 substrate fields --------------------------
    # Atomic per-file adoption (Phase E2 §6.6). These fields read from
    # ``OneiricSettings.substrate`` rather than local ``AKOSHA_*`` env vars.
    # Defaults via ``default_factory`` so the read happens at instance
    # creation time (avoids module-load snapshot drift).
    #
    # Auth short-circuit preserved per ``feedback-bodai-localhost-no-auth.md``:
    # ``auth__enabled=False`` keeps the gate off; ``auth__loopback_trusted=True``
    # permits loopback unauthenticated requests.
    auth_enabled: bool = Field(
        default_factory=lambda: _substrate_field("auth__enabled"),
        description=(
            "Master auth gate (from substrate). When False, all auth "
            "gates short-circuit. Override via "
            "ONEIRIC__SUBSTRATE__AUTH__ENABLED."
        ),
    )
    auth_loopback_trusted: bool = Field(
        default_factory=lambda: _substrate_field("auth__loopback_trusted"),
        description=(
            "Permit loopback unauthenticated when True (from substrate). "
            "Override via ONEIRIC__SUBSTRATE__AUTH__LOOPBACK_TRUSTED."
        ),
    )
    pool_workers_per_instance: int = Field(
        default_factory=lambda: _substrate_field("pool__workers_per_instance"),
        description=(
            "Worker count per substrate-touching instance (from substrate). "
            "Override via ONEIRIC__SUBSTRATE__POOL__WORKERS_PER_INSTANCE."
        ),
    )

    model_config = {"arbitrary_types_allowed": True}


def load_config_from_file(config_path: str) -> dict[str, Any]:
    """Load configuration from YAML file.

    Args:
        config_path: Path to YAML configuration file

    Returns:
        Configuration dictionary
    """
    import yaml

    path = Path(config_path).expanduser()
    if not path.exists():
        logger.warning(f"Config file not found: {config_path}")
        return {}

    try:
        with path.open() as f:
            config: dict[str, Any] = yaml.safe_load(f) or {}
        logger.info(f"Loaded configuration from {config_path}")
        return config
    except (OSError, yaml.YAMLError, UnicodeDecodeError) as e:
        logger.error(f"Failed to load config from {config_path}: {e}")
        return {}


def validate_storage_config(config: AkoshaConfig) -> dict[str, bool]:
    """Validate that storage paths are accessible.

    Args:
        config: Akosha configuration instance

    Returns:
        Dictionary mapping storage tier to validity status
    """
    results: dict[str, bool] = {}

    # Validate warm path. ``config.warm.path`` is typed as ``Path | None``; the
    # walrus + ``is None`` check narrows the type for the rest of the branch.
    if (warm_path := config.warm.path) is None or not warm_path.exists():
        # Either path is missing or doesn't exist on disk — try to create it.
        if warm_path is not None:
            try:
                warm_path.mkdir(parents=True, exist_ok=True)
                results["warm"] = True
                logger.info(f"Created warm storage directory: {warm_path}")
            except OSError as e:
                results["warm"] = False
                logger.error(f"Cannot create warm storage directory {warm_path}: {e}")
        else:
            results["warm"] = False
            logger.error("Warm storage path is not configured")
    else:
        results["warm"] = True

    # Validate WAL path (if enabled)
    if config.hot.write_ahead_log:
        wal_path = config.hot.wal_path
        if wal_path is None or not wal_path.exists():
            if wal_path is not None:
                try:
                    wal_path.mkdir(parents=True, exist_ok=True)
                    results["wal"] = True
                    logger.info(f"Created WAL directory: {wal_path}")
                except OSError as e:
                    results["wal"] = False
                    logger.error(f"Cannot create WAL directory {wal_path}: {e}")
            else:
                results["wal"] = False
                logger.error("WAL path is not configured")
        else:
            results["wal"] = True

    # Cold storage is external, just validate config
    results["cold"] = bool(config.cold.bucket)

    # Hot store is in-memory, always valid
    results["hot"] = True

    return results


def get_config(config_path: str | None = None) -> AkoshaConfig:
    """Get configuration instance.

    Migrated from MCPBaseSettings.load() to oneiric.core.config.load_settings().
    Reads ``settings/akosha.yaml`` via oneiric's layered-config machinery
    and constructs an ``AkoshaConfig`` from the relevant fields.

    Args:
        config_path: Optional path to YAML config file (for backward
            compatibility). When provided, this file's contents override
            the oneiric-loaded defaults with the highest priority
            (after env vars).

    Returns:
        AkoshaConfig instance
    """
    from oneiric.core.config import load_settings as _oneiric_load

    # Read the explicit file ourselves so unknown-to-OneiricSettings
    # fields (like ``mode``) survive the round-trip. oneiric's
    # ``load_settings`` validates through OneiricSettings, which
    # silently drops any field it doesn't declare (Pydantic v2 default
    # with no ``extra="allow"``). For Akosha-specific fields like
    # ``mode``, that drop means explicit overrides are silently lost.
    explicit_data: dict[str, Any] = {}
    if config_path:
        file = Path(config_path)
        if file.exists():
            import yaml

            explicit_data = yaml.safe_load(file.read_text()) or {}

    # Anchor at the package install location so the lookup is
    # CWD-independent. oneiric's load_settings accepts ``project_root=``
    # to anchor Layer 6-7 (``settings/{project_name}.yaml`` and
    # ``settings/local.yaml``) at the package directory, while still
    # honoring Layer 1-5 (explicit path, env vars, XDG). Do NOT use
    # ``path=`` here — that short-circuits the explicit-config layer
    # and disables XDG lookup at ``~/.config/{project_name}/*.yaml``.
    project_root = Path(__file__).resolve().parent.parent
    settings_obj = _oneiric_load(
        project_name="akosha",
        project_root=project_root,
    )

    # Strip values that don't match an AkoshaConfig field. ``OneiricSettings``
    # includes inherited fields (``http_port``, ``cache_dir``, etc.) from
    # ``OneiricMCPConfig`` that AkoshaConfig also inherits -- but
    # OneiricSettings may populate them with ``None`` (Pydantic v2 default
    # for required fields). Filter to (a) AkoshaConfig fields and
    # (b) non-None values so we don't trip the type validator.
    merged: dict[str, Any] = {
        **settings_obj.model_dump(),
        **explicit_data,
    }
    relevant_data = {
        k: v for k, v in merged.items() if k in AkoshaConfig.model_fields and v is not None
    }

    # Plan 2 Phase E2: strip substrate-mapped fields from the loaded
    # data so the per-class ``default_factory`` lambdas (which read from
    # ``OneiricSettings.substrate``) take effect. Without this strip,
    # YAML-loaded values (e.g. ``warm.pg_url: ""`` from settings/akosha.yaml)
    # would override substrate env-var overrides. See the field
    # definitions above for the canonical substrate-mapping list.
    relevant_data = _strip_substrate_mapped(relevant_data)
    return AkoshaConfig(**relevant_data)


# ---------------------------------------------------------------------------
# Lazy singleton
# ---------------------------------------------------------------------------
# ``config`` used to be built at module scope (``config = get_config()``).
# That made EVERY import under ``akosha.`` pay for the full oneiric
# settings chain -- the settings-source-chain load for the akosha project,
# plus oneiric's own, thirteen times over -- before any caller had asked
# for a configuration value.
#
# PEP 562 module ``__getattr__`` resolves ``config`` on first access
# instead. ``from akosha.config import config`` still works: the import
# machinery falls back to ``getattr`` on the module, which is exactly the
# hook below.

_config_singleton: AkoshaConfig | None = None


def get_config_singleton() -> AkoshaConfig:
    """Return the process-wide config, building it on first use.

    The returned object is stable across calls. The old module-scope
    assignment built the config exactly once; an accessor that rebuilt
    on every read would silently change that, and config values would
    drift between reads.
    """
    global _config_singleton
    if _config_singleton is None:
        _config_singleton = get_config()
    return _config_singleton


if TYPE_CHECKING:
    # Declared for type checkers only. At runtime the name is served by
    # ``__getattr__`` below, which keeps the import side-effect-free.
    config: AkoshaConfig


def __getattr__(name: str) -> Any:
    """Serve ``config`` lazily (PEP 562).

    Any other name raises ``AttributeError`` -- the hook must not turn a
    typo into a silent ``None``.
    """
    if name == "config":
        return get_config_singleton()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
