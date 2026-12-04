"""DeployH-44 — dynamic schema-driven extraction + evidence verification.

Regression coverage for the staging E2E failure (extractor returned
``company_name`` / ``total_due``; verifier expected ``vendor_name`` /
``total_amount``; monetary values truncated) and for the general,
schema-driven behaviour that replaces any per-invoice handling:

- the failed E2E invoice (real fixture PDF, staging-shaped model output)
- different layouts and terminology
- additional and missing fields (never fabricated)
- different document kinds
- monetary accuracy and structured line items (Textract TABLE/CELL)
- tenant-specific schema extensions + tenant isolation
- evidence verification (grounding, normalization, unknown blocks)
- recovery: evidence-grounded schema remap
- backward compatibility of checkpoints and the JSONB record
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from praj.engines.bedrock_extractor import BedrockExtractor
from praj.engines.extraction import ExtractionResult, Pointer, StubExtractor, copy_value
from praj.engines.normalize import normalize_date, normalize_money
from praj.engines.parsing import PdfPlumberProvider
from praj.engines.recovery import SCHEMA_REMAP, RecoveryContext, run_ladder
from praj.engines.schema_mapping import (
    finalize,
    render_blocks,
    render_prompt,
    result_from_checkpoint,
    result_to_checkpoint,
    to_record,
)
from praj.engines.verifier import is_blocking, verify
from praj.observability import CostLedger
from praj.schemas import FieldSpec, SchemaExtension, SchemaRegistry, get_registry
from praj.schemas.registry import _install_defaults

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


# ---------- helpers ------------------------------------------------------


def _registry() -> SchemaRegistry:
    reg = SchemaRegistry()
    _install_defaults(reg)
    return reg


def _invoice():
    return _registry().resolve("t1", "invoice")


def _blocking(checks, schema):
    return sorted({(c.field_name, c.check) for c in checks if is_blocking(c, schema)})


def _id(blocks, text, kind=None):
    for b in blocks:
        if b.get("text") == text and (kind is None or b.get("kind") == kind):
            return b["id"]
    raise AssertionError(f"no block with text {text!r}")


class _FakeBedrock:
    """Minimal converse() double; records the prompt it was sent."""

    def __init__(self, response: dict[str, Any]):
        self.response = response
        self.prompts: list[str] = []

    def converse(self, **kwargs):
        self.prompts.append(kwargs["messages"][0]["content"][0]["text"])
        return {
            "output": {"message": {"content": [{"text": json.dumps(self.response)}]}},
            "usage": {"inputTokens": 10, "outputTokens": 10},
        }


def _ptr(*ids, join=None):
    return {"block_ids": list(ids), "join": join}


def _lines(*texts, page=1):
    return [
        {"id": f"L{i}", "page": page, "text": t, "kind": "LINE", "bbox": [0, 0, 0, 0]}
        for i, t in enumerate(texts, start=1)
    ]


def _fixture_blocks(name="e2e_invoice_a"):
    data = (FIXTURES / f"{name}.pdf").read_bytes()
    return PdfPlumberProvider().parse(data, mime_type="application/pdf")


# ---------- 1. the failed staging E2E invoice ---------------------------


def test_e2e_fixture_pdfs_carry_complete_amounts():
    """Root cause #2: PowerShell expanded "$536" as a variable, so the
    fixture PDFs printed ".25". The regenerated fixtures must not."""
    for name in ("e2e_invoice_a", "e2e_invoice_b"):
        blocks = _fixture_blocks(name)
        money = [b["text"] for b in blocks if b["kind"] == "WORD" and "$" in b["text"]]
        assert money, name
        assert all(normalize_money(m).ok for m in money), money
        assert not [b for b in blocks if b["text"].startswith(".")]
    expected = json.loads((FIXTURES / "e2e_invoice_a.expected.json").read_text("utf-8-sig"))
    assert "total_amount" in expected["fields"] and "total_due" not in expected["fields"]


def test_failed_e2e_invoice_staging_names_are_mapped_and_values_complete():
    """Root cause #1: the model returned company_name / total_due because no
    schema reached the prompt. With the schema, the SAME model output is
    mapped onto the verifier's canonical names, nothing is lost, and the
    money values are complete."""
    blocks = _fixture_blocks("e2e_invoice_a")
    schema = _invoice()
    staging_like = {
        "pointers": {
            "company_name": _ptr(_id(blocks, "Acme Widgets LLC")),
            "invoice_number": _ptr(_id(blocks, "INV-E2E-001", "WORD")),
            "invoice_date": _ptr(_id(blocks, "2026-12-01", "WORD")),
            "due_date": _ptr(_id(blocks, "2026-12-31", "WORD")),
            "total_due": _ptr(_id(blocks, "$536.25", "WORD")),
            "subtotal": _ptr(_id(blocks, "$500.00", "WORD")),
            "tax_amount": _ptr(_id(blocks, "$36.25", "WORD")),
            "bill_to": _ptr(_id(blocks, "Bill To: Beta Corp")),
            "line_items[0].amount": _ptr(_id(blocks, "$150.00", "WORD")),
            "line_items[1].amount": _ptr(_id(blocks, "$160.00", "WORD")),
            "line_items[2].amount": _ptr(_id(blocks, "$190.00", "WORD")),
        },
        "additional": {
            "vendor_address": _ptr(_id(blocks, "123 Main St"), _id(blocks, "Springfield, IL 62701"),
                                   join="concat_whitespace"),
        },
    }
    fake = _FakeBedrock(staging_like)
    result = BedrockExtractor(client=fake, schema=schema).extract(blocks, kind="invoice")

    assert result.mapping["company_name"] == "vendor_name"
    assert result.mapping["total_due"] == "total_amount"
    assert result.mapping["bill_to"] == "customer_name"
    assert result.values["vendor_name"] == "Acme Widgets LLC"
    assert result.values["total_amount"] == "$536.25"
    assert result.normalized["total_amount"] == "536.25"
    assert result.normalized["invoice_date"] == "2026-12-01"
    assert result.field_classes["line_items[0].amount"] == "line_item"
    assert result.schema_id == "invoice:v1"

    checks = verify(result, blocks, schema)
    arithmetic = {c.field_name: c.passed for c in checks if c.check == "arithmetic_consistency"}
    assert arithmetic == {"subtotal": True, "total_amount": True}
    # Every field the verifier expects is present and grounded. The vendor
    # is an unlabelled letterhead; it passes B2 through header-entity
    # evidence (Option 2), not by relaxing the label rule.
    assert _blocking(checks, schema) == []
    vendor = {c.check: (c.passed, c.reason) for c in checks if c.field_name == "vendor_name"}
    assert vendor["header_entity"] == (True, "unique_header_entity")
    assert "label_proximity" not in vendor


def test_prompt_is_built_from_the_schema_not_ALL():
    blocks = _lines("INVOICE", "Acme")
    fake = _FakeBedrock({"pointers": {"vendor_name": _ptr("L2")}})
    BedrockExtractor(client=fake, schema=_invoice()).extract(blocks, kind="invoice")
    prompt = fake.prompts[0]
    assert "Fields to extract: ALL" not in prompt
    for name in ("vendor_name", "total_amount", "invoice_number", "invoice_date"):
        assert f"- {name} (" in prompt
    assert "company_name" in prompt  # aliases are given to the model
    assert "schema invoice:v1" in prompt


def test_build_deps_hands_the_resolved_schema_to_the_extractor(monkeypatch):
    from praj.config import get_settings
    from praj.data.tenancy import set_current_tenant
    from praj.workflow.stage_deps import build_deps

    monkeypatch.delenv("PRAJ_STAGE_ROLE_ARN", raising=False)
    monkeypatch.delenv("PRAJ_TENANT_INFERENCE_PROFILES", raising=False)
    monkeypatch.setenv("PRAJ_INGEST_BUCKET", "praj-ingest-test")
    for k, v in {"AWS_DEFAULT_REGION": "us-east-1", "AWS_ACCESS_KEY_ID": "testing",
                 "AWS_SECRET_ACCESS_KEY": "testing", "AWS_SESSION_TOKEN": "testing"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    get_settings.cache_clear()

    class _CM:
        def __enter__(self):
            return object()

        def __exit__(self, *_):
            return None

    monkeypatch.setattr("praj.data.db.session_scope", lambda: _CM())
    payload = {"tenant_id": "t-alpha", "document_id": "d", "schema_version": 1,
               "kind": "invoice", "attempt_no": 1, "recovery_attempted": [],
               "non_human_attempts": 0}
    try:
        deps = build_deps("extract", payload)
        assert deps["schema"] is not None
        assert deps["extractor"].schema is deps["schema"]
        assert "vendor_name" in deps["extractor"].schema.fields
    finally:
        set_current_tenant(None)
        get_settings.cache_clear()


def test_truncated_amount_blocks_instead_of_passing():
    """The pre-fix fixture text ".25" must never verify as a total."""
    blocks = _lines("INVOICE", "Total Due:", ".25")
    schema = _invoice()
    result = finalize(
        StubExtractor(pointers={"total_amount": Pointer(("L3",), None)}).extract(blocks, kind="invoice"),
        schema, blocks,
    )
    checks = verify(result, blocks, schema)
    fmt = [c for c in checks if c.field_name == "total_amount" and c.check == "value_format"]
    assert fmt and not fmt[0].passed and "not_a_complete_amount" in fmt[0].reason
    assert ("total_amount", "value_format") in _blocking(checks, schema)
    assert result.normalized["total_amount"] is None


# ---------- 2. different layouts + terminology -------------------------


def test_different_terminology_and_formats_map_by_meaning():
    blocks = _lines(
        "Supplier", "Northwind Traders GmbH", "Bill No.", "77-AB/2026",
        "Dated", "1 Dec 2026", "Amount Payable", "1.234,56 €",
    )
    schema = _invoice()
    fake = _FakeBedrock({"pointers": {
        "supplier_name": _ptr("L2"),
        "bill_number": _ptr("L4"),
        "issue_date": _ptr("L6"),
        "amount_payable": _ptr("L8"),
    }})
    result = BedrockExtractor(client=fake, schema=schema).extract(blocks, kind="invoice")
    assert set(result.pointers) >= {"vendor_name", "invoice_number", "invoice_date", "total_amount"}
    assert result.normalized["total_amount"] == "1234.56"
    assert result.normalized["invoice_date"] == "2026-12-01"
    assert _blocking(verify(result, blocks, schema), schema) == []


def test_exact_canonical_name_beats_an_alias_and_alias_is_kept_as_additional():
    blocks = _lines("Total", "$10.00", "Amount due", "$12.00")
    schema = _invoice()
    result = finalize(StubExtractor(pointers={
        "amount_due": Pointer(("L4",), None),
        "total_amount": Pointer(("L2",), None),
    }).extract(blocks, kind="invoice"), schema, blocks)
    assert result.values["total_amount"] == "$10.00"
    assert result.values["amount_due"] == "$12.00"
    assert result.field_classes["amount_due"] == "additional"


# ---------- 3. additional + missing fields -----------------------------


def test_additional_fields_are_preserved_with_evidence_and_never_block():
    blocks = _lines("Invoice No.", "INV-9", "Date", "2026-01-15", "From", "Acme",
                    "Total", "$5.00", "IBAN", "DE89 3704 0044 0532 0130 00")
    schema = _invoice()
    result = finalize(StubExtractor(pointers={
        "invoice_number": Pointer(("L2",), None),
        "invoice_date": Pointer(("L4",), None),
        "vendor_name": Pointer(("L6",), None),
        "total_amount": Pointer(("L8",), None),
        "IBAN": Pointer(("L10",), None),
    }).extract(blocks, kind="invoice"), schema, blocks)
    assert result.field_classes["iban"] == "additional"
    assert result.pointers["iban"].block_ids == ("L10",)
    record = to_record(result.pointers, result.values, normalized=result.normalized,
                       field_classes=result.field_classes, mapping=result.mapping)
    assert record["iban"]["field_class"] == "additional"
    assert record["iban"]["block_ids"] == ["L10"]
    assert record["iban"]["mapped_from"] == "IBAN"
    checks = verify(result, blocks, schema)
    assert all(c.severity == "advisory" for c in checks if c.field_name == "iban")
    assert _blocking(checks, schema) == []


def test_missing_optional_is_absent_not_fabricated_and_missing_required_blocks():
    blocks = _lines("From", "Acme", "Total", "$5.00")
    schema = _invoice()
    result = finalize(StubExtractor(pointers={
        "vendor_name": Pointer(("L2",), None),
        "total_amount": Pointer(("L4",), None),
    }).extract(blocks, kind="invoice"), schema, blocks)
    assert "due_date" not in result.values and "invoice_number" not in result.values
    checks = verify(result, blocks, schema)
    due = [c for c in checks if c.field_name == "due_date"]
    assert [(c.check, c.passed) for c in due] == [("not_present", True)]
    assert ("invoice_number", "evidence_present") in _blocking(checks, schema)
    assert ("invoice_date", "evidence_present") in _blocking(checks, schema)


# ---------- 4. different document kinds -------------------------------


def test_same_label_maps_per_document_kind():
    reg = _registry()
    assert {"invoice", "purchase_order", "receipt"} <= set(reg.kinds("__default__"))
    blocks = _lines("Contoso Ltd")
    raw = StubExtractor(pointers={"company_name": Pointer(("L1",), None)}).extract(blocks, kind="x")
    assert "vendor_name" in finalize(raw, reg.resolve("t", "invoice"), blocks).pointers
    assert "buyer_name" in finalize(raw, reg.resolve("t", "purchase_order"), blocks).pointers
    assert "merchant_name" in finalize(raw, reg.resolve("t", "receipt"), blocks).pointers


def test_receipt_end_to_end_verifies():
    blocks = _lines("CORNER CAFE", "Date 03/14/2026", "03/14/2026", "TOTAL", "USD 7.80")
    schema = _registry().resolve("t", "receipt")
    result = finalize(StubExtractor(pointers={
        "store_name": Pointer(("L1",), None),
        "date": Pointer(("L3",), None),
        "total": Pointer(("L5",), None),
    }).extract(blocks, kind="receipt"), schema, blocks)
    assert result.normalized == {"merchant_name": "CORNER CAFE",
                                 "transaction_date": "2026-03-14", "total_amount": "7.80"}
    assert _blocking(verify(result, blocks, schema), schema) == []


def test_unknown_kind_has_no_schema():
    with pytest.raises(KeyError):
        _registry().resolve("t", "bank_statement")


# ---------- 5. monetary accuracy + structured line items ----------------


@pytest.mark.parametrize("text,value,currency", [
    ("$536.25", "536.25", "USD"),
    ("$1,299.00", "1299.00", "USD"),
    ("1.234,56 €", "1234.56", "EUR"),
    ("USD 536.25", "536.25", "USD"),
    ("Rs. 1,23,456.00", "123456.00", "INR"),
    ("(1,234.00)", "-1234.00", None),
    ("-$20.00", "-20.00", "USD"),
    ("1 234,50", "1234.50", None),
    ("12,50", "12.50", None),
])
def test_money_normalization(text, value, currency):
    n = normalize_money(text)
    assert n.ok and n.value == value and n.currency == currency


@pytest.mark.parametrize("text", [".25", "$.00", "Total Due: $536.25", "abc", ""])
def test_money_normalization_rejects_incomplete_or_labelled_values(text):
    assert not normalize_money(text).ok


def test_dates_are_never_guessed():
    assert normalize_date("2026-12-01").value == "2026-12-01"
    assert normalize_date("December 1, 2026").value == "2026-12-01"
    assert normalize_date("31/12/2026").value == "2026-12-31"
    amb = normalize_date("01/02/2026")
    assert not amb.ok and amb.ambiguous
    assert normalize_date("01/02/2026", date_order="DMY").value == "2026-02-01"
    assert not normalize_date("2026-02-30").ok


def test_sum_join_handles_accounting_negatives_and_eu_format():
    blocks = {"a": {"text": "$100.00"}, "b": {"text": "(20.00)"}, "c": {"text": "1.000,50"}}
    assert copy_value(Pointer(("a", "b", "c"), "sum"), blocks) == "1080.50"


def _textract_table_response() -> dict[str, Any]:
    """get_document_analysis shape: PAGE/LINE/WORD/TABLE/CELL + Relationships."""
    def word(i, t):
        return {"Id": f"w{i}", "BlockType": "WORD", "Page": 1, "Text": t}

    def cell(cid, r, c, words):
        return {"Id": cid, "BlockType": "CELL", "Page": 1, "RowIndex": r, "ColumnIndex": c,
                "Relationships": [{"Type": "CHILD", "Ids": words}]}

    words = [word(1, "Total"), word(2, "Due:"), word(3, "$536.25"),
             word(4, "Widget"), word(5, "A"), word(6, "$150.00"),
             word(7, "Widget"), word(8, "B"), word(9, "$386.25")]
    return {"Blocks": [
        {"Id": "p1", "BlockType": "PAGE", "Page": 1,
         "Relationships": [{"Type": "CHILD", "Ids": ["l1"]}]},
        {"Id": "l1", "BlockType": "LINE", "Page": 1, "Text": "Total Due: $536.25",
         "Relationships": [{"Type": "CHILD", "Ids": ["w1", "w2", "w3"]}]},
        *words,
        {"Id": "t1", "BlockType": "TABLE", "Page": 1,
         "Relationships": [{"Type": "CHILD", "Ids": ["c11", "c12", "c21", "c22"]}]},
        cell("c11", 1, 1, ["w4", "w5"]), cell("c12", 1, 2, ["w6"]),
        cell("c21", 2, 1, ["w7", "w8"]), cell("c22", 2, 2, ["w9"]),
    ]}


def _textract_blocks():
    from praj.workflow.textract_completion_handler import _collect_blocks

    class _T:
        def get_document_analysis(self, **_):
            return _textract_table_response()

    return _collect_blocks(_T(), "job-1")


def test_textract_cells_get_text_row_col_and_table():
    blocks = {b["id"]: b for b in _textract_blocks()}
    assert blocks["c11"]["text"] == "Widget A"
    assert (blocks["c22"]["row"], blocks["c22"]["col"], blocks["c22"]["table_id"]) == (2, 2, "t1")
    assert blocks["l1"]["children"] == ["w1", "w2", "w3"]


def test_prompt_block_view_is_compact_and_exposes_value_words():
    rendered = "\n".join(render_blocks(_textract_blocks()))
    assert "w3='$536.25'" in rendered           # value word citable on its own
    assert "\n  w3 |" not in rendered            # but not repeated as a row
    assert "cell t=t1 r2 c2 | $386.25" in rendered
    rows = rendered.splitlines()
    assert not [r for r in rows if r.startswith(("  p1 |", "  t1 |"))]  # empty structural blocks


def test_line_items_from_table_cells_verify_with_arithmetic():
    blocks = _textract_blocks()
    schema = _invoice()
    result = finalize(StubExtractor(pointers={
        "line_items[0].description": Pointer(("c11",), None),
        "line_items[0].amount": Pointer(("c12",), None),
        "line_items[1].description": Pointer(("c21",), None),
        "line_items[1].line_total": Pointer(("c22",), None),  # column alias
        "total_amount": Pointer(("w3",), None),
    }).extract(blocks, kind="invoice"), schema, blocks)
    assert result.values["line_items[1].amount"] == "$386.25"
    assert result.normalized["line_items[1].amount"] == "386.25"
    checks = verify(result, blocks, schema)
    assert all(c.passed for c in checks if c.field_name.startswith("line_items"))


def test_arithmetic_mismatch_is_flagged_but_advisory():
    blocks = _lines("Subtotal", "$100.00", "Tax", "$10.00", "Total", "$999.00")
    schema = _invoice()
    result = finalize(StubExtractor(pointers={
        "subtotal": Pointer(("L2",), None),
        "tax_amount": Pointer(("L4",), None),
        "total_amount": Pointer(("L6",), None),
    }).extract(blocks, kind="invoice"), schema, blocks)
    checks = verify(result, blocks, schema)
    arith = [c for c in checks if c.check == "arithmetic_consistency"]
    assert len(arith) == 1 and not arith[0].passed and arith[0].severity == "advisory"
    assert ("total_amount", "arithmetic_consistency") not in _blocking(checks, schema)


# ---------- 6. tenant-specific schemas + isolation ----------------------


def test_tenant_extension_is_merged_only_for_that_tenant():
    reg = _registry()
    reg.register_extension("tenant-a", SchemaExtension(
        kind="invoice", version=3,
        fields={"cost_center": FieldSpec(
            name="cost_center", tier="strict", kind="identifier",
            neighbour_labels=("cost center",), description="Internal cost centre code.",
            aliases=("kostenstelle",),
        )},
        aliases={"customer_name": ("kunde",)},
    ))
    a, b = reg.resolve("tenant-a", "invoice"), reg.resolve("tenant-b", "invoice")
    assert a.schema_id == "invoice:v1+tenant-a.v3" and b.schema_id == "invoice:v1"
    assert "cost_center" in a.fields and "cost_center" not in b.fields
    assert "kunde" in a.fields["customer_name"].aliases
    assert "kunde" not in b.fields["customer_name"].aliases
    assert "cost_center" in render_prompt([], a) and "cost_center" not in render_prompt([], b)

    blocks = _lines("Cost Center", "CC-42")
    raw = StubExtractor(pointers={"kostenstelle": Pointer(("L2",), None)}).extract(blocks, kind="invoice")
    assert finalize(raw, a, blocks).pointers.keys() == {"cost_center"}
    assert finalize(raw, b, blocks).field_classes == {"kostenstelle": "additional"}
    # Required for tenant A only.
    empty = finalize(ExtractionResult(pointers={}, values={}), a, blocks)
    assert ("cost_center", "evidence_present") in _blocking(verify(empty, blocks, a), a)
    empty_b = finalize(ExtractionResult(pointers={}, values={}), b, blocks)
    assert "cost_center" not in {c.field_name for c in verify(empty_b, blocks, b)}


def test_extensions_cannot_target_the_default_tenant():
    with pytest.raises(ValueError):
        _registry().register_extension("__default__", SchemaExtension(kind="invoice", version=1))


def test_tenant_full_schema_override_still_wins():
    reg = _registry()
    from dataclasses import replace
    reg.register("tenant-c", replace(reg.get("__default__", "invoice"), version=7))
    assert reg.resolve("tenant-c", "invoice").version == 7
    assert reg.resolve("tenant-d", "invoice").version == 1


def test_process_registry_resolves_for_any_tenant():
    assert get_registry().resolve("any-tenant", "invoice").kind == "invoice"


# ---------- 7. evidence verification -----------------------------------


def test_tampered_value_fails_grounding():
    blocks = _lines("Total", "$5.00")
    schema = _invoice()
    result = finalize(StubExtractor(pointers={"total_amount": Pointer(("L2",), None)})
                      .extract(blocks, kind="invoice"), schema, blocks)
    result.values["total_amount"] = "$50.00"
    checks = [c for c in verify(result, blocks, schema) if c.field_name == "total_amount"]
    assert any(c.check == "evidence_present" and not c.passed for c in checks)


def test_tampered_normalized_value_fails():
    blocks = _lines("Total", "$5.00")
    schema = _invoice()
    result = finalize(StubExtractor(pointers={"total_amount": Pointer(("L2",), None)})
                      .extract(blocks, kind="invoice"), schema, blocks)
    result.normalized["total_amount"] = "500.00"
    assert ("total_amount", "normalization") in _blocking(verify(result, blocks, schema), schema)


def test_model_pointing_at_unknown_block_is_retried_then_fails():
    from praj.errors import ValidationFailed
    blocks = _lines("Total", "$5.00")
    fake = _FakeBedrock({"pointers": {"total_amount": _ptr("NOPE")}})
    with pytest.raises(ValidationFailed):
        BedrockExtractor(client=fake, schema=_invoice()).extract(blocks, kind="invoice")
    assert len(fake.prompts) > 1  # retried before giving up


# ---------- 8. recovery: evidence-grounded schema remap ----------------


def _ctx(schema, blocks, extractor=None):
    return RecoveryContext(
        tenant_id="t1", document_id="d1", schema=schema, blocks=blocks,
        extractor=extractor or StubExtractor(pointers={}),
        ledger=CostLedger("d1", "t1"), spend_cap_cents=10_000,
    )


_BASE = ("Invoice No.", "INV-1", "Date", "2026-01-15", "From", "Acme")


def _base_ptrs():
    return {"invoice_number": Pointer(("L2",), None), "invoice_date": Pointer(("L4",), None),
            "vendor_name": Pointer(("L6",), None)}


def test_remap_adopts_single_label_adjacent_candidate():
    blocks = _lines(*_BASE, "Total Due:", "$536.25")
    schema = _invoice()
    # The model filed the total under an unrecognised name.
    first = finalize(StubExtractor(pointers={**_base_ptrs(), "payable_now": Pointer(("L8",), None)})
                     .extract(blocks, kind="invoice"), schema, blocks)
    checks = verify(first, blocks, schema)
    assert ("total_amount", "evidence_present") in _blocking(checks, schema)
    ctx = _ctx(schema, blocks)
    outcome = run_ladder(ctx, first, checks)
    assert outcome.passed and not outcome.needs_human
    assert ctx.attempted == [SCHEMA_REMAP]
    assert outcome.result.values["total_amount"] == "$536.25"
    assert outcome.result.mapping["payable_now"] == "total_amount"


def test_remap_refuses_ambiguous_candidates_and_goes_to_human():
    blocks = _lines(*_BASE, "Total Due:", "$536.25", "Total Paid:", "$100.00")
    schema = _invoice()
    first = finalize(StubExtractor(pointers={
        **_base_ptrs(), "x_amount": Pointer(("L8",), None), "y_amount": Pointer(("L10",), None),
    }).extract(blocks, kind="invoice"), schema, blocks)
    outcome = run_ladder(_ctx(schema, blocks), first, verify(first, blocks, schema))
    assert outcome.needs_human and "total_amount" not in outcome.result.values


def test_remap_narrows_a_labelled_line_to_its_value_word():
    blocks = _textract_blocks()
    schema = _invoice()
    blocks += [
        {"id": "x1", "page": 1, "kind": "LINE", "text": "Invoice No."},
        {"id": "x2", "page": 1, "kind": "LINE", "text": "INV-1"},
        {"id": "x3", "page": 1, "kind": "LINE", "text": "Date"},
        {"id": "x4", "page": 1, "kind": "LINE", "text": "2026-01-15"},
        {"id": "x5", "page": 1, "kind": "LINE", "text": "From"},
        {"id": "x6", "page": 1, "kind": "LINE", "text": "Acme"},
    ]
    first = finalize(StubExtractor(pointers={
        "invoice_number": Pointer(("x2",), None), "invoice_date": Pointer(("x4",), None),
        "vendor_name": Pointer(("x6",), None), "total_amount": Pointer(("l1",), None),
    }).extract(blocks, kind="invoice"), schema, blocks)
    checks = verify(first, blocks, schema)
    assert ("total_amount", "value_format") in _blocking(checks, schema)
    outcome = run_ladder(_ctx(schema, blocks), first, checks)
    assert outcome.passed
    assert outcome.result.pointers["total_amount"].block_ids == ("w3",)
    assert outcome.result.normalized["total_amount"] == "536.25"


# ---------- 9. stages: recover reads blocks; remap is free --------------


def test_recover_stage_reads_parse_blocks_and_remap_is_not_a_paid_attempt():
    from praj.data.tenancy import reset_current_tenant, set_current_tenant
    from praj.workflow.stage_dispatcher import dispatch, register_stage
    from praj.workflow.stages import _checkpoint, recover
    from praj.workflow.stages._checkpoint import InMemoryCheckpointStore, checkpoint_uri

    register_stage("recover", recover._handler)
    token = set_current_tenant("t1")
    try:
        _run_recover_stage(dispatch, _checkpoint, InMemoryCheckpointStore, checkpoint_uri)
    finally:
        reset_current_tenant(token)


def _run_recover_stage(dispatch, _checkpoint, InMemoryCheckpointStore, checkpoint_uri):
    store = InMemoryCheckpointStore()
    blocks = _lines(*_BASE, "Total", "$5.00")
    _checkpoint.write(store, "b", tenant_id="t1", document_id="d-1", stage="parse",
                      obj={"parser": "pypdf", "block_count": len(blocks), "blocks": blocks})
    legacy_extract = {  # pre-DeployH-44 checkpoint shape, staging-style names
        "values": {"invoice_no": "INV-1", "date": "2026-01-15", "company_name": "Acme",
                   "total_due": "$5.00"},
        "pointers": {"invoice_no": _ptr("L2"), "date": _ptr("L4"),
                     "company_name": _ptr("L6"), "total_due": _ptr("L8")},
    }
    _checkpoint.write(store, "b", tenant_id="t1", document_id="d-1", stage="extract",
                      obj=legacy_extract)
    payload = {"document_id": "d-1", "tenant_id": "t1", "schema_version": 1, "kind": "invoice",
               "attempt_no": 1, "recovery_attempted": [], "non_human_attempts": 0}
    out = dispatch("recover", payload, deps={
        "checkpoint_store": store, "ingest_bucket": "b", "schema": _invoice(),
        "extractor": StubExtractor(pointers={}), "ledger": CostLedger("d-1", "t1"),
    })
    chk = store.get(checkpoint_uri("b", "t1", "d-1", "recover"))
    assert chk["passed"] is True and chk["strategy"] == SCHEMA_REMAP
    assert set(chk["pointers"]) == {"invoice_number", "invoice_date", "vendor_name", "total_amount"}
    assert chk["normalized"]["total_amount"] == "5.00"
    final = out if isinstance(out, dict) else payload
    assert final["non_human_attempts"] == 0


# ---------- 10. backward compatibility ----------------------------------


def test_checkpoint_round_trip_and_legacy_shape():
    legacy = {"values": {"a": "1"}, "pointers": {"a": _ptr("L1")}, "cost_cents": 3}
    r = result_from_checkpoint(legacy)
    assert r.values == {"a": "1"} and r.normalized == {} and r.schema_id == ""
    blocks = _lines("Total", "$5.00")
    schema = _invoice()
    full = finalize(StubExtractor(pointers={"total_amount": Pointer(("L2",), None)})
                    .extract(blocks, kind="invoice"), schema, blocks)
    again = result_from_checkpoint(json.loads(json.dumps(result_to_checkpoint(full))))
    assert again.normalized == full.normalized and again.schema_id == "invoice:v1"


def test_record_keeps_legacy_keys():
    record = to_record({"total_amount": {"block_ids": ["L2"], "join": None}}, {"total_amount": "$5.00"})
    assert record == {"total_amount": {"value": "$5.00", "block_ids": ["L2"], "join": None}}


def test_default_invoice_v1_core_fields_unchanged():
    inv = _invoice()
    assert inv.version == 1
    for name in ("invoice_number", "invoice_date", "vendor_name", "total_amount"):
        spec = inv.fields[name]
        assert spec.required and spec.tier == "strict"
    assert inv.fields["vendor_name"].neighbour_labels == ("vendor", "supplier", "from")


def test_finalize_is_idempotent():
    blocks = _lines("Total", "$5.00", "IBAN", "X1")
    schema = _invoice()
    once = finalize(StubExtractor(pointers={"total_due": Pointer(("L2",), None),
                                            "IBAN": Pointer(("L4",), None)})
                    .extract(blocks, kind="invoice"), schema, blocks)
    twice = finalize(once, schema, blocks)
    assert twice.pointers == once.pointers and twice.normalized == once.normalized


# ---------- 11. vendor identification (DeployH-44 Option 2) ---------------


def _vendor_checks(lines, vendor_line, **extra_ptrs):
    """Verify an invoice whose vendor_name points at ``vendor_line`` (1-based)."""
    blocks = _lines(*lines)
    schema = _invoice()
    ptrs = {"vendor_name": Pointer((f"L{vendor_line}",), None)}
    ptrs.update({k: Pointer((f"L{v}",), None) for k, v in extra_ptrs.items()})
    result = finalize(StubExtractor(pointers=ptrs).extract(blocks, kind="invoice"), schema, blocks)
    checks = [c for c in verify(result, blocks, schema) if c.field_name == "vendor_name"]
    return checks, schema


def _vendor_blocked(checks, schema):
    return [(c.check, c.reason) for c in checks if is_blocking(c, schema)]


_BODY = ("Bill To:", "Beta Corp", "Description Qty Unit Price Amount",
         "Widget 1 $5.00 $5.00", "Total: $5.00")


def test_labelled_vendor_passes_on_the_existing_label_rule():
    checks, schema = _vendor_checks(("INVOICE", "Supplier:", "Northwind Traders", *_BODY), 3)
    assert _vendor_blocked(checks, schema) == []
    assert ("label_proximity", True) in {(c.check, c.passed) for c in checks}


def test_unlabelled_letterhead_vendor_passes_on_header_evidence():
    checks, schema = _vendor_checks(
        ("TAX INVOICE", "Globex Fabrication Co", "789 Market Pkwy", "Austin, TX 78701",
         "Invoice #: INV-7", "Date: 2026-12-05", *_BODY), 2)
    assert _vendor_blocked(checks, schema) == []
    assert [c.check for c in checks if c.passed][-1] == "header_entity"


def test_letterhead_with_tagline_resolves_by_legal_suffix():
    checks, schema = _vendor_checks(
        ("Precision Parts GmbH", "Quality Engineering Since 1990", "Industriestr. 5",
         "INVOICE", *_BODY), 1)
    assert _vendor_blocked(checks, schema) == []
    assert {c.reason for c in checks if c.check == "header_entity"} == {
        "unique_legal_entity_in_header"}


def test_two_plausible_header_entities_route_to_human_review():
    checks, schema = _vendor_checks(
        ("Acme Widgets LLC", "Distributed by Initech Ltd", "INVOICE", *_BODY), 1)
    assert _vendor_blocked(checks, schema) == [
        ("label_proximity",
         ("no neighbour label in ('vendor', 'supplier', 'from') on page 1; "
          "header_entity: ambiguous_header_entity"))]


def test_bill_to_party_is_never_accepted_as_vendor():
    # Unlabelled path: the cited company sits in the Bill To section.
    checks, schema = _vendor_checks(("Acme Widgets LLC", "INVOICE", *_BODY), 4)  # "Beta Corp"
    assert ("entity_role", "counterparty_section") in _vendor_blocked(checks, schema)


def test_bill_to_party_fails_even_when_a_vendor_label_is_on_the_page():
    # Pre-Option-2 the same-page "Supplier" label let ANY block pass B2.
    lines = ("INVOICE", "Supplier: see remittance", "Ship To:", "Delta Industries",
             "123 Dock Rd", "Description Qty Unit Price Amount", "Total: $5.00")
    checks, schema = _vendor_checks(lines, 4)
    assert ("entity_role", "counterparty_section") in _vendor_blocked(checks, schema)


def test_vendor_must_not_share_evidence_with_the_customer():
    checks, schema = _vendor_checks(("Beta Corp", "INVOICE", "Invoice #: 9", *_BODY[2:]), 1,
                                    customer_name=1)
    assert _vendor_blocked(checks, schema) == [
        ("label_proximity",
         ("no neighbour label in ('vendor', 'supplier', 'from') on page 1; "
          "header_entity: shared_with_customer_name"))]


@pytest.mark.parametrize("vendor_line,lines,reason", [
    (1, ("INVOICE", "Acme LLC", *_BODY), "not_organisation_like"),      # title cited
    (2, ("Acme LLC", "123 Main St", *_BODY), "not_organisation_like"),  # address cited
    (6, ("INVOICE", "Acme LLC", *_BODY), "not_in_header"),              # body line cited
])
def test_insufficient_header_evidence_routes_to_human(vendor_line, lines, reason):
    checks, schema = _vendor_checks(lines, vendor_line)
    blocked = _vendor_blocked(checks, schema)
    assert blocked and blocked[0][1].endswith(reason), blocked


def test_position_alone_is_not_enough_bbox_layout():
    """Textract-style normalized bboxes: a top-of-page line that is an
    address or a second entity is still rejected; position is only an
    extra constraint, never the evidence."""
    blocks = [
        {"id": "a", "page": 1, "kind": "LINE", "text": "Initech Ltd", "bbox": [0.1, 0.05, 0.4, 0.07]},
        {"id": "b", "page": 1, "kind": "LINE", "text": "Hooli Inc", "bbox": [0.6, 0.05, 0.9, 0.07]},
        {"id": "c", "page": 1, "kind": "LINE", "text": "INVOICE", "bbox": [0.4, 0.1, 0.6, 0.12]},
        {"id": "d", "page": 1, "kind": "LINE", "text": "Contoso Ltd", "bbox": [0.1, 0.8, 0.4, 0.82]},
    ]
    schema = _invoice()
    for vid, expected in (("a", "ambiguous_header_entity"), ("d", "not_in_header")):
        r = finalize(StubExtractor(pointers={"vendor_name": Pointer((vid,), None)})
                     .extract(blocks, kind="invoice"), schema, blocks)
        reasons = [c.reason for c in verify(r, blocks, schema)
                   if c.field_name == "vendor_name" and is_blocking(c, schema)]
        assert reasons and reasons[0].endswith(expected), (vid, reasons)


def test_textract_word_level_vendor_maps_to_its_line():
    blocks = [
        {"id": "l1", "page": 1, "kind": "LINE", "text": "Contoso Pty Ltd", "children": ["w1", "w2", "w3"]},
        {"id": "w1", "page": 1, "kind": "WORD", "text": "Contoso"},
        {"id": "w2", "page": 1, "kind": "WORD", "text": "Pty"},
        {"id": "w3", "page": 1, "kind": "WORD", "text": "Ltd"},
        {"id": "l2", "page": 1, "kind": "LINE", "text": "INVOICE"},
        {"id": "l3", "page": 1, "kind": "LINE", "text": "Bill To: Fabrikam"},
    ]
    schema = _invoice()
    r = finalize(StubExtractor(pointers={
        "vendor_name": Pointer(("w1", "w2", "w3"), "concat_whitespace")})
        .extract(blocks, kind="invoice"), schema, blocks)
    checks = [c for c in verify(r, blocks, schema) if c.field_name == "vendor_name"]
    assert not [c for c in checks if is_blocking(c, schema)]
    assert any(c.check == "header_entity" and c.passed for c in checks)


def test_header_entity_does_not_relax_other_strict_fields():
    """Only fields that opt in (header_entity=True) get the fallback."""
    blocks = _lines("INV-77", "INVOICE")
    schema = _invoice()
    r = finalize(StubExtractor(pointers={"invoice_number": Pointer(("L1",), None)})
                 .extract(blocks, kind="invoice"), schema, blocks)
    assert ("invoice_number", "label_proximity") in _blocking(verify(r, blocks, schema), schema)
