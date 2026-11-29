"""Unit tests — config, PII masker, pointer/copier, verifier, cost ledger,
repository tenancy."""
from __future__ import annotations

import pytest

from praj.config import get_settings
from praj.data.models import Document, LabeledFile
from praj.data.repositories import DocumentRepo, LabeledFileRepo
from praj.data.tenancy import set_current_tenant
from praj.engines.extraction import Pointer, StubExtractor, copy_value
from praj.engines.verifier import verify
from praj.errors import SpendCapExceeded, TenancyError
from praj.observability import CostLedger
from praj.schemas import get_registry
from praj.security import detect, mask

# ---------- config -------------------------------------------------------


def test_config_defaults_dev():
    s = get_settings()
    assert s.env == "dev"
    assert s.jwt_secret  # dev generates one


def test_config_pii_list_env(monkeypatch):
    get_settings.cache_clear()
    monkeypatch.setenv("PRAJ_PII_DEFAULT_ON_KINDS", "invoice,foo")
    s = get_settings()
    assert "foo" in s.pii_default_on_kinds
    get_settings.cache_clear()


# ---------- PII masker ---------------------------------------------------


def test_pii_detect_and_mask_email():
    text = "Contact us at bob@example.com for help"
    spans = detect(text)
    assert len(spans) == 1 and spans[0].label == "EMAIL"
    assert mask(text) == "Contact us at [EMAIL] for help"


def test_pii_credit_card_before_generic():
    text = "card: 4111 1111 1111 1111 end"
    masked = mask(text)
    assert "[CREDIT_DEBIT_NUMBER]" in masked
    assert "4111" not in masked


def test_pii_no_pii_passthrough():
    assert mask("just a line of text") == "just a line of text"


# ---------- Pointer + copier --------------------------------------------


def test_pointer_rejects_empty_block_ids():
    with pytest.raises(ValueError):
        Pointer(block_ids=(), join=None)


def test_pointer_single_block_requires_null_join():
    with pytest.raises(ValueError):
        Pointer(block_ids=("b1",), join="concat_whitespace")


def test_copy_value_concat_whitespace():
    blocks = {"b1": {"text": "ACME MANUFACTURING"},
              "b2": {"text": "PRIVATE LIMITED"}}
    p = Pointer(block_ids=("b1", "b2"), join="concat_whitespace")
    assert copy_value(p, blocks) == "ACME MANUFACTURING PRIVATE LIMITED"


def test_copy_value_concat_none_for_fragmented_amount():
    blocks = {"b1": {"text": "8,420"}, "b2": {"text": ".00"}}
    p = Pointer(block_ids=("b1", "b2"), join="concat_none")
    assert copy_value(p, blocks) == "8,420.00"


def test_copy_value_sum():
    blocks = {"b1": {"text": "$100.50"}, "b2": {"text": "$200.25"}}
    p = Pointer(block_ids=("b1", "b2"), join="sum")
    assert copy_value(p, blocks) == "300.75"


# ---------- Verifier -----------------------------------------------------


def test_verify_evidence_present_passes():
    reg = get_registry()
    schema = reg.get("__default__", "invoice")
    blocks = [
        {"id": "b1", "page": 1, "bbox": [0, 0, 0, 0], "text": "Invoice No. 123", "kind": "LINE"},
        {"id": "b2", "page": 1, "bbox": [0, 0, 0, 0], "text": "123", "kind": "LINE"},
    ]
    extractor = StubExtractor(pointers={
        "invoice_number": Pointer(block_ids=("b2",), join=None),
    })
    result = extractor.extract(blocks, kind="invoice")
    checks = verify(result, blocks, schema)
    inv_checks = [c for c in checks if c.field_name == "invoice_number"]
    assert any(c.passed for c in inv_checks)


def test_verify_evidence_missing_block():
    reg = get_registry()
    schema = reg.get("__default__", "invoice")
    blocks = [{"id": "b1", "page": 1, "bbox": [0, 0, 0, 0], "text": "", "kind": "LINE"}]
    # Pointer to a block that does not exist in the layer.
    result = StubExtractor(pointers={}).extract(blocks, kind="invoice")
    # Inject a bogus pointer post-hoc so copy_value fails.
    from praj.engines.extraction import ExtractionResult
    from praj.engines.extraction import Pointer as P
    result = ExtractionResult(
        pointers={"invoice_number": P(block_ids=("bX",), join=None)},
        values={"invoice_number": "x"},
    )
    checks = verify(result, blocks, schema)
    assert any(not c.passed and c.check == "evidence_present" for c in checks)


# ---------- Cost ledger + D2 ---------------------------------------------


def test_cost_ledger_spend_cap():
    led = CostLedger(document_id="d1", tenant_id="t1")
    led.add("extract", cost_cents=30)
    led.check_cap(50)  # ok
    led.add("recover", cost_cents=25)
    with pytest.raises(SpendCapExceeded):
        led.check_cap(50)


def test_cost_ledger_would_exceed():
    """P0-3 — pre-flight guard: refuse before paying."""
    led = CostLedger(document_id="d1", tenant_id="t1")
    led.add("extract", cost_cents=45)
    assert led.would_exceed(10, 50) is True
    assert led.would_exceed(5, 50) is False


# ---------- Repository tenancy ------------------------------------------


def test_repo_rejects_cross_tenant(session):
    doc = Document(
        id="d1", tenant_id="t1", file_hash="h", source_uri="s", mime_type="application/pdf",
    )
    DocumentRepo(session).add(doc)

    set_current_tenant("other")
    with pytest.raises(TenancyError):
        DocumentRepo(session).get("d1")
    set_current_tenant("t1")


def test_labeled_file_split_check(session):
    # C2 — split must be train|test|retired
    import sqlalchemy.exc
    bad = LabeledFile(
        tenant_id="t1", file_hash="h", kind="invoice",
        split="junk", record={}, labeler_a="a",
    )
    session.add(bad)
    with pytest.raises(sqlalchemy.exc.IntegrityError):
        session.flush()
    session.rollback()


def test_labeled_file_train_filters(session):
    for split, h in [("train", "h1"), ("test", "h2"), ("retired", "h3")]:
        LabeledFileRepo(session).add(
            LabeledFile(
                tenant_id="t1", file_hash=h, kind="invoice",
                split=split, record={}, labeler_a="a",
            )
        )
    train = LabeledFileRepo(session).train()
    assert [lf.split for lf in train] == ["train"]
