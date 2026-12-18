"""Unit tests for worker.process_job (mocked PVE/PBS wire)."""

from __future__ import annotations

from typing import Any

import pytest

from app import worker
from app.states import RestoreState
from app import jobstore
from tests.test_plans import CFG, FakeRedis


def _seed_job(r: FakeRedis, job_id: str, **extra: str) -> None:
    mapping = {
        "job_id": job_id,
        "state": RestoreState.PENDING.value,
        "proxmox_node": "pve",
        "proxmox_vmid": "3500",
        "backup_id": "main|vm/109/2026-08-07T10:00:00Z",
        "proxmox_storage": "local-lvm",
        "archive": "pbs-main:backup/vm/109/2026-08-07T10:00:00Z",
        "power_on": "0",
        "network_mode": "none",
        "live_restore": "0",
        "bwlimit": "0",
        "unique": "1",
        "force": "1",
        "restore_mode": "normal",
        "backup_size_bytes": "0",
        "created_at": "2026-08-01T00:00:00+00:00",
        "updated_at": "2026-08-01T00:00:00+00:00",
    }
    mapping.update(extra)
    jobstore.create(CFG, job_id, mapping)


def _patch_happy_path(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    calls: dict[str, Any] = {"submit": 0, "wait": 0, "stamp": 0, "stop": 0}

    monkeypatch.setattr(worker, "estimate_wire_compression_for_job", lambda *a, **k: None)
    monkeypatch.setattr(worker, "connect_proxmox", lambda cfg, cluster_id=None: object())

    def submit(*_a: Any, **_k: Any) -> str:
        calls["submit"] += 1
        return "UPID:pve:0001:restore"

    def wait(*_a: Any, **_k: Any) -> None:
        calls["wait"] += 1

    def stamp(*_a: Any, **_k: Any) -> None:
        calls["stamp"] += 1

    def stop(*_a: Any, **_k: Any) -> None:
        calls["stop"] += 1

    monkeypatch.setattr(worker, "submit_restore", submit)
    monkeypatch.setattr(worker, "wait_for_task", wait)
    monkeypatch.setattr(worker, "mark_qemu_managed_by_tool", stamp)
    monkeypatch.setattr(worker, "stop_qemu_vm", stop)
    return calls


def test_process_job_happy_path_powered_off(monkeypatch: pytest.MonkeyPatch) -> None:
    r = FakeRedis()
    job_id = "job-ok"
    _seed_job(r, job_id)
    calls = _patch_happy_path(monkeypatch)

    worker.process_job(r, CFG, job_id)

    data = jobstore.get(CFG, job_id)
    assert data["state"] == RestoreState.COMPLETED.value
    assert data["progress"] == "100"
    assert data.get("pve_upid") == "UPID:pve:0001:restore"
    assert data.get("managed_marked") == "1"
    assert calls["submit"] == 1
    assert calls["wait"] == 1
    assert calls["stamp"] == 1
    assert calls["stop"] == 1


def test_process_job_cancel_before_submit(monkeypatch: pytest.MonkeyPatch) -> None:
    r = FakeRedis()
    job_id = "job-cancel"
    _seed_job(r, job_id, cancel_requested="1")
    calls = _patch_happy_path(monkeypatch)

    worker.process_job(r, CFG, job_id)

    data = jobstore.get(CFG, job_id)
    assert data["state"] == RestoreState.CANCELLED.value
    assert calls["submit"] == 0


def test_process_job_submit_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    r = FakeRedis()
    job_id = "job-fail"
    _seed_job(r, job_id)
    monkeypatch.setattr(worker, "estimate_wire_compression_for_job", lambda *a, **k: None)
    monkeypatch.setattr(worker, "connect_proxmox", lambda cfg, cluster_id=None: object())
    monkeypatch.setattr(
        worker,
        "submit_restore",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("PVE refused restore")),
    )

    with pytest.raises(RuntimeError, match="PVE refused restore"):
        worker.process_job(r, CFG, job_id)

    data = jobstore.get(CFG, job_id)
    assert data["state"] == RestoreState.RESTORING.value


