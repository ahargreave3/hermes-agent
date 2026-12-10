"""`--skill` / `kanban_create(skills=...)` must be validated against the ASSIGNEE profile.

Skills are per-profile: one installed under ``default`` (``<home>/skills``) is invisible to ``dev``
(``<home>/profiles/dev/skills``). A card naming a skill its assignee cannot load used to be created
silently, then the worker died rc=1 with a log holding nothing but its session id and exit trailer
and the circuit breaker blamed "Agent crash".

Gates covered here:
(a) create with a skill absent from the assignee profile -> actionable error naming skill + profile,
    no card created (CLI path and kanban_create tool path);
(b) create with a present skill -> card created (assignee profile and default profile);
(c) run-time missing skill -> rc=1 but the skill is named in the recorded log line and the failure
    text the dispatcher stamps into ``last_failure_error``.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

SKILL = "kanban-stuck-run-triage"
OTHER_SKILL = "github-code-review"


@pytest.fixture
def hermes_root(tmp_path, monkeypatch):
    """Isolated Hermes root with a live-looking ``profiles/dev`` and the kanban DB initialised."""
    home = tmp_path / ".hermes"
    (home / "profiles" / "dev").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


def _install_skill(profile_home: Path, name: str = SKILL) -> Path:
    """A minimal loadable skill under ``<profile home>/skills/devops/<name>/SKILL.md``."""
    skill_dir = Path(profile_home) / "skills" / "devops" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: fixture skill\n---\n\n# {name}\n", encoding="utf-8")
    return skill_dir


def _create(argv):
    """Drive the real ``hermes kanban create`` parser into ``_cmd_create``."""
    root = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(root.add_subparsers())
    return kc._cmd_create(root.parse_args(["kanban", "create", *argv]))


def _tasks():
    with kbc.connect_closing() as conn:
        return list(kb.list_tasks(conn))


# ---------------------------------------------------------------------------
# (a) create-time refusal — the real case: skill only under `default`
# ---------------------------------------------------------------------------

def test_create_refuses_skill_installed_only_under_default(hermes_root, capsys):
    _install_skill(hermes_root, SKILL)  # default profile's tree, NOT profiles/dev

    rc = _create(["repro", "--assignee", "dev", "--skill", SKILL])

    err = capsys.readouterr().err
    assert rc == 2, "creation must fail closed, not create a card that crashes its worker"
    assert SKILL in err and "'dev'" in err
    assert "per-profile" in err
    assert str(hermes_root / "profiles" / "dev" / "skills") in err
    assert _tasks() == [], "no card may be created when its skill cannot be loaded"


def test_create_refusal_names_every_missing_skill(hermes_root, capsys):
    _install_skill(hermes_root / "profiles" / "dev", OTHER_SKILL)

    rc = _create(["repro", "--assignee", "dev", "--skill", OTHER_SKILL, "--skill", SKILL])

    err = capsys.readouterr().err
    assert rc == 2
    assert SKILL in err
    assert OTHER_SKILL not in err, "a skill that resolves must not be blamed"
    assert _tasks() == []


# ---------------------------------------------------------------------------
# (b) the documented, working path keeps working
# ---------------------------------------------------------------------------

def test_create_accepts_skill_installed_on_assignee_profile(hermes_root, capsys):
    _install_skill(hermes_root / "profiles" / "dev", SKILL)
    _install_skill(hermes_root, SKILL)  # a same-named skill under `default` is irrelevant

    assert _create(["probe", "--assignee", "dev", "--skill", SKILL]) == 0
    capsys.readouterr()

    tasks = _tasks()
    assert len(tasks) == 1
    assert tasks[0].skills == [SKILL]


def test_create_accepts_skill_installed_on_default_profile(hermes_root, capsys):
    """Assignee ``default`` resolves against ``<home>/skills`` — the same-profile case."""
    _install_skill(hermes_root, SKILL)

    assert _create(["probe", "--assignee", "default", "--skill", SKILL]) == 0
    capsys.readouterr()

    tasks = _tasks()
    assert len(tasks) == 1
    assert tasks[0].skills == [SKILL]


def test_create_without_skills_is_unaffected(hermes_root, capsys):
    assert _create(["probe", "--assignee", "dev"]) == 0
    capsys.readouterr()
    assert [t.skills for t in _tasks()] == [None]


def test_unknown_assignee_does_not_turn_into_a_skill_error(hermes_root, capsys):
    """An unloadable *profile* is another card's problem: it must not be reported as a skill error."""
    rc = _create(["probe", "--assignee", "no-such-profile", "--skill", SKILL])
    err = capsys.readouterr().err
    assert not (rc == 2 and "not loadable on profile" in err), err


# ---------------------------------------------------------------------------
# (a) same gate through the kanban_create tool
# ---------------------------------------------------------------------------

@pytest.fixture
def worker_env(hermes_root, monkeypatch):
    """A running task on the board so worker-owned tools are usable."""
    monkeypatch.setenv("HERMES_PROFILE", "dev")
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="worker-test", assignee="dev")
        kb.claim_task(conn, tid)
        run_id = kb._current_run_id(conn, tid)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    return tid


