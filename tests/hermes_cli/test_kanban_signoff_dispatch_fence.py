"""A signed-off card is waiting on a human: it must not be dispatched or re-handed off.

Regression for t_96ce33c8. On 2026-12-09 ``t_19e0f24f`` carried a reviewer
``signoff:`` on ``cdf52c68`` and could not be released, because it could not sit
still: every time it reached ``review`` the dispatcher claimed it for the
reviewer within 60 seconds (runs 821, 822, 830, 842 — all the same sha), and the
release gate reads only ``review``.

Two contracts are pinned here:

* **Dispatch eligibility** — :func:`hermes_cli.kanban_db_dispatch._lane_rows`
  (the selection point both lanes and the review-budget reservation read) never
  returns a card the gate signed off, so it stays in ``review`` where the gate can
  read it, tick after tick.
* **The loop guard** — ``kanban_request_review`` on an unchanged (card, sha) is
  refused with a reason, while the legitimate paths stay open: a new commit, a
  handoff answering ``changes_requested``, an unblock, and the first handoff that
  carries an already-written ``signoff:`` back into ``review`` (the reviewer
  signing off mid-run).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd


SHA_A = "cdf52c683426b8d5c79d8a91a4ca515581dd9f34"
SHA_B = "8d53ca1cfad0000000000000000000000000abcd"
GATE = "release-gate"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB (same shape as the dispatcher tests)."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def clock(monkeypatch):
    """Deterministic, strictly increasing wall clock: every read advances 5s.

    ``review_requested`` ordering is compared on whole-second timestamps, so a
    test that posts a verdict and two handoffs inside one second cannot tell them
    apart. The kernel's own writes are second-resolution; this just proves the
    before/after ordering it relies on.
    """
    state = {"now": 1_000}

    def tick() -> int:
        state["now"] += 5
        return state["now"]

    monkeypatch.setattr(kb.time, "time", tick)
    return tick


def _signoff(conn, tid, sha=SHA_A) -> None:
    marker = {"action": "signoff", "by": "reviewer", "verdict": "approved",
              "sha": sha, "branch": "rebase/t_893fcae5-passclock", "key": "k" + sha[:8]}
    kb.add_comment(conn, tid, GATE, "signoff: " + json.dumps(marker))


def _in_review(conn, sha=SHA_A) -> str:
    """A card in ``review`` whose latest handoff names *sha*."""
    tid = kb.create_task(conn, title="passclock", assignee="dev")
    ok, reason = kb.request_review(
        conn, tid, summary="built it", metadata={"commit": sha},
        reviewer="reviewer", with_reason=True)
    assert ok, reason
    return tid


def _events(conn, tid, kind: str) -> list[dict]:
    rows = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id",
        (tid, kind),
    ).fetchall()
    return [json.loads(r["payload"]) if r["payload"] else {} for r in rows]


# ---------------------------------------------------------------------------
# 1. Dispatch eligibility: a signed-off card stays in `review`
# ---------------------------------------------------------------------------

def test_signed_off_card_is_not_claimed_and_survives_three_ticks(
    kanban_home, all_assignees_spawnable, clock,
):
    with kbc.connect() as conn:
        tid = _in_review(conn)
        _signoff(conn, tid)
        assert kb.signed_off_awaiting_release(conn, tid) is not None

        results = [
            kbd.dispatch_once(conn, spawn_fn=lambda _t, _w: 4242) for _ in range(3)
        ]
        task = kb.get_task(conn, tid)

    assert [r.spawned for r in results] == [[], [], []]
    assert task.status == "review"
    assert task.claim_lock is None
    assert _events(conn, tid, "claimed") == []
    # Telemetry agrees: there is no spawnable review work on this board.
    assert kbd.has_spawnable_review(conn) is False


def test_unsinged_review_card_is_still_claimed_control(
    kanban_home, all_assignees_spawnable, clock,
):
    """The guard must not freeze ordinary review work (proves the test is not vacuous)."""
    with kbc.connect() as conn:
        tid = _in_review(conn)
        assert kb.signed_off_awaiting_release(conn, tid) is None
        assert kbd.has_spawnable_review(conn) is True
        res = kbd.dispatch_once(conn, spawn_fn=lambda _t, _w: 4242)
        task = kb.get_task(conn, tid)

    assert [t for t, _a, _w in res.spawned] == [tid]
    assert task.status == "running"
    assert task.assignee == "reviewer"


def test_released_card_is_no_longer_held(kanban_home, clock):
    """Once the gate lands the work its `release:` marker ends the hold."""
    with kbc.connect() as conn:
        tid = _in_review(conn)
        _signoff(conn, tid)
        assert kb.signed_off_awaiting_release(conn, tid) is not None
        kb.add_comment(conn, tid, GATE, "release: " + json.dumps(
            {"action": "release", "sha": SHA_A, "old": "365a5bb", "new": SHA_A}))
        assert kb.signed_off_awaiting_release(conn, tid) is None


def test_gate_refusal_is_not_a_hold(kanban_home, clock):
    """`release-gate refused:` means rework, not release: the card is dispatchable again."""
    with kbc.connect() as conn:
        tid = _in_review(conn)
        _signoff(conn, tid)
        kb.add_comment(conn, tid, GATE, "release-gate refused: not a fast-forward")
        assert kb.signed_off_awaiting_release(conn, tid) is None


# ---------------------------------------------------------------------------
# 2. The loop guard: a second handoff of the same commit is refused
# ---------------------------------------------------------------------------

def _claim(conn, tid):
    claimed = kb.claim_review_task(conn, tid)
    assert claimed is not None
    return claimed.current_run_id


def test_second_request_review_on_unchanged_sha_is_refused(kanban_home, clock):
    with kbc.connect() as conn:
        tid = _in_review(conn)
        run_id = _claim(conn, tid)
        ok, reason = kb.request_review(
            conn, tid, summary="same tree, again", metadata={"commit": SHA_A},
            expected_run_id=run_id, with_reason=True)
        task = kb.get_task(conn, tid)

    assert ok is False
    assert "already handed to review" in reason
    assert SHA_A[:12] in reason
    assert task.status == "running"  # untouched and retryable, not bounced to review
    assert _events(conn, tid, "review_loop_refused")


def test_new_commit_is_accepted(kanban_home, clock):
    with kbc.connect() as conn:
        tid = _in_review(conn)
        run_id = _claim(conn, tid)
        ok, reason = kb.request_review(
            conn, tid, summary="fix applied", metadata={"commit": SHA_B},
            expected_run_id=run_id, with_reason=True)
        task = kb.get_task(conn, tid)

    assert ok is True, reason
    assert task.status == "review"


def test_handoff_answering_changes_requested_is_accepted(kanban_home, clock):
    """Run 814's shape: the reviewer sent it back, dev re-hands the same tree with the fix."""
    with kbc.connect() as conn:
        tid = _in_review(conn)
        run_id = _claim(conn, tid)
        ok, detail = kb.request_changes(conn, tid, reason="correct the test count",
                                        expected_run_id=run_id)
        assert ok is True, detail
        ok, reason = kb.request_review(
            conn, tid, summary="count corrected", metadata={"commit": SHA_A},
            with_reason=True)
        task = kb.get_task(conn, tid)

    assert ok is True, reason
    assert task.status == "review"


