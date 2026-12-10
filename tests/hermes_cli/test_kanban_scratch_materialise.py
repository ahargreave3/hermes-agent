"""Dispatch materialises a scratch workspace from the card's recorded commit.

A scratch workspace is recreated per run, so the run *after* the handoff used to
start in an empty directory while the card described a commit: ``t_28f572f8``
burned a whole review round on the reviewer reporting a file missing that was
never missing, and ``t_aeebb446`` closed on a sha no checkout held. Turning those
cards into worktrees helps only when a worktree can be created, so the mechanism
is here instead: ``seed_scratch_workspace`` checks the card's recorded commit out
of a resolvable repo into the scratch dir before the worker starts. Empty is then
only possible for a card that has never had a commit.

The seeded workspace is a linked worktree, so teardown follows the worktree rules
that preserve dirty and unpushed work rather than rmtree'ing a checkout.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest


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


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    from hermes_cli import kanban_db as kb

    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repo with a real ``origin`` remote and one pushed ``feature`` commit."""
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

    _git(work, "switch", "-c", "feature", check=False)
    (work / "tests").mkdir()
    (work / "tests" / "test_starvation_progress.py").write_text(
        "def test_progress():\n    assert True\n", encoding="utf-8",
    )
    _git(work, "add", "tests/test_starvation_progress.py")
    _git(work, "commit", "-m", "add the missing regression test")
    _git(work, "push", "--quiet", "-u", "origin", "feature")

    from hermes_cli import kanban_db as kb

    monkeypatch.setattr(kb, "_kanban_config", lambda: {"handoff_repos": [str(work)]})
    return work


def _record_handoff(home: Path, conn, tid: str, metadata: dict) -> None:
    """Write the run the card would carry after a handoff (no dispatcher needed)."""
    from hermes_cli import kanban_db as kb

    now = int(time.time())
    with kb.write_txn(conn):
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, started_at, ended_at, "
            "outcome, summary, metadata) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (tid, "dev", "done", now, now, "review_requested", "handoff", json.dumps(metadata)),
        )


def _events(conn, tid):
    from hermes_cli import kanban_db as kb

    return [e.kind for e in kb.list_events(conn, tid)]


def test_scratch_workspace_is_materialised_at_the_recorded_commit(kanban_home, repo):
    """The reviewer's run finds the exact files the handoff described."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli.kanban_db_workspace import seed_scratch_workspace

    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="review the starvation fix", assignee="reviewer")
        _record_handoff(kanban_home, conn, tid, {"commit": sha, "branch": "feature"})
        target = kanban_home / "kanban" / "workspaces" / tid
        target.mkdir(parents=True)

        info = seed_scratch_workspace(conn, kb.get_task(conn, tid), target)

        assert info is not None
        assert info["sha"] == sha
        assert info["repo"] == str(repo)
        # The file the reviewer said was "missing" is on disk, byte for byte.
        seeded = target / "tests" / "test_starvation_progress.py"
        assert seeded.read_text(encoding="utf-8") == (
            "def test_progress():\n    assert True\n"
        )
        assert _git(target, "rev-parse", "HEAD").stdout.strip() == sha
        assert "workspace_seeded" in _events(conn, tid)


def test_a_card_that_never_had_a_commit_stays_empty(kanban_home, repo):
    """Only a card with recorded work is seeded; a first run is untouched."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli.kanban_db_workspace import seed_scratch_workspace

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="first run of a dev card", assignee="dev")
        target = kanban_home / "kanban" / "workspaces" / tid
        target.mkdir(parents=True)

        assert seed_scratch_workspace(conn, kb.get_task(conn, tid), target) is None
        assert list(target.iterdir()) == []


def test_existing_files_are_never_clobbered(kanban_home, repo):
    """A run that already wrote its own files keeps them."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli.kanban_db_workspace import seed_scratch_workspace

    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="card already in flight", assignee="dev")
        _record_handoff(kanban_home, conn, tid, {"commit": sha, "branch": "feature"})
        target = kanban_home / "kanban" / "workspaces" / tid
        target.mkdir(parents=True)
        (target / "work-in-progress.txt").write_text("keep me\n", encoding="utf-8")

        assert seed_scratch_workspace(conn, kb.get_task(conn, tid), target) is None
        assert (target / "work-in-progress.txt").read_text(encoding="utf-8") == "keep me\n"


def test_an_unmaterialisable_commit_is_a_named_failure(kanban_home, repo, monkeypatch):
    """A card naming a sha no checkout can produce must not start a worker."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli.kanban_db_workspace import seed_scratch_workspace

    monkeypatch.setattr(kb, "_kanban_config", dict)
    sha = "0123456789abcdef0123456789abcdef01234567"
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="card with a phantom sha", assignee="dev")
        _record_handoff(kanban_home, conn, tid, {"commit": sha})
        target = kanban_home / "kanban" / "workspaces" / tid
        target.mkdir(parents=True)

        with pytest.raises(ValueError) as failure:
            seed_scratch_workspace(conn, kb.get_task(conn, tid), target)
        assert sha in str(failure.value)
        assert "no checkout on this host can" in str(failure.value)


