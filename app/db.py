"""SQL store: engine, schema migrations and the first-start import from Redis.

The database is chosen at deployment time:

- ``RESTORE_ENGINE_DATABASE_URL`` (environment), else
- ``database.url`` in config.yaml, else
- a SQLite file ``restore-engine.db`` in the data directory
  (``RESTORE_ENGINE_DATA_DIR``, else ``database.data_dir``, else ``./data``).

Any SQLAlchemy URL works; ``postgresql://...`` uses psycopg 3.

Redis keeps only the work queue and short-lived coordination keys. Records
(audit log, reports, and in later releases plans and jobs) live here.

Command line (run where config.yaml is, or set RESTORE_ENGINE_CONFIG)::

    python -m app.db upgrade         apply migrations
    python -m app.db import-redis    copy records from Redis (each kind once;
                                     --force also into a second database)
    python -m app.db status          database URL (password hidden), revision, imports
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.engine import make_url

log = logging.getLogger("restore-db")

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
SQLITE_FILENAME = "restore-engine.db"

_engines: dict[str, Engine] = {}
_migrated: set[str] = set()
_lock = threading.Lock()
# Threads that hold the setup lock: a nested request must not wait on itself.
_setup_held = threading.local()


def data_dir(cfg: dict[str, Any] | None) -> Path:
    env = (os.environ.get("RESTORE_ENGINE_DATA_DIR") or "").strip()
    if env:
        return Path(env).expanduser()
    configured = str(((cfg or {}).get("database") or {}).get("data_dir") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return ROOT / "data"


def database_url(cfg: dict[str, Any] | None) -> str:
    env = (os.environ.get("RESTORE_ENGINE_DATABASE_URL") or "").strip()
    if env:
        return _normalize(env)
    configured = str(((cfg or {}).get("database") or {}).get("url") or "").strip()
    if configured:
        return _normalize(configured)
    return f"sqlite:///{data_dir(cfg) / SQLITE_FILENAME}"


def _normalize(url: str) -> str:
    # Plain postgresql:// would pick psycopg2, which is not installed.
    if url.startswith("postgresql://") or url.startswith("postgres://"):
        return "postgresql+psycopg://" + url.split("://", 1)[1]
    return url


def safe_url(url: str) -> str:
    """The URL with any password hidden, for logs and status output."""
    try:
        return make_url(url).render_as_string(hide_password=True)
    except Exception:
        return "<unparseable database URL>"


def is_sqlite(url: str) -> bool:
    return url.startswith("sqlite")


def _sqlite_pragmas(dbapi_conn: Any, _record: Any) -> None:
    cur = dbapi_conn.cursor()
    # WAL lets the API read while the worker writes; busy_timeout waits for a
    # lock instead of failing at once.
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA busy_timeout=10000")
    cur.execute("PRAGMA foreign_keys=ON")
    cur.close()


def _engine_for_url(url: str) -> Engine:
    with _lock:
        eng = _engines.get(url)
        if eng is not None:
            return eng
        if is_sqlite(url):
            path = make_url(url).database
            if path and path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            eng = create_engine(url, connect_args={"timeout": 10})
            event.listen(eng, "connect", _sqlite_pragmas)
        else:
            eng = create_engine(url, pool_pre_ping=True)
        _engines[url] = eng
        return eng


def engine(cfg: dict[str, Any] | None) -> Engine:
    """The engine for this config, with migrations applied once per process."""
    url = database_url(cfg)
    eng = _engine_for_url(url)
    if url not in _migrated:
        upgrade(cfg)
    return eng


@contextlib.contextmanager
def begin(cfg: dict[str, Any] | None) -> Iterator[Any]:
    """A connection in a transaction: committed on success, rolled back on error."""
    with engine(cfg).begin() as conn:
        yield conn


def dispose_all() -> None:
    """Drop cached engines (tests switch databases between cases)."""
    with _lock:
        for eng in _engines.values():
            eng.dispose()
        _engines.clear()
        _migrated.clear()


@contextlib.contextmanager
def _setup_lock(cfg: dict[str, Any] | None) -> Iterator[None]:
    """Serialize migrations and the Redis import across the API and workers.

    Re-entrant within a thread: a migration started while the import holds
    the lock runs under that same lock instead of waiting for it.
    """
    if getattr(_setup_held, "depth", 0):
        _setup_held.depth += 1
        try:
            yield
        finally:
            _setup_held.depth -= 1
        return
    _setup_held.depth = 1
    try:
        with _setup_lock_acquire(cfg):
            yield
    finally:
        _setup_held.depth = 0


@contextlib.contextmanager
def _setup_lock_acquire(cfg: dict[str, Any] | None) -> Iterator[None]:
    url = database_url(cfg)
    if is_sqlite(url):
        path = make_url(url).database
        if not path or path == ":memory:":
            yield
            return
        lock_path = Path(f"{path}.setup.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
        return
    eng = _engine_for_url(url)
    with eng.connect() as conn:
        # Session-level advisory lock; released explicitly and on disconnect.
        conn.execute(text("SELECT pg_advisory_lock(727001)"))
        conn.commit()
        try:
            yield
        finally:
            conn.execute(text("SELECT pg_advisory_unlock(727001)"))
            conn.commit()


def _alembic_config(url: str) -> Any:
    from alembic.config import Config

    acfg = Config()
    acfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    # ConfigParser interpolation: a literal % in a password must be doubled.
    acfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return acfg


def upgrade(cfg: dict[str, Any] | None) -> None:
    """Apply all migrations to the configured database (idempotent)."""
    from alembic import command

    url = database_url(cfg)
    with _setup_lock(cfg):
        eng = _engine_for_url(url)
        with eng.begin() as conn:
            acfg = _alembic_config(url)
            acfg.attributes["connection"] = conn
            command.upgrade(acfg, "head")
    _migrated.add(url)


def current_revision(cfg: dict[str, Any] | None) -> str | None:
    from alembic.runtime.migration import MigrationContext

    with engine(cfg).connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def sqlite_on_container_layer(url: str, *, in_container: bool | None = None) -> bool:
    """True when a SQLite file would live in the container's own filesystem.

    That file is lost when the container is recreated, which happens when a
    0.4.x Compose file (without the restore-data volume) runs a 0.5 image.
    """
    if not is_sqlite(url):
        return False
    if in_container is None:
        in_container = os.path.exists("/.dockerenv")
    if not in_container:
        return False
    database = make_url(url).database or ""
    if not database or database == ":memory:":
        return False
    folder = Path(database).resolve().parent
    for path in (folder, *folder.parents):
        if path == Path("/"):
            break
        if os.path.ismount(path):
            return False
    return True


def prepare(cfg: dict[str, Any], redis_client: Any | None) -> None:
    """Startup for the API and the worker: migrate, then import from Redis.

    A failed Redis import is logged and retried at the next start; records
    written meanwhile are kept, and the import adds the older ones.
    """
    url = database_url(cfg)
    # Same style as the app's other startup notices: visible under uvicorn.
    print(f"restore-engine: database {safe_url(url)}", file=sys.stderr, flush=True)
    if sqlite_on_container_layer(url):
        print(
            "restore-engine: warning: the SQLite database is not on a volume and will be lost "
            "when this container is recreated; mount a volume at its folder "
            "(the 0.5 Compose file mounts restore-data at /app/data)",
            file=sys.stderr,
            flush=True,
        )
    upgrade(cfg)
    if redis_client is None:
        return
    from app import redis_import

    with _setup_lock(cfg):
        try:
            done = redis_import.import_all(redis_client, cfg)
        except Exception as exc:
            print(
                f"restore-engine: warning: import from Redis failed ({exc}); "
                "it will be retried at the next start",
                file=sys.stderr,
                flush=True,
            )
            return
    for kind, count in done.items():
        print(f"restore-engine: imported {count} {kind} record(s) from Redis", file=sys.stderr, flush=True)
    try:
        skipped = redis_import.skipped_kinds(redis_client, cfg)
    except Exception:
        skipped = {}
    if skipped:
        where = sorted({str(d.get("database") or "another database") for d in skipped.values()})
        print(
            f"restore-engine: not importing {', '.join(sorted(skipped))} from Redis again: "
            f"already imported into {', '.join(where)}. To copy them into this database anyway: "
            "python -m app.db import-redis --force",
            file=sys.stderr,
            flush=True,
        )


def _main(argv: list[str]) -> int:
    import yaml

    from app import redis_import

    usage = "usage: python -m app.db {upgrade|import-redis [--force]|status}"
    force = argv[1:] == ["--force"] and argv[:1] == ["import-redis"]
    if not (len(argv) == 1 or force) or argv[0] not in {"upgrade", "import-redis", "status"}:
        print(usage)
        return 2
    cfg_path = Path(os.environ.get("RESTORE_ENGINE_CONFIG") or (ROOT / "config.yaml")).expanduser()
    with cfg_path.open(encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    cmd = argv[0]
    if cmd == "upgrade":
        upgrade(cfg)
        print(f"Database at revision {current_revision(cfg)}: {safe_url(database_url(cfg))}")
        return 0
    if cmd == "import-redis":
        import redis

        r = redis.from_url(cfg["redis"]["url"], decode_responses=True)
        upgrade(cfg)
        with _setup_lock(cfg):
            done = redis_import.import_all(r, cfg, force=force)
        for kind, count in done.items():
            print(f"Imported {count} {kind} record(s)")
        skipped = redis_import.skipped_kinds(r, cfg)
        for kind, details in sorted(skipped.items()):
            print(
                f"Skipped {kind}: already imported into {details.get('database') or 'another database'} "
                f"at {details.get('imported_at') or '?'}; use --force to copy it into this database"
            )
        if not done and not skipped:
            print("Nothing to import: every kind was imported before.")
        return 0
    print(f"Database: {safe_url(database_url(cfg))}")
    print(f"Revision: {current_revision(cfg)}")
    for kind, row in sorted(redis_import.imported(cfg).items()):
        print(f"Imported from Redis: {kind} ({row['count']} at {row['imported_at']})")
    return 0


if __name__ == "__main__":
    # Run through app.db, not this __main__ copy, so there is one set of
    # engines and one record of what was migrated.
    from app import db as _db

    raise SystemExit(_db._main(sys.argv[1:]))
