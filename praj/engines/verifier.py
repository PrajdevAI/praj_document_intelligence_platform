"""Verifier — Chapter 4 Step 5 + the B2 locality guard.

Checks, per canonical field of the applicable ``KindSchema``:
  1. Evidence present — the cited blocks exist and are non-empty. A
     REQUIRED field with no pointer fails; an OPTIONAL field with no
     pointer is recorded as ``not_present`` (passed) -- absence is a
     legitimate, non-fabricated outcome.
  2. Value matches evidence — the stored literal must equal what the
     deterministic copier produces from the cited blocks (strict
     grounding; unchanged since B3).
  3. Value format (DeployH-44) — the literal must normalize cleanly for
     the field's kind (a money value must be a complete amount, a date
     must be a real, unambiguous date). ``.25`` fails here.
  4. Normalized value (DeployH-44) — if the result carries a normalized
     value, it must equal the normalization of the grounded literal.
  5. Entity role (DeployH-44 Option 2) — a party field with
     ``counterparty_labels`` must not be cited from another party's
     section (bill to / ship to / customer ...).
  6. B2 label-proximity — a neighbour label from the schema is on the
     same page as the cited block. For ``header_entity`` fields an
     unlabelled value may instead pass on header-entity evidence
     (``entity_evidence.header_entity_evidence``); weak or ambiguous
     evidence keeps the strict failure.

Additional (non-schema) fields and line-item cells are checked for
evidence + grounding + format with ``severity="advisory"``: recorded,
never blocking. Schema ``consistency_rules`` add advisory arithmetic
cross-checks (sum of line amounts vs subtotal, subtotal + tax vs total).

Blocking: a failed ``severity="blocking"`` check on a strict-tier field
(unchanged rule) -- see ``is_blocking``.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from ..errors import EvidenceMismatch
from ..schemas import KindSchema
from .entity_evidence import counterparty_violation, header_entity_evidence
from .extraction import ExtractionResult, copy_value
from .normalize import normalize, to_decimal
from .parsing import Block
from .schema_mapping import ADDITIONAL, LINE_ITEM, classify, parse_line_item_key, spec_for


@dataclass(frozen=True)
class CheckResult:
    field_name: str
    # "evidence_present" | "label_proximity" | "value_format" |
    # "normalization" | "not_present" | "arithmetic_consistency"
    check: str
    passed: bool
    reason: str = ""
    # DeployH-44: "advisory" failures are recorded but never block.
    severity: str = "blocking"


def is_blocking(check: CheckResult, schema: KindSchema) -> bool:
    """True when ``check`` is a failure that must stop auto-acceptance."""
    if check.passed or check.severity != "blocking":
        return False
    spec = schema.fields.get(check.field_name)
    return spec is not None and spec.tier == "strict"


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


def _check_field(
    fname: str,
    result: ExtractionResult,
    blocks: Sequence[Block],
    blocks_by_id: dict[str, Block],
    schema: KindSchema,
    *,
    severity: str,
    date_order: str | None,
) -> list[CheckResult]:
    spec = spec_for(fname, schema)
    ptr = result.pointers.get(fname)
    if ptr is None:
        if spec is not None and not spec.required and severity == "blocking":
            return [CheckResult(fname, "not_present", True, "optional field absent")]
        return [CheckResult(fname, "evidence_present", False, "no pointer returned", severity)]

    missing = [bid for bid in ptr.block_ids if bid not in blocks_by_id]
    if missing:
        return [CheckResult(fname, "evidence_present", False, f"missing blocks: {missing}", severity)]
    out = [CheckResult(fname, "evidence_present", True, severity=severity)]

    # Grounding: the copier is deterministic -- if the stored value
    # disagrees with what the copier produces, the extractor cheated.
    expected = copy_value(ptr, blocks_by_id)
    actual = str(result.values.get(fname, ""))
    if expected.strip() != actual.strip():
        out.append(CheckResult(
            fname, "evidence_present", False,
            f"value {actual!r} != copied evidence {expected!r}", severity,
        ))
        return out

    kind = spec.kind if spec is not None else "free_text"
    norm = normalize(kind, expected, date_order=date_order)
    if not norm.ok:
        # H5: reason carries a code, never the document text.
        out.append(CheckResult(fname, "value_format", False, f"{kind}: {norm.reason}", severity))
        return out
    if fname in result.normalized and result.normalized[fname] != norm.value:
        out.append(CheckResult(
            fname, "normalization", False,
            "stored normalized value does not match grounded evidence", severity,
        ))
        return out

    # DeployH-44 (Option 2): a party field cited from ANOTHER party's
    # section (bill to / ship to / customer ...) always fails, labelled or
    # not -- a vendor label elsewhere on the page must not let the buyer
    # pass as the vendor.
    if spec is not None and spec.counterparty_labels:
        for bid in ptr.block_ids:
            why = counterparty_violation(fname, spec, bid, blocks, schema)
            if why:
                out.append(CheckResult(fname, "entity_role", False, why, severity))
                return out

    if spec is not None and spec.neighbour_labels:
        cited = blocks_by_id[ptr.block_ids[0]]
        if not _same_page_neighbour(cited, blocks, spec.neighbour_labels):
            if spec.header_entity:
                # Unlabelled letterhead: accept only on header-entity
                # evidence; anything weak or ambiguous keeps the failure
                # (=> recovery / human review).
                ok, why = header_entity_evidence(fname, spec, result, blocks, schema)
                if ok:
                    out.append(CheckResult(fname, "header_entity", True, why, severity))
                    return out
                out.append(CheckResult(
                    fname, "label_proximity", False,
                    f"no neighbour label in {spec.neighbour_labels} on page "
                    f"{cited.get('page')}; header_entity: {why}",
                    severity,
                ))
                return out
            out.append(CheckResult(
                fname, "label_proximity", False,
                f"no neighbour label in {spec.neighbour_labels} on page {cited.get('page')}",
                severity,
            ))
            return out
        out.append(CheckResult(fname, "label_proximity", True, severity=severity))
    return out


def _amount(result: ExtractionResult, fname: str, schema: KindSchema,
            blocks_by_id: dict[str, Block]) -> Decimal | None:
    ptr = result.pointers.get(fname)
    if ptr is None or any(b not in blocks_by_id for b in ptr.block_ids):
        return None
    spec = spec_for(fname, schema)
    norm = normalize(spec.kind if spec else "money", copy_value(ptr, blocks_by_id))
    return to_decimal(norm.value) if norm.ok else None


def _consistency(result: ExtractionResult, schema: KindSchema,
                 blocks_by_id: dict[str, Block]) -> list[CheckResult]:
    out: list[CheckResult] = []
    for rule in schema.consistency_rules:
        target = _amount(result, rule.target, schema, blocks_by_id)
        if target is None:
            continue
        total = Decimal(0)
        complete = True
        for op in rule.operands:
            if op.startswith("line_items."):
                col = op.split(".", 1)[1]
                cells = [
                    n for n in result.pointers
                    if (li := parse_line_item_key(n)) is not None and li[1] == col
                ]
                vals = [_amount(result, n, schema, blocks_by_id) for n in cells]
                if not vals or any(v is None for v in vals):
                    complete = False
                    break
                total += sum(vals, Decimal(0))  # type: ignore[arg-type]
            else:
                v = _amount(result, op, schema, blocks_by_id)
                if v is None:
                    complete = False  # never treat an absent operand as 0
                    break
                total += v
        if not complete:
            continue
        ok = abs(total - target) <= Decimal(str(rule.tolerance))
        out.append(CheckResult(
            rule.target, "arithmetic_consistency", ok,
            "" if ok else f"{rule.target} != sum({', '.join(rule.operands)})",
            "advisory",
        ))
    return out


def verify(
    result: ExtractionResult,
    blocks: Sequence[Block],
    schema: KindSchema,
    *,
    date_order: str | None = None,
) -> list[CheckResult]:
    """Run every check and return the per-field result list.

    Does NOT raise — the workflow decides what to do with blocking failures.
    """
    checks: list[CheckResult] = []
    blocks_by_id = {b["id"]: b for b in blocks}

    for fname in schema.fields:
        checks.extend(_check_field(
            fname, result, blocks, blocks_by_id, schema,
            severity="blocking", date_order=date_order,
        ))

    # Additional fields + line-item cells: advisory grounding checks.
    for fname in result.pointers:
        if fname in schema.fields:
            continue
        if classify(fname, schema) not in (ADDITIONAL, LINE_ITEM):
            continue
        checks.extend(_check_field(
            fname, result, blocks, blocks_by_id, schema,
            severity="advisory", date_order=date_order,
        ))

    checks.extend(_consistency(result, schema, blocks_by_id))
    return checks


def enforce(
    checks: Sequence[CheckResult],
    schema: KindSchema,
) -> None:
    """Raise ``EvidenceMismatch`` for a failed check on a strict-tier field."""
    for c in checks:
        if is_blocking(c, schema):
            raise EvidenceMismatch(f"{c.field_name}: {c.check} — {c.reason}")


def failed_fields(checks: Sequence[CheckResult]) -> list[str]:
    """Unique field names with at least one failed check."""
    seen: dict[str, bool] = {}
    for c in checks:
        if not c.passed and c.field_name not in seen:
            seen[c.field_name] = True
    return list(seen)
