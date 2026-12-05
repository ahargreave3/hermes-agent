"""Escalation through the REAL Slack plugin handler — the seam that failed silently.

``test_kanban_escalation.py`` stubs ``_invoke_escalation_hook``, so it proves the
kernel's own bookkeeping but not the thing that actually broke: a card escalated,
``escalate_task`` found a configured channel, fired ``kanban_task_escalated``, and
**nothing consumed it**. These tests register the on-disk plugin's real
``register()`` / ``handle_escalation`` through the real ``lifecycle.invoke_hook``
bus and stub only the HTTP poster, so a missing/renamed hook, a payload-key drift
between kernel and plugin, or a dropped requester notice all fail here.

Invariants asserted:

* the human's channel receives the card id, the question and who is waiting;
* the requesting agent's channel receives the "approval or answers are pending"
  reply (and is not double-posted when it is the same channel);
* the delivery evidence lands on an ``escalated`` task event, and
  ``kanban_complete`` refuses to close the card without one;
* a missing route or a Slack refusal parks the card and surfaces an error.

The plugin lives outside the repo (root/profile homes, unversioned on disk), so
these tests skip when it is not installed — set ``KANBAN_SLACK_PLUGIN_DIR`` to
point at it explicitly.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_escalation as esc
from hermes_cli import lifecycle, plugins

PLUGIN_NAME = "kanban-slack-notify"

# The plugin under test is the INSTALLED one, and this file deliberately reads it
# (read-only, skipping when absent) — that is the wiring a regression would break.
# Every DB write still lands in the isolated HERMES_HOME from the fixtures.
pytestmark = pytest.mark.allow_real_home_io


def _locate_plugin() -> Path | None:
    candidates: list[Path] = []
    explicit = os.environ.get("KANBAN_SLACK_PLUGIN_DIR")
    if explicit:
        candidates.append(Path(explicit))
    home = os.environ.get("HERMES_HOME")
    if home:
        candidates.append(Path(home) / "plugins" / PLUGIN_NAME)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "hermes" / "plugins" / PLUGIN_NAME)
    candidates.append(Path.home() / ".hermes" / "plugins" / PLUGIN_NAME)
    for path in candidates:
        if (path / "__init__.py").is_file():
            return path
    return None


def _load_plugin(path: Path):
    """Import the on-disk plugin package by path (it is not on sys.path)."""
    pkg = "kanban_slack_notify_under_test"
    spec = importlib.util.spec_from_file_location(
        pkg, path / "__init__.py", submodule_search_locations=[str(path)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[pkg] = module
    spec.loader.exec_module(module)
    notify = importlib.import_module(f"{pkg}.notify")
    return module, notify


class _Ctx:
    """Minimal plugin context: records exactly what ``register()`` asks for."""

    def __init__(self) -> None:
        self.hooks: dict[str, list] = {}

    def register_hook(self, name: str, fn) -> None:
        assert name in plugins.VALID_HOOKS, f"plugin registered an unknown hook {name!r}"
        self.hooks.setdefault(name, []).append(fn)


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(esc, "_inherited_config_paths", lambda: [])
    kb.init_db()
    return home


@pytest.fixture(autouse=True)
def live_hook_bus(monkeypatch):
    """Hooks must actually fire.

    ``lifecycle.invoke_hook`` returns ``[]`` wholesale under safe-worker mode, and
    other suites turn that mode on for the process. A gateway worker or an
    operator CLI is not in safe-worker mode, which is the situation under test.
    """
    from agent import safe_worker_policy

    monkeypatch.setattr(safe_worker_policy, "safe_worker_enabled", lambda: False)


@pytest.fixture
def slack_plugin(kanban_home, monkeypatch):
    """The real plugin, registered on the real bus, with only HTTP stubbed."""
    path = _locate_plugin()
    if path is None:
        pytest.skip(f"{PLUGIN_NAME} is not installed; set KANBAN_SLACK_PLUGIN_DIR")

    module, notify = _load_plugin(path)
    ctx = _Ctx()
    module.register(ctx)
    assert "kanban_task_escalated" in ctx.hooks, "plugin did not register the escalation hook"
    assert "kanban_task_completed" in ctx.hooks

    # Real bus, real handler; first-party observers (metrics relay) are noise here.
    monkeypatch.setattr(lifecycle, "_observe", lambda *a, **k: None)

    def dispatch(hook_name: str, **kwargs):
        return [fn(**kwargs) for fn in ctx.hooks.get(hook_name, [])]

    monkeypatch.setattr(plugins, "invoke_hook", dispatch)

    # Only the network call is fake: a token, no real .env, no real Slack.
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test-token")
    monkeypatch.setattr(notify, "_env_files", lambda: [])
    posts: list[tuple[str, str]] = []

    def poster(token: str, channel: str, text: str, timeout: float = 5.0) -> dict:
        assert token == "xoxb-test-token"
        posts.append((channel, text))
        return {"ok": True, "ts": f"17961000{len(posts):02d}.000100"}

    monkeypatch.setattr(notify, "post_slack_message", poster)
    return notify, posts


@pytest.fixture
def routes(monkeypatch):
    def configure(mapping: dict[str, str]) -> None:
        parsed = {name: {"platform": "slack", "channel": ch}
                  for name, ch in mapping.items()}
        monkeypatch.setattr(esc, "escalation_channels", lambda: dict(parsed))
        monkeypatch.setattr(esc, "default_target", lambda routes=None: "andrew")

    return configure


@pytest.fixture
def running_task(kanban_home):
    conn = kbc.connect()
    tid = kb.create_task(conn, title="Ship the rate limiter?", assignee="dev",
                         created_by="corvix")
    assert kb.claim_task(conn, tid) is not None
    run = kb.latest_run(conn, tid)
    assert run is not None
    yield conn, tid, run.id
    conn.close()


def _events(conn, task_id: str, kind: str) -> list[dict]:
    import json

    rows = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id",
        (task_id, kind),
    ).fetchall()
    return [json.loads(r["payload"]) for r in rows if r["payload"]]


def test_escalation_notifies_human_and_requester_via_real_plugin(
    running_task, slack_plugin, routes,
):
    notify, posts = slack_plugin
    conn, tid, run_id = running_task
    routes({"andrew": "C_ANDREW", "corvix": "C_CORVIX", "dev": "C_DEV"})

    evidence = esc.escalate_task(
        conn, tid, question="Ship it without the audit table?",
        target="andrew", expected_run_id=run_id,
    )

    # 1. The human's channel got the question, the card and who is waiting.
    assert len(posts) == 2, posts
    human_channel, human_text = posts[0]
    assert human_channel == "C_ANDREW"
    assert tid in human_text
    assert "Ship it without the audit table?" in human_text
    assert "waiting on *andrew*" in human_text
    assert "Requested by *corvix*" in human_text
    assert ":rotating_light:" in human_text

    # 2. The requesting agent got the approval-pending reply, on its own channel.
    requester_channel, requester_text = posts[1]
    assert requester_channel == "C_CORVIX"
    assert tid in requester_text
    assert "approval or answers are pending" in requester_text
    assert "escalated to *andrew*" in requester_text

    # 3. The card is parked and the delivery (including the requester reply) is
    #    on the card as durable evidence.
    task = kb.get_task(conn, tid)
    assert (task.status, task.block_kind) == ("blocked", "needs_input")
    assert evidence["channel"] == "C_ANDREW"
    assert evidence["notification"]["ts"] == "1796100001.000100"
    assert evidence["requester_channel"] == "C_CORVIX"
    assert evidence["requester_notified"] is True
    assert evidence["notification"]["requester_ts"] == "1796100002.000100"

    escalated = _events(conn, tid, esc.ESCALATED_EVENT)
    assert escalated, "no escalated event: the notification was not recorded"
    assert escalated[-1]["channel"] == "C_ANDREW"
    assert escalated[-1]["notification"]["requester_ts"] == "1796100002.000100"

    notice = [c for c in kb.list_comments(conn, tid) if c.author == esc.ESCALATION_AUTHOR]
    assert notice and "approval or answers are pending" in notice[-1].body
    assert "1796100001.000100" in notice[-1].body

    # 4. Only after the human answers may the card close.
    assert kb.unblock_task(conn, tid)
    assert kb.claim_task(conn, tid) is not None
    assert kb.complete_task(conn, tid, summary="approved, shipped with the audit table")
    assert kb.get_task(conn, tid).status == "done"


def test_requester_notice_is_not_double_posted_to_the_same_channel(
    running_task, slack_plugin, routes,
):
    """andrew and dev both route to #dev: one message, not two."""
    notify, posts = slack_plugin
    conn, tid, run_id = running_task
    routes({"andrew": "C_DEV", "dev": "C_DEV", "corvix": "C_DEV"})

    evidence = esc.escalate_task(conn, tid, question="Approve?", target="andrew",
                                 expected_run_id=run_id)

    assert [channel for channel, _ in posts] == ["C_DEV"]
    assert "Requested by *corvix*" in posts[0][1]
    assert evidence["requester_notified"] is True
    # Coverage is reported against the one message that reached both, not invented.
    assert evidence["requester_channel"] == "C_DEV"
    assert evidence["notification"]["requester_ts"] == evidence["notification"]["ts"]
    assert evidence["notification"]["requester_covered_by"] == "escalation_message"
    assert "Requester notice delivered to C_DEV" in [
        c.body for c in kb.list_comments(conn, tid) if c.author == esc.ESCALATION_AUTHOR
    ][-1]


