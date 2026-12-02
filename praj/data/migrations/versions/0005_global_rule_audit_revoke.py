"""DeployH-24 -- revoke default SELECT on global_rule_audit.

Revision ID: 0005_global_rule_audit_revoke
Revises: 0004_sweeper_privileged_rls
Create Date: 2026-12-01

``global_rule_audit`` is a platform-level cross-tenant table (H2 -- opt-in
global-rule promotion audit). It deliberately has no ``tenant_id``
column, so RLS cannot gate it; `_TENANT_SCOPED_TABLES` in 0001_initial
correctly excludes it. The remaining access control is role-based.

Pre-this migration, operators had no machine-visible guardrail
preventing the runtime Lambda role (which holds broad schema grants
for tenant tables) from reading cross-tenant audit rows. This
migration explicitly REVOKEs SELECT from PUBLIC and documents the
required GRANT: only the platform-admin DB role should be granted
SELECT; the runtime praj_app and praj_dspy roles must not have it.

The REVOKE is idempotent (safe to re-run), fail-closed (if an operator
later accidentally runs GRANT SELECT ON global_rule_audit TO PUBLIC,
re-running this migration undoes it), and Postgres-only (the SQLite
dev path has no role concept).
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0005_global_rule_audit_revoke"
down_revision: str | None = "0004_sweeper_privileged_rls"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    if not _is_postgres():
        return
    # Explicit REVOKE from PUBLIC. Defence-in-depth against future
    # policy drift. The required operator-side GRANT is documented in
    # the COMMENT below and in the deploy runbook:
    #   CREATE ROLE praj_platform_admin NOINHERIT;
    #   GRANT SELECT ON global_rule_audit TO praj_platform_admin;
    #   GRANT INSERT ON global_rule_audit TO praj_platform_admin;
    # The runtime praj_app and praj_dspy roles MUST NOT be granted
    # SELECT on this table.
    op.execute("REVOKE SELECT ON global_rule_audit FROM PUBLIC")
    op.execute(
        "COMMENT ON TABLE global_rule_audit IS "
        "'H2 platform audit. DeployH-24: SELECT revoked from PUBLIC. "
        "Grant SELECT to praj_platform_admin role only; "
        "runtime roles (praj_app, praj_dspy) must not have SELECT.'"
    )


def downgrade() -> None:
    if not _is_postgres():
        return
    # Re-grant to PUBLIC (restores the pre-migration default). Does
    # NOT drop the COMMENT -- the audit trail of DeployH-24 remains.
    op.execute("GRANT SELECT ON global_rule_audit TO PUBLIC")
