"""Every gateway kanban chat ping carries the card id, its title and a card link.

Andrew's report: dev-channel pings showed only the card id — no title, no way
to open the card. The templates live in the i18n catalog
(``gateway.kanban.ping.*``), the renderer in
``gateway/kanban_watchers_notifier.py``.

Contract pinned here:
- kind ``completed`` reads ``<emoji> <head> — <title>`` / ``Result: …`` / ``Card: <url>``
- every other kind carries the title and a ``Card: <url>`` line too
- the URL carries the card's RESOLVED board slug, never a hardcoded board
- a ping is capped at 400 chars on line boundaries, never mid-URL
- every bundled locale that defines ``gateway.kanban.ping.*`` has the
  ``{title}``/``{card_link}`` placeholders (no locale silently drops the link)
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.i18n import t
from gateway.kanban_watchers_notifier import (
    KANBAN_PING_MAX_CHARS,
    _EVENT_FORMATTERS,
    _cap_ping,
    kanban_card_link,
)

CARD_BASE = "https://agentos.agh.agh3.com/kanban"
TASK_ID = "t_abc123"
TITLE = "Fix the flaky gateway test"

#: kind -> event payload for a renderable instance of that kind.
PAYLOADS: dict[str, dict] = {
    "completed": {"summary": "Tightened the retry loop.\nsecond line of the summary"},
    "review_requested": {"summary": "Handed to reviewer with rendered samples."},
    "changes_requested": {"reason": "name the board", "reviewer": "reviewer", "implementer": "dev"},
    "blocked": {"reason": "needs a decision", "kind": "needs_input"},
    "gave_up": {"failures": 3, "error": "boom"},
    "crashed": {},
    "timed_out": {"limit_seconds": 3600},
    "status": {"status": "running"},
    "block_loop_detected": {"reason": "same cause", "kind": "transient", "recurrences": 2},
}


class _StubEvent:
    def __init__(self, kind: str, payload: dict):
        self.kind = kind
        self.payload = payload


def _notif(*, board: str = "default", title: str = TITLE):
    """Minimal stand-in for ``_KanbanNotification`` — same fields the formatters read."""
    return SimpleNamespace(
        board_tag=f"[{board}] ",
        head=t("gateway.kanban.ping.head", board_tag=f"[{board}] ", assignee_tag="@dev ", task_id=TASK_ID),
        title=title[:120],
        task_id=TASK_ID,
        board_slug=board,
        card_link=kanban_card_link(TASK_ID, board),
        task=SimpleNamespace(status="ready", result=None, assignee="dev", title=title),
    )


def _render(kind: str, *, board: str = "default", payload: dict | None = None, title: str = TITLE) -> str:
    if payload is None:
        payload = PAYLOADS[kind]
    msg, _, _ = _EVENT_FORMATTERS[kind](_StubEvent(kind, payload), _notif(board=board, title=title))
    return _cap_ping(msg)


@pytest.mark.parametrize("kind", sorted(PAYLOADS))
def test_every_ping_kind_carries_title_and_card_link(kind):
    text = _render(kind)

    assert TASK_ID in text, text
    assert TITLE in text, f"{kind} ping lost the card title: {text!r}"
    assert f"Card: {CARD_BASE}?task={TASK_ID}&board=default" in text, text
    # Order: id, then title, then the link.
    assert text.index(TASK_ID) < text.index(TITLE) < text.index("Card: "), text
    assert len(text) <= KANBAN_PING_MAX_CHARS, f"{kind} ping over the {KANBAN_PING_MAX_CHARS}-char cap"
    assert text.endswith(f"Card: {CARD_BASE}?task={TASK_ID}&board=default"), text


def test_completed_ping_reads_id_title_result_then_card_line():
    text = _render("completed")

    lines = text.split("\n")
    assert lines[0] == f"✔ [default] @dev Kanban {TASK_ID} — {TITLE}"
    assert lines[1] == "Result: Tightened the retry loop."
    assert lines[2] == f"Card: {CARD_BASE}?task={TASK_ID}&board=default"
    # Continuation lines of a multi-line summary are not smuggled into the ping.
    assert "second line of the summary" not in text


def test_non_default_board_is_resolved_not_hardcoded():
    text = _render("blocked", board="agh3")

    assert "&board=agh3" in text, text
    assert "board=default" not in text
    assert "agh3" in text.split("\n")[0]  # board tag on the head line still matches


def test_cap_ellipsizes_an_overlong_header_but_keeps_the_url_whole():
    link_line = f"Card: {CARD_BASE}?task={TASK_ID}&board=default"
    text = _cap_ping("✔ head — " + ("refactor " * 40) + "\n" + link_line)

    assert len(text) <= KANBAN_PING_MAX_CHARS, len(text)
    assert text.endswith(link_line)
    assert text.split("\n")[0].endswith("…")


def test_cap_drops_whole_lines_and_never_cuts_the_url():
    # Long title (clipped to 120) + long summary (clipped to 200) pushes past the cap.
    text = _render("completed", title="refactor the notifier in a long-winded way " * 4,
                   payload={"summary": "y" * 300})

    assert len(text) <= KANBAN_PING_MAX_CHARS, len(text)
    assert text.endswith(f"Card: {CARD_BASE}?task={TASK_ID}&board=default")
    # The Result: line is either whole or gone — never half a line, never a half URL.
    assert len(text.split("\n")) == 2, text


def test_cap_ping_leaves_a_short_message_untouched():
    msg = "✔ short\nCard: https://example.invalid/card"
    assert _cap_ping(msg) == msg


LOCALES_DIR = Path(__file__).resolve().parents[2] / "locales"
PING_KEYS = (
    "completed", "review_requested", "changes_requested", "triage", "gave_up",
    "timed_out", "timed_out_no_retry", "blocked", "crashed", "status",
)


def _core_locales() -> list[str]:
    import hermes_yaml as yaml

    found = []
    for path in sorted(LOCALES_DIR.glob("*.yaml")):
        catalog = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        ping = ((catalog.get("gateway") or {}).get("kanban") or {}).get("ping")
        if isinstance(ping, dict):
            found.append(path.stem)
    return found


def test_every_locale_defines_the_same_ping_keys():
    """Key-set parity: extending the templates must not leave a locale behind."""
    import hermes_yaml as yaml

    def ping_keys(lang: str) -> set[str]:
        catalog = yaml.safe_load((LOCALES_DIR / f"{lang}.yaml").read_text(encoding="utf-8")) or {}
        return set(((catalog.get("gateway") or {}).get("kanban") or {}).get("ping") or {})

    expected = ping_keys("en")
    assert set(PING_KEYS) <= expected
    for lang in _core_locales():
        assert ping_keys(lang) == expected, f"{lang} ping key set drifted from en"


@pytest.mark.parametrize("lang", _core_locales())
def test_locale_ping_templates_carry_title_and_card_link(lang):
    """Every locale's ping templates keep the placeholders (no KeyError, no lost link)."""
    link = kanban_card_link(TASK_ID, "default")
    for key in PING_KEYS:
        template = t(f"gateway.kanban.ping.{key}", lang=lang)
        assert "{card_link}" in template, f"{lang}/{key} has no {{card_link}}: {template!r}"
        assert "{title}" in template, f"{lang}/{key} has no {{title}}: {template!r}"
    rendered = t(
        "gateway.kanban.ping.blocked", lang=lang,
        head=t("gateway.kanban.ping.head", lang=lang, board_tag="[default] ", assignee_tag="@dev ", task_id=TASK_ID),
        title=TITLE, reason=": why", card_link=link,
    )
    assert TITLE in rendered and link in rendered, f"{lang}: {rendered!r}"
