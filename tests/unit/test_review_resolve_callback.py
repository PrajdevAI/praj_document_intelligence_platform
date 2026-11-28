"""Reviewer resolve endpoint — SFN callback completion.

Covers:
- happy path with SFN token triggers send_task_success with doc+field+value;
- uuid-fallback path (non-SFN token) does NOT invoke SFN;
- tenant mismatch returns 404 (never confirms the task's existence);
- expired task (status=expired or callback_expires_at past) returns 410;
- new body shape ``{accepted: true, value, reviewer_id}`` works alongside
  legacy ``{action: "confirm"}``.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from praj.access import create_app, issue_token, is_sfn_token
from praj.data import db as db_module
from praj.data.models import Base, Document, ReviewTask, Tenant
from praj.data.tenancy import set_current_tenant


# ---------- is_sfn_token heuristic --------------------------------------

def test_is_sfn_token_detects_long_opaque():
    # Real SFN task tokens are >=64-char opaque base64; the earlier
    # ``arn:...`` branch was dead (SFN tokens never carry an ARN prefix).
    assert is_sfn_token("A" * 64)
    assert is_sfn_token("A" * 1000)  # typical length is ~1000 chars
    assert is_sfn_token(None) is False
    assert is_sfn_token("") is False
    assert is_sfn_token(uuid.uuid4().hex) is False  # 32-char hex uuid
    assert is_sfn_token("A" * 63) is False


# ---------- Full endpoint fixture ---------------------------------------

@pytest.fixture()
def api_client(monkeypatch):
    # StaticPool + check_same_thread=False keeps a single shared in-memory
    # DB across threads (TestClient runs handlers on a worker thread).
    engine = create_engine(
        "sqlite:///:memory:", future=True,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    # Redirect session_scope to this in-memory engine.
    import contextlib

    @contextlib.contextmanager
    def _scope():
        s = Session()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    monkeypatch.setattr(db_module, "session_scope", _scope)
    # Also patch inside praj.access since it imports by name.
    from praj import access as access_mod
    monkeypatch.setattr(access_mod, "session_scope", _scope)

    # Seed tenant.
    with Session() as s:
        s.add(Tenant(id="t1", name="Acme"))
        s.add(Tenant(id="t2", name="Other"))
        s.commit()

    app = create_app()
    sfn_calls: list = []
    app.state.sfn_sender = lambda token, output: sfn_calls.append((token, output))
    app.state._sfn_calls = sfn_calls

    with TestClient(app) as client:
        yield client, Session
    set_current_tenant(None)
    engine.dispose()


def _seed_doc_and_task(Session, *, tenant_id: str, callback_token: str,
                       tier: str = "relaxed",
                       expires_in: timedelta = timedelta(hours=1),
                       status: str = "pending") -> str:
    task_id = uuid.uuid4().hex
    with Session() as s:
        set_current_tenant(tenant_id)
        s.add(Document(
            id=f"d-{task_id[:6]}", tenant_id=tenant_id,
            file_hash="h", source_uri="s", mime_type="application/pdf",
            schema_version=1, status="review",
        ))
        s.flush()
        s.add(ReviewTask(
            id=task_id, document_id=f"d-{task_id[:6]}", tenant_id=tenant_id,
            field_name="invoice_number", tier=tier,
            candidate_value="INV-1", evidence_crop_uri=None,
            callback_token=callback_token,
            callback_expires_at=datetime.now(timezone.utc) + expires_in,
            status=status,
        ))
        s.commit()
    set_current_tenant(None)
    return task_id


def test_resolve_with_sfn_token_invokes_send_task_success(api_client):
    client, Session = api_client
    task_id = _seed_doc_and_task(Session, tenant_id="t1", callback_token="A" * 80)
    token = issue_token("t1", "u-senior", role="senior")
    r = client.post(
        f"/review/{task_id}/resolve",
        headers={"Authorization": f"Bearer {token}"},
        json={"accepted": True, "value": "INV-42", "reviewer_id": "u-senior",
              "reviewer_notes": "verified via source doc"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "confirmed"
    calls = client.app.state._sfn_calls
    assert len(calls) == 1
    tok, output = calls[0]
    assert tok == "A" * 80
    assert output["review"]["document_id"].startswith("d-")
    assert output["review"]["field_name"] == "invoice_number"
    assert output["review"]["value"] == "INV-42"
    assert output["review"]["reviewer_id"] == "u-senior"
    assert output["review"]["reviewer_notes"] == "verified via source doc"


def test_resolve_with_uuid_token_does_not_invoke_sfn(api_client):
    client, Session = api_client
    task_id = _seed_doc_and_task(Session, tenant_id="t1",
                                 callback_token=uuid.uuid4().hex)
    token = issue_token("t1", "u-senior", role="senior")
    r = client.post(
        f"/review/{task_id}/resolve",
        headers={"Authorization": f"Bearer {token}"},
        json={"action": "confirm"},
    )
    assert r.status_code == 200
    assert client.app.state._sfn_calls == []


def test_resolve_cross_tenant_returns_404(api_client):
    client, Session = api_client
    # Task belongs to t2.
    task_id = _seed_doc_and_task(Session, tenant_id="t2",
                                 callback_token="A" * 80)
    # Caller is t1.
    token = issue_token("t1", "u-senior", role="senior")
    r = client.post(
        f"/review/{task_id}/resolve",
        headers={"Authorization": f"Bearer {token}"},
        json={"accepted": True},
    )
    assert r.status_code == 404
    assert client.app.state._sfn_calls == []


def test_resolve_expired_task_returns_410(api_client):
    client, Session = api_client
    task_id = _seed_doc_and_task(
        Session, tenant_id="t1", callback_token="A" * 80,
        expires_in=timedelta(hours=-1),
    )
    token = issue_token("t1", "u-senior", role="senior")
    r = client.post(
        f"/review/{task_id}/resolve",
        headers={"Authorization": f"Bearer {token}"},
        json={"accepted": True},
    )
    assert r.status_code == 410
    assert client.app.state._sfn_calls == []


def test_resolve_reject_invokes_send_task_failure(api_client):
    """X11 — explicit reject fires send_task_failure(error='Praj.ReviewRejected')
    so the ASL's EnqueueReview Catch can route to a terminal failed state."""
    client, Session = api_client
    task_id = _seed_doc_and_task(Session, tenant_id="t1",
                                 callback_token="A" * 80)
    token = issue_token("t1", "u-senior", role="senior")

    failures: list = []
    client.app.state.sfn_failure_sender = lambda tok, *, error, cause: failures.append(
        (tok, error, cause)
    )

    r = client.post(
        f"/review/{task_id}/resolve",
        headers={"Authorization": f"Bearer {token}"},
        json={"action": "reject", "reviewer_notes": "cited block does not match"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "escalated"
    # No success callback.
    assert client.app.state._sfn_calls == []
    # One failure callback with the stable error name.
    assert len(failures) == 1
    tok, error, cause = failures[0]
    assert tok == "A" * 80
    assert error == "Praj.ReviewRejected"
    assert "cited block does not match" in cause


def test_resolve_strict_tier_junior_forbidden(api_client):
    client, Session = api_client
    task_id = _seed_doc_and_task(Session, tenant_id="t1",
                                 callback_token="A" * 80, tier="strict")
    token = issue_token("t1", "u-junior", role="junior")
    r = client.post(
        f"/review/{task_id}/resolve",
        headers={"Authorization": f"Bearer {token}"},
        json={"accepted": True},
    )
    assert r.status_code == 403
    assert client.app.state._sfn_calls == []
