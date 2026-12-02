"""DeployH-20/21/22 integration guard — full ASL happy path through
``praj.lambda_handler.handler`` with realistic SFN lambda-invoke events.

What the ASL does (``infra/stepfunctions/document-pipeline.asl.json``):

    Arrival -> DedupeCheck (Choice) -> ParseChoice (Choice) ->
      ParseAsync (waitForTaskToken)
        | textract SNS -> textract_completion_handler.send_task_success
        v
      Classify -> Extract -> Verify -> Persist -> ExportEvidence -> Done

What this test replicates in-process:

- Every Task state is driven through ``praj.lambda_handler.handler``
  with an SFN lambda-invoke event shape ``{"action": "stage:<name>",
  "payload": <StagePayload>}``.
- The ParseAsync state injects ``task_token`` at the top level of the
  event (as SFN's ``$$.Task.Token`` would at runtime); the handler folds
  it into the payload before dispatching the parse stage.
- Textract is mocked as a stub returning a deterministic JobId and
  deterministic blocks.
- Textract completion is simulated by directly calling
  ``textract_completion_handler.handler`` with a crafted SNS event; its
  send_task_success output is captured by a fake SFN client and merged
  with the state value exactly as the ASL would.
- Bedrock is replaced by ``StubExtractor`` with fixed pointers that
  pass ``verify`` on the default invoice schema.
- The session fixture provides an in-memory SQLite with the full schema.

Regression focus:

- **DeployH-20**: Arrival (and every non-parse stage) runs with
  ``async_parse=True`` but no ``task_token``; the dispatcher's
  ``validate_payload`` must accept this shape.
- **DeployH-21**: After ParseAsync resumes via send_task_success, the
  state value must carry every ``_REQUIRED_SCALAR``; the completion
  handler rebuilds the full payload from ``parse_pending.payload_snapshot``.
- **DeployH-22**: The completion handler's production path (no
  ``clients=...`` kwarg) must not ImportError on ``praj.io.checkpoints``.

Explicit non-goals:

- This test does NOT run the Recover branch (happy path only).
- It does NOT hit EnqueueReview (no human-review needed on this fixture).
- KMS signing of the evidence pack is not exercised (export_evidence
  currently writes the checkpoint only).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import pytest

from praj.data.models import Document, Extraction
from praj.engines.extraction import Pointer, StubExtractor
from praj.workflow.stages._checkpoint import InMemoryCheckpointStore, checkpoint_uri

# ---------------------------------------------------------------- fixtures


@dataclass
class _FakeCtx:
    invoked_function_arn: str = (
        "arn:aws:lambda:us-east-1:382876614179:function:praj-staging-app"
    )


class _StubTextract:
    """Minimal Textract stub: ``start_document_analysis`` returns a fixed
    JobId; ``get_document_analysis`` returns the blocks the test seeded."""

    def __init__(self, job_id: str = "tx-int-1") -> None:
        self.job_id = job_id
        self._blocks: list[dict[str, Any]] = []
        self.start_calls: list[dict[str, Any]] = []

    def seed_blocks(self, blocks: list[dict[str, Any]]) -> None:
        self._blocks = list(blocks)

    def start_document_analysis(self, **kw: Any) -> dict[str, Any]:
        self.start_calls.append(kw)
        return {"JobId": self.job_id}

    def get_document_analysis(self, **kw: Any) -> dict[str, Any]:
        return {"Blocks": [self._to_textract_block(b) for b in self._blocks]}

    @staticmethod
    def _to_textract_block(b: dict[str, Any]) -> dict[str, Any]:
        return {
            "Id": b["id"],
            "BlockType": b.get("kind", "LINE"),
            "Text": b.get("text", ""),
            "Page": b.get("page", 1),
            "Geometry": {"BoundingBox": {"Left": 0, "Top": 0, "Width": 0, "Height": 0}},
        }


class _FakeSfn:
    """Captures send_task_success / send_task_failure instead of calling AWS."""

    def __init__(self) -> None:
        self.task_successes: list[dict[str, Any]] = []
        self.task_failures: list[dict[str, Any]] = []

    def send_task_success(self, *, taskToken: str, output: str) -> dict[str, Any]:
        self.task_successes.append({"taskToken": taskToken, "output": output})
        return {}

    def send_task_failure(
        self, *, taskToken: str, error: str, cause: str
    ) -> dict[str, Any]:
        self.task_failures.append(
            {"taskToken": taskToken, "error": error, "cause": cause}
        )
        return {}


# Blocks that pass the default invoice schema's evidence_present + regex checks.
# Mirrors tests/e2e/test_pipeline.py::test_happy_path's shape.
_INVOICE_BLOCKS: list[dict[str, Any]] = [
    {"id": "b1", "page": 1, "bbox": [0, 0, 0, 0],
     "text": "Invoice No. INV-INT-9001", "kind": "LINE"},
    {"id": "b2", "page": 1, "bbox": [0, 0, 0, 0],
     "text": "INV-INT-9001", "kind": "LINE"},
    {"id": "b3", "page": 1, "bbox": [0, 0, 0, 0],
     "text": "Invoice Date 2026-12-01", "kind": "LINE"},
    {"id": "b4", "page": 1, "bbox": [0, 0, 0, 0],
     "text": "2026-12-01", "kind": "LINE"},
    {"id": "b5", "page": 1, "bbox": [0, 0, 0, 0],
     "text": "Vendor ACME Integration Ltd", "kind": "LINE"},
    {"id": "b6", "page": 1, "bbox": [0, 0, 0, 0],
     "text": "ACME Integration Ltd", "kind": "LINE"},
    {"id": "b7", "page": 1, "bbox": [0, 0, 0, 0],
     "text": "Total 4321.00", "kind": "LINE"},
    {"id": "b8", "page": 1, "bbox": [0, 0, 0, 0],
     "text": "4321.00", "kind": "LINE"},
]

_STUB_POINTERS = {
    "invoice_number": Pointer(block_ids=("b2",), join=None),
    "invoice_date":   Pointer(block_ids=("b4",), join=None),
    "vendor_name":    Pointer(block_ids=("b6",), join=None),
    "total_amount":   Pointer(block_ids=("b8",), join=None),
}


# ---------------------------------------------------------------- helpers


def _invoke_through_handler(
    stage: str,
    payload: dict[str, Any],
    ctx: _FakeCtx,
    *,
    top_level: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Call praj.lambda_handler.handler with an SFN invoke event shape.

    ``top_level`` lets the caller mirror SFN's $$.Task.Token injection,
    which the handler folds into the payload before dispatching."""
    from praj import lambda_handler

    event: dict[str, Any] = {"action": f"stage:{stage}", "payload": payload}
    if top_level:
        event.update(top_level)
    out = lambda_handler.handler(event, ctx)
    assert isinstance(out, dict), f"stage {stage} returned {type(out).__name__}"
    return out


