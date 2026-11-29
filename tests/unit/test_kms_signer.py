"""KMS signer — real sign/verify round-trip.

moto's KMS mock returns a dummy signature (it echoes sign/verify through its
own stub but the returned bytes are not a real cryptographic signature over
the given data). That is fine for the ``verify_round_trip`` through moto's
own ``kms.verify`` call, but the signer deliberately verifies with the
*local* public key (so the auditor never needs ``kms:Verify``), which
requires a real RSA signature.

To cover both, these tests build a real RSA keypair locally and attach it to
the KMS client via ``botocore.stub.Stubber``: the ``sign`` response contains
a real ``RSASSA_PSS_SHA_256`` signature produced by the local private key,
and the ``get_public_key`` response contains the matching DER-encoded
public key. The signer code therefore exercises exactly what it does in
prod: call KMS, verify with ``cryptography``.

A second class of tests uses moto directly, just to prove the ``sign`` and
``get_public_key`` call shapes are the ones AWS expects (shape-only).
"""
from __future__ import annotations

import boto3
import pytest
from botocore.stub import Stubber
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from moto import mock_aws

from praj.evidence import (
    HmacSigner,
    PackInput,
    build_pack,
    verify_pack,
)
from praj.evidence.kms_signer import KmsSigner, verify_with_public_key

# ---------- helpers ------------------------------------------------------


def _real_keypair():
    """Return (private_key_obj, public_key_der_bytes)."""
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_der = priv.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return priv, pub_der


def _sign_rsa_pss(priv, data: bytes) -> bytes:
    """Local RSA-PSS SHA-256 signature — mirrors AWS KMS's algorithm."""
    return priv.sign(
        data,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size),
        hashes.SHA256(),
    )


@pytest.fixture()
def stubbed_kms():
    """A stubbed boto3 kms client backed by a real local RSA keypair."""
    priv, pub_der = _real_keypair()
    client = boto3.client("kms", region_name="us-east-1")
    stub = Stubber(client)
    key_arn = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000000"

    def queue_sign(data: bytes) -> None:
        sig = _sign_rsa_pss(priv, data)
        stub.add_response(
            "sign",
            {
                "KeyId": key_arn,
                "Signature": sig,
                "SigningAlgorithm": "RSASSA_PSS_SHA_256",
            },
            expected_params={
                "KeyId": key_arn,
                "Message": data,
                "MessageType": "RAW",
                "SigningAlgorithm": "RSASSA_PSS_SHA_256",
            },
        )

    def queue_get_public_key() -> None:
        stub.add_response(
            "get_public_key",
            {
                "KeyId": key_arn,
                "PublicKey": pub_der,
                "CustomerMasterKeySpec": "RSA_2048",
                "KeySpec": "RSA_2048",
                "KeyUsage": "SIGN_VERIFY",
                "SigningAlgorithms": ["RSASSA_PSS_SHA_256"],
            },
            expected_params={"KeyId": key_arn},
        )

    stub.activate()
    yield client, key_arn, pub_der, queue_sign, queue_get_public_key, stub
    stub.deactivate()


# ---------- signer unit tests -------------------------------------------


def test_sign_returns_bytes(stubbed_kms):
    client, kid, _pub, queue_sign, _gpk, stub = stubbed_kms
    queue_sign(b"hello world")
    signer = KmsSigner(client=client, key_id=kid)
    sig = signer.sign(b"hello world")
    stub.assert_no_pending_responses()
    assert isinstance(sig, bytes)
    assert len(sig) >= 256  # RSA-2048 produces 256-byte signatures


def test_verify_round_trip_via_get_public_key(stubbed_kms):
    client, kid, _pub, queue_sign, queue_gpk, stub = stubbed_kms
    data = b"some payload to sign"
    queue_sign(data)
    queue_gpk()
    signer = KmsSigner(client=client, key_id=kid)
    sig = signer.sign(data)
    assert signer.verify(data, sig)
    stub.assert_no_pending_responses()


def test_verify_fails_on_tamper(stubbed_kms):
    client, kid, _pub, queue_sign, queue_gpk, stub = stubbed_kms
    data = b"some payload to sign"
    queue_sign(data)
    queue_gpk()
    signer = KmsSigner(client=client, key_id=kid)
    sig = signer.sign(data)
    tampered = bytearray(sig)
    tampered[0] ^= 0xFF
    # The verifier pulls get_public_key once — then caches. The tampered
    # verify re-uses the cached key so does NOT consume another gpk call.
    assert not signer.verify(bytes(data), bytes(tampered))
    # A second verify with a modified payload also uses the cache.
    assert not signer.verify(data + b"x", sig)
    stub.assert_no_pending_responses()


def test_offline_pubkey_short_circuits_kms(stubbed_kms):
    """When ``offline_pubkey`` is set, verify must not call KMS."""
    client, kid, pub, queue_sign, _gpk, stub = stubbed_kms
    data = b"offline verify"
    queue_sign(data)
    signer = KmsSigner(client=client, key_id=kid)
    sig = signer.sign(data)

    class Boom:
        def get_public_key(self, **_):  # pragma: no cover
            raise AssertionError("must not call KMS when offline_pubkey is set")

        def sign(self, **_):  # pragma: no cover
            raise AssertionError("not called in this path")

    offline = KmsSigner(client=Boom(), key_id=kid, offline_pubkey=pub)
    assert offline.verify(data, sig)
    stub.assert_no_pending_responses()


