"""`kanban swarm` must validate every forced skill against the profile that will run the card.

Three creation paths set ``skills``: ``kanban create`` (validated), ``kanban_create`` (validated),
and this swarm path. A swarm used to accept a worker skill its own profile cannot load, or a
verifier/synthesizer card whose hardcoded skill (``requesting-code-review`` / ``humanizer``) the
``--verifier`` / ``--synthesizer`` profile cannot load, and only find out at run time: the worker
fails closed with ``kanban_skills_unavailable`` and the operator gets a blocked swarm.

Gates covered here:
(a) a worker spec whose skill is absent from that worker's profile -> refusal naming skill +
    profile, zero cards created (root included);
(b) a verifier profile that cannot load ``requesting-code-review`` -> refusal naming it, zero cards;
(c) a synthesizer profile that cannot load ``humanizer`` -> refusal naming it;
(d) an all-resolvable swarm still creates the full graph, skills included;
(e) the CLI renders the refusal in ``kanban create``'s shape (rc=2, skill + profile + hint);
(f) ``plugin:skill`` pass-through and unknown profiles keep their old behaviour;
(g) ``--verifier-skill`` / ``--synthesizer-skill`` replace the hardcoded names.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_swarm import (
    DEFAULT_SYNTHESIZER_SKILLS,
    DEFAULT_VERIFIER_SKILLS,
    SwarmSkillUnavailable,
    SwarmWorkerSpec,
    create_swarm,
    parse_worker_arg,
)

WORKER_SKILL = "kanban-stuck-run-triage"


@pytest.fixture
def hermes_root(tmp_path, monkeypatch):
    """Isolated Hermes root with the profiles a swarm names, and one initialised board."""
    home = tmp_path / ".hermes"
    for name in ("dev", "reviewer", "writer", "orchestrator"):
        (home / "profiles" / name).mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


def _profile(home: Path, name: str) -> Path:
    return home / "profiles" / name


def _install_skill(profile_home: Path, name: str) -> Path:
    """A minimal loadable skill under ``<profile home>/skills/devops/<name>/SKILL.md``."""
    skill_dir = Path(profile_home) / "skills" / "devops" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: fixture skill\n---\n\n# {name}\n", encoding="utf-8")
    return skill_dir


def _install_forced_defaults(home: Path) -> None:
    """Give the verifier and synthesizer profiles the skills their cards force by default."""
    for name in DEFAULT_VERIFIER_SKILLS:
        _install_skill(_profile(home, "reviewer"), name)
    for name in DEFAULT_SYNTHESIZER_SKILLS:
        _install_skill(_profile(home, "writer"), name)


def _tasks() -> list:
    with kbc.connect_closing() as conn:
        return list(kb.list_tasks(conn))


def _create(workers, *, verifier="reviewer", synthesizer="writer", **kwargs):
    with kbc.connect_closing() as conn:
        return create_swarm(
            conn,
            goal="Collect evidence and decide.",
            workers=workers,
            verifier_assignee=verifier,
            synthesizer_assignee=synthesizer,
            created_by="orchestrator",
            **kwargs,
        )


# ---------------------------------------------------------------------------
# (a) worker spec skill is resolved against THAT worker's profile
# ---------------------------------------------------------------------------

def test_worker_skill_absent_from_its_profile_refuses_whole_swarm(hermes_root):
    _install_forced_defaults(hermes_root)
    _install_skill(_profile(hermes_root, "dev"), WORKER_SKILL)  # a DIFFERENT profile's copy

    with pytest.raises(SwarmSkillUnavailable) as caught:
        _create([
            SwarmWorkerSpec(profile="writer", title="Scan", body="Scan", skills=[WORKER_SKILL]),
        ])

    message = str(caught.value)
    assert WORKER_SKILL in message and "'writer'" in message
    assert "per-profile" in message
    assert _tasks() == [], "a refused swarm must not write its root card"


def test_two_workers_are_each_checked_against_their_own_profile(hermes_root):
    _install_forced_defaults(hermes_root)
    _install_skill(_profile(hermes_root, "dev"), WORKER_SKILL)  # dev can load it, writer cannot

    with pytest.raises(SwarmSkillUnavailable) as caught:
        _create([
            SwarmWorkerSpec(profile="dev", title="Alpha", body="A", skills=[WORKER_SKILL]),
            SwarmWorkerSpec(profile="writer", title="Beta", body="B", skills=[WORKER_SKILL]),
        ])

    message = str(caught.value)
    assert WORKER_SKILL in message and "'writer'" in message
    assert _tasks() == []


# ---------------------------------------------------------------------------
# (b)+(c) the hardcoded verifier / synthesizer skills are checked too
# ---------------------------------------------------------------------------

def test_verifier_profile_that_cannot_load_its_forced_skill_refuses(hermes_root):
    _install_skill(_profile(hermes_root, "writer"), "humanizer")  # verifier profile has nothing

    with pytest.raises(SwarmSkillUnavailable) as caught:
        _create([SwarmWorkerSpec(profile="dev", title="Scan", body="Scan")])

    message = str(caught.value)
    assert "requesting-code-review" in message and "'reviewer'" in message
    assert "per-profile" in message
    assert _tasks() == []


def test_synthesizer_profile_that_cannot_load_its_forced_skill_refuses(hermes_root):
    for name in DEFAULT_VERIFIER_SKILLS:
        _install_skill(_profile(hermes_root, "reviewer"), name)

    with pytest.raises(SwarmSkillUnavailable) as caught:
        _create([SwarmWorkerSpec(profile="dev", title="Scan", body="Scan")])

    message = str(caught.value)
    assert "humanizer" in message and "'writer'" in message
    assert _tasks() == []


# ---------------------------------------------------------------------------
# (d) the working path is unchanged
# ---------------------------------------------------------------------------

def test_all_resolvable_swarm_creates_the_full_graph(hermes_root):
    _install_forced_defaults(hermes_root)
    _install_skill(_profile(hermes_root, "dev"), WORKER_SKILL)

    created = _create([
        SwarmWorkerSpec(profile="dev", title="Scan", body="Scan", skills=[WORKER_SKILL]),
    ])

    with kbc.connect_closing() as conn:
        root = kb.get_task(conn, created.root_id)
        worker = kb.get_task(conn, created.worker_ids[0])
        verifier = kb.get_task(conn, created.verifier_id)
        synthesizer = kb.get_task(conn, created.synthesizer_id)
        verifier_parents = kb.parent_ids(conn, created.verifier_id)

    assert root is not None and root.status == "done"
    assert worker is not None and worker.assignee == "dev" and worker.skills == [WORKER_SKILL]
    assert verifier is not None and verifier.assignee == "reviewer"
    assert verifier.skills == ["requesting-code-review"]
    assert synthesizer is not None and synthesizer.assignee == "writer"
    assert synthesizer.skills == ["humanizer"]
    assert verifier_parents == list(created.worker_ids)


def test_swarm_without_forced_skills_is_unaffected(hermes_root):
    _install_forced_defaults(hermes_root)

    created = _create([SwarmWorkerSpec(profile="dev", title="Scan", body="Scan")])

    with kbc.connect_closing() as conn:
        worker = kb.get_task(conn, created.worker_ids[0])
    assert worker is not None and worker.skills is None


# ---------------------------------------------------------------------------
# (f) pass-through and non-skill failures keep their behaviour
# ---------------------------------------------------------------------------

def test_plugin_skill_identifiers_pass_through_unvalidated(hermes_root):
    """``plugin:skill`` resolves through a plugin registry, not the profile's skills tree."""
    _install_forced_defaults(hermes_root)

    created = _create([
        SwarmWorkerSpec(profile="dev", title="Scan", body="Scan", skills=["plugin:anything"]),
    ])
    assert created.root_id
    with kbc.connect_closing() as conn:
        worker = kb.get_task(conn, created.worker_ids[0])
    assert worker is not None and worker.skills == ["plugin:anything"]


