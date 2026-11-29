"""Textract async completion Lambda shim.

Flow (H2):

    Textract -> SNS -> this Lambda. Message body is JSON with
    ``JobId``, ``Status``, ``JobTag`` (we set it to ``"<tenant>:<doc>"``).
    This handler:

      1. Parses the SNS envelope, extracts tenant_id + document_id from JobTag.
      2. Loads the ``parse_pending.json`` checkpoint written by the parse stage.
      3. Pages ``textract.get_document_analysis`` for the completed JobId.
      4. Writes the merged blocks to ``parse.json`` (same shape as the sync
         branch: ``{"parser": "textract", "block_count": N, "blocks": [...]}``).
      5. Calls ``stepfunctions.send_task_success`` with the saved task token
         and an output payload the next SFN state can consume.

The clients are injected via module-level getters so tests can patch with
botocore Stubber; the real Lambda wires boto3 clients in ``handler``.

shortcut: block shape here is minimal (BlockType, Text, Id, Page) and does
not fan out table/cell relationships. Upgrade when the extractor needs
structured TABLE blocks from Textract.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

from ..data.tenancy import reset_current_tenant, set_current_tenant
from .stages import _checkpoint

_LOG = logging.getLogger(__name__)


def _get_clients() -> tuple[Any, Any, Any]:
    """Returns (textract, stepfunctions, s3_checkpoint_store)."""
    import boto3  # local import — Lambda runtime has it

    textract = boto3.client("textract")
    sfn = boto3.client("stepfunctions")
    # S3-backed checkpoint store — importing here to avoid making boto3 a
    # dev-time dependency of praj.workflow.
    from ..io.checkpoints import S3CheckpointStore  # type: ignore

    store = S3CheckpointStore(boto3.client("s3"))
    return textract, sfn, store


def _iter_authorised_records(event: dict[str, Any]) -> list[dict[str, Any]]:
    """X7 — yield parsed Message dicts from every SNS Record whose
    ``TopicArn`` matches ``PRAJ_TEXTRACT_TOPIC_ARN``. Records from an
    unexpected topic are silently skipped (an attacker could invoke us
    directly with a crafted envelope otherwise).

    When ``PRAJ_TEXTRACT_TOPIC_ARN`` is not set (dev/test), every record
    is accepted — the deployed Lambda always has it set via CFN env.
    """
    expected = os.environ.get("PRAJ_TEXTRACT_TOPIC_ARN", "")
    records = event.get("Records") or []
    if not records:
        raise ValueError("no SNS Records in event")
    out: list[dict[str, Any]] = []
    for rec in records:
        sns = rec.get("Sns") or {}
        topic = sns.get("TopicArn") or ""
        if expected and topic != expected:
            # Silently skip — X7 defence against forgery.
            continue
        msg = sns.get("Message")
        if not msg:
            continue
        out.append(json.loads(msg) if isinstance(msg, str) else msg)
    return out


def _parse_sns_envelope(event: dict[str, Any]) -> dict[str, Any]:
    """Back-compat for single-record tests."""
    msgs = _iter_authorised_records(event)
    if not msgs:
        raise ValueError("no authorised SNS records in event")
    return msgs[0]


def _collect_blocks(textract: Any, job_id: str) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    next_token: str | None = None
    while True:
        kwargs = {"JobId": job_id}
        if next_token:
            kwargs["NextToken"] = next_token
        resp = textract.get_document_analysis(**kwargs)
        for b in resp.get("Blocks", []) or []:
            blocks.append(
                {
                    "id": b.get("Id"),
                    "page": b.get("Page", 1),
                    "kind": b.get("BlockType", "WORD"),
                    "text": b.get("Text", ""),
                    "bbox": _bbox(b),
                }
            )
        next_token = resp.get("NextToken")
        if not next_token:
            break
    return blocks


def _bbox(b: dict[str, Any]) -> list[float]:
    geom = (b.get("Geometry") or {}).get("BoundingBox") or {}
    left, top = geom.get("Left", 0.0), geom.get("Top", 0.0)
    w, h = geom.get("Width", 0.0), geom.get("Height", 0.0)
    return [left, top, left + w, top + h]


def _safe_send_success(sfn: Any, *, taskToken: str, output: str) -> bool:
    """H — SFN rejects a task_token whose state has already completed
    (TaskDoesNotExist / InvalidToken). Treat both as no-op success — the
    pipeline state is already advanced; retrying the completion handler
    (SNS at-least-once) must not fail the record."""
    try:
        sfn.send_task_success(taskToken=taskToken, output=output)
        return True
    except Exception as exc:  # noqa: BLE001
        name = exc.__class__.__name__
        if name in ("TaskDoesNotExist", "InvalidToken", "TaskTimedOut"):
            _LOG.info("send_task_success idempotent no-op (%s)", name)
            return True
        _LOG.exception("send_task_success failed")
        return False


def _safe_send_failure(sfn: Any, *, taskToken: str, error: str, cause: str) -> bool:
    try:
        sfn.send_task_failure(taskToken=taskToken, error=error, cause=cause)
        return True
    except Exception as exc:  # noqa: BLE001
        name = exc.__class__.__name__
        if name in ("TaskDoesNotExist", "InvalidToken", "TaskTimedOut"):
            _LOG.info("send_task_failure idempotent no-op (%s)", name)
            return True
        _LOG.exception("send_task_failure failed")
        return False


def _process_one(
    msg: dict[str, Any], *, textract: Any, sfn: Any, store: Any, bucket: str
) -> dict[str, Any]:
    job_tag = msg.get("JobTag") or ""
    if ":" not in job_tag:
        raise ValueError(f"JobTag must be '<tenant>:<doc>', got {job_tag!r}")
    tenant_id, document_id = job_tag.split(":", 1)
    job_id = msg.get("JobId") or ""
    status = msg.get("Status") or ""

    # H — set tenant from the JobTag before any checkpoint read; the
    # `ensure_tenant_match` guard in _checkpoint.read gates on it. We
    # re-set after reading pending in case the stored tenant disagrees
    # with the externally-visible JobTag.
    token = set_current_tenant(tenant_id)
    try:
        pending = _checkpoint.read(
            store, bucket, tenant_id=tenant_id, document_id=document_id, stage="parse_pending"
        )
        if pending is None:
            raise ValueError(f"no parse_pending checkpoint for {tenant_id}:{document_id}")
        # X7 — the pending checkpoint is the authoritative source of
        # tenant_id + document_id; JobTag is advisory. Re-pin the
        # ContextVar to the stored tenant before continuing.
        stored_tenant = pending.get("tenant_id") or tenant_id
        document_id = pending.get("document_id") or document_id
        if stored_tenant != tenant_id:
            reset_current_tenant(token)
            tenant_id = stored_tenant
            token = set_current_tenant(tenant_id)
        task_token = pending["task_token"]

        if status != "SUCCEEDED":
            # X6 — ASL's ParseAsync Catch expects Praj.ParseFailed; keep the
            # cause human-readable so EnqueueReview sees job id + status.
            _safe_send_failure(
                sfn,
                taskToken=task_token,
                error="Praj.ParseFailed",
                cause=f"textract job {job_id} status={status}",
            )
            return {"ok": False, "status": status}

        blocks = _collect_blocks(textract, job_id)
        # H-PII-at-parse — mask default-on PII kinds before the blocks land
        # in the checkpoint. The kind is carried on the pending checkpoint
        # by the parse stage writer; absent → no masking.
        kind = pending.get("kind")
        if kind:
            from ..config import get_settings
            from ..security import mask_blocks
            if kind in get_settings().pii_default_on_kinds and blocks:
                blocks = mask_blocks(blocks)
        checkpoint_uri_written = _checkpoint.write(
            store, bucket,
            tenant_id=tenant_id, document_id=document_id, stage="parse",
            obj={"parser": "textract", "block_count": len(blocks), "blocks": blocks,
                 "async_parse": True},
        )
        # H — SFN task result has a 262KB cap; blocks can be MBs. Send a
        # slim payload referencing the checkpoint; the next stage reads
        # full blocks on demand.
        output_payload = {
            "tenant_id": tenant_id,
            "document_id": document_id,
            "textract_job_id": job_id,
            "block_count": len(blocks),
            "checkpoint_uri": checkpoint_uri_written,
            "stage_result": {
                "status": "ok",
                "detail": f"textract parsed {len(blocks)} blocks",
                "needs_human": False,
            },
        }
        sent_ok = _safe_send_success(
            sfn, taskToken=task_token, output=json.dumps(output_payload)
        )

        # H — once the callback is delivered, remove the parse_pending
        # record so a redrive of the SNS event (or an orphan sweep) does
        # not re-fire the callback.
        if sent_ok:
            _delete_pending(store, bucket, tenant_id, document_id)
        return {"ok": True, "block_count": len(blocks)}
    finally:
        reset_current_tenant(token)


def _delete_pending(store: Any, bucket: str, tenant_id: str, document_id: str) -> None:
    """Best-effort pending-checkpoint cleanup. Both the in-memory test
    store and the S3 store expose a ``delete`` seam; absent → no-op."""
    try:
        uri = _checkpoint.checkpoint_uri(bucket, tenant_id, document_id, "parse_pending")
        deleter = getattr(store, "delete", None)
        if callable(deleter):
            deleter(uri)
    except Exception:  # noqa: BLE001
        _LOG.exception("parse_pending cleanup failed")


def handler(event: dict[str, Any], context: Any = None, *, clients: Any = None) -> dict[str, Any]:
    """Lambda entry. ``clients=(textract, sfn, checkpoint_store)`` is a test seam.

    X7 — iterates every authorised SNS record (events can batch). Any one
    record failing raises; the caller (Lambda runtime) will redrive the
    whole batch per SNS retry policy.
    """
    textract, sfn, store = clients if clients is not None else _get_clients()
    bucket = os.environ.get("PRAJ_INGEST_BUCKET", "praj-ingest")
    msgs = _iter_authorised_records(event)
    results = [
        _process_one(msg, textract=textract, sfn=sfn, store=store, bucket=bucket)
        for msg in msgs
    ]
    # Preserve the single-record shape for backward compatibility with
    # tests + callers that expect {"ok": bool, "block_count": N}.
    if len(results) == 1:
        return results[0]
    return {"ok": all(r.get("ok") for r in results), "processed": len(results)}
