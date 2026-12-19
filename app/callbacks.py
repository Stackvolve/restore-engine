"""Signed completion callbacks (docs/CHANGE_CONTRACT.md).

A start may name a ``callback_url``. When the restore job (``job.finished``)
or the plan run (``plan_run.finished``) reaches a final state, restore-engine
POSTs a signed JSON message to that URL, so the caller does not have to poll.

Callbacks are off unless the operator sets, in config.yaml::

    change_contract:
      callbacks:
        allowed_hosts: ["gw.example.com", "*.example.com:8443"]
        secret: "..."          # 32+ characters; or RESTORE_ENGINE_CALLBACK_SECRET
        allow_http: false      # lab only
        verify_ssl: true

- Only https URLs (http only with ``allow_http``), with no credentials and a
  host on the allowlist, so a caller cannot make restore-engine send requests
  to arbitrary internal addresses. Redirects are never followed.
- Each message is signed with HMAC-SHA256 over ``<timestamp>.<body>``, the
  same scheme as GuestOS.

The ``callbacks`` table holds each URL (never returned by the API) and is the
delivery queue. The worker runs ``run_once`` every few seconds in its own
thread: ``sweep`` notices targets that reached a final state, whichever code
path got them there, and ``deliver_due`` sends what is due, retrying network
errors, 5xx, 408 and 429.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
from sqlalchemy import and_, delete, insert, or_, select, update

from app import db, jobstore
from app.tables import callbacks as callbacks_table

log = logging.getLogger("restore-callbacks")

JOB_EVENT = "job.finished"
PLAN_RUN_EVENT = "plan_run.finished"
EVENT_HEADER = "X-RestoreEngine-Event"
DELIVERY_HEADER = "X-RestoreEngine-Delivery"
SIGNATURE_HEADER = "X-RestoreEngine-Signature"
SECRET_ENV = "RESTORE_ENGINE_CALLBACK_SECRET"
MIN_SECRET_LENGTH = 32
MAX_URL_LENGTH = 2048
MAX_ATTEMPTS = 7  # waits of 30 s, 1, 2, 4, 8 and 16 minutes between them
SEND_LEASE = timedelta(seconds=60)
REPORT_GRACE = timedelta(seconds=60)  # how long a finished run may wait for its report
KEEP_FINISHED = timedelta(days=30)
TIMEOUT = (5, 15)

JOB_FINAL = frozenset({"COMPLETED", "FAILED", "CANCELLED"})
RUN_FINAL = frozenset({"COMPLETED", "FAILED", "CANCELLED"})
_DEFAULT_PORTS = {"https": 443, "http": 80}
_VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"


class CallbackError(ValueError):
    """A callback URL that this server will not call."""


# --- configuration and URL checks ---------------------------------------------------


def _settings(cfg: dict[str, Any] | None) -> dict[str, Any]:
    return dict(((cfg or {}).get("change_contract") or {}).get("callbacks") or {})


def _secret(cfg: dict[str, Any] | None) -> str:
    env = (os.environ.get(SECRET_ENV) or "").strip()
    if env:
        return env
    return str(_settings(cfg).get("secret") or "").strip()


def _allowed_entries(cfg: dict[str, Any] | None) -> list[tuple[str, int | None]]:
    """Parsed ``allowed_hosts``: ``(host, port_or_None)`` pairs."""
    raw = _settings(cfg).get("allowed_hosts") or []
    items = raw.split(",") if isinstance(raw, str) else [str(x) for x in raw]
    entries: list[tuple[str, int | None]] = []
    for item in items:
        item = item.strip().lower()
        if not item:
            continue
        try:
            parts = urlsplit("//" + item)
            host, port = parts.hostname, parts.port
        except ValueError:
            log.warning("change_contract.callbacks.allowed_hosts: ignoring invalid entry %r", item)
            continue
        if host:
            entries.append((host, port))
    return entries


def enabled(cfg: dict[str, Any] | None) -> bool:
    return bool(_allowed_entries(cfg)) and len(_secret(cfg)) >= MIN_SECRET_LENGTH


def misconfigured(cfg: dict[str, Any] | None) -> bool:
    """Hosts are set but the secret is missing or short: callbacks stay off."""
    return bool(_allowed_entries(cfg)) and len(_secret(cfg)) < MIN_SECRET_LENGTH


def _host_matches(entry_host: str, entry_port: int | None, host: str, port: int | None) -> bool:
    if entry_port != port:
        return False
    if entry_host.startswith("*."):
        suffix = entry_host[1:]  # ".example.com": subdomains only
        return host.endswith(suffix) and len(host) > len(suffix)
    return host == entry_host


def validate_url(cfg: dict[str, Any] | None, url: Any) -> str:
    """Return ``url`` when this server may call it, else raise CallbackError."""
    if not enabled(cfg):
        raise CallbackError(
            "Completion callbacks are not enabled on this server "
            "(set change_contract.callbacks.allowed_hosts and secret)."
        )
    if not isinstance(url, str):
        raise CallbackError("callback_url is not a valid URL.")
    url = url.strip()
    if not url or len(url) > MAX_URL_LENGTH or any(c.isspace() or ord(c) < 32 for c in url):
        raise CallbackError("callback_url is not a valid URL.")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise CallbackError("callback_url is not a valid URL.") from exc
    scheme = parts.scheme.lower()
    allow_http = bool(_settings(cfg).get("allow_http", False))
    if scheme != "https" and not (scheme == "http" and allow_http):
        raise CallbackError("callback_url must use https.")
    if "@" in parts.netloc:
        raise CallbackError("callback_url must not contain credentials.")
    if parts.fragment:
        raise CallbackError("callback_url must not contain a fragment.")
    host = (parts.hostname or "").lower()
    if not host:
        raise CallbackError("callback_url is not a valid URL.")
    if port == _DEFAULT_PORTS[scheme]:
        port = None
    if not any(_host_matches(h, p, host, port) for h, p in _allowed_entries(cfg)):
        shown = f"{host}:{port}" if port else host
        raise CallbackError(f"callback_url host {shown} is not in change_contract.callbacks.allowed_hosts.")
    return url


def callback_host(url: str | None) -> str | None:
    try:
        return urlsplit(url or "").hostname
    except ValueError:
        return None


def sign(timestamp: str, body: bytes, secret: str) -> str:
    return hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


# --- registration and status ----------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(when: datetime) -> str:
    return when.isoformat(timespec="microseconds")


def register(cfg: dict[str, Any], kind: str, target_ids: Iterable[str], url: str) -> None:
    """Ask for a callback when each target (job or plan run) reaches a final state."""
    now = _iso(_now())
    rows = [
        {
            "id": str(uuid.uuid4()),
            "kind": kind,
            "target_id": str(tid),
            "url": url,
            "status": "waiting",
            "attempts": 0,
            "next_attempt_at": None,
            "lease_until": None,
            "last_result": "",
            "created_at": now,
            "updated_at": now,
        }
        for tid in target_ids
    ]
    if not rows:
        return
    with db.begin(cfg) as conn:
        conn.execute(insert(callbacks_table), rows)


def status_for(cfg: dict[str, Any], kind: str, target_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """``{target_id: {"host", "status", "attempts"}}``; the URL is never returned."""
    ids = [str(t) for t in target_ids]
    if not ids:
        return {}
    query = select(
        callbacks_table.c.target_id,
        callbacks_table.c.url,
        callbacks_table.c.status,
        callbacks_table.c.attempts,
    ).where(callbacks_table.c.kind == kind, callbacks_table.c.target_id.in_(ids))
    with db.engine(cfg).connect() as conn:
        rows = conn.execute(query).all()
    return {
        row.target_id: {
            "host": callback_host(row.url),
            # "sending" is an internal step of "pending".
            "status": "pending" if row.status == "sending" else row.status,
            "attempts": row.attempts,
        }
        for row in rows
    }


# --- sweep: targets that reached a final state -----------------------------------------


def _target_state(cfg: dict[str, Any], kind: str, target_id: str, now: datetime) -> str:
    """'final', 'open' or 'gone' for one target."""
    if kind == "job":
        data = jobstore.get(cfg, target_id)
        if not data:
            return "gone"
        return "final" if data.get("state") in JOB_FINAL else "open"
    from app import plans as plans_module

    run = plans_module.get_plan_run(None, cfg, target_id)  # type: ignore[arg-type]
    if not run:
        return "gone"
    if run.get("status") not in RUN_FINAL:
        return "open"
    if run.get("report_id"):
        return "final"
    # The report is written just after the run ends; wait for it a little.
    finished = _parse_iso(run.get("finished_at") or run.get("updated_at") or "")
    return "final" if finished is None or now - finished >= REPORT_GRACE else "open"


def _parse_iso(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def sweep(cfg: dict[str, Any], *, now: datetime | None = None) -> int:
    """Move waiting callbacks whose target is final to pending. Returns how many."""
    now = now or _now()
    with db.engine(cfg).connect() as conn:
        waiting = conn.execute(
            select(callbacks_table.c.id, callbacks_table.c.kind, callbacks_table.c.target_id).where(
                callbacks_table.c.status == "waiting"
            )
        ).all()
    moved = 0
    for row in waiting:
        state = _target_state(cfg, row.kind, row.target_id, now)
        if state == "open":
            continue
        values: dict[str, Any] = {"updated_at": _iso(now)}
        if state == "gone":
            values.update(status="failed", last_result=f"{row.kind} no longer exists")
        else:
            values.update(status="pending", next_attempt_at=_iso(now))
            moved += 1
        with db.begin(cfg) as conn:
            conn.execute(
                update(callbacks_table)
                .where(callbacks_table.c.id == row.id, callbacks_table.c.status == "waiting")
                .values(**values)
            )
    return moved


def prune(cfg: dict[str, Any], *, now: datetime | None = None) -> int:
    """Drop delivered and failed rows older than 30 days."""
    cutoff = _iso((now or _now()) - KEEP_FINISHED)
    with db.begin(cfg) as conn:
        res = conn.execute(
            delete(callbacks_table).where(
                callbacks_table.c.status.in_(("delivered", "failed")),
                callbacks_table.c.updated_at < cutoff,
            )
        )
    return int(res.rowcount or 0)


# --- delivery ------------------------------------------------------------------------------


def _version() -> str:
    override = (os.environ.get("RESTORE_ENGINE_VERSION") or "").strip()
    if override:
        return override
    try:
        return _VERSION_FILE.read_text(encoding="utf-8").strip() or "0.0.0"
    except OSError:
        return "0.0.0"


def _payload(cfg: dict[str, Any], kind: str, target_id: str) -> tuple[str, dict[str, Any]] | None:
    """The event name and its object, or None when the target is gone."""
    if kind == "job":
        data = jobstore.get(cfg, target_id)
        if not data:
            return None
        from app.job_records import job_record

        return JOB_EVENT, {"job": job_record(data).model_dump(exclude={"callback"})}
    from app import plans as plans_module

    run = plans_module.get_plan_run(None, cfg, target_id)  # type: ignore[arg-type]
    if not run:
        return None
    aggregated = plans_module.aggregate_plan_run(None, cfg, run)  # type: ignore[arg-type]
    aggregated.pop("callback", None)
    return PLAN_RUN_EVENT, {"plan_run": aggregated, "report_id": run.get("report_id") or ""}


def _claim_due(cfg: dict[str, Any], now: datetime, limit: int) -> list[Any]:
    stamp = _iso(now)
    due = or_(
        and_(callbacks_table.c.status == "pending", callbacks_table.c.next_attempt_at <= stamp),
        # A sender that died mid-send: its lease lapsed.
        and_(callbacks_table.c.status == "sending", callbacks_table.c.lease_until <= stamp),
    )
    with db.engine(cfg).connect() as conn:
        candidates = conn.execute(select(callbacks_table).where(due).limit(limit)).all()
    claimed = []
    for row in candidates:
        with db.begin(cfg) as conn:
            res = conn.execute(
                update(callbacks_table)
                .where(callbacks_table.c.id == row.id, callbacks_table.c.status == row.status)
                .where(
                    or_(
                        callbacks_table.c.lease_until.is_(None),
                        callbacks_table.c.lease_until == row.lease_until,
                    )
                )
                .values(status="sending", lease_until=_iso(now + SEND_LEASE), updated_at=stamp)
            )
        if res.rowcount == 1:
            claimed.append(row)
    return claimed


def _note(cfg: dict[str, Any], kind: str, target_id: str, message: str, level: str = "INFO") -> None:
    if kind != "job":
        return
    try:
        jobstore.append_log(
            cfg,
            target_id,
            {"ts": _iso(_now()), "level": level, "stage": "CALLBACK", "message": message},
        )
    except Exception:
        log.exception("Could not log the callback for job %s", target_id)


def _finish_row(cfg: dict[str, Any], row_id: str, **values: Any) -> None:
    with db.begin(cfg) as conn:
        conn.execute(
            update(callbacks_table)
            .where(callbacks_table.c.id == row_id)
            .values(lease_until=None, updated_at=_iso(_now()), **values)
        )


def _deliver(cfg: dict[str, Any], row: Any, post: Callable[..., Any]) -> str:
    attempt = int(row.attempts or 0) + 1
    try:
        # Checked again at send time: the allowlist may have changed since the start.
        url = validate_url(cfg, row.url)
    except CallbackError as exc:
        _finish_row(cfg, row.id, status="failed", attempts=attempt - 1, last_result=str(exc)[:500])
        _note(cfg, row.kind, row.target_id, f"Callback not sent: {exc}", "WARNING")
        return "failed"
    built = _payload(cfg, row.kind, row.target_id)
    if built is None:
        _finish_row(cfg, row.id, status="failed", last_result=f"{row.kind} no longer exists")
        return "failed"
    event, obj = built
    body = json.dumps(
        {
            "event": event,
            "delivery_id": row.id,
            "attempt": attempt,
            "sent_at": _now().strftime("%Y-%m-%dT%H:%M:%SZ"),
            **obj,
        },
        separators=(",", ":"),
        sort_keys=True,
        default=str,
    ).encode()
    timestamp = str(int(time.time()))
    headers = {
        "Content-Type": "application/json",
        "User-Agent": f"Stackvolve-RestoreEngine/{_version()}",
        EVENT_HEADER: event,
        DELIVERY_HEADER: row.id,
        SIGNATURE_HEADER: f"t={timestamp},v1={sign(timestamp, body, _secret(cfg))}",
    }
    host = callback_host(url)
    status_code: int | None = None
    problem = ""
    try:
        resp = post(
            url,
            data=body,
            headers=headers,
            timeout=TIMEOUT,
            allow_redirects=False,
            verify=bool(_settings(cfg).get("verify_ssl", True)),
        )
        status_code = int(resp.status_code)
    except requests.RequestException as exc:
        problem = type(exc).__name__

    if status_code is not None and 200 <= status_code < 300:
        result = f"HTTP {status_code}"
        _finish_row(cfg, row.id, status="delivered", attempts=attempt, last_result=result)
        _note(cfg, row.kind, row.target_id, f"Callback delivered to {host} ({result}, attempt {attempt}).")
        return "delivered"

    what = f"HTTP {status_code}" if status_code is not None else problem
    retryable = status_code is None or status_code >= 500 or status_code in (408, 429)
    if retryable and attempt < MAX_ATTEMPTS:
        wait = timedelta(seconds=min(30 * 2 ** (attempt - 1), 1800))
        _finish_row(
            cfg,
            row.id,
            status="pending",
            attempts=attempt,
            next_attempt_at=_iso(_now() + wait),
            last_result=what,
        )
        _note(cfg, row.kind, row.target_id, f"Callback to {host} failed ({what}) on attempt {attempt}; will retry.", "WARNING")
        return "retry"
    _finish_row(cfg, row.id, status="failed", attempts=attempt, last_result=what)
    _note(cfg, row.kind, row.target_id, f"Callback to {host} failed ({what}) after {attempt} attempt(s).", "WARNING")
    return "failed"


def deliver_due(
    cfg: dict[str, Any],
    *,
    now: datetime | None = None,
    post: Callable[..., Any] = requests.post,
    limit: int = 20,
) -> dict[str, int]:
    """Send the callbacks that are due. Returns counts by outcome."""
    counts: dict[str, int] = {}
    for row in _claim_due(cfg, now or _now(), limit):
        try:
            outcome = _deliver(cfg, row, post)
        except Exception:
            log.exception("Callback %s failed unexpectedly", row.id)
            # Leave it 'sending': the lease lapses and it is tried again.
            outcome = "error"
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def run_once(cfg: dict[str, Any], *, post: Callable[..., Any] = requests.post) -> dict[str, int]:
    sweep(cfg)
    return deliver_due(cfg, post=post)


def delivery_loop(load_config: Callable[[], dict[str, Any]], *, interval: float = 5.0) -> None:
    """Worker thread: deliver callbacks every few seconds, prune once an hour."""
    warned = False
    last_prune = 0.0
    while True:
        try:
            cfg = load_config()
            if misconfigured(cfg) and not warned:
                log.warning(
                    "change_contract.callbacks.allowed_hosts is set but the secret is missing "
                    "or shorter than %s characters: completion callbacks stay off.",
                    MIN_SECRET_LENGTH,
                )
                warned = True
            run_once(cfg)
            if time.time() - last_prune > 3600:
                last_prune = time.time()
                prune(cfg)
        except Exception:
            log.exception("Callback delivery pass failed")
        time.sleep(interval)


__all__ = [
    "CallbackError",
    "callback_host",
    "delivery_loop",
    "deliver_due",
    "enabled",
    "register",
    "run_once",
    "sign",
    "status_for",
    "sweep",
    "validate_url",
]
