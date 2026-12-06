"""The review lane's forced skill must survive the Curator pruning the profile's copy.

Regression for the dead review lane: the Curator archived ``sdlc-review`` out of every profile's
library and recorded it in ``.curator_suppressed``, so the bundled-skill sync silently skipped it
on every ``hermes update``. The gateway still force-loads that name for the review lane, preload
fail-closed raised ``ValueError('kanban_skills_unavailable')`` in ~2 s, and every review attempt
died as "Agent crash".

Fixed by resolving the forced name from the INSTALL tree when the profile tree has no copy
(option b): the bundled copy is install-tree truth, the profile copy still wins, and a name the
install does not ship — or one the operator explicitly disabled — still fails closed.
"""

from unittest.mock import patch

from agent.skill_commands import build_preloaded_skills_prompt
from hermes_cli.kanban_review_skill import REVIEW_SKILL, review_lane_fallbacks, review_lane_skills


def _make_skill(skills_dir, name, body="Do the thing.", category=None):
    skill_dir = skills_dir / category / name if category else skills_dir / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Description for {name}.\n---\n\n# {name}\n\n{body}\n",
        encoding="utf-8",
    )
    return skill_dir


class TestReviewLaneSkillName:
    def test_forced_once_and_kept_last(self):
        assert review_lane_skills([]) == [REVIEW_SKILL]
        assert review_lane_skills(None) == [REVIEW_SKILL]
        assert review_lane_skills(["a"]) == ["a", REVIEW_SKILL]
        assert review_lane_skills([REVIEW_SKILL]) == [REVIEW_SKILL]
        assert review_lane_skills(["a", REVIEW_SKILL, "b"]) == ["a", REVIEW_SKILL, "b"]

    def test_only_the_review_skill_may_fall_back(self):
        assert review_lane_fallbacks(["a", REVIEW_SKILL]) == [REVIEW_SKILL]


class TestBundledFallback:
    def test_pruned_review_skill_loads_from_the_install_tree(self, tmp_path):
        """No copy anywhere in the profile tree — the exact state the Curator left behind."""
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            prompt, loaded, missing = build_preloaded_skills_prompt(
                [REVIEW_SKILL], bundled_fallback=review_lane_fallbacks())

        assert (loaded, missing) == ([REVIEW_SKILL], [])
        assert prompt.strip(), "the review lane must carry the bundled guidance, not an empty prompt"

    def test_without_the_fallback_it_still_fails_closed(self, tmp_path):
        """The fail-closed rule is the point: no silent unguided review run."""
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            prompt, loaded, missing = build_preloaded_skills_prompt([REVIEW_SKILL])

        assert (loaded, missing) == ([], [REVIEW_SKILL])
        assert prompt == ""

    def test_profile_copy_wins_over_the_bundled_copy(self, tmp_path):
        """An operator's own copy is the one that loads; the fallback is a second attempt only."""
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            _make_skill(tmp_path, REVIEW_SKILL, body="PROFILE_LOCAL_REVIEW_MARKER")
            prompt, loaded, missing = build_preloaded_skills_prompt(
                [REVIEW_SKILL], bundled_fallback=review_lane_fallbacks())

        assert (loaded, missing) == ([REVIEW_SKILL], [])
        assert "PROFILE_LOCAL_REVIEW_MARKER" in prompt

    def test_a_name_the_install_does_not_ship_stays_missing(self, tmp_path):
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            prompt, loaded, missing = build_preloaded_skills_prompt(
                ["not-a-bundled-skill-4f2a"], bundled_fallback=review_lane_fallbacks())

        assert (loaded, missing) == ([], ["not-a-bundled-skill-4f2a"])
        assert prompt == ""

    def test_operator_disabled_review_skill_never_falls_back(self, tmp_path, monkeypatch):
        """An explicit disable outranks the bundled copy — disabled must stay unloadable."""
        import agent.skill_utils as skill_utils

        monkeypatch.setattr(skill_utils, "get_disabled_skill_names", lambda platform=None: {REVIEW_SKILL})
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            prompt, loaded, missing = build_preloaded_skills_prompt(
                [REVIEW_SKILL], bundled_fallback=review_lane_fallbacks())

        assert (loaded, missing) == ([], [REVIEW_SKILL])
        assert prompt == ""

    def test_card_listed_skill_does_not_gain_the_fallback(self, tmp_path):
        """Only the lane's forced name may fall back; a card's own broken skill keeps failing."""
        with patch("tools.skills_tool.SKILLS_DIR", tmp_path):
            prompt, loaded, missing = build_preloaded_skills_prompt(
                ["card-typo-skill"], bundled_fallback=review_lane_fallbacks())

        assert (loaded, missing) == ([], ["card-typo-skill"])
        assert prompt == ""
