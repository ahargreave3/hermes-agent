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

import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence

# Stable enum: persisted on ``tasks.block_cause`` and safe to switch on.
CAUSE_SKILL_UNAVAILABLE = "skill_unavailable"
CAUSE_PROVIDER_AUTH = "provider_auth"
CAUSE_WORKSPACE_RESOLUTION = "workspace_resolution"
CAUSE_MODEL_CALL_EMPTY = "model_call_empty"
# The worker ended its turn without filing a terminal board call (``kanban_complete`` /
# ``kanban_block`` / ``kanban_request_review``). The work may well be finished — only the
# paperwork is missing — which is why the runner quotes the worker's last output onto the
# card instead of discarding the run (see ``kanban_db_dispatch._salvage_clean_exit``).
CAUSE_PROTOCOL_VIOLATION = "protocol_violation"
# The HOST ended the attempt (its gateway generation went away mid-turn). The card did
# nothing wrong, so this cause never spends its failure budget — see
# ``kanban_db_dispatch.INFRA_RESTART_OUTCOME``.
CAUSE_INFRA_RESTART = "infra_restart"
CAUSE_UNKNOWN = "unknown"

BLOCK_CAUSES = (
    CAUSE_INFRA_RESTART,
    CAUSE_SKILL_UNAVAILABLE,
    CAUSE_PROVIDER_AUTH,
    CAUSE_WORKSPACE_RESOLUTION,
    CAUSE_MODEL_CALL_EMPTY,
    CAUSE_PROTOCOL_VIOLATION,
    CAUSE_UNKNOWN,
)

# What unblocks a card the host kept interrupting. It is the same sentence the dispatcher
# persists on the block record, because the reader's next action does not depend on which
# layer wrote it: nothing is broken, so there is nothing to fix.
INFRA_RESTART_RESOLUTION = "unblock and let it run; no code change needed"

NO_RESOLUTION = "no resolution recorded"

# The legacy escalation block reason ("escalated to <target>: <question>"), which
# buried the ask behind the routing note. Rendering pulls the question forward.
_ESCALATION_RE = re.compile(r"^escalated to (?P<target>[A-Za-z0-9_.-]+):\s*(?P<question>.+)$", re.DOTALL)

# ``skill 'sdlc-review' not loadable on profile 'reviewer'`` — the crash names its
# own cause; quote the skill so the operator does not open the profile log.
_SKILL_NAME_RE = re.compile(r"skill ['\"]([^'\"]+)['\"] not loadable", re.IGNORECASE)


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


_SENTENCE_END_RE = re.compile(r"[.!?](?=\s|$)")


