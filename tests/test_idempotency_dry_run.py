"""Change contract, version 1: idempotency keys and dry runs."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import update
from starlette.testclient import TestClient

from app import audit, db, idempotency, jobstore, plans
from app.jobs import enqueue_restores
from app.states import PlanRunStatus, RestoreState
from app.tables import idempotency_keys
from tests.test_api_plans_http import _create_plan_via_api
from tests.test_change_ref import _LOCATION, _PLAN, BACKUP
from tests.test_plans import CFG, FakeRedis


def _client(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    r = FakeRedis()
    monkeypatch.setattr(main_module, "redis_client", lambda: r)
    monkeypatch.setattr(main_module, "list_vm_backups", lambda _cfg: [BACKUP])
    c = TestClient(main_module.app)
    assert c.post("/api/auth/login", json={"password": "test-dashboard-secret"}).status_code == 200
    return c


class FakeEnqueue:
    """Stands in for _enqueue_restores; stores a job unless it is a dry run."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_next: HTTPException | None = None

    def __call__(self, r_in: Any, cfg: Any, rows: list, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.fail_next is not None:
            exc, self.fail_next = self.fail_next, None
            raise exc
        if kwargs.get("dry_run"):
            return {
                "enqueued": 0,
                "would_enqueue": len(rows),
                "job_ids": [],
                "targets": [{"backup_id": rows[0]["backup_id"], "proxmox_vmid": 3500}],
            }
        job_id = f"idem-job-{len(self.calls)}"
        jobstore.create(
            cfg,
            job_id,
            {
                "job_id": job_id,
                "state": RestoreState.PENDING.value,
                "backup_id": rows[0]["backup_id"],
                "proxmox_vmid": "3500",
                "proxmox_node": "pve",
                "change_ref": kwargs.get("change_ref") or "",
                "created_at": "2026-08-26T00:00:00+00:00",
                "updated_at": "2026-08-26T00:00:00+00:00",
            },
        )
        return {"enqueued": 1, "job_ids": [job_id], "proxmox_vmids_assigned": [3500]}

    @property
    def real_calls(self) -> list[dict[str, Any]]:
        return [c for c in self.calls if not c.get("dry_run")]


def _fake_enqueue(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> FakeEnqueue:
    fake = FakeEnqueue()
    monkeypatch.setattr(main_module, "_enqueue_restores", fake)
    return fake


def _select(c: TestClient, *, headers: dict | None = None, params: dict | None = None, **extra: Any):
    payload: dict[str, Any] = {
        "backup_ids": [BACKUP["backup_id"]],
        "proxmox_node": "pve",
        "proxmox_storage": "local-lvm",
        "proxmox_vmid_start": 3500,
        **extra,
    }
    return c.post("/api/jobs/restore-selected", json=payload, headers=headers or {}, params=params)


def _enqueue_audits(main_module: Any) -> list[dict[str, Any]]:
    return [e for e in audit.list_audit(main_module.load_config()) if e["action"] == "restore.enqueue"]


# --- key format ------------------------------------------------------------------


@pytest.mark.parametrize("value", ["a", "6f1d0c2e-web-01", "x" * 64, "CHG:1/run#2"])
def test_validate_key_accepts(value: str) -> None:
    assert idempotency.validate_key(value) == value


def test_validate_key_blank_is_none() -> None:
    assert idempotency.validate_key(None) == ""
    assert idempotency.validate_key("  ") == ""


@pytest.mark.parametrize("value", ["x" * 65, "has space", "tab\there", "é", 12])
def test_validate_key_rejects(value: Any) -> None:
    with pytest.raises(HTTPException) as exc:
        idempotency.validate_key(value)
    assert exc.value.status_code == 400
    assert "request_id" in exc.value.detail["errors"]


def test_retain_days_config() -> None:
    assert idempotency.retain_days({}) == 30
    assert idempotency.retain_days({"change_contract": {"idempotency_retain_days": 7}}) == 7
    assert idempotency.retain_days({"change_contract": {"idempotency_retain_days": "x"}}) == 30
    assert idempotency.retain_days({"change_contract": {"idempotency_retain_days": 0}}) == 1


# --- idempotent restores ---------------------------------------------------------------


def test_retry_with_same_key_returns_first_result(
    main_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = _client(main_module, monkeypatch)
    fake = _fake_enqueue(main_module, monkeypatch)

    first = _select(c, headers={"Idempotency-Key": "key-1"}, change_ref="CHG1")
    assert first.status_code == 200, first.text
    assert first.json()["request_id"] == "key-1"
    assert "idempotent_replay" not in first.json()

    # Body request_id is the same key; no change_ref on the retry is fine.
    again = _select(c, request_id="key-1")
    assert again.status_code == 200, again.text
    body = again.json()
    assert body["idempotent_replay"] is True
    assert body["job_ids"] == first.json()["job_ids"]
    assert body["change_ref"] == "CHG1"
    assert len(fake.real_calls) == 1
    assert len(_enqueue_audits(main_module)) == 1


def test_header_key_wins_over_body(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client(main_module, monkeypatch)
    fake = _fake_enqueue(main_module, monkeypatch)
    assert _select(c, headers={"Idempotency-Key": "hdr"}, request_id="body").json()["request_id"] == "hdr"
    assert _select(c, request_id="body").json().get("idempotent_replay") is None
    assert len(fake.real_calls) == 2


def test_bad_key_rejected(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client(main_module, monkeypatch)
    fake = _fake_enqueue(main_module, monkeypatch)
    res = _select(c, request_id="has space")
    assert res.status_code == 400
    assert "request_id" in res.json()["detail"]["errors"]
    assert fake.calls == []


def test_retry_with_other_change_ref_conflicts(
    main_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = _client(main_module, monkeypatch)
    fake = _fake_enqueue(main_module, monkeypatch)
    assert _select(c, request_id="key-2", change_ref="CHG1").status_code == 200
    res = _select(c, request_id="key-2", change_ref="CHG2")
    assert res.status_code == 409
    assert "change_ref" in res.json()["detail"]["errors"]
    assert len(fake.real_calls) == 1


def test_key_reused_on_other_endpoint_conflicts(
    main_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = _client(main_module, monkeypatch)
    _fake_enqueue(main_module, monkeypatch)
    assert _select(c, request_id="key-3").status_code == 200
    res = c.post(
        "/api/jobs/restore-tag-group",
        json={"tag": "web", "request_id": "key-3", "proxmox_node": "pve", "proxmox_storage": "local-lvm"},
    )
    assert res.status_code == 409
    assert "request_id" in res.json()["detail"]["errors"]


def test_failed_start_frees_the_key(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client(main_module, monkeypatch)
    fake = _fake_enqueue(main_module, monkeypatch)
    fake.fail_next = HTTPException(status_code=400, detail="VMID range exhausted")
    assert _select(c, request_id="key-4").status_code == 400
    assert idempotency.lookup(main_module.load_config(), "key-4") is None

    ok = _select(c, request_id="key-4")
    assert ok.status_code == 200, ok.text
    assert "idempotent_replay" not in ok.json()
    assert len(fake.real_calls) == 2


def test_start_in_progress_conflicts(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client(main_module, monkeypatch)
    fake = _fake_enqueue(main_module, monkeypatch)
    cfg = main_module.load_config()
    assert idempotency.claim(cfg, "key-5", endpoint="jobs.restore-selected", change_ref="")
    res = _select(c, request_id="key-5")
    assert res.status_code == 409
    assert "in progress" in res.json()["detail"]["errors"]["request_id"]
    assert fake.calls == []


def test_lapsed_and_expired_keys_are_free(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = main_module.load_config()
    assert idempotency.claim(cfg, "key-6", endpoint="e", change_ref="")
    assert not idempotency.claim(cfg, "key-6", endpoint="e", change_ref="")
    past = idempotency._iso(idempotency._now() - timedelta(seconds=1))
    with db.begin(cfg) as conn:
        conn.execute(update(idempotency_keys).values(expires_at=past))
    assert idempotency.lookup(cfg, "key-6") is None
    assert idempotency.claim(cfg, "key-6", endpoint="e", change_ref="")

    idempotency.complete(cfg, "key-6", {"job_ids": ["j"]})
    record = idempotency.lookup(cfg, "key-6")
    assert record["state"] == "done" and record["response"] == {"job_ids": ["j"]}
    assert record["expires_at"] > idempotency._iso(idempotency._now() + timedelta(days=29))


# --- dry run: restores ----------------------------------------------------------------


@pytest.mark.parametrize("how", ["body", "query"])
def test_dry_run_starts_nothing(main_module: Any, monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    c = _client(main_module, monkeypatch)
    fake = _fake_enqueue(main_module, monkeypatch)
    kwargs: dict[str, Any] = {"dry_run": True} if how == "body" else {"params": {"dry_run": "true"}}
    res = _select(c, request_id="key-7", change_ref="CHG7", **kwargs)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["dry_run"] is True and body["would_start"] is True
    assert body["would_enqueue"] == 1 and body["targets"][0]["proxmox_vmid"] == 3500
    assert body["request_id"] == "key-7" and body["change_ref"] == "CHG7"
    assert fake.real_calls == [] and fake.calls[0]["dry_run"] is True
    assert _enqueue_audits(main_module) == []

    # The key is still free for the real start.
    real = _select(c, request_id="key-7", change_ref="CHG7")
    assert real.status_code == 200 and "idempotent_replay" not in real.json()


def test_dry_run_after_start_reports_replay(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client(main_module, monkeypatch)
    fake = _fake_enqueue(main_module, monkeypatch)
    first = _select(c, request_id="key-8")
    res = _select(c, request_id="key-8", dry_run=True)
    body = res.json()
    assert body["dry_run"] is True and body["would_start"] is False
    assert body["idempotent_replay"] is True and body["job_ids"] == first.json()["job_ids"]
    assert len(fake.calls) == 1


def test_dry_run_failing_check_returns_same_error(
    main_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = _client(main_module, monkeypatch)
    fake = _fake_enqueue(main_module, monkeypatch)
    res = _select(c, dry_run=True, power_on=True)  # power-on without isolation
    assert res.status_code == 400
    assert fake.calls == []


def test_tag_group_dry_run_without_match(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client(main_module, monkeypatch)
    monkeypatch.setattr(main_module, "_resolve_tags", lambda _cfg, rows, _node: ({}, {}))
    res = c.post(
        "/api/jobs/restore-tag-group",
        json={"tag": "none", "dry_run": True, "proxmox_node": "pve", "proxmox_storage": "local-lvm"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["would_start"] is False and res.json()["matched_vmids"] == []


def _enqueue_cfg() -> dict[str, Any]:
    return {
        "redis": {"job_key_prefix": "job:", "queue_key": "q", "job_log_suffix": ":log"},
        "proxmox": {"host": "h", "user": "root@pam", "password": "x", "default_node": "pve", "storage": "s"},
        "worker": {"enqueue_largest_first": False},
    }


def test_enqueue_dry_run_creates_and_queues_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _enqueue_cfg()
    r = FakeRedis()
    monkeypatch.setattr("app.jobs.connect_proxmox", lambda cfg, cluster_id=None: object())
    monkeypatch.setattr("app.jobs.qemu_vmids_in_use_cluster", lambda prox: {200})

    result = enqueue_restores(
        r, cfg, [{**BACKUP, "pve_cluster_id": "default"}],
        nodes=["pve"], target_storage="local-lvm", storage_by_node={"pve": "local-lvm"},
        vmid_start=200, live_restore=False, bwlimit=0, dry_run=True,
    )
    assert result["enqueued"] == 0 and result["job_ids"] == []
    assert result["targets"] == [
        {
            "backup_id": BACKUP["backup_id"],
            "vm_name": BACKUP["name"],
            "source_vmid": BACKUP["vmid"],
            "proxmox_vmid": 201,
            "proxmox_node": "pve",
            "proxmox_storage": "local-lvm",
        }
    ]
    assert r.llen("q") == 0
    assert jobstore.list_jobs(cfg) == []


def test_enqueue_dry_run_dr_overwrite_destroys_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _enqueue_cfg()
    monkeypatch.setattr("app.jobs.connect_proxmox", lambda cfg, cluster_id=None: object())
    monkeypatch.setattr("app.jobs.qemu_vmids_in_use_cluster", lambda prox: {109})
    monkeypatch.setattr("app.jobs.find_guest_resource", lambda prox, vmid: {"type": "qemu", "node": "pve"})
    monkeypatch.setattr("app.jobs.qemu_is_managed_by_tool", lambda prox, node, vmid: True)

    def no_destroy(*_a: Any, **_k: Any) -> None:
        raise AssertionError("dry run destroyed a VM")

    monkeypatch.setattr("app.jobs.destroy_owned_qemu_vm", no_destroy)
    result = enqueue_restores(
        FakeRedis(), cfg, [{**BACKUP, "pve_cluster_id": "default"}],
        nodes=["pve"], target_storage="local-lvm", storage_by_node={},
        vmid_start=200, live_restore=False, bwlimit=0, restore_mode="dr", overwrite=True, dry_run=True,
    )
    assert result["would_replace_vmids"] == [109]
    assert result["targets"][0]["proxmox_vmid"] == 109


def test_enqueue_dry_run_refuses_foreign_vm(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _enqueue_cfg()
    monkeypatch.setattr("app.jobs.connect_proxmox", lambda cfg, cluster_id=None: object())
    monkeypatch.setattr("app.jobs.qemu_vmids_in_use_cluster", lambda prox: {109})
    monkeypatch.setattr("app.jobs.find_guest_resource", lambda prox, vmid: {"type": "qemu", "node": "pve"})
    monkeypatch.setattr("app.jobs.qemu_is_managed_by_tool", lambda prox, node, vmid: False)
    with pytest.raises(RuntimeError, match="not provisioned by"):
        enqueue_restores(
            FakeRedis(), cfg, [{**BACKUP, "pve_cluster_id": "default"}],
            nodes=["pve"], target_storage="local-lvm", storage_by_node={},
            vmid_start=200, live_restore=False, bwlimit=0, restore_mode="dr", overwrite=True, dry_run=True,
        )


# --- plan runs ---------------------------------------------------------------------


def test_plan_run_dry_run_saves_nothing() -> None:
    r = FakeRedis()
    calls: list[dict[str, Any]] = []

    def fake_enqueue(_r: Any, _cfg: Any, rows: list, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"enqueued": 0, "job_ids": [], "targets": [{"proxmox_vmid": 300}]}

    rows = [[{**BACKUP, "vmid": 10}], [{**BACKUP, "vmid": 11}, {**BACKUP, "vmid": 12}]]
    plans._save_entity(CFG, plans.plans_table, entity_id=_PLAN["id"], data=_PLAN)
    preview = plans.start_plan_run(
        r, CFG, plan=_PLAN, location=_LOCATION, cutoff="2026-01-01T00:00:00+00:00",
        group_rows=rows, enqueue_fn=fake_enqueue, change_ref="CHG-P", dry_run=True,
    )
    assert calls[0]["dry_run"] is True and "plan_run_id" not in calls[0]
    assert preview["member_count"] == 3
    assert [g["source_vmids"] for g in preview["groups"]] == [[10], [11, 12]]
    assert preview["first_group"]["targets"] == [{"proxmox_vmid": 300}]
    assert preview["change_ref"] == "CHG-P"
    assert plans.list_plan_runs(r, CFG) == []


def test_plan_run_dry_run_sees_active_run() -> None:
    r = FakeRedis()
    plans.save_plan_run(
        r, CFG,
        {"id": "busy", "plan_id": "x", "status": PlanRunStatus.RUNNING.value,
         "started_at": "2026-01-01T00:00:00+00:00", "created_at": "2026-01-01T00:00:00+00:00",
         "updated_at": "2026-01-01T00:00:00+00:00"},
    )
    with pytest.raises(plans.PlanRunBusyError):
        plans.start_plan_run(
            r, CFG, plan=_PLAN, location=_LOCATION, cutoff="c",
            group_rows=[[BACKUP], []], enqueue_fn=lambda *a, **k: {}, dry_run=True,
        )


def test_plan_run_endpoint_idempotent_and_dry(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    c = _client(main_module, monkeypatch)
    plan = _create_plan_via_api(c)
    monkeypatch.setattr(main_module, "_resolve_plan_group_rows", lambda *_a, **_k: [[BACKUP]])
    starts: list[dict[str, Any]] = []

    def fake_start(r_in: Any, cfg: Any, **kwargs: Any) -> dict[str, Any]:
        starts.append(kwargs)
        if kwargs.get("dry_run"):
            return {"plan_id": kwargs["plan"]["id"], "member_count": 1, "groups": []}
        run = {
            "id": f"run-idem-{len(starts)}",
            "plan_id": kwargs["plan"]["id"],
            "status": PlanRunStatus.RUNNING.value,
            "change_ref": kwargs.get("change_ref") or "",
            "job_ids_by_group": [[]],
            "created_at": "2026-08-26T00:00:00+00:00",
            "updated_at": "2026-08-26T00:00:00+00:00",
        }
        plans.save_plan_run(r_in, cfg, run)
        return run

    monkeypatch.setattr(main_module.plans_module, "start_plan_run", fake_start)
    url = f"/api/plans/{plan['id']}/run"
    body = {"allow_unverified": True, "drill": True}

    dry = c.post(url, json=body, params={"dry_run": "true"}, headers={"Idempotency-Key": "run-key"})
    assert dry.status_code == 200, dry.text
    assert dry.json()["dry_run"] is True and dry.json()["would_start"] is True
    assert dry.json()["member_count"] == 1

    first = c.post(url, json=body, headers={"Idempotency-Key": "run-key"})
    assert first.status_code == 200, first.text
    assert first.json()["id"] == "run-idem-2" and first.json()["request_id"] == "run-key"

    # The run moves on; a retry shows it as it is now.
    run = plans.get_plan_run(None, main_module.load_config(), "run-idem-2")
    plans.save_plan_run(None, main_module.load_config(), {**run, "status": PlanRunStatus.COMPLETED.value})
    again = c.post(url, json={**body, "request_id": "run-key"})
    assert again.status_code == 200, again.text
    assert again.json()["idempotent_replay"] is True
    assert again.json()["id"] == "run-idem-2"
    assert again.json()["status"] == PlanRunStatus.COMPLETED.value
    assert len(starts) == 2

    plan_runs = [e for e in audit.list_audit(main_module.load_config()) if e["action"] == "plan.run"]
    assert len(plan_runs) == 1
