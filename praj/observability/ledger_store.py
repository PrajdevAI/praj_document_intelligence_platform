"""X2 — cost_ledger_ref S3 round-trip.

A ``LedgerStore`` is a thin "list[dict] by URI" abstraction. Prod binds
``S3LedgerStore`` to a boto3 S3 client; tests bind ``InMemoryLedgerStore``.
The dispatcher calls ``load(uri)`` on entry and ``save(uri, entries)`` on
exit so each SFN stage sees the running total written by the prior stage.

The on-disk JSON shape is a flat list of stage entries:

    [{"stage": "extract", "cost_cents": 12, "input_tokens": 400,
      "output_tokens": 80}, ...]

One entry per stage per document, matching ``CostLedger._stages``.
"""
from __future__ import annotations

import json
from typing import Any, Protocol


class LedgerStore(Protocol):
    def load(self, uri: str) -> list[dict]: ...
    def save(self, uri: str, entries: list[dict]) -> None: ...


class InMemoryLedgerStore:
    """Dict-backed store for tests + in-process runs."""

    def __init__(self) -> None:
        self._store: dict[str, list[dict]] = {}

    def load(self, uri: str) -> list[dict]:
        return list(self._store.get(uri, []))

    def save(self, uri: str, entries: list[dict]) -> None:
        # Round-trip JSON so non-serialisable payloads trip here (same as S3).
        self._store[uri] = json.loads(json.dumps(entries))


class S3LedgerStore:
    """Prod ``LedgerStore`` backed by a boto3 S3 client. The tenant tag is
    always written on PutObject so SFN IAM's tenant-tag condition still holds.
    """

    def __init__(self, s3_client: Any) -> None:
        self._s3 = s3_client

    def _parse(self, uri: str) -> tuple[str, str]:
        if not uri.startswith("s3://"):
            raise ValueError(f"ledger uri must be s3://, got {uri!r}")
        rest = uri[len("s3://"):]
        if "/" not in rest:
            raise ValueError(f"ledger uri missing key: {uri!r}")
        bucket, key = rest.split("/", 1)
        return bucket, key

    def _tenant_from_key(self, key: str) -> str:
        # Key shape per CFN IngestLambda builder:
        #   checkpoints/<tenant_id>/<document_id>/ledger.json
        parts = key.split("/")
        if len(parts) < 3 or parts[0] != "checkpoints":
            return ""
        return parts[1]

    def load(self, uri: str) -> list[dict]:
        bucket, key = self._parse(uri)
        try:
            resp = self._s3.get_object(Bucket=bucket, Key=key)
        except Exception as exc:  # NoSuchKey is a ClientError subtype
            code = getattr(getattr(exc, "response", {}), "get", lambda _k, _d: {})(
                "Error", {}
            ).get("Code") if hasattr(exc, "response") else None
            # Fall back on duck-type check so we don't import botocore here.
            if code in ("NoSuchKey", "404", "NotFound") or "NoSuchKey" in str(exc):
                return []
            raise
        body = resp["Body"].read()
        data = json.loads(body)
        if not isinstance(data, list):
            raise ValueError(f"ledger at {uri} is not a list")  # noqa: TRY004 — load-time corruption, ValueError matches caller handling
        return data

    def save(self, uri: str, entries: list[dict]) -> None:
        bucket, key = self._parse(uri)
        tenant = self._tenant_from_key(key)
        self._s3.put_object(
            Bucket=bucket,
            Key=key,
            Body=json.dumps(entries).encode("utf-8"),
            ContentType="application/json",
            Tagging=f"prajai:tenant={tenant}",
        )
