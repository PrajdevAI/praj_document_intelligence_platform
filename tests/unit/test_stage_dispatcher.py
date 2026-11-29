"""Phase 1 — payload + dispatcher scaffolding.

Covers:

- payload validator rejects malformed input (type, missing scalars, bad
  statuses);
- :func:`register_stage` + :func:`dispatch` round-trip a payload through
  a stubbed stage handler, with scalars preserved and ``stage_result``
  merged;
- ``RecoveryContext`` state (``recovery_attempted`` + ``non_human_attempts``
  — C1) and ``CostLedger`` identity (C2) are reconstituted into ``deps``
  before the stage runs;
- tenant context (C3) is active inside the stage and reset on return;
- unknown stage name raises :class:`UnknownStageError`;
- the lambda handler ``stage:<name>`` branch forwards to the dispatcher.
"""
from __future__ import annotations

import pytest

from praj.data.tenancy import current_tenant
from praj.errors import TenancyError
from praj.observability import CostLedger
from praj.workflow.stage_dispatcher import (
    StagePayloadError,
    UnknownStageError,
    _reset_registry_for_tests,
    dispatch,
    register_stage,
    registered_stages,
    validate_payload,
)


def _base_payload(**over):
    p = {
        "document_id": "doc-1",
        "tenant_id": "t-1",
        "schema_version": 1,
        "kind": "invoice",
        "attempt_no": 1,
        "recovery_attempted": [],
        "non_human_attempts": 0,
    }
    p.update(over)
    return p


@pytest.fixture(autouse=True)
def _clear_registry():
    _reset_registry_for_tests()
    yield
    _reset_registry_for_tests()


# ---------- validator ---------------------------------------------------


def test_validate_rejects_non_dict():
    with pytest.raises(StagePayloadError):
        validate_payload("not a dict")


def test_validate_rejects_missing_scalars():
    with pytest.raises(StagePayloadError) as exc:
        validate_payload({"document_id": "d", "tenant_id": "t"})
    assert "missing required scalars" in str(exc.value)


def test_validate_rejects_empty_tenant_id():
    with pytest.raises(StagePayloadError):
        validate_payload(_base_payload(tenant_id=""))


def test_validate_rejects_attempt_no_zero():
    with pytest.raises(StagePayloadError):
        validate_payload(_base_payload(attempt_no=0))


def test_validate_rejects_non_list_recovery_attempted():
    with pytest.raises(StagePayloadError):
        validate_payload(_base_payload(recovery_attempted="parser_switch"))


def test_validate_rejects_unknown_stage_result_status():
    with pytest.raises(StagePayloadError):
        validate_payload(
            _base_payload(stage_result={"status": "exploded", "detail": ""})
        )


def test_validate_accepts_known_statuses():
    for st in ("ok", "dedup", "needs_human", "spend_cap_exceeded", "parse_failed"):
        p = validate_payload(
            _base_payload(stage_result={"status": st, "detail": ""})
        )
        assert p["stage_result"]["status"] == st


# ---------- dispatch ----------------------------------------------------


def test_dispatch_unknown_stage_raises():
    with pytest.raises(UnknownStageError):
        dispatch("ghost", _base_payload())


def test_dispatch_round_trips_payload_through_stub():
    seen = {}

    def _stub(payload, deps):
        seen["payload"] = dict(payload)
        seen["ledger"] = deps["ledger"]
        payload["stage_result"] = {"status": "ok", "detail": "stub"}
        return payload

    register_stage("arrival", _stub)
    out = dispatch("arrival", _base_payload())
    assert out["document_id"] == "doc-1"
    assert out["stage_result"] == {"status": "ok", "detail": "stub"}
    assert isinstance(seen["ledger"], CostLedger)
    assert seen["ledger"].document_id == "doc-1"
    assert seen["ledger"].tenant_id == "t-1"


