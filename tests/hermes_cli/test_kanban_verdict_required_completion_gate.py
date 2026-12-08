"""A gated card must not reach ``done`` without a recorded verdict.

The other half of ``signed_off_completion_gate``. That fence refuses to complete a card
that already carries the gate's ``signoff:`` verdict — the "sign off, then complete"
order. Every strand on 2026-12-08 happened the other way round: the card was completed
with *nothing* on it (t_33763a94, t_18e0e94f, t_bf2e02f9 and two more), so the gate had no
verdict to release, `main` stayed put, and the board read ``done``.

``verdict_required_completion_gate`` therefore *requires* a verdict on a gated card. The
gated test is local: the gate itself has commented on the card (``release-gate`` is a
monopoly author — all five stranded cards carried its notice), or the card declares a repo
that a configured ``release-gate.yaml`` serves, or its worktree lives in that repo.

The ungated path must stay untouched: ``hermes-agent`` and ``agent-dashboard`` land through
``push-approved``, which needs ``done``.
"""
import json
import time

import pytest

SHA = "12d416d0f70ebe09bc176ab8d5a319ac652b3021"
GOOD_SUMMARY = "handoff: the required-verdict fence refuses a gated card with nothing on it"


def _marker(kind: str, **payload) -> str:
    body = {"action": kind, "by": "reviewer", "key": "deadbeef", "at": int(time.time())}
    body.update(payload)
    return f"{kind}: " + json.dumps(body)


SIGNOFF = _marker("signoff", verdict="approved", sha=SHA, branch="dev/t_card-work")
RELEASE = _marker("release", by="U0ANY8LJSPR", status="pushed",
                  reviewed_sha=SHA, new_sha=SHA)
NOTICE = ("release-gate: waiting on Andrew (card is in `review`) — To unblock: Andrew "
          "replies `approve`, `review` or `no` in the thread")
REFUSAL = "release-gate refused: branch dev/t_card-work does not exist on origin"

POLICY = """\
# Release gate — agh3/agh3-ai-os
repo: agh3/agh3-ai-os
git_push_url: https://forgejo.agh.agh3.com/agh3/agh3-ai-os.git
approver:
  authors:
    - andrew
"""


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


@pytest.fixture
def no_gates(monkeypatch):
    """No configured gate policy: only the gate's own comment can mark a card."""
    from hermes_cli import kanban_db as kb
    monkeypatch.setattr(kb, "_kanban_config", dict)


def _policy_dir(tmp_path) -> str:
    path = tmp_path / "agh3-ai-os" / "release-gate.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(POLICY, encoding="utf-8")
    return str(path)


@pytest.fixture
def one_gate(tmp_path, monkeypatch):
    """One configured release gate, read from a real policy file."""
    from hermes_cli import kanban_db as kb
    policy = _policy_dir(tmp_path)
    monkeypatch.setattr(
        kb, "_kanban_config", lambda: {"release_gate_policies": [policy]},
    )
    return policy


def _claimed_card(conn, *, assignee="dev"):
    from hermes_cli import kanban_db as kb

    tid = kb.create_task(conn, title="card on a gated repo", assignee=assignee)
    claimed = kb.claim_task(conn, tid)
    assert claimed is not None
    return tid, claimed.current_run_id


def _gate_says(conn, tid, body=NOTICE, author="release-gate"):
    from hermes_cli import kanban_db as kb

    kb.add_comment(conn, tid, author, body)


def _events(conn, tid):
    from hermes_cli import kanban_db as kb

    return [e.kind for e in kb.list_events(conn, tid)]


def _status(conn, tid):
    from hermes_cli import kanban_db as kb

    return kb.get_task(conn, tid).status


def _assert_refused_untouched(conn, tid, run_id):
    """A refusal mutates nothing but the audit trail."""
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
    assert "completion_blocked_no_verdict" in events


def _prior_review_run(conn, tid, repo):
    """The review handoff run a reviewer's completion follows: it declares the repo."""
    now = int(time.time())
    conn.execute(
        "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, outcome, "
        "summary, metadata) VALUES (?, ?, 'done', ?, ?, 'review_requested', ?, ?)",
        (tid, "dev", now - 60, now - 30, "ready for review",
         json.dumps({"repo": repo, "branch": "dev/t_card-work", "commit": SHA})),
    )
    conn.commit()


# 1. The bug itself: gated card, no verdict at all -> refused.
def test_gated_card_without_verdict_is_refused(board, no_gates):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)  # the gate's notice is what marks the card as gated
    with pytest.raises(kb.MissingVerdictError) as excinfo:
        kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    msg = str(excinfo.value)
    # The refusal has to teach the path: name the missing thing and the exact command.
    assert "no recorded verdict" in msg
    assert f"release.py {tid} signoff --by reviewer --sha" in msg
    assert "strands the work" in msg
    assert "no release gate is never fenced" in msg
    _assert_refused_untouched(board, tid, run_id)


