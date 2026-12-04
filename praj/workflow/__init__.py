"""Local in-process workflow runner.

The Step Functions ASL (``infra/stepfunctions/document-pipeline.asl.json``)
was implemented in the 8-phase SFN wire-up (Project Book Ch.9,
2026-11-26) — the per-stage Lambda handlers live under
``praj/workflow/stages/``. ``run_pipeline`` below is the local in-process
runner used by dev + tests; it drives the same sequence from Python so
the pipeline is runnable without AWS.
"""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ..config import get_settings
from ..data.models import Document, Extraction, RawLayer, ReviewTask
from ..data.repositories import (
    CostRepo,
    DocumentRepo,
    ExtractionRepo,
    RawLayerRepo,
    ReviewTaskRepo,
)
from ..engines.extraction import Extractor
from ..engines.parsing import Block, OcrProvider
from ..engines.recovery import RecoveryContext, run_ladder
from ..engines.schema_mapping import finalize, to_record
from ..engines.verifier import CheckResult, verify
from ..errors import SpendCapExceeded
from ..observability import CostLedger, get_tracer
from ..schemas import KindSchema, get_registry
from ..security import mask_blocks


@dataclass
class PipelineOutput:
    document_id: str
    status: str  # "done" | "review"
    checks: list[CheckResult]
    values: dict[str, str | float]


def run_pipeline(
    session,
    *,
    tenant_id: str,
    kind: str,
    raw_bytes: bytes,
    mime_type: str,
    source_uri: str,
    primary_parser: OcrProvider,
    extractor: Extractor,
    alt_parser: OcrProvider | None = None,
    dual_parser: OcrProvider | None = None,
    vision_extractor: Extractor | None = None,
    schema: KindSchema | None = None,
) -> PipelineOutput:
    """Arrival → parse → extract → verify → recover → persist.

    Classification is skipped — the caller passes ``kind``. In prod the
    classifier populates ``kind`` in Step 2.
    """
    settings = get_settings()
    tracer = get_tracer("praj.workflow")
    registry = get_registry()
    schema = schema or registry.resolve(tenant_id, kind)

    file_hash = hashlib.sha256(raw_bytes).hexdigest()
    doc_id = uuid.uuid4().hex

    with tracer.start_as_current_span("pipeline"):
        # --- Step 1: arrival + dedupe check -----------------------------
        doc_repo = DocumentRepo(session)
        existing = doc_repo.find_by_hash(file_hash, schema.version)
        if existing is not None:
            return PipelineOutput(
                document_id=existing.id,
                status=existing.status,
                checks=[],
                values={},
            )
        doc = Document(
            id=doc_id,
            tenant_id=tenant_id,
            file_hash=file_hash,
            source_uri=source_uri,
            mime_type=mime_type,
            kind=kind,
            schema_version=schema.version,
            status="received",
        )
        doc_repo.add(doc)

        ledger = CostLedger(document_id=doc_id, tenant_id=tenant_id)

        # --- Step 3: parse ---------------------------------------------
        blocks: list[Block] = primary_parser.parse(raw_bytes, mime_type=mime_type)
        # H1 — PII masking default-on when the kind is on the default-on list.
        # schema.pii_structural is now a mask-additional-fields flag (not a
        # toggle): the kind list drives the base mask decision.
        if kind in settings.pii_default_on_kinds:
            blocks = mask_blocks(blocks)
        RawLayerRepo(session).add(
            RawLayer(
                document_id=doc_id,
                tenant_id=tenant_id,
                parser=primary_parser.name,
                blocks=blocks,
            )
        )
        doc.status = "parsed"

        # --- Step 4 + 5: extract + verify -------------------------------
        # D2 pre-flight: conservative upper bound before paying.
        if ledger.would_exceed(
            settings.max_extract_call_cost_cents, settings.per_doc_spend_cap_cents
        ):
            raise SpendCapExceeded(
                f"document {doc_id}: pre-flight estimate "
                f"{settings.max_extract_call_cost_cents}c would exceed cap "
                f"{settings.per_doc_spend_cap_cents}c"
            )
        first = extractor.extract(blocks, kind=kind)
        # DeployH-44: canonical names + additional fields + normalization,
        # against the same schema the verifier and ladder use.
        first = finalize(first, schema, blocks)
        ledger.add(
            "extract",
            cost_cents=first.cost_cents,
            input_tokens=first.input_tokens,
            output_tokens=first.output_tokens,
        )
        checks = verify(first, blocks, schema)

        # Record every extraction attempt.
        ExtractionRepo(session).add(
            Extraction(
                document_id=doc_id,
                tenant_id=tenant_id,
                model_id=settings.bedrock_model_id,
                prompt_version=f"{kind}:v{schema.version}",
                record=to_record(
                    first.pointers, first.values,
                    normalized=first.normalized,
                    field_classes=first.field_classes,
                    mapping=first.mapping,
                ),
                accepted=False,
            )
        )

        from ..engines.recovery import _passes  # local import to avoid cycle

        if _passes(checks, schema):
            doc.status = "done"
            ledger.flush(CostRepo(session))
            return PipelineOutput(
                document_id=doc_id,
                status="done",
                checks=checks,
                values=dict(first.values),
            )

        # --- Step 6: recovery ------------------------------------------
        ctx = RecoveryContext(
            tenant_id=tenant_id,
            document_id=doc_id,
            schema=schema,
            blocks=blocks,
            extractor=extractor,
            ledger=ledger,
            spend_cap_cents=settings.per_doc_spend_cap_cents,
            alt_parser=alt_parser,
            dual_parser=dual_parser,
            vision_extractor=vision_extractor,
            raw_bytes=raw_bytes,
            mime_type=mime_type,
        )
        outcome = run_ladder(ctx, first, checks)

        if outcome.passed:
            doc.status = "done"
            ledger.flush(CostRepo(session))
            return PipelineOutput(
                document_id=doc_id,
                status="done",
                checks=outcome.checks,
                values=dict(outcome.result.values),
            )

        # --- Step 7: human review enqueue ------------------------------
        if outcome.needs_human:
            doc.status = "review"
            rt_repo = ReviewTaskRepo(session)
            now = datetime.now(UTC)
            for c in outcome.checks:
                if c.passed:
                    continue
                spec = schema.fields.get(c.field_name)
                if spec is None:
                    continue
                rt_repo.add(
                    ReviewTask(
                        id=uuid.uuid4().hex,
                        document_id=doc_id,
                        tenant_id=tenant_id,
                        field_name=c.field_name,
                        tier=spec.tier,
                        candidate_value=str(
                            outcome.result.values.get(c.field_name, "") or ""
                        ),
                        evidence_crop_uri=None,
                        callback_token=uuid.uuid4().hex,
                        callback_expires_at=now + timedelta(hours=48),
                        status="pending",
                    )
                )

        ledger.flush(CostRepo(session))
        return PipelineOutput(
            document_id=doc_id,
            status=doc.status,
            checks=outcome.checks,
            values=dict(outcome.result.values),
        )
