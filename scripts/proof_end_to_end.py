"""End-to-end proof for t_389e37b1: a fresh reviewer process sees the work.

Run one phase per process (see proof.sh) so the reviewer half really is a
separate interpreter with a fresh environment, on a *copy* of the live board --
never the live board itself.

  setup   copy the live board, build a repo + real bare remote, push a branch
  dev     create a card, claim it, hand off with the pushed commit
  review  a fresh process runs one real dispatcher tick; the scratch workspace
          must be materialised at that commit with the file on disk
  flip    a card whose commit is only local must be refused, naming sha + remote
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

PROOF = Path(__file__).resolve().parent / ".proof"
LIVE_BOARD = Path(os.environ.get("PROOF_LIVE_BOARD") or "C:/Users/Andrew/AppData/Local/hermes/kanban.db")
STATE = PROOF / "state.json"
GIT_ID = ["-c", "user.name=Proof", "-c", "user.email=proof@example.com", "-c", "commit.gpgsign=false"]


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *GIT_ID, *args],
        check=check, capture_output=True, text=True, timeout=120,
    )


def board_conn():
    from hermes_cli import kanban_db_connect as kbc

    return kbc.connect(Path(os.environ["HERMES_KANBAN_DB"]))


def state() -> dict:
    return json.loads(STATE.read_text(encoding="utf-8-sig"))


def save_state(**kw) -> None:
    data = state() if STATE.exists() else {}
    data.update(kw)
    STATE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _rmtree(path: Path) -> None:
    """``rmtree`` that survives git's read-only object files on Windows."""
    import stat

    def _force(func, target, _exc=None):
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass

    shutil.rmtree(path, onerror=_force)


def phase_setup() -> None:
    home = PROOF / "home"
    (home / "kanban").mkdir(parents=True, exist_ok=True)
    # Dispatch refuses to spawn an assignee whose profile does not exist in this
    # home (`skipped_nonspawnable`), and the proof home is not the operator home.
    # A marker file is all it takes to make a profile live.
    for profile in ("dev", "reviewer"):
        profile_home = home / "profiles" / profile
        profile_home.mkdir(parents=True, exist_ok=True)
        (profile_home / "config.yaml").write_text("profile: {}\n", encoding="utf-8")
    (home / "config.yaml").write_text(
        "kanban:\n  handoff_repos:\n", encoding="utf-8",
    )
    repo = PROOF / "repo"
    bare = PROOF / "remote.git"
    for path in (repo, bare):
        if path.exists():
            _rmtree(path)
    if not bare.exists():
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True,
                       capture_output=True, text=True, timeout=120)
    if not repo.exists():
        subprocess.run(["git", "init", "-b", "main", str(repo)], check=True,
                       capture_output=True, text=True, timeout=120)
    (home / "config.yaml").write_text(
        "kanban:\n  handoff_repos:\n    - " + str(repo) + "\n", encoding="utf-8",
    )
    # A real copy of the live board (schema + fleet), so this is a real card.
    dest = sqlite3.connect(home / "kanban.db")
    sqlite3.connect(f"file:{LIVE_BOARD.as_posix()}?mode=ro", uri=True).backup(dest)
    dest.close()

    (repo / "README.md").write_text("base\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "base")
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "--quiet", "-u", "origin", "main")
    git(repo, "switch", "-c", "fix/proof")
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "proof.txt").write_text("the reviewer must see this\n", encoding="utf-8")
    git(repo, "add", "docs/proof.txt")
    git(repo, "commit", "-m", "the work under review")
    pushed = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "push", "--quiet", "-u", "origin", "fix/proof")
    # A commit that exists only on this machine.
    git(repo, "switch", "-c", "fix/local-only")
    (repo / "docs" / "local.txt").write_text("never pushed\n", encoding="utf-8")
    git(repo, "add", "docs/local.txt")
    git(repo, "commit", "-m", "local only")
    local = git(repo, "rev-parse", "HEAD").stdout.strip()
    save_state(repo=str(repo), bare=str(bare), pushed_sha=pushed, local_sha=local,
               branch="fix/proof")
    print(json.dumps({"phase": "setup", "pushed_sha": pushed, "local_sha": local,
                      "board_db": os.environ["HERMES_KANBAN_DB"]}, indent=2))


