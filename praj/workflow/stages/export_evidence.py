"""ExportEvidence stage — H1 ownership lands here.

The stage writes a signed evidence bundle checkpoint. Two gates MUST
both be true:

- ``doc.status == "done"`` (persist stage has flipped it)
- no pending ReviewTask for this document (ReviewTaskRepo.pending()
  filtered to the document)

Either gate missing and the stage returns ``needs_human`` without
exporting — the ASL routes to EnqueueReview.

Also handles H6: when the payload carries a ``callback_token`` (produced
by the SFN ``$$.Task.Token`` context object), it is used verbatim on the
ReviewTask row. Absent token → the ReviewTask repo's uuid fallback stays
in effect; see the EnqueueReview caller in workflow.run_pipeline.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...data.repositories import DocumentRepo, ReviewTaskRepo
from ..stage_dispatcher import register_stage
from . import _checkpoint

_STAGE = "export_evidence"


def _handler(payload: dict[str, Any], deps: Mapping[str, Any]) -> dict[str, Any]:
    session = deps.get("session")
    store = deps.get("checkpoint_store")
    bucket = deps.get("ingest_bucket", "praj-ingest")
    if session is None or store is None:
        raise ValueError(
            "export_evidence stage requires session + checkpoint_store deps"
        )

    doc = DocumentRepo(session).get(payload["document_id"])
    if doc is None:
        raise ValueError(f"document {payload['document_id']} not found")

    # H1 gate 1 — status.
    if doc.status != "done":
        payload["stage_result"] = {
            "status": "needs_human",
            "detail": f"doc.status={doc.status} (expected done)",
            "needs_human": True,
        }
        return payload

    # H1 gate 2 — no pending review for this document.
    pending = [r for r in ReviewTaskRepo(session).pending() if r.document_id == doc.id]
    if pending:
        payload["stage_result"] = {
            "status": "needs_human",
            "detail": f"{len(pending)} pending reviews",
            "needs_human": True,
        }
        return payload

    # Compose the signed evidence bundle from the extract/recover checkpoint.
    src = _checkpoint.read(
        store, bucket, tenant_id=doc.tenant_id,
        document_id=doc.id, stage="recover",
    ) or _checkpoint.read(
        store, bucket, tenant_id=doc.tenant_id,
        document_id=doc.id, stage="extract",
    ) or {}

    pack = {
        "document_id": doc.id,
        "tenant_id": doc.tenant_id,
        "schema_version": doc.schema_version,
        "values": src.get("values", {}),
        "pointers": src.get("pointers", {}),
        "exported_from": "recover" if "strategy" in src else "extract",
    }

    # DeployH-23 (2026-12-01): K1 evidence-integrity signing. Pre-this,
    # export_evidence wrote an unsigned pack -- the K1 contract was
    # effectively dead on prod. Now, when build_deps wires a KmsSigner
    # (production: PRAJ_KMS_SIGNER_KEY_ARN resolves to TenantSigningKey's
    # ARN), compute canonical_json over the unsigned pack and attach a
    # signature sub-dict. Shape matches praj.evidence.build_pack's
    # signature.json -- verifiable offline by praj-verify with the
    # public key from kms:GetPublicKey (or a local PEM). When no
    # signer is wired (dev runs + existing phase-5 unit tests), fall
    # through unsigned -- same bundle shape as pre-DeployH-23.
    signer = deps.get("signer")
    if signer is not None:
        from ...evidence import canonical_json, sha256_hex
        body = canonical_json(pack)
        signature_bytes = signer.sign(body)
        pack["signature"] = {
            "algorithm": getattr(signer, "algorithm", "RSASSA_PSS_SHA_256"),
            "key_id": getattr(signer, "key_id", ""),
            "signature_hex": signature_bytes.hex(),
            "body_sha256": sha256_hex(body),
        }

    _checkpoint.write(
        store, bucket, tenant_id=doc.tenant_id,
        document_id=doc.id, stage=_STAGE,
        obj=pack,
    )
    payload["stage_result"] = {
        "status": "ok",
        "detail": "exported" if signer is None else "exported (signed)",
        "needs_human": False,
    }
    return payload


register_stage(_STAGE, _handler)