def test_verify_with_public_key_direct(stubbed_kms):
    client, kid, pub, queue_sign, _gpk, stub = stubbed_kms
    data = b"direct function call"
    queue_sign(data)
    signer = KmsSigner(client=client, key_id=kid)
    sig = signer.sign(data)
    assert verify_with_public_key(pub, data, sig, algorithm="RSASSA_PSS_SHA_256")
    stub.assert_no_pending_responses()


def test_unsupported_algorithm_rejected():
    with pytest.raises(ValueError):
        KmsSigner(client=object(), key_id="k", algorithm="MADE_UP")


def test_build_pack_with_kms_signer_round_trip(stubbed_kms):
    """End-to-end: build a pack with the KMS signer, verify offline via pubkey."""
    client, kid, pub, queue_sign, _queue_gpk, _stub = stubbed_kms

    data = PackInput(
        tenant_id="t1",
        document_id="d1",
        schema_version=1,
        record={"x": "1"},
        fields=[
            {
                "field_name": "x",
                "value": "1",
                "block_ids": ["b1"],
                "join": None,
                "page": 1,
                "bbox": [0, 0, 0, 0],
                "check_results": [],
                "reviewer_action": None,
            }
        ],
        original_sha256="0" * 64,
        original_s3uri="s3://bkt/d.pdf",
        crops={},
    )

    # build_pack calls signer.sign(body) once — body isn't known until we
    # build. So we patch the signer's sign method to capture body + queue.
    # Simpler: build the pack body manually so we know what gets signed.
    # Easier still: we can queue the sign response lazily by intercepting.
    signer = KmsSigner(client=client, key_id=kid)

    captured: dict[str, bytes] = {}
    orig_sign = signer.sign

    def intercept(body: bytes) -> bytes:
        captured["body"] = body
        queue_sign(body)
        return orig_sign(body)

    signer.sign = intercept  # type: ignore[method-assign]
    pack = build_pack(data, signer)

    # Now verify using an offline signer with the known pubkey.
    offline = KmsSigner(client=client, key_id=kid, offline_pubkey=pub)
    result = verify_pack(pack, offline)
    assert result.hash_chain_ok, result.reasons
    assert result.signature_ok, result.reasons


def test_cli_verify_kms_pack(stubbed_kms, tmp_path):
    """``praj-verify --pubkey ... pack.zip`` passes for a KMS-signed pack."""
    from typer.testing import CliRunner

    from praj.evidence.verifier_cli import app

    client, kid, pub, queue_sign, _gpk, _stub = stubbed_kms

    data = PackInput(
        tenant_id="t1",
        document_id="d1",
        schema_version=1,
        record={"x": "1"},
        fields=[
            {
                "field_name": "x",
                "value": "1",
                "block_ids": ["b1"],
                "join": None,
                "page": 1,
                "bbox": [0, 0, 0, 0],
                "check_results": [],
                "reviewer_action": None,
            }
        ],
        original_sha256="0" * 64,
        original_s3uri="s3://bkt/d.pdf",
        crops={},
    )
    signer = KmsSigner(client=client, key_id=kid)
    orig_sign = signer.sign

    def intercept(body: bytes) -> bytes:
        queue_sign(body)
        return orig_sign(body)

    signer.sign = intercept  # type: ignore[method-assign]
    pack = build_pack(data, signer)

    pack_path = tmp_path / "pack.zip"
    pack_path.write_bytes(pack)
    pub_path = tmp_path / "pub.der"
    pub_path.write_bytes(pub)

    runner = CliRunner()
    result = runner.invoke(app, [str(pack_path), "--pubkey", str(pub_path)])
    assert result.exit_code == 0, result.output
    assert "PASS" in result.output


def test_cli_verify_hmac_still_works(tmp_path, monkeypatch):
    """HMAC path remains the dev default."""
    from typer.testing import CliRunner

    from praj.evidence.verifier_cli import app

    signer = HmacSigner(secret=b"dev-secret")
    data = PackInput(
        tenant_id="t1",
        document_id="d1",
        schema_version=1,
        record={"x": "1"},
        fields=[
            {
                "field_name": "x",
                "value": "1",
                "block_ids": ["b1"],
                "join": None,
                "page": 1,
                "bbox": [0, 0, 0, 0],
                "check_results": [],
                "reviewer_action": None,
            }
        ],
        original_sha256="0" * 64,
        original_s3uri="s3://bkt/d.pdf",
        crops={},
    )
    pack = build_pack(data, signer)
    pack_path = tmp_path / "pack.zip"
    pack_path.write_bytes(pack)

    monkeypatch.setenv("PRAJ_EVIDENCE_HMAC_KEY", "dev-secret")
    runner = CliRunner()
    # P1-6 — HMAC packs now require explicit --allow-hmac.
    result = runner.invoke(app, [str(pack_path), "--allow-hmac"])
    assert result.exit_code == 0, result.output
    assert "PASS" in result.output


# ---------- moto shape sanity check --------------------------------------


def test_moto_kms_sign_shape_is_as_expected():
    """Prove the boto3 call shapes match what moto accepts — guards against
    adapter drift if boto3 renames fields."""
    with mock_aws():
        client = boto3.client("kms", region_name="us-east-1")
        key = client.create_key(KeySpec="RSA_2048", KeyUsage="SIGN_VERIFY")
        kid = key["KeyMetadata"]["KeyId"]
        resp = client.sign(
            KeyId=kid,
            Message=b"hello",
            MessageType="RAW",
            SigningAlgorithm="RSASSA_PSS_SHA_256",
        )
        assert isinstance(resp["Signature"], bytes)
        pub = client.get_public_key(KeyId=kid)["PublicKey"]
        assert isinstance(pub, bytes) and len(pub) > 0
