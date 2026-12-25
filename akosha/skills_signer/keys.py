"""ed25519 keypair generation and serialization.

Thin re-export of :mod:`mcp_common.skills_signer.keys` so existing
``akosha.skills_signer.keys`` imports keep working.
"""

from __future__ import annotations

from mcp_common.skills_signer.keys import (
    KEY_ID_BYTES,
    Keypair,
    generate_keypair,
    load_or_create_keypair,
    public_key_from_bytes,
)
from mcp_common.skills_signer.keys import (
    _derive_key_id as _derive_key_id,  # private helper kept for import parity
)

__all__ = [
    "KEY_ID_BYTES",
    "Keypair",
    "generate_keypair",
    "load_or_create_keypair",
    "public_key_from_bytes",
]
