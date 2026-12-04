"""Persist stage — writes the final extraction row + flips doc status.

H3 — before writing, the payload's ``schema_version`` is compared against
the document's registered ``schema_version``; a mismatch raises
``SchemaVersionDrift`` (ASL catches to EnqueueReview with a flag; an
operator reprocesses under a new ``document_id``).

The ledger is flushed through CostRepo; the C6 upsert collapses retries
with the same attempt_no.

Deps consumed: ``session`` (required), ``checkpoint_store``,
``ingest_bucket``, ``model_id`` + ``prompt_version`` (metadata on the
Extraction row).
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...config import get_settings
from ...data.models import Extraction
from ...data.repositories import CostRepo, DocumentRepo, ExtractionRepo
from ...engines.schema_mapping import to_record
from ...errors import SchemaVersionDrift
from ..stage_dispatcher import register_stage
from . import _checkpoint

_STAGE = "persist"


def _handler(payload: dict[str, Any], deps: Mapping[str, Any]) -> dict[str, Any]:
    session = deps.get("session")
    store = deps.get("checkpoint_store")
    bucket = deps.get("ingest_bucket", "praj-ingest")
    ledger = deps["ledger"]
    if session is None or store is None:
        raise ValueError("persist stage requires session + checkpoint_store deps")

    doc_repo = DocumentRepo(session)
    doc = doc_repo.get(payload["document_id"])
    if doc is None:
        raise ValueError(f"document {payload['document_id']} not found")

    # H3 — schema drift guard.
    if int(doc.schema_version) != int(payload["schema_version"]):
        raise SchemaVersionDrift(
            f"document {doc.id}: payload v{payload['schema_version']} "
            f"vs stored v{doc.schema_version}"
        )

    # Pick the latest extraction result: recover checkpoint (values only)
    # layered over the extract checkpoint (pointers). Extract is always
    # written; recover is only written when the ladder ran.
    ext = _checkpoint.read(
        store, bucket, tenant_id=payload["tenant_id"],
        document_id=doc.id, stage="extract",
    )
    rec = _checkpoint.read(
        store, bucket, tenant_id=payload["tenant_id"],
        document_id=doc.id, stage="recover",
    )
    if ext is None:
        raise ValueError("persist stage requires extract checkpoint")

    settings = get_settings()
    # DeployH-44: take values AND pointers from the same checkpoint. A
    # post-DeployH-44 recover checkpoint carries its own pointers; a
    # legacy one (values only) falls back to the extract pointers, which
    # was the pre-DeployH-44 behaviour.
    src = rec if (rec and rec.get("pointers")) else ext
    values = (rec or ext).get("values", {})
    pointers = src.get("pointers") or {}
    record = to_record(
        pointers, values,
        normalized=src.get("normalized"),
        field_classes=src.get("field_classes"),
        mapping=src.get("mapping"),
    )

    ExtractionRepo(session).add(
        Extraction(
            document_id=doc.id, tenant_id=doc.tenant_id,
            model_id=deps.get("model_id", settings.bedrock_model_id),
            prompt_version=deps.get(
                "prompt_version", f"{doc.kind}:v{doc.schema_version}"
            ),
            record=record, accepted=True,
        )
    )
    doc.status = "done"
    ledger.flush(CostRepo(session))

    payload["stage_result"] = {
        "status": "ok", "detail": "persisted", "needs_human": False,
    }
    return payload


register_stage(_STAGE, _handler)