def test_tool_create_refuses_unloadable_skill(hermes_root, worker_env):
    from tools import kanban_tools as kt

    _install_skill(hermes_root, SKILL)
    out = json.loads(kt._handle_create({"title": "child", "assignee": "dev", "skills": [SKILL]}))

    assert out.get("ok") is not True
    text = json.dumps(out)
    assert SKILL in text and "'dev'" in text and "per-profile" in text
    with kbc.connect_closing() as conn:
        titles = [t.title for t in kb.list_tasks(conn)]
    assert "child" not in titles


def test_tool_create_accepts_loadable_skill(hermes_root, worker_env):
    from tools import kanban_tools as kt

    _install_skill(hermes_root / "profiles" / "dev", SKILL)
    out = json.loads(kt._handle_create({"title": "child", "assignee": "dev", "skills": [SKILL]}))

    assert out["ok"] is True
    with kbc.connect_closing() as conn:
        task = kb.get_task(conn, out["task_id"])
    assert task is not None
    assert task.skills == [SKILL]


# ---------------------------------------------------------------------------
# (c) run-time: fail closed, but say which skill and book the reason
# ---------------------------------------------------------------------------

class _Agent:
    """Refuses to reach the model: a card with an unloadable skill must never start a turn."""

    session_id = "local-0123456789abcdef"

    def run_conversation(self, *_args, **_kwargs):  # pragma: no cover - asserted not to run
        raise AssertionError("the model must not be called when a forced skill is unavailable")


def _bound_run(tmp_path, monkeypatch, *, skills, home):
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    path = kb.kanban_db_path()
    with kbc.connect_closing(path) as conn:
        task_id = kb.create_task(conn, title="probe", assignee="dev", skills=skills)
        task = kb.claim_task(conn, task_id, claimer="host:owner")
        assert task is not None
        context = {"db": str(path), "task_id": task_id, "run_id": task.current_run_id,
                   "claim_lock": task.claim_lock, "skills": list(skills), "context": "",
                   "goal_mode": False}
        with kb.write_txn(conn):
            kb._append_event(conn, task_id, "worker_bound",
                             {"pid": os.getpid(), "claim_lock": task.claim_lock},
                             run_id=task.current_run_id)
    return path, context


def test_run_time_missing_skill_names_it_books_rc1_and_reaches_last_failure_error(hermes_root, monkeypatch):
    """Skill removed after creation: the run fails closed, but the log line and the board both say
    which skill is unavailable on which profile — never a bare rc=1."""
    from gateway import session_kanban
    from hermes_cli import kanban_db_dispatch as kbd

    path, context = _bound_run(hermes_root, monkeypatch, skills=[SKILL], home=hermes_root / "profiles" / "dev")
    frame = {"policy": {"kanban_json": json.dumps(context)}}

    with pytest.raises(ValueError) as caught:
        session_kanban._run_worker_turns(_Agent(), frame, [])

    message = str(caught.value)
    assert "kanban_skills_unavailable" in message
    assert SKILL in message and "'dev'" in message

    result = session_kanban.worker_result(path, context)
    assert result["exit_code"] == 1, "fail-closed exit code is unchanged"
    assert SKILL in result["last_output"] and "'dev'" in result["last_output"]

    # The worker client prints last_output into the per-task log; the crash sweep quotes that log
    # into last_failure_error, so the operator sees the cause instead of "Agent crash".
    log_path = kb.worker_log_path(context["task_id"])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(f"Session: {context['task_id']}\n{result['last_output']}\n"
                        "[kanban-worker-exit] rc=1\n", encoding="utf-8")

    dead = kbd._classify_dead_worker(os.getpid(), context["claim_lock"], 1, task_id=context["task_id"])
    assert "kanban_skills_unavailable" in dead.error_text and SKILL in dead.error_text

    with kbc.connect_closing(path) as conn:
        kbd._record_task_failure(conn, context["task_id"], dead.error_text, outcome="crashed")
    with kbc.connect_closing(path) as conn:
        stored = kb.get_task(conn, context["task_id"])
    assert stored is not None
    assert SKILL in (stored.last_failure_error or "")
    assert "per-profile" in (stored.last_failure_error or "")


def test_run_time_message_names_the_default_profile_for_the_default_home(hermes_root, monkeypatch):
    from hermes_cli.kanban_skill_validation import run_time_unavailable_message

    msg = run_time_unavailable_message([SKILL], home=hermes_root)
    assert "'default'" in msg and SKILL in msg


def test_block_diagnostics_blame_the_skill_not_the_agent(hermes_root):
    from hermes_cli import kanban_diagnostics as kd

    text = ("pid 42 exited with code 1 Worker's last output: "
            "'kanban_skills_unavailable: skill(s) \\'kanban-stuck-run-triage\\' not loadable on "
            "profile \\'dev\\' — the card requested it and a worker must not run without it.'")
    task = {"id": "t_x", "status": "blocked", "consecutive_failures": 2, "assignee": "dev",
            "last_failure_error": text}
    runs = [{"id": 2, "outcome": "crashed", "error": text, "status": "crashed"}]

    diags = kd._rule_repeated_failures(task, [], runs, 0.0,
                                       {"failure_threshold": 2, "failure_limit": 2})
    assert diags, "a blocked card must still raise a diagnostic"
    assert "cannot load" in diags[0].title and "dev" in diags[0].title
    assert "Agent crashed" not in diags[0].title
    assert diags[0].data["skill_unavailable"]

    crashes = kd._rule_repeated_crashes(task, [], runs * 2, 0.0, {"failure_threshold": 3})
    assert crashes and "cannot load" in crashes[0].title
