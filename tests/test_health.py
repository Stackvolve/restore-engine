from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from starlette.testclient import TestClient


@pytest.fixture(autouse=True)
def _fresh_health_cache(main_module: Any) -> None:
    main_module._reset_health_cache()
    yield
    main_module._reset_health_cache()


def _signed_in(main_module: Any) -> TestClient:
    client = TestClient(main_module.app)
    assert client.post("/api/auth/login", json={"password": "test-dashboard-secret"}).status_code == 200
    return client


def _base_cfg() -> dict[str, Any]:
    return {
        "pbs": {"host": "x"},
        "proxmox": {"host": "x"},
        "redis": {"url": "redis://unused:6379/0", "job_key_prefix": "x:"},
    }


def test_health_ok(monkeypatch: pytest.MonkeyPatch, main_module: Any, ui_module: Any) -> None:
    monkeypatch.setattr(main_module, "load_config", _base_cfg)

    fake_r = MagicMock()
    fake_r.ping.return_value = True
    monkeypatch.setattr(main_module, "redis_client", lambda: fake_r)
    monkeypatch.setattr(ui_module, "health_pbs_component", lambda c: {"ok": True, "detail": "mock"})
    monkeypatch.setattr(ui_module, "health_proxmox_component", lambda c: {"ok": True, "detail": "mock"})

    client = _signed_in(main_module)
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["status"] == "ok"
    assert body["components"]["config"]["ok"] is True
    assert body["components"]["redis"]["ok"] is True
    assert body["components"]["pbs"]["ok"] is True
    assert body["components"]["proxmox"]["ok"] is True


def test_health_degraded_when_redis_fails(monkeypatch: pytest.MonkeyPatch, main_module: Any, ui_module: Any) -> None:
    monkeypatch.setattr(main_module, "load_config", _base_cfg)

    def boom() -> MagicMock:
        r = MagicMock()

        def ping() -> None:
            raise ConnectionError("redis down")

        r.ping = ping
        return r

    monkeypatch.setattr(main_module, "redis_client", boom)
    monkeypatch.setattr(ui_module, "health_pbs_component", lambda c: {"ok": True, "detail": "mock"})
    monkeypatch.setattr(ui_module, "health_proxmox_component", lambda c: {"ok": True, "detail": "mock"})

    client = _signed_in(main_module)
    r = client.get("/health")
    assert r.status_code == 503
    body = r.json()
    assert body["ok"] is False
    assert body["status"] == "degraded"
    assert body["components"]["redis"]["ok"] is False


def test_health_degraded_when_config_section_missing(
    monkeypatch: pytest.MonkeyPatch, main_module: Any
) -> None:
    monkeypatch.setattr(main_module, "load_config", lambda: {"redis": {"url": "redis://x"}})
    fake_r = MagicMock()
    fake_r.ping.return_value = True
    monkeypatch.setattr(main_module, "redis_client", lambda: fake_r)

    client = _signed_in(main_module)
    r = client.get("/health")
    assert r.status_code == 503
    body = r.json()
    assert body["components"]["config"]["ok"] is False


def test_health_anonymous_gets_liveness_only(
    monkeypatch: pytest.MonkeyPatch, main_module: Any, ui_module: Any
) -> None:
    """Anonymous callers must not trigger PBS/PVE logins or see their details."""
    monkeypatch.setattr(main_module, "load_config", _base_cfg)
    fake_r = MagicMock()
    fake_r.ping.return_value = True
    monkeypatch.setattr(main_module, "redis_client", lambda: fake_r)
    probes: list[str] = []
    monkeypatch.setattr(ui_module, "health_pbs_component", lambda c: probes.append("pbs") or {"ok": True, "detail": "x"})
    monkeypatch.setattr(ui_module, "health_proxmox_component", lambda c: probes.append("pve") or {"ok": True, "detail": "x"})

    r = TestClient(main_module.app).get("/health")
    assert r.status_code == 200
    assert r.json()["components"] == {"redis": {"ok": True}}
    assert probes == []


def test_health_anonymous_503_when_redis_down(monkeypatch: pytest.MonkeyPatch, main_module: Any) -> None:
    fake_r = MagicMock()
    fake_r.ping.side_effect = ConnectionError("down")
    monkeypatch.setattr(main_module, "redis_client", lambda: fake_r)
    r = TestClient(main_module.app).get("/health")
    assert r.status_code == 503
    assert "detail" not in r.json()["components"]["redis"]


def test_health_backend_probes_are_cached(
    monkeypatch: pytest.MonkeyPatch, main_module: Any, ui_module: Any
) -> None:
    monkeypatch.setattr(main_module, "load_config", _base_cfg)
    fake_r = MagicMock()
    fake_r.ping.return_value = True
    monkeypatch.setattr(main_module, "redis_client", lambda: fake_r)
    probes: list[str] = []
    monkeypatch.setattr(ui_module, "health_pbs_component", lambda c: probes.append("pbs") or {"ok": True, "detail": "x"})
    monkeypatch.setattr(ui_module, "health_proxmox_component", lambda c: {"ok": True, "detail": "x"})
    client = _signed_in(main_module)
    for _ in range(5):
        assert client.get("/health").status_code == 200
    assert probes == ["pbs"]
