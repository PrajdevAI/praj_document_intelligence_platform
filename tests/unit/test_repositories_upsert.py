"""Phase 2 — SFN idempotency upserts (C6, C7) + alembic head on SQLite."""
from __future__ import annotations

import os
import pathlib
import tempfile
from datetime import UTC, datetime, timedelta

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from praj.data.models import CostPerDoc, Document, ReviewTask
from praj.data.repositories import CostRepo, DocumentRepo, ReviewTaskRepo


def _seed_doc(session) -> Document:
    doc = Document(
        id="d-1", tenant_id="t1", file_hash="h", source_uri="s://x",
        mime_type="application/pdf", schema_version=1, status="received",
    )
    return DocumentRepo(session).add(doc)


# ---------- C6 — CostRepo upsert ---------------------------------------


def test_cost_upsert_overwrites_same_attempt(session):
    _seed_doc(session)
    repo = CostRepo(session)
    first = repo.add(CostPerDoc(
        document_id="d-1", tenant_id="t1", stage="extract",
        attempt_no=1, cost_cents=10, input_tokens=100, output_tokens=20,
    ))
    second = repo.add(CostPerDoc(
        document_id="d-1", tenant_id="t1", stage="extract",
        attempt_no=1, cost_cents=15, input_tokens=120, output_tokens=25,
    ))
    assert first.id == second.id          # same row
    assert second.cost_cents == 15        # overwritten, not summed
    assert repo.total_cents("d-1") == 15


def test_cost_different_attempt_is_new_row(session):
    _seed_doc(session)
    repo = CostRepo(session)
    a = repo.add(CostPerDoc(
        document_id="d-1", tenant_id="t1", stage="extract",
        attempt_no=1, cost_cents=10,
    ))
    b = repo.add(CostPerDoc(
        document_id="d-1", tenant_id="t1", stage="extract",
        attempt_no=2, cost_cents=12,
    ))
    assert a.id != b.id
    assert repo.total_cents("d-1") == 22


# ---------- C7 — ReviewTaskRepo upsert ---------------------------------


def _mk_task(**over) -> ReviewTask:
    base = {
        "id": "rt-1", "document_id": "d-1", "tenant_id": "t1", "field_name": "total",
        "tier": "strict", "candidate_value": "100.00", "evidence_crop_uri": None,
        "callback_token": "tok-a", "callback_expires_at": datetime.now(UTC)
        + timedelta(hours=48), "status": "pending",
    }
    base.update(over)
    return ReviewTask(**base)


def test_review_task_upsert_merges_non_expired(session):
    _seed_doc(session)
    repo = ReviewTaskRepo(session)
    first = repo.add(_mk_task())
    second = repo.add(_mk_task(id="rt-2", candidate_value="200.00", tier="relaxed"))
    assert first.id == second.id          # same row — ID preserved from first
    assert second.candidate_value == "200.00"
    assert second.tier == "relaxed"
    assert len(repo.pending()) == 1


def test_review_task_expired_does_not_block_new(session):
    _seed_doc(session)
    repo = ReviewTaskRepo(session)
    expired = repo.add(_mk_task(status="expired"))
    # A new live task on the same (doc, field) must land on a fresh row.
    new_live = repo.add(_mk_task(id="rt-live"))
    assert expired.id != new_live.id
    assert new_live.status == "pending"


# ---------- alembic upgrade head on SQLite -----------------------------


def test_alembic_upgrade_head_sqlite(monkeypatch):
    """Exit gate: alembic upgrade head succeeds on a fresh SQLite file."""
    with tempfile.TemporaryDirectory() as td:
        db_path = os.path.join(td, "alembic.sqlite")
        monkeypatch.setenv("PRAJ_DB_URL", f"sqlite:///{db_path}")
        from praj import config as _cfg
        _cfg.get_settings.cache_clear()

        repo_root = pathlib.Path(__file__).resolve().parents[2]
        ini = str(repo_root / "alembic.ini")
        scripts_dir = str(repo_root / "praj" / "data" / "migrations")

        cfg = Config(ini)
        cfg.set_main_option("script_location", scripts_dir)
        command.upgrade(cfg, "head")

        script = ScriptDirectory.from_config(cfg)
        # DeployH-32 (2026-12-02): head advanced by
        # 0007_review_tasks_callback_token_text.
        assert script.get_current_head() == "0007_review_tasks_callback_token_text"

        # Both constraints visible when queried.
        from sqlalchemy import create_engine, inspect
        eng = create_engine(f"sqlite:///{db_path}", future=True)
        insp = inspect(eng)
        ucs = {uc["name"] for uc in insp.get_unique_constraints("cost_per_doc")}
        assert "uq_cost_doc_stage_attempt" in ucs
        idxs = {ix["name"] for ix in insp.get_indexes("review_tasks")}
        assert "uq_review_tasks_doc_field_active" in idxs
        eng.dispose()
        _cfg.get_settings.cache_clear()
