"""Public-key manifest pinned in each server's ``/health``.

Thin re-export of :mod:`mcp_common.skills_signer.manifest` so existing
``akosha.skills_signer.manifest`` imports keep working.
"""

from __future__ import annotations

from mcp_common.skills_signer.manifest import (
    SUPPORTED_ALGORITHM,
    PubkeyManifest,
    PubkeyManifestEntry,
    build_pubkey_manifest,
    manifest_entry_from_dict,
    manifest_from_dict,
    merge_manifests,
)
from mcp_common.skills_signer.manifest import (
    _public_key_to_b64 as _public_key_to_b64,  # private helper kept for import parity
)

__all__ = [
    "SUPPORTED_ALGORITHM",
    "PubkeyManifest",
    "PubkeyManifestEntry",
    "build_pubkey_manifest",
    "manifest_entry_from_dict",
    "manifest_from_dict",
    "merge_manifests",
]
