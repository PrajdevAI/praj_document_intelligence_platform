"""Orphan-sweeper Lambda. Re-fires send_task_success for review tasks whose
callback failed and are still within the 48h expiry window.

SLO / headroom (RUNBOOK 5.7)
----------------------------
callback-replay P99 <= 1h; token expiry 48h; headroom 47h. Hourly tick is
EventBridge-driven. An on-demand path is also wired: SNS messages on
``AlertTopic`` with payload ``{"on_demand": true}`` run the same loop
without waiting for the next schedule tick.

Tenant isolation (FP-C4)
------------------------
Enumeration uses ``session_scope_privileged()`` — a session that sets the
sentinel ``praj.tenant_id = 'SWEEPER_PRIVILEGED'`` so a PERMISSIVE RLS
policy on Postgres (migration 0004) permits a cross-tenant DISTINCT
SELECT on ``review_tasks``. Writes run under a plain ``session_scope()``
with the real tenant active — the RESTRICTIVE tenant_isolation policy
still gates them.

Behaviour per row
-----------------
- SendTaskSuccess on success: reset ``callback_retries=0``,
  ``callback_last_error=NULL``; sweep_attempts is already incremented
  before the send.
- TaskDoesNotExist/InvalidToken/TaskTimedOut: terminal; counted as
  ``terminal`` (not ``resent``).
- Retryable error: stamp ``callback_last_error`` as ``<Type>:<Code>``
  (never the raw message), increment ``callback_retries``.
- ``sweep_attempts >= _MAX_SWEEP_ATTEMPTS``: skipped with ``capped`` stat.

Batching: ordered by ``callback_expires_at ASC``, bounded to 500 rows per
sweep, commit per-row so a SIGKILL mid-loop preserves progress.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select

from ..data.db import session_scope, session_scope_privileged
from ..data.models import ReviewTask
from ..data.tenancy import reset_current_tenant, set_current_tenant

logger = logging.getLogger(__name__)

# Terminal AWS error codes — the token is already consumed; no retry.
_TERMINAL_CODES = ("TaskDoesNotExist", "InvalidToken", "TaskTimedOut")

# Operator-attention cap on cumulative sweeps. 5 one-hour ticks ~= 5h of
# best-effort retries.
_MAX_SWEEP_ATTEMPTS = 5

# Bounded batch per tenant per tick — protects memory + commit volume.
_BATCH_LIMIT = 500


def _error_code(exc: Exception) -> str:
    """Return a stable ``<Type>:<Code>`` tag for the error.

    Strips the raw message so a task-token embedded in an AWS error cannot
    leak into logs or ``callback_last_error`` storage.
    """
    name = type(exc).__name__
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        code = (resp.get("Error") or {}).get("Code")
        if code:
            return f"{name}:{code}"
    return name


def _is_terminal(exc: Exception) -> bool:
    name = type(exc).__name__
    if name in _TERMINAL_CODES:
        return True
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        code = (resp.get("Error") or {}).get("Code")
        if code in _TERMINAL_CODES:
            return True
    return False


def _sfn_client() -> Any:
    import boto3  # lazy — dev tests inject a stub via clients=...
    return boto3.client("stepfunctions")


def _build_output(task: ReviewTask) -> dict[str, Any]:
    """Mirror the review-payload shape the reviewer endpoint sends."""
    return {
        "review": {
            "tenant_id": task.tenant_id,
            "document_id": task.document_id,
            "field_name": task.field_name,
            "status": task.status,
            "value": task.candidate_value,
            "reviewer_id": task.assignee,
            "reviewer_notes": None,
        }
    }


def _select_orphans(session, *, limit: int = _BATCH_LIMIT) -> list[ReviewTask]:
    """Bounded + ordered — oldest expiring first so SIGKILL mid-loop
    preserves progress on the rows closest to the 48h deadline."""
    now = datetime.now(timezone.utc)
    stmt = (
        select(ReviewTask)
        .where(
            ReviewTask.callback_retries > 0,
            ReviewTask.status.in_(("corrected", "confirmed")),
            ReviewTask.callback_expires_at > now,
        )
        .order_by(ReviewTask.callback_expires_at.asc())
        .limit(limit)
    )
    return list(session.execute(stmt).scalars().all())


def _sweep_once(sfn: Any, session) -> dict[str, int]:
    """Process one batch. Commits per row so partial progress survives.

    Returns stats with ``terminal`` separate from ``resent`` so the
    operator dashboard can distinguish "AWS accepted our replay" from
    "AWS told us the token is gone".
    """
    stats = {"scanned": 0, "resent": 0, "terminal": 0, "capped": 0, "failed": 0}
    for task in _select_orphans(session):
        stats["scanned"] += 1
        if (task.sweep_attempts or 0) >= _MAX_SWEEP_ATTEMPTS:
            stats["capped"] += 1
            logger.warning(
                "orphan-sweeper: capped",
                extra={
                    "task_id": task.id,
                    "sweep_attempts": task.sweep_attempts,
                    "callback_retries": task.callback_retries,
                },
            )
            continue
        task.sweep_attempts = (task.sweep_attempts or 0) + 1
        try:
            sfn.send_task_success(
                taskToken=task.callback_token,
                output=json.dumps(_build_output(task)),
            )
            task.callback_retries = 0
            task.callback_last_error = None
            stats["resent"] += 1
        except Exception as exc:  # noqa: BLE001
            code = _error_code(exc)
            if _is_terminal(exc):
                task.callback_retries = 0
                task.callback_last_error = f"terminal:{code}"
                stats["terminal"] += 1
            else:
                task.callback_retries = (task.callback_retries or 0) + 1
                task.callback_last_error = code[:512]
                stats["failed"] += 1
                logger.error(
                    "orphan-sweeper: retryable failure",
                    extra={
                        "task_id": task.id,
                        "error_type": type(exc).__name__,
                        "error_code": code,
                        "callback_retries": task.callback_retries,
                    },
                )
        # Per-row commit — SIGKILL between rows loses at most one row's work.
        try:
            session.commit()
        except Exception as commit_exc:  # noqa: BLE001
            session.rollback()
            logger.error(
                "orphan-sweeper: commit failed",
                extra={
                    "task_id": task.id,
                    "error_type": type(commit_exc).__name__,
                },
            )
    return stats


def _enumerate_tenants() -> list[str]:
    """DISTINCT tenant_id across all pending callbacks.

    Runs under the privileged sentinel session. Returns the empty list on
    SQLite dev without any rows — harmless.
    """
    now = datetime.now(timezone.utc)
    with session_scope_privileged() as svc:
        tenants = svc.scalars(
            select(ReviewTask.tenant_id)
            .where(
                ReviewTask.callback_retries > 0,
                ReviewTask.status.in_(("corrected", "confirmed")),
                ReviewTask.callback_expires_at > now,
            )
            .distinct()
        ).all()
    return list(tenants)


def handler(event: dict, context: Any, *, clients: tuple | None = None) -> dict[str, int]:
    """EventBridge or SNS entrypoint. ``clients`` is a test seam.

    - EventBridge scheduled tick: event is the schedule payload; unused.
    - SNS on-demand: event carries ``Records[*].Sns.Message`` with a JSON
      body ``{"on_demand": true}``; same loop runs immediately.
    """
    del context
    # Belt-and-braces: never let the sweeper point at a dev SQLite file
    # in a deployed Lambda. config.db_url is authoritative.
    from ..config import get_settings
    db_url = get_settings().db_url
    if os.environ.get("AWS_LAMBDA_FUNCTION_NAME") and db_url.startswith("sqlite"):
        raise RuntimeError(
            f"orphan_sweeper: refusing to run against sqlite in Lambda "
            f"({db_url.split(':')[0]})"
        )

    # Parse SNS on-demand envelope if present — otherwise treat as schedule.
    on_demand = False
    for rec in (event or {}).get("Records", []) or []:
        sns = rec.get("Sns") if isinstance(rec, dict) else None
        if sns and sns.get("Message"):
            try:
                body = json.loads(sns["Message"])
                if body.get("on_demand"):
                    on_demand = True
                    break
            except (ValueError, TypeError):
                pass
    if event and event.get("on_demand"):
        on_demand = True
    logger.info(
        "orphan-sweeper: tick",
        extra={"on_demand": on_demand},
    )

    sfn = clients[0] if clients else _sfn_client()
    stats = {"scanned": 0, "resent": 0, "terminal": 0, "capped": 0, "failed": 0}
    for tid in _enumerate_tenants():
        token = set_current_tenant(tid)
        try:
            with session_scope() as s:
                part = _sweep_once(sfn, s)
                for k, v in part.items():
                    stats[k] = stats.get(k, 0) + v
        finally:
            reset_current_tenant(token)
    return stats


__all__ = [
    "handler",
    "_sweep_once",
    "_select_orphans",
    "_is_terminal",
    "_error_code",
    "_enumerate_tenants",
]
