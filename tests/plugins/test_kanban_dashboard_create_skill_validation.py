"""Dashboard create resolves a card's forced ``skills`` against the ASSIGNEE profile.

``POST /tasks`` (``plugins/kanban/dashboard/plugin_api.py``) is the fourth creation surface that
takes a ``skills`` list, after ``kanban create``, the ``kanban_create`` tool and ``kanban swarm``.
It used to pass the body straight through to ``kanban_db.create_task``: a card built in the
dashboard UI/REST with a skill its assignee cannot load was accepted and then its worker failed
closed with ``kanban_skills_unavailable`` and a blocked card.

Gates covered here:
(a) an unloadable skill -> 400 naming the skill and the profile, with the ``kanban create`` hint,
    zero cards written and a populated board left untouched;
(b) a resolvable skill -> accepted and the card carries it;
(c) ``assignee`` omitted -> accepted (nothing to resolve the skill against);
(d) ``plugin:skill`` pass-through and a plain create with no skills keep working.

Board import (``POST /boards/import``) stays verbatim: see the card handoff — a whole-board restore
must not be refused because this host happens to lack a skill.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

UNLOADABLE = "ghost-skill"
LOADABLE = "installed-skill"


def _load_plugin_router():
    """Dynamically load plugins/kanban/dashboard/plugin_api.py and return its router."""
    plugin_file = Path(__file__).resolve().parents[2] / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    assert plugin_file.exists(), f"plugin file missing: {plugin_file}"
    spec = importlib.util.spec_from_file_location("hermes_dashboard_plugin_kanban_skills_test", plugin_file)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.router


@pytest.fixture
def hermes_root(tmp_path, monkeypatch):
    """Isolated Hermes root: a `dev` profile holding one skill, a `reviewer` profile holding none."""
    home = tmp_path / ".hermes"
    for name in ("dev", "reviewer"):
        (home / "profiles" / name).mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    _install_skill(home / "profiles" / "dev", LOADABLE)
    return home


@pytest.fixture
def client(hermes_root):
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/api/plugins/kanban")
    return TestClient(app)


def _install_skill(profile_home: Path, name: str) -> Path:
    """A minimal loadable skill under ``<profile home>/skills/devops/<name>/SKILL.md``."""
    skill_dir = Path(profile_home) / "skills" / "devops" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: fixture skill\n---\n\n# {name}\n", encoding="utf-8")
    return skill_dir


def _tasks() -> list:
    with kbc.connect_closing() as conn:
        return list(kb.list_tasks(conn))


def _post(client, **body):
    return client.post("/api/plugins/kanban/tasks", json=body)


def test_unloadable_skill_is_refused_naming_skill_and_profile(client):
    r = _post(client, title="will not run", assignee="dev", skills=[UNLOADABLE])

    assert r.status_code == 400, r.text
    detail = r.json()["detail"]
    assert UNLOADABLE in detail
    assert "'dev'" in detail
    # Same sentence shape as `kanban create`: what happened, why, and how to fix it.
    assert "not loadable on profile" in detail
    assert "Skills are per-profile" in detail
    assert _tasks() == []


def test_refusal_leaves_a_populated_board_unchanged(client):
    existing = _post(client, title="already here", assignee="dev", skills=[LOADABLE]).json()["task"]
    before = [t.id for t in _tasks()]

    r = _post(client, title="refuse me", assignee="dev", skills=[LOADABLE, UNLOADABLE])

    assert r.status_code == 400, r.text
    assert UNLOADABLE in r.json()["detail"]
    assert [t.id for t in _tasks()] == before == [existing["id"]]
    # The pre-existing card still holds its own skill and status.
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, existing["id"]).skills == [LOADABLE]


def test_resolvable_skill_is_accepted_and_stored(client):
    r = _post(client, title="will run", assignee="dev", skills=[LOADABLE])

    assert r.status_code == 200, r.text
    task = r.json()["task"]
    assert task["skills"] == [LOADABLE]
    assert task["assignee"] == "dev"
    assert [t.id for t in _tasks()] == [task["id"]]


def test_unassigned_card_is_accepted_with_skills(client):
    """No assignee means no profile to resolve against: unchanged pass-through."""
    r = _post(client, title="unassigned", skills=[UNLOADABLE])

    assert r.status_code == 200, r.text
    task = r.json()["task"]
    assert task["assignee"] is None
    assert task["skills"] == [UNLOADABLE]


def test_plugin_skill_identifier_passes_through(client):
    """``plugin:skill`` resolves through a plugin registry, not the profile's path scan."""
    r = _post(client, title="plugin skill", assignee="dev", skills=["plugin:anything"])

    assert r.status_code == 200, r.text
    assert r.json()["task"]["skills"] == ["plugin:anything"]


def test_plain_create_without_skills_is_unchanged(client):
    r = _post(client, title="plain", assignee="dev")

    assert r.status_code == 200, r.text
    assert r.json()["task"]["skills"] in (None, [])
