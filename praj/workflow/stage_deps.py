"""X14 — per-stage deps builder used by the Lambda stage branch.

``lambda_handler.handler`` calls :func:`build_deps` before dispatching
each SFN-invoked stage. The builder:

- opens a DB session (via ``session_scope``);
- wires the S3-backed checkpoint store and ledger store so the
  dispatcher's X2 round-trip and every stage's ``_checkpoint.*`` call
  land against the deployed bucket;
- attaches stage-specific clients (Textract for ``parse``, Bedrock for
  ``extract``/``recover``);
- resolves the per-tenant schema from the registry.

The returned dict includes a ``session_cm`` the caller must close in a
``finally`` block.

The clients are each ``lru_cache``-wrapped so a warm Lambda does not
re-allocate them per invocation.
"""
from __future__ import annotations

import logging
import os
from functools import lru_cache
from typing import Any

_LOG = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _s3_client() -> Any:
    import boto3  # local import — dev tests don't need boto3
    return boto3.client("s3")


@lru_cache(maxsize=1)
def _textract_client() -> Any:
    import boto3
    return boto3.client("textract")


@lru_cache(maxsize=1)
def _sfn_client() -> Any:
    import boto3
    return boto3.client("stepfunctions")


@lru_cache(maxsize=1)
def _bedrock_client() -> Any:
    import boto3
    return boto3.client("bedrock-runtime")


@lru_cache(maxsize=1)
def _kms_client() -> Any:
    """DeployH-23 — lazy KMS client for the export_evidence signer."""
    import boto3
    return boto3.client("kms")


class _S3CheckpointStore:
    """Prod ``CheckpointStore``. Writes ``prajai:tenant`` tag on every PUT."""

    def __init__(self, s3: Any, bucket: str) -> None:
        self._s3 = s3
        self._bucket = bucket

    def _parse(self, uri: str) -> tuple[str, str]:
        if not uri.startswith("s3://"):
            raise ValueError(f"checkpoint uri must be s3://, got {uri!r}")
        rest = uri[len("s3://"):]
        bucket, _, key = rest.partition("/")
        if not bucket or not key:
            raise ValueError(f"malformed s3 uri: {uri!r}")
        return bucket, key

    def put(self, uri: str, obj: dict[str, Any], *, tenant_id: str) -> None:
        import json
        bucket, key = self._parse(uri)
        self._s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=json.dumps(obj).encode("utf-8"),
            ContentType="application/json",
            Tagging=f"prajai:tenant={tenant_id}",
        )

    def get(self, uri: str) -> dict[str, Any] | None:
        import json
        bucket, key = self._parse(uri)
        try:
            resp = self._s3.get_object(Bucket=bucket, Key=key)
        except Exception as exc:
            if "NoSuchKey" in str(exc):
                return None
            raise
        return json.loads(resp["Body"].read())

    def delete(self, uri: str) -> None:
        bucket, key = self._parse(uri)
        try:
            self._s3.delete_object(Bucket=bucket, Key=key)
        except Exception:  # noqa: BLE001, S110 — best-effort cleanup of orphaned checkpoint
            pass


