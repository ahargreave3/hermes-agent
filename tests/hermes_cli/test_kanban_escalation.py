"""Kanban escalation: notify the human, answer-pending notice, no silent close.

Covers the three behaviours the escalation path must guarantee:
delivery is recorded on the card, an undeliverable escalation keeps the card
open and refuses ``kanban_complete``, and a delivered escalation still allows
a normal close once a human answers.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_escalation as esc


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    # Keep the root-home config fallback off the real machine config, or the
    # tests would read the operator's live escalation routes.
    monkeypatch.setattr(esc, "_inherited_config_paths", lambda: [])
    kb.init_db()
    return home


@pytest.fixture
def delivered(monkeypatch):
    """Configure one target route and a hook handler that reports delivery."""
    calls: list[dict] = []

    def fake_hook(payload):
        calls.append(payload)
        return [{
            "delivered": True,
            "platform": "slack",
            "channel": payload["channel"],
            "ts": "1796000000.000100",
            "requester_channel": payload.get("requester_channel"),
            "requester_ts": "1796000000.000200" if payload.get("requester_channel") else None,
        }]

    monkeypatch.setattr(esc, "escalation_channels", lambda: {
        "andrew": {"platform": "slack", "channel": "C_ANDREW"},
        "dev": {"platform": "slack", "channel": "C_DEV"},
    })
    monkeypatch.setattr(esc, "default_target", lambda routes=None: "andrew")
    monkeypatch.setattr(esc, "_invoke_escalation_hook", fake_hook)
    return calls


@pytest.fixture
def running_task(kanban_home):
    conn = kbc.connect()
    tid = kb.create_task(conn, title="needs a decision", assignee="dev",
                         created_by="auto-decomposer")
    assert kb.claim_task(conn, tid) is not None
    run = kb.latest_run(conn, tid)
    assert run is not None
    yield conn, tid, run.id
    conn.close()


def _events(conn, task_id: str, kind: str) -> list[dict]:
    rows = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id",
        (task_id, kind),
    ).fetchall()
    import json

    return [json.loads(r["payload"]) for r in rows if r["payload"]]


def test_escalation_notifies_and_parks_the_card(running_task, delivered):
    conn, tid, run_id = running_task
    evidence = esc.escalate_task(
        conn, tid, question="Ship the rate limiter as-is?",
        target="andrew", expected_run_id=run_id,
    )

    task = kb.get_task(conn, tid)
    assert task.status == "blocked"
    assert task.block_kind == "needs_input"
    assert evidence["channel"] == "C_ANDREW"
    # The human got the notification, with the question and the card id.
    assert delivered[0]["task_id"] == tid
    assert delivered[0]["question"] == "Ship the rate limiter as-is?"
    assert delivered[0]["channel"] == "C_ANDREW"
    # The requesting agent got an in-band answer-pending notice.
    comments = kb.list_comments(conn, tid)
    assert any(c.author == esc.ESCALATION_AUTHOR and "approval or answers are pending" in c.body
               for c in comments)
    # Delivery evidence is durable.
    escalated = _events(conn, tid, esc.ESCALATED_EVENT)
    assert escalated and escalated[-1]["channel"] == "C_ANDREW"
    assert escalated[-1]["notification"]["ts"] == "1796000000.000100"


def test_missing_channel_is_undeliverable_and_blocks_close(running_task, monkeypatch):
    conn, tid, run_id = running_task
    monkeypatch.setattr(esc, "escalation_channels", lambda: {})
    monkeypatch.setattr(esc, "default_target", lambda routes=None: "andrew")

    with pytest.raises(esc.EscalationUndeliverableError) as excinfo:
        esc.escalate_task(conn, tid, question="Approve the schema?", target="andrew",
                          expected_run_id=run_id)
    assert "no notification channel configured" in excinfo.value.reason

    task = kb.get_task(conn, tid)
    assert (task.status, task.block_kind) == ("blocked", "needs_input")
    assert _events(conn, tid, esc.UNDELIVERABLE_EVENT)
    assert any("ESCALATION UNDELIVERABLE" in c.body for c in kb.list_comments(conn, tid))

    # The close path refuses the card until the escalation is delivered.
    with pytest.raises(kb.EscalationPendingError):
        kb.complete_task(conn, tid, summary="done anyway")
    assert kb.get_task(conn, tid).status == "blocked"
    assert _events(conn, tid, esc.COMPLETION_BLOCKED_EVENT)


def test_delivery_failure_without_a_handler_is_undeliverable(running_task, monkeypatch):
    conn, tid, run_id = running_task
    monkeypatch.setattr(esc, "escalation_channels", lambda: {
        "andrew": {"platform": "slack", "channel": "C_ANDREW"},
    })
    monkeypatch.setattr(esc, "default_target", lambda routes=None: "andrew")
    monkeypatch.setattr(esc, "_invoke_escalation_hook", lambda payload: [])

    with pytest.raises(esc.EscalationUndeliverableError):
        esc.escalate_task(conn, tid, question="Approve?", target="andrew",
                          expected_run_id=run_id)
    assert _events(conn, tid, esc.UNDELIVERABLE_EVENT)


def test_delivered_escalation_allows_close_after_answer(running_task, delivered):
    conn, tid, run_id = running_task
    esc.escalate_task(conn, tid, question="Approve?", target="andrew",
                      expected_run_id=run_id)
    assert kb.unblock_task(conn, tid)
    assert kb.claim_task(conn, tid) is not None
    assert kb.complete_task(conn, tid, summary="approved and shipped")
    assert kb.get_task(conn, tid).status == "done"


def test_repeating_the_same_escalation_does_not_repost(running_task, delivered):
    conn, tid, run_id = running_task
    first = esc.escalate_task(conn, tid, question="Approve?", target="andrew",
                              expected_run_id=run_id)
    second = esc.escalate_task(conn, tid, question="Approve?", target="andrew")
    assert second.get("deduplicated") is True
    assert len(delivered) == 1
    assert first["target"] == second["target"]


def test_unknown_target_without_a_default_is_a_request_error(running_task, monkeypatch):
    conn, tid, run_id = running_task
    monkeypatch.setattr(esc, "escalation_channels", lambda: {})
    monkeypatch.setattr(esc, "default_target", lambda routes=None: "")
    with pytest.raises(esc.EscalationError):
        esc.escalate_task(conn, tid, question="Approve?", expected_run_id=run_id)
    # Nothing changed: a malformed request is not an escalation attempt.
    assert kb.get_task(conn, tid).status == "running"


def test_profile_home_inherits_routes_and_default_target(tmp_path, monkeypatch):
    """A worker in a profile home must see the root home's escalation map.

    Profile ``config.yaml`` files carry their own ``kanban:`` block, so the merged
    config answers with the DEFAULT_CONFIG values ({} / ""). Without the root-home
    fallback every worker escalation is undeliverable even though the operator
    configured a channel once.
    """
    from hermes_cli import config as config_mod

    root_cfg = tmp_path / "root" / "config.yaml"
    root_cfg.parent.mkdir(parents=True)
    root_cfg.write_text(
        "kanban:\n"
        "  escalation_channels:\n"
        "    andrew: C0CPRN5GS2V\n"
        "    dev: C0CPRN5GS2V\n"
        "  default_escalation_target: andrew\n"
        "dashboard:\n"
        "  public_url: http://k9.local:8080\n",
        encoding="utf-8",
    )
    # The profile's merged config has the keys but with default empty values.
    monkeypatch.setattr(config_mod, "load_config", lambda: {
        "kanban": {"escalation_channels": {}, "default_escalation_target": ""},
        "dashboard": {"public_url": ""},
    })
    monkeypatch.setattr(esc, "_inherited_config_paths", lambda: [root_cfg])

    assert esc.escalation_channels() == {
        "andrew": {"platform": "slack", "channel": "C0CPRN5GS2V"},
        "dev": {"platform": "slack", "channel": "C0CPRN5GS2V"},
    }
    assert esc.default_target() == "andrew"
    assert esc.dashboard_link("default", "t_abc") == "http://k9.local:8080/kanban"


def test_profile_values_win_over_the_root_home(tmp_path, monkeypatch):
    """A profile that does define its own routes is not overridden."""
    from hermes_cli import config as config_mod

    root_cfg = tmp_path / "root" / "config.yaml"
    root_cfg.parent.mkdir(parents=True)
    root_cfg.write_text(
        "kanban:\n"
        "  escalation_channels:\n"
        "    andrew: C_ROOT\n"
        "  default_escalation_target: andrew\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config_mod, "load_config", lambda: {
        "kanban": {"escalation_channels": {"andrew": "C_PROFILE"},
                   "default_escalation_target": "andrew"},
    })
    monkeypatch.setattr(esc, "_inherited_config_paths", lambda: [root_cfg])

    assert esc.escalation_channels() == {"andrew": {"platform": "slack", "channel": "C_PROFILE"}}
