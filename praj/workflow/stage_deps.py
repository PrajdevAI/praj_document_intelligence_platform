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


# DeployH-28 (2026-12-02): tenant-scoped boto3 clients via sts:AssumeRole.
# The AppFunction's own role (LambdaExecutionRole) has no session tag --
# SFN invokes Lambda via lambda:invoke which does not propagate the
# invoker session tag. Pre-fix, every tag-conditional IAM check
# (s3:PutObject, bedrock:InvokeModel, kms:Sign, ...) failed with
# AccessDenied because ${aws:PrincipalTag/tenant_id} was always empty.
#
# Flow:
#   1. build_deps reads payload["tenant_id"].
#   2. _tenant_session(tenant_id) calls sts:AssumeRole on
#      PRAJ_STAGE_ROLE_ARN with Tags=[{Key:"tenant_id",Value:tenant_id}].
#      The returned credentials carry aws:PrincipalTag/tenant_id, so
#      every tenant-conditional permission on AppStageExecutionRole
#      fires correctly.
#   3. Per-tenant boto3 Session is cached by (tenant_id,) with a TTL
#      just under the STS 15-minute session cap (600 s + 30 s skew).
#   4. Each service client (S3 / Textract / Bedrock / KMS) is built
#      against that Session. SFN stays on a tenant-independent cache
#      since task-token actions are Resource: "*" per AWS docs.
#
# Dev / unit-test path (no PRAJ_STAGE_ROLE_ARN set) falls back to the
# legacy single-process client cache -- preserves backward compat with
# tests that don't want to exercise AssumeRole.


import time

_LEGACY_CLIENTS: dict[str, Any] = {}


def _legacy_client(service: str) -> Any:
    """Dev / test fallback — direct boto3.client when no stage role
    ARN is configured. One cache per service per process."""
    import boto3
    cached = _LEGACY_CLIENTS.get(service)
    if cached is not None:
        return cached
    client = boto3.client(service)
    _LEGACY_CLIENTS[service] = client
    return client


# Cache: tenant_id -> (expires_at_epoch_seconds, boto3.Session)
_TENANT_SESSIONS: dict[str, tuple[float, Any]] = {}
_SESSION_TTL_SECONDS = 600  # cache for 10 min; STS session lifetime 900 s


def _assume_tenant_session(tenant_id: str, stage_role_arn: str) -> Any:
    """sts:AssumeRole with tenant_id as a session tag; return a boto3
    Session carrying the temp creds."""
    import boto3
    sts = boto3.client("sts")
    resp = sts.assume_role(
        RoleArn=stage_role_arn,
        RoleSessionName=f"praj-stage-{tenant_id}"[:64],
        DurationSeconds=900,
        Tags=[{"Key": "tenant_id", "Value": tenant_id}],
    )
    creds = resp["Credentials"]
    return boto3.Session(
        aws_access_key_id=creds["AccessKeyId"],
        aws_secret_access_key=creds["SecretAccessKey"],
        aws_session_token=creds["SessionToken"],
    )


def _tenant_session(tenant_id: str) -> Any | None:
    """Return a boto3 Session scoped to tenant_id. Falls back to None
    (caller uses legacy clients) when PRAJ_STAGE_ROLE_ARN is unset --
    the dev / unit-test path."""
    stage_role_arn = os.environ.get("PRAJ_STAGE_ROLE_ARN") or ""
    if not stage_role_arn:
        return None

    now = time.time()
    cached = _TENANT_SESSIONS.get(tenant_id)
    if cached is not None and cached[0] > now + 30:  # 30s skew buffer
        return cached[1]

    sess = _assume_tenant_session(tenant_id, stage_role_arn)
    _TENANT_SESSIONS[tenant_id] = (now + _SESSION_TTL_SECONDS, sess)
    return sess


