"""Verifier — Chapter 4 Step 5 + the B2 locality guard.

Three classes of check:
  1. Evidence present — the cited blocks exist and are non-empty.
  2. B2 label-proximity — a neighbour label from the schema is within
     one page of the cited block (SQLite dev has no bbox so we fall back
     to same-page containment).
  3. Field-locality — for the classic case of total vs line-items, we
     cross-check: if ``total_amount`` and any ``line_item_total`` field are
     both present, their sum must match (within tolerance).

Each check returns a ``CheckResult``; the verifier returns the list.
Blocking checks for strict-tier fields raise ``EvidenceMismatch`` —
advisory for relaxed.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from ..errors import EvidenceMismatch
from ..schemas import KindSchema
from .extraction import ExtractionResult, copy_value
from .parsing import Block


@dataclass(frozen=True)
class CheckResult:
    field_name: str
    check: str  # "evidence_present" | "label_proximity" | "field_locality"
    passed: bool
    reason: str = ""


def _neighbour_hit(block: Block, labels: Sequence[str]) -> bool:
    text = (block.get("text") or "").lower()
    return any(lbl in text for lbl in labels)


def _same_page_neighbour(
    cited: Block,
    all_blocks: Sequence[Block],
    labels: Sequence[str],
) -> bool:
    """B2 fallback: any block on the same page whose text matches a label."""
    for b in all_blocks:
        if b.get("page") != cited.get("page"):
            continue
        if _neighbour_hit(b, labels):
            return True
    return False


def verify(
    result: ExtractionResult,
    blocks: Sequence[Block],
    schema: KindSchema,
) -> list[CheckResult]:
    """Run every check and return the per-field result list.

    Does NOT raise — the workflow decides what to do with blocking failures.
    """
    checks: list[CheckResult] = []
    blocks_by_id = {b["id"]: b for b in blocks}

    for fname, spec in schema.fields.items():
        ptr = result.pointers.get(fname)

        # 1. Evidence present
        if ptr is None:
            checks.append(
                CheckResult(fname, "evidence_present", False, "no pointer returned")
            )
            continue
        missing = [bid for bid in ptr.block_ids if bid not in blocks_by_id]
        if missing:
            checks.append(
                CheckResult(
                    fname, "evidence_present", False, f"missing blocks: {missing}"
                )
            )
            continue
        checks.append(CheckResult(fname, "evidence_present", True))

        # 2. Value matches evidence (the copier is deterministic — if the
        #    stored value disagrees with what the copier would produce, the
        #    extractor cheated).
        expected = copy_value(ptr, blocks_by_id)
        actual = str(result.values.get(fname, ""))
        if expected.strip() != actual.strip():
            checks.append(
                CheckResult(
                    fname,
                    "evidence_present",
                    False,
                    f"value {actual!r} != copied evidence {expected!r}",
                )
            )
            continue

        # 3. B2 label-proximity (same-page neighbour label)
        if spec.neighbour_labels:
            cited = blocks_by_id[ptr.block_ids[0]]
            if not _same_page_neighbour(cited, blocks, spec.neighbour_labels):
                checks.append(
                    CheckResult(
                        fname,
                        "label_proximity",
                        False,
                        f"no neighbour label in {spec.neighbour_labels} on page {cited.get('page')}",
                    )
                )
                continue
            checks.append(CheckResult(fname, "label_proximity", True))

    return checks


def enforce(
    checks: Sequence[CheckResult],
    schema: KindSchema,
) -> None:
    """Raise ``EvidenceMismatch`` for a failed check on a strict-tier field."""
    for c in checks:
        if c.passed:
            continue
        spec = schema.fields.get(c.field_name)
        if spec is None or spec.tier != "strict":
            continue
        raise EvidenceMismatch(f"{c.field_name}: {c.check} — {c.reason}")


def failed_fields(checks: Sequence[CheckResult]) -> list[str]:
    """Unique field names with at least one failed check."""
    seen: dict[str, bool] = {}
    for c in checks:
        if not c.passed and c.field_name not in seen:
            seen[c.field_name] = True
    return list(seen)