def test_missing_channel_keeps_the_card_open_and_surfaces_the_error(
    running_task, slack_plugin, routes,
):
    notify, posts = slack_plugin
    conn, tid, run_id = running_task
    routes({})

    with pytest.raises(esc.EscalationUndeliverableError) as excinfo:
        esc.escalate_task(conn, tid, question="Approve the schema?", target="andrew",
                          expected_run_id=run_id)
    assert "no notification channel configured" in excinfo.value.reason
    assert posts == []

    task = kb.get_task(conn, tid)
    assert (task.status, task.block_kind) == ("blocked", "needs_input")
    assert _events(conn, tid, esc.UNDELIVERABLE_EVENT)
    assert any("ESCALATION UNDELIVERABLE" in c.body for c in kb.list_comments(conn, tid))

    with pytest.raises(kb.EscalationPendingError):
        kb.complete_task(conn, tid, summary="done anyway")
    assert kb.get_task(conn, tid).status == "blocked"
    assert _events(conn, tid, esc.COMPLETION_BLOCKED_EVENT)


def test_slack_refusal_keeps_the_card_open(running_task, slack_plugin, routes, monkeypatch):
    """A configured channel is not delivery: Slack saying no must park the card."""
    notify, posts = slack_plugin
    conn, tid, run_id = running_task
    routes({"andrew": "C_ANDREW", "corvix": "C_CORVIX"})

    def refusing(token, channel, text, timeout=5.0):
        raise RuntimeError("chat.postMessage failed: channel_not_found")

    monkeypatch.setattr(notify, "post_slack_message", refusing)

    with pytest.raises(esc.EscalationUndeliverableError) as excinfo:
        esc.escalate_task(conn, tid, question="Approve?", target="andrew",
                          expected_run_id=run_id)
    assert "channel_not_found" in excinfo.value.reason
    assert posts == []
    assert _events(conn, tid, esc.UNDELIVERABLE_EVENT)
    assert not _events(conn, tid, esc.ESCALATED_EVENT)

    with pytest.raises(kb.EscalationPendingError):
        kb.complete_task(conn, tid, summary="done anyway")
    assert kb.get_task(conn, tid).status == "blocked"


def test_kernel_fires_the_hook_name_the_plugin_registers(kanban_home, monkeypatch, routes):
    """Guards the silent class of bug: kernel fires a name nobody consumes."""
    assert "kanban_task_escalated" in plugins.VALID_HOOKS
    seen: list[str] = []

    def recorder(hook_name: str, **kwargs):
        if hook_name != "kanban_task_escalated":
            return []
        seen.append(hook_name)
        return [{"delivered": True, "platform": "slack", "channel": kwargs.get("channel"),
                 "ts": "1796100009.000100"}]

    monkeypatch.setattr(plugins, "invoke_hook", recorder)
    routes({"andrew": "C_ANDREW"})

    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="hook name", assignee="dev", created_by="dev")
        assert kb.claim_task(conn, tid) is not None
        esc.escalate_task(conn, tid, question="Approve?")
    finally:
        conn.close()

    assert seen == ["kanban_task_escalated"]