def test_a_clean_seeded_workspace_is_torn_down_with_its_worktree(kanban_home, repo):
    """Teardown removes the checkout and leaves no registration behind."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_workspace as kbw

    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="reviewed card", assignee="reviewer")
        _record_handoff(kanban_home, conn, tid, {"commit": sha, "branch": "feature"})
        target = kanban_home / "kanban" / "workspaces" / tid
        target.mkdir(parents=True)
        kbw.seed_scratch_workspace(conn, kb.get_task(conn, tid), target)
        kbw.set_workspace_path(conn, tid, str(target))

        kbw._cleanup_workspace(conn, tid)

        assert not target.exists()
        listed = _git(repo, "worktree", "list", "--porcelain").stdout
        assert str(target) not in listed


def test_a_seeded_workspace_holding_unpushed_work_is_preserved(kanban_home, repo):
    """Never discard a worker's only copy — the bug this card is about."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_workspace as kbw

    sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="card with local work", assignee="dev")
        _record_handoff(kanban_home, conn, tid, {"commit": sha, "branch": "feature"})
        target = kanban_home / "kanban" / "workspaces" / tid
        target.mkdir(parents=True)
        kbw.seed_scratch_workspace(conn, kb.get_task(conn, tid), target)
        kbw.set_workspace_path(conn, tid, str(target))
        (target / "uncommitted.txt").write_text("do not delete\n", encoding="utf-8")

        kbw._cleanup_workspace(conn, tid)

        assert (target / "uncommitted.txt").read_text(encoding="utf-8") == "do not delete\n"


# ---------------------------------------------------------------------------
# The worktree kind stops dying on a board with no default_workdir
# ---------------------------------------------------------------------------
# Scratch seeding only helps cards that can *be* scratch. The other half of the
# same card is that a dev reaches for scratch because `worktree` failed at
# dispatch: this host's boards carry no `default_workdir`, so a worktree card
# without an explicit path died with "no workspace_path". A card linked to a
# project now anchors on that project's primary repo instead.


def _link_project(repo: Path) -> str:
    from hermes_cli import projects_db as pdb

    with pdb.connect_closing() as pconn:
        return pdb.create_project(pconn, name="worktree anchor", primary_path=str(repo))


def test_a_worktree_card_anchors_on_its_project_repo(kanban_home, repo):
    """No board default_workdir: the project repo is the anchor, not a crash.

    A card created *into* a project already gets ``<repo>/.worktrees/<id>`` at
    create time; this covers the row that reaches dispatch without a path — a
    card adopted into a project after creation, or one moved between boards.
    """
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli.kanban_db_workspace import _resolve_worktree_workspace

    project_id = _link_project(repo)
    with kbc.connect() as conn:
        tid = kb.create_task(
            conn, title="code card adopted into a project", assignee="dev",
            workspace_kind="worktree",
        )
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET project_id = ? WHERE id = ?", (project_id, tid))
        task = kb.get_task(conn, tid)
        assert task is not None
        assert task.workspace_path in (None, "")
        workspace, branch = _resolve_worktree_workspace(task, board="default")

    assert workspace == repo / ".worktrees" / tid
    assert workspace.is_dir()
    # A real checkout of the project repo: the base commit's file is on disk.
    assert (workspace / "README.md").read_text(encoding="utf-8") == "base\n"
    assert branch == f"wt/{tid}"


def test_a_worktree_card_with_no_anchor_names_every_remedy(kanban_home, repo):
    """An unanchored worktree card still fails, but says exactly what to set."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli.kanban_db_workspace import _resolve_worktree_workspace

    with kbc.connect() as conn:
        tid = kb.create_task(
            conn, title="code card with nothing to anchor on", assignee="dev",
            workspace_kind="worktree",
        )
        task = kb.get_task(conn, tid)
        assert task is not None
        with pytest.raises(ValueError) as failure:
            _resolve_worktree_workspace(task, board="default")

    message = str(failure.value)
    assert "no default_workdir" in message
    assert "link the task to a project" in message
    assert "--workspace worktree:" in message
