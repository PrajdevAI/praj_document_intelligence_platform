"""Cold-start regression guard (DeployH-16, 2026-11-30).

The staging deployment crashed with repeated `platform.initReport
status=timeout at 10 seconds` because importing ``praj.lambda_handler``
reached ``praj.access.__init__.create_app()`` at module load, which
called ``get_settings()`` -- hydrating the @lru_cache via one STS
``GetCallerIdentity`` + three Secrets Manager ``GetSecretValue`` calls
against VPC endpoints. The cumulative network cost pushed Lambda INIT
past the 10 s hard budget; API Gateway then returned 503 to /health
after its own 30 s cold-start wait.

Fix (DeployH-16): ``create_app`` now reads ``PRAJ_ENV`` directly from
``os.environ`` instead of going through ``get_settings``. /health is
unchanged (returns {"status":"ok"} with zero dependency calls); a new
/ready endpoint exercises settings hydration + a DB SELECT 1 so an
operator still has a deep readiness probe.

This test file guards four invariants:

1. ``import praj.lambda_handler`` must not trigger ``boto3.client(...)``
   at any point during module load. Spawned in a subprocess so sys.
   modules caching in the parent test runner cannot mask the bug.

2. GET /health hits no boto3 client. Returns 200 + {"status":"ok"}.

3. GET /ready is registered and returns one of {200, 503}. If 200,
   the body contains "settings":"ok" and "db":"ok"; if 503, it
   carries a structured breakdown.

4. The two sibling Lambda handlers (orphan sweeper + textract
   completion) likewise create boto3 clients lazily inside the
   handler body, not at module load. Verified by importing each
   module under the same trap and asserting zero client calls.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap


def _probe_script(target_import: str) -> str:
    """Build a self-contained Python script that traps every
    ``boto3.client(...)`` call during the specified import. Exits 0
    with the trapped service name list on stdout; exits non-zero on
    any trap hit."""
    return textwrap.dedent(
        f"""
        import sys
        import boto3

        _calls = []
        _orig = boto3.client
        def _trap(service_name, *args, **kwargs):
            _calls.append(service_name)
            raise AssertionError(
                "boto3.client(%r) called during module import of %s -- "
                "cold-start regression (DeployH-16)" % (service_name, {target_import!r})
            )
        boto3.client = _trap
        try:
            import {target_import}  # noqa: F401
        except AssertionError as exc:
            print("TRAP:", exc)
            sys.exit(2)
        except Exception as exc:
            print("IMPORT-ERROR:", type(exc).__name__, exc)
            sys.exit(3)
        print("OK trapped=%s" % _calls)
        sys.exit(0)
        """
    )


def _run_probe(target_import: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _probe_script(target_import)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_lambda_handler_import_calls_no_boto3_client():
    """DeployH-16 primary guard. Fails if importing praj.lambda_handler
    triggers any boto3.client(...) call -- which is what blew the
    staging cold-start past the Lambda 10 s INIT budget.
    """
    r = _run_probe("praj.lambda_handler")
    assert r.returncode == 0, (
        f"import triggered boto3.client; stdout={r.stdout!r} stderr={r.stderr!r}"
    )
    assert "OK trapped=[]" in r.stdout, r.stdout


def test_orphan_sweeper_import_calls_no_boto3_client():
    """Audit sibling Lambda. OrphanSweeperFunction's entry module must
    not create boto3 clients at import time; clients are lazy inside
    ``_sfn_client()`` and friends.
    """
    r = _run_probe("praj.workflow.orphan_sweeper")
    assert r.returncode == 0, (
        f"import triggered boto3.client; stdout={r.stdout!r} stderr={r.stderr!r}"
    )


def test_textract_completion_import_calls_no_boto3_client():
    """Audit sibling Lambda. TextractCompletionFunction's entry module
    must not create boto3 clients at import time; clients are lazy
    inside ``_get_clients()``.
    """
    r = _run_probe("praj.workflow.textract_completion_handler")
    assert r.returncode == 0, (
        f"import triggered boto3.client; stdout={r.stdout!r} stderr={r.stderr!r}"
    )


def test_health_endpoint_touches_no_secrets_manager_or_sts(monkeypatch):
    """GET /health is the liveness probe; it must not call Secrets
    Manager, STS, or any other dependency. Any such call under cold
    start risks re-introducing the 503."""
    import boto3
    offending_calls: list[str] = []
    _orig = boto3.client

    def _tracer(service_name, *args, **kwargs):
        offending_calls.append(service_name)
        return _orig(service_name, *args, **kwargs)

    monkeypatch.setattr(boto3, "client", _tracer)

    from fastapi.testclient import TestClient

    from praj.access import app

    client = TestClient(app)
    r = client.get("/health")
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "ok"}

    sensitive = [c for c in offending_calls if c in ("secretsmanager", "sts", "kms")]
    assert sensitive == [], (
        f"/health triggered dependency calls to {sensitive} -- "
        "DeployH-16 invariant broken"
    )


def test_ready_endpoint_is_registered_and_returns_200_or_503():
    """GET /ready must exist as a dedicated route (not a catch-all)
    and respond with either 200 (settings + DB both healthy) or
    503 (one of them is degraded) -- not 404."""
    from fastapi.testclient import TestClient

    from praj.access import app

    client = TestClient(app)
    r = client.get("/ready")
    assert r.status_code in (200, 503), (
        f"/ready returned unexpected status {r.status_code}: {r.text}"
    )
    body = r.json()
    assert "status" in body, body
    # Both success and failure shapes include a 'settings' breakdown.
    # A 200 body additionally carries 'db':'ok'; a 503 body carries at
    # least one of the per-check error strings.
    if r.status_code == 200:
        assert body.get("settings") == "ok", body
        assert body.get("db") == "ok", body
    else:
        has_breakdown = (
            (body.get("settings", "") and body["settings"] != "ok") or
            (body.get("db", "") and body["db"] != "ok")
        )
        assert has_breakdown, body