def test_handoff_naming_no_commit_is_never_refused(kanban_home, clock):
    """The guard must not invent evidence: no sha in metadata means no claim of sameness."""
    with kbc.connect() as conn:
        tid = _in_review(conn)
        run_id = _claim(conn, tid)
        ok, reason = kb.request_review(
            conn, tid, summary="no sha here", metadata={"notes": "hand-written"},
            expected_run_id=run_id, with_reason=True)

        assert ok is True, reason


# ---------------------------------------------------------------------------
# 3. The reviewer signs off mid-run: the first handoff back into `review` is legal
# ---------------------------------------------------------------------------

def test_first_handoff_after_mid_run_signoff_is_allowed_then_refused(kanban_home, clock):
    """`_signable()` keeps letting the live-run holder sign off; the handoff that
    carries that verdict into `review` must work exactly once."""
    with kbc.connect() as conn:
        tid = _in_review(conn)
        run_id = _claim(conn, tid)
        _signoff(conn, tid)  # written DURING the reviewer run
        ok, reason = kb.request_review(
            conn, tid, summary="signed off mid-run", metadata={"commit": SHA_A},
            reviewer="reviewer", expected_run_id=run_id, with_reason=True)
        assert ok is True, reason
        assert kb.get_task(conn, tid).status == "review"

        run_id = _claim(conn, tid)
        ok, reason = kb.request_review(
            conn, tid, summary="again", metadata={"commit": SHA_A},
            reviewer="reviewer", expected_run_id=run_id, with_reason=True)

    assert ok is False
    assert "already carries the release gate's signoff" in reason
    assert "waiting on Andrew" in reason
