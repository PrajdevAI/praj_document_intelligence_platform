"""SFN stage dispatcher — Phase 1 scaffolding (Project Book Ch.9 handoff).

Every Step Functions state in the ``document-pipeline`` ASL invokes the
Lambda with ``{"action": "stage:<name>", "payload": <StagePayload>}``.
``lambda_handler.handler`` forwards to :func:`dispatch` here.

``StagePayload`` scalars (see Ch.9 handoff):

    document_id, tenant_id, schema_version, kind, attempt_no,
    recovery_attempted, non_human_attempts, cost_ledger_ref, stage_result

Stages ADD to the payload; they must not remove scalars. The dispatcher:

1. Validates the payload shape at the trust boundary.
2. Restores a ``CostLedger`` from the scalars (C2) — the ledger ref is an
   S3 URI the stage may read/append/write; Phase 1 only reconstructs the
   in-memory ledger shell. Full S3 round-trip lands in Phase 3.
3. Restores a ``RecoveryContext`` shell carrying ``attempted`` +
   ``non_human_attempts`` (C1). Stage-specific context (schema, blocks,
   extractor) is attached by the stage handler itself.
4. Applies the Postgres RLS session var when a SQLAlchemy ``Session`` is
   supplied (C3). No-op on SQLite and when no session is passed (Phase 1
   tests do not open a DB).
5. Dispatches to the registered stage handler.
6. Returns the updated payload.

Stage handlers register via :func:`register_stage` and receive
``(payload, deps)``; ``deps`` is a dict the caller populates (session,
S3 client, extractor, ...). Phase 1 ships the dispatcher + registry;
stages land in Phases 3–5.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ..data.tenancy import apply_rls_session_var, reset_current_tenant, set_current_tenant
from ..errors import PrajError
from ..observability import CostLedger

# Scalars every payload MUST carry. stage_result is optional on the first
# invocation (arrival) and present on every subsequent transition.
_REQUIRED_SCALARS = (
    "document_id",
    "tenant_id",
    "schema_version",
    "kind",
    "attempt_no",
)

_VALID_STAGE_STATUSES = frozenset(
    {
        "ok",
        "dedup",
        "needs_human",
        "validation_failed",
        "evidence_mismatch",
        "spend_cap_exceeded",
        "parse_failed",
        "schema_version_drift",
        # H2 — Textract async parse returns "pending" while SFN waits for the
        # completion handler to send_task_success.
        "pending",
    }
)


class StagePayloadError(PrajError):
    """Payload failed validation at the dispatcher boundary."""


class UnknownStageError(PrajError):
    """No handler registered for the requested stage name."""


@dataclass
class RestoredState:
    """What the dispatcher rehydrates from the payload before calling a stage."""

    ledger: CostLedger
    recovery_attempted: list[str]
    non_human_attempts: int
    cost_ledger_ref: str | None = None


# Stage handler signature: ``(payload, deps) -> payload``.
StageHandler = Callable[[dict[str, Any], Mapping[str, Any]], dict[str, Any]]

_REGISTRY: dict[str, StageHandler] = {}


def register_stage(name: str, handler: StageHandler) -> None:
    """Register a stage handler. Idempotent re-registration overwrites so
    tests can swap in stubs without poisoning the module-global."""
    _REGISTRY[name] = handler


def registered_stages() -> list[str]:
    return sorted(_REGISTRY)


def _reset_registry_for_tests() -> None:
    """Test-only. Not part of the public API."""
    _REGISTRY.clear()


def validate_payload(payload: Any) -> dict[str, Any]:
    """Raise ``StagePayloadError`` on malformed input; return the dict on
    success. Pure validator — no side effects."""
    if not isinstance(payload, dict):
        raise StagePayloadError(f"payload must be a dict, got {type(payload).__name__}")
    missing = [k for k in _REQUIRED_SCALARS if k not in payload]
    if missing:
        raise StagePayloadError(f"payload missing required scalars: {missing}")
    if not isinstance(payload["document_id"], str) or not payload["document_id"]:
        raise StagePayloadError("document_id must be a non-empty string")
    if not isinstance(payload["tenant_id"], str) or not payload["tenant_id"]:
        raise StagePayloadError("tenant_id must be a non-empty string")
    if not isinstance(payload["attempt_no"], int) or payload["attempt_no"] < 1:
        raise StagePayloadError("attempt_no must be an int >= 1")
    # recovery_attempted + non_human_attempts default on arrival; be strict
    # if present so downstream stages can trust them.
    ra = payload.get("recovery_attempted", [])
    if not isinstance(ra, list) or not all(isinstance(s, str) for s in ra):
        raise StagePayloadError("recovery_attempted must be a list[str]")
    nha = payload.get("non_human_attempts", 0)
    if not isinstance(nha, int) or nha < 0:
        raise StagePayloadError("non_human_attempts must be an int >= 0")
    sr = payload.get("stage_result")
    if sr is not None:
        if not isinstance(sr, dict):
            raise StagePayloadError("stage_result must be a dict when present")
        status = sr.get("status")
        if status is not None and status not in _VALID_STAGE_STATUSES:
            raise StagePayloadError(
                f"stage_result.status {status!r} not in {sorted(_VALID_STAGE_STATUSES)}"
            )
    # H-conditional-required-scalars — source_uri + file_hash land on the
    # payload at the ingest-lambda boundary (X13) and must survive every
    # transition. task_token is only present on the async parse path.
    # Validate shape when present; do not require on arrival-only tests.
    for optional_str in ("source_uri", "file_hash"):
        v = payload.get(optional_str)
        if v is not None and (not isinstance(v, str) or not v):
            raise StagePayloadError(f"{optional_str} must be a non-empty string when present")
    # DeployH-20 (2026-12-01): shape-only check on task_token.
    #
    # The earlier "required when async_parse=True" rule was wrong at scope.
    # IngestLambda sets async_parse=True on the initial payload (X13), but
    # SFN only injects task_token at the ParseAsync state via $$.Task.Token.
    # Arrival (and every other non-parse stage) therefore runs with
    # async_parse=True and no task_token -- the dispatcher rejected every
    # pipeline at state 1 with StagePayloadError.
    #
    # Security is still enforced one level deeper, inside the parse stage
    # itself (praj/workflow/stages/parse.py:_handler around line 108-110):
    #   if async_parse: task_token = payload.get("task_token")
    #                   if not task_token: raise ValueError("...")
    # Textract.start_document_analysis can never fire without a real
    # task token, and the dispatcher-level check added no defence the
    # stage handler does not already provide.
    tt = payload.get("task_token")
    if tt is not None and (not isinstance(tt, str) or not tt):
        raise StagePayloadError("task_token must be a non-empty string when present")
    return payload


def _restore(payload: dict[str, Any], store: Any | None = None) -> RestoredState:
    """Rehydrate the per-stage ``CostLedger`` + recovery scalars.

    X2 — when a ``cost_ledger_ref`` is on the payload and a ``LedgerStore``
    is supplied, the ledger is seeded with the prior stages' entries so D2
    pre-flight sees the running total.
    """
    cost_ref = payload.get("cost_ledger_ref")
    entries: list[dict] = []
    if store is not None and cost_ref:
        entries = store.load(cost_ref)
    ledger = CostLedger(
        document_id=payload["document_id"],
        tenant_id=payload["tenant_id"],
        attempt_no=int(payload["attempt_no"]),
        entries=entries,
    )
    attempted = list(payload.get("recovery_attempted", []))
    # H — derive non_human_attempts from recovery_attempted; the scalar on
    # the payload is for backward-compat and must agree.
    derived_nha = sum(1 for s in attempted if s != "human_review")
    return RestoredState(
        ledger=ledger,
        recovery_attempted=attempted,
        non_human_attempts=derived_nha,
        cost_ledger_ref=cost_ref,
    )


def dispatch(
    stage: str,
    payload: Any,
    deps: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate, restore, apply RLS, call the registered stage, return the
    updated payload.

    ``deps`` is an opaque mapping the stage handler consumes. The dispatcher
    only looks for ``deps["session"]`` to drive the RLS GUC; everything else
    is passed through untouched.
    """
    if stage not in _REGISTRY:
        raise UnknownStageError(
            f"no handler for stage {stage!r}; registered: {registered_stages()}"
        )
    validated = validate_payload(payload)
    merged_deps: dict[str, Any] = dict(deps or {})
    ledger_store = merged_deps.get("ledger_store")
    state = _restore(validated, ledger_store)

    merged_deps.setdefault("ledger", state.ledger)
    merged_deps.setdefault("recovery_attempted", state.recovery_attempted)
    merged_deps.setdefault("non_human_attempts", state.non_human_attempts)

    session = merged_deps.get("session")
    tenant_id = validated["tenant_id"]
    token = set_current_tenant(tenant_id)
    try:
        if session is not None:
            apply_rls_session_var(session, tenant_id)
        handler = _REGISTRY[stage]
        updated = handler(validated, merged_deps)
    finally:
        reset_current_tenant(token)

    # X2 — write the ledger back so the next stage sees the updated total.
    if ledger_store is not None and state.cost_ledger_ref:
        ledger_store.save(state.cost_ledger_ref, state.ledger.entries)

    if not isinstance(updated, dict):
        raise StagePayloadError(
            f"stage {stage!r} returned {type(updated).__name__}, expected dict"
        )
    # Scalars must survive the stage — stages ADD, they do not remove.
    for key in _REQUIRED_SCALARS:
        if key not in updated:
            raise StagePayloadError(
                f"stage {stage!r} dropped required scalar {key!r}"
            )
    return updated
