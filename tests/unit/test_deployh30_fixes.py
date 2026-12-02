"""DeployH-30 regression guards (2026-12-02).

Two production bugs surfaced in the first successful staging deploy
that got past ingest + arrival. Both are single-line production-vs-test
mismatches:

1. ``praj/workflow/stages/parse.py:130`` passed the SFN task token as
   ``ClientRequestToken`` to ``textract.start_document_analysis``.
   SFN task tokens are base64 and contain ``+ / =`` which Textract's
   regex ``^[a-zA-Z0-9-_]+$`` rejects client-side with
   ``ParamValidationError`` -- the Textract call never leaves
   botocore. Fix: use ``payload["document_id"]`` (uuid hex, matches
   the regex, deterministic per document).

2. ``praj/workflow/stage_deps.py::build_deps`` did NOT include
   ``file_hash`` in the deps dict. The integration test's fake
   ``_make_build_deps`` DID. Production arrival stage's guard
   ``if session is not None and file_hash:`` fell through, Document
   row was never inserted, and every downstream stage that looked up
   the document (persist, enqueue_review, export_evidence) raised
   ``ValueError: document ... not found``.
"""
from __future__ import annotations

import re

import pytest

# =====================================================================
# Fix #1: ClientRequestToken uses document_id (not task_token)
# =====================================================================


