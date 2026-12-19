"""Restore worker: takes jobs from the Redis queue and runs PBS archive -> Proxmox VE restores."""

from __future__ import annotations

import logging
import os
import socket
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import redis
import yaml

from app.pve_client import (
    TaskCancelled,
    add_qemu_to_ha,
    apply_network_isolation,
    connect_proxmox,
    get_qemu_config,
    get_qemu_guest_hostname,
    hostname_matches_pve_name,
    mark_qemu_managed_by_tool,
    MANAGED_TAG,
    pve_exitstatus_is_success,
    start_qemu_vm,
    stop_qemu_vm,
    submit_restore,
    wait_for_qemu_agent,
    wait_for_task,
)
from app.progress_parse import metrics_mapping_from_tick, parse_restore_progress, safe_float, safe_int
from app.pbs_wire import estimate_wire_compression_for_job
from app.queue_control import is_queue_paused
from app.states import RestoreState
from app import plans as plans_module
from app import jobstore
from app.jobs import enqueue_restores


_cfg_path_override = (os.environ.get("RESTORE_ENGINE_CONFIG") or "").strip()
CONFIG_PATH = (
    Path(_cfg_path_override).expanduser()
    if _cfg_path_override
    else Path(__file__).resolve().parent.parent / "config.yaml"
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger("restore-worker")


# Where a running job is, for restart recovery (job field ``phase``).
PHASE_SUBMIT = "submit"
PHASE_RESTORE_TASK = "restore_task"
PHASE_POST_RESTORE = "post_restore"


def load_config() -> dict[str, Any]:
    with CONFIG_PATH.open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def append_log(
    r: redis.Redis,
    cfg: dict[str, Any],
    job_id: str,
    level: str,
    stage: str,
    message: str,
) -> None:
    payload = {
        "ts": utc_now_iso(),
        "level": level,
        "stage": stage,
        "message": message,
    }
    jobstore.append_log(cfg, job_id, payload)


def note_pve_task_warnings(
    r: redis.Redis,
    cfg: dict[str, Any],
    job_id: str,
    status: dict[str, Any] | None,
    *,
    what: str,
) -> None:
    """Record Proxmox soft-success warnings (e.g. WARNINGS: 1 / no efidisk) without failing."""
    if not status:
        return
    exitstatus = str(status.get("exitstatus") or "").strip()
    if not exitstatus or exitstatus.lower() == "ok":
        return
    if pve_exitstatus_is_success(exitstatus):
        append_log(
            r,
            cfg,
            job_id,
            "WARN",
            "RESTORING",
            f"{what} completed with PVE warnings ({exitstatus}) — job continues",
        )


def set_state(r: redis.Redis, cfg: dict[str, Any], job_id: str, state: RestoreState, **extra: str) -> bool:
    """Set a job's state. Returns False when the job had already finished with
    another state: its outcome is final and is left as it is."""
    mapping = {"state": state.value, "updated_at": utc_now_iso(), **extra}
    if state in {RestoreState.COMPLETED, RestoreState.FAILED, RestoreState.CANCELLED}:
        mapping.setdefault("finished_at", utc_now_iso())
    # A finished job starts its retention period (worker.job_ttl_sec) here.
    if jobstore.update_unless_finished(cfg, job_id, mapping):
        return True
    log.warning("Job %s already finished; not changing its state to %s", job_id, state.value)
    return False


def cancel_requested(r: redis.Redis, cfg: dict[str, Any], job_id: str) -> bool:
    return jobstore.get_field(cfg, job_id, "cancel_requested") == "1"


def mark_cancelled(r: redis.Redis, cfg: dict[str, Any], job_id: str) -> None:
    set_state(r, cfg, job_id, RestoreState.CANCELLED)
    append_log(r, cfg, job_id, "INFO", "CANCELLED", "Job cancelled by operator")


def task_timeout_sec(cfg: dict[str, Any]) -> float:
    """Max seconds to wait for a PVE restore/start task. ``<= 0`` = no limit."""
    try:
        return float((cfg.get("worker") or {}).get("task_timeout_sec", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def process_job(r: redis.Redis, cfg: dict[str, Any], job_id: str, *, resume: bool = False) -> None:
    """Run one restore job.

    ``resume``: the job was interrupted by a worker restart while its Proxmox
    restore task was running (phase ``restore_task``). Follow that task to the
    end instead of submitting a new restore, then do the post-restore steps.
    """
    data = jobstore.get(cfg, job_id)
    if not data:
        return
    resume_upid = (data.get("pve_upid") or "").strip() if resume else ""
    if resume and (not resume_upid or data.get("phase") != PHASE_RESTORE_TASK):
        raise RuntimeError(
            f"Cannot resume job {job_id}: no running Proxmox restore task was recorded; "
            f"check VMID {data.get('proxmox_vmid') or '?'} in Proxmox"
        )
    if cancel_requested(r, cfg, job_id):
        mark_cancelled(r, cfg, job_id)
        return

    node = data["proxmox_node"]
    target_vmid = int(data["proxmox_vmid"])
    backup_id = data["backup_id"]
    target_storage = data["proxmox_storage"]
    live_restore = data.get("live_restore", "0") == "1"
    try:
        bwlimit = int(data.get("bwlimit") or 0)
    except (TypeError, ValueError):
        bwlimit = 0
    unique = data.get("unique", "1") != "0"
    force = data.get("force", "1") != "0"
    restore_mode = (data.get("restore_mode") or "normal").strip().lower()
    archive = data.get("archive")
    if not archive:
        raise RuntimeError(f"Job {job_id} has no archive volid stored")

    wire_ratio: float | None = None
    disk_sparsity: float | None = None
    if resume_upid:
        append_log(
            r,
            cfg,
            job_id,
            "WARN",
            "RESTORING",
            f"Worker restarted; following PVE task {resume_upid} for VMID {target_vmid} again",
        )
        wire_ratio = safe_float(data.get("wire_compression_ratio"), 0.0) or None
        disk_sparsity = safe_float(data.get("disk_sparsity_ratio"), 0.0) or None
    else:
        set_state(r, cfg, job_id, RestoreState.RESTORING, progress="5", phase=PHASE_SUBMIT)
        append_log(
            r,
            cfg,
            job_id,
            "INFO",
            "RESTORING",
            f"Submitting {restore_mode} restore for {backup_id} -> VMID {target_vmid}"
            f" (unique={int(unique)}, force={int(force)}, live={int(live_restore)})",
        )
    # A resumed job keeps the wire sample it took before the restart.
    if not resume_upid:
        try:
            sample_n = int((cfg.get("worker") or {}).get("wire_sample_chunks", 24))
        except (TypeError, ValueError):
            sample_n = 24
        est = estimate_wire_compression_for_job(cfg, backup_id, sample_size=max(4, sample_n))
        if est is not None:
            wire_ratio = float(est.ratio)
            disk_sparsity = float(est.sparsity_ratio)
            jobstore.update_fields(
                cfg,
                job_id,
                {
                    "wire_compression_ratio": f"{wire_ratio:.6f}",
                    "wire_sample_chunks": str(est.samples),
                    "disk_sparsity_ratio": f"{disk_sparsity:.6f}",
                    "disk_nonzero_chunks": str(est.nonzero_positions),
                    "disk_total_chunks": str(est.total_positions),
                    "updated_at": utc_now_iso(),
                },
            )
            append_log(
                r,
                cfg,
                job_id,
                "INFO",
                "RESTORING",
                (
                    f"Wire sample ≈ compression {wire_ratio:.2f}, sparsity {disk_sparsity:.2f} "
                    f"({est.nonzero_positions}/{est.total_positions} non-zero chunks, "
                    f"{est.samples} sampled)"
                ),
            )
        else:
            append_log(
                r,
                cfg,
                job_id,
                "WARN",
                "RESTORING",
                "Wire compression sample unavailable; showing logical non-zero rates",
            )

    from app.clusters import DEFAULT_CLUSTER_ID, default_pve_cluster_id

    job_cluster_id = (data.get("pve_cluster_id") or "").strip() or default_pve_cluster_id(cfg)
    if not job_cluster_id:
        job_cluster_id = DEFAULT_CLUSTER_ID
    proxmox = connect_proxmox(cfg, cluster_id=job_cluster_id)
    if resume_upid:
        upid = resume_upid
        started = data.get("restore_started_at") or utc_now_iso()
    else:
        upid = submit_restore(
            proxmox,
            node=node,
            target_vmid=target_vmid,
            archive=archive,
            target_storage=target_storage,
            live_restore=live_restore,
            bwlimit=bwlimit,
            unique=unique,
            force=force,
        )
        started = utc_now_iso()
        jobstore.update_fields(
            cfg,
            job_id,
            {
                "pve_upid": upid,
                "phase": PHASE_RESTORE_TASK,
                "progress": "15",
                "restore_started_at": started,
                "updated_at": started,
                "progress_samples": "0",
            },
        )
        append_log(r, cfg, job_id, "INFO", "RESTORING", f"PVE task started: {upid}")

    poll = float((cfg.get("worker") or {}).get("task_poll_interval_sec", 3))
    task_timeout = task_timeout_sec(cfg)
    tick_state: dict[str, Any] = {
        "last_tick": time.time(),
        "prev_bytes": None,
        "prev_speed": None,
        "prev_log_network_bytes": None,
        "prev_network_speed": None,
        "samples": 0,
    }
    backup_size = safe_int(data.get("backup_size_bytes"), 0)

    def on_tick(_status: dict[str, Any], new_lines: list[str]) -> None:
        now = time.time()
        dt = max(0.001, now - float(tick_state["last_tick"]))
        tick_state["last_tick"] = now
        if not new_lines:
            return
        parsed = parse_restore_progress(new_lines)
        tick_state["samples"] = int(tick_state["samples"]) + 1
        mapping = metrics_mapping_from_tick(
            parsed=parsed,
            restore_started_at=started,
            prev_bytes_done=tick_state["prev_bytes"],
            prev_speed_bps=tick_state["prev_speed"],
            sample_count=int(tick_state["samples"]),
            tick_dt_sec=dt,
            backup_size_bytes=backup_size,
            prev_network_bytes=tick_state["prev_log_network_bytes"],
            prev_network_speed_bps=tick_state["prev_network_speed"],
            wire_compression_ratio=wire_ratio,
            disk_sparsity_ratio=disk_sparsity,
        )
        if "bytes_done" in mapping:
            tick_state["prev_bytes"] = safe_int(mapping["bytes_done"], 0)
        if "speed_bps" in mapping:
            tick_state["prev_speed"] = safe_float(mapping["speed_bps"], 0.0)
        if parsed.network_bytes_done is not None:
            tick_state["prev_log_network_bytes"] = int(parsed.network_bytes_done)
        if "network_speed_bps" in mapping:
            tick_state["prev_network_speed"] = safe_float(mapping["network_speed_bps"], 0.0)
        mapping["progress_samples"] = str(tick_state["samples"])
        mapping["updated_at"] = utc_now_iso()
        jobstore.update_fields(cfg, job_id, mapping)

    try:
        restore_status = wait_for_task(
            proxmox,
            node,
            upid,
            poll_interval_sec=poll,
            timeout_sec=task_timeout,
            should_cancel=lambda: cancel_requested(r, cfg, job_id),
            on_tick=on_tick,
        )
        note_pve_task_warnings(r, cfg, job_id, restore_status, what="PVE restore task")
        # Past this point a restart cannot safely redo the job; recovery fails it instead.
        jobstore.update_fields(cfg, job_id, {"phase": PHASE_POST_RESTORE, "updated_at": utc_now_iso()})
    except TaskCancelled:
        mark_cancelled(r, cfg, job_id)
        append_log(r, cfg, job_id, "INFO", "CANCELLED", f"PVE restore task {upid} stopped")
        return
    except TimeoutError as exc:
        raise RuntimeError(str(exc)) from exc

    # Ownership stamp so teardown/overwrite never touches foreign cluster guests.
    # Fail the job if the stamp cannot be applied — unmarked VMs break reclaim/teardown.
    stamp_err: Exception | None = None
    for attempt in range(1, 4):
        try:
            plan_run_id = str(data.get("plan_run_id") or "")
            batch_id = str(data.get("batch_id") or "").strip()
            mark_qemu_managed_by_tool(
                proxmox,
                node,
                target_vmid,
                job_id=job_id,
                plan_run_id=plan_run_id,
                batch_id=batch_id,
            )
            stamp_fields: dict[str, str] = {
                "managed_marked": "1",
                "updated_at": utc_now_iso(),
            }
            if batch_id:
                stamp_fields["batch_id"] = batch_id
            elif plan_run_id:
                from app.pve_client import batch_id_from_plan_run_id

                derived = batch_id_from_plan_run_id(plan_run_id)
                if derived:
                    stamp_fields["batch_id"] = derived
            jobstore.update_fields(cfg, job_id, stamp_fields)
            append_log(
                r,
                cfg,
                job_id,
                "INFO",
                "RESTORING",
                f"Marked VMID {target_vmid} as restore-engine managed"
                + (f" batch=re-{stamp_fields.get('batch_id', '')}" if stamp_fields.get("batch_id") else ""),
            )
            stamp_err = None
            break
        except Exception as exc:
            stamp_err = exc
            append_log(
                r,
                cfg,
                job_id,
                "WARN",
                "RESTORING",
                f"Ownership stamp attempt {attempt}/3 failed for VMID {target_vmid}: {exc}",
            )
            time.sleep(min(2.0 * attempt, 5.0))
    if stamp_err is not None:
        jobstore.update_fields(cfg, job_id, {"managed_marked": "0", "updated_at": utc_now_iso()})
        raise RuntimeError(
            f"Failed to stamp ownership marker on VMID {target_vmid} after retries: {stamp_err}. "
            "Guest was restored but is unmarked — reclaim/teardown will refuse it until tagged "
            f"'{MANAGED_TAG}' manually or the guest is removed in Proxmox."
        ) from stamp_err

    power_on = data.get("power_on", "0") == "1" or live_restore
    try:
        qga_wait_sec = max(0, int(data.get("qga_wait_sec") or 0))
    except (TypeError, ValueError):
        qga_wait_sec = 0
    if qga_wait_sec > 0:
        power_on = True

    net_mode = (data.get("network_mode") or "none").strip().lower()
    lab_bridge = (data.get("lab_bridge") or "").strip()
    if net_mode in {"unlink", "remap"}:
        append_log(
            r,
            cfg,
            job_id,
            "INFO",
            "RESTORING",
            f"Applying network isolation mode={net_mode}"
            + (f" bridge={lab_bridge}" if lab_bridge else ""),
        )
        try:
            changed = apply_network_isolation(
                proxmox, node, target_vmid, mode=net_mode, lab_bridge=lab_bridge
            )
            append_log(
                r,
                cfg,
                job_id,
                "INFO",
                "RESTORING",
                f"Network isolation updated: {', '.join(changed) or 'no net devices'}",
            )
        except Exception as exc:
            raise RuntimeError(f"Network isolation failed for VMID {target_vmid}: {exc}") from exc

    if power_on:
        if not live_restore:
            append_log(
                r,
                cfg,
                job_id,
                "INFO",
                "RESTORING",
                f"Starting VMID {target_vmid} after restore",
            )
            try:
                start_upid = start_qemu_vm(proxmox, node, target_vmid)
            except Exception as exc:
                raise RuntimeError(f"Failed to start VMID {target_vmid}: {exc}") from exc
            if start_upid:
                try:
                    start_status = wait_for_task(
                        proxmox,
                        node,
                        start_upid,
                        poll_interval_sec=poll,
                        timeout_sec=task_timeout,
                        should_cancel=lambda: cancel_requested(r, cfg, job_id),
                    )
                    note_pve_task_warnings(r, cfg, job_id, start_status, what="VM start")
                except TaskCancelled:
                    mark_cancelled(r, cfg, job_id)
                    append_log(r, cfg, job_id, "INFO", "CANCELLED", "VM start cancelled")
                    return
                except TimeoutError as exc:
                    raise RuntimeError(str(exc)) from exc
            jobstore.update_fields(cfg, job_id, {"powered_off": "0", "updated_at": utc_now_iso()})

        if qga_wait_sec > 0:
            append_log(
                r,
                cfg,
                job_id,
                "INFO",
                "RESTORING",
                f"Waiting up to {qga_wait_sec}s for QEMU guest agent on VMID {target_vmid}",
            )
            try:
                waited = wait_for_qemu_agent(
                    proxmox,
                    node,
                    target_vmid,
                    timeout_sec=float(qga_wait_sec),
                    poll_interval_sec=min(5.0, max(1.0, poll)),
                    should_cancel=lambda: cancel_requested(r, cfg, job_id),
                )
            except TaskCancelled:
                mark_cancelled(r, cfg, job_id)
                append_log(r, cfg, job_id, "INFO", "CANCELLED", "QGA wait cancelled")
                return
            except TimeoutError as exc:
                jobstore.update_fields(
                    cfg,
                    job_id,
                    {
                        "qga_ok": "0",
                        "qga_waited_sec": str(qga_wait_sec),
                        "updated_at": utc_now_iso(),
                    },
                )
                raise RuntimeError(str(exc)) from exc
            jobstore.update_fields(
                cfg,
                job_id,
                {
                    "qga_ok": "1",
                    "qga_waited_sec": f"{waited:.1f}",
                    "updated_at": utc_now_iso(),
                },
            )
            append_log(
                r,
                cfg,
                job_id,
                "INFO",
                "RESTORING",
                f"QEMU guest agent OK after {waited:.1f}s",
            )
            _check_guest_hostname(r, cfg, job_id, proxmox, node, target_vmid)
        elif power_on:
            # Best-effort hostname capture when powered on without an explicit QGA wait.
            _check_guest_hostname(r, cfg, job_id, proxmox, node, target_vmid)

        http_url = (data.get("http_check_url") or "").strip()
        # Empty URL means orchestrator network checks are off (bubble / no path).
        if http_url:
            append_log(r, cfg, job_id, "INFO", "RESTORING", f"HTTP check {http_url}")
            try:
                from urllib import request as urlrequest

                req = urlrequest.Request(http_url, method="GET")
                with urlrequest.urlopen(req, timeout=30) as resp:
                    code = int(getattr(resp, "status", None) or resp.getcode())
                    if code >= 400:
                        raise RuntimeError(f"HTTP check returned {code}")
                jobstore.update_fields(cfg, job_id, {"http_check_ok": "1", "updated_at": utc_now_iso()})
                append_log(r, cfg, job_id, "INFO", "RESTORING", f"HTTP check OK ({code})")
            except Exception as exc:
                jobstore.update_fields(cfg, job_id, {"http_check_ok": "0", "updated_at": utc_now_iso()})
                raise RuntimeError(f"HTTP check failed: {exc}") from exc
    else:
        # Powered-off policy: ensure guest is stopped after restore.
        stop_qemu_vm(proxmox, node, target_vmid)
        append_log(
            r,
            cfg,
            job_id,
            "INFO",
            "RESTORING",
            f"Ensured VMID {target_vmid} is powered off",
        )

    if data.get("add_to_ha", "0") == "1":
        # Match HA requested state to power so HA does not boot a powered-off guest.
        ha_state = "started" if power_on else "stopped"
        ha_group = (data.get("ha_group") or "").strip()
        append_log(
            r,
            cfg,
            job_id,
            "INFO",
            "RESTORING",
            f"Adding VMID {target_vmid} to HA (state={ha_state}"
            + (f", group={ha_group}" if ha_group else "")
            + ")",
        )
        try:
            outcome = add_qemu_to_ha(
                proxmox, target_vmid, state=ha_state, group=ha_group
            )
        except Exception as exc:
            jobstore.update_fields(cfg, job_id, {"ha_ok": "0", "updated_at": utc_now_iso()})
            raise RuntimeError(
                f"Failed to add VMID {target_vmid} to HA: {exc}"
            ) from exc
        jobstore.update_fields(cfg, job_id, {"ha_ok": "1", "updated_at": utc_now_iso()})
        append_log(
            r,
            cfg,
            job_id,
            "INFO",
            "RESTORING",
            f"HA {outcome} for VMID {target_vmid} (state={ha_state})",
        )

    set_state(
        r,
        cfg,
        job_id,
        RestoreState.COMPLETED,
        progress="100",
        eta_sec="0",
        speed_bps="",
    )
    append_log(r, cfg, job_id, "INFO", "COMPLETED", f"Restore completed for VMID {target_vmid}")


def _check_guest_hostname(
    r: redis.Redis,
    cfg: dict[str, Any],
    job_id: str,
    proxmox: Any,
    node: str,
    target_vmid: int,
) -> None:
    """Compare guest OS hostname to PVE VM name. Mismatch is a warning, never a hard fail."""
    pve_name = ""
    try:
        pve_cfg = get_qemu_config(proxmox, node, target_vmid)
        pve_name = str(pve_cfg.get("name") or "").strip()
    except Exception as exc:
        append_log(
            r,
            cfg,
            job_id,
            "WARN",
            "RESTORING",
            f"Could not read PVE name for VMID {target_vmid}: {exc}",
        )
    guest_host = get_qemu_guest_hostname(proxmox, node, target_vmid)
    mapping: dict[str, str] = {
        "pve_name": pve_name,
        "guest_hostname": guest_host or "",
        "updated_at": utc_now_iso(),
    }
    if not guest_host:
        mapping["hostname_match"] = ""
        mapping["hostname_warning"] = ""
        jobstore.update_fields(cfg, job_id, mapping)
        append_log(
            r,
            cfg,
            job_id,
            "INFO",
            "RESTORING",
            f"Guest hostname unavailable via QGA (PVE name={pve_name or '—'})",
        )
        return
    match = hostname_matches_pve_name(guest_host, pve_name) if pve_name else False
    mapping["hostname_match"] = "1" if match else "0"
    if match:
        mapping["hostname_warning"] = ""
        jobstore.update_fields(cfg, job_id, mapping)
        append_log(
            r,
            cfg,
            job_id,
            "INFO",
            "RESTORING",
            f"Guest hostname '{guest_host}' matches PVE name '{pve_name}'",
        )
        return
    warning = (
        f"Guest hostname '{guest_host}' does not match PVE name '{pve_name or '—'}'"
    )
    mapping["hostname_warning"] = warning
    jobstore.update_fields(cfg, job_id, mapping)
    append_log(r, cfg, job_id, "WARN", "RESTORING", warning)


def claim_lease_sec(cfg: dict[str, Any]) -> float:
    """How long a worker's claim on a job lasts without renewal (``worker.claim_lease_sec``)."""
    try:
        return max(15.0, float((cfg.get("worker") or {}).get("claim_lease_sec", 90) or 90))
    except (TypeError, ValueError):
        return 90.0


def on_restart_mode(cfg: dict[str, Any]) -> str:
    """``worker.on_restart``: ``resume`` (default) or ``fail``."""
    mode = str((cfg.get("worker") or {}).get("on_restart") or "resume").strip().lower()
    return mode if mode in {"resume", "fail"} else "resume"


def _in_queue(r: redis.Redis, queue_key: str, job_id: str) -> bool:
    try:
        return r.lpos(queue_key, job_id) is not None
    except (AttributeError, NotImplementedError):
        return job_id in (r.lrange(queue_key, 0, -1) or [])


def _fail_interrupted(r: redis.Redis, cfg: dict[str, Any], job_id: str, data: dict[str, str], why: str) -> None:
    vmid = data.get("proxmox_vmid") or "?"
    node = data.get("proxmox_node") or "?"
    message = f"{why}; check VMID {vmid} on node {node} in Proxmox before running it again"
    set_state(r, cfg, job_id, RestoreState.FAILED, error=message, eta_sec="", speed_bps="")
    append_log(r, cfg, job_id, "ERROR", "FAILED", message)


def recover_interrupted_jobs(
    r: redis.Redis,
    cfg: dict[str, Any],
    worker_id: str,
    *,
    start_job: Any,
    is_running: Callable[[str], bool] | None = None,
    pending_grace_sec: float = 60.0,
) -> dict[str, int]:
    """Handle jobs whose worker went away (its claim lapsed), and lost queue entries.

    With ``worker.on_restart: resume``: a job not yet started goes back on the
    queue; a job whose Proxmox restore task was recorded is followed again
    (``start_job(job_id, resume=True)``); anything else is marked FAILED with
    the VMID to check. With ``fail``, every interrupted job is marked FAILED.

    PENDING jobs that no worker holds and that are missing from the queue (for
    example after Redis lost its data) are put back on the queue in both modes.

    ``is_running(job_id)`` tells whether this worker process still runs the job.
    Its claim can lapse while the job runs (the host slept or the clock jumped);
    such a job is only renewed, never started a second time.
    """
    mode = on_restart_mode(cfg)
    lease = claim_lease_sec(cfg)
    queue_key = cfg["redis"]["queue_key"]
    done = {"requeued": 0, "resumed": 0, "failed": 0}
    for job_id in jobstore.expired_claims(cfg):
        if is_running is not None and is_running(job_id):
            jobstore.renew(cfg, worker_id, lease_sec=lease)
            log.warning("Claim on job %s lapsed while this worker still runs it; renewed", job_id)
            continue
        # Claiming first means only one worker acts on each interrupted job.
        if jobstore.claim(cfg, job_id, worker_id, lease_sec=lease) != "claimed":
            continue
        data = jobstore.get(cfg, job_id)
        state = data.get("state") or ""
        try:
            if mode == "fail":
                _fail_interrupted(r, cfg, job_id, data, "Interrupted by a worker restart (worker.on_restart: fail)")
                done["failed"] += 1
            elif state == RestoreState.PENDING.value:
                jobstore.release(cfg, job_id, worker_id)
                if not _in_queue(r, queue_key, job_id):
                    r.rpush(queue_key, job_id)
                append_log(r, cfg, job_id, "WARN", "PENDING", "Worker restarted before the job started; queued again")
                done["requeued"] += 1
                continue
            elif data.get("phase") == PHASE_RESTORE_TASK and (data.get("pve_upid") or "").strip():
                start_job(job_id, resume=True)
                done["resumed"] += 1
                continue
            else:
                where = {
                    PHASE_SUBMIT: "while submitting the Proxmox restore",
                    PHASE_POST_RESTORE: "during the post-restore steps",
                }.get(data.get("phase") or "", "while it was running")
                _fail_interrupted(r, cfg, job_id, data, f"Interrupted by a worker restart {where}")
                done["failed"] += 1
        except Exception:
            log.exception("Restart recovery failed for job %s", job_id)
        jobstore.release(cfg, job_id, worker_id)

    for job_id in jobstore.unclaimed_pending(cfg, older_than_sec=pending_grace_sec):
        if not _in_queue(r, queue_key, job_id):
            r.rpush(queue_key, job_id)
            done["requeued"] += 1
    if any(done.values()):
        log.warning(
            "Restart recovery: %s requeued, %s resumed, %s failed",
            done["requeued"],
            done["resumed"],
            done["failed"],
        )
    return done


def _current_max_concurrent(cfg: dict[str, Any]) -> int:
    """Read the concurrency limit fresh so UI/config changes apply without restart."""
    try:
        cfg = load_config()
    except Exception:
        pass
    return max(1, int((cfg.get("worker") or {}).get("max_concurrent_restores", 2)))


def worker_loop() -> None:
    # Redis URL is fixed at process start; PBS/PVE and other keys reload from disk
    # each loop / job so Settings and config.docker.yaml edits apply without rebuild.
    boot_cfg = load_config()
    r = redis.from_url(boot_cfg["redis"]["url"], decode_responses=True)
    from app import db

    db.prepare(boot_cfg, r)
    from app import extensions

    # Add-ons may add audit sinks or other hooks the worker uses.
    extensions.load_extensions(None)

    from app import concurrency as concurrency_module
    from app.pbs_client import list_vm_backups

    worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
    lease = claim_lease_sec(boot_cfg)

    def renew_claims() -> None:
        # Separate thread: a slow plan tick must not let this worker's claims lapse.
        while True:
            try:
                jobstore.renew(boot_cfg, worker_id, lease_sec=lease)
            except Exception:
                log.exception("Failed to renew job claims")
            time.sleep(max(5.0, lease / 3))

    # Jobs this process runs now. Recovery must not start them again when their
    # claim lapses (host sleep or a clock jump), or two threads would run one job.
    running: set[str] = set()
    running_lock = threading.Lock()

    def is_running(job_id: str) -> bool:
        with running_lock:
            return job_id in running

    def run_job(job_id: str, *, resume: bool = False) -> None:
        try:
            job_cfg = load_config()
        except Exception:
            log.exception("Failed to reload config for job %s; using boot config", job_id)
            job_cfg = boot_cfg
        try:
            process_job(r, job_cfg, job_id, resume=resume)
        except Exception as exc:
            log.exception("Job %s failed", job_id)
            if not set_state(r, job_cfg, job_id, RestoreState.FAILED, error=str(exc), progress="0"):
                return
            append_log(r, job_cfg, job_id, "ERROR", "FAILED", str(exc))
            try:
                from app import notifications as notifications_module

                data = jobstore.get(job_cfg, job_id)
                notifications_module.notify_job_failed(job_cfg, job=data)
            except Exception:
                pass
        finally:
            with running_lock:
                running.discard(job_id)
            jobstore.release(job_cfg, job_id, worker_id)

    def start_job(job_id: str, *, resume: bool = False) -> None:
        with running_lock:
            if job_id in running:
                log.warning("Job %s is already running in this worker; not starting it again", job_id)
                return
            running.add(job_id)
        threading.Thread(target=run_job, args=(job_id,), kwargs={"resume": resume}, daemon=True).start()

    def _start_scheduled(plan: dict[str, Any], location: dict[str, Any]) -> dict[str, Any]:
        from datetime import datetime, timezone

        cfg = load_config()
        cutoff = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        backups = list_vm_backups(cfg)
        groups: list[dict[str, Any]] = []
        for gid in plan.get("group_ids") or []:
            group = plans_module.get_group(r, cfg, str(gid))
            if not group:
                raise RuntimeError(f"Missing group in plan: {gid}")
            groups.append(group)
        need_tags = any(g.get("tags") for g in groups)
        tags_by_id: dict[str, list[str]] = {}
        if need_tags:
            # Latest-per-vmid under cutoff (same candidates as readiness / manual run).
            best: dict[int, dict[str, Any]] = {}
            for row in backups:
                if row.get("timestamp", "") > cutoff:
                    continue
                try:
                    vmid = int(row["vmid"])
                except (TypeError, ValueError, KeyError):
                    continue
                cur = best.get(vmid)
                if cur is None or row["timestamp"] > cur["timestamp"]:
                    best[vmid] = row
            candidates = list(best.values())
            node0 = ""
            for n in location.get("nodes") or []:
                if str(n).strip():
                    node0 = str(n).strip()
                    break
            if not node0:
                node0 = str(location.get("node") or "").strip()
            if not node0:
                raise RuntimeError("Scheduled plan needs a location node to resolve guest tags")
            if candidates:
                proxmox = connect_proxmox(cfg)
                tags_by_id, tag_errors = plans_module._resolve_tags_cached(
                    r, cfg, candidates, node0, proxmox
                )
                if tag_errors:
                    log.warning(
                        "Scheduled plan %s: tag resolve failed for %s backup(s)",
                        plan.get("id"),
                        len(tag_errors),
                    )
        group_rows = [
            plans_module.resolve_group_rows(
                group, backups, cutoff=cutoff, tags_by_backup_id=tags_by_id
            )
            for group in groups
        ]
        if not any(group_rows):
            raise RuntimeError("Scheduled plan resolved to zero backups")
        drill = bool(plan.get("schedule_drill", True))
        return plans_module.start_plan_run(
            r,
            cfg,
            plan=plan,
            location=location,
            cutoff=cutoff,
            group_rows=group_rows,
            enqueue_fn=enqueue_restores,
            drill=drill,
            auto_teardown=drill,
            power_on=False,
            qga_wait_sec=0,
        )

    queue_key = boot_cfg["redis"]["queue_key"]
    log.info(
        "Restore worker %s started (initial max_concurrent_restores=%s, on_restart=%s)",
        worker_id,
        _current_max_concurrent(boot_cfg),
        on_restart_mode(boot_cfg),
    )
    threading.Thread(target=renew_claims, daemon=True).start()
    # Change contract: signed completion callbacks, apart from job claims.
    from app import callbacks as callbacks_module

    threading.Thread(target=callbacks_module.delivery_loop, args=(load_config,), daemon=True).start()
    last_purge = 0.0
    last_recovery = 0.0
    while True:
        try:
            cfg = load_config()
        except Exception:
            log.exception("Failed to reload config; retrying")
            time.sleep(1)
            continue

        concurrency_module.touch_worker_heartbeat(r, cfg, ttl_sec=60)

        # Jobs left behind by a stopped worker (this one before a restart, or another).
        now = time.time()
        if now - last_recovery > 30:
            last_recovery = now
            try:
                recover_interrupted_jobs(r, cfg, worker_id, start_job=start_job, is_running=is_running)
            except Exception:
                log.exception("Restart recovery failed")

        # Pause: no new claims and no plan enqueue (in-flight keep running).
        if is_queue_paused(r, cfg):
            time.sleep(1)
            continue

        # Advance ordered plan runs (next group when current group is terminal).
        try:
            plans_module.advance_plan_runs(r, cfg, enqueue_fn=enqueue_restores)
        except Exception:
            log.exception("Plan run advancement failed")

        # Daily (configurable) readiness tick for ENABLED plans.
        try:
            n = plans_module.tick_plan_readiness(
                r,
                cfg,
                on_error=lambda plan, exc: log.exception(
                    "Plan readiness check failed for %s", plan.get("id")
                ),
            )
            if n:
                log.info("Plan readiness tick checked %s plan(s)", n)
        except Exception:
            log.exception("Plan readiness tick failed")

        # Scheduled drills / plan runs.
        try:
            n = plans_module.tick_scheduled_plan_runs(
                r,
                cfg,
                start_fn=_start_scheduled,
                on_error=lambda plan, exc: log.exception(
                    "Scheduled plan run failed for %s", plan.get("id")
                ),
            )
            if n:
                log.info("Scheduled plan tick started %s run(s)", n)
        except Exception:
            log.exception("Scheduled plan tick failed")

        # Occasional purge of finished jobs past worker.job_ttl_sec.
        now = time.time()
        if now - last_purge > 300:
            last_purge = now
            try:
                from app.job_hygiene import purge_expired_scan

                purged = purge_expired_scan(r, cfg)
                if purged:
                    log.info("Purged %s expired job(s)", purged)
            except Exception:
                log.exception("Job purge failed")

        # Re-read the limit each iteration so it can be tuned live from the dashboard.
        # A slot is a live claim on an unfinished job (shared by all workers).
        limit = _current_max_concurrent(cfg)
        if jobstore.busy_slots(cfg) >= limit:
            time.sleep(1)
            continue
        item = r.blpop(queue_key, timeout=2)
        if not item:
            continue
        _, job_id = item
        outcome = jobstore.claim(cfg, job_id, worker_id, lease_sec=lease, limit=limit)
        if outcome == "full":
            # Another worker took the last slot meanwhile: hand the job back, at the front.
            r.lpush(queue_key, job_id)
            time.sleep(1)
            continue
        if outcome != "claimed":
            continue  # finished, cancelled, deleted, or held by another worker
        start_job(job_id)


if __name__ == "__main__":
    worker_loop()
