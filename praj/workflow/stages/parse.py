"""Parse stage — writes the parsed-blocks checkpoint.

H2 — the ASL has a Choice upstream of this state that routes to either a
sync invoke (``async_parse=False``, digital PDFs) or a
``waitForTaskToken`` invoke (``async_parse=True``, Textract async start).

Sync branch
-----------
The handler's job is only to persist the blocks it receives via
``deps["blocks"]`` and return ``stage_result.status="ok"``.

Async branch (``async_parse=True``)
-----------------------------------
The ASL supplies the SFN task token on ``payload["task_token"]`` (via
``TaskToken.$ = "$$.Task.Token"``). The handler calls
``textract.start_document_analysis`` against the S3 source, writes a
``parse_pending.json`` checkpoint carrying ``{task_token, textract_job_id,
tenant_id, document_id, started_at}``, and returns
``stage_result.status="pending"``. The task token is **not** sent back
to SFN from here — ``praj.workflow.textract_completion_handler`` does
that when Textract fires SNS.

Deps consumed:

- ``checkpoint_store``, ``ingest_bucket``
- ``blocks`` — sync branch only; list[Block] from the parser
- ``parser_name`` — short identifier logged in the checkpoint
- ``textract_client`` — async branch only; anything exposing
  ``start_document_analysis(**kwargs)``
- ``textract_sns_topic_arn`` — async branch only
- ``textract_role_arn`` — async branch only
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from ..stage_dispatcher import register_stage
from . import _checkpoint

_STAGE = "parse"


def _parse_s3_uri(uri: str) -> tuple[str, str]:
    """``s3://bucket/key/with/slashes`` -> ``("bucket", "key/with/slashes")``."""
    if not uri.startswith("s3://"):
        raise ValueError(f"source_uri must be s3:// for async parse, got {uri!r}")
    rest = uri[len("s3://"):]
    if "/" not in rest:
        raise ValueError(f"s3 uri missing key: {uri!r}")
    bucket, key = rest.split("/", 1)
    if not bucket or not key:
        raise ValueError(f"malformed s3 uri: {uri!r}")
    return bucket, key


