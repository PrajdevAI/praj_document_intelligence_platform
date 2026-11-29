"""``praj-verify <pack.zip>`` — offline evidence-pack verifier.

Entry point is ``app`` (registered in pyproject.toml). The pack's
``signature.json`` carries ``algorithm`` + ``key_id``; the CLI picks the
matching verifier:

- HMAC_SHA_256 → dev path, requires ``PRAJ_EVIDENCE_HMAC_KEY`` env var.
- RSASSA_PSS_SHA_* / RSASSA_PKCS1_V1_5_SHA_* / ECDSA_SHA_* → KMS path,
  requires a ``--pubkey <path.pem>`` so the auditor never needs an AWS
  account. The pubkey is the KMS public key, exported once (see runbook).
"""
from __future__ import annotations

import io
import json
import os
import zipfile
from dataclasses import dataclass
from pathlib import Path

import typer

from . import HmacSigner, canonical_json, sha256_hex, verify_pack
from .kms_signer import verify_with_public_key

app = typer.Typer(help="Verify a Praj evidence pack offline.")


@dataclass
class _OfflineAsymSigner:
    """Minimal ``Signer``-protocol-compatible verifier backed by a local PEM.

    ``sign`` is unimplemented on purpose — the CLI only verifies.
    """

    algorithm: str
    key_id: str
    public_key: bytes

    def sign(self, data: bytes) -> bytes:  # pragma: no cover
        raise NotImplementedError("CLI verifier does not sign")

    def verify(self, data: bytes, signature: bytes) -> bool:
        return verify_with_public_key(
            self.public_key, data, signature, algorithm=self.algorithm
        )


def _peek_signature(pack_bytes: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(pack_bytes), "r") as z:
        return json.loads(z.read("signature.json"))


@app.command()
def verify(
    path: Path,
    pubkey: Path | None = typer.Option(  # noqa: B008 — Typer idiom: Option() must be in the default
        None,
        "--pubkey",
        help="PEM/DER public key for KMS-signed packs (RSASSA_PSS_*, ECDSA_*).",
    ),
    allow_hmac: bool = typer.Option(
        False,
        "--allow-hmac",
        help="Permit HMAC-signed packs (dev-only). Off by default.",
    ),
) -> None:
    """Verify the ZIP at PATH and exit 0 on pass, 1 on fail."""
    if not path.exists():
        typer.echo(f"not found: {path}", err=True)
        raise typer.Exit(2)

    pack_bytes = path.read_bytes()
    try:
        sig = _peek_signature(pack_bytes)
    except (zipfile.BadZipFile, KeyError) as exc:
        typer.echo(f"not a valid evidence pack: {exc}", err=True)
        raise typer.Exit(2)
    algorithm = sig.get("algorithm", "")
    key_id = sig.get("key_id", "")

    if algorithm == "HMAC_SHA_256":
        if not allow_hmac:
            typer.echo(
                "HMAC packs are dev-only; pass --allow-hmac to proceed",
                err=True,
            )
            raise typer.Exit(2)
        secret = os.environ.get("PRAJ_EVIDENCE_HMAC_KEY", "").encode()
        if not secret:
            typer.echo(
                "PRAJ_EVIDENCE_HMAC_KEY must be set to verify an HMAC-signed pack",
                err=True,
            )
            raise typer.Exit(2)
        signer = HmacSigner(secret=secret, key_id=key_id)
        result = verify_pack(pack_bytes, signer)
    elif algorithm.startswith(("RSASSA_PSS_", "RSASSA_PKCS1_V1_5_", "ECDSA_")):
        if pubkey is None or not pubkey.exists():
            typer.echo(
                f"--pubkey is required to verify a {algorithm}-signed pack",
                err=True,
            )
            raise typer.Exit(2)
        signer = _OfflineAsymSigner(
            algorithm=algorithm, key_id=key_id, public_key=pubkey.read_bytes()
        )
        result = verify_pack(pack_bytes, signer)
    else:
        typer.echo(f"unknown signing algorithm {algorithm!r}", err=True)
        raise typer.Exit(2)

    status = "PASS" if (result.hash_chain_ok and result.signature_ok) else "FAIL"
    typer.echo(f"hash_chain : {'ok' if result.hash_chain_ok else 'FAIL'}")
    typer.echo(f"signature  : {'ok' if result.signature_ok else 'FAIL'}")
    for r in result.reasons:
        typer.echo(f"  - {r}")
    typer.echo(status)
    raise typer.Exit(0 if status == "PASS" else 1)


# Unused helper — exported for scripting callers that want to pin the shape.
__all__ = ["app", "canonical_json", "sha256_hex"]


if __name__ == "__main__":
    app()
