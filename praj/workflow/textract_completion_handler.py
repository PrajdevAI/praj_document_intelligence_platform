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
    # DeployH-22 (2026-12-01): earlier import was `from ..io.checkpoints
    # import S3CheckpointStore`, but praj/io/ has never existed -- the
    # `# type: ignore` masked it in static analysis. The production
    # Lambda runtime would hit ImportError on every real Textract SNS
    # callback; tests masked this because they always inject
    # `clients=(textract, sfn, store)` and never call _get_clients().
    # The real store class lives in stage_deps as `_S3CheckpointStore`;
    # aliased on import so the local name reads naturally.
    from .stage_deps import _S3CheckpointStore as S3CheckpointStore

    # _S3CheckpointStore.__init__(self, s3, bucket) requires the bucket
    # at construction time. The CFN env var is available on the real
    # Lambda; the same env is also read below in handler().
    store = S3CheckpointStore(
        boto3.client("s3"),
        bucket=os.environ.get("PRAJ_INGEST_BUCKET", "praj-ingest"),
    )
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
            blk: dict[str, Any] = {
                "id": b.get("Id"),
                "page": b.get("Page", 1),
                "kind": b.get("BlockType", "WORD"),
                "text": b.get("Text", ""),
                "bbox": _bbox(b),
            }
            # DeployH-44: keep structure Textract already gave us. Pre-fix
            # Relationships were dropped, so CELL blocks arrived with no
            # text and no row/column -- line items were unrecoverable and
            # the model could only cite whole LINEs ("Total Due: $536.25").
            children = _child_ids(b)
            if children:
                blk["children"] = children
            if b.get("BlockType") in ("CELL", "MERGED_CELL"):
                blk["row"] = b.get("RowIndex")
                blk["col"] = b.get("ColumnIndex")
            blocks.append(blk)
        next_token = resp.get("NextToken")
        if not next_token:
            break
    return _reconstruct_structure(blocks)


def _child_ids(b: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for rel in b.get("Relationships") or []:
        if rel.get("Type") == "CHILD":
            ids.extend(rel.get("Ids") or [])
    return ids


def _reconstruct_structure(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """DeployH-44: give CELL blocks their text and table id.

    Textract CELL blocks carry no ``Text``; their content is the CHILD
    WORD blocks. The reconstructed text is the space-joined child words --
    the same text a ``concat_whitespace`` pointer over those words yields,
    so cell pointers stay deterministic and grounded.
    """
    by_id = {b["id"]: b for b in blocks if b.get("id")}
    for b in blocks:
        if b.get("kind") == "TABLE":
            for cid in b.get("children") or ():
                cell = by_id.get(cid)
                if cell is not None:
                    cell["table_id"] = b["id"]
    for b in blocks:
        if b.get("kind") in ("CELL", "MERGED_CELL") and not b.get("text"):
            words = [
                by_id[c].get("text", "")
                for c in b.get("children") or ()
                if c in by_id and by_id[c].get("kind") == "WORD"
            ]
            b["text"] = " ".join(w for w in words if w)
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
            from ..security import mask_blocks
            # DeployH-37 (2026-12-03): read PRAJ_PII_DEFAULT_ON_KINDS
            # directly from env. The prior ``get_settings()`` call pulled
            # in the full config hydration path -- including the JWT
            # secret check at praj/config.py:202-206 -- which in prod
            # raised ``RuntimeError: PRAJ_JWT_SECRET must be set in
            # prod``. This Lambda is an internal SNS consumer, not an
            # API gateway; it does not issue, verify, or carry any JWT
            # authority. Decoupling from get_settings() removes the
            # unnecessary JWT dependency without changing any external
            # behaviour. Default list is kept byte-identical to the
            # default at praj/config.py:240 so masking behaviour is
            # unchanged when the env var is unset.
            _pii_default = os.environ.get(
                "PRAJ_PII_DEFAULT_ON_KINDS",
                "invoice,bank_statement,payslip",
            )
            _pii_kinds = {p.strip() for p in _pii_default.split(",") if p.strip()}
            if kind in _pii_kinds and blocks:
                blocks = mask_blocks(blocks)
        checkpoint_uri_written = _checkpoint.write(
            store, bucket,
            tenant_id=tenant_id, document_id=document_id, stage="parse",
            obj={"parser": "textract", "block_count": len(blocks), "blocks": blocks,
                 "async_parse": True},
        )
        # DeployH-21 (2026-12-01): rebuild a FULL StagePayload from the
        # snapshot the parse stage persisted, then overlay Textract-derived
        # fields + stage_result. Rationale: ASL ParseAsync has
        #   "ResultSelector": {"payload.$": "$"},
        #   "OutputPath": "$.payload",
        # so the next state (Classify) receives this task output verbatim
        # as its state value -- the original input is NOT merged. Without
        # the snapshot the next dispatcher validate_payload raises
        # StagePayloadError: payload missing required scalars
        # [schema_version, kind, attempt_no].
        #
        # H (262KB cap) is preserved: blocks are NOT in the output; only
        # the checkpoint URI is. The snapshot carries scalars only.
        snapshot = pending.get("payload_snapshot") or {}
        output_payload = {
            # 1) full StagePayload scalars (tenant_id/document_id already
            #    at top of snapshot; schema_version/kind/attempt_no are
            #    required; recovery_attempted/non_human_attempts/async_parse
            #    must survive the state transition).
            **snapshot,
            # 2) Textract-derived additions for downstream stages.
            "textract_job_id": job_id,
            "block_count": len(blocks),
            "checkpoint_uri": checkpoint_uri_written,
            "stage_result": {
                "status": "ok",
                "detail": f"textract parsed {len(blocks)} blocks",
                "needs_human": False,
            },
        }
        # Pre-DeployH-21 parse_pending records have no snapshot; emit the
        # legacy slim shape so an in-flight pipeline that straddles the
        # deploy still reaches a terminal state (will likely fail the
        # next validator, but the SFN Catch will route to EnqueueReview
        # rather than hang on the task token).
        if not snapshot:
            output_payload = {
                "tenant_id": tenant_id,
                "document_id": document_id,
                "textract_job_id": job_id,
                "block_count": len(blocks),
                "checkpoint_uri": checkpoint_uri_written,
                "stage_result": output_payload["stage_result"],
            }
        # DeployH-21 defence-in-depth: task_token is parse-stage-local and
        # must NEVER appear in a post-parse SFN state value. Today the
        # snapshot writer in parse.py does not include it; this pop makes
        # the invariant unconditional against future snapshot mutations
        # and against the stale-field class of bugs (SFN execution history
        # is readable by any principal with states:GetExecutionHistory).
        output_payload.pop("task_token", None)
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
