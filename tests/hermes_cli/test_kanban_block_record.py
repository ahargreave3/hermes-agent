"""A blocked card states what stopped it and what unblocks it.

The board complaint: six blocked cards whose text was a dispatcher CATEGORY
("Agent crash x2", "managed worker lost") with the cause in a worker log and no
"do this next" line. These tests pin the block RECORD (``block_cause`` /
``block_reason`` / ``block_resolution``), the classifier that fills it from a
failed attempt, and the renderer every surface reads.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_block_cause as kbc_block
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban as kanban_cli
from tools import kanban_tools


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


# --- the classifier -------------------------------------------------------

@pytest.mark.parametrize(
    ("error", "log", "cause"),
    [
        ("managed worker lost: managed_worker_failed",
         "Traceback (most recent call last):\nValueError: kanban_skills_unavailable",
         kbc_block.CAUSE_SKILL_UNAVAILABLE),
        ("terminal provider error: 401 unauthorized", "", kbc_block.CAUSE_PROVIDER_AUTH),
        ("workspace: task has workspace_kind=worktree but no workspace_path, and board "
         "'default' has no default_workdir set", "", kbc_block.CAUSE_WORKSPACE_RESOLUTION),
        ("model returned an empty response after retries", "", kbc_block.CAUSE_MODEL_CALL_EMPTY),
    ],
)
def test_classify_each_cause_class(error, log, cause):
    diagnosis = kbc_block.classify_failure(
        error_text=error, log_tail=log, assignee="dev", task_id="t_x",
    )
    assert diagnosis.cause == cause
    assert diagnosis.reason and diagnosis.resolution
    assert "`hermes kanban unblock t_x`" in diagnosis.resolution


def test_classifier_reads_the_worker_log_not_just_the_category():
    """"managed worker lost" is the category; the log tail holds the cause."""
    diagnosis = kbc_block.classify_failure(
        error_text="managed worker lost: managed_worker_failed",
        log_tail="ValueError: kanban_skills_unavailable",
        assignee="dev", task_id="t_a29bf4a2",
    )
    assert diagnosis.cause == kbc_block.CAUSE_SKILL_UNAVAILABLE
    assert "kanban_skills_unavailable" in diagnosis.reason
    assert "install it in the dev profile" in diagnosis.resolution


def test_profile_log_skill_crash_wins_over_an_unrelated_mcp_401():
    """The reviewer profile log holds BOTH the crash and a fullenrich MCP 401.

    Only the crash is this card's cause: a silent MCP server must not turn a
    skill crash into a "provider auth" card.
    """
    log = (
        "[pid 20984] Failed to connect to MCP server 'fullenrich': Streamable HTTP connect failed "
        "(HTTP 401 from POST https://mcp.fullenrich.com/mcp: unauthorized)\n"
        "[pid 20984] managed worker failed\n"
        "[pid 20984] Traceback (most recent call last):\n"
        "[pid 20984] gateway.session_kanban.KanbanSkillsUnavailable: "
        "skill 'sdlc-review' not loadable on profile 'reviewer'\n"
    )
    diagnosis = kbc_block.classify_failure(
        error_text="Agent crash x2 / pid 20984 exited with code 1 [managed worker lost]",
        log_tail=log, assignee="reviewer", task_id="t_a29bf4a4",
    )
    assert diagnosis.cause == kbc_block.CAUSE_SKILL_UNAVAILABLE
    assert "sdlc-review" in diagnosis.reason
    assert "install it in the reviewer profile" in diagnosis.resolution


def test_unrelated_mcp_401_alone_is_not_a_provider_auth_failure():
    diagnosis = kbc_block.classify_failure(
        error_text="managed worker lost: managed_worker_failed",
        log_tail="[pid 1] Failed to connect to MCP server 'fullenrich': HTTP 401 unauthorized",
        assignee="reviewer", task_id="t_z",
    )
    assert diagnosis.cause == kbc_block.CAUSE_UNKNOWN


def test_workspace_class_carries_the_set_default_workdir_fix():
    diagnosis = kbc_block.classify_failure(
        error_text="workspace: task has workspace_kind=worktree but no workspace_path",
        assignee="dev", task_id="t_c9387fcb",
    )
    assert diagnosis.cause == kbc_block.CAUSE_WORKSPACE_RESOLUTION
    assert "hermes kanban boards set-default-workdir <repo>" in diagnosis.resolution


def test_unclassifiable_failure_says_unknown_and_names_the_log_command():
    diagnosis = kbc_block.classify_failure(
        error_text="segfault", assignee="dev", task_id="t_z",
    )
    assert diagnosis.cause == kbc_block.CAUSE_UNKNOWN
    assert "hermes kanban log t_z" in diagnosis.resolution


# --- the record on the card ----------------------------------------------

def test_block_task_persists_reason_and_resolution(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="needs a call", assignee="dev")
        assert kb.block_task(
            conn, tid, reason="SQLite handle policy is unresolved", kind="needs_input",
            resolution="Andrew answers yes/no on the card, then unblock it",
            cause=kbc_block.CAUSE_UNKNOWN,
        )
        task = kb.get_task(conn, tid)
        assert task.block_kind == "needs_input"
        assert task.block_reason == "SQLite handle policy is unresolved"
        assert task.block_resolution == "Andrew answers yes/no on the card, then unblock it"
        assert task.block_cause == kbc_block.CAUSE_UNKNOWN


def test_block_task_rejects_an_unknown_cause(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="x", assignee="dev")
        with pytest.raises(ValueError):
            kb.block_task(conn, tid, reason="x", kind="needs_input", cause="not-a-cause")


def test_legacy_card_with_null_resolution_renders_no_resolution_recorded(kanban_home):
    """The six existing cards predate the record: never an empty row."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="legacy", assignee="dev")
        assert kb.block_task(conn, tid, reason="waiting on a human", kind="transient")
        task = kb.get_task(conn, tid)
        assert task.block_resolution is None
        view = kbc_block.block_view(
            task_id=tid, block_cause=task.block_cause, block_reason=task.block_reason,
            block_resolution=task.block_resolution, error_text=task.last_failure_error,
            assignee=task.assignee,
        )
    assert view.reason == "waiting on a human"
    assert view.resolution == kbc_block.NO_RESOLUTION


