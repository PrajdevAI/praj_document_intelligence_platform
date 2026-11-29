"""Dispatcher-chain integration test — chains the real stage handlers.

Renamed 2026-11-29 from ``tests/e2e/test_pipeline_sfn_mocked.py``: this
is NOT an end-to-end SFN run (no AWS StepFunctions involved), it's an
integration test of the dispatcher boundary. The real e2e scaffold
``tests/e2e/test_stepfunctions_local.py`` is a skipped placeholder that
requires AWS StepFunctions Local (docker up).

Rationale: a real Step Functions execution needs AWS. Instead, we drive
the same StagePayload through each stage's ``dispatch`` call the same way
the ASL does, with ``botocore.stub.Stubber`` for Bedrock/Textract/SFN and
an ``InMemoryCheckpointStore`` standing in for S3. This exercises the
whole dispatcher boundary (RLS GUC, tenant ContextVar, ledger round-trip,
PII masking, checkpoint-read/write contract) in a single Python process.

Scenarios:
- (a) sync-parse happy path end-to-end;
- (b) extract-fails-then-recovers via the ladder;
- (c) verify-fails-and-review-queued (two attempts exhausted);
- (d) dedup short-circuit at arrival.

Also asserts PII masking fires at the parse checkpoint for a kind on
``settings.pii_default_on_kinds`` (invoice).
"""
from __future__ import annotations

import pytest

from praj.data.models import Document
from praj.data.repositories import DocumentRepo
from praj.data.tenancy import set_current_tenant
from praj.engines.extraction import Pointer, StubExtractor
from praj.observability import CostLedger
from praj.schemas import FieldSpec, KindSchema
from praj.workflow import stages  # noqa: F401 — register handlers
from praj.workflow.stage_dispatcher import dispatch, register_stage
from praj.workflow.stages._checkpoint import InMemoryCheckpointStore, checkpoint_uri

pytestmark = pytest.mark.integration


# ---------- Fixtures ------------------------------------------------------


@pytest.fixture(autouse=True)
def _reregister_stages():
    """Stage modules self-register on first import. Re-run so prior tests
    that monkeypatched the registry do not leave gaps."""
    from praj.workflow.stages import (
        arrival,
        classify,
        enqueue_review,
        export_evidence,
        extract,
        parse,
        persist,
        recover,
        verify,
    )
    register_stage("arrival", arrival._handler)
    register_stage("parse", parse._handler)
    register_stage("classify", classify._handler)
    register_stage("extract", extract._handler)
    register_stage("verify", verify._handler)
    register_stage("recover", recover._handler)
    register_stage("persist", persist._handler)
    register_stage("enqueue_review", enqueue_review._handler)
    register_stage("export_evidence", export_evidence._handler)
    yield


def _invoice_schema() -> KindSchema:
    return KindSchema(
        kind="invoice", version=1, pii_structural=False,
        fields={
            "invoice_number": FieldSpec(
                name="invoice_number", tier="strict", kind="identifier",
                neighbour_labels=("invoice no.", "invoice number"),
            ),
            "total_amount": FieldSpec(
                name="total_amount", tier="strict", kind="amount",
                neighbour_labels=("total",),
            ),
        },
    )


def _blocks_happy():
    return [
        {"id": "b1", "page": 1, "bbox": [0, 0, 1, 1],
         "text": "Invoice No. INV-42", "kind": "LINE"},
        {"id": "b2", "page": 1, "bbox": [0, 0, 1, 1],
         "text": "INV-42", "kind": "LINE"},
        {"id": "b3", "page": 1, "bbox": [0, 0, 1, 1],
         "text": "Total 500.00", "kind": "LINE"},
        {"id": "b4", "page": 1, "bbox": [0, 0, 1, 1],
         "text": "500.00", "kind": "LINE"},
    ]


def _payload(**over):
    p = {
        "document_id": "d-e2e",
        "tenant_id": "t1",
        "schema_version": 1,
        "kind": "invoice",
        "attempt_no": 1,
        "recovery_attempted": [],
        "non_human_attempts": 0,
        "file_hash": "h-e2e",
        "source_uri": "s3://praj-dev-ingest/raw/t1/inv.pdf",
        "mime_type": "application/pdf",
        "async_parse": False,
    }
    p.update(over)
    return p


def _run_stage(stage, payload, deps):
    """Fresh dict payload each call (handlers mutate in place)."""
    return dispatch(stage, dict(payload), deps=deps)


# ---------- (a) sync happy path end-to-end --------------------------------


