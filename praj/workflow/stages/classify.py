"""Classify stage — reads the parse checkpoint, writes a classify
checkpoint carrying the ``kind``.

Deps consumed:

- ``checkpoint_store``, ``ingest_bucket``
- ``classifier`` — optional callable ``(blocks) -> kind``. When absent
  the payload's existing ``kind`` is passed through (the FastAPI caller
  supplies it today; the classifier is a Phase-0 upgrade slot).
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..stage_dispatcher import register_stage
from . import _checkpoint

_STAGE = "classify"


def _handler(payload: dict[str, Any], deps: Mapping[str, Any]) -> dict[str, Any]:
    store = deps.get("checkpoint_store")
    bucket = deps.get("ingest_bucket", "praj-ingest")
    classifier = deps.get("classifier")

    blocks: list[dict[str, Any]] = []
    if store is not None:
        parsed = _checkpoint.read(
            store, bucket,
            tenant_id=payload["tenant_id"],
            document_id=payload["document_id"],
            stage="parse",
        )
        if parsed is not None:
            blocks = parsed.get("blocks", [])

    if callable(classifier):
        kind = classifier(blocks) or payload["kind"]
        payload["kind"] = kind

    if store is not None:
        _checkpoint.write(
            store, bucket,
            tenant_id=payload["tenant_id"],
            document_id=payload["document_id"],
            stage=_STAGE,
            obj={"kind": payload["kind"], "block_count": len(blocks)},
        )

    payload["stage_result"] = {
        "status": "ok", "detail": f"classified as {payload['kind']}",
        "needs_human": False,
    }
    return payload


register_stage(_STAGE, _handler)
