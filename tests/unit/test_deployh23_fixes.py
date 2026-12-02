"""DeployH-23 regression guards (2026-12-01).

Three fixes landed together in response to the "reactive fix-deploy
cycle" the operator pushed back on. This file is the single-source
regression guard so future work cannot silently re-break any of them.

1. **Silent-swallow narrowing** -- ``praj/lambda_handler.py`` previously
   did ``except Exception: deps = None`` around the ``build_deps`` call.
   Any failure in build_deps (DB session open, Secrets Manager hydration,
   boto3 client init, schema registry lookup) was hidden; stages
   downstream raised misleading errors like "textract_client missing
   in deps" when the real cause was an upstream exception. Post-fix:
   the except is narrowed to ``ImportError`` only (the dev-run
   boto3-absent fallback the comment describes), and every other
   exception propagates.

2. **Bedrock throttle classification** -- the ASL Extract state has a
   Retry block on ``Praj.BedrockThrottled`` with intervalSeconds=5,
   maxAttempts=3, backoffRate=2.0. Pre-fix, ``BedrockExtractor.extract``
   raised a bare ``ValidationFailed`` on retry-exhaustion regardless of
   cause. Post-fix: throttle-exhaustion raises ``BedrockThrottled``;
   non-throttle exhaustion still raises ``ValidationFailed``.

3. **Evidence-pack signing wire** -- ``export_evidence`` previously
   wrote an unsigned bundle (K1 evidence-integrity contract dead on
   prod). TenantSigningKey and the IAM Sign+GetPublicKey grant were
   already in CFN; only the env var + build_deps + stage handler wire
   were missing. Post-fix: ``PRAJ_KMS_SIGNER_KEY_ARN`` env is read by
   ``Settings``, ``build_deps("export_evidence", ...)`` attaches a
   ``KmsSigner``, and the stage handler attaches a ``signature``
   sub-dict matching ``praj.evidence.build_pack``'s signature.json
   shape.
"""
from __future__ import annotations

import pytest

from praj.data.models import Document
from praj.workflow.stage_dispatcher import dispatch
from praj.workflow.stages._checkpoint import InMemoryCheckpointStore, checkpoint_uri

# ---------- shared helpers ------------------------------------------------


def _payload(**over):
    p = {
        "document_id": "d-h23",
        "tenant_id": "t1",
        "schema_version": 1,
        "kind": "invoice",
        "attempt_no": 1,
        "recovery_attempted": [],
        "non_human_attempts": 0,
    }
    p.update(over)
    return p


class _FakeCtx:
    invoked_function_arn = "arn:aws:lambda:us-east-1:111:function:praj-staging-app"


def _reregister_all_stages():
    """Other tests clear the dispatcher registry via
    _reset_registry_for_tests; repopulate before each test that drives
    through the Lambda handler."""
    import importlib
    import sys as _sys
    for _name in ("arrival", "classify", "enqueue_review", "export_evidence",
                  "extract", "parse", "persist", "recover", "verify"):
        _full = f"praj.workflow.stages.{_name}"
        if _full in _sys.modules:
            importlib.reload(_sys.modules[_full])
        else:
            importlib.import_module(_full)


# =====================================================================
# 1. Silent-swallow narrowing in lambda_handler.handler
# =====================================================================


def test_build_deps_exception_propagates_instead_of_being_swallowed(monkeypatch):
    """DeployH-23 observability invariant. Pre-fix, any exception from
    build_deps was swallowed and the stage received deps=None, causing
    misleading downstream errors. Post-fix, the exception must
    propagate so operators see the real stack trace."""

    class _BoomError(RuntimeError):
        pass

    def _raising_build_deps(stage_name, payload):
        raise _BoomError("simulated DB connect refused — the real error operators need to see")

    monkeypatch.setenv("AWS_EXECUTION_ENV", "AWS_Lambda_python3.12")
    monkeypatch.setattr(
        "praj.workflow.stage_deps.build_deps", _raising_build_deps
    )

    from praj import lambda_handler
    _reregister_all_stages()

    event = {
        "action": "stage:arrival",
        "payload": {
            "document_id": "d-boom",
            "tenant_id": "t1",
            "schema_version": 1,
            "kind": "invoice",
            "attempt_no": 1,
        },
    }
    with pytest.raises(_BoomError, match="simulated DB connect"):
        lambda_handler.handler(event, _FakeCtx())


