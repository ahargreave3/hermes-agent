"""What stopped a blocked Kanban card, and what unblocks it.

``block_kind`` answers "which routing bucket" (``needs_input`` / ``capability`` /
``dependency`` / ``transient``). It does not answer the two questions the board's
reader asks: what actually stopped this, and what do I do next. A card that says
"Agent crash x2" leaves the cause in a log file the operator has to know to open.

This module makes the cause and the fix DATA, not prose:

* :data:`BLOCK_CAUSES` — the stable enum stored on ``tasks.block_cause``. A UI can
  switch on it; free text is never the only record.
* :func:`classify_failure` — maps an attempt's error text (plus its worker-log
  tail) onto one of those causes and a one-line fix. The dispatcher runs this
  before it parks a card, so a knowable cause is never reported as "Agent crash".
* :func:`block_view` — the single renderer for a blocked card: stored record
  first, then the legacy fallbacks (the ``blocked`` event of a card parked before
  the record existed, the escalation it carries, the classified failure error).

Wording rules: ``reason`` is one sentence naming what stopped it, ``resolution``
is one sentence naming the exact action and whose it is.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

# Stable enum: persisted on ``tasks.block_cause`` and safe to switch on.
CAUSE_SKILL_UNAVAILABLE = "skill_unavailable"
CAUSE_PROVIDER_AUTH = "provider_auth"
CAUSE_WORKSPACE_RESOLUTION = "workspace_resolution"
CAUSE_MODEL_CALL_EMPTY = "model_call_empty"
CAUSE_UNKNOWN = "unknown"

BLOCK_CAUSES = (
    CAUSE_SKILL_UNAVAILABLE,
    CAUSE_PROVIDER_AUTH,
    CAUSE_WORKSPACE_RESOLUTION,
    CAUSE_MODEL_CALL_EMPTY,
    CAUSE_UNKNOWN,
)

NO_RESOLUTION = "no resolution recorded"

# The legacy escalation block reason ("escalated to <target>: <question>"), which
# buried the ask behind the routing note. Rendering pulls the question forward.
_ESCALATION_RE = re.compile(r"^escalated to (?P<target>[A-Za-z0-9_.-]+):\s*(?P<question>.+)$", re.S)

# ``skill 'sdlc-review' not loadable on profile 'reviewer'`` — the crash names its
# own cause; quote the skill so the operator does not open the profile log.
_SKILL_NAME_RE = re.compile(r"skill ['\"]([^'\"]+)['\"] not loadable", re.I)


@dataclass(frozen=True)
class BlockDiagnosis:
    """A classified failure: the enum, one sentence of cause, one of fix."""

    cause: str
    reason: str
    resolution: str


@dataclass(frozen=True)
class BlockView:
    """What a blocked card renders: "Blocked because" / "To unblock".

    ``recorded`` is False when both lines were derived from the failure error or a
    legacy block event instead of a stored record — the render says so, because
    "derived" is weaker evidence than "the worker recorded this".
    """

    cause: str
    reason: str
    resolution: str
    recorded: bool = False


def _sentence(text: Optional[str], limit: int = 240) -> str:
    """First line of ``text`` as a single sentence, clipped for a board row."""
    head = " ".join((text or "").strip().splitlines()[:1]).strip()
    if not head:
        return ""
    if len(head) > limit:
        head = head[: limit - 1].rstrip() + "…"
    return head


def _rule_matches_text(pattern: re.Pattern[str], text: str) -> bool:
    return bool(pattern.search(text or ""))


# Table order matters: the most specific signature wins (a skill crash's traceback
# may also mention a model). Each row: (cause, signature, reason, resolution).
# ``{who}`` is the bare profile name (commands), ``{profile}`` the same name as a
# noun phrase ("the dev profile"); ``{task_id}`` / ``{detail}`` are filled the same way.
_FailureRule = tuple[str, "re.Pattern[str]", str, str]

_FAILURE_RULES: tuple[_FailureRule, ...] = (
    (
        CAUSE_SKILL_UNAVAILABLE,
        re.compile(r"kanban_?skills?_?unavailable|kanban_skills_unavailable"
                   r"|skill '[^']+' not loadable|could not load (?:the )?skills?"
                   r"|skills? (?:not found|unavailable)", re.I),
        "the worker raised kanban_skills_unavailable before its first turn: "
        "the card's skills could not be loaded in {profile}{skill_detail}",
        "drop the unloadable skill from the card (or install it in {profile}), then "
        "`hermes kanban unblock {task_id}`",
    ),
    (
        CAUSE_WORKSPACE_RESOLUTION,
        re.compile(r"no default_workdir|has workspace_kind=\S+ but no workspace_path", re.I),
        "the card's workspace could not be resolved: {workspace_detail}",
        "run `hermes kanban boards set-default-workdir <repo>` (or recreate the card with "
        "`--workspace worktree:<absolute-repo-path>`), then `hermes kanban unblock {task_id}`",
    ),
    (
        CAUSE_PROVIDER_AUTH,
        re.compile(
            r"terminal provider error|invalid[_ -]?api[_ -]?key|model[_ -]?not[_ -]?found"
            r"|no such model|credential (?:rejected|revoked|invalid)"
            r"|(?:provider|credential|api[_ -]?key|auth)[^\n]{0,80}(?:unauthori[sz]ed|forbidden|\b40[13]\b)",
            re.I,
        ),
        "the provider rejected {profile}'s credential or model: {detail}",
        "fix the credential or model for {profile} (`hermes -p {who} auth`), then "
        "`hermes kanban unblock {task_id}`",
    ),
    (
        CAUSE_MODEL_CALL_EMPTY,
        re.compile(r"empty response|returned an empty response|returned no content"
                   r"|no content after all retries|empty_response", re.I),
        "the model call returned no content: {detail}",
        "check the provider/model health for {profile} (`hermes -p {who} doctor`), then "
        "`hermes kanban unblock {task_id}`",
    ),
)


def classify_failure(
    *,
    error_text: str = "",
    log_tail: str = "",
    assignee: Optional[str] = None,
    task_id: Optional[str] = None,
) -> BlockDiagnosis:
    """Classify one failed attempt into ``(cause, reason, resolution)``.

    ``log_tail`` is the worker's own last output (the per-task worker log): the
    classification the dispatcher observed ("managed worker lost") is the category,
    the traceback in that log is the cause. Both are searched; the error text is
    preferred for the quoted detail because it is what the board already stored.
    """
    haystack = "\n".join(part for part in (error_text, log_tail) if part)
    detail = _detail_line(haystack) or _sentence(error_text)
    who = assignee or ""
    skill_match = _SKILL_NAME_RE.search(haystack)
    fields = {
        "who": who or "<assignee>",
        "profile": f"the {who} profile" if who else "the assignee profile",
        "task_id": task_id or "<id>",
        "detail": detail or "no error text was captured",
        # The skill crash names the offending skill; the reader should not have to
        # open the profile log to learn which one the card asked for.
        "skill_detail": f" (skill {skill_match.group(1)!r} is not loadable)" if skill_match else "",
        # The stored workspace error already carries the "workspace:" tag; the
        # sentence supplies it, so quoting it twice reads as a stutter.
        "workspace_detail": re.sub(r"^workspace:\s*", "", detail, flags=re.I)
        or "no error text was captured",
    }
    for cause, signature, reason, resolution in _FAILURE_RULES:
        if _rule_matches_text(signature, haystack):
            return BlockDiagnosis(cause, reason.format(**fields), resolution.format(**fields))
    if not error_text and not log_tail:
        reason = "the worker stopped without recording an error"
    else:
        reason = f"unclassified failure: {detail or 'no error text was captured'}"
    return BlockDiagnosis(
        CAUSE_UNKNOWN,
        reason,
        f"read `hermes kanban log {fields['task_id']}` for the cause, fix it, then "
        f"`hermes kanban unblock {fields['task_id']}`",
    )


def _detail_line(text: str) -> str:
    """The most specific line: the deepest ``SomeError: message`` shape, else the first."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    for line in reversed(lines):
        if re.match(r"^[A-Za-z_.]*(?:Error|Exception|Unavailable)\b:", line):
            return _sentence(line)
    return _sentence(lines[0])


