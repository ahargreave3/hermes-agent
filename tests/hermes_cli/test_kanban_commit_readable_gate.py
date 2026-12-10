"""A handoff that names a commit the next run cannot obtain is refused.

Two cards on 2026-12-10 handed over against commits nobody else could see.
``t_aeebb446`` recorded a 40-hex *session id* where a sha belonged (it is in no
repository at all) and closed "verified"; ``t_28f572f8`` spent a whole review
round on the reviewer discovering its workspace was empty. Workers had already
been told to push before handing off, so the rule lives in the kernel:
``commit_readable_handoff_gate`` refuses ``kanban_complete``/``kanban_request_review``
unless a remote the next run can reach advertises the commit (or a
remote-tracking ref already contains it).

The gate must be narrow as well as strict: it reads only the explicit commit keys,
so the ``worker_session_id`` every handoff carries can never be mistaken for a sha,
and a card that names no commit keeps completing exactly as before.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

GOOD_SUMMARY = (
    "handoff: the readability fence refuses a commit only the machine that made it can see"
)


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        [
            "git", "-C", str(cwd),
            "-c", "user.name=Test User",
            "-c", "user.email=test@example.com",
            "-c", "commit.gpgsign=false",
            *args,
        ],
        check=check, capture_output=True, text=True,
    )


def _repo_with_remote(tmp_path: Path) -> tuple[Path, Path]:
    """A working clone with ``origin`` pointing at a real bare remote."""
    bare = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(bare)],
        check=True, capture_output=True, text=True,
    )
    work = tmp_path / "work"
    subprocess.run(
        ["git", "init", "-b", "main", str(work)],
        check=True, capture_output=True, text=True,
    )
    (work / "README.md").write_text("base\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "base")
    _git(work, "remote", "add", "origin", str(bare))
    _git(work, "push", "--quiet", "-u", "origin", "main")
    return work, bare


def _pushed_commit(work: Path, name: str = "feature.txt") -> str:
    """Commit a file on a pushed branch; returns its sha."""
    _git(work, "switch", "-c", "feature", check=False)
    (work / name).write_text("pushed\n", encoding="utf-8")
    _git(work, "add", name)
    _git(work, "commit", "-m", f"add {name}")
    _git(work, "push", "--quiet", "-u", "origin", "feature")
    return _git(work, "rev-parse", "HEAD").stdout.strip()


def _local_only_commit(work: Path) -> str:
    """Commit a file and never push it."""
    (work / "unpushed.txt").write_text("local only\n", encoding="utf-8")
    _git(work, "add", "unpushed.txt")
    _git(work, "commit", "-m", "never pushed")
    return _git(work, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture
def board(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB and no worker identity."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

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
def registered(tmp_path, monkeypatch):
    """A repo registered as ``kanban.handoff_repos`` — the operator's registry."""
    work, _bare = _repo_with_remote(tmp_path)

    from hermes_cli import kanban_db as kb

    monkeypatch.setattr(kb, "_kanban_config", lambda: {"handoff_repos": [str(work)]})
    return work


def _claimed_card(conn, *, assignee="dev"):
    from hermes_cli import kanban_db as kb

    tid = kb.create_task(conn, title="card that hands over a commit", assignee=assignee)
    claimed = kb.claim_task(conn, tid)
    assert claimed is not None
    return tid, claimed.current_run_id


def _status(conn, tid):
    from hermes_cli import kanban_db as kb

    return kb.get_task(conn, tid).status


def _events(conn, tid):
    from hermes_cli import kanban_db as kb

    return [e.kind for e in kb.list_events(conn, tid)]


def _assert_untouched(conn, tid, run_id):
    """A refusal means nothing moved except the audit event."""
    from hermes_cli import kanban_db as kb

    assert _status(conn, tid) == "running"
    task = kb.get_task(conn, tid)
    assert task.current_run_id == run_id
    run = kb.get_run(conn, run_id)
    assert run.ended_at is None
    assert run.outcome is None


# ---------------------------------------------------------------------------
# The fix: unpushed commit -> refused, named
# ---------------------------------------------------------------------------

def test_completion_refuses_a_commit_only_the_maker_can_see(board, registered):
    """The t_aeebb446 shape: a sha that exists in no remote closes nothing."""
    from hermes_cli import kanban_db as kb

    sha = _local_only_commit(registered)
    tid, run_id = _claimed_card(board)

    with pytest.raises(kb.UnreadableCommitError) as refusal:
        kb.complete_task(
            board, tid, summary=GOOD_SUMMARY,
            metadata={"commit": sha, "branch": "feature"},
            expected_run_id=run_id,
        )

    message = str(refusal.value)
    assert sha in message, "the refusal must name the sha it refused"
    assert str(registered) in message, "the refusal must name the checkout it checked"
    assert "origin" in message, "the refusal must name the remote it checked"
    _assert_untouched(board, tid, run_id)
    assert "completion_blocked_unreadable_commit" in _events(board, tid)


