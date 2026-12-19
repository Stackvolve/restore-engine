"""The API shape of a restore job, shared by the API and the worker."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from app.progress_parse import safe_float, safe_int


class JobRecord(BaseModel):
    job_id: str
    state: str
    backup_id: str
    vm_name: str
    source_vmid: int
    source_label: str = ""
    proxmox_vmid: int
    proxmox_node: str
    proxmox_storage: str
    live_restore: bool
    bwlimit: int = 0
    restore_mode: str = "normal"
    power_on: bool = False
    qga_wait_sec: int = 0
    qga_ok: str = ""
    qga_waited_sec: str = ""
    network_mode: str = "none"
    lab_bridge: str = ""
    overwrite: bool = False
    http_check_url: str = ""
    http_check_ok: str = ""
    add_to_ha: bool = False
    ha_group: str = ""
    ha_ok: str = ""
    pve_cluster_id: str = ""
    progress: int = 0
    error: str = ""
    created_at: str = ""
    updated_at: str = ""
    restore_started_at: str = ""
    finished_at: str = ""
    bytes_done: int = 0
    bytes_total: int = 0
    speed_bps: int = 0
    eta_sec: int | None = None
    pve_status_text: str = ""
    pve_upid: str = ""
    archive: str = ""
    plan_run_id: str = ""
    plan_group_index: str = ""
    change_ref: str = ""
    backup_size_bytes: int = 0
    network_bytes_done: int = 0
    network_speed_bps: int = 0
    nonzero_bytes_done: int = 0
    nonzero_speed_bps: int = 0
    wire_compression_ratio: float = 0.0
    wire_sample_chunks: int = 0
    disk_sparsity_ratio: float = 0.0
    # Completion callback: host and delivery status only, never the URL.
    callback: dict[str, Any] | None = None


def job_record(data: dict[str, str]) -> JobRecord:
    """A stored job as the API returns it (GET /api/jobs/{id}, callbacks)."""
    eta_raw = (data.get("eta_sec") or "").strip()
    eta_sec: int | None
    if eta_raw == "":
        eta_sec = None
    else:
        try:
            eta_sec = int(eta_raw)
        except ValueError:
            eta_sec = None
    return JobRecord(
        job_id=data["job_id"],
        state=data.get("state", ""),
        backup_id=data.get("backup_id", ""),
        vm_name=data.get("vm_name", ""),
        source_vmid=safe_int(data.get("source_vmid"), 0),
        source_label=data.get("source_label", ""),
        proxmox_vmid=safe_int(data.get("proxmox_vmid"), 0),
        proxmox_node=data.get("proxmox_node", ""),
        proxmox_storage=data.get("proxmox_storage", ""),
        live_restore=data.get("live_restore", "0") == "1",
        bwlimit=safe_int(data.get("bwlimit"), 0),
        restore_mode=(data.get("restore_mode") or "normal").strip().lower() or "normal",
        power_on=data.get("power_on", "0") == "1",
        qga_wait_sec=safe_int(data.get("qga_wait_sec"), 0),
        qga_ok=data.get("qga_ok", ""),
        qga_waited_sec=data.get("qga_waited_sec", ""),
        network_mode=(data.get("network_mode") or "none").strip().lower() or "none",
        lab_bridge=data.get("lab_bridge", ""),
        overwrite=data.get("overwrite", "0") == "1",
        http_check_url=data.get("http_check_url", ""),
        http_check_ok=data.get("http_check_ok", ""),
        add_to_ha=data.get("add_to_ha", "0") == "1",
        ha_group=data.get("ha_group", ""),
        ha_ok=data.get("ha_ok", ""),
        pve_cluster_id=data.get("pve_cluster_id", ""),
        progress=safe_int(data.get("progress"), 0),
        error=data.get("error", ""),
        created_at=data.get("created_at", ""),
        updated_at=data.get("updated_at", ""),
        restore_started_at=data.get("restore_started_at", ""),
        finished_at=data.get("finished_at", ""),
        bytes_done=safe_int(data.get("bytes_done"), 0),
        bytes_total=safe_int(data.get("bytes_total"), 0),
        speed_bps=safe_int(data.get("speed_bps"), 0),
        eta_sec=eta_sec,
        pve_status_text=data.get("pve_status_text", ""),
        pve_upid=data.get("pve_upid", ""),
        archive=data.get("archive", ""),
        plan_run_id=data.get("plan_run_id", ""),
        change_ref=data.get("change_ref", ""),
        plan_group_index=data.get("plan_group_index", ""),
        backup_size_bytes=safe_int(data.get("backup_size_bytes"), 0),
        network_bytes_done=safe_int(data.get("network_bytes_done"), 0),
        network_speed_bps=safe_int(data.get("network_speed_bps"), 0),
        nonzero_bytes_done=safe_int(data.get("nonzero_bytes_done"), 0),
        nonzero_speed_bps=safe_int(data.get("nonzero_speed_bps"), 0),
        wire_compression_ratio=safe_float(data.get("wire_compression_ratio"), 0.0),
        wire_sample_chunks=safe_int(data.get("wire_sample_chunks"), 0),
        disk_sparsity_ratio=safe_float(data.get("disk_sparsity_ratio"), 0.0),
    )
