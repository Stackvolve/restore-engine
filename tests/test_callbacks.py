"""Change contract, version 1: signed completion callbacks."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import timedelta
from typing import Any

import pytest
import requests
from starlette.testclient import TestClient

from app import audit, callbacks, jobstore, plans
from app.change_contract import contract_info
from app.states import PlanRunStatus, RestoreState
from tests.test_api_plans_http import _create_plan_via_api
from tests.test_change_ref import BACKUP
from tests.test_plans import CFG, FakeRedis

SECRET = "s" * 40  # test value
URL = "https://gw.example.com/hooks/restore?token=abc123"


def _cfg(base: dict[str, Any] | None = None, **cb: Any) -> dict[str, Any]:
    settings = {"allowed_hosts": ["gw.example.com"], "secret": SECRET, **cb}
    return {**(base or CFG), "change_contract": {"callbacks": settings}}


class FakePost:
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url: str, **kwargs: Any) -> Any:
        self.calls.append({"url": url, **kwargs})
        answer = self.answers.pop(0) if self.answers else 200
        if isinstance(answer, Exception):
            raise answer

        class Resp:
            status_code = answer

        return Resp()


def _verify(headers: dict[str, str], body: bytes, secret: str) -> bool:
    """The receiver check from docs/CHANGE_CONTRACT.md."""
    parts = dict(p.split("=", 1) for p in headers["X-RestoreEngine-Signature"].split(","))
    expected = hmac.new(secret.encode(), parts["t"].encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(parts["v1"], expected)


def _job(cfg: dict[str, Any], job_id: str, state: str = RestoreState.PENDING.value) -> None:
    jobstore.create(
        cfg,
        job_id,
        {
            "job_id": job_id,
            "state": state,
            "backup_id": "b1",
            "vm_name": "vm-1",
            "source_vmid": "100",
            "proxmox_vmid": "3500",
            "proxmox_node": "pve",
            "change_ref": "CHG1",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        },
    )


def _row(cfg: dict[str, Any], kind: str, target_id: str) -> dict[str, Any]:
    from sqlalchemy import select

    from app import db
    from app.tables import callbacks as table

    with db.engine(cfg).connect() as conn:
        row = conn.execute(
            select(table).where(table.c.kind == kind, table.c.target_id == target_id)
        ).mappings().first()
    return dict(row)


# --- configuration and URL checks ---------------------------------------------------


def test_off_without_settings() -> None:
    assert not callbacks.enabled(CFG)
    with pytest.raises(callbacks.CallbackError, match="not enabled"):
        callbacks.validate_url(CFG, URL)


def test_short_secret_keeps_callbacks_off() -> None:
    cfg = _cfg(secret="short")
    assert not callbacks.enabled(cfg) and callbacks.misconfigured(cfg)


def test_secret_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(callbacks.SECRET_ENV, "e" * 32)
    assert callbacks.enabled(_cfg(secret=""))


@pytest.mark.parametrize(
    "url",
    [
        URL,
        "https://GW.example.com/x",
        "https://gw.example.com:443/x",
    ],
)
def test_allowed_urls(url: str) -> None:
    assert callbacks.validate_url(_cfg(), url) == url


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("http://gw.example.com/x", "https"),
        ("https://user:pw@gw.example.com/x", "credentials"),
        ("https://gw.example.com/x#frag", "fragment"),
        ("https://other.example.com/x", "not in"),
        ("https://gw.example.com:8443/x", "not in"),
        ("https://gw.example.com.evil.net/x", "not in"),
        ("https://10.0.0.1/x", "not in"),
        ("https:// gw.example.com/x", "valid URL"),
        ("ftp://gw.example.com/x", "https"),
        ("", "valid URL"),
    ],
)
def test_refused_urls(url: str, message: str) -> None:
    with pytest.raises(callbacks.CallbackError, match=message):
        callbacks.validate_url(_cfg(), url)


def test_port_and_wildcard_entries() -> None:
    cfg = _cfg(allowed_hosts="gw.example.com:8443, *.hooks.example.com")
    assert callbacks.validate_url(cfg, "https://gw.example.com:8443/x")
    assert callbacks.validate_url(cfg, "https://a.hooks.example.com/x")
    for bad in ("https://gw.example.com/x", "https://hooks.example.com/x"):
        with pytest.raises(callbacks.CallbackError):
            callbacks.validate_url(cfg, bad)


def test_http_only_when_allowed() -> None:
    assert callbacks.validate_url(_cfg(allow_http=True), "http://gw.example.com/x")


def test_contract_lists_callbacks_only_when_on() -> None:
    assert "completion_callback" not in contract_info(CFG)["features"]
    assert "completion_callback" in contract_info(_cfg())["features"]


# --- delivery -------------------------------------------------------------------------


def test_job_callback_end_to_end() -> None:
    cfg = _cfg()
    _job(cfg, "cb-job-1")
    callbacks.register(cfg, "job", ["cb-job-1"], URL)
    assert callbacks.sweep(cfg) == 0  # still running
    post = FakePost(200)
    assert callbacks.deliver_due(cfg, post=post) == {}

    jobstore.update_fields(cfg, "cb-job-1", {"state": RestoreState.COMPLETED.value})
    assert callbacks.sweep(cfg) == 1
    assert callbacks.deliver_due(cfg, post=post) == {"delivered": 1}

    call = post.calls[0]
    assert call["url"] == URL and call["allow_redirects"] is False and call["verify"] is True
    headers, body = call["headers"], call["data"]
    assert _verify(headers, body, SECRET)
    assert headers["X-RestoreEngine-Event"] == "job.finished"
    message = json.loads(body)
    assert message["event"] == "job.finished" and message["attempt"] == 1
    assert message["delivery_id"] == headers["X-RestoreEngine-Delivery"]
    assert message["job"]["job_id"] == "cb-job-1"
    assert message["job"]["state"] == "COMPLETED" and message["job"]["change_ref"] == "CHG1"
    assert "callback" not in message["job"]

    assert callbacks.status_for(cfg, "job", ["cb-job-1"]) == {
        "cb-job-1": {"host": "gw.example.com", "status": "delivered", "attempts": 1}
    }
    assert any("Callback delivered" in line for line in jobstore.read_log(cfg, "cb-job-1"))
    # Delivered once only.
    assert callbacks.run_once(cfg, post=post) == {}
    assert len(post.calls) == 1


def test_retries_keep_the_delivery_id() -> None:
    cfg = _cfg()
    _job(cfg, "cb-job-2", RestoreState.FAILED.value)
    callbacks.register(cfg, "job", ["cb-job-2"], URL)
    callbacks.sweep(cfg)
    post = FakePost(503, requests.ConnectionError("down"), 200)

    assert callbacks.deliver_due(cfg, post=post) == {"retry": 1}
    row = _row(cfg, "job", "cb-job-2")
    assert row["status"] == "pending" and row["attempts"] == 1
    assert callbacks.deliver_due(cfg, post=post) == {}  # not due yet

    later = callbacks._now() + timedelta(seconds=31)
    assert callbacks.deliver_due(cfg, post=post, now=later) == {"retry": 1}
    assert callbacks.deliver_due(cfg, post=post, now=later + timedelta(seconds=61)) == {"delivered": 1}
    ids = {c["headers"]["X-RestoreEngine-Delivery"] for c in post.calls}
    attempts = [json.loads(c["data"])["attempt"] for c in post.calls]
    assert len(ids) == 1 and attempts == [1, 2, 3]


def test_client_error_is_not_retried() -> None:
    cfg = _cfg()
    _job(cfg, "cb-job-3", RestoreState.COMPLETED.value)
    callbacks.register(cfg, "job", ["cb-job-3"], URL)
    callbacks.sweep(cfg)
    assert callbacks.deliver_due(cfg, post=FakePost(302)) == {"failed": 1}
    assert _row(cfg, "job", "cb-job-3")["last_result"] == "HTTP 302"


def test_gives_up_after_seven_attempts() -> None:
    cfg = _cfg()
    _job(cfg, "cb-job-4", RestoreState.COMPLETED.value)
    callbacks.register(cfg, "job", ["cb-job-4"], URL)
    callbacks.sweep(cfg)
    post = FakePost(*([500] * 10))
    when = callbacks._now()
    outcomes = []
    for _ in range(7):
        outcomes.append(callbacks.deliver_due(cfg, post=post, now=when))
        when += timedelta(hours=1)
    assert outcomes[-1] == {"failed": 1}
    assert len(post.calls) == 7
    assert callbacks.deliver_due(cfg, post=post, now=when) == {}


def test_allowlist_is_checked_again_at_send_time() -> None:
    cfg = _cfg()
    _job(cfg, "cb-job-5", RestoreState.COMPLETED.value)
    callbacks.register(cfg, "job", ["cb-job-5"], URL)
    callbacks.sweep(cfg)
    post = FakePost(200)
    narrowed = _cfg(allowed_hosts=["other.example.com"])
    assert callbacks.deliver_due(narrowed, post=post) == {"failed": 1}
    assert post.calls == []


def test_gone_job_fails_in_sweep() -> None:
    cfg = _cfg()
    callbacks.register(cfg, "job", ["missing-job"], URL)
    assert callbacks.sweep(cfg) == 0
    assert _row(cfg, "job", "missing-job")["status"] == "failed"


def test_lapsed_send_is_picked_up_again() -> None:
    cfg = _cfg()
    _job(cfg, "cb-job-6", RestoreState.COMPLETED.value)
    callbacks.register(cfg, "job", ["cb-job-6"], URL)
    callbacks.sweep(cfg)
    now = callbacks._now()
    assert len(callbacks._claim_due(cfg, now, 10)) == 1  # a sender took it, then died
    assert callbacks._claim_due(cfg, now, 10) == []  # leased
    assert callbacks.deliver_due(cfg, post=FakePost(200), now=now + timedelta(seconds=61)) == {"delivered": 1}


def _run(cfg: dict[str, Any], run_id: str, **extra: Any) -> None:
    plans.save_plan_run(
        FakeRedis(),
        cfg,
        {
            "id": run_id,
            "plan_id": "plan-x",
            "plan_name": "P",
            "status": PlanRunStatus.RUNNING.value,
            "change_ref": "CHG9",
            "job_ids_by_group": [[]],
            "started_at": "2026-01-01T00:00:00+00:00",
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
            **extra,
        },
    )


def test_plan_run_callback_carries_report_id() -> None:
    cfg = _cfg()
    _run(cfg, "cb-run-1")
    callbacks.register(cfg, "plan_run", ["cb-run-1"], URL)
    assert callbacks.sweep(cfg) == 0

    finished = callbacks._iso(callbacks._now())
    _run(cfg, "cb-run-1", status=PlanRunStatus.COMPLETED.value, finished_at=finished)
    assert callbacks.sweep(cfg) == 0  # waits for the report
    _run(cfg, "cb-run-1", status=PlanRunStatus.COMPLETED.value, finished_at=finished, report_id="rep-1")
    assert callbacks.sweep(cfg) == 1

    post = FakePost(204)
    assert callbacks.deliver_due(cfg, post=post) == {"delivered": 1}
    message = json.loads(post.calls[0]["data"])
    assert message["event"] == "plan_run.finished" and message["report_id"] == "rep-1"
    assert message["plan_run"]["id"] == "cb-run-1" and message["plan_run"]["change_ref"] == "CHG9"
    assert "callback" not in message["plan_run"]
    assert plans.aggregate_plan_run(None, cfg, plans.get_plan_run(None, cfg, "cb-run-1"))["callback"] == {
        "host": "gw.example.com", "status": "delivered", "attempts": 1,
    }


def test_plan_run_without_report_goes_after_grace() -> None:
    cfg = _cfg()
    old = callbacks._iso(callbacks._now() - timedelta(minutes=5))
    _run(cfg, "cb-run-2", status=PlanRunStatus.FAILED.value, finished_at=old)
    callbacks.register(cfg, "plan_run", ["cb-run-2"], URL)
    assert callbacks.sweep(cfg) == 1


def test_prune_drops_old_finished_rows() -> None:
    cfg = _cfg()
    callbacks.register(cfg, "job", ["gone-1"], URL)
    callbacks.sweep(cfg)  # -> failed
    assert callbacks.prune(cfg) == 0
    assert callbacks.prune(cfg, now=callbacks._now() + timedelta(days=31)) == 1


# --- HTTP -------------------------------------------------------------------------------


@pytest.fixture
def http(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, dict[str, Any], list]:
    base = main_module.load_config()
    cfg = _cfg(base)
    monkeypatch.setattr(main_module, "load_config", lambda: cfg)
    monkeypatch.setattr(main_module, "redis_client", lambda: FakeRedis())
    monkeypatch.setattr(main_module, "list_vm_backups", lambda _cfg: [BACKUP])
    calls: list[dict[str, Any]] = []

    def fake_enqueue(r_in: Any, cfg_in: Any, rows: list, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        if kwargs.get("dry_run"):
            return {"enqueued": 0, "job_ids": [], "targets": []}
        _job(cfg_in, f"http-cb-{len(calls)}")
        return {"enqueued": 1, "job_ids": [f"http-cb-{len(calls)}"]}

    monkeypatch.setattr(main_module, "_enqueue_restores", fake_enqueue)
    c = TestClient(main_module.app)
    assert c.post("/api/auth/login", json={"password": "test-dashboard-secret"}).status_code == 200
    return c, cfg, calls


def _select(c: TestClient, **extra: Any):
    return c.post(
        "/api/jobs/restore-selected",
        json={
            "backup_ids": [BACKUP["backup_id"]],
            "proxmox_node": "pve",
            "proxmox_storage": "local-lvm",
            **extra,
        },
    )


def test_start_registers_callback_without_exposing_url(http: Any, main_module: Any) -> None:
    c, cfg, calls = http
    res = _select(c, callback_url=URL)
    assert res.status_code == 200, res.text
    assert res.json()["callback"] == {"host": "gw.example.com", "status": "waiting"}
    job_id = res.json()["job_ids"][0]

    detail = c.get(f"/api/jobs/{job_id}")
    assert detail.json()["callback"] == {"host": "gw.example.com", "status": "waiting", "attempts": 0}
    for text in (res.text, detail.text, c.get("/api/jobs").text, c.get("/api/audit").text):
        assert "token=abc123" not in text
    entries = [e for e in audit.list_audit(cfg) if e["action"] == "restore.enqueue"]
    assert entries[0]["detail"]["callback_host"] == "gw.example.com"
    assert _row(cfg, "job", job_id)["url"] == URL


def test_bad_callback_url_refused_before_enqueue(http: Any) -> None:
    c, _cfg_, calls = http
    res = _select(c, callback_url="https://intranet.local/x")
    assert res.status_code == 400
    assert "callback_url" in res.json()["detail"]["errors"]
    assert calls == []


def test_callbacks_off_refuses_callback_url(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main_module, "redis_client", lambda: FakeRedis())
    monkeypatch.setattr(main_module, "list_vm_backups", lambda _cfg: [BACKUP])
    c = TestClient(main_module.app)
    assert c.post("/api/auth/login", json={"password": "test-dashboard-secret"}).status_code == 200
    res = _select(c, callback_url=URL)
    assert res.status_code == 400
    assert "not enabled" in res.json()["detail"]["errors"]["callback_url"]


def test_dry_run_checks_url_and_registers_nothing(http: Any) -> None:
    c, cfg, _calls = http
    res = _select(c, callback_url=URL, dry_run=True)
    assert res.status_code == 200, res.text
    assert res.json()["callback_host"] == "gw.example.com"
    assert callbacks.sweep(cfg) == 0
    assert callbacks.deliver_due(cfg, post=FakePost()) == {}


def test_plan_run_registers_callback(http: Any, main_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    c, cfg, _calls = http
    plan = _create_plan_via_api(c)
    monkeypatch.setattr(main_module, "_resolve_plan_group_rows", lambda *_a, **_k: [[BACKUP]])

    def fake_start(r_in: Any, cfg_in: Any, **kwargs: Any) -> dict[str, Any]:
        run = {
            "id": "run-cb-1",
            "plan_id": kwargs["plan"]["id"],
            "status": PlanRunStatus.RUNNING.value,
            "job_ids_by_group": [[]],
            "started_at": "2026-08-26T00:00:00+00:00",
            "created_at": "2026-08-26T00:00:00+00:00",
            "updated_at": "2026-08-26T00:00:00+00:00",
        }
        plans.save_plan_run(r_in, cfg_in, run)
        return run

    monkeypatch.setattr(main_module.plans_module, "start_plan_run", fake_start)
    res = c.post(
        f"/api/plans/{plan['id']}/run",
        json={"allow_unverified": True, "drill": True, "callback_url": URL},
    )
    assert res.status_code == 200, res.text
    assert res.json()["callback"]["status"] == "waiting"
    assert "token=abc123" not in res.text
    assert c.get("/api/plan-runs/run-cb-1").json()["callback"]["host"] == "gw.example.com"


def test_version_lists_callbacks_when_on(http: Any) -> None:
    c, _cfg_, _calls = http
    assert "completion_callback" in c.get("/version").json()["change_contract"]["features"]