def test_process_job_records_phase(monkeypatch: pytest.MonkeyPatch) -> None:
    r = FakeRedis()
    _seed_job(r, "job-phase")
    seen: list[str] = []
    calls = _patch_happy_path(monkeypatch)
    monkeypatch.setattr(
        worker, "wait_for_task", lambda *a, **k: seen.append(jobstore.get_field(CFG, "job-phase", "phase") or "")
    )

    worker.process_job(r, CFG, "job-phase")

    # The restore task was recorded before the wait, and the wait's end after it.
    assert seen == [worker.PHASE_RESTORE_TASK]
    assert jobstore.get(CFG, "job-phase")["phase"] == worker.PHASE_POST_RESTORE
    assert calls["submit"] == 1


def test_process_job_resume_follows_the_recorded_task(monkeypatch: pytest.MonkeyPatch) -> None:
    r = FakeRedis()
    _seed_job(
        r,
        "job-resume",
        state=RestoreState.RESTORING.value,
        pve_upid="UPID:pve:0009:restore",
        phase=worker.PHASE_RESTORE_TASK,
    )
    calls = _patch_happy_path(monkeypatch)
    waited: list[str] = []
    monkeypatch.setattr(worker, "wait_for_task", lambda _p, _n, upid, **k: waited.append(upid))

    worker.process_job(r, CFG, "job-resume", resume=True)

    assert calls["submit"] == 0
    assert waited == ["UPID:pve:0009:restore"]
    data = jobstore.get(CFG, "job-resume")
    assert data["state"] == RestoreState.COMPLETED.value
    assert data["pve_upid"] == "UPID:pve:0009:restore"


def test_process_job_resume_refuses_without_a_task(monkeypatch: pytest.MonkeyPatch) -> None:
    r = FakeRedis()
    _seed_job(r, "job-early", state=RestoreState.RESTORING.value, phase=worker.PHASE_SUBMIT)
    calls = _patch_happy_path(monkeypatch)

    with pytest.raises(RuntimeError, match="check VMID 3500"):
        worker.process_job(r, CFG, "job-early", resume=True)
    assert calls["submit"] == 0


# --- restart recovery ----------------------------------------------------------


def _interrupted(r: FakeRedis, job_id: str, **extra: str) -> None:
    """A job claimed by a worker that went away (its claim has lapsed)."""
    _seed_job(r, job_id, **extra)
    assert jobstore.claim(CFG, job_id, "gone-worker", lease_sec=-1) == "claimed"


def _recover(r: FakeRedis, mode: str = "resume") -> tuple[dict[str, int], list[str]]:
    started: list[str] = []
    cfg = {**CFG, "worker": {**(CFG.get("worker") or {}), "on_restart": mode}}
    done = worker.recover_interrupted_jobs(
        r, cfg, "w-new", start_job=lambda job_id, resume=False: started.append(f"{job_id}:{resume}")
    )
    return done, started


def test_recovery_requeues_resumes_and_fails() -> None:
    r = FakeRedis()
    queue = CFG["redis"]["queue_key"]
    _interrupted(r, "not-started")
    _interrupted(
        r,
        "in-task",
        state=RestoreState.RESTORING.value,
        pve_upid="UPID:pve:1",
        phase=worker.PHASE_RESTORE_TASK,
    )
    _interrupted(r, "submitting", state=RestoreState.RESTORING.value, phase=worker.PHASE_SUBMIT)
    _interrupted(
        r,
        "post",
        state=RestoreState.RESTORING.value,
        pve_upid="UPID:pve:2",
        phase=worker.PHASE_POST_RESTORE,
    )

    done, started = _recover(r)

    assert done == {"requeued": 1, "resumed": 1, "failed": 2}
    assert r.lrange(queue, 0, -1) == ["not-started"]
    assert started == ["in-task:True"]
    for job_id in ("submitting", "post"):
        data = jobstore.get(CFG, job_id)
        assert data["state"] == RestoreState.FAILED.value
        assert "check VMID 3500 on node pve" in data["error"]
    assert "post-restore" in jobstore.get(CFG, "post")["error"]
    # Nothing is left to recover, and the resumed job is held by the new worker.
    assert jobstore.expired_claims(CFG) == []
    assert jobstore.claim(CFG, "in-task", "someone-else", lease_sec=60) == "gone"
    assert _recover(r)[0] == {"requeued": 0, "resumed": 0, "failed": 0}


