"""Pytest configuration and fixtures for Akosha tests."""

import os
import sys

# Fix import path for akosha modules
_akosha_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _akosha_root not in sys.path:
    sys.path.insert(0, _akosha_root)

import pytest


@pytest.fixture(scope="session", autouse=True)
def setup_telemetry():
    """Setup OpenTelemetry for all tests.

    This fixture automatically sets up telemetry once per test session
    and uses pytest-asyncio's event loop.

    The session scope means this runs once for all tests, which is
    more efficient and avoids event loop conflicts.
    """
    try:
        from akosha.observability.tracing import setup_telemetry as setup_otel

        setup_otel(
            service_name="akosha-test",
            enable_console_export=False,
            otlp_endpoint=None,
        )
    except ImportError:
        pass

    yield


@pytest.fixture(autouse=True)
def _otel_asyncio_wrapper_disabled():
    """Keep OpenTelemetry's asyncio coroutine wrapper out of the test session.

    ``setup_telemetry`` installs ``AsyncioInstrumentor``, which replaces
    ``asyncio.create_task`` / ``asyncio.ensure_future`` with a wrapper that
    awaits the submitted coroutine inside a span.  A task that is cancelled
    *before its first step* never reaches that ``await``: the wrapper is
    cancelled at its own first line, so the inner coroutine is dropped
    un-awaited and CPython emits
    ``RuntimeWarning: coroutine ... was never awaited`` when it is collected.

    Several tests start a background worker and stop it again before the
    worker ever ran -- that is exactly the leaking shape -- so the warning
    fired dozens of times across the suite for code that was never broken.

    Removing the wrapper keeps each task's behaviour identical (a task
    cancelled before its first step still never runs its body) and takes
    the warning class out at its source instead of suppressing it test by
    test.  ``AsyncioInstrumentor`` is a singleton, so this also undoes any
    re-instrumentation triggered by a test that calls ``setup_telemetry``
    itself.

    # req: REQ-GREENBASE-003
    """
    from opentelemetry.instrumentation.asyncio import AsyncioInstrumentor

    instrumentor = AsyncioInstrumentor()
    if instrumentor.is_instrumented_by_opentelemetry:
        instrumentor.uninstrument()
    yield
