"""The SQL job store: fields, listing, logs and deletion."""

from __future__ import annotations

from app import jobstore

CFG: dict = {}


def test_update_sets_only_the_given_fields() -> None:
    jobstore.create(CFG, "j1", {"job_id": "j1", "state": "PENDING", "progress": "0", "proxmox_node": "pve1"})
    # Two writers touching different fields (worker progress, API cancel).
    jobstore.update_fields(CFG, "j1", {"progress": "40"})
    jobstore.update_fields(CFG, "j1", {"cancel_requested": "1"})
    data = jobstore.get(CFG, "j1")
    assert data["progress"] == "40" and data["cancel_requested"] == "1" and data["proxmox_node"] == "pve1"
    assert jobstore.get_field(CFG, "j1", "progress") == "40"
    assert jobstore.get_field(CFG, "j1", "missing") is None
    assert jobstore.get(CFG, "nope") == {}


def test_update_creates_a_missing_job_like_hset() -> None:
    jobstore.update_fields(CFG, "new", {"state": "CANCELLED"})
    assert jobstore.get(CFG, "new") == {"state": "CANCELLED", "job_id": "new"}


def test_list_filters_and_counts() -> None:
    jobstore.create(CFG, "a", {"state": "PENDING", "plan_run_id": "run-1"})
    jobstore.create(CFG, "b", {"state": "RESTORING", "plan_run_id": "run-1"})
    jobstore.create(CFG, "c", {"state": "COMPLETED", "plan_run_id": "run-2"})
    assert [j["job_id"] for j in jobstore.list_jobs(CFG)] == ["a", "b", "c"]
    assert [j["job_id"] for j in jobstore.list_jobs(CFG, states=jobstore.ACTIVE_STATES)] == ["a", "b"]
    assert [j["job_id"] for j in jobstore.list_jobs(CFG, plan_run_id="run-2")] == ["c"]
    assert jobstore.count_by_state(CFG) == {"PENDING": 1, "RESTORING": 1, "COMPLETED": 1}
    assert set(jobstore.get_many(CFG, ["a", "c", "zz"])) == {"a", "c"}


def test_logs_and_delete() -> None:
    jobstore.create(CFG, "j", {"state": "COMPLETED"})
    for n in range(5):
        jobstore.append_log(CFG, "j", {"n": n})
    assert jobstore.read_log(CFG, "j", limit=2) == ['{"n": 3}', '{"n": 4}']
    assert jobstore.delete_jobs(CFG, ["j", "other"]) == 1
    assert jobstore.get(CFG, "j") == {}
    assert jobstore.read_log(CFG, "j") == []


def test_concurrent_claims_never_exceed_the_limit() -> None:
    import threading

    ids = [f"race-{n}" for n in range(12)]
    for job_id in ids:
        jobstore.create(CFG, job_id, {"state": "PENDING"})
    jobstore.busy_slots(CFG)  # migrate before the threads start
    outcomes: list[str] = []
    gate = threading.Barrier(len(ids))

    def claim(job_id: str) -> None:
        gate.wait()
        outcomes.append(jobstore.claim(CFG, job_id, f"w-{job_id}", lease_sec=60, limit=3))

    threads = [threading.Thread(target=claim, args=(job_id,)) for job_id in ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count("claimed") == 3
    assert jobstore.busy_slots(CFG) == 3
