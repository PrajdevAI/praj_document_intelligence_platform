"""Shared fixtures — in-memory SQLite + tenant context setup."""
from __future__ import annotations

import os
import pathlib
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Ensure project root (not tests/) is on sys.path for `import praj`.
ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Force a stable, deterministic env before praj.config is cached.
os.environ.setdefault("PRAJ_ENV", "dev")
os.environ.setdefault("PRAJ_DB_URL", "sqlite:///:memory:")
os.environ.setdefault("PRAJ_PER_DOC_SPEND_CAP_CENTS", "50")
os.environ.setdefault("PRAJ_PII_DEFAULT_ON_KINDS", "invoice,bank_statement,payslip")

from praj.config import get_settings  # noqa: E402
from praj.data.models import Base, Tenant  # noqa: E402
from praj.data.tenancy import set_current_tenant  # noqa: E402


@pytest.fixture()
def session():
    get_settings.cache_clear()
    engine = create_engine("sqlite:///:memory:", future=True,
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    s = Session()
    # Seed a tenant.
    tenant = Tenant(id="t1", name="Acme")
    s.add(tenant)
    s.commit()
    set_current_tenant("t1")
    yield s
    s.close()
    set_current_tenant(None)
    engine.dispose()
