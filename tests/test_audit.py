"""Audit log in the SQL store."""

from __future__ import annotations

from typing import Any

from app import audit

CFG: dict[str, Any] = {"worker": {"audit_retain": 3}}


def test_append_and_list_audit() -> None:
    e1 = audit.append_audit(CFG, action="restore.enqueue", actor="ui", detail={"n": 1})
    e2 = audit.append_audit(CFG, action="plan.run", actor="token:ops", detail={"plan_id": "p1"})
    assert e1["action"] == "restore.enqueue"
    assert e2["actor"] == "token:ops"

    items = audit.list_audit(CFG, limit=10)
    assert len(items) == 2
    assert items[0] == e2
    assert items[1] == e1


def test_audit_retain_trims(monkeypatch: Any) -> None:
    monkeypatch.setattr(audit, "_audit_retain", lambda _cfg: 3)
    for i in range(5):
        audit.append_audit(CFG, action=f"act.{i}", detail={"i": i})
    items = audit.list_audit(CFG, limit=10)
    assert [x["action"] for x in items] == ["act.4", "act.3", "act.2"]
    assert [x["detail"] for x in items] == [{"i": 4}, {"i": 3}, {"i": 2}]


def test_audit_paging() -> None:
    for i in range(4):
        audit.append_audit(CFG, action=f"act.{i}")
    page = audit.list_audit(CFG, limit=2, offset=1)
    assert [x["action"] for x in page] == ["act.2", "act.1"]


def test_operator_action_is_audited_and_listed(
    main_module: Any, ui_module: Any, tmp_path: Any, monkeypatch: Any
) -> None:
    """An action through the API lands in the SQL audit log and /api/audit returns it."""
    import yaml
    from fastapi.testclient import TestClient

    cfg = ui_module.load_yaml()
    cfg.setdefault("ui", {})["api_tokens"] = [
        {"name": "ops", "token": "test-operator-token", "role": "operator"}
    ]
    path = tmp_path / "cfg.yaml"
    path.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(ui_module, "CONFIG_PATH", path)
    monkeypatch.setattr(main_module, "redis_client", lambda: object())
    monkeypatch.setattr(
        "app.job_hygiene.purge_terminal_jobs", lambda r, cfg, **kw: {"deleted": 2, "scanned": 2}
    )
    audit.append_audit(main_module.load_config(), action="older")

    client = TestClient(main_module.app)
    auth = {"Authorization": "Bearer test-operator-token"}
    resp = client.post("/api/jobs/purge", json={}, headers=auth)
    assert resp.status_code == 200, resp.text
    resp = client.get("/api/audit", headers=auth)
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    assert [x["action"] for x in items] == ["jobs.purge", "older"]
    assert items[0]["detail"]["deleted"] == 2
    assert "ops" in items[0]["actor"]
