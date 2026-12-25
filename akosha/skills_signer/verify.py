"""Signature verification for skill/agent installers.

Thin re-export of :mod:`mcp_common.skills_signer.verify` so existing
``akosha.skills_signer.verify`` imports keep working.
"""

from __future__ import annotations

from mcp_common.skills_signer.verify import logger as logger  # kept for import parity
from mcp_common.skills_signer.verify import verify_signature

__all__ = [
    "verify_signature",
]
