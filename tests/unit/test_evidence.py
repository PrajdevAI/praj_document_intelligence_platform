"""Evidence pack — canonical JSON determinism + hash chain + sign/verify."""
from __future__ import annotations

from praj.evidence import (
    HmacSigner,
    PackInput,
    build_pack,
    canonical_json,
    sha256_hex,
    verify_pack,
)


def test_canonical_json_sorts_keys_stable():
    a = canonical_json({"b": 1, "a": 2})
    b = canonical_json({"a": 2, "b": 1})
    assert a == b


def test_build_pack_verifies():
    signer = HmacSigner(secret=b"test-secret")
    data = PackInput(
        tenant_id="t1",
        document_id="d1",
        schema_version=1,
        record={"invoice_number": "INV-123"},
        fields=[
            {"field_name": "invoice_number", "value": "INV-123",
             "block_ids": ["b1"], "join": None, "page": 1,
             "bbox": [0, 0, 0, 0], "check_results": ["evidence_present:ok"],
             "reviewer_action": None},
        ],
        original_sha256=sha256_hex(b"pdf bytes"),
        original_s3uri="s3://bkt/doc.pdf",
        crops={"invoice_number": b"\x89PNG\r\n\x1a\n-fake-"},
    )
    pack = build_pack(data, signer)
    result = verify_pack(pack, signer)
    assert result.hash_chain_ok
    assert result.signature_ok, result.reasons


def test_cli_hmac_requires_allow_flag(tmp_path, monkeypatch):
    """P1-6 — HMAC packs refuse to verify without --allow-hmac."""
    from typer.testing import CliRunner

    from praj.evidence.verifier_cli import app

    signer = HmacSigner(secret=b"test-secret")
    data = PackInput(
        tenant_id="t1", document_id="d1", schema_version=1,
        record={"x": 1},
        fields=[{"field_name": "x", "value": "1", "block_ids": ["b1"],
                 "join": None, "page": 1, "bbox": [0, 0, 0, 0],
                 "check_results": [], "reviewer_action": None}],
        original_sha256="0" * 64,
        original_s3uri="s3://bkt/d.pdf",
        crops={},
    )
    pack = build_pack(data, signer)
    path = tmp_path / "pack.zip"
    path.write_bytes(pack)

    monkeypatch.setenv("PRAJ_EVIDENCE_HMAC_KEY", "test-secret")
    runner = CliRunner()

    # Without --allow-hmac: exit 2.
    r = runner.invoke(app, [str(path)])
    assert r.exit_code == 2

    # With --allow-hmac: PASS, exit 0.
    r2 = runner.invoke(app, [str(path), "--allow-hmac"])
    assert r2.exit_code == 0, r2.output


def test_tamper_detection():
    signer = HmacSigner(secret=b"test-secret")
    data = PackInput(
        tenant_id="t1", document_id="d1", schema_version=1,
        record={"x": 1},
        fields=[{"field_name": "x", "value": "1", "block_ids": ["b1"],
                 "join": None, "page": 1, "bbox": [0, 0, 0, 0],
                 "check_results": [], "reviewer_action": None}],
        original_sha256="0" * 64,
        original_s3uri="s3://bkt/d.pdf",
        crops={},
    )
    pack = bytearray(build_pack(data, signer))
    # Flip a byte near the start of the zip (not the signature).
    pack[50] ^= 0xFF
    result = verify_pack(bytes(pack), signer)
    assert not (result.hash_chain_ok and result.signature_ok)