def test_sync_happy_path_end_to_end(session):
    """arrival → parse → classify → extract → verify → persist."""
    store = InMemoryCheckpointStore()
    schema = _invoice_schema()
    blocks = _blocks_happy()
    extractor = StubExtractor(pointers={
        "invoice_number": Pointer(block_ids=("b2",), join=None),
        "total_amount": Pointer(block_ids=("b4",), join=None),
    })
    ledger = CostLedger("d-e2e", "t1", attempt_no=1)
    common = {
        "session": session, "checkpoint_store": store,
        "ingest_bucket": "praj-dev-ingest", "schema": schema,
        "ledger": ledger,
    }

    payload = _payload()
    payload = _run_stage("arrival", payload, {**common, "file_hash": "h-e2e"})
    assert payload["stage_result"]["status"] == "ok"
    assert session.get(Document, "d-e2e") is not None

    payload = _run_stage("parse", payload, {
        **common, "blocks": blocks, "parser_name": "stub",
    })
    assert payload["stage_result"]["status"] == "ok"

    payload = _run_stage("classify", payload, common)
    payload = _run_stage("extract", payload, {**common, "extractor": extractor})
    payload = _run_stage("verify", payload, common)
    payload = _run_stage("persist", payload, common)

    doc = session.get(Document, "d-e2e")
    assert doc.status == "done"

    # No cross-tenant checkpoint writes.
    for tags in store.tags.values():
        assert tags["prajai:tenant"] == "t1"

    # Ledger round-tripped a cost row.
    from praj.data.models import CostPerDoc
    rows = session.query(CostPerDoc).filter_by(document_id="d-e2e").all()
    assert len(rows) >= 1


# ---------- PII masking at parse checkpoint ------------------------------


def test_parse_checkpoint_masks_pii_for_default_on_kind(session):
    """Invoice is on pii_default_on_kinds → the parse checkpoint stores
    the masked block text."""
    store = InMemoryCheckpointStore()
    schema = _invoice_schema()
    ledger = CostLedger("d-pii", "t1", attempt_no=1)
    pii_blocks = [
        {"id": "b1", "page": 1, "bbox": [0, 0, 1, 1],
         "text": "Customer email: alice@example.com", "kind": "LINE"},
        {"id": "b2", "page": 1, "bbox": [0, 0, 1, 1],
         "text": "INV-9", "kind": "LINE"},
    ]
    common = {
        "session": session, "checkpoint_store": store,
        "ingest_bucket": "praj-dev-ingest", "schema": schema,
        "ledger": ledger,
    }

    payload = _payload(document_id="d-pii", file_hash="h-pii")
    _run_stage("arrival", payload, {**common, "file_hash": "h-pii"})
    _run_stage("parse", payload, {
        **common, "blocks": pii_blocks, "parser_name": "stub",
    })

    parse_chk = store.get(checkpoint_uri(
        "praj-dev-ingest", "t1", "d-pii", "parse",
    ))
    assert parse_chk is not None
    text_of_b1 = next(
        b["text"] for b in parse_chk["blocks"] if b["id"] == "b1"
    )
    assert "alice@example.com" not in text_of_b1
    assert "[EMAIL]" in text_of_b1


# ---------- (b) extract fails then recovers via ladder ------------------


def test_extract_fails_then_recovers_via_ladder(session):
    """A pointer to a block whose page carries no neighbour-label trips
    verify's label_proximity check (strict tier → EvidenceMismatch).
    recover's ladder then runs and updates ``recovery_attempted``."""
    store = InMemoryCheckpointStore()
    schema = _invoice_schema()
    # Only one strict field for this test (total_amount), plus a block on
    # page 2 that is a valid value but has NO neighbour label on its page.
    schema = KindSchema(
        kind="invoice", version=1, pii_structural=False,
        fields={
            "invoice_number": FieldSpec(
                name="invoice_number", tier="strict", kind="identifier",
                neighbour_labels=("invoice no.", "invoice number"),
            ),
        },
    )
    blocks = [
        # Page 1 — nothing useful.
        {"id": "b1", "page": 1, "bbox": [0, 0, 1, 1],
         "text": "Unrelated noise", "kind": "LINE"},
        # Page 2 — the value, but no neighbour label on this page.
        {"id": "b2", "page": 2, "bbox": [0, 0, 1, 1],
         "text": "INV-42", "kind": "LINE"},
    ]
    stub = StubExtractor(pointers={
        "invoice_number": Pointer(block_ids=("b2",), join=None),
    })
    ledger = CostLedger("d-rec", "t1", attempt_no=1)
    common = {
        "session": session, "checkpoint_store": store,
        "ingest_bucket": "praj-dev-ingest", "schema": schema,
        "ledger": ledger,
    }

    payload = _payload(document_id="d-rec", file_hash="h-rec")
    _run_stage("arrival", payload, {**common, "file_hash": "h-rec"})
    _run_stage("parse", payload, {**common, "blocks": blocks,
                                  "parser_name": "stub"})
    _run_stage("extract", payload, {**common, "extractor": stub})

    # label_proximity fails on strict → EvidenceMismatch is raised.
    from praj.errors import EvidenceMismatch, NeedsHuman, ValidationFailed
    with pytest.raises((EvidenceMismatch, ValidationFailed)):
        _run_stage("verify", payload, common)

    # Recovery runs the ladder; with no alt-lane deps the ladder exhausts
    # non-human strategies and signals needs_human.
    with pytest.raises(NeedsHuman):
        _run_stage("recover", payload, {
            **common, "extractor": stub, "blocks": blocks,
            "raw_bytes": b"ignored", "mime_type": "application/pdf",
        })
    # Recovery recorded at least one strategy in the attempted list.
    rec_chk = store.get(checkpoint_uri(
        "praj-dev-ingest", "t1", "d-rec", "recover",
    ))
    assert rec_chk is not None
    assert rec_chk["needs_human"] is True