def test_legacy_escalation_reason_renders_the_question_first():
    question = ("Should Phase 7 rename the tasks table while the gateway holds "
                "SQLite handles, yes or no?")
    view = kbc_block.block_view(
        task_id="t_c116ae15",
        last_block_reason=f"escalated to andrew: {question}",
        error_text=None,
    )
    assert view.reason == question
    assert "andrew answers" in view.resolution
    assert "hermes kanban unblock t_c116ae15" in view.resolution


def test_block_view_never_returns_an_empty_resolution():
    view = kbc_block.block_view(task_id="t_none")
    assert view.reason
    assert view.resolution == kbc_block.NO_RESOLUTION


# --- the dispatcher classifies before it parks ----------------------------

def test_breaker_stores_the_classified_cause_from_the_worker_log(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="crashes on skills", assignee="dev")
        kb.claim_task(conn, tid)
        log = kb.worker_log_path(tid)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(
            "Traceback (most recent call last):\n"
            "  File \"gateway/session_kanban.py\", line 415, in _load\n"
            "ValueError: kanban_skills_unavailable\n",
            encoding="utf-8",
        )
        assert kbd._record_task_failure(
            conn, tid, "managed worker lost: managed_worker_failed",
            outcome="crashed", force_trip=True,
        )
        task = kb.get_task(conn, tid)
        assert task.status == "blocked"
        assert task.block_cause == kbc_block.CAUSE_SKILL_UNAVAILABLE
        assert "kanban_skills_unavailable" in task.block_reason
        assert "hermes kanban unblock" in task.block_resolution
        assert "Agent crash" not in task.block_reason


