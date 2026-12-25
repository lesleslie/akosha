"""Akosha main entry point."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from typing import TYPE_CHECKING, Any

from akosha.storage import create_hot_store, create_warm_store, effective_warm_backend
from akosha.storage.hot_store import HotStore
from akosha.storage.warm_store import WarmStore

if TYPE_CHECKING:
    from akosha.storage.pgvector_hot_store import (
        PgvectorHotStore,  # noqa: F401  # legacy import surface
    )
    from akosha.storage.pgvector_warm_store import PgvectorWarmStore

logger = logging.getLogger(__name__)

#: Prefix of the actionable ``RuntimeError`` raised by ``WarmStore.initialize()``
#: when an existing non-empty warm database has an embedding-width mismatch.
_WARM_SCHEMA_MISMATCH_PREFIX = "WarmStore: schema mismatch at"


def _is_warm_schema_mismatch(exc: BaseException) -> bool:
    """Return True when ``exc`` is WarmStore's non-empty schema-width mismatch.

    ``WarmStore.initialize()`` raises this RuntimeError when the on-disk
    ``conversations`` table has rows at a different embedding width than the
    configured schema. That is a configuration/rollback signal, not an
    optional warm-tier outage: callers must not downgrade it to a warning.
    """
    return isinstance(exc, RuntimeError) and _WARM_SCHEMA_MISMATCH_PREFIX in str(exc)


def _safe_exc_message(exc: BaseException, *dsns: str | None) -> str:
    """Render an exception for logging with any DSNs redacted.

    asyncpg, pydantic, and PgvectorAdapter all include the original
    connection string in their exception messages. Persisting those to
    log aggregators leaks credentials. This helper replaces every DSN
    passed in with ``"***"`` before returning the rendered message —
    callers should pass every DSN they hold (warm pg_url, env-derived
    pg_url, etc.).
    """
    msg = str(exc) or repr(exc)
    for dsn in dsns:
        if dsn:
            msg = msg.replace(dsn, "***")
    return msg


#: Default drain period in seconds when stopping the application.
#: Production callers may tune via ``AKOSHA_STOP_DRAIN_TIMEOUT`` so unit
#: tests can short-circuit the 30s wait-for-shutdown-event drain.
DEFAULT_STOP_DRAIN_TIMEOUT: float = 30.0

#: Drain period used when the process is running under pytest and no
#: explicit override is set. Must exceed both the test fixture sleeps
#: that probe ``stop()``'s waiting state (``0.1s``) and the wait_for
#: timeout the timeout test asserts on (``1.0s``), so 1.5s is the
#: smallest safe value that keeps those tests green while keeping the
#: fallback-drain tests under 2s wall time each.
PYTEST_STOP_DRAIN_TIMEOUT: float = 1.5


def _running_under_pytest() -> bool:
    """Return True when the current process was started by pytest.

    Used to short-circuit the 30s ``stop()`` drain window so test fixtures
    that construct ``AkoshaApplication()`` without setting the shutdown
    event don't block for half a minute on each call. Production callers
    are unaffected because ``pytest`` is only in ``sys.modules`` when the
    test runner imported it.
    """
    return "pytest" in sys.modules


def _resolve_stop_drain_timeout() -> float:
    """Resolve the drain timeout honoring ``AKOSHA_STOP_DRAIN_TIMEOUT``.

    The env var lets test suites (and operators tuning drain behavior) skip
    or shorten the 30s drain window without editing the source. Invalid
    values fall back to the default. When pytest is the active interpreter,
    the drain defaults to :data:`PYTEST_STOP_DRAIN_TIMEOUT` to keep unit
    suites bounded while still letting the wait/timeout tests exercise the
    drain path.
    """
    raw = os.getenv("AKOSHA_STOP_DRAIN_TIMEOUT", "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            logger.warning(
                "Invalid AKOSHA_STOP_DRAIN_TIMEOUT=%r; using default %.1fs",
                raw,
                DEFAULT_STOP_DRAIN_TIMEOUT,
            )
            return DEFAULT_STOP_DRAIN_TIMEOUT
        if value < 0:
            logger.warning(
                "Negative AKOSHA_STOP_DRAIN_TIMEOUT=%r; using default %.1fs",
                raw,
                DEFAULT_STOP_DRAIN_TIMEOUT,
            )
            return DEFAULT_STOP_DRAIN_TIMEOUT
        return value

    # No explicit override. Default to a short drain under pytest so a
    # unit test that calls ``stop()`` without setting the shutdown event
    # doesn't block the suite for 30s. Production callers keep the
    # historical 30s drain period unless they opt out via the env var.
    if _running_under_pytest():
        return PYTEST_STOP_DRAIN_TIMEOUT
    return DEFAULT_STOP_DRAIN_TIMEOUT


class AkoshaApplication:
    """Akosha application with lifecycle management.

    Supports operational modes for different deployment scenarios:
    - Lite mode: Zero external dependencies
    - Standard mode: Full production configuration

    Attributes:
        mode: Operational mode (lite or standard)
        mode_instance: Mode instance with configuration
        shutdown_event: Event for graceful shutdown
        ingestion_workers: List of active ingestion workers
        stop_drain_timeout: Seconds to wait for in-flight work on stop().
    """

    def __init__(
        self,
        mode: str = "lite",
        stop_drain_timeout: float | None = None,
    ) -> None:
        """Initialize application with specified mode.

        Args:
            mode: Operational mode (lite or standard)
            stop_drain_timeout: Seconds ``stop()`` waits for the shutdown
                event before forcing worker termination. ``None`` resolves
                from the ``AKOSHA_STOP_DRAIN_TIMEOUT`` env var (or the
                default — 30s in production, 1.5s under pytest). Tests that
                need a specific value should pass it explicitly.
        """
        self.mode = mode
        self.shutdown_event = asyncio.Event()
        self.ingestion_workers: list[Any] = []
        self.stop_drain_timeout = (
            stop_drain_timeout if stop_drain_timeout is not None else _resolve_stop_drain_timeout()
        )
        # HotStore for in-memory websocket invocation search (Phase 2 Item B).
        # Populated by ``start()``; closed by ``stop()``. None when init fails
        # or when the feature is disabled in settings (graceful no-op).
        # Type is the full union returned by ``create_hot_store`` —
        # ``HotStore | None`` — pgvector was removed from the hot tier
        # 2026-09-27 (the in-memory DuckDB store is the only hot backend).
        self.hot_store: HotStore | None = None
        # WarmStore for aged-vector queries. Populated by ``start()``;
        # closed by ``stop()``. None when init fails or the feature is
        # disabled in settings. Type is the union of DuckDB ``WarmStore``
        # and ``PgvectorWarmStore`` (added 2026-09-27 for warm-tier pgvector).
        self.warm_store: WarmStore | PgvectorWarmStore | None = None
        # WebSocket invocations subscriber (push-mode BodaiToolInvocationSubscriber
        # -> HotStore). Wired in Sub-plan B; the attribute lives here so the
        # start/stop lifecycle is consistent.
        self.websocket_invocations_subscriber: Any = None

        # Initialize mode
        from akosha.modes import get_mode

        self.mode_instance = get_mode(mode, config={})
        logger.info(f"Initialized {mode} mode: {self.mode_instance.mode_config.description}")

    async def start(self) -> None:
        """Start Akosha services."""
        logger.info("Starting Akosha application")

        # Initialize mode-specific components
        await self._initialize_mode_components()

        # Wire EventBridge publisher (opt-in via cfg.eventbridge.enabled).
        # Production callers pass a live Oneiric EventBridge via the
        # ``bridge_resolver`` slot on the mode instance (or via
        # ``wire_eventbridge_publisher`` directly); when neither is
        # provided the resolver clears any existing publisher and the
        # ``publish_*`` functions become no-ops.
        self._wire_eventbridge_publisher()

        # Hot store for websocket invocation search (Phase 2 Item B).
        # ``create_hot_store`` returns HotStore (DuckDB in-memory by default;
        # ``duckdb-ssd`` is the other valid value). The pgvector backend
        # was removed from the hot tier 2026-09-27 — pgvector is now a
        # warm-tier-only backend via ``create_warm_store(backend="pgvector")``.
        # Graceful no-op when init fails or when the feature is disabled in
        # settings — akosha_search_all_systems will fall back to an informational
        # "no rows indexed yet" response.
        #
        # HotStore schema dim is baked into CREATE TABLE at __init__ time,
        # so the embedding backend must initialise first; otherwise the
        # schema is fixed at the mock-default 384 and any non-mock
        # backend silently fails on insert. The oneiric shim's
        # ``initialize()`` is idempotent — calling it twice is a no-op.
        from akosha.processing.embedding_dim import resolve_embedding_dim
        from akosha.processing.embeddings import get_embedding_service

        try:
            await get_embedding_service().initialize()
        except Exception as exc:  # noqa: BLE001, RUF100 - background_task: embedding init failure falls back to the default dimension
            logger.warning(
                "Embedding service init failed (%s); HotStore will fall back to default dim",
                exc,
            )

        try:
            resolved_dim = resolve_embedding_dim(get_embedding_service())
        except Exception as exc:  # noqa: BLE001, RUF100 - background_task: embedding dimension resolution failure falls back to the fleet contract
            logger.warning(
                "Embedding dimension resolution failed (%s); falling back to the fleet contract",
                exc,
            )
            resolved_dim = resolve_embedding_dim()

        try:
            hot_cfg = self._read_hot_store_config()
            hot_store: HotStore | None = create_hot_store(
                backend=hot_cfg["backend"],
                database_path=hot_cfg["database_path"],
                embedding_dim=resolved_dim,
            )
            if hot_store is not None:
                await hot_store.initialize()
            self.hot_store = hot_store
            logger.info(
                "HotStore initialized for in-memory websocket invocation search "
                "(%s, dim=%d, backend=%s)",
                type(hot_store).__name__,
                resolved_dim,
                hot_cfg["backend"],
            )
        except Exception as exc:  # noqa: BLE001, RUF100 - background_task: HotStore init failure degrades search to fallback
            # NOTE (2026-09-27 security review): asyncpg exceptions may
            # embed the connection DSN in str(exc) — redact before logging.
            logger.warning(
                "HotStore init failed (%s); akosha_search_all_systems will fall back",
                _safe_exc_message(exc, hot_cfg.get("pg_url")),
            )
            self.hot_store = None

        # Warm store for aged-vector queries. ``create_warm_store`` returns
        # ``WarmStore`` (DuckDB on-disk) by default, or ``PgvectorWarmStore``
        # when warm.backend="pgvector". pgvector is the new warm-tier
        # backend (one collection per ShardRouter shard); see
        # ``akosha/storage/pgvector_warm_store.py``.
        warm_cfg: dict[str, Any] = {"backend": "duckdb-ssd", "pg_url": "", "db_path": None}
        try:
            warm_cfg = self._read_warm_store_config()
            warm_store: WarmStore | PgvectorWarmStore | None = create_warm_store(
                backend=warm_cfg["backend"],
                pg_url=warm_cfg["pg_url"],
                database_path=warm_cfg["db_path"],
                embedding_dimension=resolved_dim,
            )
            if warm_store is not None:
                await warm_store.initialize()
            self.warm_store = warm_store
            # Log the EFFECTIVE backend (the selector that is actually
            # running), not only the requested one: ``create_warm_store``
            # fail-softs to DuckDB when pgvector is requested without a
            # DSN, so the requested backend can differ from what is
            # running. The class name goes in its own field: a field
            # named ``backend`` that holds a class name cannot be
            # grepped against the configured selector.
            logger.info(
                "WarmStore initialized (backend=%s, backend_class=%s, requested=%s, dim=%d)",
                effective_warm_backend(warm_store),
                type(warm_store).__name__ if warm_store else "disabled",
                warm_cfg["backend"],
                resolved_dim,
            )
        except Exception as exc:
            # NOTE (2026-09-27 security review): asyncpg / PgvectorAdapter
            # exceptions may embed the connection DSN in str(exc) —
            # redact before logging.
            message = _safe_exc_message(exc, warm_cfg.get("pg_url"))
            self.warm_store = None
            if _is_warm_schema_mismatch(exc):
                # A non-empty warm schema at the wrong width is a rollback
                # signal, not an optional-tier outage: surface it loudly so
                # startup fails rather than silently disabling warm aging.
                logger.error("WarmStore schema mismatch: %s", message)
                raise
            logger.warning("WarmStore init failed (%s)", message)

        # WebSocket invocations subscriber (BodaiToolInvocationSubscriber ->
        # HotStore via Redis Streams push).
        #
        # The construction goes through the SHARED helper
        # (``akosha.ingestion.subscriber_wiring``) so this entry point and
        # the MCP server's lifespan cannot drift apart — the drift is what
        # left the MCP process (the only Akosha process that actually runs)
        # with no producer for the ``conversations`` table at all.
        try:
            from akosha.config import get_config
            from akosha.ingestion.subscriber_wiring import (
                build_event_subscribers,
                start_event_subscriber,
            )

            _cfg = get_config()
            self.websocket_invocations_subscriber = build_event_subscribers(
                self.hot_store,
                websocket_cfg=_cfg.websocket_invocations_subscriber,
                bodai_cfg=_cfg.bodai_tool_invocation_subscriber,
            )
            await start_event_subscriber(self.websocket_invocations_subscriber)
        except Exception as exc:  # noqa: BLE001, RUF100 - background_task: subscriber init failure disables the subscriber
            logger.warning("WebSocketInvocationsSubscriber init failed: %s", exc)
            self.websocket_invocations_subscriber = None

        # Setup signal handlers
        logger.info("Setting up signal handlers for graceful shutdown")
        signal.signal(signal.SIGTERM, self._handle_shutdown)
        signal.signal(signal.SIGINT, self._handle_shutdown)

        # Log startup
        logger.info("✅ Akosha application started successfully")
        logger.info(f"   Mode: {self.mode}")
        logger.info(
            f"   Redis: {'enabled' if self.mode_instance.mode_config.redis_enabled else 'disabled'}"
        )
        logger.info(
            f"   Cold storage: {'enabled' if self.mode_instance.mode_config.cold_storage_enabled else 'disabled'}"
        )

        # Keep the application running until shutdown
        try:
            await self.shutdown_event.wait()
        except asyncio.CancelledError:
            logger.info("Application cancelled")

    async def _initialize_mode_components(self) -> None:
        """Initialize mode-specific components."""
        logger.info(f"Initializing {self.mode} mode components...")

        # Initialize cache
        cache = await self.mode_instance.initialize_cache()
        if cache:
            logger.info("✓ Cache layer initialized")
        else:
            logger.info("✓ Using in-memory cache")

        # Initialize optional cold storage for derived data/export paths
        cold_storage = await self.mode_instance.initialize_cold_storage()
        if cold_storage:
            logger.info("✓ Cold storage initialized")
        else:
            logger.info("✓ Cold storage disabled or unavailable")

    def _handle_shutdown(self, signum: int, _frame: Any = None) -> None:
        """Handle shutdown signal.

        Args:
            signum: Signal number (SIGINT or SIGTERM)
            _frame: Current stack frame (unused)
        """
        signal_name = "SIGINT" if signum == signal.SIGINT else "SIGTERM"
        logger.info(f"Received {signal_name} signal, initiating graceful shutdown")
        self.shutdown_event.set()

    @staticmethod
    def _read_subscriber_config() -> dict[str, Any]:
        """Read the ``websocket_invocations_subscriber`` block from settings.

        Reads through :func:`akosha.config.get_config` — the Oneiric
        layered loader — so the operator's XDG overlay
        (``~/.config/akosha/local.yaml``) is honoured.

        This used to parse ``<repo>/settings/akosha.yaml`` directly,
        which BYPASSED the layered loader entirely: the operator's
        ``websocket_invocations_subscriber.enabled: true`` in the XDG
        overlay had no effect at all, and the committed repo default
        (``enabled: false``) was the only value that ever reached the
        runtime.
        """
        from akosha.config import get_config

        try:
            sub = get_config().websocket_invocations_subscriber
        except Exception as exc:  # noqa: BLE001, RUF100 - background_task: subscriber config load failure falls back to disabled
            logger.warning(
                "Could not load websocket_invocations_subscriber config (%s); subscriber disabled",
                exc,
            )
            return {"enabled": False, "poll_interval_seconds": 5.0}
        return {
            "enabled": sub.enabled,
            "poll_interval_seconds": sub.poll_interval_seconds,
        }

    @staticmethod
    def _read_bodai_subscriber_config() -> dict[str, Any]:
        """Read the ``bodai_tool_invocation_subscriber`` block from settings.

        Plan: docs/plans/2026-08-29-push-subscriber.md Phase 3.

        Reads through :func:`akosha.config.get_config` — the Oneiric
        layered loader — so the operator's XDG overlay
        (``~/.config/akosha/local.yaml``) is honoured. Like
        :meth:`_read_subscriber_config`, this used to parse the repo
        YAML directly and therefore ignored the overlay entirely.
        """
        from akosha.config import get_config

        try:
            sub = get_config().bodai_tool_invocation_subscriber
        except Exception as exc:  # noqa: BLE001, RUF100 - background_task: bodai subscriber config load failure falls back to disabled
            logger.warning(
                "Could not load bodai_tool_invocation_subscriber config (%s); subscriber disabled",
                exc,
            )
            return {
                "enabled": False,
                "redis_url": "redis://localhost:6379/0",
                "consumer_group": "akosha-tool-invocation-indexers",
                "xreadgroup_block_ms": 1500,
                "per_event_timeout_seconds": 30.0,
            }
        return {
            "enabled": sub.enabled,
            "redis_url": sub.redis_url,
            "consumer_group": sub.consumer_group,
            "xreadgroup_block_ms": sub.xreadgroup_block_ms,
            "per_event_timeout_seconds": sub.per_event_timeout_seconds,
        }

    @staticmethod
    def _read_hot_store_config() -> dict[str, Any]:
        """Read the ``hot`` block from settings.

        Reads through :func:`akosha.config.get_config` — the Oneiric
        layered loader — so the operator's XDG overlay is honoured, and
        so the ``path`` key is read under the name the config model
        actually declares.

        The previous implementation parsed the repo YAML directly AND
        looked up ``hot.database_path`` — a key that does not exist in
        ``settings/akosha.yaml`` (the block declares ``path``). The
        lookup therefore ALWAYS missed and ALWAYS fell back to
        ``":memory:"``, so the configured DuckDB backend and path never
        reached the runtime.

        Embedding dimension is resolved separately by
        :func:`akosha.processing.embedding_dim.resolve_embedding_dim`
        because it depends on the active embedding service at runtime.

        NOTE (2026-09-27 audit): ``pg_url`` removed from the hot block
        because pgvector migrated to the warm tier. ``hot_store`` (the
        legacy section name) still works as an alias for ``hot`` for
        backward compatibility — see ``_legacy_hot_block``.
        """
        from akosha.config import get_config

        try:
            hot = get_config().hot
        except Exception as exc:  # noqa: BLE001, RUF100 - background_task: hot-store config load failure falls back to in-memory default
            logger.warning(
                "Could not load hot-store config (%s); hot_store defaults to "
                "duckdb-memory in-memory",
                exc,
            )
            return {
                "enabled": True,
                "backend": "duckdb-memory",
                "database_path": ":memory:",
            }
        return {
            "enabled": True,
            "backend": hot.backend,
            "database_path": hot.path,
        }

    @staticmethod
    def _read_warm_store_config() -> dict[str, Any]:
        """Read the ``warm`` block from settings.

        Delegates to :func:`akosha.storage.resolve_warm_store_config` so
        this process and the MCP server's aging service resolve the
        warm-tier backend the SAME way. The old local implementation
        resolved the repo root as ``Path(__file__).resolve().parents[2]``,
        which points one directory ABOVE the repo — so the settings file it
        looked for never existed and every call silently fell back to the
        ``duckdb-ssd`` defaults without a warning.
        """
        from akosha.storage import resolve_warm_store_config

        return resolve_warm_store_config()

    def _wire_eventbridge_publisher(self) -> None:
        """Resolve and inject the EventBridge publisher at app startup.

        Reads ``AksoshaConfig().eventbridge`` and a (lazy) bridge from
        ``self.mode_instance`` if it exposes one. Wraps the result via
        ``wire_eventbridge_publisher`` which enforces the
        ``enabled=True`` AND ``dry_run=False`` AND ``bridge is not None``
        opt-in triple.
        """
        try:
            from akosha.config import AkoshaConfig
            from akosha.observability.eventbridge_resolver import (
                wire_eventbridge_publisher,
            )

            cfg = AkoshaConfig()
            bridge = getattr(self.mode_instance, "eventbridge", None)
            publisher = wire_eventbridge_publisher(cfg, bridge=bridge)
            if publisher is not None:
                logger.info(
                    "EventBridge publisher wired (source=%s)",
                    cfg.eventbridge.endpoint or "default",
                )
            else:
                logger.debug("EventBridge publisher not wired (opt-out or runtime unavailable)")
        except Exception as exc:  # noqa: BLE001, RUF100 - background_task: EventBridge wiring failure continues without publisher
            logger.warning(
                "EventBridge wiring failed (%s); continuing without publisher",
                exc,
            )

    async def stop(self) -> None:
        """Stop Akosha services with drain period."""
        logger.info("Initiating graceful shutdown with drain period")

        # Give workers a configured window to complete in-flight work.
        # Tests typically configure ``stop_drain_timeout=0.0`` (or set
        # ``AKOSHA_STOP_DRAIN_TIMEOUT=0``) to skip the wait entirely.
        drain = self.stop_drain_timeout
        if drain > 0:
            logger.info("Waiting %.1fs for in-flight uploads to complete...", drain)

            try:
                # Wait for shutdown_event with configured timeout
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=drain)
                logger.info("✅ In-flight uploads completed within drain period")
            except TimeoutError:
                logger.warning("⚠️ Drain period timeout, forcing shutdown")
        else:
            logger.info("Drain period disabled; proceeding to worker shutdown")

        # Stop each worker
        logger.info("Stopping ingestion workers")
        for worker in self.ingestion_workers:
            if hasattr(worker, "stop"):
                logger.info(f"Stopping worker: {worker}")
                await worker.stop()
            else:
                logger.warning(f"Worker missing stop method: {worker}")

        # Stop WebSocket invocations subscriber (Sub-plan B). Mirror of the
        # init path: graceful no-op when the attribute is unset.
        if self.websocket_invocations_subscriber is not None:
            try:
                await self.websocket_invocations_subscriber.stop()
            except Exception as exc:  # noqa: BLE001, RUF100 - background_task: subscriber stop failure during shutdown is logged
                logger.warning("WebSocketInvocationsSubscriber stop failed: %s", exc)
            self.websocket_invocations_subscriber = None

        # Close HotStore (mirror of test_storage() pattern, lines 271-272).
        if self.hot_store is not None:
            try:
                await self.hot_store.close()
                logger.info("HotStore closed")
            except Exception as exc:  # noqa: BLE001, RUF100 - background_task: HotStore close failure during shutdown is logged
                logger.warning("HotStore close failed: %s", exc)
            self.hot_store = None

        # Close WarmStore (added 2026-09-27 with pgvector warm-tier migration).
        if self.warm_store is not None:
            try:
                await self.warm_store.close()
                logger.info("WarmStore closed")
            except Exception as exc:  # noqa: BLE001, RUF100 - background_task: WarmStore close failure during shutdown is logged
                # NOTE (2026-09-27 security review): redact DSN from
                # the rendered exception before persisting to log sinks.
                logger.warning(
                    "WarmStore close failed: %s",
                    _safe_exc_message(exc, getattr(self.warm_store, "_pg_url", None)),
                )
            self.warm_store = None

        logger.info("✅ Akosha application shutdown complete")


async def test_storage() -> None:
    """Test storage layer initialization."""
    logger.info("Testing Akosha storage layer")

    # Initialize hot store
    hot_store = HotStore(database_path=":memory:")
    await hot_store.initialize()

    # Initialize warm store
    from pathlib import Path

    warm_path = Path("/tmp/akosha_warm_test.duckdb")
    warm_store = WarmStore(database_path=warm_path)
    await warm_store.initialize()

    logger.info("✅ Storage layer initialized successfully")

    # Cleanup
    await hot_store.close()
    await warm_store.close()

    # Cleanup test file
    if warm_path.exists():
        warm_path.unlink()

    logger.info("✅ Storage layer test complete")


if __name__ == "__main__":
    from oneiric.core.logging import LoggingConfig, configure_logging

    configure_logging(
        LoggingConfig(
            level="INFO",
            emit_json=False,
        )
    )
    asyncio.run(test_storage())
