"""First-class Kanban escalation.

Escalation used to be prose: a worker wrote "escalated to Andrew" as the last
line of its completion summary, called ``kanban_complete``, and the card went
``done`` with nobody notified. Nothing parsed the summary and no human ever
saw the question.

This module makes escalation an action with state:

* ``escalate_task`` parks the card ``blocked``/``needs_input`` (via
  ``block_task``, so the run, claim and event bookkeeping stay standard),
  resolves the target human's notification channel from
  ``kanban.escalation_channels``, delivers the notification through the
  ``kanban_task_escalated`` lifecycle hook — the same observer/plugin bus the
  existing Slack transport already registers on — and leaves an answer-pending
  notice as a card comment for the requesting agent.
* The delivery evidence (platform, channel, message ts) is recorded on a
  ``escalated`` task event: that event IS the "notification recorded" proof.
* When no channel is configured, or nothing consuming the hook actually
  delivers, the card is still parked and a ``escalation_undeliverable`` event
  is recorded. ``complete_task`` refuses to close a card whose last escalation
  event is undeliverable (:class:`hermes_cli.kanban_db.EscalationPendingError`),
  so an escalation can never be silently dropped.

No schema migration: escalations live on ``task_events``.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

LOG = logging.getLogger(__name__)

ESCALATED_EVENT = "escalated"
UNDELIVERABLE_EVENT = "escalation_undeliverable"
COMPLETION_BLOCKED_EVENT = "completion_blocked_escalation"
ESCALATION_AUTHOR = "escalation"
DEFAULT_PLATFORM = "slack"

# ``created_by`` values that name a tool, not a desk: an escalation raised by one
# of these is addressed to the card's assignee instead.
_SYNTHETIC_CREATORS = frozenset({
    "auto-decomposer", "dashboard", "desktop", "cli", "cron", "system", "worker",
})


class EscalationError(ValueError):
    """The escalation request is malformed (no question, unknown target, closed card)."""


class EscalationUndeliverableError(ValueError):
    """Nothing could be delivered. The card is parked and must not be closed.

    Recoverable: fix ``kanban.escalation_channels`` (or install/enable the
    ``kanban_task_escalated`` hook), call ``kanban_escalate`` again, then close.
    """

    def __init__(self, task_id: str, reason: str, *, target: Optional[str] = None):
        self.task_id = task_id
        self.reason = reason
        self.target = target
        super().__init__(f"escalation undeliverable for {task_id}: {reason}")


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------

def _normalize(name: Any) -> str:
    return str(name or "").strip().lower()


def _parse_routes(raw: Any) -> dict[str, dict[str, str]]:
    """``{name: {platform, channel}}`` from the ``escalation_channels`` mapping.

    A bare string is a Slack channel id; a mapping may carry ``platform`` and
    ``channel``. Entries without a channel are dropped (and therefore resolve as
    undeliverable rather than silently posting somewhere else).
    """
    routes: dict[str, dict[str, str]] = {}
    if not isinstance(raw, dict):
        return routes
    for key, value in raw.items():
        name = _normalize(key)
        if not name:
            continue
        if isinstance(value, str):
            channel = value.strip()
            platform = DEFAULT_PLATFORM
        elif isinstance(value, dict):
            channel = str(value.get("channel") or "").strip()
            platform = _normalize(value.get("platform")) or DEFAULT_PLATFORM
        else:
            continue
        if channel:
            routes[name] = {"platform": platform, "channel": channel}
    return routes


def _inherited_config_paths() -> list[Path]:
    """Root-home config files a profile home falls back to for escalation routes.

    Workers run in their own profile home, whose ``config.yaml`` rarely repeats
    the channel map. Reading the root home as a fallback keeps one edit enough
    for every agent (same convention as the Slack plugin's ``.env`` fallback).
    """
    from hermes_cli.config import get_config_path

    active: Optional[Path]
    try:
        active = Path(get_config_path()).resolve()
    except Exception:  # pragma: no cover - defensive
        active = None
    candidates: list[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "hermes" / "config.yaml")
    candidates.append(Path.home() / ".hermes" / "config.yaml")
    out: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:  # pragma: no cover - defensive
            resolved = path
        key = str(resolved).lower()
        if key in seen or (active is not None and resolved == active):
            continue
        seen.add(key)
        out.append(path)
    return out


def _config_value(section: str, key: str, default: Any) -> Any:
    """``cfg_get`` on the merged config, falling back to the root home's files.

    A profile home usually has its own ``kanban:`` block, and cfg_get then
    returns the DEFAULT_CONFIG value (``{}`` / ``""``) instead of the operator's
    root-home setting — so without the fallback a worker in ``profiles/dev``
    sees routes but no default target, and every escalation fails as
    undeliverable.
    """
    from hermes_cli.config import cfg_get, load_config, read_user_config_raw

    try:
        value = cfg_get(load_config(), section, key, default=default)
    except Exception as exc:  # pragma: no cover - defensive
        LOG.debug("kanban escalation: load_config failed: %s", exc)
        value = default
    if value:
        return value
    for path in _inherited_config_paths():
        try:
            raw = read_user_config_raw(path)
        except Exception:  # pragma: no cover - defensive
            continue
        inherited = cfg_get(raw, section, key, default=default)
        if inherited:
            return inherited
    return value


def escalation_channels() -> dict[str, dict[str, str]]:
    """Resolved ``{name: {platform, channel}}`` routes for this process."""
    return _parse_routes(_config_value("kanban", "escalation_channels", {}))


def default_target(routes: Optional[dict[str, dict[str, str]]] = None) -> str:
    """``kanban.default_escalation_target``, else the only configured route."""
    explicit = _normalize(_config_value("kanban", "default_escalation_target", ""))
    if explicit:
        return explicit
    routes = escalation_channels() if routes is None else routes
    if len(routes) == 1:
        return next(iter(routes))
    return ""


def dashboard_link(board: Optional[str], task_id: str) -> str:
    """Board URL for the notification, or "" when ``dashboard.public_url`` is unset.

    The Kanban tab is a single page (``/kanban``) with no deep-link parameter, so
    the card is identified by id in the message body, not by a fabricated URL.
    """
    base = str(_config_value("dashboard", "public_url", "") or "").strip()
    if not base.lower().startswith(("http://", "https://")):
        return ""
    return f"{base.rstrip('/')}/kanban"


# ---------------------------------------------------------------------------
# escalation records (task_events)
# ---------------------------------------------------------------------------

def _event_payload(row: Any) -> dict:
    raw = row["payload"] if row is not None else None
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def latest_escalation(conn: Any, task_id: str) -> Optional[dict]:
    """Newest escalation event for the card, with its ``kind``, or ``None``."""
    row = conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id = ? AND kind IN (?, ?) "
        "ORDER BY id DESC LIMIT 1",
        (task_id, ESCALATED_EVENT, UNDELIVERABLE_EVENT),
    ).fetchone()
    if row is None:
        return None
    return {**_event_payload(row), "kind": row["kind"]}


def pending_escalation(conn: Any, task_id: str) -> Optional[dict]:
    """The escalation that is still un-notified, or ``None`` when there is none."""
    latest = latest_escalation(conn, task_id)
    if latest and latest.get("kind") == UNDELIVERABLE_EVENT:
        return latest
    return None


# ---------------------------------------------------------------------------
# delivery
# ---------------------------------------------------------------------------

def _invoke_escalation_hook(payload: dict) -> list[Any]:
    """Single seam over the lifecycle bus so tests can stub delivery."""
    from hermes_cli.lifecycle import invoke_hook

    return invoke_hook("kanban_task_escalated", **payload) or []


def _deliver(payload: dict) -> tuple[Optional[dict], Optional[str]]:
    """``(delivery_result, error)``; delivery_result is a handler's success dict."""
    try:
        results = _invoke_escalation_hook(payload)
    except Exception as exc:  # pragma: no cover - defensive
        LOG.warning("kanban escalation hook failed: %s", exc, exc_info=True)
        return None, f"notification hook raised: {exc}"
    for result in results:
        if isinstance(result, dict) and result.get("delivered"):
            return result, None
    for result in results:
        if isinstance(result, dict) and result.get("error"):
            return None, str(result["error"])
    return None, None


# ---------------------------------------------------------------------------
# card mutation
# ---------------------------------------------------------------------------

def _requester_name(task: Any, explicit: Optional[str]) -> str:
    name = _normalize(explicit)
    if name:
        return name
    creator = _normalize(task.created_by)
    if creator and creator not in _SYNTHETIC_CREATORS:
        return creator
    return _normalize(task.assignee)


def _park_card(conn: Any, task: Any, *, question: str, target: str,
               expected_run_id: Optional[int]) -> None:
    """Park the card ``blocked``/``needs_input`` — the escalation is the block.

    The QUESTION is the block reason and the target's answer is the resolution:
    the 716-character paragraph this used to store ("escalated to andrew: ...")
    buried the ask behind routing context. Context belongs on the notice comment,
    which the escalation already writes.
    """
    from hermes_cli import kanban_db as kb

    if task.status not in ("running", "ready"):
        return  # already parked (retry after fixing config) or not dispatchable
    kb.block_task(
        conn, task.id, reason=question, kind="needs_input",
        resolution=f"{target} answers this question on the card, then `hermes kanban unblock {task.id}`",
        expected_run_id=expected_run_id,
    )


def _notice_body(task: Any, question: str, target: str, delivered: dict,
                 link: str, requester: str) -> str:
    sent_to = f"{delivered.get('platform') or DEFAULT_PLATFORM} {delivered.get('channel') or '?'}"
    if delivered.get("ts"):
        sent_to += f" (ts {delivered['ts']})"
    lines = [
        f"Escalation to {target} — approval or answers are pending.",
        f"Question: {question}",
        f"Notification delivered to {sent_to}.",
    ]
    if delivered.get("requester_ts"):
        lines.append(
            f"Requester notice delivered to {delivered.get('requester_channel') or '?'} "
            f"(ts {delivered['requester_ts']})."
        )
    if requester:
        lines.append(f"Requesting agent: {requester}. Do not complete this card until {target} answers.")
    else:
        lines.append(f"Do not complete this card until {target} answers.")
    if link:
        lines.append(f"Board: {link}")
    lines.append(f"Locate: hermes kanban show {task.id}")
    return "\n".join(lines)


def _record_undeliverable(conn: Any, task: Any, *, question: str, target: str,
                          reason: str, requester: str, link: str,
                          run_id: Optional[int]) -> None:
    from hermes_cli import kanban_db as kb

    payload = {
        "target": target,
        "question": question,
        "reason": reason,
        "requester": requester or None,
        "link": link or None,
        "at": int(time.time()),
    }
    with kb.write_txn(conn):
        kb._append_event(conn, task.id, UNDELIVERABLE_EVENT, payload, run_id=run_id)
    body = "\n".join([
        f"ESCALATION UNDELIVERABLE — {reason}",
        f"Question: {question}",
        "The card is parked blocked (needs_input) and kanban_complete refuses to close it "
        "until the escalation is delivered. Fix the channel configuration, then call "
        "kanban_escalate again.",
        (f"Locate: hermes kanban show {task.id}"),
    ])
    kb.add_comment(conn, task.id, ESCALATION_AUTHOR, body)


def escalate_task(
    conn: Any,
    task_id: str,
    *,
    question: str,
    target: Optional[str] = None,
    requester: Optional[str] = None,
    expected_run_id: Optional[int] = None,
    board: Optional[str] = None,
) -> dict:
    """Escalate ``task_id`` to a human and return the recorded delivery evidence.

    Raises :class:`EscalationError` for a malformed request (nothing changed) and
    :class:`EscalationUndeliverableError` when the notification could not be
    delivered — in that case the card is already parked blocked and carries an
    ``escalation_undeliverable`` record, so it stays visible instead of closing.
    """
    from hermes_cli import kanban_db as kb

    question = (question or "").strip()
    if not question:
        raise EscalationError(
            "escalation needs a question — the decision, approval, or answer that is pending"
        )

    task = kb.get_task(conn, task_id)
    if task is None:
        raise EscalationError(f"task {task_id} not found")
    if task.status in ("done", "archived"):
        raise EscalationError(f"task {task_id} is {task.status}; nothing left to escalate")

    routes = escalation_channels()
    target_name = _normalize(target) or default_target(routes)
    if not target_name:
        raise EscalationError(
            "escalation needs a target: pass target=<name> or set "
            "kanban.default_escalation_target in config.yaml"
        )
    requester_name = _requester_name(task, requester)
    requester_route = routes.get(requester_name) if requester_name else None
    link = dashboard_link(board, task_id)
    run_id = kb._current_run_id(conn, task_id)
    route = routes.get(target_name)

    if route is None:
        reason = (
            f"no notification channel configured for {target_name!r}: add "
            f"kanban.escalation_channels.{target_name} (platform + channel id) to config.yaml"
        )
        _park_card(conn, task, question=question, target=target_name,
                   expected_run_id=expected_run_id)
        _record_undeliverable(
            conn, task, question=question, target=target_name, reason=reason,
            requester=requester_name, link=link, run_id=run_id,
        )
        raise EscalationUndeliverableError(task_id, reason, target=target_name)

    previous = latest_escalation(conn, task_id)
    if (
        previous
        and previous.get("kind") == ESCALATED_EVENT
        and previous.get("target") == target_name
        and previous.get("question") == question
    ):
        return {**previous, "deduplicated": True}

    _park_card(conn, task, question=question, target=target_name,
               expected_run_id=expected_run_id)

    payload = {
        "task_id": task_id,
        "board": board,
        "title": task.title,
        "assignee": task.assignee,
        "question": question,
        "target": target_name,
        "platform": route["platform"],
        "channel": route["channel"],
        "requester": requester_name or None,
        "requester_platform": (requester_route or {}).get("platform"),
        "requester_channel": (requester_route or {}).get("channel"),
        "link": link or None,
        "run_id": run_id,
    }
    delivered, hook_error = _deliver(payload)
    if not delivered:
        reason = hook_error or (
            "no kanban_task_escalated handler delivered the notification — install/enable a "
            "plugin that provides that hook (kanban-slack-notify does)"
        )
        _record_undeliverable(
            conn, task, question=question, target=target_name, reason=reason,
            requester=requester_name, link=link, run_id=run_id,
        )
        raise EscalationUndeliverableError(task_id, reason, target=target_name)

    evidence = {
        "target": target_name,
        "platform": route["platform"],
        "channel": route["channel"],
        "question": question,
        "notification": {k: v for k, v in delivered.items() if k != "delivered"},
        "requester": requester_name or None,
        "requester_channel": payload["requester_channel"],
        "requester_notified": bool(delivered.get("requester_ts") or delivered.get("requester_channel")),
        "link": link or None,
        "at": int(time.time()),
    }
    with kb.write_txn(conn):
        kb._append_event(conn, task_id, ESCALATED_EVENT, evidence, run_id=run_id)
    kb.add_comment(
        conn, task_id, ESCALATION_AUTHOR,
        _notice_body(task, question, target_name, delivered, link, requester_name),
    )
    return evidence
