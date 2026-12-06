"""A deliberate Windows CLI restart stamps NO online notice.

``hermes gateway restart`` is ``stop()`` + ``start()`` on Windows (no SIGUSR1). It used to stamp
``.restart_pending.json`` so the next boot told every home channel "Gateway online" — which made every
operator restart cost a chat message. The boot notice is now driven by the lifecycle ledger and fires
only for a previous life with no exit path, so this CLI path must leave the marker alone: the stop is
planned (marker consumed on Windows), the ledger records a clean exit, and the next boot says nothing.
"""

from __future__ import annotations

import pytest

from gateway import run as gateway_run

MARKER = ".restart_pending.json"


@pytest.fixture
def hermes_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    return tmp_path


@pytest.mark.platforms("windows")
def test_restart_never_stamps_the_online_notice(hermes_home, monkeypatch):
    from hermes_cli import gateway as gw_facade
    from hermes_cli import gateway_windows as gw

    marker = hermes_home / MARKER
    seen: dict[str, bool] = {}
    monkeypatch.setattr(gw, "_wait_for_gateway_absent", lambda timeout_s=30.0: True)
    monkeypatch.setattr(gw_facade, "_wait_for_api_server_port_free", lambda: None)
    monkeypatch.setattr(gw, "stop", lambda: seen.setdefault("marker_at_stop", marker.exists()))
    monkeypatch.setattr(gw, "start", lambda: seen.setdefault("marker_at_start", marker.exists()))
    monkeypatch.setattr(gw, "_wait_for_gateway_ready", lambda timeout_s=15.0: True)

    gw.restart()

    assert seen["marker_at_stop"] is False, "a deliberate restart owes no online notice"
    assert seen["marker_at_start"] is False, "the next boot must not announce a planned restart"
    assert not marker.exists()


@pytest.mark.platforms("windows")
def test_restart_still_fails_loudly_when_no_gateway_comes_back(hermes_home, monkeypatch):
    from hermes_cli import gateway as gw_facade
    from hermes_cli import gateway_windows as gw

    monkeypatch.setattr(gw, "_wait_for_gateway_absent", lambda timeout_s=30.0: True)
    monkeypatch.setattr(gw_facade, "_wait_for_api_server_port_free", lambda: None)
    monkeypatch.setattr(gw, "stop", lambda: None)
    monkeypatch.setattr(gw, "start", lambda: None)

    def not_ready(timeout_s=15.0):
        raise RuntimeError("Gateway restart did not produce a running gateway process.")

    monkeypatch.setattr(gw, "_wait_for_gateway_ready", not_ready)
    with pytest.raises(RuntimeError):
        gw.restart()
    assert not (hermes_home / MARKER).exists()
