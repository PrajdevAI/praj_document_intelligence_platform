"""initial schema — all 10 tables + Postgres RLS + pgvector

Revision ID: 0001_initial
Revises:
Create Date: 2026-11-25

Writes the full schema from ``praj.data.models`` plus:

- Postgres-only: ``CREATE EXTENSION pgvector`` and the ``raw_layers.embedding``
  vector column (skipped on SQLite).
- Postgres-only: Row-Level Security (RLS) policies keyed on
  ``current_setting('praj.tenant_id', true)`` for every tenant-scoped
  table — mirrors the ``praj.data.tenancy.apply_rls_session_var`` contract.
- Postgres-only: a DSPy read-only SELECT policy on ``labeled_files`` that
  rejects any row whose ``split`` is not ``'train'`` — the C2 invariant
  at the DB layer. Dev/test (SQLite) skips the policy; ``LabeledFileRepo.train()``
  is the application-level backstop.

SQLite is used in dev/test — the migration branches on
``op.get_bind().dialect.name`` so PG-only features never run against SQLite.
"""
from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0001_initial"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# Tables scoped by tenant_id — used to generate RLS policies on Postgres.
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
    op.create_table(
        "tenants",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("kms_key_arn", sa.String(255)),
        sa.Column("allowed_inference_profiles", sa.JSON, nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )

    op.create_table(
        "documents",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("tenant_id", sa.String(64), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("file_hash", sa.String(64), nullable=False),
        sa.Column("source_uri", sa.String(1024), nullable=False),
        sa.Column("mime_type", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(64)),
        sa.Column("schema_version", sa.Integer, nullable=False, server_default="1"),
        sa.Column("status", sa.String(32), nullable=False, server_default="received"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.UniqueConstraint("tenant_id", "file_hash", "schema_version",
                            name="uq_tenant_file_schema"),
    )
    op.create_index("ix_documents_tenant_id", "documents", ["tenant_id"])
    op.create_index("ix_documents_status", "documents", ["tenant_id", "status"])

    op.create_table(
        "raw_layers",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("document_id", sa.String(64), sa.ForeignKey("documents.id"), nullable=False),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("parser", sa.String(32), nullable=False),
        sa.Column("blocks", sa.JSON, nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_index("ix_raw_layers_document_id", "raw_layers", ["document_id"])
    op.create_index("ix_raw_layers_tenant_id", "raw_layers", ["tenant_id"])

    op.create_table(
        "extractions",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("document_id", sa.String(64), sa.ForeignKey("documents.id"), nullable=False),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("model_id", sa.String(128), nullable=False),
        sa.Column("prompt_version", sa.String(64), nullable=False),
        sa.Column("record", sa.JSON, nullable=False, server_default="{}"),
        sa.Column("accepted", sa.Boolean, nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_index("ix_extractions_document_id", "extractions", ["document_id"])
    op.create_index("ix_extractions_tenant_id", "extractions", ["tenant_id"])

    op.create_table(
        "corrections",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("document_id", sa.String(64), sa.ForeignKey("documents.id"), nullable=False),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("field_name", sa.String(128), nullable=False),
        sa.Column("before_value", sa.Text),
        sa.Column("after_value", sa.Text),
        sa.Column("reviewer_id", sa.String(64), nullable=False),
        sa.Column("reviewer_role", sa.String(32), nullable=False),
        sa.Column("layout_fingerprint", sa.String(64), nullable=False),
        sa.Column("uncalibrated", sa.Boolean, nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_index("ix_corrections_document_id", "corrections", ["document_id"])
    op.create_index("ix_corrections_tenant_id", "corrections", ["tenant_id"])

    op.create_table(
        "labeled_files",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("file_hash", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(64), nullable=False),
        sa.Column("split", sa.String(16), nullable=False),
        sa.Column("record", sa.JSON, nullable=False, server_default="{}"),
        sa.Column("labeler_a", sa.String(64), nullable=False),
        sa.Column("labeler_b", sa.String(64)),
        sa.Column("kappa", sa.Float),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint("split IN ('train','test','retired')",
                           name="ck_labeled_files_split"),
        sa.UniqueConstraint("tenant_id", "file_hash", name="uq_labeled_tenant_file"),
    )
    op.create_index("ix_labeled_files_tenant_id", "labeled_files", ["tenant_id"])

    op.create_table(
        "compiled_prompts",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(64), nullable=False),
        sa.Column("model_id", sa.String(128), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("prompt", sa.Text, nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="candidate"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.UniqueConstraint("tenant_id", "kind", "model_id", "version",
                            name="uq_compiled_prompt"),
    )
    op.create_index("ix_compiled_prompts_tenant_id", "compiled_prompts", ["tenant_id"])

    op.create_table(
        "global_rule_audit",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("rule_id", sa.String(64), nullable=False),
        sa.Column("rule_version", sa.Integer, nullable=False),
        sa.Column("scope", sa.Text, nullable=False),
        sa.Column("platform_admin", sa.String(64), nullable=False),
        sa.Column("legal_reviewer", sa.String(64), nullable=False),
        sa.Column("legal_review_doc_uri", sa.String(1024), nullable=False),
        sa.Column("shadow_run_report_uri", sa.String(1024), nullable=False),
        sa.Column("promoted_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("retracted_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_global_rule_audit_rule_id", "global_rule_audit", ["rule_id"])

    op.create_table(
        "review_tasks",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("document_id", sa.String(64), sa.ForeignKey("documents.id"), nullable=False),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("field_name", sa.String(128), nullable=False),
        sa.Column("tier", sa.String(16), nullable=False),
        sa.Column("candidate_value", sa.Text),
        sa.Column("evidence_crop_uri", sa.String(1024)),
        sa.Column("callback_token", sa.String(128), nullable=False),
        sa.Column("callback_expires_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("assignee", sa.String(64)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.CheckConstraint("tier IN ('strict','relaxed')", name="ck_review_tier"),
    )
    op.create_index("ix_review_tasks_document_id", "review_tasks", ["document_id"])
    op.create_index("ix_review_tasks_tenant_id", "review_tasks", ["tenant_id"])

    op.create_table(
        "cost_per_doc",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("document_id", sa.String(64), sa.ForeignKey("documents.id"), nullable=False),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("cost_cents", sa.Integer, nullable=False, server_default="0"),
        sa.Column("input_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("output_tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.create_index("ix_cost_per_doc_document_id", "cost_per_doc", ["document_id"])
    op.create_index("ix_cost_per_doc_tenant_id", "cost_per_doc", ["tenant_id"])

    # --- Postgres-only extras ---------------------------------------------
    if _is_postgres():
        # pgvector extension + embedding column on raw_layers
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
        op.execute(
            "ALTER TABLE raw_layers ADD COLUMN IF NOT EXISTS layout_embedding vector(768)"
        )

        # RLS: every tenant-scoped table gets a USING/WITH CHECK on
        # praj.tenant_id GUC. See praj/data/tenancy.py::apply_rls_session_var.
        for tbl in _TENANT_SCOPED_TABLES:
            op.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY")
            op.execute(
                f"""
                CREATE POLICY tenant_isolation_{tbl}
                ON {tbl}
                AS RESTRICTIVE
                USING (tenant_id = current_setting('praj.tenant_id', true))
                WITH CHECK (tenant_id = current_setting('praj.tenant_id', true))
                """
            )

        # C2: DSPy-role SELECT policy on labeled_files — only split='train'.
        # Requires the DSPy app role to connect with its own role; the
        # runbook grants SELECT on labeled_files to that role only.
        op.execute(
            """
            CREATE POLICY c2_dspy_train_only
            ON labeled_files
            AS RESTRICTIVE
            FOR SELECT
            TO PUBLIC
            USING (
                split = 'train'
                OR current_setting('praj.role', true) <> 'dspy'
            )
            """
        )


def downgrade() -> None:
    if _is_postgres():
        op.execute("DROP POLICY IF EXISTS c2_dspy_train_only ON labeled_files")
        for tbl in _TENANT_SCOPED_TABLES:
            op.execute(f"DROP POLICY IF EXISTS tenant_isolation_{tbl} ON {tbl}")
            op.execute(f"ALTER TABLE {tbl} DISABLE ROW LEVEL SECURITY")

    for tbl in (
        "cost_per_doc",
        "review_tasks",
        "global_rule_audit",
        "compiled_prompts",
        "labeled_files",
        "corrections",
        "extractions",
        "raw_layers",
        "documents",
        "tenants",
    ):
        op.drop_table(tbl)
