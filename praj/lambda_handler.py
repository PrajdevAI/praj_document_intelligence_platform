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

# DeployH-19 (2026-12-01): every stage module registers its handler via a
# module-scope call (praj/workflow/stages/<name>.py bottom:
# `register_stage(_STAGE, _handler)`). Before this import, dispatch()
# raised `UnknownStageError: no handler for stage 'arrival'; registered: []`
# on the first SFN invoke because the stages subpackage was never loaded.
# Every stage module must remain boto3-lazy -- the cold-start regression
# suite at tests/unit/test_lambda_cold_start.py enforces that invariant.
from praj.workflow import stages as _stages  # noqa: F401 — side-effect: populates stage_dispatcher._REGISTRY

_mangum = Mangum(app, lifespan="off")

_STAGE_PREFIX = "stage:"


def _run_alembic_upgrade_head(db_credentials: dict | None = None) -> dict[str, Any]:
    # Local imports keep the warm path free of alembic cost.
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    task_root = os.environ.get("LAMBDA_TASK_ROOT", "/var/task")
    ini_path = os.path.join(task_root, "alembic.ini")
    scripts_abs = os.path.join(task_root, "praj", "data", "migrations")
    if not os.path.isdir(scripts_abs):
        return {"status": "error", "reason": f"migrations dir missing at {scripts_abs}"}

    # M-2 (2026-11-30): if the invoke event carries db_credentials
    # (praj_migrator credentials fetched by deploy.ps1 under the
    # operator's AWS identity), assemble a URL and override the cached
    # settings for this process only. The runtime Lambda path never
    # calls this function AND has no GetSecretValue grant on the
    # migrate secret, so migration credentials never reach the runtime
    # context.
    if db_credentials:
        from urllib.parse import quote
        required = ("username", "password", "host", "port", "dbname")
        missing = [k for k in required if not db_credentials.get(k)]
        if missing:
            return {"status": "error", "reason": f"db_credentials missing keys: {missing}"}
        migrate_url = "postgresql+psycopg://{u}:{p}@{h}:{port}/{db}".format(
            u=quote(str(db_credentials["username"]), safe=""),
            p=quote(str(db_credentials["password"]), safe=""),
            h=db_credentials["host"],
            port=db_credentials["port"],
            db=db_credentials["dbname"],
        )
        os.environ["PRAJ_DB_URL"] = migrate_url
        # Clear the @lru_cache so praj.data.migrations.env picks up
        # the new URL on its next get_settings() call.
        from praj.config import get_settings
        get_settings.cache_clear()

    cfg = Config(ini_path)
    cfg.set_main_option("script_location", scripts_abs)
    script = ScriptDirectory.from_config(cfg)
    expected_head = script.get_current_head()

    # DeployH-13 (2026-11-30): previously this function returned
    # {"status": "ok", "ran": <head-from-script>} on any non-exception
    # return from command.upgrade. That is wrong in two ways:
    # (a) if command.upgrade silently did nothing (empty versions dir,
    #     race-lost CREATE TABLE alembic_version against a concurrent
    #     invocation that the AWS CLI fired on a 60s socket-read-
    #     timeout retry), the "head" we return is the FILE head, not
    #     what the DB actually reached;
    # (b) if command.upgrade raised, the exception bubbled to Lambda's
    #     unhandled-error path -- correct behaviour, but Lambda then
    #     reports FunctionError=Unhandled with no structured detail.
    # Fix: verify against the DB's actual alembic_version after the
    # upgrade attempt, and catch structured exceptions. On mismatch
    # or exception, return a specific error status instead of a
    # bare success. Both paths are idempotent -- a safe retry is a
    # no-op once the DB is at head.
    upgrade_err: str | None = None
    try:
        command.upgrade(cfg, "head")
    except Exception as exc:  # noqa: BLE001 — Alembic raises diverse OperationalErrors, IntegrityErrors, etc.; narrow structured status more useful than the stack
        upgrade_err = f"{type(exc).__name__}: {exc}"

    # Verify the DB actually reached `head`. The migrate URL is still
    # in $PRAJ_DB_URL at this point (before the scrub below), so this
    # SELECT runs under the same praj_migrator creds the upgrade used.
    actual_version: str | None = None
    verify_err: str | None = None
    try:
        from sqlalchemy import create_engine, text

        from praj.config import get_settings
        engine = create_engine(get_settings().db_url, pool_pre_ping=True)
        try:
            with engine.connect() as conn:
                row = conn.execute(
                    text("SELECT version_num FROM alembic_version LIMIT 1")
                ).fetchone()
                actual_version = row[0] if row else None
        finally:
            engine.dispose()
    except Exception as exc:  # noqa: BLE001 — table may not exist yet; report structured
        verify_err = f"{type(exc).__name__}: {exc}"

    # Scrub the migrate URL from env regardless of outcome so a warm
    # non-migrate invocation on the same container cannot reach it.
    if db_credentials:
        os.environ.pop("PRAJ_DB_URL", None)
        from praj.config import get_settings
        get_settings.cache_clear()

    if upgrade_err is not None:
        return {
            "status": "error",
            "reason": "alembic upgrade head raised",
            "detail": upgrade_err,
            "actual_version": actual_version,
            "expected_head": expected_head,
        }
    if verify_err is not None:
        return {
            "status": "error",
            "reason": "post-upgrade verification query failed",
            "detail": verify_err,
            "expected_head": expected_head,
        }
    if actual_version != expected_head:
        return {
            "status": "error",
            "reason": "alembic_version did not reach head",
            "actual_version": actual_version,
            "expected_head": expected_head,
        }
    return {"status": "ok", "ran": expected_head, "verified": actual_version}


