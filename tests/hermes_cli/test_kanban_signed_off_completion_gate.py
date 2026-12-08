"""A signed-off gated card must stay in ``review`` — the kernel refuses the close.

Approving an ``agh3/agh3-ai-os`` card is the release gate's ``signoff``, and it
leaves the card in ``review`` on purpose: the gate releases only from that
column and ``done`` cannot be reopened. The reviewer desk completed four such
cards on 2026-12-08 anyway, so ``main`` silently stayed put while the board read
``done``. Written guidance had already failed three times, so
``signed_off_completion_gate`` enforces the rule where a paragraph cannot.

Detection is the gate's own comment (``author == "release-gate"`` and a
``signoff:`` body), which *is* the gated-repo test: no other writer owns that
author. An ungated card therefore has no such comment and still completes.

This is the enforcement half of the rule. The gate-side recovery for cards
already closed this way is a separate change (t_18e0e94f); ``scripts/release_gate``
is not touched here.
"""
import json
import time

import pytest

SHA = "12d416d0f70ebe09bc176ab8d5a319ac652b3021"
GOOD_SUMMARY = "handoff: the fence refuses a signed-off card and the gate still releases it"


def _marker(kind: str, **payload) -> str:
    body = {"action": kind, "by": "reviewer", "key": "deadbeef",
            "at": int(time.time())}
    body.update(payload)
    return f"{kind}: " + json.dumps(body)


SIGNOFF = _marker("signoff", verdict="approved", sha=SHA, branch="dev/t_card-work")
RELEASE = _marker("release", by="U0ANY8LJSPR", status="pushed",
                  reviewed_sha=SHA, new_sha=SHA)


@pytest.fixture
def board(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB and no worker identity."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    from pathlib import Path as _Path
    monkeypatch.setattr(_Path, "home", lambda: tmp_path)

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kbc.connect()
    try:
        yield conn
    finally:
        conn.close()


def _claimed_card(conn, *, assignee="dev"):
    """A ``running`` card owned by a live run, so a refusal is visible on the run."""
    from hermes_cli import kanban_db as kb

    tid = kb.create_task(conn, title="card the gate signed off", assignee=assignee)
    claimed = kb.claim_task(conn, tid)
    assert claimed is not None
    return tid, claimed.current_run_id


def _gate_says(conn, tid, body=SIGNOFF, author="release-gate"):
    from hermes_cli import kanban_db as kb

    kb.add_comment(conn, tid, author, body)


def _events(conn, tid):
    from hermes_cli import kanban_db as kb

    return [e.kind for e in kb.list_events(conn, tid)]


def _status(conn, tid):
    from hermes_cli import kanban_db as kb

    return kb.get_task(conn, tid).status


def _assert_refused_untouched(conn, tid, run_id):
    """Refusal means the card and its run are untouched: only the audit event moved."""
    from hermes_cli import kanban_db as kb

    assert _status(conn, tid) == "running"
    task = kb.get_task(conn, tid)
    assert task.current_run_id == run_id
    run = kb.get_run(conn, run_id)
    assert run.ended_at is None
    assert run.outcome is None
    assert run.summary is None
    events = _events(conn, tid)
    assert "completed" not in events
    assert "completion_blocked_signed_off" in events


# 1. signoff present, no release -> refuse, auditable event, nothing mutated.
def test_signoff_without_release_is_refused(board):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    with pytest.raises(kb.SignedOffCardError) as excinfo:
        kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    msg = str(excinfo.value)
    # The refusal text is what the desk reads: name the column and the exception.
    assert "must stay in `review`" in msg
    assert "signoff:" in msg
    assert SHA[:12] in msg
    assert "ungated" not in msg.split("`review`")[0]  # the gate rule comes first
    assert "no release gate" in msg
    _assert_refused_untouched(board, tid, run_id)


def test_refusal_records_the_verdict_on_the_audit_event(board):
    """The event carries who approved and which sha, so the block is diagnosable."""
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    with pytest.raises(kb.SignedOffCardError):
        kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    blocked = [e for e in kb.list_events(board, tid)
               if e.kind == "completion_blocked_signed_off"]
    assert len(blocked) == 1
    payload = blocked[0].payload or {}
    assert payload.get("by") == "reviewer"
    assert payload.get("sha") == SHA


# 2. retry after the refusal -> still refused, still nothing mutated.
def test_retry_after_refusal_is_still_refused(board):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    for _attempt in range(2):
        with pytest.raises(kb.SignedOffCardError):
            kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    _assert_refused_untouched(board, tid, run_id)


# 3. signoff + the gate's own release marker -> the gate's closing close must pass.
def test_signoff_then_release_completes(board):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    _gate_says(board, tid, body=RELEASE)
    assert kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    assert _status(board, tid) == "done"
    assert kb.get_run(board, run_id).outcome == "completed"
    assert "completion_blocked_signed_off" not in _events(board, tid)


# 4. no signoff at all (ungated repo) -> completion unaffected.
def test_ungated_card_still_completes(board):
    """``hermes-agent`` and ``agent-dashboard`` land through ``push-approved``.

    That path needs ``done``, so an ungated card must never be fenced — this is
    the exception that keeps the fence from breaking every other repo.
    """
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    assert kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    assert _status(board, tid) == "done"
    assert "completion_blocked_signed_off" not in _events(board, tid)


def test_release_marker_alone_does_not_need_a_signoff(board):
    """A card the gate released without a local signoff is not blocked either."""
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid, body=RELEASE)
    assert kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    assert _status(board, tid) == "done"


