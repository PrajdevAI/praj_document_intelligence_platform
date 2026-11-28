"""AWS Lambda entrypoint. Wraps the FastAPI ``app`` with Mangum so API
Gateway HTTP API's ``$default`` proxy integration can invoke the whole app
through one handler. ``lifespan="off"`` because Lambda has no startup/
shutdown hook and FastAPI startup events are a no-op in this app.

A narrow privileged sidecar action is also exposed: when the event payload
is ``{"action": "migrate", "auth_token": "<token>"}`` (direct ``lambda
invoke`` only; API Gateway never sends this shape), the handler runs
``alembic upgrade head`` against the DB URL the FastAPI config already
resolves. Two gates defend the privileged action:

1. HMAC-equal comparison against ``PRAJ_MIGRATE_TOKEN`` (hydrated from
   Secrets Manager at cold start; see ``praj.config``).
2. The invocation must NOT be via the ``:live`` qualified alias — the
   API Gateway integration targets that alias, so a mis-routed proxy
   event would arrive qualified; migrate traffic uses the unqualified
   function ARN or a dedicated non-live alias.

The ``stage:<name>`` action branch is the SFN pipeline entrypoint
(Project Book Ch.9 handoff). Step Functions states invoke the Lambda with
``{"action": "stage:<name>", "payload": <StagePayload>}`` and the branch
forwards to :func:`praj.workflow.stage_dispatcher.dispatch`.
"""
from __future__ import annotations

import hmac
import os
from typing import Any

from mangum import Mangum

from praj.access import app
from praj.workflow import stage_dispatcher as _stage_dispatcher

_mangum = Mangum(app, lifespan="off")

_STAGE_PREFIX = "stage:"


def _run_alembic_upgrade_head() -> dict[str, Any]:
    # Local imports keep the warm path free of alembic cost; the Lambda
    # init cost is already paid on cold start, but importing alembic
    # only on the migrate branch matches principle of least work.
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    # The Dockerfile `lambda` target copies `alembic.ini` + the `praj`
    # package (including `praj/data/migrations/`) into /var/task.
    task_root = os.environ.get("LAMBDA_TASK_ROOT", "/var/task")
    ini_path = os.path.join(task_root, "alembic.ini")
    scripts_abs = os.path.join(task_root, "praj", "data", "migrations")
    if not os.path.isdir(scripts_abs):
        return {"status": "error", "reason": f"migrations dir missing at {scripts_abs}"}

    cfg = Config(ini_path)
    # Pin script_location to the absolute path inside the Lambda image so
    # alembic does not resolve it against CWD (which is not /var/task
    # under every Lambda runtime version).
    cfg.set_main_option("script_location", scripts_abs)
    # praj.data.migrations.env reads the URL from praj.config.get_settings()
    # itself, so we don't set sqlalchemy.url here.
    command.upgrade(cfg, "head")

    script = ScriptDirectory.from_config(cfg)
    head = script.get_current_head()
    return {"status": "ok", "ran": head}


def _migrate_auth_ok(event: dict, context: Any) -> bool:
    """Both gates must pass:
    (1) payload auth_token hmac-equal to PRAJ_MIGRATE_TOKEN;
    (2) invocation not through the :live alias (API-Gateway-reachable)."""
    expected = os.environ.get("PRAJ_MIGRATE_TOKEN")
    if not expected:
        return False
    supplied = event.get("auth_token")
    if not isinstance(supplied, str):
        return False
    if not hmac.compare_digest(supplied, expected):
        return False
    arn = getattr(context, "invoked_function_arn", "") or ""
    if arn.endswith(":live"):
        return False
    return True


def handler(event: Any, context: Any):  # noqa: ANN401 — Lambda contract
    # Direct-invoke migrate action. API Gateway proxy events are dicts with
    # a `version`/`routeKey` shape; the `action` key never appears there, so
    # this check is safe against accidental API-side hits.
    if isinstance(event, dict):
        action = event.get("action")
        if action == "migrate":
            if not _migrate_auth_ok(event, context):
                return {"status": "forbidden"}
            return _run_alembic_upgrade_head()
        if isinstance(action, str) and action.startswith(_STAGE_PREFIX):
            # SFN entrypoint — dispatcher does its own validation and raises
            # on malformed payloads. Let exceptions bubble so SFN Retry/Catch
            # observes the typed error class name.
            stage_name = action[len(_STAGE_PREFIX):]
            payload = event.get("payload")
            # X4 — ASL puts task_token/callback_token at the TOP level of
            # the invoke event (so SFN can inject $$.Task.Token without
            # mutating the payload). Fold them in before dispatch so the
            # parse-async / enqueue_review stages can read them off payload.
            if isinstance(payload, dict):
                for k in ("task_token", "callback_token"):
                    if k in event and k not in payload:
                        payload[k] = event[k]
            # X14 — build per-stage deps (session, checkpoint + ledger
            # stores, stage-specific clients). Skip the builder when the
            # caller supplied deps directly (tests do this via the
            # dispatcher). When boto3 isn't importable (dev runs), fall
            # back to passing no deps so the dispatcher still exercises
            # validation + handler wiring.
            deps = None
            deps_cm = None
            if isinstance(payload, dict) and os.environ.get("AWS_EXECUTION_ENV"):
                try:
                    from praj.workflow.stage_deps import build_deps
                    deps = build_deps(stage_name, payload)
                    deps_cm = deps.get("session_cm")
                except Exception:  # noqa: BLE001 — never block on dep wiring
                    deps = None
            try:
                return _stage_dispatcher.dispatch(stage_name, payload, deps)
            finally:
                if deps_cm is not None:
                    try:
                        deps_cm.__exit__(None, None, None)
                    except Exception:  # noqa: BLE001
                        pass
    return _mangum(event, context)