def _make_build_deps(
    *, session: Any, store: InMemoryCheckpointStore,
    textract: _StubTextract, extractor: StubExtractor, bucket: str,
):
    """Factory for a monkeypatched ``build_deps`` that returns in-memory
    test deps keyed by stage_name. Mirrors praj.workflow.stage_deps.build_deps."""
    from praj.observability.ledger_store import InMemoryLedgerStore
    from praj.schemas import get_registry

    class _NoopCM:
        def __enter__(self): return session
        def __exit__(self, *_): return None

    def _fake_build_deps(stage_name: str, payload: dict[str, Any]) -> dict[str, Any]:
        reg = get_registry()
        tenant_id = payload.get("tenant_id") or ""
        kind = payload.get("kind") or "invoice"
        schema = (
            reg.get(tenant_id, kind) if reg.has(tenant_id, kind)
            else reg.get("__default__", kind)
        )
        deps: dict[str, Any] = {
            "session": session,
            "session_cm": _NoopCM(),
            "checkpoint_store": store,
            "ledger_store": InMemoryLedgerStore(),
            "ingest_bucket": bucket,
            "schema": schema,
            "file_hash": payload.get("file_hash"),
        }
        if stage_name == "parse":
            deps["textract_client"] = textract
            deps["textract_sns_topic_arn"] = "arn:aws:sns:us-east-1:111:praj-textract"
            deps["textract_role_arn"] = "arn:aws:iam::111:role/praj-textract"
        if stage_name in ("extract", "recover"):
            deps["extractor"] = extractor
        if stage_name == "enqueue_review":
            deps["callback_token"] = payload.get("callback_token")
        return deps

    return _fake_build_deps


# ---------------------------------------------------------------- tests


