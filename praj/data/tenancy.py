"""Tenant isolation.

Prod (Postgres)
---------------
Row-level security is turned on for every tenant-scoped table and the
session variable ``praj.tenant_id`` is set at the start of every request.
See the Alembic ``0001_initial`` migration for the policy SQL.

Dev/test (SQLite)
-----------------
SQLite does not support RLS. ``current_tenant()`` is a context-var that
every repository method consults; a query without an active tenant raises
``TenancyError``.
"""
from __future__ import annotations

from contextvars import ContextVar, Token

from sqlalchemy import text
from sqlalchemy.orm import Session

from ..errors import TenancyError

_current_tenant: ContextVar[str | None] = ContextVar("praj_tenant_id", default=None)


def set_current_tenant(tenant_id: str | None) -> Token:
    """Set the active tenant. Returns the ContextVar token so callers that
    need request-scoped lifetime (FastAPI dependency) can reset it."""
    return _current_tenant.set(tenant_id)


def reset_current_tenant(token: Token) -> None:
    _current_tenant.reset(token)


def current_tenant() -> str:
    tid = _current_tenant.get()
    if tid is None:
        raise TenancyError("no active tenant — call set_current_tenant() first")
    return tid


def ensure_tenant_match(record_tenant_id: str) -> None:
    """Raise if the current tenant does not own this row."""
    if record_tenant_id != current_tenant():
        raise TenancyError(
            f"tenant mismatch: row={record_tenant_id!r} active={current_tenant()!r}"
        )


def apply_rls_session_var(session: Session, tenant_id: str) -> None:
    """Postgres only — set the session GUC that RLS policies consult."""
    bind = session.get_bind()
    if bind.dialect.name != "postgresql":
        return
    session.execute(
        text("SELECT set_config('praj.tenant_id', :tid, true)"),
        {"tid": tenant_id},
    )