def test_build_deps_import_error_still_falls_back_to_none_deps(monkeypatch):
    """DeployH-23 preserves the dev-run fallback: when the stage_deps
    module import itself raises ImportError (boto3 not importable), the
    handler falls back to deps=None rather than propagating. This is
    the one case the pre-fix bare except was actually defending."""
    import builtins
    import sys as _sys

    real_import = builtins.__import__

    def _blocked_import(name, *args, **kwargs):
        if name == "praj.workflow.stage_deps":
            raise ImportError("simulated: stage_deps unimportable in dev")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _blocked_import)
    monkeypatch.setenv("AWS_EXECUTION_ENV", "AWS_Lambda_python3.12")
    _sys.modules.pop("praj.workflow.stage_deps", None)

    from praj import lambda_handler
    _reregister_all_stages()

    event = {
        "action": "stage:arrival",
        "payload": {
            "document_id": "d-fallback",
            "tenant_id": "t1",
            "schema_version": 1,
            "kind": "invoice",
            "attempt_no": 1,
        },
    }
    out = lambda_handler.handler(event, _FakeCtx())
    assert isinstance(out, dict)
    assert out["stage_result"]["status"] == "ok"


# =====================================================================
# 2. Bedrock throttle classification
# =====================================================================


class _ThrottlingClient:
    """Bedrock-runtime stub that raises a botocore-shaped ClientError
    with ThrottlingException code."""

    class _Err(Exception):
        def __init__(self, code: str) -> None:
            super().__init__(code)
            self.response = {"Error": {"Code": code, "Message": "Rate exceeded"}}

    def converse(self, **kw):
        raise _ThrottlingClient._Err("ThrottlingException")


class _OtherErrorClient:
    """Raises a non-throttle error to confirm classification splits."""

    class _Err(Exception):
        def __init__(self, code: str) -> None:
            super().__init__(code)
            self.response = {"Error": {"Code": code, "Message": "nope"}}

    def converse(self, **kw):
        raise _OtherErrorClient._Err("ServiceInternalError")


def test_bedrock_extractor_raises_praj_bedrock_throttled_on_throttle(monkeypatch):
    """When the extractor exhausts retries against a throttling response,
    it raises praj.errors.BedrockThrottled so the ASL Extract Retry block
    can match. Pre-fix, any exhaustion raised ValidationFailed."""
    from praj.engines.bedrock_extractor import BedrockExtractor
    from praj.engines.parsing import Block
    from praj.errors import BedrockThrottled

    monkeypatch.setenv("PRAJ_INSTRUCTOR_MAX_RETRIES", "1")
    from praj.config import get_settings
    get_settings.cache_clear()

    extractor = BedrockExtractor(client=_ThrottlingClient())
    blocks: list[Block] = [
        {"id": "b1", "page": 1, "bbox": [0, 0, 0, 0], "text": "x", "kind": "LINE"},
    ]
    with pytest.raises(BedrockThrottled, match="throttled"):
        extractor.extract(blocks, kind="invoice")
    get_settings.cache_clear()


def test_bedrock_extractor_non_throttle_still_raises_validation_failed(monkeypatch):
    """Classification splits: non-throttle exhaustion still raises
    ValidationFailed so the recovery ladder picks it up normally."""
    from praj.engines.bedrock_extractor import BedrockExtractor
    from praj.engines.parsing import Block
    from praj.errors import BedrockThrottled, ValidationFailed

    monkeypatch.setenv("PRAJ_INSTRUCTOR_MAX_RETRIES", "0")
    from praj.config import get_settings
    get_settings.cache_clear()

    extractor = BedrockExtractor(client=_OtherErrorClient())
    blocks: list[Block] = [
        {"id": "b1", "page": 1, "bbox": [0, 0, 0, 0], "text": "x", "kind": "LINE"},
    ]
    try:
        extractor.extract(blocks, kind="invoice")
    except BedrockThrottled:
        pytest.fail("non-throttle error misclassified as BedrockThrottled")
    except ValidationFailed as exc:
        assert "exhausted" in str(exc)
    get_settings.cache_clear()


def test_is_throttle_helper_matches_all_documented_codes():
    """Direct unit guard on the classifier helper. Any change that drops
    one of these codes would silently re-break the ASL retry contract."""
    from praj.engines.bedrock_extractor import _is_throttle

    class _E(Exception):
        def __init__(self, code: str) -> None:
            self.response = {"Error": {"Code": code}}

    for code in (
        "ThrottlingException",
        "TooManyRequestsException",
        "ServiceUnavailableException",
        "ProvisionedThroughputExceededException",
    ):
        assert _is_throttle(_E(code)), f"{code} must classify as throttle"

    assert not _is_throttle(_E("ValidationException"))
    assert not _is_throttle(RuntimeError("nothing to see here"))


# =====================================================================
# 3. export_evidence signing
# =====================================================================


