"""Password hashing, login throttling, cookie flag and gated API docs."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from starlette.testclient import TestClient

from app.login_security import LoginThrottle, check_dashboard_password, hash_password, is_password_hash, verify_password


def test_hash_roundtrip_and_salted() -> None:
    h1 = hash_password("correct horse battery")
    h2 = hash_password("correct horse battery")
    assert h1 != h2
    assert is_password_hash(h1)
    assert verify_password("correct horse battery", h1)
    assert not verify_password("wrong", h1)


@pytest.mark.parametrize(
    "bad",
    ["", "plain", "scrypt$1$8$1$abc$def", "scrypt$32768$8$1$!!$!!", "bcrypt$x$y$z$a$b", "scrypt$32768$8$1$c2FsdA$aGFzaA"],
)
def test_malformed_hashes_never_verify(bad: str) -> None:
    assert not is_password_hash(bad)
    assert not verify_password("anything", bad)


def test_check_dashboard_password_prefers_hash() -> None:
    cfg = {"password": "old-plain", "password_hash": hash_password("new-secret-pass")}
    assert check_dashboard_password("new-secret-pass", cfg) is True
    assert check_dashboard_password("old-plain", cfg) is False
    assert check_dashboard_password("x", {"password": "x"}) is True
    assert check_dashboard_password("x", {}) is None


def test_throttle_blocks_after_limit_and_recovers() -> None:
    t = LoginThrottle(max_failures=3, window_sec=60)
    for i in range(3):
        assert t.retry_after("1.2.3.4", now=100 + i) == 0
        t.record_failure("1.2.3.4", now=100 + i)
    assert t.retry_after("1.2.3.4", now=103) > 0
    assert t.retry_after("5.6.7.8", now=103) == 0  # other clients unaffected
    assert t.retry_after("1.2.3.4", now=161) == 0  # oldest failure aged out
    t.reset("1.2.3.4")
    assert t.retry_after("1.2.3.4", now=161) == 0


@pytest.fixture
def client(main_module: Any) -> TestClient:
    return TestClient(main_module.app)


@pytest.fixture
def fresh_throttle(ui_module: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    t = LoginThrottle(max_failures=3, window_sec=300)
    monkeypatch.setattr(ui_module, "LOGIN_THROTTLE", t)
    return t


def test_login_throttled_after_repeated_failures(client: TestClient, fresh_throttle: Any) -> None:
    for _ in range(3):
        assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
    r = client.post("/api/auth/login", json={"password": "test-dashboard-secret"})
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) > 0


def test_successful_login_clears_failures(client: TestClient, fresh_throttle: Any) -> None:
    for _ in range(2):
        client.post("/api/auth/login", json={"password": "wrong"})
    assert client.post("/api/auth/login", json={"password": "test-dashboard-secret"}).status_code == 200
    assert fresh_throttle.retry_after("testclient") == 0


def test_login_with_password_hash(
    client: TestClient, ui_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fresh_throttle: Any
) -> None:
    path = tmp_path / "config.yaml"
    shutil.copy(ui_module.CONFIG_PATH, path)
    cfg = yaml.safe_load(path.read_text())
    cfg["ui"].pop("password", None)
    cfg["ui"]["password_hash"] = hash_password("hashed-dashboard-pass")
    path.write_text(yaml.safe_dump(cfg))
    monkeypatch.setattr(ui_module, "CONFIG_PATH", path)
    assert client.post("/api/auth/login", json={"password": "test-dashboard-secret"}).status_code == 401
    assert client.post("/api/auth/login", json={"password": "hashed-dashboard-pass"}).status_code == 200


def test_validate_ui_password_rejects_malformed_hash() -> None:
    from app.main import validate_ui_password

    with pytest.raises(RuntimeError, match="password_hash"):
        validate_ui_password({"ui": {"password_hash": "not-a-hash"}})
    validate_ui_password({"ui": {"password_hash": hash_password("long-enough-pass")}})


def test_secure_cookie_option() -> None:
    from app.main import session_cookie_secure

    assert session_cookie_secure({"ui": {"secure_cookie": True}}) is True
    assert session_cookie_secure({"ui": {}}) is False


@pytest.mark.parametrize("path", ["/openapi.json", "/docs", "/redoc"])
def test_api_docs_need_sign_in(client: TestClient, path: str) -> None:
    assert client.get(path).status_code in (401, 404)


def test_api_docs_available_when_signed_in(client: TestClient, fresh_throttle: Any) -> None:
    assert client.post("/api/auth/login", json={"password": "test-dashboard-secret"}).status_code == 200
    r = client.get("/openapi.json")
    assert r.status_code == 200
    assert "/api/jobs" in r.json()["paths"]
    assert client.get("/docs").status_code == 200
