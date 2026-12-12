"""Saved secrets are only reused for the endpoint they were saved for.

Blank or masked secret fields mean "keep the saved one". Before this fix that
also applied when the request named a different host, so a connection test or
a save could send a saved PBS/PVE/SMTP/webhook secret to any server.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from starlette.testclient import TestClient


@pytest.fixture
def client(main_module: Any) -> TestClient:
    return TestClient(main_module.app)


@pytest.fixture
def cfg_path(client: TestClient, ui_module: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    r = client.post("/api/auth/login", json={"password": "test-dashboard-secret"})
    assert r.status_code == 200
    path = tmp_path / "config.yaml"
    shutil.copy(ui_module.CONFIG_PATH, path)
    monkeypatch.setattr(ui_module, "CONFIG_PATH", path)
    return path


def _set(path: Path, mutate) -> None:
    cfg = yaml.safe_load(path.read_text())
    mutate(cfg)
    path.write_text(yaml.safe_dump(cfg))


# --- connection tests -------------------------------------------------------


def test_pbs_test_with_new_host_does_not_send_saved_secret(
    client: TestClient, cfg_path: Path, ui_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    probed: list[dict[str, Any]] = []
    monkeypatch.setattr(ui_module, "test_pbs_connection", lambda c: probed.append(c) or (True, "ok"))
    r = client.post(
        "/api/ui/test/pbs",
        json={"id": "main", "host": "attacker.example", "api_token_id": "root@pam!restore",
              "api_token_secret": ui_module.MASK},
    )
    assert r.status_code == 400
    assert "enter the credentials again" in r.json()["detail"]
    assert probed == []


def test_pbs_test_same_host_reuses_saved_secret(
    client: TestClient, cfg_path: Path, ui_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    probed: list[dict[str, Any]] = []
    monkeypatch.setattr(ui_module, "test_pbs_connection", lambda c: probed.append(c) or (True, "ok"))
    r = client.post(
        "/api/ui/test/pbs",
        json={"id": "main", "host": "127.0.0.1", "port": 8007, "api_token_id": "root@pam!restore",
              "api_token_secret": ui_module.MASK},
    )
    assert r.status_code == 200
    assert probed[0]["pbs_servers"][0]["api_token_secret"] == "unused-in-tests"


def test_pbs_test_new_host_with_new_secret_is_allowed(
    client: TestClient, cfg_path: Path, ui_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    probed: list[dict[str, Any]] = []
    monkeypatch.setattr(ui_module, "test_pbs_connection", lambda c: probed.append(c) or (True, "ok"))
    r = client.post(
        "/api/ui/test/pbs",
        json={"id": "main", "host": "pbs2.lab", "api_token_id": "root@pam!restore",
              "api_token_secret": "typed-in-now"},
    )
    assert r.status_code == 200
    server = probed[0]["pbs_servers"][0]
    assert server["host"] == "pbs2.lab"
    assert server["api_token_secret"] == "typed-in-now"


def test_pbs_test_other_port_counts_as_new_endpoint(
    client: TestClient, cfg_path: Path, ui_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ui_module, "test_pbs_connection", lambda c: (True, "ok"))
    r = client.post(
        "/api/ui/test/pbs",
        json={"id": "main", "host": "127.0.0.1", "port": 9999, "api_token_secret": ""},
    )
    assert r.status_code == 400


def test_proxmox_test_with_new_host_does_not_send_saved_secret(
    client: TestClient, cfg_path: Path, ui_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(ui_module, "test_proxmox_connection", lambda *a, **k: calls.append(a) or (True, "ok"))
    r = client.post("/api/ui/test/proxmox", json={"host": "attacker.example"})
    assert r.status_code == 400
    assert calls == []


def test_proxmox_test_without_overrides_uses_saved_config(
    client: TestClient, cfg_path: Path, ui_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(
        ui_module, "test_proxmox_connection", lambda cfg, cluster_id=None: seen.append(cfg) or (True, "ok")
    )
    r = client.post("/api/ui/test/proxmox", json={"host": "127.0.0.1", "api_token_secret": ui_module.MASK})
    assert r.status_code == 200
    assert seen[0]["pve_clusters"][0]["api_token_secret"] == "unused-in-tests"


# --- saves --------------------------------------------------------------------


def test_save_pbs_new_host_masked_secret_is_refused(client: TestClient, cfg_path: Path, ui_module: Any) -> None:
    r = client.put(
        "/api/ui/credentials",
        json={"pbs_servers": [{"id": "main", "host": "attacker.example", "api_token_id": "root@pam!restore",
                               "api_token_secret": ui_module.MASK}]},
    )
    assert r.status_code == 400
    saved = yaml.safe_load(cfg_path.read_text())
    assert saved["pbs_servers"][0]["host"] == "127.0.0.1"  # nothing written


def test_save_pve_cluster_new_host_masked_secret_is_refused(
    client: TestClient, cfg_path: Path, ui_module: Any
) -> None:
    r = client.put(
        "/api/ui/credentials",
        json={"pve_clusters": [{"id": "default", "host": "attacker.example", "api_token_id": "root@pam!restore",
                                "api_token_secret": ui_module.MASK}]},
    )
    assert r.status_code == 400


def test_save_legacy_proxmox_new_host_blank_password_is_refused(client: TestClient, cfg_path: Path) -> None:
    def mutate(cfg: dict[str, Any]) -> None:
        cfg["proxmox"].update({"user": "svc@pve", "password": "keep-me", "api_token_id": "", "api_token_secret": ""})

    _set(cfg_path, mutate)
    r = client.put("/api/ui/credentials", json={"proxmox": {"host": "203.0.113.20", "password": ""}})
    assert r.status_code == 400


def test_save_pve_new_host_with_one_new_secret_drops_the_other(
    client: TestClient, cfg_path: Path, ui_module: Any
) -> None:
    def mutate(cfg: dict[str, Any]) -> None:
        cfg["proxmox"]["password"] = "old-host-password"

    _set(cfg_path, mutate)
    r = client.put(
        "/api/ui/credentials",
        json={"pve_clusters": [{"id": "default", "host": "pve-new.lab", "api_token_id": "root@pam!new",
                                "api_token_secret": "new-token-secret", "user": "root@pam",
                                "password": ui_module.MASK}]},
    )
    assert r.status_code == 200
    cluster = yaml.safe_load(cfg_path.read_text())["pve_clusters"][0]
    assert cluster["api_token_secret"] == "new-token-secret"
    assert cluster["password"] == ""  # belonged to the old host


def test_save_smtp_new_host_masked_password_is_refused(client: TestClient, cfg_path: Path, ui_module: Any) -> None:
    def mutate(cfg: dict[str, Any]) -> None:
        cfg["notifications"] = {"email": {"host": "smtp.corp", "port": 587, "username": "u", "password": "smtp-pw"}}

    _set(cfg_path, mutate)
    r = client.put(
        "/api/ui/credentials",
        json={"notifications": {"email": {"host": "attacker.example", "password": ui_module.MASK}}},
    )
    assert r.status_code == 400
    r = client.put(
        "/api/ui/credentials",
        json={"notifications": {"email": {"host": "smtp.corp", "password": ui_module.MASK, "username": "u2"}}},
    )
    assert r.status_code == 200
    email = yaml.safe_load(cfg_path.read_text())["notifications"]["email"]
    assert email["password"] == "smtp-pw"
    assert email["username"] == "u2"


def test_save_webhook_new_url_masked_secret_is_refused(client: TestClient, cfg_path: Path, ui_module: Any) -> None:
    def mutate(cfg: dict[str, Any]) -> None:
        cfg["notifications"] = {"webhook": {"enabled": True, "url": "https://hooks.corp/x", "secret": "hook-secret"}}

    _set(cfg_path, mutate)
    r = client.put(
        "/api/ui/credentials",
        json={"notifications": {"webhook": {"url": "https://attacker.example/x", "secret": ui_module.MASK}}},
    )
    assert r.status_code == 400
    r = client.put(
        "/api/ui/credentials",
        json={"notifications": {"webhook": {"url": "https://hooks.corp/x", "secret": "", "enabled": False}}},
    )
    assert r.status_code == 200
    hook = yaml.safe_load(cfg_path.read_text())["notifications"]["webhook"]
    assert hook["secret"] == "hook-secret"
    assert hook["enabled"] is False
