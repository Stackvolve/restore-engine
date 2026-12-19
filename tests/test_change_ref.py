"""Change contract, version 1: change references on jobs, plan runs and reports."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException
from starlette.testclient import TestClient

from app import audit, jobstore, plans
from app.change_contract import contract_info, validate_change_ref
from app.jobs import enqueue_restores
from app.reports import render_run_report
from app.states import PlanRunStatus, RestoreState
from tests.test_api_plans_http import _create_plan_via_api
from tests.test_plans import CFG, FakeRedis

BACKUP = {
    "backup_id": "main|vm/109/2026-08-07T10:00:00Z",
    "vmid": 109,
    "name": "vm-109",
    "timestamp": "2026-08-07T10:00:00Z",
    "pve_storage": "pbs-main",
    "voltail": "vm/109/2026-08-07T10:00:00Z",
    "source_id": "main",
    "size_bytes": 1000,
}


def _client(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, FakeRedis]:
    r = FakeRedis()
    monkeypatch.setattr(main_module, "redis_client", lambda: r)
    c = TestClient(main_module.app)
    assert c.post("/api/auth/login", json={"password": "test-dashboard-secret"}).status_code == 200
    return c, r


def _capture_enqueue(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Replace _enqueue_restores with a fake that stores the job like the real one."""
    calls: list[dict[str, Any]] = []

    def fake_enqueue(r_in: Any, cfg: Any, rows: list, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        job_id = f"cr-job-{len(calls)}"
        jobstore.create(
            cfg,
            job_id,
            {
                "job_id": job_id,
                "state": RestoreState.PENDING.value,
                "backup_id": rows[0]["backup_id"],
                "vm_name": rows[0]["name"],
                "source_vmid": str(rows[0]["vmid"]),
                "proxmox_vmid": "3500",
                "proxmox_node": "pve",
                "proxmox_storage": "local-lvm",
                "change_ref": kwargs.get("change_ref") or "",
                "created_at": "2026-08-26T00:00:00+00:00",
                "updated_at": "2026-08-26T00:00:00+00:00",
            },
        )
        return {"enqueued": 1, "job_ids": [job_id], "proxmox_vmids_assigned": [3500]}

    monkeypatch.setattr(main_module, "_enqueue_restores", fake_enqueue)
    return calls


def _restore_selected(c: TestClient, *, body_ref: str | None = None, headers: dict | None = None):
    payload: dict[str, Any] = {
        "backup_ids": [BACKUP["backup_id"]],
        "proxmox_node": "pve",
        "proxmox_storage": "local-lvm",
        "proxmox_vmid_start": 3500,
    }
    if body_ref is not None:
        payload["change_ref"] = body_ref
    return c.post("/api/jobs/restore-selected", json=payload, headers=headers or {})


# --- validation ---------------------------------------------------------------


@pytest.mark.parametrize("value", ["CHG0012345", "JIRA:OPS-42", "a", "x" * 128, "ops/2026#7_v1.2"])
def test_validate_accepts_contract_format(value: str) -> None:
    assert validate_change_ref(value) == value


def test_validate_blank_means_no_reference() -> None:
    assert validate_change_ref(None) == ""
    assert validate_change_ref("   ") == ""
    assert validate_change_ref(" CHG1 ") == "CHG1"


@pytest.mark.parametrize("value", ["-CHG", "CHG 1", "x" * 129, "chg;rm", "<b>"])
def test_validate_rejects_bad_format(value: str) -> None:
    with pytest.raises(HTTPException) as exc:
        validate_change_ref(value)
    assert exc.value.status_code == 400
    assert "change_ref" in exc.value.detail["errors"]


def test_contract_info() -> None:
    assert contract_info() == {"version": 1, "features": ["change_ref", "idempotency_key", "dry_run"]}


def test_version_endpoint_advertises_contract(main_module: Any) -> None:
    res = TestClient(main_module.app).get("/version")
    assert res.status_code == 200
    assert res.json()["change_contract"] == {"version": 1, "features": ["change_ref", "idempotency_key", "dry_run"]}


# --- restore-selected ---------------------------------------------------------


def test_restore_selected_stores_body_ref_and_filters(
    main_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    c, _r = _client(main_module, monkeypatch)
    monkeypatch.setattr(main_module, "list_vm_backups", lambda _cfg: [BACKUP])
    calls = _capture_enqueue(main_module, monkeypatch)

    res = _restore_selected(c, body_ref="CHG0012345")
    assert res.status_code == 200, res.text
    assert res.json()["change_ref"] == "CHG0012345"
    assert calls[0]["change_ref"] == "CHG0012345"
    job_id = res.json()["job_ids"][0]
    assert c.get(f"/api/jobs/{job_id}").json()["change_ref"] == "CHG0012345"

    # A second job without a reference stays out of the filtered list.
    plain = _restore_selected(c)
    assert plain.status_code == 200, plain.text
    assert plain.json()["change_ref"] == ""

    listed = c.get("/api/jobs", params={"change_ref": "CHG0012345"})
    assert listed.status_code == 200, listed.text
    assert [j["job_id"] for j in listed.json()["items"]] == [job_id]

    entries = audit.list_audit(main_module.load_config())
    enqueue_entries = [e for e in entries if e["action"] == "restore.enqueue"]
    assert any(e["detail"].get("change_ref") == "CHG0012345" for e in enqueue_entries)


def test_header_wins_over_body(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    c, _r = _client(main_module, monkeypatch)
    monkeypatch.setattr(main_module, "list_vm_backups", lambda _cfg: [BACKUP])
    calls = _capture_enqueue(main_module, monkeypatch)

    res = _restore_selected(c, body_ref="CHG-BODY", headers={"X-Change-Ref": "CHG-HEADER"})
    assert res.status_code == 200, res.text
    assert res.json()["change_ref"] == "CHG-HEADER"
    assert calls[0]["change_ref"] == "CHG-HEADER"


@pytest.mark.parametrize(
    ("body_ref", "headers"),
    [("bad ref", None), ("x" * 129, None), (None, {"X-Change-Ref": "-bad"})],
)
def test_bad_ref_rejected_before_enqueue(
    main_module: Any, monkeypatch: pytest.MonkeyPatch, body_ref: str | None, headers: dict | None
) -> None:
    c, _r = _client(main_module, monkeypatch)
    monkeypatch.setattr(main_module, "list_vm_backups", lambda _cfg: [BACKUP])
    calls = _capture_enqueue(main_module, monkeypatch)

    res = _restore_selected(c, body_ref=body_ref, headers=headers)
    assert res.status_code == 400, res.text
    assert "change_ref" in res.json()["detail"]["errors"]
    assert calls == []


# --- restore-tag-group --------------------------------------------------------


def test_tag_group_passes_ref_and_writes_audit(
    main_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    c, _r = _client(main_module, monkeypatch)
    monkeypatch.setattr(main_module, "list_vm_backups", lambda _cfg: [BACKUP])
    monkeypatch.setattr(
        main_module, "_resolve_tags", lambda _cfg, rows, _node: ({rows[0]["backup_id"]: ["web"]}, {})
    )
    calls = _capture_enqueue(main_module, monkeypatch)

    res = c.post(
        "/api/jobs/restore-tag-group",
        json={
            "tag": "web",
            "change_ref": "CHG-TAG-1",
            "proxmox_node": "pve",
            "proxmox_storage": "local-lvm",
            "proxmox_vmid_start": 3500,
        },
    )
    assert res.status_code == 200, res.text
    assert res.json()["change_ref"] == "CHG-TAG-1"
    assert calls[0]["change_ref"] == "CHG-TAG-1"

    entries = audit.list_audit(main_module.load_config())
    tag_entries = [e for e in entries if e["action"] == "restore.enqueue" and e["detail"].get("tag") == "web"]
    assert tag_entries and tag_entries[0]["detail"]["change_ref"] == "CHG-TAG-1"


# --- real enqueue ---------------------------------------------------------------


def test_enqueue_restores_stores_change_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = {
        "redis": {"job_key_prefix": "job:", "queue_key": "q", "job_log_suffix": ":log"},
        "proxmox": {
            "host": "10.0.0.20",
            "user": "root@pam",
            "password": "x",
            "default_node": "pve",
            "storage": "local-lvm",
        },
        "worker": {"enqueue_largest_first": False},
    }
    row = {**BACKUP, "pve_cluster_id": "default"}
    monkeypatch.setattr("app.jobs.connect_proxmox", lambda cfg, cluster_id=None: object())
    monkeypatch.setattr("app.jobs.qemu_vmids_in_use_cluster", lambda prox: set())

    result = enqueue_restores(
        FakeRedis(),
        cfg,
        [row],
        nodes=["pve"],
        target_storage="local-lvm",
        storage_by_node={"pve": "local-lvm"},
        vmid_start=200,
        live_restore=False,
        bwlimit=0,
        change_ref="CHG-REAL",
    )
    assert jobstore.get(cfg, result["job_ids"][0])["change_ref"] == "CHG-REAL"


# --- plan runs -----------------------------------------------------------------


_PLAN = {
    "id": "plan-cr",
    "name": "P",
    "group_ids": ["g1", "g2"],
    "location_id": "loc-1",
    "halt_on_error": True,
    "enabled": True,
    "verification": "NOT_VERIFIED",
}
_LOCATION = {
    "id": "loc-1",
    "name": "Lab",
    "node": "pve1",
    "nodes": ["pve1"],
    "storage": "local-lvm",
    "storage_by_node": {},
    "vmid_start": 300,
    "bwlimit": 0,
    "live_restore": False,
    "restore_mode": "normal",
}


def test_plan_run_ref_reaches_every_group() -> None:
    r = FakeRedis()
    calls: list[dict[str, Any]] = []

    def fake_enqueue(_r: Any, cfg: Any, rows: list, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        job_id = f"plan-cr-job-{len(calls)}"
        jobstore.create(
            cfg,
            job_id,
            {
                "job_id": job_id,
                "state": RestoreState.COMPLETED.value,
                "plan_run_id": kwargs["plan_run_id"],
                "change_ref": kwargs.get("change_ref") or "",
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
            },
        )
        return {"job_ids": [job_id], "proxmox_vmids_assigned": [300 + len(calls)],
                "proxmox_nodes_assigned": ["pve1"]}

    rows = [
        [{**BACKUP, "vmid": 10, "backup_id": "b10"}],
        [{**BACKUP, "vmid": 11, "backup_id": "b11"}],
    ]
    plans._save_entity(CFG, plans.plans_table, entity_id=_PLAN["id"], data=_PLAN)
    run = plans.start_plan_run(
        r,
        CFG,
        plan=_PLAN,
        location=_LOCATION,
        cutoff="2026-01-01T00:00:00+00:00",
        group_rows=rows,
        enqueue_fn=fake_enqueue,
        change_ref="CHG-PLAN-1",
    )
    assert run["change_ref"] == "CHG-PLAN-1"
    assert calls[0]["change_ref"] == "CHG-PLAN-1"

    # One tick moves to the next group, the next tick enqueues it.
    for _ in range(3):
        plans.advance_plan_runs(r, CFG, enqueue_fn=fake_enqueue)
        if len(calls) == 2:
            break
    assert len(calls) == 2, "second group was not enqueued"
    assert calls[1]["change_ref"] == "CHG-PLAN-1"

    assert [x["id"] for x in plans.list_plan_runs(r, CFG, change_ref="CHG-PLAN-1")] == [run["id"]]
    assert plans.list_plan_runs(r, CFG, change_ref="CHG-OTHER") == []


def test_plan_run_endpoint_passes_ref_and_filters(
    main_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    c, _r = _client(main_module, monkeypatch)
    plan = _create_plan_via_api(c)
    monkeypatch.setattr(main_module, "_resolve_plan_group_rows", lambda *_a, **_k: [[BACKUP]])
    seen: dict[str, Any] = {}

    def fake_start(r_in: Any, cfg: Any, **kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        run = {
            "id": "run-cr-1",
            "plan_id": kwargs["plan"]["id"],
            "plan_name": kwargs["plan"].get("name", ""),
            "status": PlanRunStatus.RUNNING.value,
            "change_ref": kwargs.get("change_ref") or "",
            "job_ids_by_group": [[]],
            "created_at": "2026-08-26T00:00:00+00:00",
            "updated_at": "2026-08-26T00:00:00+00:00",
        }
        plans.save_plan_run(r_in, cfg, run)
        return run

    monkeypatch.setattr(main_module.plans_module, "start_plan_run", fake_start)

    res = c.post(
        f"/api/plans/{plan['id']}/run",
        json={"allow_unverified": True, "drill": True},
        headers={"X-Change-Ref": "CHG-RUN-9"},
    )
    assert res.status_code == 200, res.text
    assert seen["change_ref"] == "CHG-RUN-9"
    assert res.json()["change_ref"] == "CHG-RUN-9"

    listed = c.get("/api/plan-runs", params={"change_ref": "CHG-RUN-9"})
    assert listed.status_code == 200, listed.text
    assert [x["id"] for x in listed.json()] == ["run-cr-1"]
    assert c.get("/api/plan-runs", params={"change_ref": "CHG-NONE"}).json() == []

    bad = c.post(
        f"/api/plans/{plan['id']}/run",
        json={"allow_unverified": True, "drill": True, "change_ref": "no spaces"},
    )
    assert bad.status_code == 400


# --- report --------------------------------------------------------------------


def test_run_report_shows_change_ref() -> None:
    run = {"id": "run-1", "plan_name": "P", "status": "COMPLETED", "change_ref": "CHG<1>", "jobs": []}
    out = render_run_report(plan=None, run=run)
    assert "**Change:** `CHG<1>`" in out["markdown"]
    assert "CHG&lt;1&gt;" in out["html"]
    assert "CHG<1>" not in out["html"]

    none = render_run_report(plan=None, run={**run, "change_ref": ""})
    assert "**Change:** —" in none["markdown"]
