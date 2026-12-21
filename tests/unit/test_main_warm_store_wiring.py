"""Warm-store wiring in ``AkoshaApplication.start()``.

Pins the Batch 8 follow-ups:

* the resolved live embedding width is threaded into ``create_warm_store`` so
  the warm schema matches the fleet space rather than resolving independently;
* a non-empty warm schema width mismatch surfaced by ``WarmStore.initialize()``
  fails startup loudly instead of being downgraded to a warning;
* genuinely optional warm-store failures still degrade to ``warm_store=None``.
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

import akosha.main as main_module
from akosha.main import AkoshaApplication


def _make_mode() -> MagicMock:
    """Return a mode instance compatible with ``AkoshaApplication.__init__``."""
    mode = MagicMock()
    mode.mode_config.description = "lite mode"
    mode.mode_config.redis_enabled = False
    mode.mode_config.cold_storage_enabled = False
    mode.initialize_cache = AsyncMock(return_value=None)
    mode.initialize_cold_storage = AsyncMock(return_value=None)
    return mode


def _fake_embedding_service(dim: int) -> MagicMock:
    """Embedding service double whose live dimension resolves to ``dim``."""
    service = MagicMock()
    service.initialize = AsyncMock()
    service.is_available.return_value = True
    service.dimension.return_value = dim
    service.backend_name.return_value = "unit-test"
    return service


def _prepare_app(monkeypatch: pytest.MonkeyPatch) -> AkoshaApplication:
    """Build an app with the non-warm startup side effects stubbed out."""
    hot_store = MagicMock()
    hot_store.initialize = AsyncMock()
    hot_store.close = AsyncMock()
    monkeypatch.setattr(main_module, "create_hot_store", MagicMock(return_value=hot_store))
    monkeypatch.setattr(
        "akosha.main.AkoshaApplication._read_hot_store_config",
        lambda _self: {
            "enabled": True,
            "backend": "duckdb-memory",
            "database_path": ":memory:",
        },
    )
    monkeypatch.setattr(
        "akosha.main.AkoshaApplication._read_warm_store_config",
        lambda _self: {"backend": "duckdb-ssd", "pg_url": "", "db_path": None},
    )
    monkeypatch.setattr("akosha.modes.get_mode", MagicMock(return_value=_make_mode()))
    monkeypatch.setattr(main_module.signal, "signal", lambda *_args: None)

    app = AkoshaApplication(mode="lite", stop_drain_timeout=0.0)
    app._wire_eventbridge_publisher = MagicMock()
    app.shutdown_event.wait = AsyncMock(return_value=None)
    return app


def _fake_warm_store(initialize: AsyncMock | None = None) -> MagicMock:
    store = MagicMock()
    store.initialize = initialize or AsyncMock()
    store.close = AsyncMock()
    return store


@pytest.mark.asyncio
async def test_start_threads_live_embedding_dim_into_create_warm_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``start()`` passes the live resolved width to ``create_warm_store``."""
    service = _fake_embedding_service(768)
    monkeypatch.setattr("akosha.processing.embeddings.get_embedding_service", lambda: service)
    warm_store = _fake_warm_store()
    create_warm_store = MagicMock(return_value=warm_store)
    monkeypatch.setattr(main_module, "create_warm_store", create_warm_store)
    app = _prepare_app(monkeypatch)

    await app.start()

    kwargs = create_warm_store.call_args.kwargs
    assert kwargs["backend"] == "duckdb-ssd"
    assert kwargs["embedding_dimension"] == 768
    warm_store.initialize.assert_awaited_once()
    assert app.warm_store is warm_store


@pytest.mark.asyncio
async def test_start_surfaces_warm_schema_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A non-empty warm schema width mismatch fails startup instead of warning."""
    service = _fake_embedding_service(1024)
    monkeypatch.setattr("akosha.processing.embeddings.get_embedding_service", lambda: service)
    mismatch = RuntimeError(
        "WarmStore: schema mismatch at /tmp/warm.db: conversations.embedding is "
        "BIGINT[384] (width 384), expected width 1024. The table holds 1 rows "
        "and was left untouched."
    )
    warm_store = _fake_warm_store(AsyncMock(side_effect=mismatch))
    monkeypatch.setattr(main_module, "create_warm_store", MagicMock(return_value=warm_store))
    app = _prepare_app(monkeypatch)

    with (
        caplog.at_level(logging.ERROR, logger="akosha.main"),
        pytest.raises(RuntimeError, match="schema mismatch"),
    ):
        await app.start()

    assert app.warm_store is None
    assert "WarmStore schema mismatch" in caplog.text


@pytest.mark.asyncio
async def test_start_keeps_optional_warm_store_failure_soft(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ordinary warm-store failures still degrade to a warning and no store."""
    service = _fake_embedding_service(1024)
    monkeypatch.setattr("akosha.processing.embeddings.get_embedding_service", lambda: service)
    warm_store = _fake_warm_store(AsyncMock(side_effect=RuntimeError("disk full")))
    monkeypatch.setattr(main_module, "create_warm_store", MagicMock(return_value=warm_store))
    app = _prepare_app(monkeypatch)

    with caplog.at_level(logging.WARNING, logger="akosha.main"):
        await app.start()

    assert app.warm_store is None
    assert "WarmStore init failed" in caplog.text
    assert "WarmStore schema mismatch" not in caplog.text
