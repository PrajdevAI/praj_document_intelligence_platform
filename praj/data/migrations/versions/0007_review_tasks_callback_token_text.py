"""DeployH-32 -- widen review_tasks.callback_token from VARCHAR(128) to TEXT.

Revision ID: 0007_review_tasks_callback_token_text
Revises: 0006_rls_permissive_fix
Create Date: 2026-12-02

Root cause (DeployH-32, 2026-12-02)
-----------------------------------
SFN task tokens issued by States.SendTaskSuccess/Failure/Heartbeat are
base64 strings whose length is NOT bounded at 128 characters; observed
production tokens are 500-900+ characters. ``0001_initial.py:189``
declared ``review_tasks.callback_token`` as ``sa.String(128)`` while
``praj/data/models.py:281`` declared it as ``Text``. Migration-vs-model
drift that SQLite masks (SQLite ignores VARCHAR lengths) but Postgres
enforces -- every ``enqueue_review`` INSERT with an SFN task token
blows up with::

    psycopg.errors.StringDataRightTruncation:
      value too long for type character varying(128)

on ``praj/data/repositories.py:233`` (``ReviewTaskRepo.add`` flush).

Fix
---
``ALTER COLUMN callback_token TYPE TEXT`` -- a widening, so existing
rows and application code are unaffected. Model already declares
``Text`` so no code change is needed. SQLite dev path uses
``batch_alter_table`` to go through table recreate (SQLite cannot
ALTER COLUMN TYPE in place).
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_review_tasks_callback_token_text"
down_revision: str | None = "0006_rls_permissive_fix"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.alter_column(
            "review_tasks",
            "callback_token",
            type_=sa.Text(),
            existing_type=sa.String(128),
            existing_nullable=False,
        )
    else:
        with op.batch_alter_table("review_tasks") as b:
            b.alter_column(
                "callback_token",
                type_=sa.Text(),
                existing_type=sa.String(128),
                existing_nullable=False,
            )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.alter_column(
            "review_tasks",
            "callback_token",
            type_=sa.String(128),
            existing_type=sa.Text(),
            existing_nullable=False,
        )
    else:
        with op.batch_alter_table("review_tasks") as b:
            b.alter_column(
                "callback_token",
                type_=sa.String(128),
                existing_type=sa.Text(),
                existing_nullable=False,
            )
