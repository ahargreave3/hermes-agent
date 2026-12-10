r"""Live Windows probe: pre-suffix gateway launchers are reported by ``status`` and removed by
``uninstall`` (#116157).

Runs only on real Windows (the on-demand ``wine2e/**`` windows-latest lane). It registers a REAL
Scheduled Task named ``Hermes_Gateway`` (harmless action) plus a pre-suffix Startup entry under a
temp APPDATA, then drives the production ``status()`` / ``uninstall()`` against ``schtasks.exe``.

TWO fences keep this off any host where ``\Hermes_Gateway`` is the LIVE gateway boot task. Without
them a default ``pytest`` run on a developer host replaced the boot task with a logon-only task
pointing at a ``pytest-of-*`` temp launcher and then deleted it, leaving the host with no boot task
at all — invisible until the next reboot (t_b259680b, measured on K9 2026-12-10):

* ``integration`` — ``pyproject``'s ``addopts`` deselect it and the OS lanes' file selector drops
  it, so ``pytest tests/`` never collects it. Opt in with ``-m "platforms and integration"``
  (``-m`` replaces ``addopts``)::

      bash scripts/run_tests.sh tests/hermes_cli/test_legacy_launchers_windows_live.py \
          -- -m "platforms and integration"

* ``HERMES_ALLOW_LIVE_TASKS=1`` — even when selected it SKIPS without the opt-in, and it FAILS
  before registering anything on a host that already carries ``\Hermes_Gateway``, because that task
  is somebody's boot task. Restore a host that lost its task with::

      schtasks /Create /F /TN Hermes_Gateway /XML %LOCALAPPDATA%\hermes\gateway-service\Hermes_Gateway.boot.xml
"""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from hermes_cli import gateway_windows

LEGACY_TASK_NAME = "Hermes_Gateway"
LIVE_TASKS_OPT_IN_ENV = "HERMES_ALLOW_LIVE_TASKS"

pytestmark = [
    pytest.mark.platforms("windows"),
    # Registers and deletes a REAL Scheduled Task: never part of a default run, never in an OS lane.
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get(LIVE_TASKS_OPT_IN_ENV) != "1",
        reason=(
            f"registers a REAL Scheduled Task \\{LEGACY_TASK_NAME}; "
            f"set {LIVE_TASKS_OPT_IN_ENV}=1 on a throwaway Windows runner to opt in"
        ),
    ),
]


def _schtasks() -> str:
    return shutil.which("schtasks") or "schtasks"


def _task_exists() -> bool:
    """Read-only probe (``/Query`` is benign on a live host, unlike ``/Create``)."""
    query = subprocess.run(
        [_schtasks(), "/Query", "/TN", LEGACY_TASK_NAME],
        capture_output=True, text=True, timeout=60, check=False,
    )
    return query.returncode == 0


def test_status_warns_and_uninstall_removes_pre_suffix_launchers(tmp_path, monkeypatch, capsys):
    if _task_exists():
        pytest.fail(
            f"refusing to run: this host already has a Scheduled Task \\{LEGACY_TASK_NAME}, which on "
            f"an installed host is the LIVE gateway boot task. Registering over it replaces the boot "
            f"trigger with a logon-only one and the teardown leaves the host with NO boot task at "
            f"all. Run this on a throwaway Windows runner instead; if a previous crash left the task "
            f"behind, export it (`schtasks /Query /TN {LEGACY_TASK_NAME} /XML > task.xml`) and delete "
            f"it here consciously.",
            pytrace=False,
        )

    # The shared isolation fixture uses tmp_path / "hermes" as the Windows native default.
    home = tmp_path / "custom-hermes"
    (home / "gateway-service").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    appdata = tmp_path / "AppData" / "Roaming"
    startup = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    startup.mkdir(parents=True)
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setattr(gateway_windows, "_gateway_pids", lambda *a, **k: [])
    monkeypatch.setattr(gateway_windows, "_print_start_attestation_warning", lambda: None)

    current = gateway_windows.get_task_name()
    assert current != LEGACY_TASK_NAME, "a temp home must carry a profile suffix"
    legacy_pair = home / "gateway-service" / f"{LEGACY_TASK_NAME}.vbs"
    legacy_pair.write_text("' pre-suffix launcher\r\n", encoding="utf-8")
    # Both objects must point INTO this home: a bare-named task/entry targeting another home is a
    # sibling install (the default profile's live gateway) and is deliberately left alone.
    legacy_vbs = startup / f"{LEGACY_TASK_NAME}.vbs"
    legacy_vbs.write_text(gateway_windows._build_startup_launcher(legacy_pair.with_suffix(".cmd")), encoding="utf-8")

    schtasks = _schtasks()
    create = subprocess.run(
        [schtasks, "/Create", "/F", "/TN", LEGACY_TASK_NAME, "/SC", "ONLOGON", "/TR", f"wscript.exe //B {legacy_pair}"],
        capture_output=True, text=True, timeout=60,
        check=False,
    )
    assert create.returncode == 0, create.stderr
    try:
        gateway_windows.status()
        out = capsys.readouterr().out
        assert f"legacy pre-suffix Scheduled Task still installed: {LEGACY_TASK_NAME}" in out
        assert f"legacy pre-suffix Windows login item still installed: {legacy_vbs}" in out
        assert f"legacy pre-suffix task launcher still installed: {legacy_pair}" in out
        assert "hermes gateway uninstall" in out

        gateway_windows.uninstall()
        out = capsys.readouterr().out
        assert f"Removed legacy pre-suffix Scheduled Task '{LEGACY_TASK_NAME}'" in out
        assert not legacy_vbs.exists()
        assert not legacy_pair.exists()
        query = subprocess.run([schtasks, "/Query", "/TN", LEGACY_TASK_NAME], capture_output=True, text=True, timeout=60, check=False)
        assert query.returncode != 0, "the pre-suffix task must be gone after uninstall"

        gateway_windows.status()
        assert "legacy pre-suffix" not in capsys.readouterr().out
    finally:
        # Only ever reached after the refusal above proved no task belonged to this host.
        subprocess.run([schtasks, "/Delete", "/F", "/TN", LEGACY_TASK_NAME], capture_output=True, text=True, timeout=60, check=False)
