"""Postgres RLS integration — the production-posture isolation check.

This test is skipped unless ``PRAJ_PG_TEST_URL`` points at a reachable
Postgres (psycopg URL). The repo's ``docker/docker-compose.yml`` boots one
on port 5433; the manual runbook documents the one-liner.

The test reproduces the RLS contract from
``praj/data/migrations/versions/0001_initial.py``:

- every tenant-scoped table has ``tenant_isolation_<table>`` policy keyed
  on ``current_setting('praj.tenant_id', true)``,
- ``FORCE ROW LEVEL SECURITY`` is on so even table-owner roles respect it,
- a session that sets ``praj.tenant_id='t1'`` cannot see t2 rows and
  cannot INSERT a row where ``tenant_id='t2'``.

The ``praj_app`` role does NOT need to be pre-created — this test creates
it, grants the minimum rights, and uses ``SET LOCAL ROLE`` inside the
transaction so the test cleans itself up.
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DatabaseError, ProgrammingError

from praj.data.models import Base

pytestmark = pytest.mark.integration


PRAJ_PG_TEST_URL = os.environ.get("PRAJ_PG_TEST_URL", "")


def _should_skip() -> str | None:
    if not PRAJ_PG_TEST_URL:
        return (
            "PRAJ_PG_TEST_URL not set — start Postgres via "
            "`docker compose -f docker/docker-compose.yml up -d postgres` and set "
            "PRAJ_PG_TEST_URL to e.g. "
            "postgresql+psycopg://praj:<pw>@127.0.0.1:5433/praj"
        )
    return None


@pytest.fixture(scope="module")
def pg_engine():
    reason = _should_skip()
    if reason is not None:
        pytest.skip(reason)
    engine = create_engine(PRAJ_PG_TEST_URL, future=True)
    # Verify we can connect before running the migration.
    try:
        with engine.connect() as c:
            c.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 — diverse psycopg/socket errors all map to skip
        pytest.skip(f"cannot connect to PRAJ_PG_TEST_URL: {exc}")
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def migrated(pg_engine):
    """Apply the Alembic head migration against the test DB.

    We run alembic as a subprocess so the test does not have to import
    alembic programmatically; the ``alembic.ini`` on disk already points at
    ``praj.config``'s ``PRAJ_DB_URL``.
    """
    env = os.environ.copy()
    env["PRAJ_DB_URL"] = PRAJ_PG_TEST_URL
    # First drop existing tables to make the test idempotent.
    Base.metadata.drop_all(pg_engine)
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.fail(
            f"alembic upgrade head failed:\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    yield pg_engine
    # Leave the schema in place — the module scope means re-runs re-apply.


def _ensure_app_role(engine) -> None:
    """Create praj_app if needed, grant minimum rights on our tables."""
    with engine.begin() as c:
        # NB: CREATE ROLE must run outside a transaction block in some setups
        # but Postgres' default is permissive. If it fails due to existing
        # role, ignore.
        try:
            c.execute(text("CREATE ROLE praj_app LOGIN PASSWORD 'rls-test'"))
        except ProgrammingError:
            pass
        except DatabaseError:
            pass
        # Grant usage + full table rights on every tenant-scoped table.
        for tbl in (
            "tenants",
            "documents",
            "raw_layers",
            "extractions",
            "corrections",
            "labeled_files",
            "compiled_prompts",
            "review_tasks",
            "cost_per_doc",
        ):
            c.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {tbl} TO praj_app"))
            c.execute(
                text(
                    "GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO praj_app"
                )
            )


def test_rls_isolates_tenants(migrated):
    engine = migrated
    _ensure_app_role(engine)

    # Seed two tenants + one doc each as the owner (bypass RLS for seeding).
    with engine.begin() as c:
        c.execute(text("INSERT INTO tenants (id, name) VALUES ('t1', 't1'), ('t2', 't2') ON CONFLICT DO NOTHING"))
        # FORCE RLS applies even to the table owner; set the GUC so inserts
        # succeed under the WITH CHECK policy.
        c.execute(text("SELECT set_config('praj.tenant_id', 't1', true)"))
        c.execute(
            text(
                "INSERT INTO documents (id, tenant_id, file_hash, source_uri, mime_type, schema_version, status) "
                "VALUES ('d-t1', 't1', 'h1', 'upload://a', 'application/pdf', 1, 'done') "
                "ON CONFLICT DO NOTHING"
            )
        )
        c.execute(text("SELECT set_config('praj.tenant_id', 't2', true)"))
        c.execute(
            text(
                "INSERT INTO documents (id, tenant_id, file_hash, source_uri, mime_type, schema_version, status) "
                "VALUES ('d-t2', 't2', 'h2', 'upload://b', 'application/pdf', 1, 'done') "
                "ON CONFLICT DO NOTHING"
            )
        )

    # As praj_app with tenant_id='t1', we must see only t1's row.
    with engine.begin() as c:
        c.execute(text("SET LOCAL ROLE praj_app"))
        c.execute(text("SELECT set_config('praj.tenant_id', 't1', true)"))
        rows = c.execute(text("SELECT id, tenant_id FROM documents")).fetchall()
        ids = [r[0] for r in rows]
        assert "d-t1" in ids, ids
        assert "d-t2" not in ids, ids

    # And an INSERT with the wrong tenant_id must be rejected by WITH CHECK.
    with engine.connect() as c, c.begin():
        c.execute(text("SET LOCAL ROLE praj_app"))
        c.execute(text("SELECT set_config('praj.tenant_id', 't1', true)"))
        with pytest.raises(Exception):  # noqa: B017 — PG RLS raises diverse concrete psycopg errors
            c.execute(
                text(
                    "INSERT INTO documents (id, tenant_id, file_hash, source_uri, mime_type, schema_version, status) "
                    "VALUES ('d-crossed', 't2', 'hX', 'upload://x', 'application/pdf', 1, 'done')"
                )
            )


def test_session_scope_sets_rls_guc(migrated, monkeypatch):
    """P0-1 — session_scope() applies apply_rls_session_var on Postgres.

    R4 (2026-11-30): also asserts that SET LOCAL ROLE praj_app took
    effect inside the transaction (the G2 fix in
    praj/data/db.py::session_scope). Without this assertion, the G2
    wire-up had zero green/red test signal.
    """
    from sqlalchemy import text as sa_text

    from praj.data import db as db_mod
    from praj.data.tenancy import set_current_tenant

    monkeypatch.setenv("PRAJ_DB_URL", PRAJ_PG_TEST_URL)
    from praj.config import get_settings

    get_settings.cache_clear()
    db_mod.reset_engine_for_tests()
    token = set_current_tenant("t1")
    try:
        with db_mod.session_scope() as s:
            val = s.execute(
                sa_text("SELECT current_setting('praj.tenant_id', true)")
            ).scalar()
            assert val == "t1", val
            # R4 — SET LOCAL ROLE praj_app must have taken effect.
            effective = s.execute(sa_text("SELECT current_user")).scalar()
            assert effective == "praj_app", (
                f"expected current_user='praj_app' after SET LOCAL ROLE, got {effective!r}"
            )
    finally:
        from praj.data.tenancy import reset_current_tenant

        reset_current_tenant(token)
        db_mod.reset_engine_for_tests()


def test_session_scope_refuses_without_tenant_on_postgres(migrated, monkeypatch):
    """R2 (2026-11-30): session_scope() must raise on Postgres when no
    tenant is set, to prevent silent master-runs that would reopen the
    G2 hole. Cross-tenant work uses session_scope_privileged() instead.
    """
    import pytest

    from praj.data import db as db_mod
    from praj.data.tenancy import _current_tenant

    monkeypatch.setenv("PRAJ_DB_URL", PRAJ_PG_TEST_URL)
    from praj.config import get_settings

    get_settings.cache_clear()
    db_mod.reset_engine_for_tests()
    # Explicitly ensure the ContextVar is empty for this test.
    assert not _current_tenant.get()
    try:
        with pytest.raises(RuntimeError, match="requires an active tenant"):
            with db_mod.session_scope():
                pytest.fail("session_scope should have raised before yielding")
    finally:
        db_mod.reset_engine_for_tests()


def test_c2_dspy_split_policy(migrated):
    """C2 — DSPy role can only SELECT split='train' rows from labeled_files."""
    engine = migrated
    _ensure_app_role(engine)

    with engine.begin() as c:
        c.execute(text("SELECT set_config('praj.tenant_id', 't1', true)"))
        c.execute(
            text(
                "INSERT INTO labeled_files (tenant_id, file_hash, kind, split, labeler_a) VALUES "
                "('t1','hA','invoice','train','a1'),"
                "('t1','hB','invoice','test','a1'),"
                "('t1','hC','invoice','retired','a1') "
                "ON CONFLICT DO NOTHING"
            )
        )

    # As a DSPy role we only see train rows. The GUC praj.role='dspy' is the
    # key the restrictive policy inspects.
    with engine.begin() as c:
        c.execute(text("SET LOCAL ROLE praj_app"))
        c.execute(text("SELECT set_config('praj.tenant_id', 't1', true)"))
        c.execute(text("SELECT set_config('praj.role', 'dspy', true)"))
        splits = [r[0] for r in c.execute(
            text("SELECT split FROM labeled_files")
        ).fetchall()]
        assert set(splits).issubset({"train"}), splits

    # Without the dspy role flag, all three splits are visible to praj_app.
    with engine.begin() as c:
        c.execute(text("SET LOCAL ROLE praj_app"))
        c.execute(text("SELECT set_config('praj.tenant_id', 't1', true)"))
        c.execute(text("SELECT set_config('praj.role', 'app', true)"))
        splits = [r[0] for r in c.execute(
            text("SELECT split FROM labeled_files")
        ).fetchall()]
        assert set(splits) >= {"train", "test", "retired"}, splits