def _migrate_auth_ok(event: dict, context: Any) -> bool:
    """Both gates must pass:
    (1) payload auth_token hmac-equal to PRAJ_MIGRATE_TOKEN;
    (2) invocation not through the :live alias (API-Gateway-reachable)."""
    # DeployH-17 (2026-11-30): PRAJ_MIGRATE_TOKEN is populated as a
    # side effect of praj.config._hydrate_env_from_secrets_manager()
    # (called from get_settings()), which reads PRAJ_MIGRATE_TOKEN_ARN
    # and writes the plaintext token into os.environ. Pre-DeployH-16
    # that side effect fired at module import because create_app()
    # called get_settings() at the top of praj/access/__init__.py.
    # DeployH-16 moved that call out of module import to fix the
    # 10 s cold-start INIT timeout -- correct fix, but it left this
    # gate reading an unset env var and returning {"status":"forbidden"}
    # on every migrate invoke. Explicitly hydrate here so the warm
    # path is unaffected (get_settings is @lru_cache(maxsize=1)) and
    # the cold migrate invoke pays the one-time Secrets Manager
    # fetch inside its 300 s timeout, not the 10 s INIT.
    from praj.config import get_settings
    get_settings()

    expected = os.environ.get("PRAJ_MIGRATE_TOKEN")
    if not expected:
        return False
    supplied = event.get("auth_token")
    if not isinstance(supplied, str):
        return False
    if not hmac.compare_digest(supplied, expected):
        return False
    arn = getattr(context, "invoked_function_arn", "") or ""
    return not arn.endswith(":live")


def handler(event: Any, context: Any):
    # Direct-invoke migrate action. API Gateway proxy events are dicts with
    # a `version`/`routeKey` shape; the `action` key never appears there, so
    # this check is safe against accidental API-side hits.
    if isinstance(event, dict):
        action = event.get("action")
        if action == "migrate":
            if not _migrate_auth_ok(event, context):
                return {"status": "forbidden"}
            # M-2 (2026-11-30): operator (deploy.ps1 Invoke-Migrations)
            # fetches praj_migrator credentials from the migrate secret
            # under their own AWS identity and passes them inline. When
            # the event omits db_credentials the function falls back to
            # the settings URL (praj_app) -- historically supported but
            # NOT recommended, since praj_app has no CREATE on schema
            # public and Alembic will fail at the first op.create_table.
            return _run_alembic_upgrade_head(event.get("db_credentials"))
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
            #
            # DeployH-23 (2026-12-01): pre-this fix, a bare
            #   except Exception: deps = None
            # swallowed every build_deps failure (DB session open,
            # Secrets Manager hydration, boto3 client init, schema
            # registry lookup). Downstream stages then raised misleading
            # errors like "textract_client missing in deps" when the
            # real cause was an upstream exception. Operators chased
            # shadows for sessions. Now: narrowed to ImportError only
            # (the dev-run boto3-absent case the comment describes);
            # every other exception propagates so (a) Lambda logs
            # include the real stack trace, (b) SFN Catch sees the
            # actual error type, (c) operators can triage from a
            # position of knowledge.
            deps = None
            deps_cm = None
            if isinstance(payload, dict) and os.environ.get("AWS_EXECUTION_ENV"):
                try:
                    from praj.workflow.stage_deps import build_deps
                except ImportError:
                    deps = None
                else:
                    deps = build_deps(stage_name, payload)
                    deps_cm = deps.get("session_cm")
            try:
                return _stage_dispatcher.dispatch(stage_name, payload, deps)
            finally:
                # DeployH-25 (2026-12-01): reset the tenant ContextVar
                # that build_deps set before opening the DB session.
                # Without this, a warm Lambda container that serves
                # another payload would inherit the previous invoke's
                # tenant -- session_scope would appear to work but
                # queries would be scoped to the wrong tenant.
                if deps is not None:
                    _tt = deps.get("_tenant_token")
                    if _tt is not None:
                        try:
                            from praj.data.tenancy import reset_current_tenant
                            reset_current_tenant(_tt)
                        except Exception:  # noqa: BLE001, S110 — cleanup must not mask the stage error
                            pass
                if deps_cm is not None:
                    try:
                        deps_cm.__exit__(None, None, None)
                    except Exception:  # noqa: BLE001, S110 — cleanup must not mask the stage error
                        pass
    return _mangum(event, context)
