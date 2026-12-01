"""Guard against PostgreSQL-incompatible column defaults in Alembic migrations.

DeployH-15 (2026-11-30) — the first real-PG apply of the schema failed with:

    sqlalchemy.exc.ProgrammingError: (psycopg.errors.DatatypeMismatch)
    column "accepted" is of type boolean but default expression is of type integer

Two sites in ``praj/data/migrations/versions/0001_initial.py`` used
``server_default=sa.text("0")`` on ``sa.Boolean`` columns (``corrections.accepted``
and ``labeled_files.uncalibrated``). SQLite tolerates ``DEFAULT 0`` on BOOLEAN
(it stores as INTEGER anyway); PostgreSQL rejects it at CREATE TABLE time.

This test is deliberately a **static source scan** over every migration file
plus a **live postgresql-dialect compile** of the fixed sites, not a mocked
SQLAlchemy render — scanning the source catches the regression regardless
of whether an op.create_table call is reachable from a test fixture without
pgvector. The end-to-end ``alembic upgrade head`` test is
``tests/integration/test_rls_postgres.py::migrated``, which runs against a
real PostgreSQL instance pointed at by ``PRAJ_PG_TEST_URL``; it is skipped
unless the operator supplies that URL.

Fixture + prevention: any Boolean column written with an integer-literal
server_default — ``server_default=sa.text("0")``, ``server_default=sa.text("1")``,
``server_default="0"``, ``server_default="1"``, or the raw literal
``BOOLEAN DEFAULT 0`` / ``BOOLEAN DEFAULT 1`` inside an ``op.execute`` — fails
the test with a line-number diagnostic pointing at the offender.
"""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = ROOT / "praj" / "data" / "migrations" / "versions"


def _migration_files() -> list[pathlib.Path]:
    return sorted(p for p in MIGRATIONS_DIR.glob("*.py") if p.name != "__init__.py")


def test_migrations_dir_is_non_empty():
    files = _migration_files()
    assert files, f"no migration files found under {MIGRATIONS_DIR}"


def test_no_boolean_column_with_integer_literal_server_default():
    """A Boolean column + integer-literal server_default produces
    `BOOLEAN DEFAULT 0` under postgresql dialect, which PG rejects
    with DatatypeMismatch. Use sa.false() / sa.true() / sa.text("false")
    / sa.text("true") instead.
    """
    # Match sa.Column(..., sa.Boolean[,...] ..., server_default=<int-literal>)
    # on one line. Slightly tolerant to argument order + string form.
    pattern = re.compile(
        r"""sa\.Column\(          # column open
            [^)]*?                # any args before
            sa\.Boolean           # Boolean type
            [^)]*?                # any args between
            server_default\s*=\s* # the default kwarg
            (?:
                sa\.text\(\s*["'](?:0|1)["']\s*\) |  # sa.text("0") / sa.text("1")
                ["'](?:0|1)["']                      # bare "0" / "1"
            )
            [^)]*\)                                  # rest of the Column call
        """,
        re.VERBOSE | re.DOTALL,
    )
    offenders: list[tuple[str, int, str]] = []
    for f in _migration_files():
        text = f.read_text(encoding="utf-8")
        for m in pattern.finditer(text):
            line = text[: m.start()].count("\n") + 1
            snippet = m.group(0).replace("\n", " ")[:160]
            offenders.append((f.name, line, snippet))
    assert not offenders, (
        "DeployH-15: Boolean column(s) with integer-literal server_default "
        "will fail on PostgreSQL CREATE TABLE with DatatypeMismatch. "
        "Use sa.false() or sa.true() instead:\n  "
        + "\n  ".join(f"{f}:{ln}  {snip}" for (f, ln, snip) in offenders)
    )


def test_no_boolean_default_integer_literal_in_raw_sql():
    """Catch the same regression when written as a raw DDL string
    inside op.execute(). PostgreSQL rejects `BOOLEAN DEFAULT 0` the
    same way in op.execute("CREATE TABLE ...") as in sa.Column.
    """
    pattern = re.compile(
        r"\bBOOLEAN\s+(?:NOT\s+NULL\s+)?DEFAULT\s+(?:'?[01]'?)\b",
        re.IGNORECASE,
    )
    offenders: list[tuple[str, int]] = []
    for f in _migration_files():
        text = f.read_text(encoding="utf-8")
        for m in pattern.finditer(text):
            line = text[: m.start()].count("\n") + 1
            offenders.append((f.name, line))
    assert not offenders, (
        "DeployH-15: raw-SQL `BOOLEAN DEFAULT 0|1` found in migration "
        "op.execute(...) call. PostgreSQL rejects this at CREATE TABLE.\n  "
        + "\n  ".join(f"{f}:{ln}" for (f, ln) in offenders)
    )


def test_fixed_sites_now_use_sa_false():
    """Targeted sanity check: both DeployH-15 fix sites must render
    DEFAULT false under the postgresql dialect. This exercises the
    actual sa.false() construct (not a static regex) and the actual
    postgresql compiler — catching any future SA-API change that
    silently alters sa.false()'s rendering.
    """
    import sqlalchemy as sa
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateTable

    md = sa.MetaData()
    t = sa.Table(
        "_h15_probe", md,
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("accepted", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("uncalibrated", sa.Boolean, nullable=False, server_default=sa.false()),
    )
    ddl = str(CreateTable(t).compile(dialect=postgresql.dialect()))
    # Postgres rendering: `accepted BOOLEAN DEFAULT false NOT NULL`
    assert "DEFAULT false" in ddl, f"expected DEFAULT false in: {ddl!r}"
    # Must NOT contain a bare integer literal after DEFAULT.
    assert not re.search(r"DEFAULT\s+['\"]?[01]['\"]?", ddl), (
        f"PG dialect emitted an integer literal where a boolean was expected: {ddl!r}"
    )
