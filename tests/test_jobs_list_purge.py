"""Newest-first job listing and terminal purge."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.job_hygiene import collect_jobs, paginate, purge_terminal_jobs
from app.states import RestoreState
from tests.test_plans import CFG, FakeRedis
from app import jobstore


def test_collect_jobs_newest_first() -> None:
    r = FakeRedis()
    older = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    newer = datetime.now(timezone.utc).isoformat()
    jobstore.create(
        CFG,
        "old",
        {
            "job_id": "old",
            "state": RestoreState.COMPLETED.value,
            "created_at": older,
            "updated_at": older,
            "vm_name": "old-vm",
        },
    )
    jobstore.create(
        CFG,
        "new",
        {
            "job_id": "new",
            "state": RestoreState.COMPLETED.value,
            "created_at": newer,
            "updated_at": newer,
            "vm_name": "new-vm",
        },
    )
    jobs = collect_jobs(r, CFG, record_fn=lambda d: d)
    assert [j["job_id"] for j in jobs] == ["new", "old"]
    page = paginate(jobs, offset=0, limit=1)
    assert page["items"][0]["job_id"] == "new"
    assert page["has_more"] is True
    assert page["total"] == 2


def test_purge_terminal_keeps_active() -> None:
    r = FakeRedis()
    now = datetime.now(timezone.utc).isoformat()
    jobstore.create(CFG, "done", {"job_id": "done", "state": RestoreState.COMPLETED.value, "updated_at": now})
    jobstore.append_log(CFG, "done", {"m": 1})
    jobstore.create(CFG, "run", {"job_id": "run", "state": RestoreState.RESTORING.value, "updated_at": now})
    jobstore.create(CFG, "pend", {"job_id": "pend", "state": RestoreState.PENDING.value, "updated_at": now})
    result = purge_terminal_jobs(r, CFG)
    assert result["deleted"] == 1
    assert jobstore.get(CFG, "done") == {}
    assert jobstore.read_log(CFG, "done") == []
    assert jobstore.get(CFG, "run")["job_id"] == "run"
    assert jobstore.get(CFG, "pend")["job_id"] == "pend"
