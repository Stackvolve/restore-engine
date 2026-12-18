"""SQL store: choosing the database, migrations, and the one-time import from Redis."""

from __future__ import annotations

import json
from typing import Any

import pytest

from app import audit, db, redis_import, reports


class RedisSnapshot:
    """The few Redis reads the importer makes, over fixed data."""

    def __init__(self, lists=None, strings=None, zsets=None, sets=None, hashes=None, ttls=None) -> None:
        self.lists = lists or {}
        self.strings = strings or {}
        self.zsets = zsets or {}
        self.sets = sets or {}
        self.hashes = hashes or {}
        self.ttls = ttls or {}
        self.reads = 0

    def lrange(self, key: str, start: int, end: int) -> list[str]:
        self.reads += 1
        items = self.lists.get(key, [])
        return items[start:] if end == -1 else items[start : end + 1]

    def type(self, key: str) -> str:
        if key in self.zsets:
            return "zset"
        if key in self.sets:
            return "set"
        return "none"

    def zrange(self, key: str, start: int, end: int) -> list[str]:
        ordered = [m for m, _ in sorted(self.zsets[key].items(), key=lambda kv: kv[1])]
        return ordered[start:] if end == -1 else ordered[start : end + 1]

    def smembers(self, key: str) -> set[str]:
        return set(self.sets.get(key, set()))

    def get(self, key: str) -> str | None:
        return self.strings.get(key)

    def scan_iter(self, pattern: str, count: int = 0) -> list[str]:
        import fnmatch

        return [k for k in self.hashes if fnmatch.fnmatchcase(k, pattern)]

    def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    def hset(self, key: str, field: str, value: str) -> int:
        self.hashes.setdefault(key, {})[field] = value
        return 1

    def ttl(self, key: str) -> int:
        return self.ttls.get(key, -1)


def _report(rid: str, created_at: str, **extra: Any) -> str:
    return json.dumps(
        {
            "id": rid,
            "kind": "check",
            "plan_id": "p1",
            "plan_name": "App",
            "title": f"Report {rid}",
            "created_at": created_at,
            "markdown": "# md",
            "html": "<p>html</p>",
            "meta": {"ok": True},
            **extra,
        }
    )


def _snapshot() -> RedisSnapshot:
    newest_first = [
        json.dumps({"ts": "2026-12-01T10:00:02+00:00", "action": "plan.run", "actor": "token:ops", "detail": {"p": 1}}),
        "not json",
        json.dumps({"ts": "2026-12-01T10:00:01+00:00", "action": "restore.enqueue", "actor": "ui", "detail": {}}),
    ]
    return RedisSnapshot(
        lists={"restore:audit": newest_first},
        zsets={"restore:reports": {"r1": 1.0, "r2": 2.0, "gone": 3.0}},
        strings={
            "restore:report:r1": _report("r1", "2026-12-01T09:00:00+00:00"),
            "restore:report:r2": _report("r2", "2026-12-01T09:30:00+00:00"),
        },
    )


# --- choosing the database ---------------------------------------------------


def test_env_url_wins_over_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RESTORE_ENGINE_DATABASE_URL", "sqlite:////tmp/env.db")
    assert db.database_url({"database": {"url": "sqlite:////tmp/cfg.db"}}) == "sqlite:////tmp/env.db"


def test_config_url_then_default_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.delenv("RESTORE_ENGINE_DATABASE_URL", raising=False)
    monkeypatch.delenv("RESTORE_ENGINE_DATA_DIR", raising=False)
    assert db.database_url({"database": {"url": "sqlite:////tmp/cfg.db"}}) == "sqlite:////tmp/cfg.db"
    assert db.database_url({"database": {"data_dir": str(tmp_path)}}) == f"sqlite:///{tmp_path}/restore-engine.db"
    monkeypatch.setenv("RESTORE_ENGINE_DATA_DIR", "/srv/re")
    assert db.database_url({}) == "sqlite:////srv/re/restore-engine.db"


def test_postgres_urls_use_psycopg3_and_hide_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RESTORE_ENGINE_DATABASE_URL", raising=False)
    for given in ("postgresql://re:s3cret@db:5432/re", "postgres://re:s3cret@db:5432/re"):
        url = db.database_url({"database": {"url": given}})
        assert url == "postgresql+psycopg://re:s3cret@db:5432/re"
        assert "s3cret" not in db.safe_url(url)


# --- migrations --------------------------------------------------------------


def test_upgrade_is_idempotent_and_reports_revision() -> None:
    db.upgrade({})
    db.upgrade({})
    assert db.current_revision({}) == "0004"


