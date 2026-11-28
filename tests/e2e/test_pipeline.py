"""End-to-end happy path — parse (stub) → extract → verify → persist."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from praj.engines.extraction import Pointer, StubExtractor
from praj.engines.parsing import Block
from praj.workflow import run_pipeline


@dataclass
class ListParser:
    """Deterministic parser for the e2e test — ignores the bytes."""

    blocks: list[Block]
    name: str = "list-stub"

    def parse(self, data: bytes, *, mime_type: str) -> list[Block]:
        return list(self.blocks)


def test_happy_path(session):
    # Four blocks matching the default invoice schema's neighbour labels.
    blocks: list[Block] = [
        {"id": "b1", "page": 1, "bbox": [0, 0, 0, 0],
         "text": "Invoice No. INV-123", "kind": "LINE"},
        {"id": "b2", "page": 1, "bbox": [0, 0, 0, 0],
         "text": "INV-123", "kind": "LINE"},
        {"id": "b3", "page": 1, "bbox": [0, 0, 0, 0],
         "text": "Invoice Date 2026-11-25", "kind": "LINE"},
        {"id": "b4", "page": 1, "bbox": [0, 0, 0, 0],
         "text": "2026-11-25", "kind": "LINE"},
        {"id": "b5", "page": 1, "bbox": [0, 0, 0, 0],
         "text": "Vendor ACME Pvt Ltd", "kind": "LINE"},
        {"id": "b6", "page": 1, "bbox": [0, 0, 0, 0],
         "text": "ACME Pvt Ltd", "kind": "LINE"},
        {"id": "b7", "page": 1, "bbox": [0, 0, 0, 0],
         "text": "Total 1000.00", "kind": "LINE"},
        {"id": "b8", "page": 1, "bbox": [0, 0, 0, 0],
         "text": "1000.00", "kind": "LINE"},
    ]
    pointers = {
        "invoice_number": Pointer(block_ids=("b2",), join=None),
        "invoice_date": Pointer(block_ids=("b4",), join=None),
        "vendor_name": Pointer(block_ids=("b6",), join=None),
        "total_amount": Pointer(block_ids=("b8",), join=None),
    }
    out = run_pipeline(
        session,
        tenant_id="t1",
        kind="invoice",
        raw_bytes=b"ignored",
        mime_type="application/pdf",
        source_uri="upload://test.pdf",
        primary_parser=ListParser(blocks=blocks),
        extractor=StubExtractor(pointers=pointers),
    )
    assert out.status == "done", [c for c in out.checks if not c.passed]
    assert out.values["invoice_number"] == "INV-123"
    assert out.values["total_amount"] == "1000.00"


def test_pipeline_routes_to_review_when_pointer_bogus(session):
    """When evidence does not exist, pipeline exhausts recovery → review."""
    blocks: list[Block] = [
        {"id": "b1", "page": 1, "bbox": [0, 0, 0, 0],
         "text": "Some text with no fields", "kind": "LINE"},
    ]
    # Empty pointers → no extraction → every field fails verify.
    out = run_pipeline(
        session,
        tenant_id="t1",
        kind="invoice",
        raw_bytes=b"ignored",
        mime_type="application/pdf",
        source_uri="upload://test.pdf",
        primary_parser=ListParser(blocks=blocks),
        extractor=StubExtractor(pointers={}),
    )
    assert out.status == "review"
