"""A card that completed inside its FINAL iteration must not also record ``timed_out``.

The incident: ``t_ca300530`` recorded ``completed`` at 18:46:38 and ``timed_out``
("Iteration budget exhausted (90/90)", ``retry_status: ready``) at 18:46:43, then exited
clean. Nothing was retried, but the operator was told "will retry" — and in the reversed
ordering that pair promotes a finished card back to ``ready`` and re-runs it.

The worker spent its last iteration on the closing turn (comment + ``kanban_complete``),
which closes the run; the budget guard then fired on the same, already-closed run. The
``_end_run`` CAS makes the close a no-op, but the event and the failure counter are not
CAS-guarded — so the guard has to assert terminal completion itself.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _events(conn, task_id: str) -> list[str]:
    return [row["kind"] for row in conn.execute(
        "SELECT kind FROM task_events WHERE task_id = ? ORDER BY id", (task_id,)
    ).fetchall()]


def _runs(conn, task_id: str) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM task_runs WHERE task_id = ?", (task_id,)
    ).fetchone()[0]


def _claimed(conn, title: str):
    """A card claimed the way the dispatcher claims it: one open run."""
    task_id = kb.create_task(conn, title=title, assignee="dev")
    claimed = kb.claim_task(conn, task_id, claimer="dev:test")
    assert claimed is not None
    return task_id, claimed


class _BudgetAgent:
    """The minimum shape ``_resolve_budget_fallback`` reads."""

    def __init__(self, max_iterations: int = 90):
        self.max_iterations = max_iterations
        self.iteration_budget = SimpleNamespace(
            remaining=0, used=max_iterations, max_total=max_iterations
        )
        self.quiet_mode = True
        self._response_was_previewed = False
        self.max_iterations_summary_calls = 0

    def _emit_diagnostic_status(self, *_args, **_kwargs):
        pass

    def _safe_print(self, *_args, **_kwargs):
        pass

    def _handle_max_iterations(self, messages, api_call_count):
        self.max_iterations_summary_calls += 1
        return "summary from the extra call"


def _fire_budget_guard(task_id: str, *, api_call_count: int = 90, max_iterations: int = 90):
    """Drive the real decision point: budget exhausted on the last iteration."""
    from agent.turn_finalizer import _resolve_budget_fallback

    agent = _BudgetAgent(max_iterations=max_iterations)
    return _resolve_budget_fallback(
        agent,
        final_response=None,
        api_call_count=api_call_count,
        interrupted=False,
        failed=False,
        messages=[{"role": "user", "content": "do the work"}],
        _turn_exit_reason="budget_exhausted",
        _pending_verification_response=None,
        _pending_verification_response_previewed=False,
        logger=logging.getLogger("test"),
    )


def test_completing_on_the_final_iteration_records_one_terminal_event(kanban_home, monkeypatch):
    """The regression: complete on the last iteration → ``completed`` only, no retry."""
    monkeypatch.setenv("HERMES_KANBAN_TASK", "placeholder")

    with kbc.connect() as conn:
        task_id, run = _claimed(conn, "closing turn uses the final iteration")
        monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
        # The worker's closing turn: it completes the card inside its last iteration.
        assert kb.complete_task(
            conn, task_id, summary="finished on the final iteration",
            expected_run_id=run.current_run_id,
        )
        before = _events(conn, task_id)

        # …then the budget guard evaluates that same turn as "budget exhausted".
        _fire_budget_guard(task_id)

        after = _events(conn, task_id)
        assert after == before, after
        assert after.count("completed") == 1
        assert "timed_out" not in after
        assert "gave_up" not in after

        task = kb.get_task(conn, task_id)
        assert task is not None
        assert task.status == "done"
        assert task.current_run_id is None
        assert task.consecutive_failures == 0
        # Nothing re-queued the card: still exactly the one run the worker opened.
        assert _runs(conn, task_id) == 1

        # The closing turn spent the final iteration — recorded as a NOTE, not a failure.
        metadata = json.loads(conn.execute(
            "SELECT metadata FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()["metadata"])
        assert "last turn used the final iteration" in metadata["budget"]["note"]
        assert metadata["budget"]["budget_used"] == 90
        assert metadata["budget"]["budget_max"] == 90


def test_open_run_budget_exhaustion_still_records_timed_out(kanban_home, monkeypatch):
    """Control: a worker that dies mid-work still gets the honest ``timed_out`` + retry."""
    with kbc.connect() as conn:
        task_id, _run = _claimed(conn, "runs out of budget mid-work")
        monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)

        _fire_budget_guard(task_id)

        kinds = _events(conn, task_id)
        assert "timed_out" in kinds
        task = kb.get_task(conn, task_id)
        assert task is not None
        assert task.status == "ready"  # the retry IS queued here
        assert task.consecutive_failures == 1


def test_a_superseded_run_does_not_record_against_the_new_run(kanban_home, monkeypatch):
    """The dangerous ordering: our run was requeued while we lingered — do not poison it.

    The card was reclaimed and re-claimed, so a NEW run is live. A late budget guard from
    the old worker must not stamp ``timed_out`` (and a ready/retry promotion) onto the
    card that is now being worked again.
    """
    with kbc.connect() as conn:
        task_id, first = _claimed(conn, "reclaimed while its worker lingered")
        monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(first.current_run_id))

        assert kb.reclaim_task(conn, task_id, reason="operator retry")
        retry = kb.claim_task(conn, task_id, claimer="dev:retry")
        assert retry is not None and retry.current_run_id != first.current_run_id
        before = _events(conn, task_id)

        _fire_budget_guard(task_id)  # the OLD worker's pinned run

        assert _events(conn, task_id) == before
        assert "timed_out" not in before
        task = kb.get_task(conn, task_id)
        assert task is not None
        assert task.status == "running"
        assert task.current_run_id == retry.current_run_id  # the live retry survives
        assert task.consecutive_failures == 0


def test_record_task_failure_refuses_a_settled_run(kanban_home):
    """The same invariant one level down: no second terminal event on a settled run."""
    with kbc.connect() as conn:
        task_id, run = _claimed(conn, "settled before a late failure")
        assert kb.complete_task(conn, task_id, summary="already done",
                               expected_run_id=run.current_run_id)
        before = _events(conn, task_id)

        assert kbd._record_task_failure(
            conn, task_id, "Iteration budget exhausted (90/90)",
            outcome="timed_out", release_claim=True, end_run=True,
        ) is False

        assert _events(conn, task_id) == before
        assert "timed_out" not in before
        settled = kb.get_task(conn, task_id)
        assert settled is not None
        assert settled.consecutive_failures == 0


def test_timeout_notice_says_done_when_no_retry_was_queued():
    """The notice must not say "will retry" for a card that is finished."""
    from tui_gateway.session_notifications import _kb_timed_out

    done = SimpleNamespace(status="done", last_failure_error="Iteration budget exhausted (90/90)")
    notice = _kb_timed_out(done, {}, "")
    assert "done" in notice
    assert "will retry" not in notice

    queued = SimpleNamespace(status="ready")
    assert _kb_timed_out(queued, {"limit_seconds": 600}, "").endswith("; will retry")

    # Unknown status: never promise a retry we cannot see.
    assert "will retry" not in _kb_timed_out(SimpleNamespace(), {}, "")


def test_gateway_timeout_ping_drops_the_retry_claim_when_nothing_is_queued():
    """The gateway renderer reads the same evidence, not the event's intent."""
    from gateway.kanban_watchers_notifier import _fmt_timed_out
    from gateway.kanban_watchers_common import kanban_retry_queued

    ev = SimpleNamespace(kind="timed_out", payload={"limit_seconds": 600})
    # The record carries title + card_link on every kind (ping commit); a fake without
    # them is stale, not a renderer contract.
    done = SimpleNamespace(head="Kanban t_x", title="Kanban t_x", card_link="",
                           task=SimpleNamespace(status="done"))
    text, _handoff, _detail = _fmt_timed_out(ev, done)
    assert "no retry was queued" in text
    assert "retried automatically" not in text

    queued = SimpleNamespace(head="Kanban t_x", title="Kanban t_x", card_link="",
                             task=SimpleNamespace(status="ready"))
    text, _handoff, _detail = _fmt_timed_out(ev, queued)
    assert "retried automatically" in text

    assert kanban_retry_queued(SimpleNamespace(status="done")) is False
    assert kanban_retry_queued(SimpleNamespace(status="ready")) is True
    assert kanban_retry_queued(SimpleNamespace()) is None