def test_happy_path_full_pipeline_through_lambda_handler(session, monkeypatch):
    """DeployH-20/21/22 regression guard. Drives Arrival -> ParseAsync ->
    textract-completion -> Classify -> Extract -> Verify -> Persist ->
    ExportEvidence through the real Lambda entrypoint with every external
    service mocked. If DeployH-20 regresses, Arrival raises
    ``StagePayloadError: task_token is required when async_parse=True``.
    If DeployH-21 regresses, Classify raises ``StagePayloadError: payload
    missing required scalars``. If DeployH-22 regresses, the completion
    handler ImportErrors on ``praj.io.checkpoints``."""

    bucket = "praj-int-ingest"
    store = InMemoryCheckpointStore()
    textract = _StubTextract(job_id="tx-int-1")
    textract.seed_blocks(_INVOICE_BLOCKS)
    sfn = _FakeSfn()
    extractor = StubExtractor(pointers=_STUB_POINTERS)

    monkeypatch.setenv("AWS_EXECUTION_ENV", "AWS_Lambda_python3.12")
    monkeypatch.setenv("PRAJ_INGEST_BUCKET", bucket)
    monkeypatch.setattr(
        "praj.workflow.stage_deps.build_deps",
        _make_build_deps(
            session=session, store=store, textract=textract,
            extractor=extractor, bucket=bucket,
        ),
    )

    # Initial payload as IngestLambda produces it (X13):
    # async_parse=True because the upload is a .pdf; task_token absent --
    # SFN only injects it at the ParseAsync state.
    initial = {
        "document_id": "d-int-happy",
        "tenant_id": "t1",
        "schema_version": 1,
        "kind": "invoice",
        "attempt_no": 1,
        "recovery_attempted": [],
        "non_human_attempts": 0,
        "source_uri": f"s3://{bucket}/uploads/t1/d-int-happy.pdf",
        "file_hash": "d" * 64,
        "async_parse": True,
    }
    ctx = _FakeCtx()

    # ---------- Arrival ----------
    # DeployH-20 bite-point: async_parse=True + no task_token = pre-fix abort.
    p = _invoke_through_handler("arrival", initial, ctx)
    assert p["stage_result"]["status"] == "ok"
    doc = session.get(Document, "d-int-happy")
    assert doc is not None, "arrival did not insert Document"
    assert doc.tenant_id == "t1"

    # ---------- ParseAsync (top-level task_token folded into payload) ----------
    task_token = "SFN-TASK-TOKEN-" + "x" * 80
    p_parse = _invoke_through_handler(
        "parse", p, ctx, top_level={"task_token": task_token}
    )
    assert p_parse["stage_result"]["status"] == "pending"
    assert p_parse["textract_job_id"] == "tx-int-1"
    assert textract.start_calls, "parse stage did not call start_document_analysis"

    pending_uri = checkpoint_uri(bucket, "t1", "d-int-happy", "parse_pending")
    pending_chk = store.get(pending_uri)
    assert pending_chk is not None
    assert pending_chk["task_token"] == task_token
    assert "payload_snapshot" in pending_chk, "DeployH-21: missing payload_snapshot"
    snapshot = pending_chk["payload_snapshot"]
    for required in ("document_id", "tenant_id", "schema_version", "kind",
                     "attempt_no", "recovery_attempted", "non_human_attempts",
                     "source_uri", "file_hash", "async_parse"):
        assert required in snapshot, f"snapshot missing {required!r}"

    # ---------- Textract completion (SNS -> send_task_success) ----------
    monkeypatch.setenv(
        "PRAJ_TEXTRACT_TOPIC_ARN", "arn:aws:sns:us-east-1:111:praj-textract"
    )
    from praj.workflow.textract_completion_handler import handler as tc_handler
    sns_event = {
        "Records": [{
            "Sns": {
                "TopicArn": "arn:aws:sns:us-east-1:111:praj-textract",
                "Message": json.dumps({
                    "JobTag": "t1:d-int-happy",
                    "JobId": "tx-int-1",
                    "Status": "SUCCEEDED",
                }),
            },
        }],
    }
    completion_out = tc_handler(sns_event, ctx, clients=(textract, sfn, store))
    assert completion_out.get("ok") is True
    assert len(sfn.task_successes) == 1, "completion handler did not call send_task_success"

    task_output = json.loads(sfn.task_successes[0]["output"])
    # DeployH-21 invariant: full StagePayload scalars restored from snapshot.
    for required in ("document_id", "tenant_id", "schema_version", "kind",
                     "attempt_no"):
        assert required in task_output, (
            f"DeployH-21: task_output missing required scalar {required!r}"
        )
    assert task_output["textract_job_id"] == "tx-int-1"
    assert task_output["block_count"] == len(_INVOICE_BLOCKS)
    assert "task_token" not in task_output, "task_token must not propagate past parse"

    parse_uri = checkpoint_uri(bucket, "t1", "d-int-happy", "parse")
    assert store.get(parse_uri) is not None
    assert store.get(parse_uri)["block_count"] == len(_INVOICE_BLOCKS)

    # ---------- Classify ----------
    p_classify = _invoke_through_handler("classify", task_output, ctx)
    assert p_classify["stage_result"]["status"] == "ok"

    # ---------- Extract ----------
    p_extract = _invoke_through_handler("extract", p_classify, ctx)
    assert p_extract["stage_result"]["status"] == "ok"

    # ---------- Verify ----------
    p_verify = _invoke_through_handler("verify", p_extract, ctx)
    assert p_verify["stage_result"]["status"] == "ok", (
        f"verify failed: {p_verify['stage_result']}"
    )

    # ---------- Persist ----------
    p_persist = _invoke_through_handler("persist", p_verify, ctx)
    assert p_persist["stage_result"]["status"] == "ok"
    session.flush()
    doc_final = session.get(Document, "d-int-happy")
    assert doc_final.status == "done", f"persist did not flip status: {doc_final.status}"
    extractions = session.query(Extraction).filter(
        Extraction.document_id == "d-int-happy"
    ).all()
    assert len(extractions) == 1
    assert extractions[0].accepted is True

    # ---------- ExportEvidence ----------
    p_export = _invoke_through_handler("export_evidence", p_persist, ctx)
    assert p_export["stage_result"]["status"] == "ok"
    evidence_uri = (
        f"s3://{bucket}/evidence/t1/d-int-happy/export_evidence.json"
    )
    evidence = store.get(evidence_uri)
    assert evidence is not None, "export_evidence did not write the evidence pack"
    assert evidence["document_id"] == "d-int-happy"
    assert evidence["tenant_id"] == "t1"
    assert evidence["values"]["invoice_number"] == "INV-INT-9001"
    assert evidence["values"]["total_amount"] == "4321.00"


