"""``hermes kanban archive <id> [<id> ...]`` must finish the batch.

Cleanup after the 2026-12-08 live-board incident needed one command to archive
~60 bogus cards. A batch that stops at the first refusal (a card someone already
archived, a card a concurrent run moved) leaves the operator hand-running the
rest. Refusals are reported per card and the batch keeps going.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_output import _bulk_apply


@pytest.fixture
def board(tmp_path: Path):
    db = tmp_path / "kanban.db"
    kbc.init_db(db)
    with kbc.connect(db) as conn:
        yield conn


def test_bulk_archive_continues_past_a_refused_card(board) -> None:
    review = kb.create_task(board, title="in review", assignee="worker")
    assert kb.request_review(board, review, summary="done", reviewer="reviewer")
    ready = kb.create_task(board, title="ready card", assignee="worker")
    already = kb.create_task(board, title="already archived", assignee="worker")
    assert kb.archive_task(board, already)

    rc = _bulk_apply(
        [already, review, ready],
        lambda tid: kb.archive_task(board, tid),
        lambda tid: f"Archived {tid}",
        lambda tid: f"cannot archive {tid}",
    )

    # The refusal is reported (non-zero exit) but does not abort the batch.
    assert rc == 1
    statuses = dict(board.execute("SELECT id, status FROM tasks").fetchall())
    assert statuses[review] == "archived"
    assert statuses[ready] == "archived"


def test_bulk_archive_is_zero_when_every_card_archives(board) -> None:
    a = kb.create_task(board, title="review me", assignee="worker")
    assert kb.request_review(board, a, summary="done", reviewer="reviewer")
    b = kb.create_task(board, title="ready card", assignee="worker")

    rc = _bulk_apply(
        [a, b],
        lambda tid: kb.archive_task(board, tid),
        lambda tid: f"Archived {tid}",
        lambda tid: f"cannot archive {tid}",
    )

    assert rc == 0
    statuses = dict(board.execute("SELECT id, status FROM tasks").fetchall())
    assert statuses[a] == "archived"
    assert statuses[b] == "archived"
