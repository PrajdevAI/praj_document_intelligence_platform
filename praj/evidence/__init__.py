"""K1 — Evidence pack (canonical JSON, hash chain, local HMAC / KMS signer).

A single module for the pack builder + a small signer abstraction. The
``praj-verify`` CLI is ``praj.evidence.verifier_cli``.
"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol


def canonical_json(obj) -> bytes:
    """Deterministic JSON — sorted keys, no whitespace, utf-8."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------- Signer adapters ---------------------------------------------


class Signer(Protocol):
    algorithm: str
    key_id: str

    def sign(self, data: bytes) -> bytes:
        ...

    def verify(self, data: bytes, signature: bytes) -> bool:
        ...


@dataclass
class HmacSigner:
    """Dev signer — HMAC-SHA256 with an in-memory key.

    Prod uses ``KmsSigner`` against an asymmetric KMS key — same interface.
    The signer is symmetric here on purpose: dev must not depend on AWS.
    """

    secret: bytes
    key_id: str = "dev-hmac"
    algorithm: str = "HMAC_SHA_256"

    def sign(self, data: bytes) -> bytes:
        return hmac.new(self.secret, data, hashlib.sha256).digest()

    def verify(self, data: bytes, signature: bytes) -> bool:
        return hmac.compare_digest(self.sign(data), signature)


# KmsSigner lives in ``praj.evidence.kms_signer`` and is re-exported here
# so callers can keep importing ``from praj.evidence import KmsSigner``.
from .kms_signer import KmsSigner, verify_with_public_key  # noqa: E402,F401


# ---------- Pack builder -------------------------------------------------


@dataclass
class PackInput:
    tenant_id: str
    document_id: str
    schema_version: int
    record: dict
    fields: list[dict]  # [{field_name, value, block_ids, join, page, bbox, check_results, reviewer_action}]
    original_sha256: str
    original_s3uri: str
    crops: dict[str, bytes]  # {field_name: png_bytes}


def build_pack(data: PackInput, signer: Signer) -> bytes:
    """Return a signed ZIP as bytes.

    Hash chain:
        h[0] = sha256(canonical_json(manifest_header))
        h[i] = sha256(h[i-1] || canonical_json(field_i))
    """
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    manifest_header = {
        "tenant_id": data.tenant_id,
        "document_id": data.document_id,
        "schema_version": data.schema_version,
        "exported_at": now,
    }
    chain: list[str] = []
    h = sha256_hex(canonical_json(manifest_header))
    chain.append(h)
    for f in data.fields:
        h = sha256_hex(bytes.fromhex(h) + canonical_json(f))
        chain.append(h)

    manifest = {"header": manifest_header, "fields": data.fields}
    hash_chain = {"anchors": chain}
    # ``original`` sha256 + s3uri are written as separate files below.

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("record.json", canonical_json(data.record))
        z.writestr("manifest.json", canonical_json(manifest))
        z.writestr("hash_chain.json", canonical_json(hash_chain))
        z.writestr("original.pdf.sha256", data.original_sha256)
        z.writestr("original.pdf.s3uri", data.original_s3uri)
        for fname, png in data.crops.items():
            z.writestr(f"crops/{fname}.png", png)
        # Signature is over the bytes-so-far of the zip; we rebuild below.
    body = buf.getvalue()

    sig = signer.sign(body)
    signature_payload = canonical_json(
        {
            "algorithm": signer.algorithm,
            "key_id": signer.key_id,
            "signature_hex": sig.hex(),
            "body_sha256": sha256_hex(body),
        }
    )

    # Append signature.json and return the final zip.
    final = io.BytesIO(body)
    final.seek(0, io.SEEK_END)
    with zipfile.ZipFile(final, "a", zipfile.ZIP_DEFLATED) as z:
        z.writestr("signature.json", signature_payload)
    return final.getvalue()


# ---------- Verifier (shared with CLI) ----------------------------------


@dataclass
class VerifyResult:
    hash_chain_ok: bool
    signature_ok: bool
    reasons: list[str]


def verify_pack(pack_bytes: bytes, signer: Signer) -> VerifyResult:
    reasons: list[str] = []
    buf = io.BytesIO(pack_bytes)
    try:
        with zipfile.ZipFile(buf, "r") as z:
            try:
                signature = json.loads(z.read("signature.json"))
                manifest = json.loads(z.read("manifest.json"))
                hash_chain = json.loads(z.read("hash_chain.json"))
            except KeyError as exc:
                return VerifyResult(False, False, [f"missing file: {exc}"])
    except zipfile.BadZipFile as exc:
        return VerifyResult(False, False, [f"zip corrupt: {exc}"])

    # Recompute the hash chain.
    anchors = hash_chain.get("anchors", [])
    h = sha256_hex(canonical_json(manifest["header"]))
    expected = [h]
    for f in manifest["fields"]:
        h = sha256_hex(bytes.fromhex(h) + canonical_json(f))
        expected.append(h)
    hash_chain_ok = anchors == expected
    if not hash_chain_ok:
        reasons.append("hash_chain mismatch")

    # Rebuild the body-sans-signature by writing a new zip with the same
    # entries except signature.json, then compare sha256.
    rebuilt = io.BytesIO()
    try:
        with zipfile.ZipFile(buf, "r") as z_in, zipfile.ZipFile(
            rebuilt, "w", zipfile.ZIP_DEFLATED
        ) as z_out:
            for info in z_in.infolist():
                if info.filename == "signature.json":
                    continue
                z_out.writestr(info, z_in.read(info.filename))
    except zipfile.BadZipFile as exc:
        return VerifyResult(hash_chain_ok, False, reasons + [f"zip corrupt on reread: {exc}"])
    body_hash = sha256_hex(rebuilt.getvalue())
    if body_hash != signature.get("body_sha256"):
        reasons.append("body sha256 differs — content changed after signing")
    sig = bytes.fromhex(signature["signature_hex"])
    signature_ok = signer.verify(rebuilt.getvalue(), sig)
    if not signature_ok:
        reasons.append("signature verify failed")

    return VerifyResult(hash_chain_ok, signature_ok, reasons)
