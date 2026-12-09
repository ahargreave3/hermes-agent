"""Tests for live auto-decompose settings resolution (issue #49638).

The gateway dispatcher used to capture ``kanban.auto_decompose`` once at boot,
so a user who flipped it to ``false`` to STOP runaway auto-decompose (which had
created and launched tasks they didn't intend) found the flag had no effect
without a full gateway restart. ``_resolve_auto_decompose_settings`` is now
called every tick, reading the current config.

The second half covers what the tick does with a card that is waiting on a
human: it used to be fanned out (t_19e0f24f), so ``_decompose_one`` now parks
such a card back in ``blocked`` where the human can find it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from gateway.kanban_watchers_common import _resolve_auto_decompose_settings
from gateway.kanban_watchers_dispatcher import _KanbanDispatcher
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_decompose import DecomposeOutcome


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    return home


def test_disabled_when_flag_false():
    enabled, _per_tick = _resolve_auto_decompose_settings(
        lambda: {"kanban": {"auto_decompose": False}}
    )
    assert enabled is False


class _StubDecomposer:
    """Stands in for ``hermes_cli.kanban_decompose`` in one tick."""

    def __init__(self, outcome: DecomposeOutcome) -> None:
        self.outcome = outcome
        self.calls: list[str] = []

    def decompose_task(self, task_id: str, *, author=None, timeout=None):
        self.calls.append(task_id)
        return self.outcome


def test_human_waiting_card_is_restored_to_blocked_not_decomposed(kanban_home):
    """No children minted, and the card goes back to ``blocked`` with its block
    record intact, in the same tick that refused to decompose it."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="land the approved fix", assignee="dev", triage=True)
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET block_kind = 'needs_input', block_recurrences = 2, "
                "block_reason = 'waiting on Andrew', block_resolution = 'Andrew says go' "
                "WHERE id = ?", (tid,),
            )

    stub = _StubDecomposer(DecomposeOutcome(
        tid, False, "blocked on a human (kind=needs_input)", restore_blocked=True,
    ))
    assert _KanbanDispatcher._decompose_one(stub, "default", tid) == 0
    assert stub.calls == [tid]

    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
        assert task.status == "blocked"
        assert (task.block_kind, task.block_resolution) == ("needs_input", "Andrew says go")
        assert kb.child_ids(conn, tid) == []
        status_events = [e for e in kb.list_events(conn, tid) if e.kind == "status"]
        assert status_events[-1].payload["restored_from"] == "triage"


