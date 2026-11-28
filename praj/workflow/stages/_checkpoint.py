"""S3 checkpoint helper for SFN stages.

A stage derives its checkpoint URI from scalars on the ``StagePayload`` —
never read from the payload directly. The derived URI matches the Ch.9
contract:

    s3://<ingest-bucket>/checkpoints/<tenant_id>/<document_id>/<stage>.json

Object-tag ``prajai:tenant=<tenant_id>`` is written on every PutObject; the
tag is enforced on reads by the SFN role's ``s3:ExistingObjectTag``
condition (see Phase 6 IAM).

The ``CheckpointStore`` protocol is the abstraction over "a thing that
holds JSON by URI". Prod binds it to an S3 client; tests bind a dict.
Both bindings are supplied through ``deps["checkpoint_store"]`` — this
module never imports boto3.
"""
from __future__ import annotations

import json
from typing import Any, Protocol

from ...data.tenancy import ensure_tenant_match


class CheckpointStore(Protocol):
    def put(self, uri: str, obj: dict[str, Any], *, tenant_id: str) -> None: ...
    def get(self, uri: str) -> dict[str, Any] | None: ...


def checkpoint_uri(bucket: str, tenant_id: str, document_id: str, stage: str) -> str:
    # H-H3-lifecycle — the export_evidence output is NOT a checkpoint; it is
    # the signed evidence pack and must not be subject to the 90-day
    # drifted-checkpoint TTL. Route it to a sibling evidence/ prefix.
    prefix = "evidence" if stage == "export_evidence" else "checkpoints"
    return f"s3://{bucket}/{prefix}/{tenant_id}/{document_id}/{stage}.json"


def write(
    store: CheckpointStore,
    bucket: str,
    *,
    tenant_id: str,
    document_id: str,
    stage: str,
    obj: dict[str, Any],
) -> str:
    # SEC-H4 primary enforcement — in-handler tenant match before every
    # checkpoint write. The IAM tag condition is defence-in-depth.
    ensure_tenant_match(tenant_id)
    uri = checkpoint_uri(bucket, tenant_id, document_id, stage)
    store.put(uri, obj, tenant_id=tenant_id)
    return uri


def read(
    store: CheckpointStore,
    bucket: str,
    *,
    tenant_id: str,
    document_id: str,
    stage: str,
) -> dict[str, Any] | None:
    # SEC-H4 primary enforcement — same contract on reads.
    ensure_tenant_match(tenant_id)
    uri = checkpoint_uri(bucket, tenant_id, document_id, stage)
    return store.get(uri)


class InMemoryCheckpointStore:
    """Dict-backed store for tests + in-process runs. Tags are kept in a
    sibling dict so tag-condition tests can assert the write path set
    them."""

    def __init__(self) -> None:
        self._data: dict[str, dict[str, Any]] = {}
        self.tags: dict[str, dict[str, str]] = {}

    def put(self, uri: str, obj: dict[str, Any], *, tenant_id: str) -> None:
        # Round-trip JSON so the store rejects non-serialisable payloads
        # the same way S3 PutObject would reject binary blobs sent here.
        self._data[uri] = json.loads(json.dumps(obj))
        self.tags[uri] = {"prajai:tenant": tenant_id}

    def get(self, uri: str) -> dict[str, Any] | None:
        row = self._data.get(uri)
        return None if row is None else json.loads(json.dumps(row))

    def delete(self, uri: str) -> None:
        self._data.pop(uri, None)
        self.tags.pop(uri, None)