# 5. a signoff typed by anyone else is not the gate's verdict.
def test_forged_signoff_author_does_not_fence_the_card(board):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid, author="reviewer")
    assert kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    assert _status(board, tid) == "done"
    assert "completion_blocked_signed_off" not in _events(board, tid)


# 6. operator override: force=True closes the card (abandonment path).
def test_force_closes_a_signed_off_card(board):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    assert kb.complete_task(
        board, tid, summary="operator override: abandoning a signed-off card",
        expected_run_id=run_id, force=True)
    assert _status(board, tid) == "done"
    assert "completion_blocked_signed_off" not in _events(board, tid)


def test_force_on_an_already_blocked_card_still_closes_it(board):
    """A refused card stays closable by the operator — the fence is not a trap."""
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    with pytest.raises(kb.SignedOffCardError):
        kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    assert kb.complete_task(
        board, tid, summary="operator override after the fence refused the desk",
        expected_run_id=run_id, force=True)
    assert _status(board, tid) == "done"


# The tool surface a dispatcher worker actually calls must carry the refusal.
def test_tool_surface_returns_the_refusal_text(board, monkeypatch):
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    out = json.loads(kt._handle_complete({"task_id": tid, "summary": GOOD_SUMMARY}))
    assert out.get("error"), out
    assert out["error"].startswith("kanban_complete refused:")
    assert "must stay in `review`" in out["error"]
    assert "kanban_request_review" in out["error"]
    _assert_refused_untouched(board, tid, run_id)

    # The same card still completes the right way once the gate releases it.
    _gate_says(board, tid, body=RELEASE)
    ok = json.loads(kt._handle_complete({"task_id": tid, "summary": GOOD_SUMMARY}))
    assert "error" not in ok, ok
    assert _status(board, tid) == "done"


def test_tool_surface_leaves_an_ungated_card_alone(board, monkeypatch):
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    tid, run_id = _claimed_card(board)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    out = json.loads(kt._handle_complete({"task_id": tid, "summary": GOOD_SUMMARY}))
    assert "error" not in out, out
    assert _status(board, tid) == "done"


def test_cli_prints_the_reason_instead_of_a_traceback(board, monkeypatch, capsys):
    """``hermes kanban complete <signed-off card>`` names the owner of the transition."""
    from argparse import Namespace

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban as cli

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    rc = cli._cmd_complete(Namespace(
        task_ids=[tid], summary=GOOD_SUMMARY, result=None, metadata=None,
        force=False, board=None))
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert rc != 0
    assert f"cannot complete {tid}" in text
    assert "must stay in `review`" in text
    assert "Traceback" not in captured.err
    _assert_refused_untouched(board, tid, run_id)


def test_cli_force_flag_still_closes_the_card(board, monkeypatch):
    from argparse import Namespace

    from hermes_cli import kanban as cli

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    rc = cli._cmd_complete(Namespace(
        task_ids=[tid], summary="operator override: abandoning the card",
        result=None, metadata=None, force=True, board=None))
    assert rc == 0
    assert _status(board, tid) == "done"


def test_marker_detection_tolerates_leading_whitespace(board):
    """The gate writes ``signoff: {...}``; leading whitespace is still the marker."""
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid, body="\n  " + SIGNOFF)
    with pytest.raises(kb.SignedOffCardError):
        kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    _assert_refused_untouched(board, tid, run_id)