def _escalation_view(target: str, question: str, task_id: Optional[str]) -> BlockView:
    """An escalation IS the block: the question is the reason, the answer is the fix."""
    unblock = f"`hermes kanban unblock {task_id}`" if task_id else "unblock it"
    return BlockView(
        cause=CAUSE_UNKNOWN,
        reason=_sentence(question),
        resolution=f"{target} answers the question above on this card, then {unblock}",
    )


def block_view(
    *,
    task_id: Optional[str] = None,
    block_cause: Optional[str] = None,
    block_reason: Optional[str] = None,
    block_resolution: Optional[str] = None,
    block_kind: Optional[str] = None,
    error_text: Optional[str] = None,
    log_tail: str = "",
    assignee: Optional[str] = None,
    last_block_reason: Optional[str] = None,
    escalation: Optional[dict[str, Any]] = None,
) -> BlockView:
    """Render a blocked card's "Blocked because" / "To unblock" pair.

    Order: the stored record wins; then a recorded escalation; then the legacy
    ``blocked`` event reason (older cards never persisted a record); then a
    classification of the stored failure error. ``resolution`` is never empty —
    a card with nothing recorded says :data:`NO_RESOLUTION`.
    """
    if block_reason or block_resolution:
        return BlockView(
            cause=block_cause or CAUSE_UNKNOWN,
            reason=_sentence(block_reason) or _sentence(last_block_reason) or NO_RESOLUTION,
            resolution=_sentence(block_resolution) or NO_RESOLUTION,
            recorded=True,
        )

    if escalation and escalation.get("question"):
        view = _escalation_view(
            str(escalation.get("target") or "the target"),
            str(escalation["question"]),
            task_id,
        )
        return BlockView(view.cause, view.reason, view.resolution, recorded=True)

    legacy_reason = (last_block_reason or "").strip()
    if legacy_reason:
        match = _ESCALATION_RE.match(legacy_reason)
        if match:
            view = _escalation_view(match.group("target"), match.group("question"), task_id)
            return BlockView(view.cause, view.reason, view.resolution, recorded=False)
        return BlockView(
            cause=block_cause or CAUSE_UNKNOWN,
            reason=_sentence(legacy_reason),
            resolution=NO_RESOLUTION,
            recorded=False,
        )

    if error_text:
        diagnosis = classify_failure(
            error_text=error_text, log_tail=log_tail, assignee=assignee, task_id=task_id,
        )
        return BlockView(diagnosis.cause, diagnosis.reason, diagnosis.resolution, recorded=False)

    kind_hint = f" ({block_kind})" if block_kind else ""
    return BlockView(
        cause=block_cause or CAUSE_UNKNOWN,
        reason=f"blocked with no reason recorded{kind_hint}",
        resolution=NO_RESOLUTION,
        recorded=False,
    )