def test_refusal_records_why_the_card_is_gated(board, no_gates):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    with pytest.raises(kb.MissingVerdictError):
        kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    blocked = [e for e in kb.list_events(board, tid)
               if e.kind == "completion_blocked_no_verdict"]
    assert len(blocked) == 1
    assert (blocked[0].payload or {}).get("source") == "gate-comment"


# 2. Retry is still refused and still mutates nothing.
def test_retry_after_refusal_is_still_refused(board, no_gates):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    for _attempt in range(2):
        with pytest.raises(kb.MissingVerdictError):
            kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    _assert_refused_untouched(board, tid, run_id)


# 3. The verdict exists -> the card completes, but only once the gate released it.
def test_verdict_plus_release_completes_the_card(board, no_gates):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    _gate_says(board, tid, body=SIGNOFF)
    # A signoff alone is the *other* fence's case: stay in `review` for the gate.
    with pytest.raises(kb.SignedOffCardError):
        kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    _gate_says(board, tid, body=RELEASE)
    assert kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    assert _status(board, tid) == "done"
    assert "completion_blocked_no_verdict" not in _events(board, tid)


# 4. The gate refused the release -> the card may close, nothing landed.
def test_gate_refusal_marker_allows_completion(board, no_gates):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    _gate_says(board, tid, body=REFUSAL)
    assert kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    assert _status(board, tid) == "done"


# 5. Andrew's written word on the card is the operator override.
def test_andrew_word_on_the_card_overrides(board, no_gates):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    kb.add_comment(board, tid, "andrew", "approve — he asked for it to close")
    assert kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    assert _status(board, tid) == "done"


# 6. An agent comment never overrides — a desk must not licence itself.
def test_agent_comment_is_not_an_override(board, no_gates):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    kb.add_comment(board, tid, "dev", "approve")
    with pytest.raises(kb.MissingVerdictError):
        kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    _assert_refused_untouched(board, tid, run_id)


# 7. force=True stays the operator abandonment override.
def test_force_closes_a_gated_card_without_a_verdict(board, no_gates):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    assert kb.complete_task(
        board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id, force=True)
    assert _status(board, tid) == "done"


# 8. Ungated repos are untouched: no gate comment, no policy -> plain completion.
def test_ungated_card_still_completes(board, no_gates):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    assert kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    assert _status(board, tid) == "done"
    assert "completion_blocked_no_verdict" not in _events(board, tid)


def test_configured_gate_does_not_fence_a_card_that_names_no_repo(board, one_gate):
    """The policy pointer alone must not fence cards on ungated repos."""
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    assert kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    assert _status(board, tid) == "done"


# 9. A card that declares the gated repo is fenced before the gate ever comments.
def test_declared_repo_is_enough_to_gate_the_card(board, one_gate):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _prior_review_run(board, tid, "agh3/agh3-ai-os")
    with pytest.raises(kb.MissingVerdictError) as excinfo:
        kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    msg = str(excinfo.value)
    assert "agh3/agh3-ai-os" in msg
    assert f"release.py {tid} signoff --by reviewer --sha" in msg
    _assert_refused_untouched(board, tid, run_id)


def test_declared_repo_may_be_a_bare_name_or_a_url(board, one_gate):
    from hermes_cli import kanban_db as kb

    for declared in ("agh3-ai-os", "https://forgejo.agh.agh3.com/agh3/agh3-ai-os.git"):
        tid, run_id = _claimed_card(board)
        _prior_review_run(board, tid, declared)
        with pytest.raises(kb.MissingVerdictError):
            kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)


def test_worktree_inside_the_gated_checkout_is_fenced(board, one_gate, tmp_path):
    from hermes_cli import kanban_db as kb

    worktree = tmp_path / "agh3-ai-os" / ".worktrees" / "t_x"
    worktree.mkdir(parents=True)
    tid = kb.create_task(
        conn=board, title="worktree card", assignee="dev",
        workspace_kind="dir", workspace_path=str(worktree),
    )
    claimed = kb.claim_task(board, tid)
    with pytest.raises(kb.MissingVerdictError):
        kb.complete_task(
            board, tid, summary=GOOD_SUMMARY, expected_run_id=claimed.current_run_id)


def test_another_author_saying_signoff_does_not_gate_the_card(board, no_gates):
    """A forged verdict cannot manufacture gating either — only the gate's author counts."""
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    kb.add_comment(board, tid, "reviewer", SIGNOFF)
    assert kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    assert _status(board, tid) == "done"


