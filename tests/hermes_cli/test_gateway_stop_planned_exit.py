"""``hermes gateway stop`` must not file its own hard kill as a crash.

The stop drains through the planned-stop marker and, when a live session outlasts the grace period,
force-terminates. That kill means the dying process never runs ``mark_exited``: without a receipt the
next boot reads ``phase=running`` and calls a deliberate stop an unclean death — the exact flag the
crash notice keys off (``gateway/run_notifications_restart.py::_owe_online_notice_after_unclean_exit``).
"""

from __future__ import annotations

import pytest

from hermes_cli import gateway_windows as gw

GATEWAY_PID = 111


@pytest.mark.platforms("windows")
def test_stop_records_a_planned_exit_for_the_pids_it_killed(monkeypatch):
    recorded: list[list[int]] = []
    monkeypatch.setattr(gw, "_clear_start_attestation", lambda: None)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda: GATEWAY_PID)
    monkeypatch.setattr(gw, "_collect_gateway_stop_pids", lambda primary_pid=None: [GATEWAY_PID])
    monkeypatch.setattr(gw, "_gateway_pid_identities", lambda pids: {pid: 1.0 for pid in pids})
    monkeypatch.setattr(gw, "_drain_gateway_pid", lambda pid, timeout: False)  # grace period expires
    monkeypatch.setattr(gw, "is_task_registered", lambda: False)
    monkeypatch.setattr(gw, "_force_terminate_known_gateway_pids", lambda identities: [GATEWAY_PID])
    monkeypatch.setattr(gw, "_record_planned_exit_for_killed", lambda pids: recorded.append(list(pids)) or [])

    gw.stop()

    assert recorded == [[GATEWAY_PID]], "the CLI's own kill must be recorded as a planned stop"


@pytest.mark.platforms("windows")
def test_stop_records_nothing_when_the_drain_succeeds(monkeypatch):
    recorded: list[list[int]] = []
    monkeypatch.setattr(gw, "_clear_start_attestation", lambda: None)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda: GATEWAY_PID)
    monkeypatch.setattr(gw, "_collect_gateway_stop_pids", lambda primary_pid=None: [GATEWAY_PID])
    monkeypatch.setattr(gw, "_gateway_pid_identities", lambda pids: {pid: 1.0 for pid in pids})
    monkeypatch.setattr(gw, "_drain_gateway_pid", lambda pid, timeout: True)  # drained cleanly
    monkeypatch.setattr(gw, "is_task_registered", lambda: False)
    monkeypatch.setattr(gw, "_force_terminate_known_gateway_pids", lambda identities: [])
    monkeypatch.setattr(gw, "_record_planned_exit_for_killed", lambda pids: recorded.append(list(pids)) or [])

    gw.stop()

    assert recorded == []  # the process marked its own exit; nothing to vouch for


def test_record_planned_exit_skips_a_pid_that_is_still_alive(monkeypatch):
    """A kill that has not landed yet (or failed) must never declare the life over."""
    marked: list[int] = []
    monkeypatch.setattr(gw, "_KILLED_EXIT_WAIT_S", 0.1)
    monkeypatch.setattr("gateway.status._pid_exists", lambda pid: True)
    monkeypatch.setattr("gateway.lifecycle_ledger.mark_planned_exit", lambda pid: marked.append(pid) or True)

    assert gw._record_planned_exit_for_killed([GATEWAY_PID]) == []
    assert marked == []


def test_record_planned_exit_marks_a_gone_pid(monkeypatch):
    marked: list[int] = []
    monkeypatch.setattr("gateway.status._pid_exists", lambda pid: False)
    monkeypatch.setattr("gateway.lifecycle_ledger.mark_planned_exit", lambda pid: marked.append(pid) or True)

    assert gw._record_planned_exit_for_killed([GATEWAY_PID]) == [GATEWAY_PID]
    assert marked == [GATEWAY_PID]
