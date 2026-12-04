"""Recovery ladder (D1 priority + D2 spend-cap).

D1 priority order (book + v2 review, five-way):

    1. parser_switch        — swap PDF→OCR, or OCR→digital
    2. field_reread         — ask the model to look just at the failed field
    3. dual_read            — second-reader OCR engine (Unlimited-OCR)
    4. vision_fallback      — vision model reads the cropped region
    5. human_review         — enqueue for a human

Strategies are serial, deduplicated (no strategy is attempted twice per
document), and stop after two non-human attempts; everything after that
goes to the human-review queue.

D2: ``CostLedger.check_cap`` is called before each strategy; if the cap
is already exceeded, the ladder skips straight to human_review.

DeployH-44 — ``schema_remap`` runs once, before step 1. It costs nothing
(no model or OCR call) and corrects extraction/schema mismatches ONLY
where the document's own evidence supports it:

  a. names are canonicalized against the schema (``company_name`` ->
     ``vendor_name`` via schema-declared aliases);
  b. a missing required field adopts the pointer of exactly one returned
     field whose cited block is label-adjacent for that field AND whose
     value is valid for the field's kind (ambiguity => no change);
  c. a field whose cited LINE also contains its label
     (``Total Due: $536.25``) is narrowed to the single child word that
     holds a valid value.

The remapped result is re-verified with the full verifier; nothing is
invented, and a result that still fails continues down the ladder to
human review. ``schema_remap`` does not count as a non-human attempt.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from ..errors import SpendCapExceeded
from ..observability import CostLedger
from ..schemas import KindSchema
from .extraction import ExtractionResult, Extractor, Pointer
from .normalize import normalize
from .parsing import Block, OcrProvider
from .schema_mapping import ADDITIONAL, classify, finalize
from .verifier import CheckResult, failed_fields, is_blocking, verify

SCHEMA_REMAP = "schema_remap"

STRATEGY_ORDER = (
    "parser_switch",
    "field_reread",
    "dual_read",
    "vision_fallback",
    "human_review",
)


@dataclass
class RecoveryContext:
    tenant_id: str
    document_id: str
    schema: KindSchema
    blocks: list[Block]
    extractor: Extractor
    ledger: CostLedger
    spend_cap_cents: int
    # Optional alternatives — any absent strategy is skipped in order.
    alt_parser: OcrProvider | None = None
    dual_parser: OcrProvider | None = None
    vision_extractor: Extractor | None = None
    raw_bytes: bytes | None = None
    mime_type: str | None = None
    attempted: list[str] = field(default_factory=list)


@dataclass
class RecoveryOutcome:
    strategy: str
    result: ExtractionResult
    checks: list[CheckResult]
    passed: bool
    needs_human: bool


def _run_and_verify(ctx: RecoveryContext) -> tuple[ExtractionResult, list[CheckResult]]:
    # D2 pre-flight: refuse the call if the ledger would be busted by the
    # worst-case cost of this extractor invocation.
    from ..config import get_settings

    estimate = get_settings().max_extract_call_cost_cents
    if ctx.ledger.would_exceed(estimate, ctx.spend_cap_cents):
        raise SpendCapExceeded(
            f"document {ctx.document_id}: pre-flight estimate "
            f"{estimate}c would exceed cap {ctx.spend_cap_cents}c"
        )
    result = ctx.extractor.extract(ctx.blocks, kind=ctx.schema.kind)
    # DeployH-44: whatever extractor ran (base, vision, legacy), its output
    # is mapped onto the same schema the verifier checks against.
    result = finalize(result, ctx.schema, ctx.blocks)
    ctx.ledger.add(
        "extract",
        cost_cents=result.cost_cents,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
    )
    checks = verify(result, ctx.blocks, ctx.schema)
    return result, checks


def _passes(checks: Sequence[CheckResult], schema: KindSchema) -> bool:
    """A strict-tier failure blocks; relaxed / advisory failures do not."""
    return not any(is_blocking(c, schema) for c in checks)


# ---------- DeployH-44: evidence-grounded schema remap --------------------


def _label_adjacent(block_id: str, labels: Sequence[str], blocks: Sequence[Block]) -> bool:
    """The cited block contains a label, or the block just before it on the
    same page (reading order) does."""
    if not labels:
        return False
    for i, b in enumerate(blocks):
        if b.get("id") != block_id:
            continue
        own = (b.get("text") or "").lower()
        if any(lbl in own for lbl in labels):
            return True
        if i > 0 and blocks[i - 1].get("page") == b.get("page"):
            prev = (blocks[i - 1].get("text") or "").lower()
            return any(lbl in prev for lbl in labels)
        return False
    return False


def _valid_for(kind: str, text: str) -> bool:
    return normalize(kind, text).ok


def _schema_remap(
    ctx: RecoveryContext, result: ExtractionResult,
) -> ExtractionResult | None:
    """Return a corrected result, or None when evidence supports no change."""
    from .extraction import copy_value

    base = finalize(result, ctx.schema, ctx.blocks)
    pointers = dict(base.pointers)
    mapping = dict(base.mapping)
    by_id = {b.get("id"): b for b in ctx.blocks}
    changed = base.pointers.keys() != result.pointers.keys()

    def _text(ptr: Pointer) -> str | None:
        try:
            return copy_value(ptr, by_id)
        except Exception:  # noqa: BLE001
            return None

    # (b) missing required field <- exactly one label-adjacent candidate.
    for fname, spec in ctx.schema.fields.items():
        if fname in pointers or not spec.required or not spec.neighbour_labels:
            continue
        candidates = []
        for other, ptr in pointers.items():
            if classify(other, ctx.schema) != ADDITIONAL:
                continue
            text = _text(ptr)
            if text is None or not _valid_for(spec.kind, text):
                continue
            if _label_adjacent(ptr.block_ids[0], spec.neighbour_labels, ctx.blocks):
                candidates.append(other)
        if len(candidates) == 1:
            pointers[fname] = pointers.pop(candidates[0])
            mapping[candidates[0]] = fname
            changed = True

    # (c) label + value on one LINE -> the single valid child word.
    for fname, ptr in list(pointers.items()):
        spec = ctx.schema.fields.get(fname)
        if spec is None or len(ptr.block_ids) != 1:
            continue
        text = _text(ptr)
        if text is None or _valid_for(spec.kind, text):
            continue
        block = by_id.get(ptr.block_ids[0]) or {}
        words = [
            c for c in (block.get("children") or ())
            if c in by_id and _valid_for(spec.kind, by_id[c].get("text") or "")
        ]
        if len(words) == 1:
            pointers[fname] = Pointer(block_ids=(words[0],), join=None)
            changed = True

    if not changed:
        return None
    remapped = ExtractionResult(
        pointers=pointers, values={},
        input_tokens=result.input_tokens, output_tokens=result.output_tokens,
        cost_cents=result.cost_cents, mapping=mapping,
    )
    return finalize(remapped, ctx.schema, ctx.blocks)


def run_ladder(
    ctx: RecoveryContext,
    first_result: ExtractionResult,
    first_checks: Sequence[CheckResult],
) -> RecoveryOutcome:
    """Walk D1 in order. Returns the final outcome.

    ``first_result`` and ``first_checks`` are the pre-ladder attempt whose
    failure triggered recovery. The ladder never re-runs the base extractor
    against the same blocks — each step changes an input.
    """
    current_result = first_result
    current_checks = list(first_checks)
    non_human_attempts = 0

    # DeployH-44: free, evidence-grounded correction before any paid step.
    if SCHEMA_REMAP not in ctx.attempted and not _passes(current_checks, ctx.schema):
        remapped = _schema_remap(ctx, current_result)
        if remapped is not None:
            ctx.attempted.append(SCHEMA_REMAP)
            current_result = remapped
            current_checks = verify(remapped, ctx.blocks, ctx.schema)

    for strategy in STRATEGY_ORDER:
        if _passes(current_checks, ctx.schema):
            return RecoveryOutcome(
                strategy=ctx.attempted[-1] if ctx.attempted else "none",
                result=current_result,
                checks=current_checks,
                passed=True,
                needs_human=False,
            )
        if strategy in ctx.attempted:
            continue  # dedupe
        # D2: if the next call would blow the cap, fall through to human.
        from ..config import get_settings

        if ctx.ledger.would_exceed(
            get_settings().max_extract_call_cost_cents, ctx.spend_cap_cents
        ):
            strategy = "human_review"

        ctx.attempted.append(strategy)

        if strategy == "parser_switch":
            if (
                ctx.alt_parser is None
                or ctx.raw_bytes is None
                or ctx.mime_type is None
            ):
                continue
            ctx.blocks = ctx.alt_parser.parse(ctx.raw_bytes, mime_type=ctx.mime_type)
            ctx.ledger.add("parse", cost_cents=0)
            current_result, current_checks = _run_and_verify(ctx)
            non_human_attempts += 1

        elif strategy == "field_reread":
            # Narrow the block set to failing fields' cited pages only.
            fails = set(failed_fields(current_checks))
            cited_pages: set[int] = set()
            for fname in fails:
                ptr = current_result.pointers.get(fname)
                if ptr is None:
                    continue
                by_id = {b["id"]: b for b in ctx.blocks}
                for bid in ptr.block_ids:
                    blk = by_id.get(bid)
                    if blk is not None:
                        cited_pages.add(int(blk.get("page", 1)))
            narrowed = [b for b in ctx.blocks if b.get("page") in cited_pages]
            if not narrowed:
                continue
            saved = ctx.blocks
            ctx.blocks = narrowed
            current_result, current_checks = _run_and_verify(ctx)
            ctx.blocks = saved
            non_human_attempts += 1

        elif strategy == "dual_read":
            if (
                ctx.dual_parser is None
                or ctx.raw_bytes is None
                or ctx.mime_type is None
            ):
                continue
            ctx.blocks = ctx.dual_parser.parse(ctx.raw_bytes, mime_type=ctx.mime_type)
            current_result, current_checks = _run_and_verify(ctx)
            non_human_attempts += 1

        elif strategy == "vision_fallback":
            if ctx.vision_extractor is None:
                continue
            saved = ctx.extractor
            ctx.extractor = ctx.vision_extractor
            current_result, current_checks = _run_and_verify(ctx)
            ctx.extractor = saved
            non_human_attempts += 1

        elif strategy == "human_review":
            return RecoveryOutcome(
                strategy="human_review",
                result=current_result,
                checks=list(current_checks),
                passed=False,
                needs_human=True,
            )

        # Stop after two non-human attempts.
        if non_human_attempts >= 2 and not _passes(current_checks, ctx.schema):
            return RecoveryOutcome(
                strategy="human_review",
                result=current_result,
                checks=list(current_checks),
                passed=False,
                needs_human=True,
            )

    return RecoveryOutcome(
        strategy=ctx.attempted[-1] if ctx.attempted else "none",
        result=current_result,
        checks=list(current_checks),
        passed=_passes(current_checks, ctx.schema),
        needs_human=not _passes(current_checks, ctx.schema),
    )