def _sentence(text: Optional[str], limit: int = 240) -> str:
    """First line of ``text`` as a single sentence, clipped for a board row.

    A long ask must stay ANSWERABLE: clipping mid-word ("...Approve fast-forwarding
    origin/main 43ac8a1 → 67285f2, open…") hides the decision. Prefer a sentence
    boundary inside the budget, then a word boundary, and only then a hard clip.
    """
    head = " ".join((text or "").strip().splitlines()[:1]).strip()
    if not head or len(head) <= limit:
        return head
    window = head[: limit - 1]
    ends = [match.end() for match in _SENTENCE_END_RE.finditer(window)]
    if ends:
        return window[: ends[-1]].strip()
    cut = window.rfind(" ")
    return (window[:cut] if cut > limit // 2 else window).rstrip(" ,;:") + "…"


def _rule_matches_text(pattern: re.Pattern[str], text: str) -> bool:
    return bool(pattern.search(text or ""))


# Table order matters: the most specific signature wins (a skill crash's traceback
# may also mention a model). Each row: (cause, signature, reason, resolution).
# ``{who}`` is the bare profile name (commands), ``{profile}`` the same name as a
# noun phrase ("the dev profile"); ``{task_id}`` / ``{detail}`` are filled the same way.
_FailureRule = tuple[str, "re.Pattern[str]", str, str]

_FAILURE_RULES: tuple[_FailureRule, ...] = (
    (
        # First: a restart's stored error quotes the killed worker's own output, so any
        # signature below may ALSO match inside it. The host event is the fact; the quoted
        # text is noise. It outranks every worker-side cause.
        CAUSE_INFRA_RESTART,
        re.compile(r"owner admission settled interrupted|host gateway (?:generation )?ended"
                   r"|cause=infra_restart", re.IGNORECASE),
        "the host gateway was restarted while this attempt was running, so the turn was cut "
        "short and the card was charged nothing: {detail}",
        INFRA_RESTART_RESOLUTION,
    ),
    (
        # The RUNNER's own sentence, anchored at line start: a worker's quoted last output
        # follows a `` Worker's last output: `` separator on the same line, so a worker that
        # merely PRINTED this sentence is not classified as one.
        CAUSE_PROTOCOL_VIOLATION,
        re.compile(r"^\s*worker exited cleanly \(rc=0\) without kanban_complete", re.MULTILINE),
        "the worker ended its turn without filing a terminal kanban call, so the card was "
        "left open: {detail}",
        "read the run's last output in the card's comment thread, verify the work it "
        "describes against the branch and files, then file the verdict",
    ),
    (
        CAUSE_SKILL_UNAVAILABLE,
        re.compile(r"kanban_?skills?_?unavailable|kanban_skills_unavailable"
                   r"|skill '[^']+' not loadable|could not load (?:the )?skills?"
                   r"|skills? (?:not found|unavailable)", re.IGNORECASE),
        "the worker raised kanban_skills_unavailable before its first turn: "
        "the card's skills could not be loaded in {profile}{skill_detail}",
        "drop the unloadable skill from the card (or install it in {profile}), then "
        "`hermes kanban unblock {task_id}`",
    ),
    (
        CAUSE_WORKSPACE_RESOLUTION,
        re.compile(r"no default_workdir|has workspace_kind=\S+ but no workspace_path", re.IGNORECASE),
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
            re.IGNORECASE,
        ),
        "the provider rejected {profile}'s credential or model: {detail}",
        "fix the credential or model for {profile} (`hermes -p {who} auth`), then "
        "`hermes kanban unblock {task_id}`",
    ),
    (
        CAUSE_MODEL_CALL_EMPTY,
        re.compile(r"empty response|returned an empty response|returned no content"
                   r"|no content after all retries|empty_response", re.IGNORECASE),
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
        "workspace_detail": re.sub(r"^workspace:\s*", "", detail, flags=re.IGNORECASE)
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


def derived_resolution(
    kind: Optional[str], *, task_id: Optional[str] = None,
    parents: Sequence[str] = (),
) -> str:
    """The one-sentence action that unblocks a card whose writer stated none.

    Every block path funnels through ``kanban_db.block_task``, so deriving here is
    what stops ``hermes kanban block --kind needs_input "…"`` (the CLI, the
    dashboard's drag-to-blocked, the goal-loop callbacks) from parking a card that
    renders ``To unblock: no resolution recorded`` — the dead end this field
    exists to remove.
    """
    unblock = f"`hermes kanban unblock {task_id}`" if task_id else "unblock the card"
    if kind == "dependency":
        wait_for = ", ".join(parents) if parents else "its parent card"
        return (f"nothing to do here: it promotes automatically when {wait_for} finishes "
                f"(a human can {unblock} to stop waiting)")
    if kind == "needs_input":
        return (f"whoever owns the open question in the block reason above answers it on this "
                f"card, then a human runs {unblock}")
    if kind == "capability":
        return (f"an operator grants the missing access or makes the change named in the block "
                f"reason above, then runs {unblock}")
    if kind == "transient":
        return f"the failure clears (or a human retries), then a human runs {unblock}"
    return f"fix the cause named above, then run {unblock}"


_BLOCK_EVENT_KINDS = ("blocked", "block_loop_detected", "gave_up", "escalated")


def _event_payload(event: Any) -> dict[str, Any]:
    """``event.payload`` as a dict, whether the row was replayed from JSON or a dataclass."""
    payload = event.get("payload") if isinstance(event, dict) else getattr(event, "payload", None)
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return {}
    return payload if isinstance(payload, dict) else {}


def block_event_context(
    events: Iterable[Any],
) -> tuple[Optional[str], Optional[dict[str, Any]]]:
    """``(last blocked reason, escalation payload)`` from a card's event log."""
    last_reason: Optional[str] = None
    escalation: Optional[dict[str, Any]] = None
    for event in events or ():
        kind = event.get("kind") if isinstance(event, dict) else getattr(event, "kind", "")
        if kind not in _BLOCK_EVENT_KINDS:
            continue
        payload = _event_payload(event)
        if payload.get("reason"):
            last_reason = str(payload["reason"])
        if payload.get("question"):
            escalation = payload
    return last_reason, escalation


def block_view_for_task(
    task: Any, events: Iterable[Any] = (), *, board: Optional[str] = None,
    read_log: bool = True,
) -> BlockView:
    """The ONE renderer for a blocked card, shared by the CLI, the dashboard and the tools.

    Reads the stored record first; for a card parked before the record existed it
    falls back to the ``blocked`` event, the escalation it carries, then a
    classification of the stored failure — including the worker log tails the
    operator should not have to know to open (``read_log=False`` skips those file
    reads for a board-wide list).
    """
    last_reason, escalation = block_event_context(events)
    tails: list[str] = []
    needs_tails = read_log and not (task.block_reason or task.block_resolution) and bool(
        task.last_failure_error)
    if needs_tails:
        from hermes_cli import kanban_db as _kbd

        try:
            tails.append(_kbd.read_worker_log(task.id, tail_bytes=4000, board=board) or "")
        except OSError:
            pass
        # A managed-worker crash's traceback lands in the PROFILE's log, not the
        # per-task one; read it only for that explicit error so another turn's
        # traceback cannot be misattributed to this card.
        if "managed worker" in (task.last_failure_error or "").lower():
            from hermes_cli import kanban_db_dispatch as _kbdsp

            tails.append(_kbdsp._managed_worker_log_tail(task.assignee))
    return block_view(
        task_id=task.id, block_cause=task.block_cause, block_reason=task.block_reason,
        block_resolution=task.block_resolution, block_kind=task.block_kind,
        error_text=task.last_failure_error, log_tail="\n".join(part for part in tails if part),
        assignee=task.assignee, last_block_reason=last_reason, escalation=escalation,
    )


def block_view_dict(task: Any, events: Iterable[Any] = (), *, board: Optional[str] = None,
                    read_log: bool = True) -> Optional[dict[str, Any]]:
    """``block_view_for_task`` as the JSON shape every non-text surface ships."""
    view = block_view_for_task(task, events, board=board, read_log=read_log)
    return {
        "cause": view.cause, "reason": view.reason, "resolution": view.resolution,
        "recorded": view.recorded,
    }