def _handler(payload: dict[str, Any], deps: Mapping[str, Any]) -> dict[str, Any]:
    store = deps.get("checkpoint_store")
    bucket = deps.get("ingest_bucket", "praj-ingest")
    async_parse = bool(payload.get("async_parse", False))
    tenant_id = payload["tenant_id"]
    document_id = payload["document_id"]

    if not async_parse:
        blocks = deps.get("blocks") or []
        parser_name = deps.get("parser_name", "unknown")
        # H-PII-at-parse — mask default-on PII kinds before the blocks land
        # in the checkpoint. Matches praj.workflow.run_pipeline (step 3).
        from ...config import get_settings
        from ...security import mask_blocks
        if payload["kind"] in get_settings().pii_default_on_kinds and blocks:
            blocks = mask_blocks(blocks)
        if store is not None:
            _checkpoint.write(
                store,
                bucket,
                tenant_id=tenant_id,
                document_id=document_id,
                stage=_STAGE,
                obj={
                    "parser": parser_name,
                    "block_count": len(blocks),
                    "blocks": blocks,
                    "async_parse": False,
                },
            )
        payload["stage_result"] = {
            "status": "ok",
            "detail": f"parsed {len(blocks)} blocks (sync)",
            "needs_human": False,
        }
        return payload

    # Async branch — start Textract, write parse_pending checkpoint.
    textract = deps.get("textract_client")
    sns_topic = deps.get("textract_sns_topic_arn")
    role_arn = deps.get("textract_role_arn")
    if textract is None or not sns_topic or not role_arn:
        raise ValueError(
            "async parse requires textract_client, textract_sns_topic_arn, "
            "textract_role_arn in deps"
        )
    source_uri = payload.get("source_uri")
    if not source_uri:
        raise ValueError("async parse requires payload['source_uri']")
    src_bucket, src_key = _parse_s3_uri(source_uri)
    task_token = payload.get("task_token")
    if not task_token:
        raise ValueError("async parse requires payload['task_token'] from SFN")

    job_tag = f"{tenant_id}:{document_id}"
    # DeployH-34 (2026-12-02): OutputConfig deliberately omitted.
    # Textract writes its OutputConfig result to S3 under its own
    # service identity, which requires a kms:Encrypt/GenerateDataKey
    # grant on the CMK that encrypts the destination bucket. We do NOT
    # consume that S3 write anywhere -- textract_completion_handler.py
    # at line 105 paginates `get_document_analysis(JobId=...)` via the
    # Textract API. The OutputConfig was vestigial.
    #
    # Impact on tenant isolation: NONE. The JobId is known only to
    # this pipeline (returned from StartDocumentAnalysis, stored in
    # parse_pending.json); the completion handler re-fetches results
    # via the Textract API under its own IAM-scoped role; tenant
    # routing is preserved via the JobTag (`tenant_id:document_id`)
    # and the parse_pending snapshot's tenant_id field.
    #
    # Impact on IAM: narrows the CMK blast radius. Previously we were
    # considering granting textract.amazonaws.com kms:Decrypt +
    # GenerateDataKey + DescribeKey on TenantKmsKey (DeployH-33
    # proposal, probe-disproven and reverted). No such grant needed
    # now. The caller's kms:Decrypt on AppStageExecutionRole covers
    # the synchronous S3 read during the Start call.
    #
    # Root cause confirmation: scripts/probe_textract_outputconfig.ps1
    # ran twice -- without OutputConfig succeeded (JobId returned),
    # with OutputConfig failed with InvalidS3ObjectException. The
    # error is Textract's canonical signal for "I can read the source
    # but cannot write the output" when the destination bucket is
    # CMK-encrypted and the Textract service principal lacks encrypt
    # permission on that CMK.
    kwargs = {
        "DocumentLocation": {"S3Object": {"Bucket": src_bucket, "Name": src_key}},
        "FeatureTypes": ["TABLES", "FORMS"],
        "NotificationChannel": {
            "SNSTopicArn": sns_topic,
            "RoleArn": role_arn,
        },
        "JobTag": job_tag,
        # DeployH-30 (2026-12-02): ClientRequestToken must match the
        # Textract regex ^[a-zA-Z0-9-_]+$. Prior code used task_token[:64]
        # but SFN task tokens are base64-encoded and contain `+`, `/`, `=`
        # which botocore's client-side validator rejects with
        # ParamValidationError before the HTTP call is made. Use the
        # document_id uuid hex: 32 chars of [0-9a-f], within Textract's
        # 64-char limit, deterministic per document (SFN retries inside
        # the 5-minute idempotency window get the same Textract JobId --
        # also saves cost on retries).
        "ClientRequestToken": payload["document_id"],
    }
    # H — wrap the AWS call; re-raise as Praj.ParseFailed so the ASL's
    # ParseAsync Catch routes correctly. Only the AWS error code (not the
    # message) is carried forward so document text cannot leak via Cause.
    try:
        resp = textract.start_document_analysis(**kwargs) or {}
    except Exception as exc:
        from botocore.exceptions import ParamValidationError

        from ...errors import ParseFailed
        code = "textract_failed"
        aws_code = None
        err = getattr(exc, "response", None)
        if isinstance(err, dict):
            aws_code = (err.get("Error") or {}).get("Code")
        # DeployH-32 (2026-12-02): botocore ParamValidationError fires
        # BEFORE the HTTP call -- the message names the offending param
        # (e.g. ``Unknown parameter in OutputConfig: "S3KeyPrefix"``)
        # and contains no document text. Surfacing it in SFN cause means
        # the next time a Textract param drifts the operator sees the
        # exact param without running a local reproducer. ClientError
        # messages (which may carry PII from Textract) stay suppressed --
        # only the AWS error code is forwarded for those.
        if isinstance(exc, ParamValidationError):
            detail = f"ParamValidationError: {str(exc).splitlines()[-1][:200]}"
        else:
            detail = aws_code or exc.__class__.__name__
        raise ParseFailed(f"{code}:{detail}") from exc
    job_id = resp.get("JobId", "")

    if store is not None:
        # DeployH-21 (2026-12-01): persist every StagePayload scalar the
        # downstream Classify dispatcher-validator requires. ASL ParseAsync
        # has `OutputPath: $.payload`, so the SFN state value after resume
        # is whatever the completion handler sends in send_task_success --
        # the full input payload is NOT merged. The completion handler
        # must therefore rebuild a complete payload from this snapshot.
        # Keys mirror _REQUIRED_SCALARS plus the H-conditional ones
        # (source_uri, file_hash, recovery_attempted, non_human_attempts,
        # async_parse, cost_ledger_ref). The flat tenant_id, document_id,
        # kind keys stay at the top level for back-compat with the
        # completion handler's existing JobTag parsing path.
        _checkpoint.write(
            store,
            bucket,
            tenant_id=tenant_id,
            document_id=document_id,
            stage="parse_pending",
            obj={
                "task_token": task_token,
                "textract_job_id": job_id,
                "tenant_id": tenant_id,
                "document_id": document_id,
                "kind": payload["kind"],
                "started_at": datetime.now(UTC).isoformat(),
                "payload_snapshot": {
                    "document_id": document_id,
                    "tenant_id": tenant_id,
                    "schema_version": payload["schema_version"],
                    "kind": payload["kind"],
                    "attempt_no": payload["attempt_no"],
                    "recovery_attempted": list(payload.get("recovery_attempted", [])),
                    "non_human_attempts": int(payload.get("non_human_attempts", 0)),
                    "source_uri": payload.get("source_uri"),
                    "file_hash": payload.get("file_hash"),
                    "async_parse": True,
                    "cost_ledger_ref": payload.get("cost_ledger_ref"),
                },
            },
        )

    payload["stage_result"] = {
        "status": "pending",
        "detail": f"textract job {job_id} started",
        "needs_human": False,
    }
    payload["textract_job_id"] = job_id
    return payload


register_stage(_STAGE, _handler)
