"""Tests for PVE task wait timeout behaviour."""

from __future__ import annotations

from typing import Any

import pytest
import requests

from app import pve_client
from app.pve_client import pve_exitstatus_is_success, wait_for_task
from app.worker import task_timeout_sec


class _FakeStatus:
    def __init__(self, task: "_FakeTask") -> None:
        self._task = task

    def get(self) -> dict[str, Any]:
        return self._task.next_status()


class _FakeTask:
    def __init__(self, statuses: list[Any]) -> None:
        self._statuses: list[Any] = list(statuses)
        self.calls = 0
        self.status = _FakeStatus(self)

    def next_status(self) -> dict[str, Any]:
        idx = min(self.calls, len(self._statuses) - 1)
        self.calls += 1
        item = self._statuses[idx]
        if isinstance(item, BaseException):
            raise item
        return item


class _FakeNodes:
    def __init__(self, task: _FakeTask) -> None:
        self._task = task

    def __call__(self, _node: str) -> Any:
        return self

    def tasks(self, _upid: str) -> _FakeTask:
        return self._task

    def qemu(self, *_a: Any, **_k: Any) -> Any:
        raise AssertionError("stop_task should not run in these tests")


class _FakeProxmox:
    def __init__(self, task: _FakeTask) -> None:
        self.nodes = _FakeNodes(task)


@pytest.mark.parametrize(
    ("exitstatus", "ok"),
    [
        ("", True),
        ("OK", True),
        ("ok", True),
        ("WARNINGS: 1", True),
        ("warnings: 2", True),
        ("WARNINGS: 1 — no efidisk configured", True),
        ("command failed: storage missing", False),
        ("TASK ERROR: start failed", False),
        ("unexpected", False),
    ],
)
def test_pve_exitstatus_is_success(exitstatus: str, ok: bool) -> None:
    assert pve_exitstatus_is_success(exitstatus) is ok


def test_wait_for_task_timeout_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    task = _FakeTask([{"status": "running"}])
    prox = _FakeProxmox(task)
    monkeypatch.setattr("app.pve_client.fetch_task_log", lambda *a, **k: ([], 0))
    monkeypatch.setattr("app.pve_client.time.sleep", lambda *_a, **_k: None)

    t = {"now": 1000.0}

    def fake_time() -> float:
        # Advance past deadline after first loop check
        t["now"] += 10.0
        return t["now"]

    monkeypatch.setattr("app.pve_client.time.time", fake_time)

    with pytest.raises(TimeoutError, match="did not finish within 5s"):
        wait_for_task(prox, "pve", "UPID:x", poll_interval_sec=0.01, timeout_sec=5)  # type: ignore[arg-type]


def test_wait_for_task_zero_timeout_waits_until_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    task = _FakeTask(
        [
            {"status": "running"},
            {"status": "running"},
            {"status": "stopped", "exitstatus": "OK"},
        ]
    )
    prox = _FakeProxmox(task)
    monkeypatch.setattr("app.pve_client.fetch_task_log", lambda *a, **k: ([], 0))
    monkeypatch.setattr("app.pve_client.time.sleep", lambda *_a, **_k: None)

    # If a 7200s wall clock were applied incorrectly, this would still finish —
    # the point is timeout_sec=0 must not raise TimeoutError while status is running.
    status = wait_for_task(prox, "pve", "UPID:x", poll_interval_sec=0.01, timeout_sec=0)  # type: ignore[arg-type]
    assert status["status"] == "stopped"
    assert task.calls >= 3


def test_wait_for_task_warnings_are_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """OVMF start without EFI disk ends as WARNINGS: N — must not fail the job."""
    task = _FakeTask(
        [
            {"status": "running"},
            {"status": "stopped", "exitstatus": "WARNINGS: 1"},
        ]
    )
    prox = _FakeProxmox(task)
    monkeypatch.setattr("app.pve_client.fetch_task_log", lambda *a, **k: ([], 0))
    monkeypatch.setattr("app.pve_client.time.sleep", lambda *_a, **_k: None)

    status = wait_for_task(prox, "pve", "UPID:x", poll_interval_sec=0.01, timeout_sec=0)  # type: ignore[arg-type]
    assert status["exitstatus"] == "WARNINGS: 1"


def test_wait_for_task_real_error_still_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    task = _FakeTask([{"status": "stopped", "exitstatus": "command failed: boom"}])
    prox = _FakeProxmox(task)
    monkeypatch.setattr("app.pve_client.fetch_task_log", lambda *a, **k: ([], 0))
    monkeypatch.setattr("app.pve_client.time.sleep", lambda *_a, **_k: None)

    with pytest.raises(RuntimeError, match="PVE task failed"):
        wait_for_task(prox, "pve", "UPID:x", poll_interval_sec=0.01, timeout_sec=0)  # type: ignore[arg-type]


def test_task_timeout_sec_defaults_unlimited() -> None:
    assert task_timeout_sec({}) == 0.0
    assert task_timeout_sec({"worker": {}}) == 0.0
    assert task_timeout_sec({"worker": {"task_timeout_sec": 7200}}) == 7200.0
    assert task_timeout_sec({"worker": {"task_timeout_sec": "bad"}}) == 0.0


def test_wait_for_task_rides_out_a_lost_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dropped keep-alive (host slept) must not fail a restore that still runs."""
    task = _FakeTask(
        [
            {"status": "running"},
            requests.exceptions.ConnectionError("Remote end closed connection without response"),
            requests.exceptions.SSLError("UNEXPECTED_EOF_WHILE_READING"),
            {"status": "running"},
            {"status": "stopped", "exitstatus": "OK"},
        ]
    )
    monkeypatch.setattr("app.pve_client.fetch_task_log", lambda *a, **k: ([], 0))
    monkeypatch.setattr("app.pve_client.time.sleep", lambda *_a, **_k: None)

    status = wait_for_task(_FakeProxmox(task), "pve", "UPID:x", poll_interval_sec=0.01)  # type: ignore[arg-type]
    assert status["exitstatus"] == "OK"
    assert task.calls == 5


def test_wait_for_task_fails_when_proxmox_stays_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    task = _FakeTask([requests.exceptions.ConnectionError("refused")])
    clock = {"now": 1000.0}

    def fake_sleep(sec: float) -> None:
        clock["now"] += 60.0

    monkeypatch.setattr("app.pve_client.time.sleep", fake_sleep)
    monkeypatch.setattr("app.pve_client.time.time", lambda: clock["now"])

    with pytest.raises(requests.exceptions.ConnectionError):
        wait_for_task(_FakeProxmox(task), "pve", "UPID:x", poll_interval_sec=0.01)  # type: ignore[arg-type]
    # Retried for the grace period (300 s at 60 s steps), then gave up.
    assert task.calls == 6
    assert pve_client.TASK_POLL_CONNECTION_GRACE_SEC == 300.0


def test_usb_passthrough_failure_explains_root_requirement() -> None:
    msg = pve_client._explain_pve_task_failure("only root can set 'usb1' config for real devices")
    assert "USB passthrough" in msg
