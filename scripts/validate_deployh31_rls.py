"""DeployH-31 live-Postgres validation (scratch DB, local only).

Replays the policy DDL from ``0001_initial`` (RESTRICTIVE, buggy) and
``0006_rls_permissive_fix`` (PERMISSIVE, fix) against a local Postgres
and runs all 5 scenarios the operator asked for. Not called from app
code; kept in ``scripts/`` as a manual validator. Safe to re-run.
"""
from __future__ import annotations

import os

os.environ["PRAJ_DB_URL"] = (
    "postgresql+psycopg://postgres:postgres@127.0.0.1:5433/praj_h31_validate"
)

from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError

from praj.data.models import Base

URL = os.environ["PRAJ_DB_URL"]
eng_master = create_engine(URL, future=True)

_TENANT_SCOPED = [
    "documents",
    "raw_layers",
    "extractions",
    "corrections",
    "labeled_files",
    "compiled_prompts",
    "review_tasks",
    "cost_per_doc",
]


def bootstrap_schema() -> None:
    with eng_master.begin() as c:
        c.execute(text("DROP SCHEMA public CASCADE"))
        c.execute(text("CREATE SCHEMA public"))
        c.execute(text("GRANT USAGE, CREATE ON SCHEMA public TO praj_app"))
    Base.metadata.create_all(eng_master)
    with eng_master.begin() as c:
        c.execute(
            text(
                "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN "
                "SCHEMA public TO praj_app"
            )
        )
        c.execute(
            text("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO praj_app")
        )


