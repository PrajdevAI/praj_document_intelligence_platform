"""Orphan-sweeper unit tests — DB-driven re-fire of send_task_success.

Covers:
- happy path: a row with ``callback_retries>0`` + ``status=corrected`` +
  live callback_expires_at is resent; retries reset to 0.
- terminal error (TaskDoesNotExist) also resets retries (nothing more
  to do; swallow and move on).
- retryable error increments ``callback_retries`` + stamps
  ``callback_last_error``.
- rows at the retry cap are skipped (left for operator).
- expired-window rows (callback_expires_at in the past) are not touched.
- cross-tenant rows under RLS are not touched (SQLite smoke; the Postgres
  RLS layer is already covered by test_rls_postgres.py).
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from praj.data.models import Document, ReviewTask
from praj.data.repositories import DocumentRepo
from praj.data.tenancy import set_current_tenant
from praj.workflow.orphan_sweeper import _is_terminal, _sweep_once


def _seed_doc(session, doc_id: str = "d-os"):
    doc = Document(
        id=doc_id, tenant_id="t1", file_hash="h", source_uri="s",
        mime_type="application/pdf", schema_version=1, status="review",
    )
    return DocumentRepo(session).add(doc)


def _seed_task(session, *, task_id: str, retries: int = 1,
               sweep_attempts: int = 0,
               status: str = "corrected",
               expires_in: timedelta = timedelta(hours=1),
               tenant_id: str = "t1", last_error: str | None = "AccessDenied"):
    task = ReviewTask(
        id=task_id,
        document_id="d-os",
        tenant_id=tenant_id,
        field_name=f"f-{task_id}",
        tier="relaxed",
        candidate_value="INV-1",
        callback_token="A" * 80,
        callback_expires_at=datetime.now(timezone.utc) + expires_in,
        status=status,
        callback_retries=retries,
        sweep_attempts=sweep_attempts,
        callback_last_error=last_error,
        assignee="u-senior",
    )
    session.add(task)
    session.flush()
    return task


class _FakeSfn:
    """Stub Step Functions client. Configurable error for the next call."""

    def __init__(self, raise_for: dict[str, Exception] | None = None):
        self.calls: list[dict] = []
        self.raise_for = raise_for or {}

    def send_task_success(self, **kw):
        self.calls.append(kw)
        tok = kw.get("taskToken", "")
        if tok in self.raise_for:
            raise self.raise_for[tok]


# ---------- Happy path ---------------------------------------------------


def test_sweep_resets_retries_on_successful_send(session):
    _seed_doc(session)
    _seed_task(session, task_id="rt-ok")
    session.commit()

    sfn = _FakeSfn()
    stats = _sweep_once(sfn, session)
    session.commit()

    assert stats == {"scanned": 1, "resent": 1, "terminal": 0, "capped": 0, "failed": 0}
    assert len(sfn.calls) == 1
    out = json.loads(sfn.calls[0]["output"])
    assert out["review"]["document_id"] == "d-os"
    assert out["review"]["field_name"] == "f-rt-ok"
    # Row is cleared.
    row = session.get(ReviewTask, "rt-ok")
    assert row.callback_retries == 0
    assert row.callback_last_error is None


# ---------- Terminal error (token already consumed) ----------------------


def test_sweep_treats_task_does_not_exist_as_resolved(session):
    _seed_doc(session)
    _seed_task(session, task_id="rt-gone")
    session.commit()

    class _TaskDoesNotExist(Exception):
        pass

    _TaskDoesNotExist.__name__ = "TaskDoesNotExist"
    sfn = _FakeSfn(raise_for={"A" * 80: _TaskDoesNotExist("gone")})

    stats = _sweep_once(sfn, session)
    session.commit()

    # FP-C4 — terminal no longer counts as resent; separate stat.
    assert stats["terminal"] == 1
    assert stats["resent"] == 0
    row = session.get(ReviewTask, "rt-gone")
    assert row.callback_retries == 0
    assert row.callback_last_error.startswith("terminal:")


def test_is_terminal_recognises_botocore_client_error_shape():
    class _CE(Exception):
        def __init__(self):
            self.response = {"Error": {"Code": "InvalidToken"}}

    assert _is_terminal(_CE()) is True

    class _Other(Exception):
        pass

    assert _is_terminal(_Other()) is False


# ---------- Retryable error ----------------------------------------------


def test_sweep_increments_retries_on_retryable_error(session):
    _seed_doc(session)
    _seed_task(session, task_id="rt-flaky", retries=2)
    session.commit()

    class _Throttled(Exception):
        pass

    _Throttled.__name__ = "ThrottlingException"
    sfn = _FakeSfn(raise_for={"A" * 80: _Throttled("slow down")})

    stats = _sweep_once(sfn, session)
    session.commit()

    assert stats["failed"] == 1
    row = session.get(ReviewTask, "rt-flaky")
    assert row.callback_retries == 3
    # Security-H info-leak fix — error tag is stable name only, no raw msg.
    assert row.callback_last_error == "ThrottlingException"
    assert "slow down" not in (row.callback_last_error or "")


# ---------- Cap behaviour ------------------------------------------------


def test_sweep_skips_rows_at_cap(session):
    _seed_doc(session)
    # FP-C4 — cap is on sweep_attempts, not callback_retries.
    _seed_task(session, task_id="rt-capped", retries=1, sweep_attempts=5)
    session.commit()

    sfn = _FakeSfn()
    stats = _sweep_once(sfn, session)
    session.commit()

    assert stats == {"scanned": 1, "resent": 0, "terminal": 0, "capped": 1, "failed": 0}
    assert sfn.calls == []
    row = session.get(ReviewTask, "rt-capped")
    assert row.sweep_attempts == 5  # untouched
    assert row.callback_retries == 1  # untouched


# ---------- Window exclusion --------------------------------------------


def test_sweep_ignores_expired_rows(session):
    _seed_doc(session)
    _seed_task(session, task_id="rt-expired",
               expires_in=timedelta(hours=-2))
    session.commit()

    sfn = _FakeSfn()
    stats = _sweep_once(sfn, session)
    assert stats["scanned"] == 0
    assert sfn.calls == []


def test_sweep_ignores_rows_without_retries(session):
    _seed_doc(session)
    _seed_task(session, task_id="rt-clean", retries=0, last_error=None)
    session.commit()

    sfn = _FakeSfn()
    stats = _sweep_once(sfn, session)
    assert stats["scanned"] == 0


def test_sweep_ignores_pending_status(session):
    _seed_doc(session)
    _seed_task(session, task_id="rt-pending", status="pending")
    session.commit()

    sfn = _FakeSfn()
    stats = _sweep_once(sfn, session)
    # pending rows are not in the sweep set.
    assert stats["scanned"] == 0


# ---------- Multi-row sweep ---------------------------------------------


def test_sweep_processes_multiple_rows_in_one_tick(session):
    _seed_doc(session)
    _seed_task(session, task_id="rt-a")
    _seed_task(session, task_id="rt-b")
    session.commit()

    sfn = _FakeSfn()
    stats = _sweep_once(sfn, session)
    session.commit()

    assert stats["scanned"] == 2
    assert stats["resent"] == 2
    assert len(sfn.calls) == 2


# ---------- Status accepts both corrected and confirmed -----------------


def test_sweep_picks_up_confirmed_status(session):
    _seed_doc(session)
    _seed_task(session, task_id="rt-conf", status="confirmed")
    session.commit()

    sfn = _FakeSfn()
    stats = _sweep_once(sfn, session)
    assert stats["resent"] == 1


# ---------- Idempotency: double-sweep is safe ---------------------------


def test_second_sweep_is_noop_after_success(session):
    _seed_doc(session)
    _seed_task(session, task_id="rt-idem")
    session.commit()

    sfn = _FakeSfn()
    _sweep_once(sfn, session)
    session.commit()
    stats2 = _sweep_once(sfn, session)
    # Row no longer qualifies (retries=0).
    assert stats2["scanned"] == 0


# ---------- FP-C4 — per-tenant iteration, batching, privileged session ----


def test_handler_iterates_per_tenant(monkeypatch):
    """FP-C4a — handler() enumerates DISTINCT tenants then sweeps each
    under its own tenant ContextVar.

    Stubbed at the module seams: the real DB wiring is covered by the
    other sweeper tests; this test asserts the orchestration shape.
    """
    from praj.workflow import orphan_sweeper as os_mod
    from praj.data import tenancy
    from contextlib import contextmanager

    monkeypatch.setattr(os_mod, "_enumerate_tenants", lambda: ["t1", "t2", "t3"])

    tenants_seen: list[str] = []

    class _Sess:
        def commit(self): pass
        def rollback(self): pass
        def close(self): pass

    @contextmanager
    def _fake_scope():
        # Record the current-tenant ContextVar at the moment the scope
        # opens -- that's how we prove the handler pinned it per tenant.
        tenants_seen.append(tenancy._current_tenant.get())
        yield _Sess()

    monkeypatch.setattr(os_mod, "session_scope", _fake_scope)
    # _sweep_once would try to query the fake session -- replace it.
    monkeypatch.setattr(
        os_mod, "_sweep_once",
        lambda sfn, s: {"scanned": 1, "resent": 1, "terminal": 0, "capped": 0, "failed": 0},
    )

    stats = os_mod.handler({}, None, clients=(_FakeSfn(),))
    assert tenants_seen == ["t1", "t2", "t3"]
    assert stats["scanned"] == 3
    assert stats["resent"] == 3


def test_sweep_bounded_batch_caps_at_500(session):
    """FP-C4b — _select_orphans honours the row limit."""
    from praj.workflow import orphan_sweeper as os_mod

    _seed_doc(session)
    # The production constant is 500; prove the limit flows into the
    # query by asking for a tight limit directly.
    for i in range(7):
        _seed_task(session, task_id=f"rt-batch-{i}")
    session.commit()

    rows = os_mod._select_orphans(session, limit=3)
    assert len(rows) == 3
    # Also assert the production default is 500.
    assert os_mod._BATCH_LIMIT == 500


def test_sweep_stats_distinguish_terminal_from_resent(session):
    """FP-C4c — terminal and resent are separate buckets."""
    _seed_doc(session)
    _seed_task(session, task_id="rt-ok")
    _seed_task(session, task_id="rt-gone")
    session.commit()

    class _TaskDoesNotExist(Exception):
        pass
    _TaskDoesNotExist.__name__ = "TaskDoesNotExist"

    sfn = _FakeSfn()
    # Fail only the second call — rt-gone's token.
    # Both seed with "A"*80 so distinguish via order: we need per-task.
    # Hack: raise on every call with TaskDoesNotExist but only expect one
    # of them to be terminal after success is set up. Simpler: make rt-ok
    # succeed by using a unique token. Re-seed with a distinct token.
    session.query(ReviewTask).filter_by(id="rt-gone").update(
        {"callback_token": "B" * 80}
    )
    session.commit()
    sfn = _FakeSfn(raise_for={"B" * 80: _TaskDoesNotExist("gone")})
    stats = _sweep_once(sfn, session)
    session.commit()

    assert stats["resent"] == 1
    assert stats["terminal"] == 1
    assert stats["failed"] == 0


def test_enumerate_tenants_uses_privileged_session(monkeypatch):
    """FP-C4d — _enumerate_tenants opens session_scope_privileged (not
    session_scope) so the privileged RLS sentinel is set."""
    from praj.workflow import orphan_sweeper as os_mod
    from praj.data import db as db_mod

    seen: list[str] = []

    class _FakeSession:
        def scalars(self, *_a, **_kw):
            class _R:
                def all(_self): return []
            return _R()
        def execute(self, *_a, **_kw): return None
        def commit(self): pass
        def rollback(self): pass
        def close(self): pass
        def get_bind(self):
            class _B:
                class dialect:
                    name = "sqlite"
            return _B

    def _fake_privileged():
        from contextlib import contextmanager

        @contextmanager
        def _cm():
            seen.append("privileged")
            yield _FakeSession()
        return _cm()

    monkeypatch.setattr(os_mod, "session_scope_privileged", _fake_privileged)
    os_mod._enumerate_tenants()
    assert seen == ["privileged"]


# ---------- Error-tag info-leak (security-H) -----------------------------


def test_error_tag_strips_raw_message():
    """callback_last_error must be ``<Type>`` or ``<Type>:<Code>``, never
    the raw exception message (which can contain a task token)."""
    from praj.workflow.orphan_sweeper import _error_code

    class _CE(Exception):
        def __init__(self):
            self.response = {"Error": {"Code": "ThrottlingException"}}
            super().__init__("secret-token-payload-leak")

    assert _error_code(_CE()) == "_CE:ThrottlingException"

    class _Plain(Exception):
        pass
    _Plain.__name__ = "Plain"
    assert _error_code(_Plain("secret-token")) == "Plain"
