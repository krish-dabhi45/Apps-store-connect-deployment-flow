"""A throwaway P256 private key for the offline JWT tests.

The ES256 `TokenProvider` only needs a syntactically valid EC private key to sign
with; these offline tests never verify the signature against Apple. Generating the
key once into the OS temp dir (instead of hardcoding a machine-specific path) keeps
the suite runnable on any fresh checkout.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

_KEY_PATH = Path(tempfile.gettempdir()) / "asc_pipeline_throwaway_p256.pem"


def throwaway_p256_path() -> str:
    """Path to a throwaway PKCS#8 P256 PEM, generating it on first use."""
    if not _KEY_PATH.is_file():
        key = ec.generate_private_key(ec.SECP256R1())
        _KEY_PATH.write_bytes(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ))
    return str(_KEY_PATH)