def _client(service: str, session: Any | None) -> Any:
    """Build a boto3 client against the tenant session if present,
    else fall back to the shared legacy (no-session-tag) client."""
    if session is None:
        return _legacy_client(service)
    return session.client(service)


# Public wrappers -- each takes the tenant session (or None) and returns
# the appropriate client. Call sites in build_deps pass the session once.
def _s3_client(session: Any | None = None) -> Any:
    return _client("s3", session)


def _textract_client(session: Any | None = None) -> Any:
    return _client("textract", session)


@lru_cache(maxsize=1)
def _sfn_client() -> Any:
    """SFN callbacks are NOT tenant-scoped at IAM (SendTaskSuccess/
    Failure/Heartbeat use Resource: "*" per AWS docs -- DeployH-28).
    Shared legacy client is fine."""
    import boto3
    return boto3.client("stepfunctions")


def _bedrock_client(session: Any | None = None) -> Any:
    return _client("bedrock-runtime", session)


def _kms_client(session: Any | None = None) -> Any:
    """DeployH-23 KMS client for the export_evidence signer; DeployH-28
    routes through the tenant session so kms:Sign on TenantSigningKey
    is evaluated under the tagged principal."""
    return _client("kms", session)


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
    # DeployH-28 (2026-12-02): assume AppStageExecutionRole with the
    # payload's tenant_id as a session tag BEFORE any tenant-conditional
    # boto3 call. The returned Session carries aws:PrincipalTag/tenant_id
    # so every IAM Condition on the stage role fires correctly. When
    # PRAJ_STAGE_ROLE_ARN is unset (dev / unit tests), _tenant_session
    # returns None and the legacy single-process clients are used.
    _stage_session = _tenant_session(payload.get("tenant_id") or "")
    s3 = _s3_client(_stage_session)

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
    # DeployH-44: one resolution path for every stage -- tenant schema,
    # else __default__, with the tenant's extension merged on top. The
    # SAME object is handed to the extractor (prompt), verify and recover,
    # so they can no longer disagree on field names.
    try:
        schema = registry.resolve(tenant_id, kind)
    except KeyError:
        schema = None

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
        # DeployH-30 (2026-12-02): arrival.py:_handler guards both the
        # dedupe lookup and the Document insert on
        #     if session is not None and file_hash:
        # Pre-fix this key was absent from deps -- the guard always
        # failed, Document was never inserted, and every downstream
        # stage that called DocumentRepo(session).get(doc_id) raised
        # ValueError: document ... not found. file_hash arrives on the
        # payload from IngestLambda (X13 ingest-boundary compute).
        "file_hash": payload.get("file_hash"),
    }

    if stage_name == "parse":
        deps["textract_client"] = _textract_client(_stage_session)
        deps["textract_sns_topic_arn"] = settings.textract_sns_topic_arn
        deps["textract_role_arn"] = settings.textract_role_arn
    if stage_name in ("extract", "recover"):
        from ..engines.bedrock_extractor import BedrockExtractor
        # DeployH-41 (2026-12-03): propagate tenant_id into the
        # extractor so BedrockExtractor._resolve_model_id's H3 allowlist
        # can find the per-tenant application inference profile in
        # settings.tenant_inference_profiles. Pre-fix the constructor
        # was called with the client only; tenant_id defaulted to ""
        # and _resolve_model_id bailed to the global bedrock_model_id,
        # silently invoking the system cross-region profile under IAM
        # that only permits the tenant-tagged app profile ->
        # AccessDeniedException.
        deps["extractor"] = BedrockExtractor(
            client=_bedrock_client(_stage_session),
            tenant_id=payload.get("tenant_id") or "",
            # DeployH-44: root-cause fix for the staging E2E failure. Pre-fix
            # no schema/field list reached the extractor, so the prompt said
            # "Fields to extract: ALL" and the model invented names
            # (company_name, total_due) the verifier never looked for.
            schema=schema,
        )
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
                client=_kms_client(_stage_session),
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
