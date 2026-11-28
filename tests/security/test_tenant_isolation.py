"""Tenant isolation — repo + dispatcher cross-tenant verification.

Dev mode (SQLite) has no RLS. The guarantee comes from the repository
layer: every repo method either filters by ``current_tenant()`` or calls
``ensure_tenant_match`` before returning/mutating. This test instantiates
each repo twice (once per tenant), writes rows for both, and asserts no
repo call returns the wrong tenant's row.

It also asserts that ``stage_dispatcher.dispatch`` sets the tenancy
ContextVar during the stage handler and resets it on both success and
exception paths.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from praj.data.models import (
    Base,
    Correction,
    CostPerDoc,
    Document,
    Extraction,
    LabeledFile,
    RawLayer,
    ReviewTask,
    Tenant,
)
from praj.data.repositories import (
    CorrectionRepo,
    CostRepo,
    DocumentRepo,
    ExtractionRepo,
    LabeledFileRepo,
    RawLayerRepo,
    ReviewTaskRepo,
    TenantRepo,
)
from praj.data.tenancy import (
    _current_tenant,
    set_current_tenant,
)
from praj.errors import TenancyError
from praj.workflow.stage_dispatcher import (
    dispatch,
    register_stage,
    _reset_registry_for_tests,
)


@pytest.fixture()
def two_tenant_db():
    engine = create_engine("sqlite:///:memory:", future=True,
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    s = Session()
    s.add_all([Tenant(id="t1", name="Acme"), Tenant(id="t2", name="Globex")])
    s.commit()
    yield s
    s.close()
    engine.dispose()
    set_current_tenant(None)


def _seed_document(s, tenant_id: str, doc_id: str) -> None:
    set_current_tenant(tenant_id)
    DocumentRepo(s).add(Document(
        id=doc_id, tenant_id=tenant_id, file_hash=f"h-{doc_id}",
        source_uri=f"s://{doc_id}", mime_type="application/pdf",
        schema_version=1, status="received",
    ))
    s.commit()


# ---------- Per-repo tenant filter + ensure_tenant_match ---------------

def test_document_repo_scopes_by_tenant(two_tenant_db):
    s = two_tenant_db
    _seed_document(s, "t1", "d1")
    _seed_document(s, "t2", "d2")

    set_current_tenant("t1")
    assert DocumentRepo(s).get("d1").id == "d1"
    with pytest.raises(TenancyError):
        DocumentRepo(s).get("d2")  # cross-tenant get -> raises
    assert DocumentRepo(s).find_by_hash("h-d1", 1) is not None
    assert DocumentRepo(s).find_by_hash("h-d2", 1) is None
    assert [d.id for d in DocumentRepo(s).list_by_status("received")] == ["d1"]

    # Cross-tenant add rejected.
    with pytest.raises(TenancyError):
        DocumentRepo(s).add(Document(
            id="dX", tenant_id="t2", file_hash="hX", source_uri="sX",
            mime_type="application/pdf", schema_version=1, status="received",
        ))


def test_raw_layer_repo_scopes_by_tenant(two_tenant_db):
    s = two_tenant_db
    _seed_document(s, "t1", "d1")
    _seed_document(s, "t2", "d2")

    set_current_tenant("t1")
    RawLayerRepo(s).add(RawLayer(document_id="d1", tenant_id="t1", parser="p", blocks=[]))
    set_current_tenant("t2")
    RawLayerRepo(s).add(RawLayer(document_id="d2", tenant_id="t2", parser="p", blocks=[]))

    set_current_tenant("t1")
    assert RawLayerRepo(s).latest("d1") is not None
    assert RawLayerRepo(s).latest("d2") is None  # other tenant's doc


def test_extraction_repo_scopes_by_tenant(two_tenant_db):
    s = two_tenant_db
    _seed_document(s, "t1", "d1")
    set_current_tenant("t2")
    with pytest.raises(TenancyError):
        ExtractionRepo(s).add(Extraction(
            document_id="d1", tenant_id="t1", model_id="m", prompt_version="v",
            record={}, accepted=True,
        ))


def test_correction_repo_scopes_by_tenant(two_tenant_db):
    s = two_tenant_db
    _seed_document(s, "t1", "d1")
    _seed_document(s, "t2", "d2")

    set_current_tenant("t1")
    CorrectionRepo(s).add(Correction(
        document_id="d1", tenant_id="t1", field_name="f",
        before_value="a", after_value="b",
        reviewer_id="r", reviewer_role="senior",
        layout_fingerprint="x",
    ))
    set_current_tenant("t2")
    CorrectionRepo(s).add(Correction(
        document_id="d2", tenant_id="t2", field_name="f",
        before_value="c", after_value="d",
        reviewer_id="r", reviewer_role="senior",
        layout_fingerprint="x",
    ))

    set_current_tenant("t1")
    rows = list(CorrectionRepo(s).eligible_for_promotion())
    assert len(rows) == 1 and rows[0].tenant_id == "t1"


def test_review_task_repo_scopes_by_tenant(two_tenant_db):
    s = two_tenant_db
    _seed_document(s, "t1", "d1")
    _seed_document(s, "t2", "d2")

    set_current_tenant("t1")
    ReviewTaskRepo(s).add(ReviewTask(
        id="rt1", document_id="d1", tenant_id="t1",
        field_name="f", tier="relaxed", candidate_value=None,
        evidence_crop_uri=None, callback_token="tok1",
        callback_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        status="pending",
    ))
    set_current_tenant("t2")
    ReviewTaskRepo(s).add(ReviewTask(
        id="rt2", document_id="d2", tenant_id="t2",
        field_name="f", tier="relaxed", candidate_value=None,
        evidence_crop_uri=None, callback_token="tok2",
        callback_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        status="pending",
    ))

    set_current_tenant("t1")
    pending = list(ReviewTaskRepo(s).pending())
    assert len(pending) == 1 and pending[0].tenant_id == "t1"


def test_cost_repo_scopes_by_tenant(two_tenant_db):
    s = two_tenant_db
    _seed_document(s, "t1", "d1")
    _seed_document(s, "t2", "d2")

    set_current_tenant("t1")
    CostRepo(s).add(CostPerDoc(
        document_id="d1", tenant_id="t1", stage="extract",
        attempt_no=1, cost_cents=100,
    ))
    set_current_tenant("t2")
    CostRepo(s).add(CostPerDoc(
        document_id="d2", tenant_id="t2", stage="extract",
        attempt_no=1, cost_cents=999,
    ))

    set_current_tenant("t1")
    assert CostRepo(s).total_cents("d1") == 100
    assert CostRepo(s).total_cents("d2") == 0  # cross-tenant sums to 0


def test_labeled_file_repo_scopes_by_tenant(two_tenant_db):
    s = two_tenant_db
    set_current_tenant("t1")
    LabeledFileRepo(s).add(LabeledFile(
        tenant_id="t1", file_hash="h1", kind="invoice", split="train",
        record={}, labeler_a="A",
    ))
    set_current_tenant("t2")
    LabeledFileRepo(s).add(LabeledFile(
        tenant_id="t2", file_hash="h2", kind="invoice", split="train",
        record={}, labeler_a="B",
    ))

    set_current_tenant("t1")
    rows = list(LabeledFileRepo(s).train())
    assert len(rows) == 1 and rows[0].tenant_id == "t1"


def test_tenant_repo_upsert_is_global(two_tenant_db):
    """TenantRepo itself is intentionally not tenant-filtered — only
    platform-admin can call it, and the access layer enforces that
    admin-of-own-tenant restriction. This just asserts upsert works."""
    s = two_tenant_db
    set_current_tenant("t1")
    TenantRepo(s).upsert(Tenant(id="t1", name="Acme Renamed"))
    s.commit()
    assert s.get(Tenant, "t1").name == "Acme Renamed"


# ---------- Dispatcher ContextVar lifecycle ----------------------------

def test_dispatcher_sets_and_resets_tenant_on_success():
    seen = {}

    def _h(payload, deps):
        seen["inside"] = _current_tenant.get()
        return payload

    register_stage("_iso_ok", _h)
    try:
        set_current_tenant(None)
        assert _current_tenant.get() is None
        dispatch("_iso_ok", {
            "document_id": "d", "tenant_id": "t-dispatch", "schema_version": 1,
            "kind": "invoice", "attempt_no": 1,
        })
        assert seen["inside"] == "t-dispatch"
        # Reset after return.
        assert _current_tenant.get() is None
    finally:
        _reset_registry_for_tests()


def test_dispatcher_resets_tenant_on_exception():
    def _boom(payload, deps):
        raise RuntimeError("stage blew up")

    register_stage("_iso_boom", _boom)
    try:
        set_current_tenant(None)
        with pytest.raises(RuntimeError):
            dispatch("_iso_boom", {
                "document_id": "d", "tenant_id": "t-boom", "schema_version": 1,
                "kind": "invoice", "attempt_no": 1,
            })
        # Even on exception the ContextVar is reset.
        assert _current_tenant.get() is None
    finally:
        _reset_registry_for_tests()