def build_deps(stage_name: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Build the ``deps`` mapping the dispatcher passes to each stage.

    The caller owns the DB session lifetime — close via
    ``deps['session_cm'].__exit__(None, None, None)`` in a finally block.
    """
    from ..config import get_settings
    from ..data.db import session_scope
    from ..observability.ledger_store import S3LedgerStore
    from ..schemas import get_registry

    settings = get_settings()
    s3 = _s3_client()

    # DeployH-25 (2026-12-01): set the tenant ContextVar BEFORE opening
    # the DB session. ``session_scope`` on Postgres enforces an R2
    # invariant at praj/data/db.py:63-69:
    #     if not _current_tenant.get():
    #         raise RuntimeError("session_scope requires an active tenant")
    # The dispatcher (stage_dispatcher.py:212) also calls
    # set_current_tenant, but that is INSIDE dispatch() -- after
    # build_deps has already tried to open the session. Pre-fix, every
    # Postgres SFN invoke hit the R2 invariant and the DeployH-23
    # silent-swallow fix correctly surfaced it instead of hiding behind
    # the "textract deps missing" red herring.
    #
    # The tenant_id is the one from the payload (validated non-empty by
    # the dispatcher's validate_payload before dispatch is called; here
    # build_deps runs ahead of dispatch, so we validate inline). The
    # tenant has already been trust-boundary-enforced at the ingest
    # edge (S3 object tag ``prajai:tenant`` -> IngestLambda ->
    # StagePayload), so trusting it here is sound.
    #
    # The token is returned on the deps dict so the handler's outer
    # finally can reset_current_tenant -- prevents cross-tenant leakage
    # on a warm container that goes on to serve a different payload.
    from ..data.tenancy import set_current_tenant
    _payload_tenant = payload.get("tenant_id") or ""
    if not _payload_tenant:
        raise RuntimeError(
            "build_deps: payload['tenant_id'] is required to open a "
            "DB session (R2 invariant in session_scope)"
        )
    _tenant_token = set_current_tenant(_payload_tenant)

    cm = session_scope()
    session = cm.__enter__()

    registry = get_registry()
    tenant_id = payload.get("tenant_id") or ""
    kind = payload.get("kind") or "invoice"
    # Fall back to the default-tenant registry when the tenant has no
    # override — matches the test-suite registry behaviour.
    if hasattr(registry, "has") and registry.has(tenant_id, kind):
        schema = registry.get(tenant_id, kind)
    else:
        schema = registry.get("__default__", kind) if hasattr(registry, "get") else None

    deps: dict[str, Any] = {
        "session": session,
        "session_cm": cm,
        # DeployH-25: the handler's finally pops this to reset the tenant
        # ContextVar; prevents warm-container cross-tenant leakage.
        "_tenant_token": _tenant_token,
        "checkpoint_store": _S3CheckpointStore(s3, bucket=settings.ingest_bucket),
        "ledger_store": S3LedgerStore(s3),
        "ingest_bucket": settings.ingest_bucket,
        "schema": schema,
    }

    if stage_name == "parse":
        deps["textract_client"] = _textract_client()
        deps["textract_sns_topic_arn"] = settings.textract_sns_topic_arn
        deps["textract_role_arn"] = settings.textract_role_arn
    if stage_name in ("extract", "recover"):
        from ..engines.bedrock_extractor import BedrockExtractor
        deps["extractor"] = BedrockExtractor(_bedrock_client())
    if stage_name == "enqueue_review":
        deps["callback_token"] = payload.get("callback_token")
    # DeployH-23 (2026-12-01): K1 evidence-pack signing. The export_evidence
    # stage was shipping unsigned bundles because no signer was wired here;
    # with PRAJ_KMS_SIGNER_KEY_ARN now populated by CFN (TenantSigningKey
    # at main.yaml:277, RSA_2048 SIGN_VERIFY), construct the KmsSigner on
    # demand. Falls through (no "signer" key in deps) when the ARN is
    # unset -- the stage handler accepts both shapes.
    if stage_name == "export_evidence":
        key_arn = settings.kms_signer_key_arn
        if key_arn:
            from ..evidence.kms_signer import KmsSigner
            deps["signer"] = KmsSigner(
                client=_kms_client(),
                key_id=key_arn,
                algorithm=settings.kms_signer_algorithm,
            )
        elif os.environ.get("AWS_EXECUTION_ENV"):
            # DeployH-23 ECC-review mitigation: emit a CloudWatch-visible
            # warning when running inside Lambda (AWS_EXECUTION_ENV set)
            # with no signer key configured. Without this, a misconfigured
            # production deploy silently reverts to unsigned packs --
            # indistinguishable from a dev run. An alarm on this message
            # closes the K1 compliance gap at the monitoring layer.
            _LOG.warning(
                "k1_compliance_gap: export_evidence stage running without "
                "a signer (PRAJ_KMS_SIGNER_KEY_ARN unset). Evidence packs "
                "will be unsigned. This is intentional in dev but a "
                "compliance incident in prod -- alarm on this log line.",
                extra={"deployh": "23", "stage": stage_name},
            )
    return deps
