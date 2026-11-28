"""Second hardening pass — fixes for 9 remaining Critical + 18 remaining
High findings from the 2026-11-28 EGM swarm.

Covers:
- X2 — ``LedgerStore`` round-trip + dispatcher hydration/dehydration + D2
  pre-flight sees prior stage's cost.
- X12 — RawLayer/Extraction/Correction/LabeledFile upsert by key.
- X15 — arrival stage inserts the Document row on the non-dedup branch.
- Textract completion handler retry-safety (TaskDoesNotExist swallowed)
  and parse_pending deletion on success.
- Reviewer callback resiliency — callback_retries + callback_last_error
  populated when send_task_success fails.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from praj.data.models import (
    Correction,
    Document,
    Extraction,
    LabeledFile,
    RawLayer,
    ReviewTask,
)
from praj.data.repositories import (
    CorrectionRepo,
    DocumentRepo,
    ExtractionRepo,
    LabeledFileRepo,
    RawLayerRepo,
)
from praj.data.tenancy import set_current_tenant
from praj.observability import CostLedger
from praj.observability.ledger_store import InMemoryLedgerStore, S3LedgerStore
from praj.workflow.stage_dispatcher import (
    _reset_registry_for_tests,
    dispatch,
    register_stage,
)
from praj.workflow.stages._checkpoint import InMemoryCheckpointStore


# ---------- X2 — ledger S3 round-trip -----------------------------------


def _payload(**over):
    p = {
        "document_id": "d-ledger",
        "tenant_id": "t1",
        "schema_version": 1,
        "kind": "invoice",
        "attempt_no": 1,
        "recovery_attempted": [],
        "non_human_attempts": 0,
        "cost_ledger_ref": "s3://praj-dev/checkpoints/t1/d-ledger/ledger.json",
    }
    p.update(over)
    return p


@pytest.fixture(autouse=True)
def _reset_registry():
    _reset_registry_for_tests()
    yield
    _reset_registry_for_tests()


def test_ledger_store_round_trip():
    store = InMemoryLedgerStore()
    uri = "s3://b/checkpoints/t1/d-1/ledger.json"
    assert store.load(uri) == []  # NoSuchKey -> empty
    store.save(uri, [{"stage": "parse", "cost_cents": 5}])
    assert store.load(uri) == [{"stage": "parse", "cost_cents": 5}]


def test_s3_ledger_store_nosuchkey_returns_empty():
    class _Boom:
        def get_object(self, Bucket, Key):
            raise RuntimeError("NoSuchKey: object does not exist")

        def put_object(self, **kw):  # unused here
            pass

    store = S3LedgerStore(_Boom())
    assert store.load("s3://b/checkpoints/t1/d/ledger.json") == []


def test_dispatcher_hydrates_ledger_from_store():
    captured = {}
    ledger_store = InMemoryLedgerStore()
    ledger_store.save(
        "s3://praj-dev/checkpoints/t1/d-ledger/ledger.json",
        [{"stage": "parse", "cost_cents": 7}],
    )

    def _stub(payload, deps):
        captured["ledger_total"] = deps["ledger"].total_cents
        deps["ledger"].add("extract", cost_cents=3)
        return payload

    register_stage("parse", _stub)
    dispatch("parse", _payload(), deps={"ledger_store": ledger_store})
    # Entry — the ledger saw the prior run's 7c.
    assert captured["ledger_total"] == 7
    # Exit — the dispatcher wrote the merged ledger back.
    entries = ledger_store.load("s3://praj-dev/checkpoints/t1/d-ledger/ledger.json")
    stages = {e["stage"]: e["cost_cents"] for e in entries}
    assert stages == {"parse": 7, "extract": 3}


def test_d2_pre_flight_sees_prior_stage_cost():
    """Verify D2 pre-flight uses the hydrated running total — a 45c prior
    spend plus a 20c estimate trips the 50c cap even though the current
    stage has not run yet."""
    ledger_store = InMemoryLedgerStore()
    ledger_store.save(
        "s3://praj-dev/checkpoints/t1/d-ledger/ledger.json",
        [{"stage": "parse", "cost_cents": 45}],
    )
    seen = {}

    def _stub(payload, deps):
        ledger = deps["ledger"]
        seen["would_exceed"] = ledger.would_exceed(20, 50)
        return payload

    register_stage("extract", _stub)
    dispatch("extract", _payload(), deps={"ledger_store": ledger_store})
    assert seen["would_exceed"] is True


# ---------- X12 — 4 repos upsert ---------------------------------------


def _seed_doc(session, doc_id: str = "d-x"):
    doc = Document(
        id=doc_id, tenant_id="t1", file_hash="h", source_uri="s",
        mime_type="application/pdf", schema_version=1, status="received",
    )
    return DocumentRepo(session).add(doc)


def test_raw_layer_upsert_overwrites_same_parser(session):
    _seed_doc(session, "d-r")
    repo = RawLayerRepo(session)
    first = repo.add(RawLayer(
        document_id="d-r", tenant_id="t1", parser="pdfplumber",
        blocks=[{"id": "b1"}],
    ))
    second = repo.add(RawLayer(
        document_id="d-r", tenant_id="t1", parser="pdfplumber",
        blocks=[{"id": "b2"}, {"id": "b3"}],
    ))
    assert first.id == second.id
    assert len(second.blocks) == 2


def test_extraction_upsert_accepted_only(session):
    _seed_doc(session, "d-e")
    repo = ExtractionRepo(session)
    first = repo.add(Extraction(
        document_id="d-e", tenant_id="t1", model_id="m", prompt_version="v",
        record={"a": 1}, accepted=True, attempt_no=1,
    ))
    second = repo.add(Extraction(
        document_id="d-e", tenant_id="t1", model_id="m", prompt_version="v2",
        record={"a": 2}, accepted=True, attempt_no=1,
    ))
    assert first.id == second.id
    assert second.record == {"a": 2}
    assert second.prompt_version == "v2"


def test_correction_upsert_by_review_task(session):
    _seed_doc(session, "d-c")
    repo = CorrectionRepo(session)
    first = repo.add(Correction(
        document_id="d-c", tenant_id="t1", field_name="total",
        before_value="1", after_value="2", reviewer_id="u",
        reviewer_role="senior", layout_fingerprint="lf",
        uncalibrated=False, review_task_id="rt-1",
    ))
    second = repo.add(Correction(
        document_id="d-c", tenant_id="t1", field_name="total",
        before_value="1", after_value="3", reviewer_id="u",
        reviewer_role="senior", layout_fingerprint="lf",
        uncalibrated=False, review_task_id="rt-1",
    ))
    assert first.id == second.id
    assert second.after_value == "3"


def test_labeled_file_upsert_by_document(session):
    repo = LabeledFileRepo(session)
    first = repo.add(LabeledFile(
        tenant_id="t1", file_hash="h1", kind="invoice",
        split="train", labeler_a="a1", document_id="d-l",
    ))
    second = repo.add(LabeledFile(
        tenant_id="t1", file_hash="h2", kind="invoice",
        split="test", labeler_a="a2", document_id="d-l",
    ))
    assert first.id == second.id
    assert second.split == "test"
    assert second.labeler_a == "a2"


# ---------- X15 — arrival inserts Document row --------------------------


def test_arrival_inserts_document_row_on_fresh_file(session):
    from praj.workflow.stages import arrival  # registers handler
    register_stage("arrival", arrival._handler)
    store = InMemoryCheckpointStore()
    out = dispatch(
        "arrival",
        _payload(
            document_id="d-new", file_hash="h-new",
            source_uri="s3://b/t1/raw.pdf", mime_type="application/pdf",
        ),
        deps={
            "session": session, "checkpoint_store": store, "ingest_bucket": "b",
            "file_hash": "h-new",
        },
    )
    assert out["stage_result"]["status"] == "ok"
    doc = DocumentRepo(session).get("d-new")
    assert doc is not None
    assert doc.schema_version == 1
    assert doc.kind == "invoice"
    assert doc.source_uri == "s3://b/t1/raw.pdf"


# ---------- Textract completion retry-safety ----------------------------


class _StubTextract:
    def get_document_analysis(self, **kw):
        return {"Blocks": []}


class _FlakySfn:
    def __init__(self, raise_on_success: bool = False):
        self.raise_on_success = raise_on_success
        self.success_calls: list = []
        self.failure_calls: list = []

    def send_task_success(self, **kw):
        self.success_calls.append(kw)
        if self.raise_on_success:
            class _E(Exception):
                pass
            _E.__name__ = "TaskDoesNotExist"
            raise _E("task already completed")

    def send_task_failure(self, **kw):
        self.failure_calls.append(kw)


def test_completion_handler_swallows_task_does_not_exist():
    from praj.data.tenancy import set_current_tenant
    from praj.workflow import textract_completion_handler as tch
    from praj.workflow.stages import _checkpoint

    store = InMemoryCheckpointStore()
    set_current_tenant("t1")
    _checkpoint.write(
        store, "praj-ingest-dev",
        tenant_id="t1", document_id="d-x", stage="parse_pending",
        obj={"task_token": "tok", "textract_job_id": "j1",
             "tenant_id": "t1", "document_id": "d-x", "started_at": "now"},
    )
    set_current_tenant(None)

    import os
    os.environ["PRAJ_INGEST_BUCKET"] = "praj-ingest-dev"
    event = {"Records": [{"Sns": {"Message": json.dumps({
        "JobId": "j1", "Status": "SUCCEEDED", "JobTag": "t1:d-x",
    })}}]}
    sfn = _FlakySfn(raise_on_success=True)
    # Should NOT raise — the handler swallows TaskDoesNotExist.
    result = tch.handler(event, None, clients=(_StubTextract(), sfn, store))
    assert result["ok"] is True
    assert len(sfn.success_calls) == 1


def test_completion_handler_deletes_parse_pending_on_success():
    from praj.data.tenancy import set_current_tenant
    from praj.workflow import textract_completion_handler as tch
    from praj.workflow.stages import _checkpoint
    from praj.workflow.stages._checkpoint import checkpoint_uri

    store = InMemoryCheckpointStore()
    set_current_tenant("t1")
    _checkpoint.write(
        store, "praj-ingest-dev",
        tenant_id="t1", document_id="d-y", stage="parse_pending",
        obj={"task_token": "tok", "textract_job_id": "j2",
             "tenant_id": "t1", "document_id": "d-y", "started_at": "now"},
    )
    set_current_tenant(None)
    pending_uri = checkpoint_uri("praj-ingest-dev", "t1", "d-y", "parse_pending")
    assert pending_uri in store._data

    import os
    os.environ["PRAJ_INGEST_BUCKET"] = "praj-ingest-dev"
    event = {"Records": [{"Sns": {"Message": json.dumps({
        "JobId": "j2", "Status": "SUCCEEDED", "JobTag": "t1:d-y",
    })}}]}
    sfn = _FlakySfn()
    tch.handler(event, None, clients=(_StubTextract(), sfn, store))
    assert pending_uri not in store._data


def test_completion_handler_output_is_slim():
    """H — completion handler must send a <262KB output (checkpoint_uri
    reference, not full blocks)."""
    from praj.data.tenancy import set_current_tenant
    from praj.workflow import textract_completion_handler as tch
    from praj.workflow.stages import _checkpoint

    store = InMemoryCheckpointStore()
    set_current_tenant("t1")
    _checkpoint.write(
        store, "praj-ingest-dev",
        tenant_id="t1", document_id="d-z", stage="parse_pending",
        obj={"task_token": "tok", "textract_job_id": "j3",
             "tenant_id": "t1", "document_id": "d-z", "started_at": "now"},
    )
    set_current_tenant(None)

    import os
    os.environ["PRAJ_INGEST_BUCKET"] = "praj-ingest-dev"
    event = {"Records": [{"Sns": {"Message": json.dumps({
        "JobId": "j3", "Status": "SUCCEEDED", "JobTag": "t1:d-z",
    })}}]}
    sfn = _FlakySfn()
    tch.handler(event, None, clients=(_StubTextract(), sfn, store))
    sent_output = sfn.success_calls[0]["output"]
    parsed = json.loads(sent_output)
    assert "checkpoint_uri" in parsed
    assert "blocks" not in parsed  # no inline blocks


# ---------- Review callback resiliency columns --------------------------


def test_review_task_has_callback_resiliency_columns(session):
    """H — ReviewTask has callback_last_error + callback_retries columns."""
    _seed_doc(session, "d-rc")
    task = ReviewTask(
        id="rt-rc", document_id="d-rc", tenant_id="t1", field_name="f",
        tier="relaxed", callback_token="tok",
        callback_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        status="pending",
    )
    session.add(task)
    session.flush()
    stored = session.get(ReviewTask, "rt-rc")
    assert stored.callback_retries == 0
    assert stored.callback_last_error is None
    stored.callback_retries = 2
    stored.callback_last_error = "AccessDenied"
    session.flush()
    again = session.get(ReviewTask, "rt-rc")
    assert again.callback_retries == 2
    assert again.callback_last_error == "AccessDenied"
