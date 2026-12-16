"""Tests for job TTL hygiene helpers."""

from __future__ import annotations

from datetime import datetime, timezone

from app.job_hygiene import apply_job_ttl, job_ttl_sec, purge_expired_scan
from app.states import RestoreState
from tests.test_plans import CFG, FakeRedis
from app import jobstore


def test_job_ttl_sec_defaults() -> None:
    assert job_ttl_sec({"worker": {}}) == 14 * 86400
    assert job_ttl_sec({"worker": {"job_ttl_sec": 0}}) == 0
    assert job_ttl_sec({"worker": {"job_ttl_sec": 3600}}) == 3600


def _expires_at(cfg: dict, job_id: str) -> str | None:
    from sqlalchemy import select

    from app import db
    from app.tables import jobs

    with db.engine(cfg).connect() as conn:
        return conn.execute(select(jobs.c.expires_at).where(jobs.c.id == job_id)).scalar_one()


def test_apply_job_ttl_on_terminal() -> None:
    r = FakeRedis()
    cfg = {**CFG, "worker": {"job_ttl_sec": 120}}
    job_id = "ttl1"
    jobstore.create(cfg, job_id, {"job_id": job_id, "state": RestoreState.RESTORING.value})
    jobstore.append_log(cfg, job_id, {"m": "x"})
    assert _expires_at(cfg, job_id) is None

    apply_job_ttl(r, cfg, job_id, state=RestoreState.PENDING.value)
    assert _expires_at(cfg, job_id) is None

    apply_job_ttl(r, cfg, job_id, state=RestoreState.COMPLETED.value)
    left = datetime.fromisoformat(_expires_at(cfg, job_id)) - datetime.now(timezone.utc)
    assert 100 < left.total_seconds() <= 120


def test_finishing_a_job_starts_its_retention() -> None:
    cfg = {**CFG, "worker": {"job_ttl_sec": 120}}
    jobstore.create(cfg, "j", {"job_id": "j", "state": RestoreState.RESTORING.value})
    jobstore.update_fields(cfg, "j", {"state": RestoreState.FAILED.value})
    assert _expires_at(cfg, "j") is not None
    # Started again (a retry): no longer expires.
    jobstore.update_fields(cfg, "j", {"state": RestoreState.PENDING.value})
    assert _expires_at(cfg, "j") is None
    # job_ttl_sec 0 keeps finished jobs.
    keep = {**CFG, "worker": {"job_ttl_sec": 0}}
    jobstore.update_fields(keep, "j", {"state": RestoreState.COMPLETED.value})
    assert _expires_at(keep, "j") is None


def test_purge_expired_scan_removes_stale_terminal() -> None:
    r = FakeRedis()
    cfg = {**CFG, "worker": {"job_ttl_sec": 3600}}
    for job_id, state in (
        ("old", RestoreState.FAILED.value),
        ("new", RestoreState.COMPLETED.value),
        ("active", RestoreState.RESTORING.value),
    ):
        jobstore.create(cfg, job_id, {"job_id": job_id, "state": state})
    jobstore.append_log(cfg, "old", {"m": "log"})
    jobstore.set_expiry(cfg, "old", -1)

    # An expired job is hidden at once and deleted by the purge.
    assert jobstore.get(cfg, "old") == {}
    purged = purge_expired_scan(r, cfg)
    assert purged == 1
    assert jobstore.read_log(cfg, "old") == []
    assert jobstore.get(cfg, "new")["job_id"] == "new"
    assert jobstore.get(cfg, "active")["state"] == RestoreState.RESTORING.value
