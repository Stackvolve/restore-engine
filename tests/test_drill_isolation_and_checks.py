"""Drills never boot before isolation, the web check rule can pass, and readiness looks at free space."""

from __future__ import annotations

from typing import Any

import pytest

from app import jobstore, plans
from app.pve_client import list_node_storages
from tests.test_explicit_powered_off import LOCATION, PLAN, ROW
from tests.test_plan_readiness import _backup, _seed_plan
from tests.test_plans import CFG, FakeRedis

GIB = 1024**3


# --- live restore in drills --------------------------------------------------------


def _start(location: dict[str, Any], **kwargs: Any) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Start a run with two groups and advance it to the second one."""
    seen: list[dict[str, Any]] = []
    plan = {**PLAN, "group_ids": ["g1", "g2"]}

    def fake_enqueue(_r: Any, _cfg: Any, rows: list, **kw: Any) -> dict[str, Any]:
        seen.append(kw)
        job_id = f"j{len(seen)}"
        jobstore.update_fields(CFG, job_id, {"job_id": job_id, "state": "COMPLETED"})
        return {"job_ids": [job_id], "proxmox_vmids_assigned": [10], "proxmox_nodes_assigned": ["pve1"]}

    plans._save_entity(CFG, plans.plans_table, entity_id=plan["id"], data=plan)
    run = plans.start_plan_run(
        FakeRedis(),
        CFG,
        plan=plan,
        location=location,
        cutoff="2026-01-01T00:00:00+00:00",
        group_rows=[[ROW], [{**ROW, "backup_id": "b2", "vmid": 11}]],
        enqueue_fn=fake_enqueue,
        **kwargs,
    )
    for _ in range(3):
        plans.advance_plan_runs(FakeRedis(), CFG, enqueue_fn=fake_enqueue)
    return run, seen


def test_a_drill_that_powers_on_does_not_restore_live() -> None:
    run, enqueued = _start({**LOCATION, "network_mode": "unlink"}, drill=True, power_on=True, qga_wait_sec=30)
    assert run["live_restore"] is False and run["power_on"] is True
    assert len(enqueued) == 2
    assert [kw["live_restore"] for kw in enqueued] == [False, False]
    assert [kw["network_mode"] for kw in enqueued] == ["unlink", "unlink"]


def test_a_drill_on_an_isolated_location_may_restore_live() -> None:
    run, enqueued = _start({**LOCATION, "isolated": True}, drill=True, power_on=True)
    assert run["live_restore"] is True
    assert enqueued[0]["live_restore"] is True


def test_a_recovery_run_still_restores_live() -> None:
    run, _ = _start(LOCATION)
    assert run["live_restore"] is True


@pytest.mark.parametrize("isolated", [True, False])
def test_a_powered_off_drill_never_restores_live(isolated: bool) -> None:
    run, _ = _start({**LOCATION, "isolated": isolated}, drill=True)
    assert run["live_restore"] is False and run["powered_off"] is True


def test_later_groups_of_a_drill_an_older_version_started_do_not_restore_live() -> None:
    run, _ = _start({**LOCATION, "network_mode": "unlink"}, drill=True, power_on=True)
    old = {k: v for k, v in run.items() if k != "isolated"}
    old.update(id="old-run", live_restore=True, status="RUNNING", job_ids_by_group=[["j1"], []], current_group_index=1)
    old["pending_group_rows"] = [[ROW], [ROW]]
    plans.save_plan_run(FakeRedis(), CFG, old)
    seen: list[dict[str, Any]] = []
    plans.advance_plan_runs(
        FakeRedis(), CFG, enqueue_fn=lambda *_a, **kw: seen.append(kw) or {"job_ids": ["j9"]}
    )
    assert [kw["live_restore"] for kw in seen] == [False]


# --- assurance rules on real job records ---------------------------------------------


def _assured(network_mode: str = "remap", **job: str) -> tuple[str, str]:
    jobstore.update_fields(CFG, "jh", {"job_id": "jh", "state": "COMPLETED", "vm_name": "web", **job})
    run = {
        "id": "run-http", "status": "COMPLETED", "drill": True, "job_ids_by_group": [["jh"]],
        "started_at": "2027-01-01T10:00:00+00:00", "finished_at": "2027-01-01T10:05:00+00:00",
        "network_checks_from_orchestrator": True, "network_mode": network_mode,
    }  # fmt: skip
    jobs = plans.aggregate_plan_run(FakeRedis(), CFG, run)["jobs"]
    status, detail, _ = plans.evaluate_assurance_policy(
        {"assurance_enabled": True, "assurance_require_http": True}, run, jobs
    )
    return status, detail


def test_web_check_rule_passes_when_the_check_passed() -> None:
    status, detail = _assured(http_check_url="http://10.0.0.1/health", http_check_ok="1")
    assert status == "ASSURED", detail


def test_web_check_rule_fails_when_the_check_did_not_pass() -> None:
    assert _assured(http_check_url="http://10.0.0.1/health", http_check_ok="0")[0] == "FAILED"
    assert _assured(http_check_url="", http_check_ok="")[0] == "FAILED"


def test_an_answer_cannot_come_from_a_vm_without_network() -> None:
    status, detail = _assured("unlink", http_check_url="http://10.0.0.1/health", http_check_ok="1")
    assert status == "FAILED" and "no restored VM can answer" in detail


def test_host_name_warning_reaches_the_result() -> None:
    status, detail = _assured(
        http_check_url="http://x", http_check_ok="1", hostname_match="0", hostname_warning="guest says db, not web"
    )
    assert status == "ASSURED" and "guest says db, not web" in detail


# --- free space ------------------------------------------------------------------------


def _space(
    storages: dict[str, dict[str, Any]], *, gross: int, data: int | None, nodes: tuple[str, ...] = ("pve",)
) -> tuple[bool, dict[str, Any] | None]:
    r = FakeRedis()
    plan = _seed_plan(r)
    location = plans.get_location(r, CFG, plan["location_id"])
    assert location
    plans._save_entity(
        CFG,
        plans.plan_locations_table,
        entity_id=location["id"],
        data={**location, "nodes": list(nodes), "storage": "s", "storage_by_node": {}},
    )

    def estimate(backup_id: str) -> dict[str, Any]:
        return {"nonzero_bytes": data}

    _, check = plans.run_plan_readiness(
        r,
        CFG,
        plan,
        list_backups_fn=lambda _c: [_backup(109, size_bytes=gross)],
        probe_pbs_fn=lambda _c: (True, [{"ok": True}]),
        test_pve_fn=lambda _c: (True, "ok"),
        connect_pve_fn=lambda _c: object(),
        list_nodes_fn=lambda _px: [{"node": n} for n in nodes],
        list_storages_fn=lambda _px, n: [{"id": "s", "usable_for_vm_disks": True, "enabled": True, **storages[n]}],
        vmids_in_use_fn=lambda _px: set(),
        resolve_tags_fn=lambda *_a, **_k: ({}, {}),
        estimate_size_fn=estimate,
    )
    return check["ok"], next((i for i in check["items"] if i["code"] == "pve.free_space"), None)


def _free(gib: int, **more: Any) -> dict[str, Any]:
    return {"avail_bytes": gib * GIB, "total_bytes": 1000 * GIB, **more}


def test_a_restore_that_does_not_fit_fails_the_check() -> None:
    ok, item = _space({"pve": _free(50, type="lvmthin")}, gross=200 * GIB, data=80 * GIB)
    assert ok is False and item and item["level"] == "error"
    assert "80.0 GiB" in item["message"] and "50.0 GiB" in item["message"]


def test_a_full_storage_fails_the_check() -> None:
    ok, item = _space({"pve": _free(0, type="dir")}, gross=2 * GIB, data=GIB)
    assert ok is False and item and item["level"] == "error"


@pytest.mark.parametrize("kind", ["zfspool", "rbd", "nfs"])
def test_a_storage_that_may_compress_gets_a_warning(kind: str) -> None:
    ok, item = _space({"pve": _free(50, type=kind)}, gross=200 * GIB, data=80 * GIB)
    assert ok is True and item and item["level"] == "warn"


@pytest.mark.parametrize("data", [20 * GIB, None])
def test_disks_bigger_than_the_free_space_get_a_warning(data: int | None) -> None:
    ok, item = _space({"pve": _free(50)}, gross=200 * GIB, data=data)
    assert ok is True and item and item["level"] == "warn"


def test_enough_space_is_said_so() -> None:
    ok, item = _space({"pve": _free(500)}, gross=200 * GIB, data=80 * GIB)
    assert ok is True and item and item["level"] == "ok"


def test_shared_storage_counts_once_and_local_storage_per_node() -> None:
    both = ("pve1", "pve2")
    shared = {n: _free(50, shared=True, type="lvm") for n in both}
    local = {n: _free(50) for n in both}
    assert _space(shared, gross=80 * GIB, data=80 * GIB, nodes=both)[0] is False
    assert _space(local, gross=80 * GIB, data=80 * GIB, nodes=both)[0] is True


def test_unknown_free_space_says_nothing() -> None:
    ok, item = _space({"pve": {"avail_bytes": 0, "total_bytes": 0}}, gross=80 * GIB, data=80 * GIB)
    assert ok is True and item is None


def test_storage_list_says_which_storage_is_shared() -> None:
    class Px:
        def nodes(self, _n: str) -> Any:
            return self

        @property
        def storage(self) -> Any:
            return self

        def get(self) -> Any:
            return [
                {"storage": "ceph", "shared": 1, "content": "images"},
                {"storage": "lvm", "shared": 0, "content": "images"},
                {"storage": "old", "content": "images"},
            ]

    assert {s["id"]: s["shared"] for s in list_node_storages(Px(), "pve")} == {"ceph": True, "lvm": False, "old": False}