def test_new_database_is_created_in_data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.delenv("RESTORE_ENGINE_DATABASE_URL", raising=False)
    cfg = {"database": {"data_dir": str(tmp_path / "data")}}
    audit.append_audit(cfg, action="x")
    assert (tmp_path / "data" / "restore-engine.db").is_file()
    assert [e["action"] for e in audit.list_audit(cfg)] == ["x"]


# --- import from Redis -------------------------------------------------------


def test_import_copies_audit_and_reports_once() -> None:
    snap = _snapshot()
    done = redis_import.import_all(snap, {})
    assert done == {"audit": 2, "reports": 2, "groups": 0, "locations": 0, "plans": 0, "plan_runs": 0, "cleanups": 0, "jobs": 0}

    items = audit.list_audit({})
    assert [e["action"] for e in items] == ["plan.run", "restore.enqueue"]
    assert items[0]["actor"] == "token:ops" and items[0]["detail"] == {"p": 1}

    listed = reports.list_reports({})
    assert [r["id"] for r in listed] == ["r2", "r1"]
    full = reports.get_report({}, "r1")
    assert full and full["markdown"] == "# md" and full["meta"] == {"ok": True}

    reads = snap.reads
    assert redis_import.import_all(snap, {}) == {}
    assert snap.reads == reads
    assert set(redis_import.imported({})) == set(redis_import.IMPORTERS)


def test_imported_and_new_records_sort_by_time() -> None:
    """Records written before the import (Redis was down) still sort by time."""
    audit.append_audit({}, action="new")
    redis_import.import_all(_snapshot(), {})
    assert [e["action"] for e in audit.list_audit({})] == ["new", "plan.run", "restore.enqueue"]


def test_import_keeps_only_the_retained_audit_entries() -> None:
    lines = [json.dumps({"ts": f"2026-12-01T10:{i // 60:02d}:{i % 60:02d}+00:00", "action": f"a{i}"}) for i in range(150)]
    redis_import.import_all(RedisSnapshot(lists={"restore:audit": list(reversed(lines))}), {"worker": {"audit_retain": 100}})
    items = audit.list_audit({}, limit=500)
    assert len(items) == 100
    assert items[0]["action"] == "a149" and items[-1]["action"] == "a50"


def test_reports_index_as_plain_set_is_imported() -> None:
    snap = RedisSnapshot(
        sets={"restore:reports": {"r1"}},
        strings={"restore:report:r1": _report("r1", "2026-12-01T09:00:00+00:00")},
    )
    assert redis_import.import_all(snap, {})["reports"] == 1


def test_failed_import_leaves_nothing_and_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(r: Any, cfg: Any, conn: Any) -> int:
        from sqlalchemy import insert

        from app.tables import reports as table

        conn.execute(insert(table).values(id="half", kind="check", plan_id="p", plan_name="", title="",
                                          created_at="2026-12-01T00:00:00+00:00", markdown="", html="", meta={}))
        raise RuntimeError("Redis went away")

    monkeypatch.setitem(redis_import.IMPORTERS, "reports", broken)
    with pytest.raises(RuntimeError):
        redis_import.import_all(_snapshot(), {})
    assert reports.get_report({}, "half") is None
    assert set(redis_import.imported({})) == {"audit"}

    monkeypatch.setitem(redis_import.IMPORTERS, "reports", redis_import._reports)
    assert redis_import.import_all(_snapshot(), {})["reports"] == 2


def test_prepare_survives_unreachable_redis(capsys: pytest.CaptureFixture[str]) -> None:
    class Down:
        def lrange(self, *a: Any) -> Any:
            raise ConnectionError("connection refused")

    db.prepare({}, Down())
    err = capsys.readouterr().err
    # The startup line names the database in use (SQLite here, Postgres in CI).
    assert f"restore-engine: database {db.safe_url(db.database_url({}))}" in err
    assert "will be retried" in err
    assert redis_import.imported({}) == {}
    audit.append_audit({}, action="still works")
    assert audit.list_audit({})[0]["action"] == "still works"


