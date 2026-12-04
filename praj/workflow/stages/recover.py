"""Recover stage — one step of the D1 ladder per invocation.

The SFN state graph invokes this stage after a verify failure. One
strategy is attempted per call; the ladder's "stop after two non-human
attempts" rule is enforced by the ASL Choice state that reads
``non_human_attempts`` off the payload.

C1 — ``recovery_attempted`` is the SFN-side truth. On entry the handler
copies it into ``RecoveryContext.attempted``; on exit it writes the
possibly-extended list back onto the payload (sync, resolving the known
handoff delta #2).

Deps consumed: ``checkpoint_store``, ``ingest_bucket``, ``schema``,
``extractor``, ``blocks``, ``ledger``, and the optional alt-lane deps
``alt_parser``, ``dual_parser``, ``vision_extractor``, ``raw_bytes``,
``mime_type``.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...engines.recovery import SCHEMA_REMAP, RecoveryContext, run_ladder
from ...engines.schema_mapping import result_from_checkpoint, result_to_checkpoint
from ...engines.verifier import CheckResult, verify
from ...errors import NeedsHuman, SpendCapExceeded
from ..stage_dispatcher import register_stage
from . import _checkpoint

_STAGE = "recover"


def _handler(payload: dict[str, Any], deps: Mapping[str, Any]) -> dict[str, Any]:
    store = deps["checkpoint_store"]
    bucket = deps.get("ingest_bucket", "praj-ingest")
    schema = deps["schema"]
    extractor = deps["extractor"]
    ledger = deps["ledger"]
    blocks = deps.get("blocks") or []
    if not blocks:
        # DeployH-44: build_deps never supplies ``blocks``; pre-fix the
        # ladder therefore verified every attempt against an EMPTY block
        # set (every pointer "missing blocks") and could only ever end in
        # human review. Read them from the parse checkpoint, exactly as
        # the verify stage does.
        parse_chk = _checkpoint.read(
            store, bucket, tenant_id=payload["tenant_id"],
            document_id=payload["document_id"], stage="parse",
        )
        blocks = (parse_chk or {}).get("blocks", []) or []

    # Rehydrate the pre-ladder extraction + checks from the extract +
    # verify checkpoints so the ladder sees the same state the previous
    # Lambda invocation left.
    ext_chk = _checkpoint.read(
        store, bucket, tenant_id=payload["tenant_id"],
        document_id=payload["document_id"], stage="extract",
    )
    if ext_chk is None:
        raise ValueError("recover stage requires extract checkpoint")
    first_result = result_from_checkpoint(ext_chk)
    first_checks: list[CheckResult] = verify(first_result, blocks, schema)

    from ...config import get_settings
    ctx = RecoveryContext(
        tenant_id=payload["tenant_id"],
        document_id=payload["document_id"],
        schema=schema,
        blocks=list(blocks),
        extractor=extractor,
        ledger=ledger,
        spend_cap_cents=int(
            deps.get("spend_cap_cents", get_settings().per_doc_spend_cap_cents)
        ),
        alt_parser=deps.get("alt_parser"),
        dual_parser=deps.get("dual_parser"),
        vision_extractor=deps.get("vision_extractor"),
        raw_bytes=deps.get("raw_bytes"),
        mime_type=deps.get("mime_type"),
        attempted=list(payload.get("recovery_attempted", [])),
    )

    try:
        outcome = run_ladder(ctx, first_result, first_checks)
    except SpendCapExceeded:
        # C1 sync — persist whichever strategies the ctx actually tried.
        payload["recovery_attempted"] = list(ctx.attempted)
        payload["stage_result"] = {
            "status": "spend_cap_exceeded", "detail": "ladder aborted",
            "needs_human": True,
        }
        raise

    # Sync C1 state back onto the payload (SFN-side truth).
    payload["recovery_attempted"] = list(ctx.attempted)
    # H — the ASL's BumpNonHumanAttempts Pass state owns the increment; the
    # dispatcher also derives it from recovery_attempted so the payload
    # scalar is authoritative but no longer handler-mutated here.
    # DeployH-44: the free schema_remap step is not a paid/non-human
    # recovery attempt and must not consume the ASL's two-attempt budget.
    payload["non_human_attempts"] = sum(
        1 for s in ctx.attempted if s not in ("human_review", SCHEMA_REMAP)
    )

    _checkpoint.write(
        store, bucket, tenant_id=payload["tenant_id"],
        document_id=payload["document_id"], stage=_STAGE,
        obj={
            "strategy": outcome.strategy,
            "passed": outcome.passed,
            "needs_human": outcome.needs_human,
            # DeployH-44: pointers + normalized values travel with the
            # recovered values so persist never pairs recovered values
            # with the pre-recovery evidence.
            **result_to_checkpoint(outcome.result),
            "checks": [
                {"field": c.field_name, "check": c.check, "passed": c.passed,
                 "severity": c.severity}
                for c in outcome.checks
            ],
        },
    )

    if outcome.passed:
        payload["stage_result"] = {
            "status": "ok", "detail": f"recovered via {outcome.strategy}",
            "needs_human": False,
        }
        return payload

    if outcome.needs_human:
        payload["stage_result"] = {
            "status": "needs_human", "detail": outcome.strategy,
            "needs_human": True,
        }
        raise NeedsHuman(f"document {payload['document_id']} needs human review")

    payload["stage_result"] = {
        "status": "validation_failed", "detail": outcome.strategy,
        "needs_human": False,
    }
    return payload


register_stage(_STAGE, _handler)