def test_pre_deployh21_pending_checkpoint_still_terminates_cleanly(
    session, monkeypatch
):
    """Back-compat guard for in-flight pipelines straddling the DeployH-21
    deploy: a parse_pending without ``payload_snapshot`` must still let
    the completion handler finish and emit a slim task_success. The next
    state will fail validation (expected), but the SFN task token is
    delivered so the ASL Catch can route to a terminal state rather than
    hanging on the token."""
    bucket = "praj-int-ingest"
    store = InMemoryCheckpointStore()
    sfn = _FakeSfn()
    textract = _StubTextract(job_id="tx-legacy-1")
    textract.seed_blocks(_INVOICE_BLOCKS[:4])

    # Seed a pre-DeployH-21 parse_pending (no payload_snapshot key).
    from praj.data.tenancy import set_current_tenant
    from praj.workflow.stages import _checkpoint
    set_current_tenant("t1")
    _checkpoint.write(
        store, bucket,
        tenant_id="t1", document_id="d-legacy", stage="parse_pending",
        obj={
            "task_token": "legacy-token-" + "y" * 72,
            "textract_job_id": "tx-legacy-1",
            "tenant_id": "t1",
            "document_id": "d-legacy",
            "kind": "invoice",
            "started_at": "2026-11-30T00:00:00Z",
        },
    )

    monkeypatch.setenv(
        "PRAJ_TEXTRACT_TOPIC_ARN", "arn:aws:sns:us-east-1:111:praj-textract"
    )
    monkeypatch.setenv("PRAJ_INGEST_BUCKET", bucket)
    from praj.workflow.textract_completion_handler import handler as tc_handler
    sns_event = {
        "Records": [{
            "Sns": {
                "TopicArn": "arn:aws:sns:us-east-1:111:praj-textract",
                "Message": json.dumps({
                    "JobTag": "t1:d-legacy",
                    "JobId": "tx-legacy-1",
                    "Status": "SUCCEEDED",
                }),
            },
        }],
    }
    out = tc_handler(sns_event, _FakeCtx(), clients=(textract, sfn, store))
    assert out.get("ok") is True
    assert len(sfn.task_successes) == 1
    legacy_out = json.loads(sfn.task_successes[0]["output"])
    assert legacy_out["tenant_id"] == "t1"
    assert legacy_out["document_id"] == "d-legacy"
    assert legacy_out["stage_result"]["status"] == "ok"


def test_deployh22_production_path_does_not_importerror(monkeypatch):
    """DeployH-22 regression guard. The completion handler's
    ``_get_clients()`` previously imported ``praj.io.checkpoints`` which
    does not exist; the production Lambda path (``clients=None``) would
    ImportError on every invoke. We cannot instantiate real boto3 clients
    in a unit test, but we can shim ``boto3`` to a stub factory and call
    ``_get_clients`` directly."""
    import sys
    import types

    sys.modules.pop("praj.workflow.textract_completion_handler", None)
    fake_boto3 = types.SimpleNamespace(client=lambda name: object())
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    monkeypatch.setenv("PRAJ_INGEST_BUCKET", "praj-int-ingest")
    # Ensure the re-imported module we're about to create doesn't leak to
    # subsequent tests still holding the fake boto3 reference in a closure.
    monkeypatch.delitem(
        sys.modules, "praj.workflow.textract_completion_handler", raising=False
    )

    from praj.workflow.textract_completion_handler import _get_clients

    try:
        clients = _get_clients()
    except ImportError as exc:
        pytest.fail(f"DeployH-22 regressed: {exc}")
    assert len(clients) == 3