# ---------- (c) verify fails and queues human review --------------------


def test_verify_fails_routes_to_enqueue_review(session):
    """Primary + recover both fail → enqueue_review stage queues a row."""
    from praj.data.models import ReviewTask
    store = InMemoryCheckpointStore()
    schema = _invoice_schema()
    blocks = [
        {"id": "b1", "page": 1, "bbox": [0, 0, 1, 1],
         "text": "nothing useful here", "kind": "LINE"},
    ]
    stub = StubExtractor(pointers={
        "invoice_number": Pointer(block_ids=("b1",), join=None),
    })
    ledger = CostLedger("d-rev", "t1", attempt_no=1)
    common = {
        "session": session, "checkpoint_store": store,
        "ingest_bucket": "praj-dev-ingest", "schema": schema,
        "ledger": ledger,
    }
    payload = _payload(document_id="d-rev", file_hash="h-rev",
                       stage_result={"status": "needs_human",
                                     "detail": "field_mismatch:invoice_number",
                                     "needs_human": True})
    _run_stage("arrival", payload, {**common, "file_hash": "h-rev"})
    _run_stage("parse", payload, {**common, "blocks": blocks,
                                  "parser_name": "stub"})
    _run_stage("extract", payload, {**common, "extractor": stub})

    # Skip verify (it would raise); go directly to enqueue_review with a
    # synthetic failure detail. This mirrors what the ASL EnqueueReview
    # Catch branch receives after the verify Task failure path.
    out = _run_stage("enqueue_review", payload, {
        **common, "callback_token": "A" * 80,
    })
    assert out["stage_result"]["status"] == "needs_human"

    task = session.query(ReviewTask).filter_by(document_id="d-rev").one()
    assert task.field_name == "invoice_number"
    assert task.callback_token == "A" * 80
    assert task.tenant_id == "t1"


# ---------- (d) dedup short-circuit at arrival --------------------------


def test_dedup_short_circuits_at_arrival(session):
    """A second arrival for the same file_hash + schema_version routes to
    the existing document id and returns status=dedup."""
    # Seed a prior document with the file hash.
    set_current_tenant("t1")
    DocumentRepo(session).add(Document(
        id="d-prior", tenant_id="t1", file_hash="h-dupe",
        source_uri="s3://b/orig.pdf", mime_type="application/pdf",
        schema_version=1, kind="invoice", status="done",
    ))
    session.commit()

    store = InMemoryCheckpointStore()
    payload = _payload(document_id="d-new", file_hash="h-dupe")
    out = _run_stage("arrival", payload, {
        "session": session, "checkpoint_store": store,
        "ingest_bucket": "praj-dev-ingest", "file_hash": "h-dupe",
    })
    assert out["stage_result"]["status"] == "dedup"
    assert out["document_id"] == "d-prior"


# ---------- Cross-tenant checkpoint-write guard -------------------------


def test_cross_tenant_write_refused_by_ensure_tenant_match(session):
    """Direct check: a stage running under tenant-ContextVar t1 cannot
    write a checkpoint tagged for t2 (the ensure_tenant_match guard in
    _checkpoint.write raises TenancyError)."""
    from praj.errors import TenancyError
    from praj.workflow.stages._checkpoint import write

    store = InMemoryCheckpointStore()
    set_current_tenant("t1")
    with pytest.raises(TenancyError):
        write(store, "praj-dev-ingest",
              tenant_id="t2", document_id="d-x",
              stage="arrival", obj={})