class _TextractParamCapture:
    """Capture start_document_analysis kwargs for inspection."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def start_document_analysis(self, **kw):
        self.calls.append(kw)
        return {"JobId": "tx-fake-job-id"}


def test_parse_async_uses_document_id_as_client_request_token():
    """DeployH-30 fix 1: ClientRequestToken must be payload['document_id']
    (uuid hex, matches Textract's ^[a-zA-Z0-9-_]+$ regex), not the SFN
    task_token (base64 -- contains + / =)."""
    from praj.workflow.stage_dispatcher import dispatch, register_stage
    from praj.workflow.stages import parse
    from praj.workflow.stages._checkpoint import InMemoryCheckpointStore
    register_stage("parse", parse._handler)

    textract = _TextractParamCapture()
    store = InMemoryCheckpointStore()

    # Realistic task_token containing forbidden chars (+ / =).
    bad_task_token = "AQCIAAAAK/+=" + "a" * 60
    doc_id_hex = "0ffa9f4a4e5f4db6b448a59efceb1437"

    payload = {
        "document_id": doc_id_hex,
        "tenant_id": "t-alpha",
        "schema_version": 1,
        "kind": "invoice",
        "attempt_no": 1,
        "recovery_attempted": [],
        "non_human_attempts": 0,
        "source_uri": "s3://praj-test-ingest/uploads/t-alpha/doc.pdf",
        "file_hash": "d" * 64,
        "async_parse": True,
        "task_token": bad_task_token,
    }

    out = dispatch(
        "parse", payload,
        deps={
            "checkpoint_store": store,
            "ingest_bucket": "praj-test-ingest",
            "textract_client": textract,
            "textract_sns_topic_arn": "arn:aws:sns:us-east-1:111:praj-textract",
            "textract_role_arn": "arn:aws:iam::111:role/praj-textract",
        },
    )
    assert out["stage_result"]["status"] == "pending"
    assert len(textract.calls) == 1
    kw = textract.calls[0]

    crt = kw.get("ClientRequestToken")
    assert crt is not None, (
        "DeployH-30: ClientRequestToken missing from Textract call"
    )
    # Must match Textract's regex. Rejects + / =.
    assert re.match(r"^[a-zA-Z0-9_-]+$", crt) is not None, (
        f"DeployH-30: ClientRequestToken must match Textract regex "
        f"^[a-zA-Z0-9-_]+$; got {crt!r}"
    )
    assert len(crt) <= 64, (
        f"DeployH-30: ClientRequestToken must be <= 64 chars; got {len(crt)}"
    )
    # Must be the document_id (not a prefix of task_token).
    assert crt == doc_id_hex, (
        f"DeployH-30: ClientRequestToken should be payload.document_id; "
        f"got {crt!r}, expected {doc_id_hex!r}"
    )
    # task_token must NOT leak into the Textract call -- the base64 chars
    # would fail validation AND would be a secret leakage (task tokens
    # grant callback authority to whoever holds them).
    for bad_char in ("+", "/", "="):
        assert bad_char not in crt, (
            f"DeployH-30: ClientRequestToken contains forbidden char {bad_char!r}"
        )


# =====================================================================
# Fix #2: build_deps includes file_hash for every stage
# =====================================================================


@pytest.fixture
def _fake_boto3(monkeypatch):
    """Minimal boto3 shim so stage_deps imports cleanly in unit tests."""
    import sys as _sys
    import types as _types

    class _Stub:
        def client(self, _service):
            return object()

        def Session(self, **_kw):
            s = _Stub()
            s.client = lambda _svc: object()
            return s

    fake_mod = _types.ModuleType("boto3")
    stub = _Stub()
    fake_mod.client = stub.client
    fake_mod.Session = stub.Session
    monkeypatch.setitem(_sys.modules, "boto3", fake_mod)
    _sys.modules.pop("praj.workflow.stage_deps", None)


def test_build_deps_includes_file_hash_for_arrival(monkeypatch, _fake_boto3):
    """DeployH-30 fix 2: deps dict must carry file_hash from the payload
    so arrival._handler's guard (`if session is not None and file_hash:`)
    fires and the Document row is actually inserted. Pre-fix the key was
    absent and every downstream Document lookup raised not-found."""
    monkeypatch.delenv("PRAJ_STAGE_ROLE_ARN", raising=False)
    monkeypatch.setenv("PRAJ_INGEST_BUCKET", "praj-dev-ingest")

    from praj.config import get_settings
    get_settings.cache_clear()

    class _FakeCM:
        def __enter__(self): return object()
        def __exit__(self, *_): return None

    monkeypatch.setattr("praj.data.db.session_scope", lambda: _FakeCM())

    from praj.data.tenancy import set_current_tenant
    set_current_tenant("t-h30")

    from praj.workflow.stage_deps import build_deps
    payload = {
        "tenant_id": "t-h30",
        "kind": "invoice",
        "document_id": "d-h30",
        "schema_version": 1,
        "attempt_no": 1,
        "file_hash": "deadbeef" * 8,
    }
    deps = build_deps("arrival", payload)
    assert "file_hash" in deps, (
        "DeployH-30: build_deps must include 'file_hash' so arrival "
        "can insert the Document row"
    )
    assert deps["file_hash"] == "deadbeef" * 8

    set_current_tenant(None)
    get_settings.cache_clear()


def test_build_deps_file_hash_present_for_every_stage(monkeypatch, _fake_boto3):
    """file_hash is part of the base deps dict -- not stage-specific --
    so every stage sees it. Dedupe + Document insert in arrival need it;
    other stages may consume it in the future."""
    monkeypatch.delenv("PRAJ_STAGE_ROLE_ARN", raising=False)
    monkeypatch.setenv("PRAJ_INGEST_BUCKET", "praj-dev-ingest")

    from praj.config import get_settings
    get_settings.cache_clear()

    class _FakeCM:
        def __enter__(self): return object()
        def __exit__(self, *_): return None

    monkeypatch.setattr("praj.data.db.session_scope", lambda: _FakeCM())

    from praj.data.tenancy import set_current_tenant
    set_current_tenant("t-h30")

    from praj.workflow.stage_deps import build_deps
    payload = {
        "tenant_id": "t-h30",
        "kind": "invoice",
        "document_id": "d-h30",
        "schema_version": 1,
        "attempt_no": 1,
        "file_hash": "abc123" * 10,
    }
    for stage in ("arrival", "parse", "classify", "extract",
                  "verify", "recover", "persist", "export_evidence",
                  "enqueue_review"):
        deps = build_deps(stage, payload)
        assert deps.get("file_hash") == "abc123" * 10, (
            f"DeployH-30: build_deps('{stage}') must include file_hash"
        )

    set_current_tenant(None)
    get_settings.cache_clear()


def test_build_deps_file_hash_is_none_when_payload_missing_it(monkeypatch, _fake_boto3):
    """Back-compat: a payload without file_hash yields deps with
    file_hash=None (not KeyError). Arrival's guard treats None as
    'skip dedupe + Document insert' which matches the pre-DeployH-30
    behaviour for unit tests that don't care about dedupe."""
    monkeypatch.delenv("PRAJ_STAGE_ROLE_ARN", raising=False)
    monkeypatch.setenv("PRAJ_INGEST_BUCKET", "praj-dev-ingest")

    from praj.config import get_settings
    get_settings.cache_clear()

    class _FakeCM:
        def __enter__(self): return object()
        def __exit__(self, *_): return None

    monkeypatch.setattr("praj.data.db.session_scope", lambda: _FakeCM())

    from praj.data.tenancy import set_current_tenant
    set_current_tenant("t-h30")

    from praj.workflow.stage_deps import build_deps
    payload = {
        "tenant_id": "t-h30",
        "kind": "invoice",
        "document_id": "d-h30",
        "schema_version": 1,
        "attempt_no": 1,
    }
    deps = build_deps("arrival", payload)
    assert "file_hash" in deps
    assert deps["file_hash"] is None

    set_current_tenant(None)
    get_settings.cache_clear()
