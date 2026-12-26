"""``/health`` reports the index space and ranker leg separately (§3.4).

Exercises the lifespan's default health probe through the canonical
lifespan doubles from ``test_mcp_server_lifespan`` so the wire shape is
pinned, not just the payload helper.
"""

from __future__ import annotations

import pytest

from akosha.mcp.server import clear_shared_services, create_app, get_health_probe
from akosha.processing.embedding_dim import (
    FLEET_EMBEDDING_DIM,
    FLEET_EMBEDDING_MODEL,
    FLEET_EMBEDDING_SPACE,
)
from tests.unit.test_mcp_server_lifespan import (  # noqa: F401
    fastmcp_factory,
    patched_lifespan,
)

_LIFESPAN_FIXTURES = ("fastmcp_factory", "patched_lifespan")


@pytest.fixture(autouse=True)
def _reset_shared_services():
    clear_shared_services()
    yield
    clear_shared_services()


@pytest.mark.asyncio
async def test_default_health_probe_reports_index_and_ranker_spaces(
    request: pytest.FixtureRequest,
) -> None:
    for name in _LIFESPAN_FIXTURES:
        request.getfixturevalue(name)

    app = create_app()
    async with app._mcp_server.lifespan(app):
        probe = get_health_probe()
        assert probe is not None
        checks = await probe()

    retrieval = checks["retrieval"]
    assert retrieval["ok"] is True

    index_space = retrieval["index_space"]
    assert index_space["model"] == FLEET_EMBEDDING_MODEL
    assert index_space["dim"] == FLEET_EMBEDDING_DIM
    assert index_space["space_id"] == FLEET_EMBEDDING_SPACE

    rerank = retrieval["rerank"]
    assert rerank["model"] == FLEET_EMBEDDING_MODEL
    assert rerank["dimensions"] == FLEET_EMBEDDING_DIM
    assert rerank["space_id"] == f"rerank:{FLEET_EMBEDDING_MODEL}:{FLEET_EMBEDDING_DIM}"
    assert rerank["space_id"] != index_space["space_id"]
    assert rerank["applied"] is False
    assert rerank["pass_through"] is True
