"""SFN stage idempotency — C6 (cost upsert key) + C7 (review task upsert key).

Revision ID: 0002_sfn_idempotency
Revises: 0001_initial
Create Date: 2026-11-26

C6 — ``cost_per_doc`` gains ``attempt_no`` + a unique constraint on
``(document_id, stage, attempt_no)``. A retrying Lambda stage with the same
SFN attempt number upserts onto the same row via
``CostRepo.add``.

C7 — ``review_tasks`` gains a partial unique index on
``(document_id, field_name) WHERE status <> 'expired'``. A retrying
EnqueueReview stage merges onto the live task instead of inserting a
duplicate. SQLite and Postgres both honour ``CREATE UNIQUE INDEX ... WHERE``.
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0002_sfn_idempotency"
down_revision: Union[str, None] = "0001_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # C6 — add attempt_no then the composite unique constraint.
    with op.batch_alter_table("cost_per_doc") as b:
        b.add_column(sa.Column("attempt_no", sa.Integer(), nullable=False, server_default="1"))
        b.create_unique_constraint(
            "uq_cost_doc_stage_attempt",
            ["document_id", "stage", "attempt_no"],
        )

    # C7 — partial unique index. op.create_index supports the
    # dialect-scoped WHERE kwargs; both SQLite and Postgres parse
    # ``CREATE UNIQUE INDEX ... WHERE``.
    op.create_index(
        "uq_review_tasks_doc_field_active",
        "review_tasks",
        ["document_id", "field_name"],
        unique=True,
        sqlite_where=sa.text("status != 'expired'"),
        postgresql_where=sa.text("status != 'expired'"),
    )


def downgrade() -> None:
    op.drop_index("uq_review_tasks_doc_field_active", table_name="review_tasks")
    with op.batch_alter_table("cost_per_doc") as b:
        b.drop_constraint("uq_cost_doc_stage_attempt", type_="unique")
        b.drop_column("attempt_no")
