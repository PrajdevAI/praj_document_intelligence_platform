"""FP-C4 — orphan-sweeper privileged RLS + cumulative sweep attempts.

Revision ID: 0004_sweeper_privileged_rls
Revises: 0003_idempotent_persist
Create Date: 2026-11-29

- Adds ``review_tasks.sweep_attempts`` so the sweeper tracks cumulative
  sweeps across cycles separately from ``callback_retries`` (which the
  resolve endpoint resets on success).
- On Postgres, adds a PERMISSIVE policy allowing SELECT on review_tasks
  when ``praj.tenant_id = 'SWEEPER_PRIVILEGED'`` so the sweeper can
  enumerate DISTINCT tenant_ids without bypassing RLS globally. The
  existing RESTRICTIVE tenant_isolation policy continues to gate writes.
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0004_sweeper_privileged_rls"
down_revision: Union[str, None] = "0003_idempotent_persist"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("review_tasks") as b:
        b.add_column(
            sa.Column(
                "sweep_attempts", sa.Integer(), nullable=False, server_default="0"
            )
        )

    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # PERMISSIVE policy — composes with the RESTRICTIVE
        # tenant_isolation_review_tasks via logical OR for SELECT, logical
        # AND for the RESTRICTIVE write policy. Writes still require the
        # real tenant match.
        op.execute(
            """
            CREATE POLICY sweeper_privileged_read ON review_tasks
                AS PERMISSIVE
                FOR SELECT
                USING (current_setting('praj.tenant_id', true) = 'SWEEPER_PRIVILEGED')
            """
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP POLICY IF EXISTS sweeper_privileged_read ON review_tasks")
    with op.batch_alter_table("review_tasks") as b:
        b.drop_column("sweep_attempts")
