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
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Mapping, Sequence

from ..errors import SpendCapExceeded
from ..observability import CostLedger
from ..schemas import KindSchema
from .extraction import ExtractionResult, Extractor
from .parsing import Block, OcrProvider
from .verifier import CheckResult, failed_fields, verify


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
    ctx.ledger.add(
        "extract",
        cost_cents=result.cost_cents,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
    )
    checks = verify(result, ctx.blocks, ctx.schema)
    return result, checks


def _passes(checks: Sequence[CheckResult], schema: KindSchema) -> bool:
    """A strict-tier failure blocks; relaxed failures are advisory."""
    for c in checks:
        if c.passed:
            continue
        spec = schema.fields.get(c.field_name)
        if spec is not None and spec.tier == "strict":
            return False
    return True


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
