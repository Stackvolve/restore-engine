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
