"""An unblocked card resumes the lane it is actually in, not the one it left.

The defect (card `t_14f751de`, measured in `task_events`): a reviewer blocked a
card from the `review` column at 22:34, the operator reassigned it to `dev` at
01:27:18, and `kanban_unblock` at 01:27:22 put it back in **`review`** — the
`resume_status: review` recorded on the block event won, because a reassignment
while a card is blocked writes only the new owner. Four minutes later the
dispatcher claimed it with `source_status: review` and spawned a reviewer for
work nobody had implemented.

The rule: a `review` resume hint is only valid while the card still belongs to
the desk that was asked to review it. Handed to anyone else after that, the card
resumes `ready`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _seed(conn, tid: str, events: list[tuple[str, dict | None]]) -> None:
    """Write the event log a night of handoffs leaves behind, oldest first."""
    with kbc.write_txn(conn):
        for kind, payload in events:
            kb._append_event(conn, tid, kind, payload)


def _blocked_card(conn, tid: str, events: list[tuple[str, dict | None]]) -> None:
    conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (tid,))
    conn.commit()
    _seed(conn, tid, events)


HANDOFF = ("review_requested", {"summary": "done", "implementer": "dev", "reviewer": "reviewer"})
BLOCKED_FROM_REVIEW = ("blocked", {"reason": "needs a human", "resume_status": "review"})


def test_reassigned_implementation_card_resumes_ready(kanban_home: Path) -> None:
    """The measured sequence: blocked from review, assigned dev, unblocked."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="option 1 must be built")
        _blocked_card(conn, tid, [
            HANDOFF,
            BLOCKED_FROM_REVIEW,
            ("assigned", {"assignee": "dev", "from": "reviewer"}),
        ])
        assert kb.unblock_task(conn, tid)
        task = kb.get_task(conn, tid)
        assert task.status == "ready", (
            "a card reassigned out of the review desk must not resume in `review`: "
            "the dispatcher would spawn a reviewer for unbuilt work")


def test_the_review_desks_own_card_still_resumes_review(kanban_home: Path) -> None:
    """Unchanged behaviour where it is right: still the reviewer's card."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="review me")
        _blocked_card(conn, tid, [
            HANDOFF,
            BLOCKED_FROM_REVIEW,
            ("assigned", {"assignee": "reviewer", "from": "dev"}),
        ])
        assert kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).status == "review"


def test_no_reassignment_keeps_the_review_resume(kanban_home: Path) -> None:
    """Legacy shape: nothing reassigned the card, so the hint stands."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="review me")
        _blocked_card(conn, tid, [HANDOFF, BLOCKED_FROM_REVIEW])
        assert kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).status == "review"


def test_a_later_assignment_back_to_the_reviewer_wins(kanban_home: Path) -> None:
    """Only the NEWEST assignment decides: dev then back to reviewer resumes review."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="review me anyway")
        _blocked_card(conn, tid, [
            HANDOFF,
            BLOCKED_FROM_REVIEW,
            ("assigned", {"assignee": "dev", "from": "reviewer"}),
            ("assigned", {"assignee": "reviewer", "from": "dev"}),
        ])
        assert kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).status == "review"


def test_a_reclaim_hint_from_the_review_lane_is_also_policed(kanban_home: Path) -> None:
    """`retry_status` from a reclaim is the same hint, and the same rule applies."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="interrupted review")
        _blocked_card(conn, tid, [
            HANDOFF,
            ("reclaimed", {"manual": True, "retry_status": "review"}),
            ("assigned", {"assignee": "dev", "from": "reviewer"}),
        ])
        assert kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).status == "ready"
