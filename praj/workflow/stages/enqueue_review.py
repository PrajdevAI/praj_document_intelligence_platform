"""EnqueueReview stage — terminal state when a document needs human review.

H6 — when the ASL invokes with ``waitForTaskToken``, the task token
arrives as ``deps["callback_token"]`` (surfaced from the top-level event
by the Lambda handler). The ReviewTask row uses it verbatim; absent
token falls back to a uuid so direct-invoke callers (tests, local dev)
still produce a valid row.

The review row's ``field_name`` comes from ``stage_result.detail`` when
it is formatted as ``"<code>:<field>"`` (H5 verifier output); otherwise
a single aggregate row is written against field_name="__pipeline__".
"""
from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from ...data.models import ReviewTask
from ...data.repositories import DocumentRepo, ReviewTaskRepo
from ..stage_dispatcher import register_stage

_STAGE = "enqueue_review"


def _handler(payload: dict[str, Any], deps: Mapping[str, Any]) -> dict[str, Any]:
    session = deps.get("session")
    if session is None:
        raise ValueError("enqueue_review stage requires session dep")

    doc = DocumentRepo(session).get(payload["document_id"])
    if doc is None:
        raise ValueError(f"document {payload['document_id']} not found")

    doc.status = "review"

    # H6 — honour the SFN-supplied task token, else uuid.
    callback_token = deps.get("callback_token") or payload.get("callback_token") \
        or uuid.uuid4().hex

    detail = (payload.get("stage_result") or {}).get("detail", "")
    field_name = "__pipeline__"
    tier = "strict"
    if ":" in detail:
        _, field_name = detail.split(":", 1)
        field_name = field_name.strip() or "__pipeline__"

    now = datetime.now(UTC)
    ReviewTaskRepo(session).add(
        ReviewTask(
            id=uuid.uuid4().hex,
            document_id=doc.id,
            tenant_id=doc.tenant_id,
            field_name=field_name,
            tier=tier,
            candidate_value=None,
            evidence_crop_uri=None,
            callback_token=callback_token,
            callback_expires_at=now + timedelta(hours=48),
            status="pending",
        )
    )

    payload["stage_result"] = {
        "status": "needs_human", "detail": f"queued review for {field_name}",
        "needs_human": True,
    }
    return payload


register_stage(_STAGE, _handler)
