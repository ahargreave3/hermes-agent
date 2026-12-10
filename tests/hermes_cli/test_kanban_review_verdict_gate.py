"""A review-lane completion must BE a verdict, not a stub close (t_f0d3d05e).

Two reviewer runs closed cards with ``summary="x"`` / ``"placeholder"`` and no
verdict metadata two runs after the reviewer skill forbade it. Prose in a skill
cannot refuse a tool call, so ``complete_task`` and ``tools.kanban_tools``
enforce the shape: a >=40-char summary plus agreeing ``verdict``/``approved``,
and ``commit``/``branch`` when the card carries a diff. Refusals mutate nothing.

Shape is not existence: 40 hex characters passed the fence while naming nothing
in the repo (t_93841495 stamped the base sha with a fabricated tail and the card
went to ``done``), so a stamped ``commit`` is now also resolved in the card's own
checkout and ``branch`` must contain it.
"""
import json
import subprocess

import pytest

HEX40 = "0123456789abcdef0123456789abcdef01234567"
GOOD_SUMMARY = "reviewed the diff and reran the gates: 25 passed, sha matches the claimed commit"


@pytest.fixture
def board(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB and no worker identity.

    ``commit_readable_handoff_gate`` is stubbed here on purpose: this file tests
    the *verdict shape* fence and its fixtures stamp synthetic 40-hex shas that
    are deliberately not commits anywhere. Whether a named commit is obtainable
    at all is a separate fence, covered end-to-end against real repositories in
    ``test_kanban_commit_readable_gate.py``.
    """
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
    monkeypatch.setattr(kb, "commit_readable_handoff_gate", lambda *a, **k: None)
    conn = kbc.connect()
    try:
        yield conn
    finally:
        conn.close()


def _git(root, *args):
    """Run git in ``root`` with an identity, so no user config is needed."""
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """A real checkout: the base commit on ``main``, the work on ``dev/t_work``.

    The verdict gate resolves the stamped sha against this, so a test can tell a
    real commit from 40 hex characters that merely look like one.
    """
    root = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True,
                   capture_output=True, text=True)
    (root / "README.md").write_text("base\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "base")
    base = _git(root, "rev-parse", "HEAD")
    _git(root, "checkout", "-q", "-b", "dev/t_work")
    (root / "work.py").write_text("work\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-qm", "work")
    work = _git(root, "rev-parse", "HEAD")
    return {"path": root, "base": base, "work": work}


def _open_review_run(conn, *, impl_metadata=None, branch_name=None, workspace_path=None):
    """An implementation run handed to ``reviewer`` and claimed by it."""
    from hermes_cli import kanban_db as kb

    kwargs = {}
    if branch_name or workspace_path:
        kwargs["workspace_kind"] = "worktree"
    if branch_name:
        kwargs["branch_name"] = branch_name
    if workspace_path:
        kwargs["workspace_path"] = str(workspace_path)
    tid = kb.create_task(conn, title="card under review", assignee="dev", **kwargs)
    impl = kb.claim_task(conn, tid)
    assert impl is not None
    assert kb.request_review(
        conn, tid, summary="implemented the thing; 12 tests pass", reviewer="reviewer",
        metadata=impl_metadata, expected_run_id=impl.current_run_id)
    assert kb.claim_review_task(conn, tid) is not None
    return tid, kb._current_run_id(conn, tid)


def _assert_untouched(conn, tid, run_id):
    """Refusal means nothing mutated: card running, run still open, no verdict."""
    from hermes_cli import kanban_db as kb

    task = kb.get_task(conn, tid)
    assert task.status == "running"
    assert task.current_run_id == run_id
    run = kb.get_run(conn, run_id)
    assert run.ended_at is None
    assert run.outcome is None
    assert run.summary is None
    events = [e.kind for e in kb.list_events(conn, tid)]
    assert "completed" not in events
    assert "completion_blocked_stub_verdict" in events


def _refusal(conn, tid, run_id, **kwargs):
    from hermes_cli import kanban_db as kb

    with pytest.raises(kb.ReviewVerdictError) as excinfo:
        kb.complete_task(conn, tid, expected_run_id=run_id, **kwargs)
    return str(excinfo.value)


def test_stub_summary_on_reviewer_run_is_refused(board):
    """The exact incident: summary='x', no metadata on a reviewer run."""
    tid, run_id = _open_review_run(board)
    msg = _refusal(board, tid, run_id, summary="x")
    assert "this is a reviewer verdict" in msg
    assert "summary is 1 char (<40)" in msg
    assert "metadata is missing verdict, approved" in msg
    assert "Nothing changed" in msg
    _assert_untouched(board, tid, run_id)


def test_missing_approved_is_refused(board):
    tid, run_id = _open_review_run(board)
    msg = _refusal(board, tid, run_id, summary=GOOD_SUMMARY,
                   metadata={"verdict": "approved"})
    assert "metadata is missing approved" in msg
    assert "`approved` as the boolean true/false" in msg
    _assert_untouched(board, tid, run_id)


def test_refusal_names_the_boolean_not_the_prose_word(board):
    """The incident shape: `verdict: approved` and the word only in the summary.

    The refusal must say the boolean is required, because the reviewer's next
    action is read off this text — three runs on 2026-12-08/09 sent the word and
    no boolean.
    """
    tid, run_id = _open_review_run(board)
    msg = _refusal(board, tid, run_id, summary=GOOD_SUMMARY,
                   metadata={"verdict": "approved"})
    assert "not the word in your prose" in msg
    assert "`commit` plus the reviewed `branch`" in msg
    _assert_untouched(board, tid, run_id)


def test_approved_disagreeing_with_verdict_is_refused(board):
    tid, run_id = _open_review_run(board)
    msg = _refusal(board, tid, run_id, summary=GOOD_SUMMARY,
                   metadata={"verdict": "approved", "approved": False})
    assert "disagrees with verdict" in msg
    _assert_untouched(board, tid, run_id)


def test_approved_must_be_a_real_bool(board):
    tid, run_id = _open_review_run(board)
    msg = _refusal(board, tid, run_id, summary=GOOD_SUMMARY,
                   metadata={"verdict": "approved", "approved": "true"})
    assert "is not a bool" in msg
    _assert_untouched(board, tid, run_id)


def test_diff_card_without_commit_is_refused(board):
    """The implementer recorded changed_files, so the verdict must name a sha."""
    tid, run_id = _open_review_run(
        board, impl_metadata={"changed_files": ["hermes_cli/kanban_db.py"], "commit": HEX40})
    msg = _refusal(board, tid, run_id, summary=GOOD_SUMMARY,
                   metadata={"verdict": "approved", "approved": True})
    assert "metadata is missing commit, branch" in msg
    _assert_untouched(board, tid, run_id)


def test_diff_card_with_non_sha_commit_is_refused(board):
    tid, run_id = _open_review_run(
        board, impl_metadata={"changed_files": ["hermes_cli/kanban_db.py"]})
    msg = _refusal(board, tid, run_id, summary=GOOD_SUMMARY,
                   metadata={"verdict": "approved", "approved": True,
                             "commit": "deadbeef", "branch": "dev/x"})
    assert "is not a 40-char lowercase sha" in msg
    _assert_untouched(board, tid, run_id)


def test_branch_name_alone_marks_the_card_as_a_diff_card(board):
    tid, run_id = _open_review_run(board, branch_name="dev/t_card-work")
    msg = _refusal(board, tid, run_id, summary=GOOD_SUMMARY,
                   metadata={"verdict": "approved", "approved": True})
    assert "metadata is missing commit, branch" in msg
    _assert_untouched(board, tid, run_id)


def _code_card(board, repo):
    """A review-lane code card whose workspace is the real checkout."""
    return _open_review_run(
        board,
        impl_metadata={"changed_files": ["hermes_cli/kanban_db.py"], "commit": repo["work"]},
        branch_name="dev/t_work",
        workspace_path=repo["path"],
    )


def test_fabricated_sha_is_refused_and_named(board, repo):
    """t_93841495: 40 hex characters that are not a commit in the checkout.

    The shape check accepted the base sha with a fabricated tail, the card went
    to ``done``, and ``push-approved`` refused the sha afterwards. The gate must
    refuse it up front, naming the sha it could not resolve.
    """
    fake = repo["base"][:20] + "ff" * 10
    assert len(fake) == 40 and fake != repo["base"]
    tid, run_id = _code_card(board, repo)
    msg = _refusal(
        board, tid, run_id, summary=GOOD_SUMMARY,
        metadata={"verdict": "approved", "approved": True, "commit": fake, "branch": "dev/t_work"})
    assert fake in msg
    assert "is not a commit in" in msg
    _assert_untouched(board, tid, run_id)


def test_base_sha_with_a_fabricated_tail_is_refused(board, repo):
    """The exact incident value: the base commit's first 7 chars, invented tail."""
    fake = repo["base"][:7] + "ce65e49a8f3c4d8a6e1a3b2c4d5e6f7a8b9c0"
    fake = fake[:40]
    assert fake != repo["base"] and len(fake) == 40
    tid, run_id = _code_card(board, repo)
    msg = _refusal(
        board, tid, run_id, summary=GOOD_SUMMARY,
        metadata={"verdict": "approved", "approved": True, "commit": fake, "branch": "dev/t_work"})
    assert fake in msg
    assert "is not a commit in" in msg
    _assert_untouched(board, tid, run_id)


def test_branch_that_does_not_contain_the_commit_is_refused(board, repo):
    """``branch: main`` with the work on ``dev/t_work`` — the incident's second half."""
    tid, run_id = _code_card(board, repo)
    msg = _refusal(
        board, tid, run_id, summary=GOOD_SUMMARY,
        metadata={"verdict": "approved", "approved": True,
                  "commit": repo["work"], "branch": "main"})
    assert "does not contain commit" in msg
    assert repo["work"] in msg
    assert "'main'" in msg
    _assert_untouched(board, tid, run_id)


def test_absent_branch_is_refused(board, repo):
    tid, run_id = _code_card(board, repo)
    msg = _refusal(
        board, tid, run_id, summary=GOOD_SUMMARY,
        metadata={"verdict": "approved", "approved": True,
                  "commit": repo["work"], "branch": "dev/never-existed"})
    assert "does not exist in" in msg
    assert "dev/never-existed" in msg
    _assert_untouched(board, tid, run_id)


def test_real_sha_on_a_real_branch_completes(board, repo):
    from hermes_cli import kanban_db as kb

    tid, run_id = _code_card(board, repo)
    assert kb.complete_task(
        board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id,
        metadata={"verdict": "approved", "approved": True,
                  "commit": repo["work"], "branch": "dev/t_work"})
    assert kb.get_task(board, tid).status == "done"


def test_tool_surface_refuses_a_sha_that_is_not_in_the_checkout(board, repo, monkeypatch):
    """The call a reviewer makes: ``kanban_complete`` with a made-up sha.

    Done criterion for this card — the refusal names the sha and the card plus
    its run are exactly where they were.
    """
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    fake = repo["base"][:7] + "0123456789abcdef0123456789abcdef012345"[:33]
    assert len(fake) == 40 and fake != repo["base"]
    tid, run_id = _code_card(board, repo)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    out = json.loads(kt._handle_complete({
        "task_id": tid, "summary": GOOD_SUMMARY,
        "metadata": {"verdict": "approved", "approved": True,
                     "commit": fake, "branch": "dev/t_work"}}))
    assert out.get("error"), out
    assert out["error"].startswith("kanban_complete refused: this is a reviewer verdict")
    assert fake in out["error"]
    assert "is not a commit in" in out["error"]
    _assert_untouched(board, tid, run_id)


def test_commit_is_resolved_even_when_the_card_carried_no_diff(board, repo):
    """Rule 4 cuts one way only: no ``commit`` at all stays shape-only, but a
    stamped ``commit`` is still resolved on a card with no diff behind it."""
    fake = repo["base"][:20] + "aa" * 10
    tid, run_id = _open_review_run(board, workspace_path=repo["path"])
    msg = _refusal(
        board, tid, run_id, summary=GOOD_SUMMARY,
        metadata={"verdict": "approved", "approved": True, "commit": fake, "branch": "main"})
    assert fake in msg
    assert "is not a commit in" in msg
    _assert_untouched(board, tid, run_id)


def test_side_effect_card_without_a_commit_is_not_fenced(board):
    """A card with no code behind it needs no sha, and no checkout is consulted."""
    from hermes_cli import kanban_db as kb

    tid, run_id = _open_review_run(board)
    assert kb.complete_task(
        board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id,
        metadata={"verdict": "approved", "approved": True})
    assert kb.get_task(board, tid).status == "done"


def test_result_and_metadata_summary_cannot_satisfy_the_length_rule(board):
    """The loophole: a long ``result`` or ``metadata['summary']`` is not the verdict."""
    tid, run_id = _open_review_run(board)
    msg = _refusal(
        board, tid, run_id, summary="x", result=GOOD_SUMMARY,
        metadata={"summary": GOOD_SUMMARY, "verdict": "approved", "approved": True})
    assert "summary is 1 char (<40)" in msg
    _assert_untouched(board, tid, run_id)


def test_full_valid_verdict_completes(board):
    from hermes_cli import kanban_db as kb

    tid, run_id = _open_review_run(
        board, impl_metadata={"changed_files": ["hermes_cli/kanban_db.py"]})
    assert kb.complete_task(
        board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id,
        metadata={"verdict": "approved", "approved": True, "commit": HEX40,
                  "branch": "dev/t_card-work"})
    task = kb.get_task(board, tid)
    assert task.status == "done"
    run = kb.get_run(board, run_id)
    assert run.outcome == "completed"
    assert run.metadata["verdict"] == "approved"
    assert run.metadata["commit"] == HEX40


def test_changes_requested_verdict_completes(board):
    from hermes_cli import kanban_db as kb

    tid, run_id = _open_review_run(board, impl_metadata={"changed_files": ["a.py"]})
    assert kb.complete_task(
        board, tid, summary="two blocking findings: raw SQL concat in search, missing CSRF",
        expected_run_id=run_id,
        metadata={"verdict": "changes_requested", "approved": False,
                  "commit": HEX40, "branch": "dev/t_card-work"})


def test_dev_profile_completion_needs_no_verdict_metadata(board):
    """26 implementer completions on the board have no ``approved`` key by design."""
    from hermes_cli import kanban_db as kb

    tid = kb.create_task(board, title="implementer handoff", assignee="dev")
    claimed = kb.claim_task(board, tid)
    assert kb.complete_task(
        board, tid, summary="shipped the rate limiter; 14 tests pass",
        expected_run_id=claimed.current_run_id,
        metadata={"changed_files": ["rate_limiter.py"], "tests_run": 14})
    assert kb.get_task(board, tid).status == "done"


def test_human_manual_approval_of_a_review_card_still_completes(board):
    """A card merely sitting in ``review`` with no live claim is not a review run."""
    from hermes_cli import kanban_db as kb

    tid = kb.create_task(board, title="human approval path", assignee="reviewer")
    impl_run = kb.claim_task(board, tid)
    assert kb.request_review(board, tid, summary="handoff done", reviewer="reviewer",
                             expected_run_id=impl_run.current_run_id)
    assert kb.get_task(board, tid).status == "review"
    assert kb.complete_task(board, tid)  # documented manual-approval path
    assert kb.get_task(board, tid).status == "done"


def test_tool_surface_refuses_stub_verdict_before_mutating(board, monkeypatch):
    """The call a dispatcher worker actually makes returns the refusal text."""
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    tid, run_id = _open_review_run(board)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    out = json.loads(kt._handle_complete({"task_id": tid, "summary": "placeholder"}))
    assert out.get("error")
    assert out["error"].startswith("kanban_complete refused: this is a reviewer verdict")
    assert "summary is 11 chars (<40)" in out["error"]
    assert "Nothing changed" in out["error"]
    _assert_untouched(board, tid, run_id)

    # Same card, same run: a real verdict completes.
    ok = json.loads(kt._handle_complete({
        "task_id": tid, "summary": GOOD_SUMMARY,
        "metadata": {"verdict": "approved", "approved": True}}))
    assert "error" not in ok, ok
    assert kb.get_task(board, tid).status == "done"


def test_empty_metadata_is_still_refused_so_a_dropped_dict_is_distinguishable(board, monkeypatch):
    """A genuinely empty metadata dict must still be refused after t_15737623.

    The fix passes a non-empty dict through untouched; it must not make ``{}``
    look like a verdict, because the refusal text is what tells a worker whether
    its payload was dropped (the t_15737623 symptom) or it simply sent nothing.
    """
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    tid, run_id = _open_review_run(board, branch_name="dev/example-branch")
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    out = json.loads(kt._handle_complete(
        {"task_id": tid, "summary": GOOD_SUMMARY, "metadata": {}}))
    assert out.get("error"), out
    assert "metadata is missing verdict, approved, commit, branch" in out["error"]
    task = kb.get_task(board, tid)
    assert task is not None and task.status == "running"
    _assert_untouched(board, tid, run_id)


def test_tool_surface_verdict_metadata_lands_on_the_run_row(board, monkeypatch):
    """The dict the reviewer sends is what the gate reads and what the run records.

    t_15737623: the served schema collapsed ``metadata`` to ``{}`` before the
    handler, so every reviewer close was refused as a stub. Given the payload the
    handler must (a) pass the gate and (b) record every key on the closing run.
    """
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    tid, run_id = _open_review_run(board, branch_name="dev/example-branch")
    assert run_id is not None
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    verdict = {"verdict": "approved", "approved": True, "commit": HEX40,
               "branch": "dev/example-branch", "reviewer_checks": ["18 passed"]}
    out = json.loads(kt._handle_complete(
        {"task_id": tid, "summary": GOOD_SUMMARY, "metadata": verdict}))
    assert "error" not in out, out
    closing_run = kb.get_run(board, run_id)
    assert closing_run is not None
    run_meta = closing_run.metadata or {}
    for key, value in verdict.items():
        assert run_meta[key] == value, (key, run_meta)
    task = kb.get_task(board, tid)
    assert task is not None
    assert task.status == "done"


def test_tool_surface_leaves_implementer_completions_alone(board, monkeypatch):
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    tid = kb.create_task(board, title="implementer card", assignee="dev")
    claimed = kb.claim_task(board, tid)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    out = json.loads(kt._handle_complete(
        {"task_id": tid, "summary": "shipped it", "metadata": {"tests_run": 3}}))
    assert "error" not in out, out
    assert kb.get_task(board, tid).status == "done"


def test_force_cannot_stub_close_a_review_verdict(board):
    """``--force`` was an escape hatch out of the gate; a verdict has none.

    A forced stub close is precisely the evidence loss the gate prevents, and
    it was the round-1 review finding on this card.
    """
    tid, run_id = _open_review_run(board)
    msg = _refusal(board, tid, run_id, summary="x", force=True)
    assert "this is a reviewer verdict" in msg
    assert "summary is 1 char (<40)" in msg
    _assert_untouched(board, tid, run_id)


def test_force_cannot_close_a_review_verdict_missing_approved(board):
    tid, run_id = _open_review_run(board)
    msg = _refusal(board, tid, run_id, summary=GOOD_SUMMARY,
                   metadata={"verdict": "approved"}, force=True)
    assert "metadata is missing approved" in msg
    _assert_untouched(board, tid, run_id)


def test_force_still_completes_a_valid_verdict(board):
    """The gate refuses the shape, not the flag: a real verdict with --force works."""
    from hermes_cli import kanban_db as kb

    tid, run_id = _open_review_run(
        board, impl_metadata={"changed_files": ["hermes_cli/kanban_db.py"]})
    assert kb.complete_task(
        board, tid, summary=GOOD_SUMMARY, expected_run_id=run_id, force=True,
        metadata={"verdict": "approved", "approved": True, "commit": HEX40,
                  "branch": "dev/t_card-work"})
    assert kb.get_task(board, tid).status == "done"


def test_cli_force_flag_cannot_stub_close_a_review_verdict(board, monkeypatch, capsys):
    """The CLI surface: ``hermes kanban complete --force --summary x`` is refused."""
    from argparse import Namespace

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban as cli

    tid, run_id = _open_review_run(board)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    rc = cli._cmd_complete(Namespace(
        task_ids=[tid], summary="x", result=None, metadata=None,
        force=True, board=None))
    err = capsys.readouterr()
    assert rc != 0
    text = err.out + err.err
    assert f"cannot complete {tid}" in text
    assert "this is a reviewer verdict" in text
    assert "--summary" in text  # names the fix
    _assert_untouched(board, tid, run_id)


def test_four_case_matrix_at_the_tool_surface(board, repo, monkeypatch):
    """The matrix this card is measured on, through the call a worker makes.

    1 verdict-only refused, 2 approved-bool without commit refused, 3 complete
    metadata allowed, 4 an explicit force refused and stamped. Each refusal must
    leave the card exactly where it was. Case 3 stamps a sha that really is in
    the card's checkout, because the gate now resolves it.
    """
    from hermes_cli import kanban_db as kb
    from tools import kanban_tools as kt

    def complete(tid, run_id, payload):
        monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
        return json.loads(kt._handle_complete(dict(payload, task_id=tid)))

    # 1. verdict-only: the word, no boolean.
    tid, run_id = _open_review_run(board, branch_name="dev/t_case1")
    out = complete(tid, run_id, {"summary": GOOD_SUMMARY,
                                 "metadata": {"verdict": "approved"}})
    assert out.get("error"), out
    assert "metadata is missing approved" in out["error"]
    _assert_untouched(board, tid, run_id)

    # 2. approved boolean, but a code card with no commit/branch.
    tid, run_id = _open_review_run(
        board, impl_metadata={"changed_files": ["hermes_cli/kanban_db.py"]})
    out = complete(tid, run_id, {
        "summary": GOOD_SUMMARY,
        "metadata": {"verdict": "approved", "approved": True}})
    assert out.get("error"), out
    assert "metadata is missing commit, branch" in out["error"]
    _assert_untouched(board, tid, run_id)

    # 3. complete metadata completes, and the run records every key.
    tid, run_id = _code_card(board, repo)
    payload = {"verdict": "approved", "approved": True, "commit": repo["work"],
               "branch": "dev/t_work"}
    out = complete(tid, run_id, {"summary": GOOD_SUMMARY, "metadata": payload})
    assert "error" not in out, out
    task = kb.get_task(board, tid)
    assert task is not None and task.status == "done"
    closing = kb.get_run(board, run_id)
    assert closing is not None
    run_meta = closing.metadata or {}
    for key, value in payload.items():
        assert run_meta[key] == value, (key, run_meta)

    # 4. force does not override a verdict; the attempt is stamped on the card.
    #    (The tool surface has no force argument — an operator force only exists
    #    on complete_task/--force, so the case is measured there.)
    tid, run_id = _open_review_run(board, branch_name="dev/t_case4")
    with pytest.raises(kb.ReviewVerdictError):
        kb.complete_task(board, tid, expected_run_id=run_id, summary=GOOD_SUMMARY,
                         force=True, metadata={"verdict": "approved"})
    _assert_untouched(board, tid, run_id)
    stamped = [e for e in kb.list_events(board, tid)
               if e.kind == "completion_blocked_stub_verdict"]
    assert len(stamped) == 1
    problems = (stamped[0].payload or {}).get("problems")
    assert problems == ["metadata is missing approved, commit, branch"], problems