def enable_rls_and_policies(mode: str) -> None:
    stance = "RESTRICTIVE" if mode == "restrictive" else "PERMISSIVE"
    with eng_master.begin() as c:
        for tbl in _TENANT_SCOPED:
            c.execute(text(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY"))
            c.execute(text(f"ALTER TABLE {tbl} FORCE ROW LEVEL SECURITY"))
            c.execute(text(f"DROP POLICY IF EXISTS tenant_isolation_{tbl} ON {tbl}"))
            c.execute(
                text(
                    f"CREATE POLICY tenant_isolation_{tbl} ON {tbl} "
                    f"AS {stance} "
                    f"USING (tenant_id = current_setting('praj.tenant_id', true)) "
                    f"WITH CHECK (tenant_id = current_setting('praj.tenant_id', true))"
                )
            )
        c.execute(text("DROP POLICY IF EXISTS c2_dspy_train_only ON labeled_files"))
        c.execute(
            text(
                "CREATE POLICY c2_dspy_train_only ON labeled_files "
                "AS RESTRICTIVE FOR SELECT TO PUBLIC "
                "USING (split='train' OR current_setting('praj.role', true) <> 'dspy')"
            )
        )
        c.execute(
            text("DROP POLICY IF EXISTS sweeper_privileged_read ON review_tasks")
        )
        c.execute(
            text(
                "CREATE POLICY sweeper_privileged_read ON review_tasks "
                "AS PERMISSIVE FOR SELECT "
                "USING (current_setting('praj.tenant_id', true) = 'SWEEPER_PRIVILEGED')"
            )
        )


def seed_tenant(tid: str) -> None:
    with eng_master.begin() as c:
        c.execute(
            text("SELECT set_config('praj.tenant_id', :tid, true)"), {"tid": tid}
        )
        c.execute(
            text(
                "INSERT INTO tenants (id, name, allowed_inference_profiles, created_at) "
                "VALUES (:tid, :tid, '{}', now()) ON CONFLICT DO NOTHING"
            ),
            {"tid": tid},
        )


def insert_doc_as_app(tenant_claimed: str, tenant_row: str, doc_id: str) -> str:
    try:
        with eng_master.begin() as c:
            c.execute(
                text("SELECT set_config('praj.tenant_id', :tid, true)"),
                {"tid": tenant_claimed},
            )
            c.execute(text("SET LOCAL ROLE praj_app"))
            c.execute(
                text(
                    "INSERT INTO documents (id, tenant_id, file_hash, source_uri, "
                    "mime_type, kind, schema_version, status, created_at, updated_at) "
                    "VALUES (:id, :tid, :fh, 's3://ex', 'application/pdf', 'invoice', "
                    "1, 'received', now(), now())"
                ),
                {"id": doc_id, "tid": tenant_row, "fh": f"h-{doc_id}"},
            )
        return "OK"
    except Exception as e:  # noqa: BLE001 - validator intentionally captures any error
        return str(e).splitlines()[0][:200]


def phase1_restrictive() -> None:
    print("\n=== PHASE 1: RESTRICTIVE-only (pre-DeployH-31, the bug) ===")
    enable_rls_and_policies("restrictive")
    seed_tenant("t1")
    seed_tenant("t2")
    r = insert_doc_as_app("t1", "t1", "doc-pre-1")
    print(f"[P1] same-tenant INSERT under RESTRICTIVE: {r}")
    assert "violates row-level security policy" in r, (
        f"P1 FAIL: expected RLS deny, got: {r}"
    )
    print("[P1] CONFIRMED BUG: RESTRICTIVE-only denies legitimate same-tenant INSERT")


def phase2_permissive() -> None:
    print("\n=== PHASE 2: PERMISSIVE (post-DeployH-31, the fix) ===")
    enable_rls_and_policies("permissive")

    # Scenario 1: same-tenant INSERT / SELECT / UPDATE must all succeed.
    r = insert_doc_as_app("t1", "t1", "doc-t1-1")
    print(f"[S1 insert] (t1,t1): {r}")
    assert r == "OK", r

    with eng_master.begin() as c:
        c.execute(text("SELECT set_config('praj.tenant_id', 't1', true)"))
        c.execute(text("SET LOCAL ROLE praj_app"))
        rows = c.execute(
            text("SELECT id, tenant_id FROM documents WHERE id='doc-t1-1'")
        ).fetchall()
        assert rows and rows[0] == ("doc-t1-1", "t1"), rows
        print(f"[S1 select] {rows[0]}")

    with eng_master.begin() as c:
        c.execute(text("SELECT set_config('praj.tenant_id', 't1', true)"))
        c.execute(text("SET LOCAL ROLE praj_app"))
        c.execute(
            text("UPDATE documents SET status='done' WHERE id='doc-t1-1'")
        )
        row = c.execute(
            text("SELECT status FROM documents WHERE id='doc-t1-1'")
        ).fetchone()
        assert row[0] == "done"
        print(f"[S1 update] status={row[0]}")

    # Scenario 2: cross-tenant INSERT rejected by WITH CHECK.
    r = insert_doc_as_app("t1", "t2", "doc-crossed")
    print(f"[S2] cross-tenant INSERT (GUC=t1, row=t2): {r}")
    assert "violates row-level security policy" in r, r

    # Scenario 3: missing tenant context (empty GUC) rejects access.
    r = insert_doc_as_app("", "t1", "doc-empty")
    print(f"[S3a] empty-GUC INSERT: {r}")
    assert "violates row-level security policy" in r, r

    with eng_master.begin() as c:
        c.execute(text("SET LOCAL ROLE praj_app"))
        n = c.execute(text("SELECT count(*) FROM documents")).scalar()
        print(f"[S3b] empty-GUC SELECT returns {n} row(s) (expect 0)")
        assert n == 0, n

    # Scenario 4: sweeper SELECT path + sweeper-cannot-write.
    with eng_master.begin() as c:
        c.execute(text("SELECT set_config('praj.tenant_id', 't1', true)"))
        c.execute(text("SET LOCAL ROLE praj_app"))
        c.execute(
            text(
                "INSERT INTO review_tasks (id, document_id, tenant_id, field_name, "
                "tier, callback_token, callback_expires_at, status, created_at, callback_retries, sweep_attempts) "
                "VALUES ('rt-1','doc-t1-1','t1','vendor','strict','tok',"
                "now()+interval '1 day','pending',now(),0,0)"
            )
        )
    with eng_master.begin() as c:
        c.execute(
            text("SELECT set_config('praj.tenant_id', 'SWEEPER_PRIVILEGED', true)")
        )
        c.execute(text("SET LOCAL ROLE praj_app"))
        rows = c.execute(
            text("SELECT id, tenant_id FROM review_tasks")
        ).fetchall()
        print(f"[S4a] sweeper SELECT returns: {rows}")
        assert rows and rows[0] == ("rt-1", "t1"), rows

    try:
        with eng_master.begin() as c:
            c.execute(
                text(
                    "SELECT set_config('praj.tenant_id', 'SWEEPER_PRIVILEGED', true)"
                )
            )
            c.execute(text("SET LOCAL ROLE praj_app"))
            c.execute(
                text(
                    "INSERT INTO review_tasks (id, document_id, tenant_id, "
                    "field_name, tier, callback_token, callback_expires_at, "
                    "status, created_at, callback_retries, sweep_attempts) "
                    "VALUES ('rt-x','doc-t1-1','t1','v','strict','tok',"
                    "now()+interval '1 day','pending',now(),0,0)"
                )
            )
        raise AssertionError("S4b FAIL: sweeper INSERT should have been rejected")
    except ProgrammingError as e:
        msg = str(e).splitlines()[0][:200]
        print(f"[S4b] sweeper INSERT rejected (expected): {msg}")
        assert "violates row-level security policy" in msg, msg

    # Scenario 5: DSPy composition on labeled_files.
    with eng_master.begin() as c:
        c.execute(text("SELECT set_config('praj.tenant_id', 't1', true)"))
        c.execute(text("SET LOCAL ROLE praj_app"))
        c.execute(
            text(
                "INSERT INTO labeled_files (tenant_id, file_hash, kind, split, "
                "labeler_a, record, created_at) VALUES "
                "('t1','hA','invoice','train','x','{}',now()),"
                "('t1','hB','invoice','test','x','{}',now()),"
                "('t1','hC','invoice','retired','x','{}',now())"
            )
        )

    # 5a. praj.role explicitly 'app' (not 'dspy') -> all splits visible.
    # (Mirrors the EGM reviewer's note: the realistic non-DSPy default is
    # praj.role unset, which is tested separately below as S5a_null.)
    with eng_master.begin() as c:
        c.execute(text("SELECT set_config('praj.tenant_id', 't1', true)"))
        c.execute(text("SELECT set_config('praj.role', 'app', true)"))
        c.execute(text("SET LOCAL ROLE praj_app"))
        splits = sorted(
            r[0]
            for r in c.execute(text("SELECT split FROM labeled_files")).fetchall()
        )
        print(f"[S5a] praj.role='app', tenant=t1 -> splits={splits}")
        assert splits == ["retired", "test", "train"], splits

    # 5a_null. Production reality check: in session_scope() the app never
    # sets praj.role. With a fresh (non-pooled) connection, what does
    # c2_dspy_train_only RESTRICTIVE do when praj.role is NULL?
    # Dispose the engine first to force a new pg backend process; then
    # observe current_setting() alongside the visible splits.
    eng_master.dispose()
    with eng_master.begin() as c:
        got_role = c.execute(
            text("SELECT current_setting('praj.role', true)")
        ).scalar()
        c.execute(text("SELECT set_config('praj.tenant_id', 't1', true)"))
        c.execute(text("SET LOCAL ROLE praj_app"))
        splits = sorted(
            r[0]
            for r in c.execute(text("SELECT split FROM labeled_files")).fetchall()
        )
        print(
            f"[S5a_null] fresh connection, praj.role={got_role!r} -> splits={splits}"
        )

    with eng_master.begin() as c:
        c.execute(text("SELECT set_config('praj.tenant_id', 't1', true)"))
        c.execute(text("SELECT set_config('praj.role', 'dspy', true)"))
        c.execute(text("SET LOCAL ROLE praj_app"))
        splits = sorted(
            r[0]
            for r in c.execute(text("SELECT split FROM labeled_files")).fetchall()
        )
        print(f"[S5b] dspy role, tenant=t1 -> splits={splits}")
        assert splits == ["train"], splits

    with eng_master.begin() as c:
        c.execute(text("SELECT set_config('praj.tenant_id', 't2', true)"))
        c.execute(text("SELECT set_config('praj.role', 'dspy', true)"))
        c.execute(text("SET LOCAL ROLE praj_app"))
        n = c.execute(text("SELECT count(*) FROM labeled_files")).scalar()
        print(f"[S5c] dspy role, tenant=t2 -> rows={n}")
        assert n == 0, n


def main() -> None:
    bootstrap_schema()
    phase1_restrictive()
    phase2_permissive()
    print("\n=== ALL 5 SCENARIOS PASSED (pre-DeployH-31 bug confirmed as well) ===")


if __name__ == "__main__":
    main()