def test_breaker_falls_back_to_the_profile_managed_worker_log(kanban_home):
    """The skill-unavailable traceback lives in profiles/<name>/logs/managed-worker.log."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="crashes before first turn", assignee="dev")
        kb.claim_task(conn, tid)
        task_log = kb.worker_log_path(tid)
        task_log.parent.mkdir(parents=True, exist_ok=True)
        task_log.write_text("Session: local-abc\n[kanban-worker-exit] rc=1\n", encoding="utf-8")
        profile_log = kanban_home / "profiles" / "dev" / "logs" / "managed-worker.log"
        profile_log.parent.mkdir(parents=True, exist_ok=True)
        profile_log.write_text(
            "Traceback (most recent call last):\nValueError: kanban_skills_unavailable\n",
            encoding="utf-8",
        )
        assert kbd._record_task_failure(
            conn, tid, "managed worker lost: managed_worker_failed",
            outcome="crashed", force_trip=True,
        )
        task = kb.get_task(conn, tid)
        assert task.block_cause == kbc_block.CAUSE_SKILL_UNAVAILABLE
        assert "kanban_skills_unavailable" in task.block_reason


def test_spawn_failure_workspace_class_is_classified(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="no workdir", assignee="dev")
        kb.claim_task(conn, tid)
        assert kbd._record_task_failure(
            conn, tid,
            "workspace: task has workspace_kind=worktree but no workspace_path, and board "
            "'default' has no default_workdir set",
            outcome="spawn_failed", release_claim=True, end_run=True, force_trip=True,
        )
        task = kb.get_task(conn, tid)
        assert task.block_cause == kbc_block.CAUSE_WORKSPACE_RESOLUTION
        assert "set-default-workdir" in task.block_resolution


# --- the surfaces ---------------------------------------------------------

def test_cli_show_prints_labelled_lines(kanban_home, capsys):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rendered", assignee="dev")
        kb.block_task(
            conn, tid, reason="the credential was revoked", kind="capability",
            resolution="Andrew reissues the token, then unblock it",
            cause=kbc_block.CAUSE_PROVIDER_AUTH,
        )
        task = kb.get_task(conn, tid)
        events = kb.list_events(conn, tid)
        kanban_cli._print_block_record(task, events)
    out = capsys.readouterr().out
    assert "Blocked because: the credential was revoked" in out
    assert "To unblock:      Andrew reissues the token, then unblock it" in out
    assert "cause:           provider_auth" in out


def test_task_dict_exposes_the_record(kanban_home):
    from hermes_cli.kanban_output import _task_to_dict

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="dict", assignee="dev")
        kb.block_task(conn, tid, reason="r", kind="needs_input", resolution="do x")
        row = _task_to_dict(kb.get_task(conn, tid))
    assert row["block_reason"] == "r"
    assert row["block_resolution"] == "do x"


def test_tool_requires_resolution_for_needs_input(kanban_home, monkeypatch):
    monkeypatch.setattr(kanban_tools, "_worker_guard", lambda tool, args: args["task_id"])
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ask", assignee="dev")
        rejected = kanban_tools._handle_block(
            {"task_id": tid, "reason": "SQLite handles", "kind": "needs_input"})
        assert "requires `resolution`" in rejected
        assert kb.get_task(conn, tid).status != "blocked"

        accepted = kanban_tools._handle_block({
            "task_id": tid, "reason": "SQLite handles", "kind": "needs_input",
            "resolution": "Andrew answers yes/no, then unblock it",
        })
        stored = kb.get_task(conn, tid)
        assert stored.block_resolution == "Andrew answers yes/no, then unblock it"
        assert "requires `resolution`" not in accepted


def test_tool_does_not_require_resolution_for_a_dependency_wait(kanban_home, monkeypatch):
    monkeypatch.setattr(kanban_tools, "_worker_guard", lambda tool, args: args["task_id"])
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="parent", assignee="dev")
        tid = kb.create_task(conn, title="child", assignee="dev", parents=[parent])
        kanban_tools._handle_block({"task_id": tid, "reason": "waiting", "kind": "dependency"})
        assert kb.get_task(conn, tid).status == "todo"


# --- the timeout notice no longer says max_runtime=0s ---------------------

def test_timed_out_notice_names_the_real_budget():
    from types import SimpleNamespace
    from tui_gateway.session_notifications import _kb_timed_out

    assert _kb_timed_out(None, {"limit_seconds": 600}, "") == \
        " timed out (max_runtime=600s); will retry"
    budget = _kb_timed_out(None, {"budget_used": 90, "budget_max": 90}, "")
    assert budget == " timed out (iteration budget 90/90); will retry"
    task = SimpleNamespace(last_failure_error="Iteration budget exhausted (90/90)")
    notice = _kb_timed_out(task, {}, "")
    assert "max_runtime=0s" not in notice
    assert "Iteration budget exhausted" in notice