def test_setup_lock_is_reentrant_within_a_thread(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A migration requested while the import holds the lock must not wait on itself."""
    import threading

    monkeypatch.setenv("RESTORE_ENGINE_DATABASE_URL", f"sqlite:///{tmp_path / 'fresh.db'}")
    db.dispose_all()
    finished = threading.Event()

    def run() -> None:
        with db._setup_lock({}):
            db.upgrade({})
            audit.append_audit({}, action="inside")
        finished.set()

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout=20)
    assert finished.is_set(), "setup lock deadlocked on itself"


def test_command_line_import_finishes(tmp_path: Any) -> None:
    """python -m app.db import-redis must not deadlock (it once did)."""
    import os
    import subprocess
    import sys

    cfg = tmp_path / "cfg.yaml"
    # Nothing listens on port 9; the import fails fast after migrating.
    cfg.write_text(f"redis:\n  url: redis://127.0.0.1:9/0\ndatabase:\n  data_dir: {tmp_path}\n")
    env = {k: v for k, v in os.environ.items() if k != "RESTORE_ENGINE_DATABASE_URL"}
    env["RESTORE_ENGINE_CONFIG"] = str(cfg)
    out = subprocess.run(
        [sys.executable, "-m", "app.db", "upgrade"], env=env, capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 0, out.stderr
    assert "revision 0004" in out.stdout
    out = subprocess.run(
        [sys.executable, "-m", "app.db", "import-redis"], env=env, capture_output=True, text=True, timeout=60
    )
    assert out.returncode != 0 and "Connection" in (out.stderr + out.stdout)


def test_import_copies_plans_runs_and_cleanups() -> None:
    from app import plans

    def doc(**d: Any) -> str:
        return json.dumps(d)

    snap = RedisSnapshot(
        sets={
            "restore:groups": {"g1"},
            "restore:locations": {"l1"},
            "restore:plans": {"p1", "missing"},
            "restore:planruns": {"run-old", "run-live"},
        },
        strings={
            "restore:group:g1": doc(id="g1", name="Web", vmids=[101], created_at="2026-11-01T00:00:00+00:00"),
            "restore:location:l1": doc(id="l1", name="DR", node="pve", storage="local-lvm", vmid_start=900),
            "restore:plan:p1": doc(id="p1", name="App", group_ids=["g1"], location_id="l1", verification="VERIFIED"),
            "restore:planrun:run-old": doc(id="run-old", plan_id="p1", status="COMPLETED", started_at="2026-11-02T00:00:00+00:00"),
            "restore:planrun:run-live": doc(id="run-live", plan_id="p1", status="RUNNING", started_at="2026-11-03T00:00:00+00:00", drill=True),
        },
        hashes={
            "restore:cleanup:abc123": {"batch_id": "abc123", "status": "completed", "results": json.dumps([{"vmid": 900, "ok": True}]), "plan_run_id": "run-old"},
            "restore:cleanup:def456": {"batch_id": "def456", "status": "running", "results": "[]"},
        },
        ttls={"restore:cleanup:abc123": 3600},
    )
    done = redis_import.import_all(snap, {})
    assert {k: done[k] for k in ("groups", "locations", "plans", "plan_runs", "cleanups")} == {
        "groups": 1, "locations": 1, "plans": 1, "plan_runs": 2, "cleanups": 2,
    }

    assert plans.get_group(None, {}, "g1")["vmids"] == [101]
    assert plans.get_location(None, {}, "l1")["vmid_start"] == 900
    assert [p["id"] for p in plans.list_plans(None, {})] == ["p1"]
    assert [run["id"] for run in plans.list_plan_runs(None, {}, plan_id="p1")] == ["run-live", "run-old"]
    # The running run is found again without Redis's active set.
    assert plans.find_running_plan_run(None, {})["id"] == "run-live"

    kept = plans.get_cleanup_progress(None, {}, "abc123")
    assert kept["results"] == [{"vmid": 900, "ok": True}] and kept["plan_run_id"] == "run-old"
    from sqlalchemy import select

    from app.tables import cleanups

    with db.engine({}).connect() as conn:
        expiry = dict(conn.execute(select(cleanups.c.id, cleanups.c.expires_at)).all())
    assert expiry["def456"] is None
    assert expiry["abc123"] > audit.utc_now_iso()


def test_cleanup_progress_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    from app import plans

    cfg = {"worker": {"job_ttl_sec": 1}}
    plans._save_cleanup_progress(None, cfg, {"batch_id": "b1", "status": "completed", "results": [1]})
    assert plans.get_cleanup_progress(None, cfg, "b1")["results"] == [1]
    monkeypatch.setattr(plans, "utc_now_iso", lambda: "2999-01-01T00:00:00+00:00")
    assert plans.get_cleanup_progress(None, cfg, "b1") is None


def test_import_copies_jobs_and_logs() -> None:
    from sqlalchemy import select

    from app import jobstore, worker
    from app.tables import jobs

    def job(job_id: str, state: str, **extra: str) -> dict[str, str]:
        return {
            "job_id": job_id,
            "state": state,
            "proxmox_node": "pve",
            "proxmox_vmid": "900",
            "created_at": "2026-11-01T00:00:00+00:00",
            "updated_at": "2026-11-01T00:00:00+00:00",
            **extra,
        }

    snap = RedisSnapshot(
        hashes={
            "restore:job:done": job("done", "COMPLETED"),
            "restore:job:queued": job("queued", "PENDING"),
            "restore:job:waiting": job("waiting", "RESTORING", pve_upid="UPID:pve:1"),
            "restore:job:stamped": job("stamped", "RESTORING", pve_upid="UPID:pve:2", managed_marked="1"),
            "restore:job:early": job("early", "RESTORING"),
        },
        lists={"restore:job:done:log": ['{"message": "one"}', '{"message": "two"}']},
        ttls={"restore:job:done": 3600},
    )
    done = redis_import.import_all(snap, {})
    assert done["jobs"] == 5
    assert jobstore.get({}, "done")["state"] == "COMPLETED"
    assert jobstore.read_log({}, "done") == ['{"message": "one"}', '{"message": "two"}']

    with db.engine({}).connect() as conn:
        rows = {row.id: row for row in conn.execute(select(jobs))}
    # A finished job keeps the time it had left; unfinished ones get a lapsed claim.
    assert rows["done"].expires_at and rows["done"].worker_id is None
    assert {k for k, row in rows.items() if row.worker_id} == {"queued", "waiting", "stamped", "early"}
    assert set(jobstore.expired_claims({})) == {"queued", "waiting", "stamped", "early"}
    # Where each restoring job stood, for recovery.
    assert jobstore.get({}, "waiting")["phase"] == worker.PHASE_RESTORE_TASK
    assert jobstore.get({}, "stamped")["phase"] == worker.PHASE_POST_RESTORE
    assert jobstore.get({}, "early")["phase"] == worker.PHASE_SUBMIT

    assert redis_import.import_all(snap, {}) == {}


def test_sqlite_on_container_layer_warns_only_without_a_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "sqlite:////app/data/restore-engine.db"
    mounts: set[str] = set()
    monkeypatch.setattr(db.os.path, "ismount", lambda p: str(p) in mounts)
    # Outside a container there is nothing to warn about.
    assert not db.sqlite_on_container_layer(url, in_container=False)
    # In a container with no volume: the file is on the container layer.
    assert db.sqlite_on_container_layer(url, in_container=True)
    # A volume at /app/data (the 0.5 Compose file) or at /app keeps it.
    mounts.add("/app/data")
    assert not db.sqlite_on_container_layer(url, in_container=True)
    mounts.clear()
    mounts.add("/app")
    assert not db.sqlite_on_container_layer(url, in_container=True)
    assert not db.sqlite_on_container_layer("postgresql+psycopg://u@h/d", in_container=True)


def _second_database(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """Point the app at a new, empty SQLite database (as after moving stores)."""
    url = f"sqlite:///{tmp_path / 'second.db'}"
    db.dispose_all()
    monkeypatch.setenv("RESTORE_ENGINE_DATABASE_URL", url)
    db.upgrade({})
    return url


def test_new_database_does_not_import_redis_records_again(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    snap = _snapshot()
    assert redis_import.import_all(snap, {})["audit"] == 2
    first = db.safe_url(db.database_url({}))
    marked = redis_import.imported_elsewhere(snap, {})
    assert set(marked) == set(redis_import.IMPORTERS)
    assert marked["audit"]["database"] == first and marked["audit"]["count"] == 2

    _second_database(tmp_path, monkeypatch)
    assert redis_import.import_all(snap, {}) == {}
    assert audit.list_audit({}) == []
    assert set(redis_import.skipped_kinds(snap, {})) == set(redis_import.IMPORTERS)

    capsys.readouterr()
    db.prepare({}, snap)
    err = capsys.readouterr().err
    assert "not importing" in err and "import-redis --force" in err and first in err

    # --force copies them into this database too, once.
    assert redis_import.import_all(snap, {}, force=True)["audit"] == 2
    assert len(audit.list_audit({})) == 2
    assert redis_import.skipped_kinds(snap, {}) == {}
    assert redis_import.import_all(snap, {}, force=True) == {}


def test_database_imported_before_the_marker_writes_it(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.5/0.6 installs: the database knows what it imported; Redis learns it."""
    assert redis_import.import_all(_snapshot(), {})["reports"] == 2
    fresh = _snapshot()  # same Redis data, no marker yet
    assert redis_import.import_all(fresh, {}) == {}
    assert set(redis_import.imported_elsewhere(fresh, {})) == set(redis_import.IMPORTERS)

    _second_database(tmp_path, monkeypatch)
    assert redis_import.import_all(fresh, {}) == {}
