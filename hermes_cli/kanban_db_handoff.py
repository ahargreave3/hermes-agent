"""The commit a kanban handoff names must be obtainable by the run after it.

Two cards on 2026-12-10 were handed over against commits the next run could not
scope: ``t_aeebb446`` recorded a 40-hex session id where a sha belonged and closed
"verified" on a commit that is in no repository, and ``t_28f572f8`` spent a full
review round proving its scratch workspace was empty while the handoff named a
commit. Telling workers to push before handing off had already been ignored
twice, so the check lives in the kernel: a handoff or verdict that names a commit
must show a remote the next run can reach advertises it, and dispatch materialises
that commit rather than handing out an empty directory
(:mod:`hermes_cli.kanban_db_workspace`).

Split out of ``kanban_db/__init__.py`` to keep that module's file-size cap moving
down, and imported back at the tail of it (these modules import it as ``_kb``).
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Iterable, Optional




class UnreadableCommitError(ValueError):
    """``complete_task``/``request_review`` refused: the handoff names a commit
    that no run after this one can obtain.

    On 2026-12-10 two cards were handed over against commits the next run could
    not see. ``t_aeebb446`` recorded a 40-hex session-id as its sha — it is in no
    repository at all, and the card still closed "verified". ``t_28f572f8`` spent
    a full review round on the reviewer finding an empty workspace where the
    commit claimed a file. Telling workers to "always push before you hand off"
    had already been ignored twice, so the check lives in the kernel: a handoff
    that names a commit must show it is readable from a remote the reviewer can
    reach, and dispatch materialises that commit instead of handing out an empty
    directory. A ``ValueError`` so tool error handlers report it without a
    traceback: nothing was mutated and the run stays open for a corrected handoff.
    """

    def __init__(
        self, task_id: str, *, sha: str = "", branch: str = "",
        problems: Optional[Iterable[str]] = None,
    ):
        self.task_id = task_id
        self.sha = sha
        self.branch = branch
        self.problems = list(problems or [])
        where = f"branch {branch!r}" if branch else "the remote"
        detail = " ".join(self.problems) or (
            f"no remote advertises {sha} and no remote-tracking ref contains it")
        super().__init__(
            f"{task_id} names commit {sha} for {where}, but the next run cannot obtain it: "
            f"{detail}. Nothing was changed and your run stays open. Push it "
            f"(`git push <remote> HEAD:refs/heads/{branch or '<branch>'}`) and hand off again "
            f"with the same commit. If the commit genuinely cannot be published, an operator "
            f"can override with force=True (`hermes kanban complete --force`)."
        )


# ---------------------------------------------------------------------------
# Handoff commit readability
# ---------------------------------------------------------------------------
#
# A handoff claims "the work is at this commit". Two cards on 2026-12-10 were
# handed over against commits the next run could not obtain: t_aeebb446's record
# carried a 40-hex session-id where a sha belonged and closed "verified" on a
# commit that is in no repository, and t_28f572f8's reviewer spent a whole round
# proving its scratch workspace was empty. The prompt had already told workers to
# push first and was ignored, so the check lives here: a handoff that names a
# commit must show a remote the next run can reach advertises it, and dispatch
# materialises that commit rather than handing out an empty directory
# (``kanban_db_workspace.seed_scratch_workspace``).

_HANDOFF_COMMIT_KEYS = (
    "commit", "sha", "head_sha", "landed_sha", "approved_sha", "reviewed_sha", "new_sha",
)


def _declared_handoff_commit(metadata: Optional[dict]) -> str:
    """The 40-char commit a handoff declares, from explicit keys only.

    Deliberately narrower than :func:`_review_handoff_sha`, which also scans
    every metadata value and the summary prose for a 40-hex. That looseness is
    how ``worker_session_id`` ("local-285159f8…", stamped by the tool on every
    handoff) was read as a commit on t_aeebb446. A gate that refuses work must
    not invent the sha it is refusing.
    """
    md = metadata if isinstance(metadata, dict) else {}
    for key in _HANDOFF_COMMIT_KEYS:
        value = str(md.get(key) or "").strip().lower()
        if _kb._REVIEW_HANDOFF_SHA_RE.fullmatch(value):
            return value
    return ""


def _declared_handoff_branch(metadata: Optional[dict]) -> str:
    md = metadata if isinstance(metadata, dict) else {}
    return str(md.get("branch") or "").strip()


def card_recorded_commit(conn: sqlite3.Connection, task_id: str) -> tuple[str, str]:
    """``(sha, branch)`` the card records for its work, from its newest runs.

    Dispatch reads this to materialise a scratch workspace instead of handing the
    next run an empty directory (:func:`hermes_cli.kanban_db_workspace.seed_scratch_workspace`).
    Only explicit metadata keys count — the same strictness as
    :func:`_declared_handoff_commit`, for the same reason. ``tasks.branch_name`` is
    the last resort so a worktree card that never reached a handoff still seeds.
    """
    rows = conn.execute(
        "SELECT metadata FROM task_runs WHERE task_id = ? AND metadata IS NOT NULL "
        "ORDER BY id DESC LIMIT 3",
        (task_id,),
    ).fetchall()
    for row in rows:
        md = _kb._json_dict(_kb._row_get(row, "metadata"))
        sha = _declared_handoff_commit(md)
        branch = _declared_handoff_branch(md)
        if sha or branch:
            return sha, branch
    row = conn.execute("SELECT branch_name FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return "", str(_kb._row_get(row, "branch_name") or "").strip()


def handoff_repos() -> list[Path]:
    """Local checkouts a handoff commit may be resolved against.

    ``kanban.handoff_repos`` is a list of absolute checkout paths, or
    ``{"repo": …, "path": …}`` entries. It is config, not a copy of repo state —
    the same reasoning as ``release_gate_policies`` — and it is inherited from
    the operator home by :func:`_kanban_config` because the worker homes are where
    handoffs actually happen.
    """
    raw = _kb._kanban_config().get("handoff_repos") or []
    if isinstance(raw, (str, dict)):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[Path] = []
    for entry in raw:
        if isinstance(entry, dict):
            entry = entry.get("path")
        text = str(entry or "").strip()
        if not text:
            continue
        path = Path(os.path.expanduser(text))
        if path.is_absolute():
            out.append(path)
    return out


def _git_toplevel_dir(path: Path) -> Optional[Path]:
    if not path.is_dir():
        return None
    top = _kb._git_out(path, "rev-parse", "--show-toplevel")
    return Path(top) if top else None


def _project_repo_path(project_id: str) -> Optional[Path]:
    """The absolute checkout of *project_id*'s primary repo, or ``None``.

    No board connection needed: a worktree card is anchored on its project repo
    when the board carries no ``default_workdir``, and that resolution happens
    before any workspace row exists.
    """
    project_id = str(project_id or "").strip()
    if not project_id:
        return None
    try:
        from hermes_cli import projects_db as _pdb
        with _pdb.connect_closing() as pconn:
            project = _pdb.get_project(pconn, project_id)
    except (ImportError, sqlite3.Error, OSError, ValueError):
        # No projects DB on this home, an unreadable one, or an id the active
        # profile does not know: the card simply has no project anchor.
        return None
    if project is None:
        return None
    raw = str(getattr(project, "primary_path", "") or "").strip()
    if not raw:
        return None
    path = Path(os.path.expanduser(raw))
    return path if path.is_absolute() else None


def _card_project_repo(conn: sqlite3.Connection, task_id: str) -> Optional[Path]:
    row = conn.execute("SELECT project_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    return _project_repo_path(str(_kb._row_get(row, "project_id") or ""))


def handoff_repo_candidates(conn: sqlite3.Connection, task_id: str) -> list[Path]:
    """Every checkout on this host that could hold this card's commit.

    The card's own workspace and any checkout a run declared first
    (:func:`_verdict_repo_candidates`), then the registered
    ``kanban.handoff_repos``, the card's project repo, and the board's
    ``default_workdir``. Order only decides which repo answers first: a
    candidate that does not hold the commit is skipped, so one wrong entry in the
    registry cannot refuse a valid handoff.
    """
    candidates: list[Path] = [Path(p) for p in _kb._verdict_repo_candidates(conn, task_id)]
    candidates.extend(handoff_repos())
    project_repo = _card_project_repo(conn, task_id)
    if project_repo is not None:
        candidates.append(project_repo)
    board_default = str(_kb._board_meta_for(None).get("default_workdir") or "").strip()
    if board_default:
        candidates.append(Path(os.path.expanduser(board_default)))
    toplevels: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        top = _git_toplevel_dir(candidate)
        if top is None:
            continue
        key = os.path.normcase(os.path.realpath(top))
        if key in seen:
            continue
        seen.add(key)
        toplevels.append(top)
    return toplevels


def _repo_remotes(repo: Path) -> list[str]:
    """Remote names, ``origin`` first so the common case answers first."""
    out = _kb._git_out(repo, "remote")
    names = [line.strip() for line in (out or "").splitlines() if line.strip()]
    return sorted(names, key=lambda name: (name != "origin", name))


def _git_net_out(repo: Path, *args: str, timeout: int = 30) -> Optional[str]:
    """``git -C repo <args>`` with prompts disabled; ``None`` on any failure.

    Used for the network calls (``ls-remote``, ``fetch``) a readability check
    makes. :func:`noninteractive_repo_git_env` is the same guard the dispatcher's
    unattended ``worktree add`` uses (GHSA-7x36-8jrh-v4pw): a handoff must never
    block on a credential prompt.
    """
    from hermes_cli._subprocess_compat import noninteractive_repo_git_env

    env = noninteractive_repo_git_env(repo)
    if env is None:
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, stdin=subprocess.DEVNULL, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False, env=env,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if result.returncode != 0:
        return None
    return (result.stdout or "").strip()


def _remote_tracking_contains(repo: Path, sha: str) -> Optional[str]:
    """A ``refs/remotes/…`` ref that already contains *sha*, or ``None``.

    Local and free: a remote-tracking ref only exists because the commit was
    fetched from that remote, so containment is proof the next run can fetch it
    too — no network call needed for the common case.
    """
    out = _kb._git_out(
        repo, "for-each-ref", "--contains", sha, "--format=%(refname)", "refs/remotes/",
    )
    for line in (out or "").splitlines():
        name = line.strip()
        if name and not name.endswith("/HEAD"):
            return name
    return None


def _remote_advertises(repo: Path, remote: str, sha: str) -> Optional[bool]:
    """``True``/``False`` when *remote* answered, ``None`` when it was unreachable."""
    out = _git_net_out(repo, "ls-remote", "--heads", "--tags", remote)
    if out is None:
        return None
    for line in out.splitlines():
        parts = line.split()
        if parts and parts[0].lower() == sha:
            return True
    return False


def commit_readable_problems(
    conn: sqlite3.Connection, task_id: str, sha: str, *, branch: str = "",
) -> list[str]:
    """Why *sha* is unobtainable for the run after this one; empty when readable.

    Three ways to be readable, cheapest first: a remote-tracking ref already
    contains it, a remote advertises it as a ref tip, or the branch the handoff
    names can be fetched from a remote and contains it. Fetching is deliberate —
    a handoff that *cannot* be verified is refused, but one that merely has not
    been fetched yet is made readable, which also leaves the anchor checkout able
    to serve the reviewer's workspace.
    """
    if not sha:
        return []
    repos = handoff_repo_candidates(conn, task_id)
    if not repos:
        return [
            "no git checkout on this host can be resolved for the card "
            "(the card's workspace is not a repo, no project repo is linked, no "
            "`kanban.handoff_repos` entry matches, and the board has no default_workdir)"
        ]
    notes: list[str] = []
    unreachable: list[str] = []
    holds_commit = False
    for repo in repos:
        if not _kb._git_ok(repo, "cat-file", "-e", f"{sha}^{{commit}}"):
            continue
        holds_commit = True
        tracking = _remote_tracking_contains(repo, sha)
        if tracking:
            return []
        remotes = _repo_remotes(repo)
        if not remotes:
            notes.append(f"{repo} has no configured remote")
            continue
        for remote in remotes:
            advertised = _remote_advertises(repo, remote, sha)
            if advertised is True:
                return []
            if advertised is None:
                unreachable.append(f"{repo} -> {remote}")
            else:
                notes.append(f"{repo} -> {remote} advertises no ref at {sha[:12]}")
            if not branch:
                continue
            fetched = _git_net_out(
                repo, "fetch", "--quiet", "--no-tags", remote,
                f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}", timeout=60,
            )
            if fetched is None:
                unreachable.append(f"{repo} -> {remote}:{branch} (fetch failed)")
                continue
            if _kb._git_ok(repo, "merge-base", "--is-ancestor", sha, f"refs/remotes/{remote}/{branch}"):
                return []
            notes.append(f"{repo} -> {remote}:{branch} does not contain {sha[:12]}")
    if not holds_commit:
        return [
            f"commit {sha[:12]}… is not in any checkout this host can resolve for the card "
            f"(checked {', '.join(str(repo) for repo in repos)})"
        ]
    detail = "; ".join(notes[-4:])
    if unreachable:
        detail = (detail + "; " if detail else "") + "unreachable: " + ", ".join(unreachable)
    return [
        f"no remote advertises {sha[:12]}… and no remote-tracking ref contains it "
        f"({detail})"
    ]


def commit_readable_handoff_gate(
    conn: sqlite3.Connection, task_id: str, *, metadata: Optional[dict],
    force: bool = False,
) -> None:
    """Refuse a handoff or verdict that names a commit the next run cannot obtain.

    Runs before any state is written and before the main write transaction, so
    the network calls it may make never hold the board lock. ``force=True`` is
    the operator override (``hermes kanban complete --force``): it records
    ``handoff_commit_unreadable_overridden`` and lets the close through. A card
    that names no commit is untouched — a side-effect or docs card carries no
    sha and keeps its current behaviour.
    """
    sha = _declared_handoff_commit(metadata)
    if not sha:
        return
    branch = _declared_handoff_branch(metadata)
    problems = commit_readable_problems(conn, task_id, sha, branch=branch)
    if not problems:
        return
    if force:
        with _kb.write_txn(conn):
            _kb._append_event(
                conn, task_id, "handoff_commit_unreadable_overridden",
                {"sha": sha, "branch": branch or None, "problems": problems},
            )
        return
    with _kb.write_txn(conn):
        _kb._append_event(
            conn, task_id, "completion_blocked_unreadable_commit",
            {"sha": sha, "branch": branch or None, "problems": problems},
        )
    raise UnreadableCommitError(task_id, sha=sha, branch=branch, problems=problems)


# Late-bound origin namespace (see module docstring); imported LAST so this
# module is fully populated before ``kanban_db`` imports from it.
from hermes_cli import kanban_db as _kb
