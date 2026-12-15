"""
Pytest bootstrap: point the app at tests/fixtures/minimal_config.yaml before ``import main``.

Run from the ``restore-engine`` directory::

    pip install -r requirements-dev.txt
    pytest
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
os.environ["RESTORE_ENGINE_CONFIG"] = str(_ROOT / "tests" / "fixtures" / "minimal_config.yaml")


@pytest.fixture(autouse=True)
def _sql_store(tmp_path, monkeypatch):
    """Each test gets an empty SQL store.

    SQLite in the test's temp folder by default; with TEST_DATABASE_URL (as
    in CI) a shared Postgres database, emptied before each test.
    """
    from app import db
    from app.tables import metadata

    db.dispose_all()
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if url:
        monkeypatch.setenv("RESTORE_ENGINE_DATABASE_URL", url)
        with db.begin(None) as conn:
            for table in reversed(metadata.sorted_tables):
                conn.execute(table.delete())
    else:
        monkeypatch.setenv("RESTORE_ENGINE_DATABASE_URL", f"sqlite:///{tmp_path / 'store.db'}")
    yield
    db.dispose_all()


@pytest.fixture
def main_module():
    from app import main as m

    return m


@pytest.fixture
def ui_module():
    from app import ui as u

    return u


@pytest.fixture(autouse=True)
def _fresh_login_throttle(monkeypatch):
    """Failed logins in one test must not throttle another."""
    from app import ui as u
    from app.login_security import LoginThrottle

    monkeypatch.setattr(u, "LOGIN_THROTTLE", LoginThrottle(max_failures=10, window_sec=300.0))
