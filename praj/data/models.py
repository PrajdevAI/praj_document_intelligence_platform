"""SQLAlchemy models for the Praj platform.

Design notes
============
- Multi-tenancy is enforced two ways: every table has ``tenant_id`` and prod
  uses Postgres RLS (see ``praj.data.tenancy``). On SQLite dev + test the
  tenant filter is applied at the repository layer. This keeps tests fast
  and still catches obvious cross-tenant bugs.
- **C2 (DSPy data-split invariant)** is modelled as a NOT NULL CHECK on
  ``LabeledFile.split`` plus a composite unique index on ``(tenant_id,
  file_hash)``. The actual SQL constraint that forbids a DSPy job from
  selecting non-train rows is a Postgres RLS policy set by
  ``praj.data.tenancy.install_c2_policy``; on SQLite the application-level
  ``praj.learning.split.read_train_only`` check closes the gap.
- **H2 (global_rule_audit)** is append-only in practice; we don't model it
  as a DB-level immutability trigger here because SQLite does not support
  one — the repository layer only ever INSERTs.
- **I1 (cost_per_doc)** has one row per (document, stage) emitted by
  ``praj.obs.cost``.
- **E1/E2 (per-tenant dedupe, reprocess-under-schema-vN)** is the
  composite unique constraint ``(tenant_id, file_hash, schema_version)``
  on ``Document``.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    text as _sa_text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Tenant(Base):
    __tablename__ = "tenants"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    kms_key_arn: Mapped[str | None] = mapped_column(String(255))
    allowed_inference_profiles: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)


class Document(Base):
    __tablename__ = "documents"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tenants.id"), nullable=False, index=True
    )
    file_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    source_uri: Mapped[str] = mapped_column(String(1024), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    kind: Mapped[str | None] = mapped_column(String(64))  # set after classification
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="received"
    )  # received, parsed, extracted, verified, review, failed, done
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow
    )

    __table_args__ = (
        # E1/E2: per-tenant dedupe scoped by schema version so a reprocess
        # under a new schema is a distinct row.
        UniqueConstraint(
            "tenant_id", "file_hash", "schema_version", name="uq_tenant_file_schema"
        ),
        Index("ix_documents_status", "tenant_id", "status"),
    )


class RawLayer(Base):
    """Lossless parser output — blocks with ids, page, bbox.

    X12 — unique on ``(document_id, parser)`` so a parse-stage retry
    overwrites the same row instead of layering duplicates.
    """

    __tablename__ = "raw_layers"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("documents.id"), nullable=False, index=True
    )
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    parser: Mapped[str] = mapped_column(String(32), nullable=False)
    # blocks: list[{id, page, bbox:[x0,y0,x1,y1], text, kind}]
    blocks: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    __table_args__ = (
        UniqueConstraint("document_id", "parser", name="uq_raw_doc_parser"),
    )


class Extraction(Base):
    """One extraction attempt. Successful attempts become the record.

    X12 — partial unique index on ``(document_id, attempt_no) WHERE
    accepted=true`` keeps retries idempotent: only one accepted row per
    (document, attempt) ever lands.
    """

    __tablename__ = "extractions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("documents.id"), nullable=False, index=True
    )
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    model_id: Mapped[str] = mapped_column(String(128), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    # record: {<field>: {value, block_ids:[..], join:<rule>, page, bbox}}
    record: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    accepted: Mapped[bool] = mapped_column(default=False)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    __table_args__ = (
        Index(
            "uq_extractions_doc_attempt_accepted",
            "document_id",
            "attempt_no",
            unique=True,
            sqlite_where=_sa_text("accepted = 1"),
            postgresql_where=_sa_text("accepted = true"),
        ),
    )


class Correction(Base):
    """Append-only reviewer correction log (Ch.6)."""

    __tablename__ = "corrections"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("documents.id"), nullable=False, index=True
    )
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    field_name: Mapped[str] = mapped_column(String(128), nullable=False)
    before_value: Mapped[str | None] = mapped_column(Text)
    after_value: Mapped[str | None] = mapped_column(Text)
    reviewer_id: Mapped[str] = mapped_column(String(64), nullable=False)
    reviewer_role: Mapped[str] = mapped_column(String(32), nullable=False)
    layout_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    # F3: corrections from uncalibrated reviewers are logged but excluded.
    uncalibrated: Mapped[bool] = mapped_column(default=False)
    # X12 — optional back-link to the review task this correction resolved,
    # so a retrying resolve request upserts onto the same row.
    review_task_id: Mapped[str | None] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    __table_args__ = (
        Index(
            "uq_corrections_review_task",
            "review_task_id",
            unique=True,
            sqlite_where=_sa_text("review_task_id IS NOT NULL"),
            postgresql_where=_sa_text("review_task_id IS NOT NULL"),
        ),
    )


class LabeledFile(Base):
    """Golden-set entry. C2 — split is mandatory and hash-derived.

    X12 — optional back-link to the processed ``Document``; when present,
    the partial unique index ``(document_id, kind)`` keeps a resolving
    reviewer's label upsert idempotent. The existing
    ``(tenant_id, file_hash)`` unique constraint is the primary key for
    imported-direct rows.
    """

    __tablename__ = "labeled_files"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    file_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    split: Mapped[str] = mapped_column(String(16), nullable=False)
    # record: gold-label JSON (same shape as Extraction.record minus evidence)
    record: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    labeler_a: Mapped[str] = mapped_column(String(64), nullable=False)
    labeler_b: Mapped[str | None] = mapped_column(String(64))
    kappa: Mapped[float | None] = mapped_column()
    document_id: Mapped[str | None] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    __table_args__ = (
        CheckConstraint(
            "split IN ('train','test','retired')", name="ck_labeled_files_split"
        ),
        UniqueConstraint("tenant_id", "file_hash", name="uq_labeled_tenant_file"),
        Index(
            "uq_labeled_doc_kind",
            "document_id",
            "kind",
            unique=True,
            sqlite_where=_sa_text("document_id IS NOT NULL"),
            postgresql_where=_sa_text("document_id IS NOT NULL"),
        ),
    )


class CompiledPrompt(Base):
    """DSPy output — versioned, tied to a model id so G2 can invalidate."""

    __tablename__ = "compiled_prompts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(64), nullable=False)
    model_id: Mapped[str] = mapped_column(String(128), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="candidate"
    )  # candidate | shadow | promoted | invalidated_by_model_upgrade | retired
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "kind", "model_id", "version", name="uq_compiled_prompt"
        ),
    )


class GlobalRuleAudit(Base):
    """H2 — append-only cross-tenant promotion audit."""

    __tablename__ = "global_rule_audit"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rule_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False)
    scope: Mapped[str] = mapped_column(Text, nullable=False)  # "global-all-tenants" | JSON list
    platform_admin: Mapped[str] = mapped_column(String(64), nullable=False)
    legal_reviewer: Mapped[str] = mapped_column(String(64), nullable=False)
    legal_review_doc_uri: Mapped[str] = mapped_column(String(1024), nullable=False)
    shadow_run_report_uri: Mapped[str] = mapped_column(String(1024), nullable=False)
    promoted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )
    retracted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ReviewTask(Base):
    """F1/F2 — one task per field that needs human review.

    C7 (SFN idempotency): partial unique index on
    ``(document_id, field_name) WHERE status != 'expired'`` keeps re-enqueues
    idempotent — a retrying stage adding the same (doc, field) task
    collapses onto the existing non-expired row.
    """

    __tablename__ = "review_tasks"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("documents.id"), nullable=False, index=True
    )
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    field_name: Mapped[str] = mapped_column(String(128), nullable=False)
    tier: Mapped[str] = mapped_column(String(16), nullable=False)  # strict | relaxed
    candidate_value: Mapped[str | None] = mapped_column(Text)
    evidence_crop_uri: Mapped[str | None] = mapped_column(String(1024))
    # X1 — SFN task tokens are 1000+ chars opaque base64; widen to Text.
    callback_token: Mapped[str] = mapped_column(Text, nullable=False)
    callback_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending"
    )  # pending | claimed | confirmed | corrected | escalated | expired
    assignee: Mapped[str | None] = mapped_column(String(64))
    # H — reviewer callback resiliency. When send_task_success/failure to
    # SFN fails (AccessDenied, network, task already gone), we record the
    # error here and keep the correction durable; the reviewer HTTP
    # endpoint still returns 200. Operator sweep retries later.
    callback_last_error: Mapped[str | None] = mapped_column(Text)
    callback_retries: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # FP-C4 — cumulative sweeps since row creation, separate from
    # callback_retries so the sweeper's operator-attention cap survives a
    # successful send_task_success that resets callback_retries=0.
    sweep_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    __table_args__ = (
        CheckConstraint("tier IN ('strict','relaxed')", name="ck_review_tier"),
        # C7 — partial unique index; SQLite + Postgres both honour it.
        Index(
            "uq_review_tasks_doc_field_active",
            "document_id",
            "field_name",
            unique=True,
            sqlite_where=_sa_text("status != 'expired'"),
            postgresql_where=_sa_text("status != 'expired'"),
        ),
    )


class CostPerDoc(Base):
    """I1 — per-document, per-stage spend summary.

    C6 (SFN idempotency): unique on ``(document_id, stage, attempt_no)`` so a
    retrying stage with the same attempt_no collapses onto the same row
    instead of double-charging.
    """

    __tablename__ = "cost_per_doc"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("documents.id"), nullable=False, index=True
    )
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    cost_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow)

    __table_args__ = (
        UniqueConstraint(
            "document_id", "stage", "attempt_no", name="uq_cost_doc_stage_attempt"
        ),
    )
