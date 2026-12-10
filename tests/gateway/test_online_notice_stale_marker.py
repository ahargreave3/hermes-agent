"""A crash notice is owed per CRASH, not per marker file left lying on disk.

Live evidence (K9, 2026-12-06): the boot after a ``taskkill /F`` stamped
``.restart_pending.json`` and posted "♻️ Gateway online" to the launch home channel at 13:29:44 —
but the marker stayed on disk, because a SERVED secondary profile's home channel sits on a platform
that profile disables (``platforms.slack.enabled: false``), so no transport will ever exist for it
and the ``owed <= delivered`` discharge never came true.

``_notice_owed_by_this_boot_pass`` then read that leftover on the NEXT boot as "still owed from THIS
boot": the unclean verdict was skipped, and the replay skipped the already-delivered chat — so a
second crash, days later, told the channel nothing. That is the one message this feature exists for.

Two rules keep it honest:
* the marker a boot reads can only suppress its OWN re-stamp within the same process
  (``_online_notice_stamped_this_boot``), never the announcement for a later crash;
* a home channel on a platform the serving profile disables is not an outstanding obligation — it is
  undeliverable by construction and must not hold the marker open forever.
"""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import gateway.run as gateway_run
from gateway.config import GatewayConfig, HomeChannel, Platform, PlatformConfig
from gateway.platforms.base import SendResult
from gateway.restart_notice import planned_restart_marker_path
from gateway.run_notifications_restart import UNCLEAN_ONLINE_NOTICE_REASON
from tests.gateway.restart_test_helpers import make_restart_runner

HOME_CHAT = "home-42"
ONLINE_NOTICE = "♻️ Gateway online — Hermes is back and ready."


def _write_lifecycle_sentinel(home, payload: dict) -> None:
    path = home / "state" / "gateway.lifecycle.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _write_marker(*, reason: str, delivered=None) -> None:
    """The marker exactly as the previous life's boot pass left it."""
    payload = {"requested_at": time.time() - 3600, "via_service": False, "detached": False}
    if reason:
        payload["reason"] = reason
    if delivered is not None:
        payload["delivered_targets"] = delivered
    planned_restart_marker_path().write_text(json.dumps(payload), encoding="utf-8")


def _adapter():
    return SimpleNamespace(
        send_path_degraded=False,
        send=AsyncMock(return_value=SendResult(success=True, message_id="unit-test-notice")),
    )


def _home_config(platform: Platform, chat_id: str, *, enabled: bool = True) -> GatewayConfig:
    return GatewayConfig(
        platforms={
            platform: PlatformConfig(
                enabled=enabled,
                gateway_restart_notification=True,
                home_channel=HomeChannel(platform=platform, chat_id=chat_id, name=chat_id),
            )
        }
    )


@pytest.fixture
def crash_runner(tmp_path, monkeypatch):
    """One boot of the gateway, with a Telegram home channel and a clean ledger home."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    runner, _adapter_not_needed = make_restart_runner()
    runner.config.platforms[Platform.TELEGRAM].home_channel = HomeChannel(
        platform=Platform.TELEGRAM, chat_id=HOME_CHAT, name="Family")
    runner._online_notice_stamped_this_boot = False
    return runner, tmp_path


def test_leftover_marker_from_the_last_crash_does_not_silence_the_next_one(crash_runner):
    """Crash #2 after crash #1's marker never discharged must still be announced."""
    runner, home = crash_runner
    _write_lifecycle_sentinel(home, {"phase": "running", "pid": 424242, "prior_unclean_exit": True})
    _write_marker(reason=UNCLEAN_ONLINE_NOTICE_REASON, delivered=[["telegram", HOME_CHAT, None]])

    assert runner._owe_online_notice_after_unclean_exit() is True, (
        "the ledger says this life follows an unclean death; the previous life's undischarged "
        "marker must not swallow the announcement")

    data = json.loads(planned_restart_marker_path().read_text(encoding="utf-8"))
    assert data["reason"] == UNCLEAN_ONLINE_NOTICE_REASON
    assert "delivered_targets" not in data, "a fresh obligation, not the last crash's leftovers"

    # Still once per life: the boot pass calling again in the same process owes nothing new.
    assert runner._owe_online_notice_after_unclean_exit() is False


def test_leftover_marker_is_dropped_when_this_life_follows_a_clean_exit(crash_runner):
    """A deliberate stop owes nothing, and must not inherit the last crash's obligation either."""
    runner, home = crash_runner
    _write_lifecycle_sentinel(home, {"phase": "running", "pid": 424242})
    _write_marker(reason=UNCLEAN_ONLINE_NOTICE_REASON, delivered=[["telegram", HOME_CHAT, None]])

    assert runner._owe_online_notice_after_unclean_exit() is False
    assert not planned_restart_marker_path().exists()


def test_unclean_prior_life_still_stamps_exactly_one_notice(crash_runner):
    """The behaviour that already worked: a hard kill with no marker on disk announces once."""
    runner, home = crash_runner
    _write_lifecycle_sentinel(home, {"phase": "running", "pid": 424242, "prior_unclean_exit": True})

    assert runner._owe_online_notice_after_unclean_exit() is True
    assert planned_restart_marker_path().exists()
    assert runner._owe_online_notice_after_unclean_exit() is False


@pytest.mark.asyncio
async def test_marker_discharges_when_the_only_outstanding_home_is_on_a_disabled_platform(
        tmp_path, monkeypatch):
    """A home channel on a platform that profile disables can never be reached: it is not owed."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.config = _home_config(Platform.TELEGRAM, HOME_CHAT)
    runner.config.sessions_dir = tmp_path / "sessions"
    launch = _adapter()
    runner.adapters = {Platform.TELEGRAM: launch}
    # The live shape: a served profile whose home channel points at a platform it has switched off.
    runner._profile_configs = {"dev": _home_config(Platform.SLACK, "C0DISABLED", enabled=False)}
    runner._profile_adapters = {"dev": {}}
    runner._planned_restart_notice_lock = None
    _write_marker(reason=UNCLEAN_ONLINE_NOTICE_REASON, delivered=[["telegram", HOME_CHAT, None]])

    await runner._replay_pending_planned_restart_notification()

    assert launch.send.await_count == 0, "the launch home was already notified for this crash"
    assert not planned_restart_marker_path().exists(), (
        "the disabled platform's home can never be reached; holding the marker open for it kept "
        "the next crash silent")


@pytest.mark.asyncio
async def test_marker_survives_for_an_enabled_but_unreachable_home(tmp_path, monkeypatch):
    """Control: a profile that could still connect keeps its notice owed (reconnect replay)."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(gateway_run, "_hermes_home", tmp_path)
    runner = object.__new__(gateway_run.GatewayRunner)
    runner.config = _home_config(Platform.TELEGRAM, HOME_CHAT)
    runner.config.sessions_dir = tmp_path / "sessions"
    runner.adapters = {Platform.TELEGRAM: _adapter()}
    runner._profile_configs = {"dev": _home_config(Platform.SLACK, "C0LATER", enabled=True)}
    runner._profile_adapters = {"dev": {}}
    runner._planned_restart_notice_lock = None
    _write_marker(reason=UNCLEAN_ONLINE_NOTICE_REASON, delivered=[["telegram", HOME_CHAT, None]])

    await runner._replay_pending_planned_restart_notification()

    assert planned_restart_marker_path().exists(), "dev's channel may still come up; keep the notice"
