"""Parsing providers.

Protocol is intentionally minimal: a provider takes the raw bytes of a
document and returns a list of blocks. Every block is a dict matching
``raw_layers.blocks`` — ``{id, page, bbox, text, kind}``.

Two providers ship:

- ``PdfPlumberProvider`` — cheap digital-PDF path (uses ``pypdf``; the book
  names Docling as the Phase-1 upgrade, kept out of hard deps).
- ``TextractProvider`` — boto3 adapter for scanned pages. Real calls in
  prod; tests use moto's Textract stub when the AWS marker is set.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from ..errors import NotSupportedYet


Block = dict  # {id, page, bbox, text, kind}


class OcrProvider(Protocol):
    name: str

    def parse(self, data: bytes, *, mime_type: str) -> list[Block]:
        ...


@dataclass
class PdfPlumberProvider:
    """Digital-PDF fallback. Produces one LINE block per text line.

    The book marks Docling as the long-term choice; ``pypdf`` is the
    smallest dep that gives us text + page numbers for Phase 0.
    """

    name: str = "pypdf"

    def parse(self, data: bytes, *, mime_type: str) -> list[Block]:
        if mime_type not in ("application/pdf", "application/x-pdf"):
            raise NotSupportedYet(f"pypdf does not parse {mime_type}")
        import io

        import pypdf

        reader = pypdf.PdfReader(io.BytesIO(data))
        blocks: list[Block] = []
        bid = 0
        for pageno, page in enumerate(reader.pages, start=1):
            text = page.extract_text() or ""
            for line in text.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                bid += 1
                blocks.append(
                    {
                        "id": f"b{bid}",
                        "page": pageno,
                        # bbox unknown for pypdf; zero rectangle keeps schema shape.
                        "bbox": [0.0, 0.0, 0.0, 0.0],
                        "text": stripped,
                        "kind": "LINE",
                    }
                )
        return blocks


@dataclass
class TextractProvider:
    """AWS Textract adapter — ``detect_document_text``.

    The ``client`` argument lets tests pass a moto-stubbed boto3 client.
    """

    client: Any
    name: str = "textract"

    def parse(self, data: bytes, *, mime_type: str) -> list[Block]:
        resp = self.client.detect_document_text(Document={"Bytes": data})
        blocks: list[Block] = []
        for b in resp.get("Blocks", []):
            if b.get("BlockType") != "LINE":
                continue
            geom = b.get("Geometry", {}).get("BoundingBox", {})
            blocks.append(
                {
                    "id": b.get("Id", ""),
                    "page": b.get("Page", 1),
                    "bbox": [
                        float(geom.get("Left", 0.0)),
                        float(geom.get("Top", 0.0)),
                        float(geom.get("Left", 0.0) + geom.get("Width", 0.0)),
                        float(geom.get("Top", 0.0) + geom.get("Height", 0.0)),
                    ],
                    "text": b.get("Text", ""),
                    "kind": "LINE",
                }
            )
        return blocks