def test_unknown_profile_is_not_reported_as_a_skill_error(hermes_root):
    """An unresolvable profile is the dispatcher's problem, not this check's."""
    _install_forced_defaults(hermes_root)

    created = _create([SwarmWorkerSpec(profile="dev", title="Scan", body="Scan")],
                      verifier="no-such-profile")
    assert created.verifier_id


# ---------------------------------------------------------------------------
# (g) configurable forced skills — the escape hatch for a profile that cannot carry them
# ---------------------------------------------------------------------------

def test_forced_verifier_and_synthesizer_skills_are_configurable(hermes_root):
    """A profile that legitimately cannot load the default name gets an explicit alternative."""
    _install_skill(_profile(hermes_root, "reviewer"), WORKER_SKILL)
    _install_skill(_profile(hermes_root, "writer"), WORKER_SKILL)

    created = _create(
        [SwarmWorkerSpec(profile="dev", title="Scan", body="Scan")],
        verifier_skills=[WORKER_SKILL],
        synthesizer_skills=[WORKER_SKILL],
    )

    with kbc.connect_closing() as conn:
        verifier = kb.get_task(conn, created.verifier_id)
        synthesizer = kb.get_task(conn, created.synthesizer_id)
    assert verifier is not None and verifier.skills == [WORKER_SKILL]
    assert synthesizer is not None and synthesizer.skills == [WORKER_SKILL]


