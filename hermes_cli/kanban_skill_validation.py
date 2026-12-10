"""Create-time validation of a card's forced ``skills`` against its ASSIGNEE profile.

Skills are per-profile: a skill installed under ``default`` (``~/.hermes/skills``) is invisible to
``dev`` (``~/.hermes/profiles/dev/skills``). A card naming a skill its assignee cannot load used to
be created silently and then die at run time (``kanban_skills_unavailable``) with an empty worker
log, so the operator saw an unexplained crash and the circuit breaker blocked the card.

**Authoritative source** for "what can this profile load" is the resolver the worker itself runs at
turn time: ``agent.skill_commands.build_preloaded_skills_prompt`` → ``_load_skill_payload`` →
``tools.skills_tool.skill_view`` → ``tools.skills_tool.skill_search_dirs()`` +
``tools.skills_tool.locate_skill()``, evaluated with ``HERMES_HOME`` pointed at the assignee
profile's home (``hermes_cli.profiles.get_profile_dir``). This module calls that same directory scan
under the same home override, so create-time validation and run-time resolution cannot drift: the
identifier searches exactly the profile's own ``skills/`` tree plus the configured external dirs.

Deliberate limits, all of which the run-time message now reports instead of crashing blankly:

* Full ``skill_view`` is NOT used here — it installs declared ``pm`` tool deps and writes state, so
  a creation check must not call it. Only its resolution step (plus the config disable list) runs.
* ``plugin:skill`` identifiers resolve through a plugin registry, not the path scan, so they are
  passed through unvalidated.
* Platform/environment gates (``skill_matches_platform`` et al.) are applied by ``skill_view`` but
  not here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable

# Stable marker for greps, tests and the board diagnostics: the run-time refusal (and the create-time
# error) both carry it.
SKILL_UNAVAILABLE_MARKER = "kanban_skills_unavailable"


def profile_skills_root(assignee: str | None) -> Path | None:
    """``<assignee profile home>/skills``, or None when the profile/home cannot be resolved.

    An unknown or invalid assignee resolves to None: the dispatcher already refuses to spawn those,
    so skill validation must not turn that into a second, different error.
    """
    name = str(assignee or "").strip()
    if not name:
        return None
    try:
        from hermes_cli.profiles import get_profile_dir
        home = Path(get_profile_dir(name))
    except Exception:
        return None
    if not home.is_dir():
        return None
    return home / "skills"


def resolve_skills_for_profile(assignee: str | None, skills: Iterable[str] | None) -> tuple[list[str], list[str]]:
    """``(resolvable, missing)`` for *skills* exactly as the *assignee* profile would load them.

    No skills, or an unresolvable profile, yields ``([], [])`` — nothing to blame on the caller.
    """
    names = [str(s).strip() for s in (skills or []) if str(s or "").strip()]
    if not names:
        return [], []
    root = profile_skills_root(assignee)
    if root is None:
        return [], []
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from tools.skills_tool import _is_skill_disabled, locate_skill, skill_search_dirs

    resolved: list[str] = []
    missing: list[str] = []
    token = set_hermes_home_override(str(root.parent))
    try:
        for name in names:
            if ":" in name:
                # Plugin-provided ("plugin:skill"): a registry lookup, not a path scan.
                resolved.append(name)
                continue
            try:
                roots, _active = skill_search_dirs()
                error, _skill_dir, skill_md = locate_skill(name, None, roots)
            except Exception:
                error, skill_md = "unresolved", None
            if error is not None or skill_md is None:
                missing.append(name)
                continue
            try:
                if _is_skill_disabled(name, Path(skill_md).parent.name):
                    missing.append(name)
                    continue
            except Exception:
                pass
            resolved.append(name)
    finally:
        reset_hermes_home_override(token)
    return resolved, missing


def unavailable_message(assignee: str, missing: list[str], skills_root: Path | None = None) -> str:
    """One actionable line naming the skill(s) and the profile, and saying why it happened."""
    names = ", ".join(f"'{name}'" for name in missing)
    subject = f"skill {names} is" if len(missing) == 1 else f"skills {names} are"
    where = f" (looked in {skills_root})" if skills_root is not None else ""
    return (
        f"{subject} not loadable on profile '{assignee}'{where}. "
        f"Skills are per-profile: a skill installed under 'default' is invisible to '{assignee}'. "
        f"The worker would fail closed (rc=1) instead of running the card. "
        f"Install it for that profile (skills are read from "
        f"<hermes home>/profiles/{assignee}/skills) or drop --skill."
    )


def check_card_skills(assignee: str | None, skills: Iterable[str] | None) -> str | None:
    """Return the create-time error text, or None when every requested skill resolves.

    Callers refuse creation on a non-None result: a card that asked for a skill must never be
    created to crash later, and it must not silently run without that skill either.
    """
    _resolved, missing = resolve_skills_for_profile(assignee, skills)
    if not missing:
        return None
    return unavailable_message(str(assignee), missing, profile_skills_root(assignee))


def profile_label_for_home(home: Path | str | None = None) -> str:
    """Profile name a HERMES_HOME belongs to (``<root>/profiles/<name>``), else ``default``."""
    try:
        from hermes_constants import get_hermes_home
        path = Path(home if home is not None else get_hermes_home())
    except Exception:
        return "default"
    return path.name if path.parent.name == "profiles" else "default"


def run_time_unavailable_message(missing: list[str], *, home: Path | str | None = None) -> str:
    """The single log line a run produces when the card's skill cannot be loaded on this profile."""
    profile = profile_label_for_home(home)
    root = None
    try:
        from hermes_constants import get_hermes_home
        root = Path(home if home is not None else get_hermes_home()) / "skills"
    except Exception:
        root = None
    names = ", ".join(f"'{name}'" for name in missing)
    where = f" (looked in {root})" if root is not None else ""
    return (
        f"{SKILL_UNAVAILABLE_MARKER}: skill(s) {names} not loadable on profile '{profile}'{where} — "
        f"the card requested it and a worker must not run without it. "
        f"Skills are per-profile; install it for '{profile}' or remove it from the card's skills."
    )
