"""An explicit powered_off=true beats the location's power-on and QGA defaults."""

from __future__ import annotations

from typing import Any

import pytest

from app import plans
from tests.test_api_plans_http import _create_plan_via_api
from tests.test_change_ref import BACKUP
from tests.test_idempotency_dry_run import _client
from tests.test_plans import CFG, FakeRedis

PLAN = {
    "id": "plan-off",
    "name": "P",
    "group_ids": ["g1"],
    "location_id": "loc-on",
    "halt_on_error": True,
    "enabled": True,
    "verification": "NOT_VERIFIED",
}
LOCATION = {
    "id": "loc-on",
    "name": "Boots by default",
    "node": "pve1",
    "nodes": ["pve1"],
    "storage": "local-lvm",
    "storage_by_node": {},
    "vmid_start": 300,
    "bwlimit": 0,
    "live_restore": True,
    "restore_mode": "dr",
    "power_on": True,
    "qga_wait_sec": 90,
}
ROW = {
    "backup_id": "b1",
    "vmid": 10,
    "name": "vm10",
    "timestamp": "2026-01-01T00:00:00Z",
    "pve_storage": "pbs",
    "voltail": "vm/10/2026-01-01T00:00:00Z",
    "size_bytes": 1,
}


def _start(**kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    seen: dict[str, Any] = {}

    def fake_enqueue(_r: Any, _cfg: Any, rows: list, **enqueue_kwargs: Any) -> dict[str, Any]:
        seen.update(enqueue_kwargs)
        return {"job_ids": ["j1"], "proxmox_vmids_assigned": [10], "proxmox_nodes_assigned": ["pve1"]}

    plans._save_entity(CFG, plans.plans_table, entity_id=PLAN["id"], data=PLAN)
    run = plans.start_plan_run(
        FakeRedis(),
        CFG,
        plan=PLAN,
        location=LOCATION,
        cutoff="2026-01-01T00:00:00+00:00",
        group_rows=[[ROW]],
        enqueue_fn=fake_enqueue,
        **kwargs,
    )
    return run, seen


def test_explicit_powered_off_beats_the_location_defaults() -> None:
    run, enqueued = _start(powered_off=True)
    assert run["power_on"] is False and run["powered_off"] is True
    assert run["qga_wait_sec"] == 0 and run["live_restore"] is False
    assert enqueued["power_on"] is False and enqueued["live_restore"] is False


def test_explicit_powered_off_holds_in_a_dry_run_too() -> None:
    preview, _ = _start(powered_off=True, dry_run=True)
    assert preview.get("power_on", False) is False


def test_without_powered_off_the_location_default_still_boots() -> None:
    run, _ = _start()
    assert run["power_on"] is True and run["powered_off"] is False and run["qga_wait_sec"] == 90


@pytest.mark.parametrize("extra", [{"power_on": True}, {"qga_wait_sec": 30}])
def test_powered_off_with_power_on_or_qga_is_refused(extra: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="powered_off=true cannot be combined"):
        _start(powered_off=True, **extra)


def _api(main_module: Any, monkeypatch: pytest.MonkeyPatch):
    c = _client(main_module, monkeypatch)
    plan = _create_plan_via_api(c)  # location: network_mode none, not isolated
    location_id = plan["location_id"]
    loc = c.get(f"/api/locations/{location_id}")
    assert loc.status_code == 200, loc.text
    updated = c.put(f"/api/locations/{location_id}", json={**loc.json(), "power_on": True})
    assert updated.status_code == 200, updated.text
    monkeypatch.setattr(main_module, "_resolve_plan_group_rows", lambda *_a, **_k: [[BACKUP]])
    starts: list[dict[str, Any]] = []

    def fake_start(_r: Any, _cfg: Any, **kwargs: Any) -> dict[str, Any]:
        starts.append(kwargs)
        return {"plan_id": kwargs["plan"]["id"], "member_count": 1, "groups": []}

    monkeypatch.setattr(main_module.plans_module, "start_plan_run", fake_start)
    return c, f"/api/plans/{plan['id']}/run", starts


def test_api_powered_off_recovery_skips_the_boot_isolation_gate(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    c, url, starts = _api(main_module, monkeypatch)
    body = {"allow_unverified": True, "drill": False}
    # The location boots by default and is not isolated: a recovery that boots needs allow_non_isolated.
    assert c.post(url, json=body, params={"dry_run": "true"}).status_code == 400
    off = c.post(url, json={**body, "powered_off": True}, params={"dry_run": "true"})
    assert off.status_code == 200, off.text
    assert starts[-1]["powered_off"] is True and starts[-1]["power_on"] is False


def test_api_refuses_powered_off_with_power_on(main_module: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    c, url, starts = _api(main_module, monkeypatch)
    res = c.post(url, json={"allow_unverified": True, "powered_off": True, "power_on": True}, params={"dry_run": "true"})
    assert res.status_code == 400 and "cannot be combined" in res.text
    assert starts == []
