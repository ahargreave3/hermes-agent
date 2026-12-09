"""Tests for the decomposer module + `hermes kanban decompose` CLI surface.

The auxiliary LLM client is mocked — no network calls. Tests exercise the
prompt plumbing, response parsing, DB writes (via the real DB helper),
and the assignee-fallback logic.
"""

from __future__ import annotations

import json as jsonlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_decompose as decomp


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _fake_aux_response(content: str):
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    return resp


def _mock_client_returning(content: str):
    client = MagicMock()
    client.chat.completions.create = MagicMock(return_value=_fake_aux_response(content))
    return client


def _patch_aux_client(content: str, *, model: str = "test-model"):
    # decompose_task now routes through call_llm (see #35566) — mock it at
    # the source module so task config, extra_body, and retries stay out of
    # unit-test scope.
    return patch(
        "agent.auxiliary_client.call_llm",
        return_value=_fake_aux_response(content),
    )


def _patch_list_profiles(names: list[str]):
    """Pretend the named profiles exist. The decomposer uses
    profiles_mod.list_profiles() to build the roster + valid-set, and
    profiles_mod.profile_exists() to resolve orchestrator/default."""
    from types import SimpleNamespace
    fake_profiles = [
        SimpleNamespace(
            name=n, is_default=(i == 0), description=f"desc for {n}",
            description_auto=False, model="m", provider="p", skill_count=1,
        )
        for i, n in enumerate(names)
    ]
    return [
        patch("hermes_cli.profiles.list_profiles", return_value=fake_profiles),
        patch("hermes_cli.profiles.profile_exists", side_effect=lambda x: x in names),
        patch("hermes_cli.profiles.get_active_profile_name", return_value=names[0] if names else "default"),
    ]


