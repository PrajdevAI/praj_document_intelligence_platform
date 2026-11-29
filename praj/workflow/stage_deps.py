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

from functools import lru_cache
from typing import Any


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
    return deps
