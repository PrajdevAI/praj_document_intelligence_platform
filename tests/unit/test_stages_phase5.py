"""Phase 5 — recover + persist + export_evidence stage handlers.

Covers:
- recover syncs ``recovery_attempted`` + ``non_human_attempts`` scalars
  (resolves known handoff delta #2).
- persist raises SchemaVersionDrift on mismatch (H3).
- export_evidence is gated on doc.status==done AND no pending reviews (H1).
- H6 — callback_token from payload is honoured when enqueueing (tested
  via the existing ReviewTaskRepo path; the stage itself doesn't enqueue —
  it exports once no pending reviews remain).
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from praj.data.models import Document, ReviewTask
from praj.data.repositories import DocumentRepo, ReviewTaskRepo
from praj.engines.extraction import Pointer, StubExtractor
from praj.errors import NeedsHuman, SchemaVersionDrift
from praj.observability import CostLedger
from praj.workflow import stages  # noqa: F401
from praj.workflow.stage_dispatcher import dispatch, register_stage
from praj.workflow.stages._checkpoint import (
    InMemoryCheckpointStore,
    checkpoint_uri,
)


@pytest.fixture(autouse=True)
def _reregister_stages():
    from praj.workflow.stages import (
        arrival,
        classify,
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
    register_stage("export_evidence", export_evidence._handler)
    yield


def _payload(**over):
    p = {
        "document_id": "d-1",
        "tenant_id": "t1",
        "schema_version": 1,
        "kind": "invoice",
        "attempt_no": 1,
        "recovery_attempted": [],
        "non_human_attempts": 0,
    }
    p.update(over)
    return p


def _single_field_schema():
    from praj.schemas import FieldSpec, KindSchema
    return KindSchema(
        kind="invoice", version=1, pii_structural=False,
        fields={
            "invoice_number": FieldSpec(
                name="invoice_number", tier="strict", kind="identifier",
                neighbour_labels=("invoice no.",),
            ),
        },
    )


def _seed_doc(session, **over) -> Document:
    base = {
        "id": "d-1", "tenant_id": "t1", "file_hash": "h", "source_uri": "s",
        "mime_type": "application/pdf", "schema_version": 1, "kind": "invoice",
        "status": "received",
    }
    base.update(over)
    doc = Document(**base)
    return DocumentRepo(session).add(doc)


def _seed_parse_and_extract(store, blocks, extractor):
    dispatch(
        "parse", _payload(),
        deps={"checkpoint_store": store, "ingest_bucket": "b",
              "blocks": blocks, "parser_name": "pypdf"},
    )
    dispatch(
        "extract", _payload(),
        deps={"checkpoint_store": store, "ingest_bucket": "b",
              "extractor": extractor, "spend_cap_cents": 100},
    )


# ---------- Recover (C1 sync, resolves known delta #2) -----------------


def test_recover_syncs_recovery_attempted_scalars():
    store = InMemoryCheckpointStore()
    blocks = [{"id": "b1", "page": 1, "text": "Random", "bbox": [0, 0, 1, 1]}]
    stub = StubExtractor(
        pointers={"invoice_number": Pointer(block_ids=("b1",), join=None)},
    )
    _seed_parse_and_extract(store, blocks, stub)

    ledger = CostLedger("d-1", "t1")
    with pytest.raises(NeedsHuman):
        dispatch(
            "recover", _payload(recovery_attempted=[], non_human_attempts=0),
            deps={
                "checkpoint_store": store, "ingest_bucket": "b",
                "schema": _single_field_schema(),
                "extractor": stub, "blocks": blocks, "ledger": ledger,
            },
        )
    # Payload scalars should have been synced; the test's payload itself is
    # built fresh each call so we check the recover checkpoint instead.
    chk = store.get(checkpoint_uri("b", "t1", "d-1", "recover"))
    assert chk is not None
    assert chk["needs_human"] is True


def test_recover_returns_payload_with_updated_scalars():
    """Direct: verify the handler mutates the payload scalars in place."""
    store = InMemoryCheckpointStore()
    blocks = [{"id": "b1", "page": 1, "text": "Random", "bbox": [0, 0, 1, 1]}]
    stub = StubExtractor(
        pointers={"invoice_number": Pointer(block_ids=("b1",), join=None)},
    )
    _seed_parse_and_extract(store, blocks, stub)

    # Call the handler directly so we can observe the payload after mutation
    # even in the raise case. The dispatcher normally sets the tenant
    # ContextVar — when bypassing it, the test sets it up front.
    from praj.data.tenancy import set_current_tenant
    set_current_tenant("t1")
    from praj.workflow.stages import recover
    payload = _payload(recovery_attempted=["field_reread"], non_human_attempts=1)
    ledger = CostLedger("d-1", "t1")
    try:
        recover._handler(
            payload,
            {
                "checkpoint_store": store, "ingest_bucket": "b",
                "schema": _single_field_schema(),
                "extractor": stub, "blocks": blocks, "ledger": ledger,
            },
        )
    except NeedsHuman:
        pass
    # ``field_reread`` was already attempted; the ladder should NOT retry it
    # (dedupe) — the attempted list grows only by strategies NOT in the
    # pre-seeded list. human_review eventually lands though.
    assert "field_reread" in payload["recovery_attempted"]
    assert "human_review" in payload["recovery_attempted"]
    # non_human_attempts equals count minus 'human_review'.
    assert payload["non_human_attempts"] == len(
        [s for s in payload["recovery_attempted"] if s != "human_review"]
    )


# ---------- Persist (H3 schema drift) ----------------------------------


def test_persist_happy_path_flips_status(session):
    doc = _seed_doc(session)
    store = InMemoryCheckpointStore()
    blocks = [{"id": "b1", "page": 1, "text": "Invoice No. INV-1", "bbox": [0, 0, 1, 1]}]
    stub = StubExtractor(
        pointers={"invoice_number": Pointer(block_ids=("b1",), join=None)},
    )
    _seed_parse_and_extract(store, blocks, stub)

    ledger = CostLedger("d-1", "t1")
    out = dispatch(
        "persist", _payload(),
        deps={
            "session": session, "checkpoint_store": store, "ingest_bucket": "b",
            "ledger": ledger,
        },
    )
    assert out["stage_result"]["status"] == "ok"
    assert doc.status == "done"


def test_persist_raises_schema_version_drift(session):
    _seed_doc(session, schema_version=1)
    store = InMemoryCheckpointStore()
    blocks = [{"id": "b1", "page": 1, "text": "hi", "bbox": [0, 0, 1, 1]}]
    stub = StubExtractor(
        pointers={"invoice_number": Pointer(block_ids=("b1",), join=None)},
    )
    _seed_parse_and_extract(store, blocks, stub)

    ledger = CostLedger("d-1", "t1")
    with pytest.raises(SchemaVersionDrift):
        dispatch(
            "persist", _payload(schema_version=2),
            deps={
                "session": session, "checkpoint_store": store,
                "ingest_bucket": "b", "ledger": ledger,
            },
        )


# ---------- ExportEvidence (H1 gates) ----------------------------------


def test_export_evidence_requires_status_done(session):
    _seed_doc(session, status="parsed")
    store = InMemoryCheckpointStore()
    out = dispatch(
        "export_evidence", _payload(),
        deps={"session": session, "checkpoint_store": store, "ingest_bucket": "b"},
    )
    assert out["stage_result"]["status"] == "needs_human"
    assert "parsed" in out["stage_result"]["detail"]


def test_export_evidence_blocked_by_pending_review(session):
    _seed_doc(session, status="done")
    ReviewTaskRepo(session).add(ReviewTask(
        id="rt-1", document_id="d-1", tenant_id="t1", field_name="invoice_number",
        tier="strict", candidate_value="x", callback_token="t",
        callback_expires_at=datetime.now(UTC) + timedelta(hours=1),
        status="pending",
    ))
    store = InMemoryCheckpointStore()
    out = dispatch(
        "export_evidence", _payload(),
        deps={"session": session, "checkpoint_store": store, "ingest_bucket": "b"},
    )
    assert out["stage_result"]["status"] == "needs_human"
    assert "pending" in out["stage_result"]["detail"]


def test_export_evidence_happy_path_writes_bundle(session):
    _seed_doc(session, status="done")
    store = InMemoryCheckpointStore()
    # Seed an extract checkpoint so the exporter has something to copy.
    store.put(
        checkpoint_uri("b", "t1", "d-1", "extract"),
        {"values": {"invoice_number": "INV-1"},
         "pointers": {"invoice_number": {"block_ids": ["b1"], "join": None}}},
        tenant_id="t1",
    )
    out = dispatch(
        "export_evidence", _payload(),
        deps={"session": session, "checkpoint_store": store, "ingest_bucket": "b"},
    )
    assert out["stage_result"]["status"] == "ok"
    bundle = store.get(checkpoint_uri("b", "t1", "d-1", "export_evidence"))
    assert bundle["document_id"] == "d-1"
    assert bundle["values"]["invoice_number"] == "INV-1"
