"""DeployH-19 regression guard (2026-12-01).

Pre-DeployH-19, ``praj/lambda_handler.py`` imported
``praj.workflow.stage_dispatcher`` directly but NEVER imported
``praj.workflow.stages``. Each stage module registers its handler via a
module-scope ``register_stage(_STAGE, _handler)`` call at the bottom of
the file, so with the subpackage unloaded the dispatcher's ``_REGISTRY``
stayed ``{}``. Staging surfaced this as:

    UnknownStageError: no handler for stage 'arrival'; registered: []

on the first SFN invoke (DeployH-18 unblocked SFN; this gap was latent
behind both the pre-DeployH-16 cold-start crash and the pre-DeployH-18
AccessDenied on states:StartExecution).

Four invariants guarded here:

1. Subprocess import of ``praj.lambda_handler`` populates every ASL
   stage. Spawned so parent sys.modules caching cannot mask the bug.

2. Every ``action: stage:<name>`` found in
   ``infra/stepfunctions/document-pipeline.asl.json`` has a registered
   handler after importing the Lambda entrypoint. Catches the reverse
   gap: a new ASL state whose handler was never added.

3. The dispatcher registry is non-empty after a bare
   ``from praj.workflow import stages`` -- confirms the subpackage's
   ``__init__.py`` still enumerates every stage module.

4. End-to-end dispatch through ``praj.lambda_handler.handler`` for
   ``stage:arrival`` with a minimal valid payload does not raise
   ``UnknownStageError``.
"""
from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ASL_PATH = REPO_ROOT / "infra" / "stepfunctions" / "document-pipeline.asl.json"
_STAGE_PREFIX = "stage:"


def _asl_stage_names() -> set[str]:
    """Parse the ASL JSON and return every unique ``stage:<name>`` suffix
    reachable as an ``action`` on a Task state. Independent of the
    dispatcher so the test actually cross-walks the two sources."""
    asl = json.loads(ASL_PATH.read_text(encoding="utf-8"))
    names: set[str] = set()
    for state in asl["States"].values():
        if state.get("Type") != "Task":
            continue
        params = state.get("Parameters") or {}
        payload = params.get("Payload") or {}
        action = payload.get("action")
        if isinstance(action, str) and action.startswith(_STAGE_PREFIX):
            names.add(action[len(_STAGE_PREFIX):])
    return names


def test_asl_declares_the_expected_set_of_stage_handlers():
    """Pin the ASL contract. If a new stage lands or an old one is
    removed, this test flags the change -- the fix is to update the
    expected set here AND ensure a matching ``register_stage`` landed."""
    assert _asl_stage_names() == {
        "arrival",
        "parse",
        "classify",
        "extract",
        "verify",
        "recover",
        "persist",
        "export_evidence",
        "enqueue_review",
    }


def _subprocess_registry_after_import(target_import: str) -> list[str]:
    """Spawn a child Python, import ``target_import``, print
    ``registered_stages()``. Subprocess is required so the parent test
    runner's sys.modules cache cannot pre-load stages behind our back."""
    script = textwrap.dedent(
        f"""
        import json
        import {target_import}  # noqa: F401
        from praj.workflow.stage_dispatcher import registered_stages
        print(json.dumps(registered_stages()))
        """
    )
    r = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert r.returncode == 0, f"subprocess failed: stdout={r.stdout!r} stderr={r.stderr!r}"
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_importing_lambda_handler_populates_every_asl_stage():
    """DeployH-19 fix invariant: importing the Lambda entrypoint is
    sufficient to make every ASL stage dispatchable. If this fails,
    ``praj/lambda_handler.py`` is missing the stages-package import or
    a stage module failed to self-register."""
    registered = set(_subprocess_registry_after_import("praj.lambda_handler"))
    asl_stages = _asl_stage_names()
    missing = asl_stages - registered
    assert not missing, (
        f"Lambda cold-start import left these ASL stages unregistered: {sorted(missing)}. "
        f"registered={sorted(registered)}"
    )


def test_importing_stages_subpackage_registers_every_handler():
    """Reverse direction: the stages subpackage's own ``__init__.py``
    must still enumerate every stage module. If a new stage lands under
    ``praj/workflow/stages/`` but is left out of the __init__ import
    list, this test fails."""
    registered = set(_subprocess_registry_after_import("praj.workflow.stages"))
    expected = _asl_stage_names()
    missing = expected - registered
    assert not missing, (
        f"stages/__init__.py failed to register: {sorted(missing)}. "
        f"registered={sorted(registered)}"
    )


def test_dispatch_arrival_through_lambda_handler_does_not_raise_unknown_stage():
    """End-to-end smoke: a minimal valid stage:arrival payload goes
    through ``handler`` without the dispatcher raising
    ``UnknownStageError``. The arrival handler itself may raise a
    typed DB-related error (no DB in unit tests); we only guard the
    registration gap."""
    # Deferred import so the earlier subprocess tests observe a clean
    # cold-start sequence, not a pre-populated registry.
    import importlib
    import sys as _sys

    from praj import lambda_handler
    from praj.workflow.stage_dispatcher import UnknownStageError

    # Other tests in the suite (test_stage_dispatcher,
    # test_hardening_pass2, test_tenant_isolation) call
    # _reset_registry_for_tests() which empties _REGISTRY. By the time
    # this test runs, `from praj import lambda_handler` is a sys.modules
    # cache hit and does NOT re-trigger the stages subpackage's side
    # effects. Explicitly reload each stage module so its module-scope
    # register_stage() fires again. register_stage is idempotent
    # (stage_dispatcher.py:94-96), so this is safe when the registry
    # happens to already be populated.
    for _name in (
        "arrival", "classify", "enqueue_review", "export_evidence",
        "extract", "parse", "persist", "recover", "verify",
    ):
        _full = f"praj.workflow.stages.{_name}"
        if _full in _sys.modules:
            importlib.reload(_sys.modules[_full])
        else:
            importlib.import_module(_full)

    class _Ctx:
        invoked_function_arn = (
            "arn:aws:lambda:us-east-1:382876614179:function:praj-staging-app"
        )

    event = {
        "action": "stage:arrival",
        "payload": {
            "document_id": "doc-regress-" + "0" * 24,
            "tenant_id": "t-unit",
            "schema_version": 1,
            "kind": "invoice",
            "attempt_no": 1,
            "source_uri": "s3://praj-staging-382876614179-ingest/uploads/t-unit/doc-regress.pdf",
            "file_hash": "deadbeef" * 8,
        },
    }
    try:
        lambda_handler.handler(event, _Ctx())
    except UnknownStageError as exc:
        raise AssertionError(
            f"DeployH-19 fix regressed; dispatcher saw empty registry: {exc}"
        )
    except Exception:  # noqa: BLE001, S110 — any non-UnknownStageError means dispatch reached a registered handler; downstream DB/S3/Bedrock failures are out of scope for this guard.
        pass
