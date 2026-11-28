"""Phase 4 — extract + verify stage handlers.

H5 — verify-emitted errors carry stable codes only (no document text).
"""
from __future__ import annotations

import pytest

from praj.engines.extraction import Pointer, StubExtractor
from praj.errors import SpendCapExceeded, ValidationFailed
from praj.schemas import get_registry
from praj.workflow import stages  # noqa: F401
from praj.workflow.stage_dispatcher import dispatch, register_stage
from praj.workflow.stages._checkpoint import (
    InMemoryCheckpointStore,
    checkpoint_uri,
)


@pytest.fixture(autouse=True)
def _reregister_stages():
    from praj.workflow.stages import arrival, classify, extract, parse, verify
    register_stage("arrival", arrival._handler)
    register_stage("parse", parse._handler)
    register_stage("classify", classify._handler)
    register_stage("extract", extract._handler)
    register_stage("verify", verify._handler)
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


def _seed_parse(store: InMemoryCheckpointStore, blocks):
    dispatch(
        "parse",
        _payload(),
        deps={
            "checkpoint_store": store, "ingest_bucket": "b",
            "blocks": blocks, "parser_name": "pypdf",
        },
    )


# ---------- Extract ----------------------------------------------------


def test_extract_writes_checkpoint_and_accumulates_ledger():
    store = InMemoryCheckpointStore()
    blocks = [
        {"id": "b1", "page": 1, "text": "INVOICE 42", "bbox": [0, 0, 1, 1]},
    ]
    _seed_parse(store, blocks)
    stub = StubExtractor(
        pointers={"invoice_number": Pointer(block_ids=("b1",), join=None)},
        cost_cents=5,
    )
    out = dispatch(
        "extract",
        _payload(),
        deps={
            "checkpoint_store": store, "ingest_bucket": "b",
            "extractor": stub, "spend_cap_cents": 50,
        },
    )
    assert out["stage_result"]["status"] == "ok"
    chk = store.get(checkpoint_uri("b", "t1", "d-1", "extract"))
    assert "invoice_number" in chk["values"]
    assert chk["cost_cents"] == 5


def test_extract_preflight_spend_cap_trips_before_extractor():
    from praj.config import get_settings
    settings = get_settings()
    estimate = settings.max_extract_call_cost_cents

    store = InMemoryCheckpointStore()
    _seed_parse(store, [{"id": "b1", "page": 1, "text": "x"}])

    called = {"n": 0}

    class _Boom:
        def extract(self, blocks, *, kind):
            called["n"] += 1
            raise RuntimeError("must not be called")

    # cap is set so estimate alone busts it.
    with pytest.raises(SpendCapExceeded):
        dispatch(
            "extract",
            _payload(),
            deps={
                "checkpoint_store": store, "ingest_bucket": "b",
                "extractor": _Boom(), "spend_cap_cents": max(0, estimate - 1),
            },
        )
    assert called["n"] == 0


# ---------- Verify (H5 stable codes) -----------------------------------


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


def test_verify_happy_path_passes():
    store = InMemoryCheckpointStore()
    blocks = [
        {"id": "b1", "page": 1, "text": "Invoice No. INV-123", "bbox": [0, 0, 1, 1]},
    ]
    _seed_parse(store, blocks)
    stub = StubExtractor(
        pointers={"invoice_number": Pointer(block_ids=("b1",), join=None)},
    )
    dispatch(
        "extract", _payload(),
        deps={"checkpoint_store": store, "ingest_bucket": "b", "extractor": stub},
    )

    out = dispatch(
        "verify", _payload(),
        deps={"checkpoint_store": store, "ingest_bucket": "b",
              "schema": _single_field_schema()},
    )
    assert out["stage_result"]["status"] == "ok"
    vchk = store.get(checkpoint_uri("b", "t1", "d-1", "verify"))
    assert isinstance(vchk["checks"], list)


def test_verify_strict_failure_raises_stable_code_no_text():
    store = InMemoryCheckpointStore()
    blocks = [{"id": "b1", "page": 1, "text": "Random blob", "bbox": [0, 0, 1, 1]}]
    _seed_parse(store, blocks)
    stub = StubExtractor(
        pointers={"invoice_number": Pointer(block_ids=("b1",), join=None)},
    )
    dispatch(
        "extract", _payload(),
        deps={"checkpoint_store": store, "ingest_bucket": "b", "extractor": stub},
    )

    with pytest.raises(ValidationFailed) as exc:
        dispatch(
            "verify", _payload(),
            deps={"checkpoint_store": store, "ingest_bucket": "b",
                  "schema": _single_field_schema()},
        )
    # H5 — stable code + field; no document text in the message.
    assert exc.value.code in {"field_mismatch", "evidence_mismatch"}
    assert exc.value.field == "invoice_number"
    msg = str(exc.value)
    assert "Random blob" not in msg
