"""Production evidence-pack signer — AWS KMS asymmetric key.

Design notes
============
- The ``KmsSigner`` wraps a boto3 ``kms`` client. The client is injected so
  tests can hand it a moto-stubbed one.
- ``get_public_key`` is cached in-process so repeated verification does not
  hit KMS. The cache is per key id; it is safe because KMS key material is
  immutable for the lifetime of a key (rotation creates a new key id).
- Offline verification path: ``verify_with_public_key(pem_bytes, data, sig)``
  uses the ``cryptography`` library (an explicit dependency of python-jose)
  with RSA + PSS + SHA-256. The ``praj-verify`` CLI accepts ``--pubkey`` to
  go fully offline.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa, ec
from cryptography.exceptions import InvalidSignature


_LOG = logging.getLogger(__name__)


# KMS signing algorithms the adapter understands. Keep the surface small on
# purpose — RSASSA_PSS_SHA_256 is what the Book names in the K1 contract.
_SUPPORTED_ALGOS = {
    "RSASSA_PSS_SHA_256",
    "RSASSA_PSS_SHA_384",
    "RSASSA_PSS_SHA_512",
    "RSASSA_PKCS1_V1_5_SHA_256",
    "ECDSA_SHA_256",
    "ECDSA_SHA_384",
    "ECDSA_SHA_512",
}


def _hash_for(algo: str) -> hashes.HashAlgorithm:
    if algo.endswith("SHA_256"):
        return hashes.SHA256()
    if algo.endswith("SHA_384"):
        return hashes.SHA384()
    if algo.endswith("SHA_512"):
        return hashes.SHA512()
    raise ValueError(f"unsupported KMS signing algorithm: {algo}")


def verify_with_public_key(pem_or_der: bytes, data: bytes, signature: bytes, *,
                            algorithm: str = "RSASSA_PSS_SHA_256") -> bool:
    """Verify a signature against an offline-loaded KMS public key.

    Accepts PEM or DER encoded ``SubjectPublicKeyInfo`` (what KMS'
    ``get_public_key`` returns under ``PublicKey``).
    """
    if algorithm not in _SUPPORTED_ALGOS:
        raise ValueError(f"unsupported KMS signing algorithm: {algorithm}")
    # Try PEM first, fall back to DER.
    try:
        key = serialization.load_pem_public_key(pem_or_der)
    except ValueError:
        key = serialization.load_der_public_key(pem_or_der)

    hash_algo = _hash_for(algorithm)
    try:
        if algorithm.startswith("RSASSA_PSS_") and isinstance(key, rsa.RSAPublicKey):
            key.verify(
                signature,
                data,
                padding.PSS(
                    mgf=padding.MGF1(hash_algo),
                    salt_length=hash_algo.digest_size,
                ),
                hash_algo,
            )
            return True
        if algorithm.startswith("RSASSA_PKCS1_V1_5_") and isinstance(key, rsa.RSAPublicKey):
            key.verify(signature, data, padding.PKCS1v15(), hash_algo)
            return True
        if algorithm.startswith("ECDSA_") and isinstance(key, ec.EllipticCurvePublicKey):
            key.verify(signature, data, ec.ECDSA(hash_algo))
            return True
    except InvalidSignature:
        return False
    raise ValueError(
        f"algorithm {algorithm!r} does not match key type {type(key).__name__}"
    )


@dataclass
class KmsSigner:
    """Production signer. Pass a boto3 kms client (moto-stubbed in tests).

    Implements the same ``Signer`` Protocol shape as the dev ``HmacSigner``.
    """

    client: Any
    key_id: str
    algorithm: str = "RSASSA_PSS_SHA_256"
    # Set ``offline_pubkey`` to a PEM/DER blob to verify without calling KMS.
    offline_pubkey: bytes | None = None
    _cached_pubkey: bytes | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.algorithm not in _SUPPORTED_ALGOS:
            raise ValueError(f"unsupported KMS signing algorithm: {self.algorithm}")

    # --- Signer Protocol -----------------------------------------------

    def sign(self, data: bytes) -> bytes:
        resp = self.client.sign(
            KeyId=self.key_id,
            Message=data,
            MessageType="RAW",
            SigningAlgorithm=self.algorithm,
        )
        return resp["Signature"]

    def verify(self, data: bytes, signature: bytes) -> bool:
        """Verify. Prefer the offline public-key path when one is available.

        - ``offline_pubkey`` set → verify via ``cryptography`` (no AWS call).
        - Otherwise → call ``kms.get_public_key`` once and cache the result,
          then verify locally. This matches the auditor runbook: the
          ``praj-verify`` CLI never needs ``kms:Verify``, only (optionally)
          ``kms:GetPublicKey``.
        """
        pub = self.offline_pubkey or self._cached_pubkey
        if pub is None:
            resp = self.client.get_public_key(KeyId=self.key_id)
            pub = resp["PublicKey"]
            self._cached_pubkey = pub
        return verify_with_public_key(pub, data, signature, algorithm=self.algorithm)