def test_recovery_fail_mode_fails_every_interrupted_job() -> None:
    r = FakeRedis()
    _interrupted(r, "not-started")
    _interrupted(
        r,
        "in-task",
        state=RestoreState.RESTORING.value,
        pve_upid="UPID:pve:1",
        phase=worker.PHASE_RESTORE_TASK,
    )

    done, started = _recover(r, mode="fail")

    assert done == {"requeued": 0, "resumed": 0, "failed": 2}
    assert started == []
    assert r.lrange(CFG["redis"]["queue_key"], 0, -1) == []
    for job_id in ("not-started", "in-task"):
        data = jobstore.get(CFG, job_id)
        assert data["state"] == RestoreState.FAILED.value
        assert "worker.on_restart: fail" in data["error"]


def test_recovery_leaves_live_claims_alone() -> None:
    r = FakeRedis()
    _seed_job(r, "busy", state=RestoreState.RESTORING.value, phase=worker.PHASE_SUBMIT)
    assert jobstore.claim(CFG, "busy", "live-worker", lease_sec=60) == "claimed"

    assert _recover(r)[0] == {"requeued": 0, "resumed": 0, "failed": 0}
    assert jobstore.get(CFG, "busy")["state"] == RestoreState.RESTORING.value


def test_recovery_renews_a_lapsed_claim_this_worker_still_runs() -> None:
    """Host sleep or a clock jump: the claim lapses while the job still runs here."""
    r = FakeRedis()
    _seed_job(
        r,
        "mine",
        state=RestoreState.RESTORING.value,
        pve_upid="UPID:pve:1",
        phase=worker.PHASE_RESTORE_TASK,
    )
    assert jobstore.claim(CFG, "mine", "w-new", lease_sec=-1) == "claimed"
    started: list[str] = []
    cfg = {**CFG, "worker": {**(CFG.get("worker") or {}), "on_restart": "resume"}}

    done = worker.recover_interrupted_jobs(
        r,
        cfg,
        "w-new",
        start_job=lambda job_id, resume=False: started.append(job_id),
        is_running=lambda job_id: job_id == "mine",
    )

    assert done == {"requeued": 0, "resumed": 0, "failed": 0}
    assert started == []
    assert jobstore.expired_claims(CFG) == []
    assert jobstore.get(CFG, "mine")["state"] == RestoreState.RESTORING.value


def test_set_state_keeps_a_finished_outcome() -> None:
    r = FakeRedis()
    _seed_job(r, "done", state=RestoreState.RESTORING.value)
    assert worker.set_state(r, CFG, "done", RestoreState.FAILED, error="PVE unreachable") is True

    # A late thread must not turn FAILED into COMPLETED (or anything else).
    assert worker.set_state(r, CFG, "done", RestoreState.COMPLETED, progress="100") is False
    data = jobstore.get(CFG, "done")
    assert data["state"] == RestoreState.FAILED.value
    assert data["error"] == "PVE unreachable"
    # The same state may be written again (for example a repeated cancel).
    assert worker.set_state(r, CFG, "done", RestoreState.FAILED, error="PVE unreachable") is True


def test_update_unless_finished_allows_active_changes() -> None:
    r = FakeRedis()
    _seed_job(r, "j")
    assert jobstore.update_unless_finished(CFG, "j", {"state": RestoreState.RESTORING.value}) is True
    assert jobstore.update_unless_finished(CFG, "j", {"progress": "40"}) is True
    assert jobstore.update_unless_finished(CFG, "j", {"state": RestoreState.CANCELLED.value}) is True
    assert jobstore.update_unless_finished(CFG, "j", {"state": RestoreState.RESTORING.value}) is False
    # Fields without a state change are still written on a finished job.
    assert jobstore.update_unless_finished(CFG, "j", {"note": "x"}) is True
    assert jobstore.get(CFG, "j")["state"] == RestoreState.CANCELLED.value


def test_recovery_requeues_pending_jobs_lost_from_the_queue() -> None:
    r = FakeRedis()
    queue = CFG["redis"]["queue_key"]
    _seed_job(r, "lost", created_at="2026-08-01T00:00:00+00:00")
    _seed_job(r, "queued", created_at="2026-08-01T00:00:00+00:00")
    r.rpush(queue, "queued")
    # Just created: its id may not be on the queue yet.
    _seed_job(r, "fresh", created_at=jobstore.now_iso())

    done, _ = _recover(r)

    assert done["requeued"] == 1
    assert r.lrange(queue, 0, -1) == ["queued", "lost"]
