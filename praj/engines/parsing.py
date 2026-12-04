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


def _needs_words(text: str) -> bool:
    """DeployH-44: a line that mixes several tokens with a number usually
    holds a label AND a value ("Total Due: $536.25", "Date: 2026-12-01").
    Word blocks let the extractor cite the value alone."""
    return len(text.split()) > 1 and any(ch.isdigit() for ch in text)


def _word_blocks(line: Block) -> list[Block]:
    """Split a LINE into WORD blocks (ids ``<line id>.w<n>``) and record
    them as the line's ``children``. The line block itself is unchanged."""
    words: list[Block] = []
    for i, tok in enumerate(line["text"].split(), start=1):
        words.append({
            "id": f"{line['id']}.w{i}",
            "page": line["page"],
            "bbox": list(line.get("bbox") or [0.0, 0.0, 0.0, 0.0]),
            "text": tok,
            "kind": "WORD",
            "parent": line["id"],
        })
    line["children"] = [w["id"] for w in words]
    return words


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
                line: Block = {
                    "id": f"b{bid}",
                    "page": pageno,
                    # bbox unknown for pypdf; zero rectangle keeps schema shape.
                    "bbox": [0.0, 0.0, 0.0, 0.0],
                    "text": stripped,
                    "kind": "LINE",
                }
                blocks.append(line)
                if _needs_words(stripped):
                    blocks.extend(_word_blocks(line))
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
        raw = resp.get("Blocks", [])
        by_id = {b.get("Id"): b for b in raw}

        def _blk(b: dict, kind: str) -> Block:
            geom = b.get("Geometry", {}).get("BoundingBox", {})
            return {
                "id": b.get("Id", ""),
                "page": b.get("Page", 1),
                "bbox": [
                    float(geom.get("Left", 0.0)),
                    float(geom.get("Top", 0.0)),
                    float(geom.get("Left", 0.0) + geom.get("Width", 0.0)),
                    float(geom.get("Top", 0.0) + geom.get("Height", 0.0)),
                ],
                "text": b.get("Text", ""),
                "kind": kind,
            }

        blocks: list[Block] = []
        for b in raw:
            if b.get("BlockType") != "LINE":
                continue
            line = _blk(b, "LINE")
            blocks.append(line)
            # DeployH-44: keep the line's WORD children (Textract already
            # returned them) for label+value lines, so a value can be
            # cited without its label.
            if not _needs_words(line["text"]):
                continue
            child_ids = [
                cid
                for rel in b.get("Relationships") or []
                if rel.get("Type") == "CHILD"
                for cid in rel.get("Ids") or []
                if cid in by_id and by_id[cid].get("BlockType") == "WORD"
            ]
            if child_ids:
                line["children"] = child_ids
                for cid in child_ids:
                    word = _blk(by_id[cid], "WORD")
                    word["parent"] = line["id"]
                    blocks.append(word)
        return blocks