def test_review_handoff_refuses_a_commit_only_the_maker_can_see(board, registered):
    """The same fence on the implementer's handoff, not just on a close."""
    from hermes_cli import kanban_db as kb

    sha = _local_only_commit(registered)
    tid, run_id = _claimed_card(board)

    with pytest.raises(kb.UnreadableCommitError):
        kb.request_review(
            board, tid, summary=GOOD_SUMMARY,
            metadata={"commit": sha, "branch": "feature"},
            expected_run_id=run_id,
        )

    _assert_untouched(board, tid, run_id)


def test_refusal_names_the_checkouts_it_resolved_when_none_holds_the_commit(board, monkeypatch):
    """A card with no resolvable checkout is refused, not silently accepted."""
    from hermes_cli import kanban_db as kb

    monkeypatch.setattr(kb, "_kanban_config", dict)
    sha = "0123456789abcdef0123456789abcdef01234567"
    tid, run_id = _claimed_card(board)

    with pytest.raises(kb.UnreadableCommitError) as refusal:
        kb.complete_task(
            board, tid, summary=GOOD_SUMMARY,
            metadata={"commit": sha}, expected_run_id=run_id,
        )

    assert sha in str(refusal.value)
    assert "no git checkout on this host can be resolved" in str(refusal.value)
    _assert_untouched(board, tid, run_id)


# ---------------------------------------------------------------------------
# The gate must not fire on work that is readable, or on prose that is not a commit
# ---------------------------------------------------------------------------

def test_pushed_commit_completes(board, registered):
    """The normal path: the sha is on the remote, so the card closes."""
    from hermes_cli import kanban_db as kb

    sha = _pushed_commit(registered)
    tid, run_id = _claimed_card(board)

    assert kb.complete_task(
        board, tid, summary=GOOD_SUMMARY,
        metadata={"commit": sha, "branch": "feature"},
        expected_run_id=run_id,
    )
    assert _status(board, tid) == "done"


def test_pushed_commit_may_be_verified_through_a_remote_tracking_ref(board, registered):
    """No network needed when a remote-tracking ref already contains the commit."""
    from hermes_cli import kanban_db as kb

    sha = _pushed_commit(registered)
    # A fresh clone only knows origin/feature from what it fetched, which is
    # exactly the containment the gate accepts without calling the network.
    clone = registered.parent / "reviewer-clone"
    subprocess.run(
        ["git", "clone", "--quiet", str(registered.parent / "remote.git"), str(clone)],
        check=True, capture_output=True, text=True,
    )
    from hermes_cli.kanban_db import _remote_tracking_contains

    assert _remote_tracking_contains(clone, sha)


def test_a_session_id_is_not_a_commit(board, registered):
    """The tool stamps ``worker_session_id`` on every handoff; it is not a sha."""
    from hermes_cli import kanban_db as kb

    session = "local-" + "285159f8" * 5  # 40 hex characters, exactly like t_aeebb446
    tid, run_id = _claimed_card(board)

    assert kb.complete_task(
        board, tid, summary=GOOD_SUMMARY,
        metadata={"worker_session_id": session, "changed_files": ["a.py"]},
        expected_run_id=run_id,
    )
    assert _status(board, tid) == "done"


def test_a_card_with_no_commit_is_untouched(board, monkeypatch):
    """Docs and side-effect cards name no commit and must keep completing."""
    from hermes_cli import kanban_db as kb

    monkeypatch.setattr(kb, "_kanban_config", dict)
    tid, run_id = _claimed_card(board)

    assert kb.complete_task(
        board, tid, summary="docs only: no code behind this card", expected_run_id=run_id,
    )
    assert _status(board, tid) == "done"


def test_force_is_the_operator_override_and_is_audited(board, registered):
    """``hermes kanban complete --force`` still closes, and records why."""
    from hermes_cli import kanban_db as kb

    sha = _local_only_commit(registered)
    tid, run_id = _claimed_card(board)

    assert kb.complete_task(
        board, tid, summary=GOOD_SUMMARY,
        metadata={"commit": sha, "branch": "feature"},
        expected_run_id=run_id, force=True,
    )
    assert _status(board, tid) == "done"
    assert "handoff_commit_unreadable_overridden" in _events(board, tid)


def test_handoff_repos_reads_the_registry_from_the_config_file(tmp_path, monkeypatch):
    """The registry is config: absolute paths in, dict entries accepted, relatives dropped."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    work = tmp_path / "work"
    other = tmp_path / "other"
    (home / "config.yaml").write_text(
        "kanban:\n"
        "  handoff_repos:\n"
        f"    - {work}\n"
        f"    - repo: agh3/agh3-ai-os\n"
        f"      path: {other}\n"
        "    - relative/checkout\n",
        encoding="utf-8",
    )
    from hermes_cli import kanban_db as kb

    repos = kb.handoff_repos()
    assert [str(path) for path in repos] == [str(work), str(other)]


def test_problems_name_the_remote_that_failed(board, registered):
    """``commit_readable_problems`` reports the refusal reason as data."""
    from hermes_cli import kanban_db as kb

    sha = _local_only_commit(registered)
    tid = kb.create_task(board, title="probe", assignee="dev")
    problems = kb.commit_readable_problems(board, tid, sha, branch="feature")
    assert problems
    assert "no remote advertises" in problems[0]
    assert "origin" in problems[0]
    assert kb.commit_readable_problems(board, tid, "") == []
