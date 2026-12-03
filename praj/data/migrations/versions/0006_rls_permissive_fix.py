"""DeployH-31 -- tenant_isolation policies must be PERMISSIVE, not RESTRICTIVE.

Revision ID: 0006_rls_permissive_fix
Revises: 0005_global_rule_audit_revoke
Create Date: 2026-12-02

Root cause (DeployH-31, 2026-12-02)
-----------------------------------
Migration 0001_initial creates one ``tenant_isolation_<tbl>`` policy per
tenant-scoped table ``AS RESTRICTIVE``. There is NO complementary
PERMISSIVE policy for those tables (``sweeper_privileged_read`` in 0004
exists only on ``review_tasks`` and is ``FOR SELECT`` only).

Per PostgreSQL RLS semantics (CREATE POLICY docs):

    (OR of permissive expressions) AND (AND of restrictive expressions)

With zero permissive expressions the left-hand side reduces to FALSE,
and ``FALSE AND X = FALSE`` -- every row access is denied regardless of
what the RESTRICTIVE expression returns. The pre-DeployH-30 silent-
swallow + missing ``file_hash`` key meant arrival never emitted an INSERT
so this latent defect hid behind other errors. DeployH-30's file_hash
fix finally let arrival hit the database, and every INSERT was rejected
with::

    psycopg.errors.InsufficientPrivilege: new row violates
    row-level security policy for table "documents"

Fix
---
Recreate ``tenant_isolation_<tbl>`` for every tenant-scoped table
``AS PERMISSIVE`` so the GUC-matching expression is what GRANTS access
(and WITH CHECK keeps the cross-tenant write guard intact).

Composition after this migration:

* All tenant-scoped tables: one PERMISSIVE ``tenant_isolation_<tbl>``
  -> access iff ``tenant_id = current_setting('praj.tenant_id', true)``.
* ``review_tasks``: adds the PERMISSIVE ``sweeper_privileged_read``
  (from 0004) for the orphan sweeper's SELECT path. Combined via OR:
  tenant match OR sweeper sentinel for SELECT only. Writes still
  require tenant match because ``sweeper_privileged_read`` is
  ``FOR SELECT``.
* ``labeled_files``: still carries the RESTRICTIVE ``c2_dspy_train_only``
  (from 0001) narrowing SELECT to ``split='train'`` when the DSPy
  role is active. Combined: ``(tenant match) AND (train OR not dspy)``.
  That policy is correctly layered on top of the new PERMISSIVE base.
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0006_rls_permissive_fix"
down_revision: str | None = "0005_global_rule_audit_revoke"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_TENANT_SCOPED_TABLES = (
    "documents",
    "raw_layers",
    "extractions",
    "corrections",
    "labeled_files",
    "compiled_prompts",
    "review_tasks",
    "cost_per_doc",
)


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    if not _is_postgres():
        return
    for tbl in _TENANT_SCOPED_TABLES:
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation_{tbl} ON {tbl}")
        op.execute(
            f"""
            CREATE POLICY tenant_isolation_{tbl}
            ON {tbl}
            AS PERMISSIVE
            USING (tenant_id = current_setting('praj.tenant_id', true))
            WITH CHECK (tenant_id = current_setting('praj.tenant_id', true))
            """
        )


def downgrade() -> None:
    if not _is_postgres():
        return
    for tbl in _TENANT_SCOPED_TABLES:
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation_{tbl} ON {tbl}")
        op.execute(
            f"""
            CREATE POLICY tenant_isolation_{tbl}
            ON {tbl}
            AS RESTRICTIVE
            USING (tenant_id = current_setting('praj.tenant_id', true))
            WITH CHECK (tenant_id = current_setting('praj.tenant_id', true))
            """
        )
