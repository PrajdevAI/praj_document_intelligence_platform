"""Engine + session factory.

- Prod URL: Aurora PostgreSQL. RLS is installed via Alembic migration.
- Dev/test URL: SQLite. The split invariant and tenant filter are enforced
  at the repository layer (see ``praj.data.tenancy``).
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from ..config import get_settings

# Sentinel tenant_id used by the orphan sweeper to enumerate pending
# callbacks across all tenants. A Postgres RLS policy (migration 0004)
# allows SELECT only on review_tasks when this sentinel is active.
SWEEPER_PRIVILEGED = "SWEEPER_PRIVILEGED"

_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def get_engine() -> Engine:
    global _engine, _SessionLocal
    if _engine is None:
        url = get_settings().db_url
        connect_args = {"check_same_thread": False} if url.startswith("sqlite") else {}
        _engine = create_engine(url, future=True, connect_args=connect_args)
        _SessionLocal = sessionmaker(bind=_engine, autoflush=False, expire_on_commit=False)
    return _engine


def session_factory() -> sessionmaker[Session]:
    get_engine()
    assert _SessionLocal is not None
    return _SessionLocal


@contextmanager
def session_scope() -> Iterator[Session]:
    """Context manager — commits on exit, rolls back on exception.

    On Postgres with an active tenant, sets ``praj.tenant_id`` GUC so
    RLS policies (see ``0001_initial`` migration) take effect.
    """
    factory = session_factory()
    s: Session = factory()
    try:
        if s.get_bind().dialect.name == "postgresql":
            from sqlalchemy.exc import ProgrammingError

            from .tenancy import _current_tenant, apply_rls_session_var

            tid = _current_tenant.get()
            # R2 (2026-11-30): refuse Postgres session_scope without a
            # tenant. A silent master-run reopens the G2 hole — any
            # caller that forgets set_current_tenant() would run with
            # BYPASSRLS. Cross-tenant work must use session_scope_privileged().
            if not tid:
                raise RuntimeError(
                    "session_scope() requires an active tenant on Postgres. "
                    "Call set_current_tenant(tid) before opening the context, "
                    "or use session_scope_privileged() for cross-tenant "
                    "enumeration (orphan sweeper pattern)."
                )
            apply_rls_session_var(s, tid)
            # G2 (2026-11-30): switch to the restricted praj_app role
            # for the duration of this tx. Master connects (BYPASSRLS),
            # SET LOCAL reverts at COMMIT/ROLLBACK, and within the tx
            # the effective role is praj_app (NOBYPASSRLS per
            # scripts/db/bootstrap-staging.sql). RLS is now backed by
            # the connecting role, not just by FORCE RLS on the owner.
            # Alembic never takes this path (own connection), and the
            # orphan sweeper's session_scope_privileged skips the switch.
            try:
                s.execute(text("SET LOCAL ROLE praj_app"))
            except ProgrammingError as exc:
                # R1 (2026-11-30): InsufficientPrivilege (SQLSTATE 42501)
                # means either bootstrap-staging.sql has not run against
                # this cluster, or the master credential has lost
                # praj_app membership (e.g. post-rotation to a scoped
                # role). Re-raise with an actionable message instead of
                # the opaque psycopg2 trace.
                raise RuntimeError(
                    "session_scope() failed to SET LOCAL ROLE praj_app. "
                    "Either scripts/db/bootstrap-staging.sql has not run "
                    "against this cluster, or the connecting role has "
                    "lost praj_app membership after a secret rotation. "
                    "Re-run bootstrap-staging.sql under the current "
                    "master credential."
                ) from exc
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


@contextmanager
def session_scope_privileged() -> Iterator[Session]:
    """FP-C4 — sweeper-only privileged session.

    Opens a session that sets ``praj.tenant_id = SWEEPER_PRIVILEGED`` on
    Postgres so the RLS policy in migration 0004 permits SELECT on
    ``review_tasks``. SQLite dev path has no RLS; the sentinel is set on
    the ContextVar for symmetry so repository helpers that still consult
    ``current_tenant()`` do not trip over an unset tenant.

    This context MUST be used only for cross-tenant enumeration (DISTINCT
    tenant_id). Per-row work must run inside a plain ``session_scope()``
    under the real tenant.
    """
    factory = session_factory()
    s: Session = factory()
    try:
        if s.get_bind().dialect.name == "postgresql":
            s.execute(
                text("SELECT set_config('praj.tenant_id', :tid, true)"),
                {"tid": SWEEPER_PRIVILEGED},
            )
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def reset_engine_for_tests() -> None:
    """Allow tests to swap the URL via env between runs."""
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionLocal = None
