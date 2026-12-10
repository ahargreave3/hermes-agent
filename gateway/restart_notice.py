"""Planned-restart marker: an online notice owed to home channels after an UNCLEAN death.

Deliberate stops and restarts are silent at both ends (``hermes gateway stop|restart``, an in-chat
restart, a ``--replace`` takeover), so nothing stamps this marker for them any more. The only writer
is the boot pass, when the lifecycle ledger says the previous life had no exit path
(``gateway/run_notifications_restart.py::_owe_online_notice_after_unclean_exit``): a crash deserves an
announcement, and the marker carries that obligation across reconnects until every home channel has
been reached.

The reader is ``gateway/run.py::_planned_restart_notification_path``; the roundtrip test in
``tests/gateway/test_planned_restart_marker_cli.py`` pins the two together. The filename predates the
inversion and is kept so an in-flight upgrade cannot strand a marker written by the old code.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from hermes_constants import get_process_hermes_home
from utils import atomic_json_write

logger = logging.getLogger(__name__)

PLANNED_RESTART_MARKER_FILENAME = ".restart_pending.json"


def planned_restart_marker_path(home: Path | None = None) -> Path:
    return (home or get_process_hermes_home()) / PLANNED_RESTART_MARKER_FILENAME


def write_planned_restart_marker(*, via_service: bool = False, detached: bool = False,
                                 reason: str = "") -> None:
    """Record that a home channel is owed the "back online" notice; never blocks the caller.

    The boot pass writes it for a previous life that had no exit path (``reason`` names the
    verdict). Best-effort like ``gateway.status.write_planned_stop_marker``: an unwritable home
    costs the notice, not the boot. Wider than ``OSError`` on purpose — a marker write that
    raises for any other reason must still not interrupt its caller.
    """
    try:
        payload = {
            "requested_at": time.time(),
            "via_service": bool(via_service),
            "detached": bool(detached),
        }
        if reason:
            payload["reason"] = reason
        atomic_json_write(planned_restart_marker_path(), payload, indent=None)
    except Exception:
        logger.debug(
            "Could not record the planned restart; home channels get no online notice", exc_info=True
        )