class _FakeSigner:
    """Minimal Signer implementing the praj.evidence.Signer protocol."""

    algorithm = "RSASSA_PSS_SHA_256"
    key_id = "arn:aws:kms:us-east-1:111:key/abcdef-h23"

    def __init__(self) -> None:
        self.calls: list[bytes] = []

    def sign(self, data: bytes) -> bytes:
        self.calls.append(data)
        import hashlib
        return hashlib.sha256(data).digest()

    def verify(self, data: bytes, signature: bytes) -> bool:
        import hashlib
        return hashlib.sha256(data).digest() == signature


def _seed_doc(session, status: str = "done") -> None:
    session.add(Document(
        id="d-h23", tenant_id="t1", file_hash="h",
        source_uri="s", mime_type="application/pdf", schema_version=1,
        status=status, kind="invoice",
    ))
    session.commit()


def test_export_evidence_attaches_signature_when_signer_present(session):
    """DeployH-23 K1 invariant: when build_deps provides a signer, the
    exported pack carries a signature sub-dict matching
    praj.evidence.build_pack's signature.json shape."""
    from praj.workflow.stage_dispatcher import register_stage
    from praj.workflow.stages import export_evidence
    register_stage("export_evidence", export_evidence._handler)

    _seed_doc(session, status="done")
    store = InMemoryCheckpointStore()
    store.put(
        checkpoint_uri("b", "t1", "d-h23", "extract"),
        {"values": {"invoice_number": "INV-H23"},
         "pointers": {"invoice_number": {"block_ids": ["b1"], "join": None}}},
        tenant_id="t1",
    )
    signer = _FakeSigner()
    out = dispatch(
        "export_evidence", _payload(),
        deps={"session": session, "checkpoint_store": store,
              "ingest_bucket": "b", "signer": signer},
    )
    assert out["stage_result"]["status"] == "ok"
    assert out["stage_result"]["detail"] == "exported (signed)"
    bundle = store.get(checkpoint_uri("b", "t1", "d-h23", "export_evidence"))
    assert "signature" in bundle, "DeployH-23: evidence pack must carry a signature"
    sig = bundle["signature"]
    assert sig["algorithm"] == "RSASSA_PSS_SHA_256"
    assert sig["key_id"] == signer.key_id
    assert len(bytes.fromhex(sig["signature_hex"])) == 32
    assert len(sig["body_sha256"]) == 64
    assert len(signer.calls) == 1


def test_export_evidence_unsigned_shape_unchanged_when_no_signer(session):
    """Back-compat: when no signer is in deps (dev + legacy phase-5
    tests), export_evidence writes exactly the same shape as pre-fix."""
    from praj.workflow.stage_dispatcher import register_stage
    from praj.workflow.stages import export_evidence
    register_stage("export_evidence", export_evidence._handler)

    _seed_doc(session, status="done")
    store = InMemoryCheckpointStore()
    store.put(
        checkpoint_uri("b", "t1", "d-h23", "extract"),
        {"values": {"invoice_number": "INV-H23"},
         "pointers": {"invoice_number": {"block_ids": ["b1"], "join": None}}},
        tenant_id="t1",
    )
    out = dispatch(
        "export_evidence", _payload(),
        deps={"session": session, "checkpoint_store": store, "ingest_bucket": "b"},
    )
    assert out["stage_result"]["status"] == "ok"
    assert out["stage_result"]["detail"] == "exported"
    bundle = store.get(checkpoint_uri("b", "t1", "d-h23", "export_evidence"))
    assert "signature" not in bundle
    assert bundle["document_id"] == "d-h23"
    assert bundle["values"]["invoice_number"] == "INV-H23"


def test_build_deps_wires_kms_signer_for_export_evidence_stage(monkeypatch):
    """stage_deps.build_deps resolves settings.kms_signer_key_arn and
    attaches a KmsSigner to deps['signer'] for the export_evidence
    stage. For other stages, no 'signer' key is present."""
    monkeypatch.setenv("PRAJ_KMS_SIGNER_KEY_ARN", "arn:aws:kms:us-east-1:111:key/fake-h23")
    monkeypatch.setenv("PRAJ_INGEST_BUCKET", "praj-dev-ingest")
    monkeypatch.setenv("AWS_EXECUTION_ENV", "AWS_Lambda_python3.12")

    from praj.config import get_settings
    get_settings.cache_clear()

    import sys as _sys
    _sys.modules.pop("praj.workflow.stage_deps", None)
    import types as _types
    fake_boto3 = _types.SimpleNamespace(client=lambda name: object())
    monkeypatch.setitem(_sys.modules, "boto3", fake_boto3)

    class _FakeCM:
        def __enter__(self): return object()
        def __exit__(self, *_): return None

    monkeypatch.setattr("praj.data.db.session_scope", lambda: _FakeCM())

    from praj.workflow.stage_deps import build_deps
    payload = {"tenant_id": "t1", "kind": "invoice",
               "document_id": "d", "schema_version": 1, "attempt_no": 1}

    deps_export = build_deps("export_evidence", payload)
    assert "signer" in deps_export
    assert deps_export["signer"].key_id.endswith("fake-h23")

    for other_stage in ("arrival", "classify", "verify", "persist"):
        deps_other = build_deps(other_stage, payload)
        assert "signer" not in deps_other, (
            f"{other_stage} unexpectedly got a signer wired"
        )

    get_settings.cache_clear()