def test_dispatch_restores_recovery_state_c1():
    captured = {}

    def _stub(payload, deps):
        captured["attempted"] = deps["recovery_attempted"]
        captured["non_human"] = deps["non_human_attempts"]
        return payload

    register_stage("recover", _stub)
    payload = _base_payload(
        recovery_attempted=["parser_switch", "field_reread"], non_human_attempts=2
    )
    dispatch("recover", payload)
    assert captured["attempted"] == ["parser_switch", "field_reread"]
    assert captured["non_human"] == 2


def test_dispatch_applies_tenant_context_c3():
    captured = {}

    def _stub(payload, deps):
        captured["tid"] = current_tenant()
        return payload

    register_stage("parse", _stub)
    dispatch("parse", _base_payload(tenant_id="acme-7"))
    assert captured["tid"] == "acme-7"
    # Must be reset after dispatch returns.
    with pytest.raises(TenancyError):
        current_tenant()


def test_dispatch_resets_tenant_on_stage_error():
    def _boom(payload, deps):
        raise RuntimeError("stage failed")

    register_stage("extract", _boom)
    with pytest.raises(RuntimeError):
        dispatch("extract", _base_payload(tenant_id="acme-8"))
    with pytest.raises(TenancyError):
        current_tenant()


def test_dispatch_rejects_stage_dropping_scalar():
    def _bad(payload, deps):
        payload.pop("tenant_id")
        return payload

    register_stage("broken", _bad)
    with pytest.raises(StagePayloadError) as exc:
        dispatch("broken", _base_payload())
    assert "tenant_id" in str(exc.value)


def test_dispatch_rejects_stage_returning_non_dict():
    def _bad(payload, deps):
        return "not a dict"

    register_stage("broken", _bad)
    with pytest.raises(StagePayloadError):
        dispatch("broken", _base_payload())


def test_registered_stages_lists_registrations_sorted():
    register_stage("z", lambda p, d: p)
    register_stage("a", lambda p, d: p)
    assert registered_stages() == ["a", "z"]


def test_deps_passthrough_preserves_caller_keys():
    captured = {}

    def _stub(payload, deps):
        captured["deps"] = dict(deps)
        return payload

    register_stage("arrival", _stub)
    dispatch("arrival", _base_payload(), deps={"s3": "<client>", "custom": 42})
    assert captured["deps"]["s3"] == "<client>"
    assert captured["deps"]["custom"] == 42
    # dispatcher-injected keys are also present
    assert "ledger" in captured["deps"]
    assert "recovery_attempted" in captured["deps"]


# ---------- lambda handler stage branch ---------------------------------


def test_lambda_handler_stage_branch_dispatches():
    from praj import lambda_handler as lh

    def _stub(payload, deps):
        payload["stage_result"] = {"status": "ok", "detail": "via lambda"}
        return payload

    register_stage("arrival", _stub)
    out = lh.handler({"action": "stage:arrival", "payload": _base_payload()}, None)
    assert out["stage_result"] == {"status": "ok", "detail": "via lambda"}


def test_lambda_handler_stage_branch_unknown_raises():
    from praj import lambda_handler as lh

    with pytest.raises(UnknownStageError):
        lh.handler(
            {"action": "stage:nope", "payload": _base_payload()}, None
        )


def test_lambda_handler_folds_top_level_task_token_into_payload():
    """X4 — SFN puts task_token/callback_token at the top level of the
    invoke event (via Payload.task_token.$ = $$.Task.Token). The handler
    must merge them into the payload before dispatch so parse-async /
    enqueue_review can read them off the payload."""
    from praj import lambda_handler as lh

    seen = {}

    def _stub(payload, deps):
        seen["task_token"] = payload.get("task_token")
        seen["callback_token"] = payload.get("callback_token")
        return payload

    register_stage("arrival", _stub)
    lh.handler(
        {
            "action": "stage:arrival",
            "payload": _base_payload(),
            "task_token": "A" * 80,
            "callback_token": "B" * 80,
        },
        None,
    )
    assert seen["task_token"] == "A" * 80
    assert seen["callback_token"] == "B" * 80
