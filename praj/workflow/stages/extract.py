"""Extract stage — reads parse+classify checkpoints, invokes the
extractor, writes an extractions checkpoint.

D2 — the per-document spend cap is pre-flight checked before the
extractor is called (mirrors ``praj.workflow.run_pipeline``). A cap trip
raises ``SpendCapExceeded`` and leaves the payload status as
``spend_cap_exceeded`` for the ASL to route to EnqueueReview.

Deps consumed:

- ``checkpoint_store``, ``ingest_bucket``
- ``extractor`` — an ``Extractor`` (``extraction.Extractor`` protocol)
- ``spend_cap_cents`` — override the ``settings.per_doc_spend_cap_cents``
  default; the stage reads settings when absent
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...config import get_settings
from ...engines.schema_mapping import finalize, result_to_checkpoint
from ...errors import SpendCapExceeded
from ...observability import CostLedger
from ..stage_dispatcher import register_stage
from . import _checkpoint

_STAGE = "extract"


def _handler(payload: dict[str, Any], deps: Mapping[str, Any]) -> dict[str, Any]:
    store = deps.get("checkpoint_store")
    bucket = deps.get("ingest_bucket", "praj-ingest")
    extractor = deps.get("extractor")
    ledger: CostLedger = deps["ledger"]
    settings = get_settings()
    cap = int(deps.get("spend_cap_cents", settings.per_doc_spend_cap_cents))
    estimate = settings.max_extract_call_cost_cents

    if store is None or extractor is None:
        raise ValueError("extract stage requires checkpoint_store and extractor deps")

    # D2 pre-flight BEFORE paying.
    if ledger.would_exceed(estimate, cap):
        payload["stage_result"] = {
            "status": "spend_cap_exceeded",
            "detail": f"pre-flight {estimate}c would exceed cap {cap}c",
            "needs_human": True,
        }
        raise SpendCapExceeded(
            f"document {payload['document_id']}: pre-flight estimate "
            f"{estimate}c would exceed cap {cap}c"
        )

    parse_chk = _checkpoint.read(
        store, bucket,
        tenant_id=payload["tenant_id"],
        document_id=payload["document_id"],
        stage="parse",
    )
    blocks = (parse_chk or {}).get("blocks", [])

    result = extractor.extract(blocks, kind=payload["kind"])
    # DeployH-44: map the extractor output onto the same versioned schema
    # the verify + recover stages check against (canonical names,
    # additional fields kept with evidence, normalized values).
    schema = deps.get("schema")
    if schema is not None:
        result = finalize(result, schema, blocks)
    ledger.add(
        "extract",
        cost_cents=result.cost_cents,
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
    )

    _checkpoint.write(
        store, bucket,
        tenant_id=payload["tenant_id"],
        document_id=payload["document_id"],
        stage=_STAGE,
        obj=result_to_checkpoint(result),
    )

    payload["stage_result"] = {
        "status": "ok", "detail": f"extracted {len(result.values)} fields",
        "needs_human": False,
    }
    return payload


register_stage(_STAGE, _handler)