# ---------------------------------------------------------------------------
# (e) the CLI path: same message shape as `kanban create`, rc=2, board untouched
# ---------------------------------------------------------------------------

def _swarm(argv):
    root = argparse.ArgumentParser(prog="hermes")
    kc.build_parser(root.add_subparsers())
    return kc._cmd_swarm(root.parse_args(["kanban", "swarm", *argv]))


def test_cli_refuses_and_names_skill_and_profile(hermes_root, capsys):
    _install_forced_defaults(hermes_root)

    rc = _swarm(["Collect evidence", "--worker", f"dev:Scan:{WORKER_SKILL}",
                 "--verifier", "reviewer", "--synthesizer", "writer"])

    err = capsys.readouterr().err
    assert rc == 2, "a swarm that would die at run time must not be created"
    assert WORKER_SKILL in err and "'dev'" in err
    assert "per-profile" in err
    assert str(_profile(hermes_root, "dev") / "skills") in err
    assert _tasks() == [], "the refusal must leave the board unchanged"


def test_cli_creates_the_full_graph_when_every_skill_resolves(hermes_root, capsys):
    _install_forced_defaults(hermes_root)
    _install_skill(_profile(hermes_root, "dev"), WORKER_SKILL)

    rc = _swarm(["Collect evidence", "--worker", f"dev:Scan:{WORKER_SKILL}",
                 "--verifier", "reviewer", "--synthesizer", "writer"])

    out = capsys.readouterr().out
    assert rc == 0
    assert "Swarm root:" in out and "Workers:" in out and "Verifier:" in out
    assert len(_tasks()) == 4, "root + worker + verifier + synthesizer"


def test_cli_accepts_explicit_forced_skills(hermes_root, capsys):
    _install_skill(_profile(hermes_root, "reviewer"), WORKER_SKILL)
    _install_skill(_profile(hermes_root, "writer"), "humanizer")

    rc = _swarm(["Collect evidence", "--worker", "dev:Scan",
                 "--verifier", "reviewer", "--synthesizer", "writer",
                 "--verifier-skill", WORKER_SKILL])

    assert rc == 0, capsys.readouterr().err.lower()
    with kbc.connect_closing() as conn:
        skills = sorted((t.skills or [""])[0] for t in kb.list_tasks(conn) if t.skills)
    assert skills == sorted(["humanizer", WORKER_SKILL])


def test_worker_arg_parser_still_carries_skills():
    spec = parse_worker_arg(f"dev:Scan:{WORKER_SKILL},github-code-review")
    assert spec.profile == "dev" and spec.title == "Scan"
    assert spec.skills == [WORKER_SKILL, "github-code-review"]