def test_decompose_with_fanout_creates_children(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship a feature", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "test split",
        "tasks": [
            {"title": "research", "body": "look it up", "assignee": "researcher", "parents": []},
            {"title": "build", "body": "code it", "assignee": "engineer", "parents": [0]},
        ],
    })

    patches = _patch_list_profiles(["orchestrator", "researcher", "engineer"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    assert outcome.fanout is True
    assert outcome.child_ids and len(outcome.child_ids) == 2

    with kbc.connect() as conn:
        root = kb.get_task(conn, tid)
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
    assert root.status == "todo"
    assert c0.status == "ready"
    assert c1.status == "todo"
    assert c0.assignee == "researcher"
    assert c1.assignee == "engineer"


def test_decompose_fanout_children_inherit_root_assignee_when_unrouted(kanban_home):
    """Unrouted children fall back to the ROOT task's assignee, not
    the decomposer's active profile (#114294). The active profile here is ``private``
    (an incognito profile with no credentials), so the old fallback spawned
    workers that deadlocked on capability blockers."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship it", assignee="zdr", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "test split",
        "tasks": [
            {"title": "research", "body": "look it up", "assignee": "made_up", "parents": []},
            {"title": "build", "body": "code it", "assignee": None, "parents": [0]},
        ],
    })

    # get_active_profile_name() is mocked to names[0] = "private" — the
    # global default chain would resolve there without kanban.default_assignee.
    patches = _patch_list_profiles(["private", "zdr"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        root = kb.get_task(conn, tid)
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
    assert c0.assignee == "zdr"
    assert c1.assignee == "zdr"
    # Same class for the root: no ``orchestrator_profile`` must not hand the
    # orchestration card to the dispatcher's own (here: incognito) profile.
    assert root.assignee == "zdr"


def test_decompose_explicit_default_assignee_wins_over_root_assignee(kanban_home):
    """An explicitly configured ``kanban.default_assignee`` stays
    authoritative for unroutable children; the root task's assignee only
    fills in when no explicit default is set (explicit config → card
    assignee → active profile)."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="ship it", assignee="engineer", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "test split",
        "tasks": [
            {"title": "research", "body": "look it up", "assignee": "made_up", "parents": []},
            {"title": "build", "body": "code it", "assignee": None, "parents": [0]},
        ],
    })

    patches = _patch_list_profiles(["engineer", "docs", "private"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"default_assignee": "docs"}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        c0 = kb.get_task(conn, outcome.child_ids[0])
        c1 = kb.get_task(conn, outcome.child_ids[1])
    assert c0.assignee == "docs"
    assert c1.assignee == "docs"


def test_decompose_fanout_false_invalid_llm_assignee_uses_default(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="route me safely", triage=True)

    llm_payload = jsonlib.dumps({
        "fanout": False,
        "rationale": "single unit",
        "title": "Tightened title",
        "body": "Route to fallback.",
        "assignee": "made_up",
    })

    patches = _patch_list_profiles(["orchestrator", "fallback"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(llm_payload), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"default_assignee": "fallback"}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        task = kb.get_task(conn, tid)
    assert task is not None
    assert task.assignee == "fallback"


def test_load_routing_falls_back_to_defaults_when_config_unreadable(kanban_home, monkeypatch):
    """decompose_task promises ok=False on expected failures; a config read that raises (missing
    profile home, HomeInitializationError) must not escape _load_routing as an exception."""
    from hermes_cli import config as config_mod

    def _boom():
        raise FileNotFoundError("profile home is gone")

    monkeypatch.setattr(config_mod, "load_config_readonly", _boom)
    routing = decomp._load_routing()
    assert routing.default_assignee == "default" and routing.auto_promote is True


def test_decompose_returns_false_when_task_not_triage(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="x")  # ready, not triage

    patches = _patch_list_profiles(["orchestrator"])
    for p in patches:
        p.start()
    try:
        outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()
    assert outcome.ok is False




# ---------------------------------------------------------------------------
# Human-waiting cards are never decomposed (t_19e0f24f)
# ---------------------------------------------------------------------------


def _triage_with_human_block(conn, title: str = "land the approved fix") -> str:
    """A triage card that carries a human-waiting block record.

    Written straight to the columns because the live route (block twice ->
    escalation) now parks such a card in ``blocked`` instead of ``triage``;
    this is the legacy/hand-moved shape the decomposer still has to refuse.
    """
    tid = kb.create_task(conn, title=title, assignee="dev", triage=True)
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET block_kind = 'needs_input', block_recurrences = 2, "
            "block_reason = 'waiting on Andrew', block_resolution = 'Andrew says go' "
            "WHERE id = ?", (tid,),
        )
    return tid


def test_human_blocked_triage_card_is_not_decomposed(kanban_home):
    """A card waiting on a human is refused BEFORE the aux call, and flagged so
    the caller parks it back in ``blocked``."""
    with kbc.connect() as conn:
        tid = _triage_with_human_block(conn)

    patches = _patch_list_profiles(["orchestrator", "dev"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(jsonlib.dumps({"fanout": True})) as aux:
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok is False
    assert outcome.restore_blocked is True
    assert "needs_input" in outcome.reason
    assert aux.called is False, "no aux LLM call may be spent on a human-waiting card"
    with kbc.connect() as conn:
        assert kb.child_ids(conn, tid) == []
        assert kb.get_task(conn, tid).status == "triage"

        # The dispatcher's recovery: back to blocked, block record intact.
        assert kb.restore_human_blocked(conn, tid, reason=outcome.reason) is True
        restored = kb.get_task(conn, tid)
        assert (restored.status, restored.block_kind) == ("blocked", "needs_input")
        assert restored.block_resolution == "Andrew says go"
        # Idempotent: a second restore is a no-op, not a second status event.
        assert kb.restore_human_blocked(conn, tid) is False


def test_signed_off_card_is_not_decomposed(kanban_home):
    """The release gate reads only ``review``, so a signed-off card must not be
    fanned out from triage (the gate would never see the release again)."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="land the signed-off fix", triage=True)
        conn.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?,?,?,?)",
            (tid, "release-gate", 'signoff: {"by": "reviewer", "sha": "%s"}' % ("a" * 40), 1),
        )

    patches = _patch_list_profiles(["orchestrator"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(jsonlib.dumps({"fanout": True})) as aux:
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok is False and outcome.restore_blocked is True
    assert "release gate" in outcome.reason
    assert aux.called is False


# ---------------------------------------------------------------------------
# Duplicate pre-check (t_d44d56ae vs t_31df0bbc)
# ---------------------------------------------------------------------------


def test_duplicate_child_is_detected_not_minted(kanban_home):
    """A child whose title covers a card already on the board is dropped and
    reported; the rest of the fan-out still lands."""
    with kbc.connect() as conn:
        existing = kb.create_task(conn, title="Re-run full test suite on rebased passclock tree")
        tid = kb.create_task(conn, title="land the passclock fix", triage=True)

    payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "split",
        "tasks": [
            {"title": "Re-run full test suite", "body": "again", "assignee": "dev", "parents": []},
            {"title": "Confirm the landed sha on main", "body": "read main", "assignee": "dev", "parents": [0]},
        ],
    })

    patches = _patch_list_profiles(["orchestrator", "dev"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(payload):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    assert len(outcome.child_ids) == 1, "the duplicate child must not be minted"
    assert len(outcome.skipped_duplicates) == 1
    skipped = outcome.skipped_duplicates[0]
    assert skipped["duplicate_of"] == existing
    assert skipped["title"] == "Re-run full test suite"
    with kbc.connect() as conn:
        sole = kb.get_task(conn, outcome.child_ids[0])
        # Its dropped parent was never created, so nothing gates it; the root is
        # still linked beneath it (that link is what wakes the root), and the
        # substitution is recorded in its body.
        assert kb.parent_ids(conn, sole.id) == []
        assert kb.child_ids(conn, sole.id) == [tid]
        assert existing in sole.body
        comments = [c.body for c in kb.list_comments(conn, tid)]
        assert any("duplicate pre-check" in c and existing in c for c in comments)


def test_declared_supersedes_is_honoured(kanban_home):
    """The model's own duplicate answer is enforced, not just requested."""
    with kbc.connect() as conn:
        existing = kb.create_task(conn, title="Measure the post-landing cron pass")
        tid = kb.create_task(conn, title="land it", triage=True)

    payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "split",
        "tasks": [
            {"title": "Check cron output", "body": "x", "assignee": "dev", "parents": [],
             "supersedes": existing},
            {"title": "Rebase onto main", "body": "y", "assignee": "dev", "parents": []},
        ],
    })

    patches = _patch_list_profiles(["orchestrator", "dev"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(payload):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    assert len(outcome.child_ids) == 1
    assert outcome.skipped_duplicates[0]["duplicate_of"] == existing
    assert outcome.skipped_duplicates[0]["reason"].startswith("model declared")


def test_all_children_duplicates_promotes_the_card_instead_of_freezing_it(kanban_home):
    """No duplicates minted, and the card still moves out of triage with its
    title/body untouched — the freeze in t_19e0f24f came from a root that had
    children and could never be promoted past them."""
    with kbc.connect() as conn:
        kb.create_task(conn, title="Verify post-merge cron pass and passclock presence on main")
        tid = kb.create_task(conn, title="land passclock", body="the original body", triage=True)

    payload = jsonlib.dumps({
        "fanout": True,
        "rationale": "split",
        "tasks": [
            {"title": "Verify post-merge cron pass", "body": "x", "assignee": "dev", "parents": []},
        ],
    })

    patches = _patch_list_profiles(["orchestrator", "dev"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(payload):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    assert outcome.fanout is False and outcome.child_ids is None
    assert len(outcome.skipped_duplicates) == 1
    with kbc.connect() as conn:
        root = kb.get_task(conn, tid)
        # Out of triage with no children at all: nothing of its own can gate it.
        assert root.status == "ready"
        assert kb.child_ids(conn, tid) == []
        assert (root.title, root.body) == ("land passclock", "the original body")
        # …and it can reach the release gate's column without any paperwork.
        assert kb.request_review(conn, tid, summary="approved by Andrew") is True
        assert kb.get_task(conn, tid).status == "review"


def test_prompt_carries_board_and_recent_activity(kanban_home):
    """The pre-check is only possible because the model is shown the board and
    what already happened on the card — assert both reach the prompt."""
    with kbc.connect() as conn:
        other = kb.create_task(conn, title="Measure the post-landing cron pass")
        tid = kb.create_task(conn, title="land it", triage=True)
        conn.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?,?,?,?)",
            (tid, "dev", "already pushed cdf52c68 and requested review", 1),
        )

    seen: dict = {}

    def _capture(*_a, **_kw):
        resp = _fake_aux_response(jsonlib.dumps({"fanout": False, "title": "t", "body": "b"}))
        seen["user"] = (_kw.get("messages") or [{}, {}])[-1].get("content", "")
        return resp

    patches = _patch_list_profiles(["orchestrator", "dev"])
    for p in patches:
        p.start()
    try:
        with patch("agent.auxiliary_client.call_llm", side_effect=_capture):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    prompt = seen["user"]
    assert other in prompt and "Measure the post-landing cron pass" in prompt
    assert "already pushed cdf52c68" in prompt
    assert "Cards already on this board" in prompt


def test_decompose_dedupe_can_be_disabled(kanban_home):
    """``kanban.decompose_dedupe: false`` restores mint-blindly (the escape hatch)."""
    with kbc.connect() as conn:
        kb.create_task(conn, title="Re-run full test suite on rebased tree")
        tid = kb.create_task(conn, title="land it", triage=True)

    payload = jsonlib.dumps({
        "fanout": True, "rationale": "s",
        "tasks": [{"title": "Re-run full test suite", "body": "x", "assignee": "dev", "parents": []}],
    })
    patches = _patch_list_profiles(["orchestrator", "dev"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(payload), patch(
            "hermes_cli.config.load_config_readonly",
            return_value={"kanban": {"decompose_dedupe": False}},
        ):
            outcome = decomp.decompose_task(tid, author="me")
    finally:
        for p in patches:
            p.stop()

    assert outcome.ok, outcome.reason
    assert len(outcome.child_ids) == 1
    assert outcome.skipped_duplicates == []