def test_build_deps_export_evidence_skips_signer_when_key_arn_unset(monkeypatch):
    """When PRAJ_KMS_SIGNER_KEY_ARN is unset, build_deps falls through
    without attaching a signer -- the stage handler then writes an
    unsigned bundle (phase-5 legacy contract preserved)."""
    monkeypatch.delenv("PRAJ_KMS_SIGNER_KEY_ARN", raising=False)
    monkeypatch.setenv("AWS_EXECUTION_ENV", "AWS_Lambda_python3.12")
    monkeypatch.setenv("PRAJ_INGEST_BUCKET", "praj-dev-ingest")

    from praj.config import get_settings
    get_settings.cache_clear()

    import sys as _sys
    _sys.modules.pop("praj.workflow.stage_deps", None)
    import types as _types
    fake_boto3 = _types.SimpleNamespace(client=lambda name: object())
    monkeypatch.setitem(_sys.modules, "boto3", fake_boto3)

    class _FakeCM:
        def __enter__(self): return object()
        def __exit__(self, *_): return None

    monkeypatch.setattr("praj.data.db.session_scope", lambda: _FakeCM())

    from praj.workflow.stage_deps import build_deps
    payload = {"tenant_id": "t1", "kind": "invoice",
               "document_id": "d", "schema_version": 1, "attempt_no": 1}
    deps = build_deps("export_evidence", payload)
    assert "signer" not in deps

    get_settings.cache_clear()


def test_build_deps_warns_when_lambda_env_has_no_signer_key(monkeypatch, caplog):
    """DeployH-23 ECC mitigation: closed the compliance gap where a
    misconfigured production deploy silently reverts to unsigned packs.
    When AWS_EXECUTION_ENV is set (= running inside Lambda) and no
    PRAJ_KMS_SIGNER_KEY_ARN is configured, build_deps must emit a
    CloudWatch-visible WARNING so monitoring can alarm."""
    import logging as _logging

    monkeypatch.delenv("PRAJ_KMS_SIGNER_KEY_ARN", raising=False)
    monkeypatch.setenv("AWS_EXECUTION_ENV", "AWS_Lambda_python3.12")
    monkeypatch.setenv("PRAJ_INGEST_BUCKET", "praj-dev-ingest")

    from praj.config import get_settings
    get_settings.cache_clear()

    import sys as _sys
    _sys.modules.pop("praj.workflow.stage_deps", None)
    import types as _types
    fake_boto3 = _types.SimpleNamespace(client=lambda name: object())
    monkeypatch.setitem(_sys.modules, "boto3", fake_boto3)

    class _FakeCM:
        def __enter__(self): return object()
        def __exit__(self, *_): return None

    monkeypatch.setattr("praj.data.db.session_scope", lambda: _FakeCM())

    from praj.workflow.stage_deps import build_deps
    payload = {"tenant_id": "t1", "kind": "invoice",
               "document_id": "d", "schema_version": 1, "attempt_no": 1}

    caplog.set_level(_logging.WARNING, logger="praj.workflow.stage_deps")
    build_deps("export_evidence", payload)

    warnings = [r for r in caplog.records if r.levelno == _logging.WARNING]
    assert any("k1_compliance_gap" in r.getMessage() for r in warnings), (
        "DeployH-23: missing signer key in Lambda env must emit "
        "k1_compliance_gap WARNING for CloudWatch alarm"
    )

    # Dev run (no AWS_EXECUTION_ENV) must NOT warn -- unsigned is intentional.
    monkeypatch.delenv("AWS_EXECUTION_ENV", raising=False)
    caplog.clear()
    _sys.modules.pop("praj.workflow.stage_deps", None)
    from praj.workflow.stage_deps import build_deps as build_deps_dev
    build_deps_dev("export_evidence", payload)
    dev_warnings = [r for r in caplog.records
                    if r.levelno == _logging.WARNING
                    and "k1_compliance_gap" in r.getMessage()]
    assert not dev_warnings, "dev runs must not emit compliance-gap warnings"

    get_settings.cache_clear()
