"""The Kanban review lane's forced skill, and where it is allowed to resolve from.

The review lane force-loads ONE review skill so a reviewer that asked for review always gets
review guidance, even when the card carries no skills of its own. That name is a *bundled*
skill: the install tree ships it (`skills/devops/sdlc-review`), while a profile's skills tree is
the operator's own library that the Curator maintains — and the Curator pruned `sdlc-review`
from every K9 profile, which killed every review run at preload.

So the forced name resolves from the profile tree FIRST (an operator copy, or a profile skill of
the same name, wins) and from the install tree SECOND (see
``agent.skill_commands._load_bundled_skill_payload``). A name neither tree carries still fails
closed: the lane never runs unguided.

One name, one place — the dispatcher and the managed worker both take it from here so the two
force-add sites cannot drift apart.
"""

# The review skill Hermes ships. Bundled, so it is install-tree truth, not a profile fact.
REVIEW_SKILL = "sdlc-review"


def review_lane_skills(skills=None) -> list[str]:
    """*skills* plus the review skill, order-preserving and deduplicated.

    The forced name goes last: a profile that ships its own copy under the same name still
    resolves that copy first (``skill_view`` searches the profile tree before the bundled one).
    """
    return list(dict.fromkeys([*(skills or ()), REVIEW_SKILL]))


def review_lane_fallbacks(skills=None) -> list[str]:
    """The identifiers a review-lane preload may fall back to the install tree for.

    Exactly the review skill: an identifier the *card* listed is the card author's business and
    must keep failing closed when the profile cannot serve it.
    """
    return [REVIEW_SKILL]
