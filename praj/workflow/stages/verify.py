"""Verify stage — reads parse + extract checkpoints, runs the verifier,
raises ``ValidationFailed`` or ``EvidenceMismatch`` with stable codes
only (H5 — no document text in error messages).

The stage writes a ``verify`` checkpoint listing per-field check results
so EnqueueReview and Recover downstream stages have the full picture
without re-running verify.

Deps consumed:

- ``checkpoint_store``, ``ingest_bucket``
- ``schema`` — a ``KindSchema`` (resolved by the caller from the
  payload's ``kind`` + ``schema_version``)
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...engines.extraction import ExtractionResult
from ...engines.schema_mapping import result_from_checkpoint
from ...engines.verifier import CheckResult, is_blocking, verify
from ...errors import EvidenceMismatch, ValidationFailed
from ..stage_dispatcher import register_stage
from . import _checkpoint

_STAGE = "verify"


def _result_from_checkpoint(chk: dict[str, Any]) -> ExtractionResult:
    # DeployH-44: shared with the recover stage; tolerates pre-DeployH-44
    # checkpoints (no normalized / field_classes / mapping keys).
    return result_from_checkpoint(chk)


def _handler(payload: dict[str, Any], deps: Mapping[str, Any]) -> dict[str, Any]:
    store = deps.get("checkpoint_store")
    bucket = deps.get("ingest_bucket", "praj-ingest")
    schema = deps.get("schema")

    if store is None or schema is None:
        raise ValueError("verify stage requires checkpoint_store and schema deps")

    parse_chk = _checkpoint.read(
        store, bucket, tenant_id=payload["tenant_id"],
        document_id=payload["document_id"], stage="parse",
    )
    extract_chk = _checkpoint.read(
        store, bucket, tenant_id=payload["tenant_id"],
        document_id=payload["document_id"], stage="extract",
    )
    if extract_chk is None or parse_chk is None:
        raise ValueError("verify stage requires parse + extract checkpoints")

    blocks = parse_chk.get("blocks", [])
    result = _result_from_checkpoint(extract_chk)
    checks: list[CheckResult] = verify(result, blocks, schema)

    _checkpoint.write(
        store, bucket, tenant_id=payload["tenant_id"],
        document_id=payload["document_id"], stage=_STAGE,
        obj={
            "checks": [
                {"field": c.field_name, "check": c.check, "passed": c.passed,
                 "severity": c.severity}
                for c in checks
            ],
        },
    )

    # H5 — stable code + field, no document text. Strict-tier failure
    # blocks; relaxed failures are advisory and leave the payload ok.
    # The handler raises without mutating the payload — SFN only sees the
    # error class name; EnqueueReview reads failure detail from the verify
    # checkpoint written above.
    for c in checks:
        # DeployH-44: advisory checks (additional fields, line items,
        # arithmetic) are recorded above but never block.
        if not is_blocking(c, schema):
            continue
        code = "evidence_mismatch" if c.check == "evidence_present" else "field_mismatch"
        if code == "evidence_mismatch":
            raise EvidenceMismatch(code=code, field=c.field_name)
        raise ValidationFailed(code=code, field=c.field_name)

    payload["stage_result"] = {
        "status": "ok",
        "detail": f"verified {len(checks)} checks",
        "needs_human": False,
    }
    return payload


register_stage(_STAGE, _handler)