def phase_dev() -> None:
    from hermes_cli import kanban_db as kb

    data = state()
    with board_conn() as conn:
        tid = kb.create_task(conn, title="Proof: hand a pushed commit to review", assignee="dev")
        claimed = kb.claim_task(conn, tid)
        assert claimed is not None
        ok = kb.request_review(
            conn, tid, summary="implemented it; see docs/proof.txt", reviewer="reviewer",
            metadata={"repo": "proof/repo", "commit": data["pushed_sha"],
                      "branch": data["branch"], "changed_files": ["docs/proof.txt"]},
            expected_run_id=claimed.current_run_id,
        )
        assert ok, "handoff of a pushed commit must be accepted"
        task = kb.get_task(conn, tid)
        assert task is not None
    save_state(dev_card=tid)
    print(json.dumps({"phase": "dev", "card": tid, "status": task.status,
                      "assignee": task.assignee, "commit": data["pushed_sha"]}, indent=2))


def phase_review() -> None:
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd

    data = state()
    spawned: list[tuple[str, str]] = []

    def stub_spawn(task, workspace, board=None):
        spawned.append((task.id, str(workspace)))

    with board_conn() as conn:
        result = kbd.dispatch_once(
            conn, spawn_fn=stub_spawn, board="default",
            # The copied board carries the live fleet's running cards, so the
            # in-progress caps would otherwise short-circuit this tick.
            max_in_progress=10_000, max_in_progress_per_profile=10_000,
            reconcile_orphans=False, stale_timeout_seconds=0,
        )
        tid = data["dev_card"]
        task = kb.get_task(conn, tid)
        assert task is not None
        workspace = Path(task.workspace_path or "")
        events = [e.kind for e in kb.list_events(conn, tid)]
        seeded = [e.payload for e in kb.list_events(conn, tid) if e.kind == "workspace_seeded"]
        head = git(workspace, "rev-parse", "HEAD").stdout.strip() if workspace.is_dir() else ""
        proof_file = workspace / "docs" / "proof.txt"
    verdict = {
        "phase": "review",
        "fresh_process_pid": os.getpid(),
        "card": data["dev_card"],
        "status": task.status,
        "spawned": spawned,
        "workspace": str(workspace),
        "workspace_seeded": seeded,
        "git_head": head,
        "file_present": proof_file.is_file(),
        "file_text": proof_file.read_text(encoding="utf-8-sig").strip() if proof_file.is_file() else None,
        "events": events,
        "tick_spawned": list(result.spawned),
        "tick_skipped": {
            "locked": result.skipped_locked,
            "per_profile_capped": list(result.skipped_per_profile_capped),
            "respawn_guarded": list(result.respawn_guarded),
        },
    }
    checks = [
        seeded, head == data["pushed_sha"], proof_file.is_file(),
        bool(spawned), "workspace_seeded" in events,
    ]
    verdict["ok"] = all(checks)
    print(json.dumps(verdict, indent=2))
    sys.exit(0 if verdict["ok"] else 1)


def phase_flip() -> None:
    from hermes_cli import kanban_db as kb

    data = state()
    with board_conn() as conn:
        tid = kb.create_task(conn, title="Proof: hand a local-only commit to review", assignee="dev")
        claimed = kb.claim_task(conn, tid)
        assert claimed is not None
        refusal = None
        try:
            kb.request_review(
                conn, tid, summary="handing over a commit nobody else can see", reviewer="reviewer",
                metadata={"repo": "proof/repo", "commit": data["local_sha"],
                          "branch": "fix/local-only", "changed_files": ["docs/local.txt"]},
                expected_run_id=claimed.current_run_id,
            )
        except kb.UnreadableCommitError as exc:
            refusal = str(exc)
        task = kb.get_task(conn, tid)
        assert task is not None
        events = [e.kind for e in kb.list_events(conn, tid)]
    verdict = {
        "phase": "flip",
        "card": tid,
        "refused": refusal is not None,
        "names_sha": bool(refusal) and data["local_sha"] in refusal,
        "names_remote": bool(refusal) and "origin" in refusal,
        "message": refusal,
        "status_after": task.status,
        "untouched": task.status == "running",
        "event_recorded": "completion_blocked_unreadable_commit" in events,
    }
    verdict["ok"] = all(verdict[k] for k in
                        ("refused", "names_sha", "names_remote", "untouched", "event_recorded"))
    print(json.dumps(verdict, indent=2))
    sys.exit(0 if verdict["ok"] else 1)


PHASES = {"setup": phase_setup, "dev": phase_dev, "review": phase_review, "flip": phase_flip}

if __name__ == "__main__":
    PHASES[sys.argv[1]]()
