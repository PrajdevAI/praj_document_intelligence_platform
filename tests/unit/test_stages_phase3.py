"""Phase 3 — arrival + parse + classify stage handlers.

Exercises the stage dispatcher end-to-end with an in-memory checkpoint
store stub; checkpoint URIs round-trip write+read on tmp_path-free RAM.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from praj.data.models import Document
from praj.data.repositories import DocumentRepo
from praj.workflow.stages._checkpoint import (
    InMemoryCheckpointStore,
    checkpoint_uri,
)
# Importing the package registers every stage handler.
from praj.workflow import stages  # noqa: F401
from praj.workflow.stage_dispatcher import dispatch, registered_stages


@pytest.fixture(autouse=True)
def _reregister_stages():
    # test_stage_dispatcher.py's autouse fixture wipes the registry in
    # teardown; re-register our handlers before every test here.
    from praj.workflow.stages import arrival, classify, parse
    from praj.workflow.stage_dispatcher import register_stage
    register_stage("arrival", arrival._handler)
    register_stage("parse", parse._handler)
    register_stage("classify", classify._handler)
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


# ---------- Import-time registration ------------------------------------


def test_phase3_stages_registered():
    names = set(registered_stages())
    assert {"arrival", "parse", "classify"}.issubset(names)


# ---------- Arrival (C5 dedupe) -----------------------------------------


def test_arrival_writes_checkpoint_when_no_dedupe():
    store = InMemoryCheckpointStore()
    out = dispatch(
        "arrival",
        _payload(),
        deps={"checkpoint_store": store, "ingest_bucket": "b", "file_hash": "h"},
    )
    assert out["stage_result"]["status"] == "ok"
    uri = checkpoint_uri("b", "t1", "d-1", "arrival")
    assert store.get(uri)["file_hash"] == "h"
    # C9 precursor — object tag is set on write.
    assert store.tags[uri] == {"prajai:tenant": "t1"}


def test_arrival_dedupes_when_document_exists(session):
    existing = Document(
        id="d-existing", tenant_id="t1", file_hash="h-abc",
        source_uri="s", mime_type="application/pdf", schema_version=1,
        status="done",
    )
    DocumentRepo(session).add(existing)

    store = InMemoryCheckpointStore()
    out = dispatch(
        "arrival",
        _payload(document_id="d-new"),
        deps={
            "session": session,
            "checkpoint_store": store,
            "ingest_bucket": "b",
            "file_hash": "h-abc",
        },
    )
    assert out["stage_result"]["status"] == "dedup"
    assert out["document_id"] == "d-existing"


# ---------- Parse (H2 sync vs async) ------------------------------------


def test_parse_sync_writes_blocks_checkpoint():
    store = InMemoryCheckpointStore()
    blocks = [{"id": "b1", "page": 1, "text": "hi"}]
    out = dispatch(
        "parse",
        _payload(),
        deps={
            "checkpoint_store": store,
            "ingest_bucket": "b",
            "blocks": blocks,
            "parser_name": "pypdf",
        },
    )
    chk = store.get(checkpoint_uri("b", "t1", "d-1", "parse"))
    assert chk["block_count"] == 1
    assert chk["async_parse"] is False
    assert out["stage_result"]["status"] == "ok"
    assert "sync" in out["stage_result"]["detail"]


def test_parse_async_marks_payload():
    """Async branch now starts Textract and writes parse_pending (H2).
    Full coverage lives in tests/unit/test_stages_textract_async.py."""

    class _StubTextract:
        def start_document_analysis(self, **kw):
            return {"JobId": "tx-1"}

    store = InMemoryCheckpointStore()
    out = dispatch(
        "parse",
        _payload(async_parse=True,
                 task_token="A" * 80,
                 source_uri="s3://b/t1/d-1/raw.pdf"),
        deps={
            "checkpoint_store": store, "ingest_bucket": "b",
            "textract_client": _StubTextract(),
            "textract_sns_topic_arn": "arn:aws:sns:us-east-1:111:x",
            "textract_role_arn": "arn:aws:iam::111:role/x",
        },
    )
    assert out["stage_result"]["status"] == "pending"
    chk = store.get(checkpoint_uri("b", "t1", "d-1", "parse_pending"))
    assert chk is not None and chk["textract_job_id"] == "tx-1"


# ---------- Classify ----------------------------------------------------


def test_classify_reads_parse_checkpoint():
    store = InMemoryCheckpointStore()
    # Seed a parse checkpoint.
    dispatch(
        "parse",
        _payload(),
        deps={
            "checkpoint_store": store, "ingest_bucket": "b",
            "blocks": [{"id": "b1", "page": 1, "text": "INVOICE"}],
            "parser_name": "pypdf",
        },
    )
    seen = {}

    def _clf(blocks):
        seen["blocks"] = list(blocks)
        return "invoice"

    out = dispatch(
        "classify",
        _payload(kind="unknown"),
        deps={"checkpoint_store": store, "ingest_bucket": "b", "classifier": _clf},
    )
    assert out["kind"] == "invoice"
    assert out["stage_result"]["status"] == "ok"
    assert len(seen["blocks"]) == 1
    chk = store.get(checkpoint_uri("b", "t1", "d-1", "classify"))
    assert chk["kind"] == "invoice"


def test_classify_passthrough_when_no_classifier():
    store = InMemoryCheckpointStore()
    out = dispatch(
        "classify",
        _payload(kind="payslip"),
        deps={"checkpoint_store": store, "ingest_bucket": "b"},
    )
    assert out["kind"] == "payslip"
