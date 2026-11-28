"""X12 — idempotent-persist upsert keys + reviewer callback resiliency.

Revision ID: 0003_idempotent_persist
Revises: 0002_sfn_idempotency
Create Date: 2026-11-28

Adds the partial-unique indexes + columns that let the four
remaining repos (Extraction, RawLayer, Correction, LabeledFile)
upsert by key — mirroring C6/C7 — plus the ``callback_last_error`` +
``callback_retries`` columns that let the FastAPI reviewer endpoint
survive an SFN callback failure without 500-ing.
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0003_idempotent_persist"
down_revision: Union[str, None] = "0002_sfn_idempotency"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Extraction gains attempt_no + partial unique on (document_id,
    # attempt_no) WHERE accepted.
    with op.batch_alter_table("extractions") as b:
        b.add_column(
            sa.Column("attempt_no", sa.Integer(), nullable=False, server_default="1")
        )
    op.create_index(
        "uq_extractions_doc_attempt_accepted",
        "extractions",
        ["document_id", "attempt_no"],
        unique=True,
        sqlite_where=sa.text("accepted = 1"),
        postgresql_where=sa.text("accepted = true"),
    )

    # RawLayer — simple unique on (document_id, parser).
    with op.batch_alter_table("raw_layers") as b:
        b.create_unique_constraint("uq_raw_doc_parser", ["document_id", "parser"])

    # Correction — review_task_id back-link + partial unique index.
    with op.batch_alter_table("corrections") as b:
        b.add_column(sa.Column("review_task_id", sa.String(length=64), nullable=True))
    op.create_index(
        "ix_corrections_review_task_id",
        "corrections",
        ["review_task_id"],
    )
    op.create_index(
        "uq_corrections_review_task",
        "corrections",
        ["review_task_id"],
        unique=True,
        sqlite_where=sa.text("review_task_id IS NOT NULL"),
        postgresql_where=sa.text("review_task_id IS NOT NULL"),
    )

    # LabeledFile — document_id back-link + partial unique index on
    # (document_id, kind).
    with op.batch_alter_table("labeled_files") as b:
        b.add_column(sa.Column("document_id", sa.String(length=64), nullable=True))
    op.create_index(
        "ix_labeled_files_document_id",
        "labeled_files",
        ["document_id"],
    )
    op.create_index(
        "uq_labeled_doc_kind",
        "labeled_files",
        ["document_id", "kind"],
        unique=True,
        sqlite_where=sa.text("document_id IS NOT NULL"),
        postgresql_where=sa.text("document_id IS NOT NULL"),
    )

    # ReviewTask — callback resiliency columns.
    with op.batch_alter_table("review_tasks") as b:
        b.add_column(sa.Column("callback_last_error", sa.Text(), nullable=True))
        b.add_column(
            sa.Column(
                "callback_retries", sa.Integer(), nullable=False, server_default="0"
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("review_tasks") as b:
        b.drop_column("callback_retries")
        b.drop_column("callback_last_error")

    op.drop_index("uq_labeled_doc_kind", table_name="labeled_files")
    op.drop_index("ix_labeled_files_document_id", table_name="labeled_files")
    with op.batch_alter_table("labeled_files") as b:
        b.drop_column("document_id")

    op.drop_index("uq_corrections_review_task", table_name="corrections")
    op.drop_index("ix_corrections_review_task_id", table_name="corrections")
    with op.batch_alter_table("corrections") as b:
        b.drop_column("review_task_id")

    with op.batch_alter_table("raw_layers") as b:
        b.drop_constraint("uq_raw_doc_parser", type_="unique")

    op.drop_index("uq_extractions_doc_attempt_accepted", table_name="extractions")
    with op.batch_alter_table("extractions") as b:
        b.drop_column("attempt_no")