# 10. The policy pointer is parsed from the gate's own file, never copied into config.
def test_policy_file_supplies_the_gated_repo(tmp_path, monkeypatch, no_gates):
    from hermes_cli import kanban_db as kb

    policy = _policy_dir(tmp_path)
    monkeypatch.setattr(
        kb, "_kanban_config", lambda: {"release_gate_policies": [policy]})
    policies = kb.release_gate_policies()
    assert policies == [{
        "repo": "agh3/agh3-ai-os",
        "root": str(tmp_path / "agh3-ai-os"),
        "policy": policy,
    }]


def test_unreadable_policy_pointer_is_skipped(tmp_path, monkeypatch, no_gates):
    """A broken pointer must not fence the board — the ungated path stays untouched."""
    from hermes_cli import kanban_db as kb

    missing = str(tmp_path / "nope" / "release-gate.yaml")
    monkeypatch.setattr(
        kb, "_kanban_config", lambda: {"release_gate_policies": [missing]})
    assert kb.release_gate_policies() == []


# A worker's own home must see the gate the operator registered once (the desk is where
# completions happen; load_config reads only the current home).
def _home(root):
    home = root / "hermes-home" / "profiles" / "dev"
    home.mkdir(parents=True)
    (root / "hermes-home" / "config.yaml").write_text(
        f"kanban:\n  release_gate_policies:\n    - {_policy_dir(root)}\n",
        encoding="utf-8",
    )
    return home


def test_profile_home_inherits_the_operator_gate_registry(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb

    home = _home(tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert [policy["repo"] for policy in kb.release_gate_policies()] == ["agh3/agh3-ai-os"]


def test_profile_may_opt_out_of_the_inherited_registry(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb

    home = _home(tmp_path)
    (home / "config.yaml").write_text(
        "kanban:\n  release_gate_policies: []\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert kb.release_gate_policies() == []


def test_profile_may_register_its_own_gate(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb

    home = _home(tmp_path)
    other = tmp_path / "other-repo" / "release-gate.yaml"
    other.parent.mkdir(parents=True)
    other.write_text("repo: agh3/other\n", encoding="utf-8")
    (home / "config.yaml").write_text(
        f"kanban:\n  release_gate_policies:\n    - {other}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    assert [policy["repo"] for policy in kb.release_gate_policies()] == ["agh3/other"]


# 11. The tool surface shows the refusal text, not a traceback.
def test_tool_surface_reports_the_refusal(board, no_gates):
    from hermes_cli import kanban_db as kb

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    with pytest.raises(kb.MissingVerdictError) as excinfo:
        kb.complete_task(board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id)
    assert "signoff" in str(excinfo.value)
    assert _status(board, tid) == "running"


# 12. The config default keeps the ungated estate ungated.
def test_default_config_gates_no_repo():
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    kanban = DEFAULT_CONFIG["kanban"]
    assert kanban["release_gate_policies"] == []
    assert [name.lower() for name in kanban["release_gate_approvers"]] == [
        "andrew", "u0any8ljspr"]


# 13. The tool surface a dispatcher worker actually calls must carry the refusal.
def test_tool_surface_returns_the_refusal_text(board, no_gates, monkeypatch):
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    tid, run_id = _claimed_card(board)
    _gate_says(board, tid)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    out = json.loads(kt._handle_complete({"task_id": tid, "summary": GOOD_SUMMARY}))
    assert out.get("error"), out
    assert out["error"].startswith("kanban_complete refused:")
    assert "no recorded verdict" in out["error"]
    assert f"release.py {tid} signoff --by reviewer --sha" in out["error"]
    assert "still open" in out["error"]
    _assert_refused_untouched(board, tid, run_id)

    # The same card completes the right way once the gate has released it.
    _gate_says(board, tid, body=SIGNOFF)
    _gate_says(board, tid, body=RELEASE)
    ok = json.loads(kt._handle_complete({"task_id": tid, "summary": GOOD_SUMMARY}))
    assert "error" not in ok, ok
    assert _status(board, tid) == "done"


def test_tool_surface_leaves_an_ungated_card_alone(board, no_gates, monkeypatch):
    from tools import kanban_tools as kt

    tid, run_id = _claimed_card(board)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    out = json.loads(kt._handle_complete({"task_id": tid, "summary": GOOD_SUMMARY}))
    assert "error" not in out, out
    assert _status(board, tid) == "done"


def test_cli_prints_the_reason_instead_of_a_traceback(board, no_gates, monkeypatch, capsys):
    """``hermes kanban complete <gated card>`` teaches the signoff command."""
    from argparse import Namespace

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
    assert f"release.py {tid} signoff --by reviewer --sha" in text
    assert "Traceback" not in captured.err
    _assert_refused_untouched(board, tid, run_id)


def test_cli_force_flag_still_closes_the_card(board, no_gates, monkeypatch):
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
