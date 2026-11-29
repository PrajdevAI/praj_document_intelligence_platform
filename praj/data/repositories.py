"""Thin repository layer. Every method takes an SQLAlchemy ``Session``
and consults ``current_tenant()`` to filter rows — this is the dev/test
backstop for Postgres RLS.
"""
from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    Correction,
    CostPerDoc,
    Document,
    Extraction,
    LabeledFile,
    RawLayer,
    ReviewTask,
    Tenant,
)
from .tenancy import current_tenant, ensure_tenant_match


class DocumentRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def add(self, doc: Document) -> Document:
        ensure_tenant_match(doc.tenant_id)
        self.s.add(doc)
        self.s.flush()
        return doc

    def get(self, doc_id: str) -> Document | None:
        row = self.s.get(Document, doc_id)
        if row is None:
            return None
        ensure_tenant_match(row.tenant_id)
        return row

    def list_by_status(self, status: str) -> Sequence[Document]:
        tid = current_tenant()
        stmt = select(Document).where(Document.tenant_id == tid, Document.status == status)
        return self.s.execute(stmt).scalars().all()

    def find_by_hash(self, file_hash: str, schema_version: int) -> Document | None:
        """E1/E2 lookup used for idempotency."""
        tid = current_tenant()
        stmt = select(Document).where(
            Document.tenant_id == tid,
            Document.file_hash == file_hash,
            Document.schema_version == schema_version,
        )
        return self.s.execute(stmt).scalar_one_or_none()


class RawLayerRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def add(self, row: RawLayer) -> RawLayer:
        """X12 — upsert by ``(document_id, parser)`` so a retrying parse
        stage overwrites rather than violating the unique constraint."""
        ensure_tenant_match(row.tenant_id)
        tid = current_tenant()
        existing = self.s.execute(
            select(RawLayer).where(
                RawLayer.tenant_id == tid,
                RawLayer.document_id == row.document_id,
                RawLayer.parser == row.parser,
            )
        ).scalar_one_or_none()
        if existing is None:
            self.s.add(row)
            self.s.flush()
            return row
        existing.blocks = row.blocks
        self.s.flush()
        return existing

    def latest(self, document_id: str) -> RawLayer | None:
        tid = current_tenant()
        stmt = (
            select(RawLayer)
            .where(RawLayer.tenant_id == tid, RawLayer.document_id == document_id)
            .order_by(RawLayer.id.desc())
            .limit(1)
        )
        return self.s.execute(stmt).scalar_one_or_none()


class ExtractionRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def add(self, row: Extraction) -> Extraction:
        """X12 — when the incoming row is accepted, upsert by
        ``(document_id, attempt_no)`` so a retrying persist stage with the
        same attempt collapses onto the same accepted row. Rejected rows
        (ladder attempts) stay as separate rows."""
        ensure_tenant_match(row.tenant_id)
        if not row.accepted:
            self.s.add(row)
            self.s.flush()
            return row
        tid = current_tenant()
        existing = self.s.execute(
            select(Extraction).where(
                Extraction.tenant_id == tid,
                Extraction.document_id == row.document_id,
                Extraction.attempt_no == row.attempt_no,
                Extraction.accepted.is_(True),
            )
        ).scalar_one_or_none()
        if existing is None:
            self.s.add(row)
            self.s.flush()
            return row
        existing.record = row.record
        existing.model_id = row.model_id
        existing.prompt_version = row.prompt_version
        self.s.flush()
        return existing


class CorrectionRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def add(self, row: Correction) -> Correction:
        """X12 — upsert by ``review_task_id`` when present; absent falls
        back to the append-only path."""
        ensure_tenant_match(row.tenant_id)
        if row.review_task_id:
            tid = current_tenant()
            existing = self.s.execute(
                select(Correction).where(
                    Correction.tenant_id == tid,
                    Correction.review_task_id == row.review_task_id,
                )
            ).scalar_one_or_none()
            if existing is not None:
                existing.after_value = row.after_value
                existing.before_value = row.before_value
                existing.reviewer_id = row.reviewer_id
                existing.reviewer_role = row.reviewer_role
                existing.uncalibrated = row.uncalibrated
                self.s.flush()
                return existing
        self.s.add(row)
        self.s.flush()
        return row

    def eligible_for_promotion(self) -> Sequence[Correction]:
        """F3 — exclude ``uncalibrated``."""
        tid = current_tenant()
        stmt = select(Correction).where(
            Correction.tenant_id == tid, Correction.uncalibrated.is_(False)
        )
        return self.s.execute(stmt).scalars().all()


class LabeledFileRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def add(self, row: LabeledFile) -> LabeledFile:
        """X12 — when a ``document_id`` is set, upsert by
        ``(document_id, kind)`` so a reviewer-driven label re-submit does
        not violate the partial unique index. The traditional
        ``(tenant_id, file_hash)`` constraint is unchanged."""
        ensure_tenant_match(row.tenant_id)
        if row.document_id:
            tid = current_tenant()
            existing = self.s.execute(
                select(LabeledFile).where(
                    LabeledFile.tenant_id == tid,
                    LabeledFile.document_id == row.document_id,
                    LabeledFile.kind == row.kind,
                )
            ).scalar_one_or_none()
            if existing is not None:
                existing.record = row.record
                existing.split = row.split
                existing.labeler_a = row.labeler_a
                existing.labeler_b = row.labeler_b
                existing.kappa = row.kappa
                self.s.flush()
                return existing
        self.s.add(row)
        self.s.flush()
        return row

    def train(self) -> Sequence[LabeledFile]:
        """C2 — DSPy-visible slice only."""
        tid = current_tenant()
        stmt = select(LabeledFile).where(
            LabeledFile.tenant_id == tid, LabeledFile.split == "train"
        )
        return self.s.execute(stmt).scalars().all()

    def test(self) -> Sequence[LabeledFile]:
        tid = current_tenant()
        stmt = select(LabeledFile).where(
            LabeledFile.tenant_id == tid, LabeledFile.split == "test"
        )
        return self.s.execute(stmt).scalars().all()


class ReviewTaskRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def add(self, row: ReviewTask) -> ReviewTask:
        """C7 — upsert by ``(document_id, field_name)`` scoped to
        non-expired rows. A retrying SFN stage re-enqueuing the same
        (doc, field) merges onto the existing live task instead of
        violating the partial unique index.
        """
        ensure_tenant_match(row.tenant_id)
        tid = current_tenant()
        existing = self.s.execute(
            select(ReviewTask).where(
                ReviewTask.tenant_id == tid,
                ReviewTask.document_id == row.document_id,
                ReviewTask.field_name == row.field_name,
                ReviewTask.status != "expired",
            )
        ).scalar_one_or_none()
        if existing is None:
            self.s.add(row)
            self.s.flush()
            return row
        # Merge mutable fields; keep the existing id + created_at + token.
        existing.tier = row.tier
        existing.candidate_value = row.candidate_value
        existing.evidence_crop_uri = row.evidence_crop_uri
        existing.callback_expires_at = row.callback_expires_at
        existing.status = row.status
        existing.assignee = row.assignee
        self.s.flush()
        return existing

    def pending(self) -> Sequence[ReviewTask]:
        tid = current_tenant()
        stmt = select(ReviewTask).where(
            ReviewTask.tenant_id == tid, ReviewTask.status == "pending"
        )
        return self.s.execute(stmt).scalars().all()


class CostRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def add(self, row: CostPerDoc) -> CostPerDoc:
        """C6 — upsert by ``(document_id, stage, attempt_no)`` so a retrying
        stage with the same attempt_no overwrites instead of double-charging.
        """
        ensure_tenant_match(row.tenant_id)
        tid = current_tenant()
        existing = self.s.execute(
            select(CostPerDoc).where(
                CostPerDoc.tenant_id == tid,
                CostPerDoc.document_id == row.document_id,
                CostPerDoc.stage == row.stage,
                CostPerDoc.attempt_no == row.attempt_no,
            )
        ).scalar_one_or_none()
        if existing is None:
            self.s.add(row)
            self.s.flush()
            return row
        existing.cost_cents = row.cost_cents
        existing.input_tokens = row.input_tokens
        existing.output_tokens = row.output_tokens
        self.s.flush()
        return existing

    def total_cents(self, document_id: str) -> int:
        tid = current_tenant()
        stmt = select(CostPerDoc).where(
            CostPerDoc.tenant_id == tid, CostPerDoc.document_id == document_id
        )
        return sum(r.cost_cents for r in self.s.execute(stmt).scalars().all())


class TenantRepo:
    def __init__(self, s: Session) -> None:
        self.s = s

    def upsert(self, row: Tenant) -> Tenant:
        existing = self.s.get(Tenant, row.id)
        if existing is None:
            self.s.add(row)
        else:
            existing.name = row.name
            existing.kms_key_arn = row.kms_key_arn
            existing.allowed_inference_profiles = row.allowed_inference_profiles
        self.s.flush()
        return row
