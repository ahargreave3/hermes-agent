"""Kanban decomposer — fan a triage task out into a graph of child tasks.

Invoked by ``hermes kanban decompose [task_id | --all]`` and the gateway
dispatcher's auto-decompose path. Reads the profile roster (with
descriptions), asks the auxiliary LLM for a task graph in JSON, then
atomically creates the children, links them under the root, and flips the
root ``triage -> todo``. The root stays alive as parent of every leaf child so
it wakes back up when the graph completes and its assignee (the orchestrator
profile) can judge completion and add more work.

Mirrors ``kanban_specify`` (lazy aux import, lenient parse, never raises on
expected failures). ``fanout=false`` collapses to the ``specify`` behaviour
(tighten + promote, no children), making ``decompose`` a strict superset.
Unknown assignees are rewritten to ``default_assignee`` — a child NEVER ends
up with ``assignee=None``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Optional

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_graph import decompose_triage_task
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import profiles as profiles_mod
from hermes_cli.kanban_specify import (
    _call_aux, _extract_json_blob, _load_triage_task, _task_prompt_fields, _title_body,
)
from hermes_cli.kanban_specify import _profile_author as _specify_author

logger = logging.getLogger(__name__)


_SYSTEM_PROMPT = """You are the Kanban decomposer for the Hermes Agent board.

A user dropped a rough idea into the Triage column. Your job is to break it
into a small graph of concrete child tasks and route each one to the best-
matching profile from the available roster.

You will be given:
  - The original task title and body
  - What already happened on this card (events, comments, recent runs)
  - The cards already on this board (open, plus recently done)
  - The list of available profiles (each with name + description)
  - The fallback "default_assignee" used when no profile fits

Output a single JSON object with this exact shape:

  {
    "fanout": true,
    "rationale": "<one sentence on why this decomposition>",
    "tasks": [
      {
        "title": "<concrete task title, imperative voice, <= 80 chars>",
        "body":  "<detailed spec for the worker on this child task>",
        "assignee": "<profile name from the roster, or null for default>",
        "parents": [<int>, ...],
        "supersedes": "<existing card id this child would only duplicate, or null>"
      },
      ...
    ]
  }

Rules:
  - "parents" is a list of INDICES (0-based) into this same "tasks" list,
    expressing actual data dependencies. Tasks with no parents run in
    PARALLEL. Tasks with parents wait until every parent completes.
  - Prefer parallelism. If two tasks can be done independently, give
    them no parents so the dispatcher fans them out at once.
  - Use 2-6 tasks for normal work. Don't create 20 tiny tasks. Don't
    cram everything into 1 task.
  - Read "What already happened on this card" FIRST. Do not propose a child
    for work that is already done, already pushed, already tested, or already
    reviewed — that is the single most common failure of this decomposer. If
    the card's remaining work is a decision, an approval, or a wait on a
    person, answer fanout=false: it is not a decomposition problem.
  - Check every child against "Cards already on this board". If an existing
    card (open OR recently done) already covers the same measurement, the same
    push, the same test run or the same review, do NOT propose a second card
    for it: set that child's "supersedes" to the existing card id, or drop the
    child entirely. Two cards for one number is how two different test counts
    ended up on this board.
  - Pick assignees from the roster by matching the task to the profile's
    DESCRIPTION (not just the name). When nothing matches well, use null
    and the system will route to the default_assignee.
  - Each child task body is what a fresh worker will read with no other
    context — be specific about goal, approach, and acceptance criteria.

When the task is genuinely a single unit of work (no useful decomposition),
return:

  {
    "fanout": false,
    "rationale": "<one sentence>",
    "title": "<tightened title>",
    "body":  "<concrete spec for a single worker>",
    "assignee": "<profile name from the roster, or null for default>"
  }

In that case the task stays as one work item, just with a tightened spec and
a concrete assignee. If no profile fits, use null and the system will route to
the default_assignee.

No preamble, no closing remarks, no code fences. Output only the JSON object.
"""


_USER_TEMPLATE = """Task id: {task_id}
Title: {title}
Body:
{body}

What already happened on this card (do not re-propose any of it):
{activity}

Cards already on this board (open, plus recently done):
{board}

Available profiles (assignees you may pick from):
{roster}

Default assignee (used when no profile fits a task): {default_assignee}
"""


_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


@dataclass
class DecomposeOutcome:
    """Result of decomposing a single triage task."""

    task_id: str
    ok: bool
    reason: str = ""
    fanout: bool = False
    child_ids: list[str] | None = None
    new_title: Optional[str] = None
    #: ``True`` when the card is waiting on a human: the caller must put it back
    #: in ``blocked`` (``kb.restore_human_blocked``) instead of decomposing it.
    restore_blocked: bool = False
    #: Candidates the model or the lexical backstop recognised as already on the
    #: board; they were NOT created. ``[{title, duplicate_of, shipped_to}]``.
    skipped_duplicates: list[dict] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Duplicate pre-check
#
# The auto-decomposer twice turned one human-waiting card into a workgraph whose
# children re-did finished work (t_6cc67e89 and t_19e0f24f, 2026-12-08/09). Two
# of those children were the same measurement as a card already open on the
# board (``t_d44d56ae`` vs ``t_31df0bbc``), so "is this already on the board?"
# is a precondition of minting, not a nicety. The board + this card's own recent
# activity go into the prompt so the model can answer it semantically, and
# :func:`_lexical_duplicate` is the deterministic backstop for near-verbatim
# titles, which is what an LLM produces when it re-proposes finished work.
# ---------------------------------------------------------------------------

_DUP_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_DUP_STOPWORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "for", "to", "of", "on", "onto", "in", "into",
    "with", "from", "by", "as", "at", "up", "all", "any", "is", "are", "be", "been",
    "it", "its", "this", "that", "then", "than", "so", "if", "when", "while", "per",
    "via", "must", "should", "will", "was", "were", "has", "have", "had", "not", "no",
})
#: A candidate must match an existing card on at least this many content tokens…
_DUP_MIN_TOKENS = 3
#: …and share at least this fraction of the longer title's tokens.
_DUP_CONTAINMENT = 0.6
#: Only cards finished inside this window count as "already done".
_DUP_DONE_LOOKBACK_S = 7 * 86400
#: Statuses that mean the work is still on the board (open, either side of a gate).
_DUP_OPEN_STATUSES = ("todo", "ready", "running", "review", "blocked", "triage", "scheduled")
_MAX_CANDIDATE_CARDS = 800


def _dup_tokens(text: str) -> frozenset[str]:
    """Content tokens of a title, order- and punctuation-insensitive."""
    return frozenset(
        tok for tok in _DUP_TOKEN_RE.findall((text or "").lower())
        if tok not in _DUP_STOPWORDS
    )


def _lexical_duplicate(title: str, existing: frozenset[str]) -> bool:
    """``title`` says what ``existing`` already says: subset match, enough tokens.

    Containment (not Jaccard) because a re-proposed child usually extends a card
    title with a qualifier — "Re-run full test suite on rebased passclock tree"
    against "Re-run full test suite". A minimum token count keeps one-word
    collisions ("deploy", "verify") from suppressing real children.
    """
    tokens = _dup_tokens(title)
    if len(tokens) < _DUP_MIN_TOKENS or len(existing) < _DUP_MIN_TOKENS:
        return False
    smaller, larger = (tokens, existing) if len(tokens) <= len(existing) else (existing, tokens)
    if not smaller <= larger:
        return False
    return len(smaller) / len(larger) >= _DUP_CONTAINMENT


def _existing_cards(conn, *, exclude_id: str) -> list[dict]:
    """Cards already on the board whose work would collide with a new child.

    Open cards of any status, plus anything ``done`` in the last week: a child
    that re-runs last week's verification is the duplicate class this check
    exists for, and a done card is invisible in the UI.
    """
    import time as _time

    cutoff = int(_time.time()) - _DUP_DONE_LOOKBACK_S
    placeholders = ", ".join("?" for _ in _DUP_OPEN_STATUSES)
    rows = conn.execute(
        f"SELECT id, title, status, completed_at FROM tasks "
        f"WHERE id != ? AND (status IN ({placeholders}) OR (status = 'done' AND "
        f"COALESCE(completed_at, created_at) >= ?)) "
        f"ORDER BY created_at DESC LIMIT {_MAX_CANDIDATE_CARDS}",
        (exclude_id, *_DUP_OPEN_STATUSES, cutoff),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "title": (r["title"] or "").strip(),
            "status": r["status"],
            "tokens": _dup_tokens(r["title"] or ""),
        }
        for r in rows
    ]


def _normalize_supersedes(value: object, existing: list[dict]) -> Optional[str]:
    """A declared ``supersedes`` card id, accepted only if it is really on the board."""
    if not isinstance(value, str) or not value.strip():
        return None
    wanted = value.strip()
    for card in existing:
        if card["id"].lower() == wanted.lower():
            return card["id"]
    return None


def _recent_activity(conn, task_id: str, *, limit: int = 6) -> str:
    """Bounded digest of what already happened on this card, for the prompt.

    This is the half that stops "push the branch" children on a card whose branch
    was pushed an hour ago: the decomposer used to see only title+body, so a
    finished card read like an unfinished idea.
    """
    lines: list[str] = []
    for row in conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id = ? "
        "AND kind IN ('blocked', 'block_loop_detected', 'review_requested', 'completed', "
        "'changes_requested', 'decomposed', 'promoted', 'promoted_manual') "
        "ORDER BY id DESC LIMIT ?", (task_id, limit),
    ).fetchall():
        payload = kb._json_dict(row["payload"])
        detail = " ".join(
            str(payload.get(k)) for k in ("reason", "summary", "status", "source_status")
            if payload.get(k)
        )
        lines.append(f"  - {row['kind']}: {detail[:200]}" if detail else f"  - {row['kind']}")
    for row in conn.execute(
        "SELECT author, substr(body, 1, 240) AS body FROM task_comments "
        "WHERE task_id = ? ORDER BY id DESC LIMIT 3", (task_id,),
    ).fetchall():
        lines.append(f"  - comment by {row['author']}: {(row['body'] or '').strip()[:240]}")
    for row in conn.execute(
        "SELECT status, outcome, COALESCE(summary, '') AS summary FROM task_runs "
        "WHERE task_id = ? ORDER BY id DESC LIMIT 2", (task_id,),
    ).fetchall():
        bits = " ".join(x for x in (row["status"], row["outcome"]) if x)
        lines.append(f"  - run {bits}: {(row['summary'] or '').strip()[:200]}")
    return "\n".join(lines) if lines else "  (nothing recorded yet)"


def _board_listing(existing: list[dict], *, limit: int = 40) -> str:
    """The open board, for the prompt's duplicate check."""
    open_cards = [c for c in existing if c["status"] != "done"]
    done_cards = [c for c in existing if c["status"] == "done"]
    out: list[str] = []
    for card in open_cards[:limit]:
        out.append(f"  - {card['id']} [{card['status']}] {card['title'][:160]}")
    if done_cards:
        out.append("  Recently done (do not re-propose this work):")
        for card in done_cards[:limit]:
            out.append(f"  - {card['id']} [done] {card['title'][:160]}")
    return "\n".join(out) if out else "  (board is empty)"


def _profile_author() -> str:
    """Mirror of ``hermes_cli.kanban._profile_author``."""
    return _specify_author("decomposer")


def _resolve_profile_from_cfg(cfg: dict, key: str, *, fallback: Optional[str] = None) -> str:
    """``kanban.<key>`` if it names an existing profile, else ``fallback``
    (the root task's own assignee) if that does, else the active default
    profile — so a task is never stranded for lack of an owner.
    ``orchestrator_profile`` owns the root after fan-out; ``default_assignee``
    catches children the decomposer can't route.

    The root's assignee sits before the active profile because the decomposer
    runs inside whatever profile hosts the dispatcher — an operator's
    credential-less incognito profile, say — and that profile must never
    silently become the owner of work the card was assigned away from (#114294).
    """
    kanban_cfg = cfg.get("kanban", {}) if isinstance(cfg, dict) else {}
    explicit = (kanban_cfg.get(key) or "").strip()
    for candidate in (explicit, (fallback or "").strip()):
        if candidate:
            try:
                if profiles_mod.profile_exists(candidate):
                    return candidate
            except Exception:
                pass
    try:
        return profiles_mod.get_active_profile_name() or "default"
    except Exception:
        return "default"


def _build_roster() -> tuple[list[dict], set[str]]:
    """``(roster_for_prompt, valid_assignee_names)``; entries are
    ``{name, description, has_description}``."""
    try:
        all_profiles = profiles_mod.list_profiles()
    except Exception as exc:
        logger.warning("decompose: failed to list profiles: %s", exc)
        return [], set()
    roster = []
    for p in all_profiles:
        desc = (p.description or "").strip()
        roster.append({
            "name": p.name,
            "description": desc or f"(no description; profile named {p.name!r})",
            "has_description": bool(desc),
        })
    return roster, {p.name for p in all_profiles}


def _format_roster(roster: list[dict]) -> str:
    if not roster:
        return "  (no profiles installed — decomposer cannot route work)"
    return "\n".join(
        f"  - {entry['name']}{'' if entry['has_description'] else ' ⚠ undescribed'}: {entry['description']}"
        for entry in roster
    )


def _normalize_assignee_choice(assignee: object, *, default_assignee: str, valid_names: set[str]) -> str:
    """A valid assignee, else ``default_assignee`` — promoted work is never
    left unassigned."""
    if not isinstance(assignee, str) or not assignee.strip():
        return default_assignee
    chosen = assignee.strip()
    return chosen if chosen in valid_names else default_assignee


@dataclass
class _Routing:
    """Config-derived routing context for one decomposition."""

    orchestrator: str
    default_assignee: str
    auto_promote: bool
    roster: list[dict]
    valid_names: set[str]
    dedupe: bool = True


def _load_routing(*, root_assignee: Optional[str] = None) -> _Routing:
    from hermes_cli.config import load_config_readonly
    try:
        cfg = load_config_readonly()
    except Exception:  # decompose_task promises ok=False, never a raise, on config trouble
        cfg = {}
    kanban_cfg = cfg.get("kanban", {}) if isinstance(cfg, dict) else {}
    roster, valid_names = _build_roster()
    return _Routing(
        orchestrator=_resolve_profile_from_cfg(cfg, "orchestrator_profile", fallback=root_assignee),
        default_assignee=_resolve_profile_from_cfg(cfg, "default_assignee", fallback=root_assignee),
        auto_promote=bool(kanban_cfg.get("auto_promote_children", True)),
        roster=roster,
        valid_names=valid_names,
        dedupe=bool(kanban_cfg.get("decompose_dedupe", True)),
    )


def _apply_single(task: kb.Task, parsed: dict, routing: _Routing, author: str) -> DecomposeOutcome:
    """``fanout=false``: single-task spec promotion (same effect as specify)."""
    title_val, body_val = _title_body(parsed)
    assignee_val = None
    if not task.assignee:
        assignee_val = _normalize_assignee_choice(
            parsed.get("assignee"), default_assignee=routing.default_assignee, valid_names=routing.valid_names,
        )
    if title_val is None and body_val is None:
        return DecomposeOutcome(task.id, False, "decomposer returned fanout=false with no title/body")
    with kbc.connect_closing() as conn:
        ok = kb.specify_triage_task(
            conn, task.id, title=title_val, body=body_val, assignee=assignee_val, author=author,
        )
    if not ok:
        return DecomposeOutcome(task.id, False, "task moved out of triage before promotion")
    return DecomposeOutcome(task.id, True, "single task (no fanout)", fanout=False, new_title=title_val)


def _clean_children(task_id: str, raw_tasks: list, routing: _Routing) -> tuple[list[dict], str]:
    """Validate/normalise the LLM's ``tasks`` list; ``(children, "")`` or ``([], reason)``.
    Unknown assignees route to the default; never assignee=None."""
    children: list[dict] = []
    for idx, entry in enumerate(raw_tasks):
        if not isinstance(entry, dict):
            return [], f"tasks[{idx}] is not an object"
        title = entry.get("title")
        if not isinstance(title, str) or not title.strip():
            return [], f"tasks[{idx}].title is missing or empty"
        body = entry.get("body")
        assignee = entry.get("assignee")
        chosen = _normalize_assignee_choice(
            assignee, default_assignee=routing.default_assignee, valid_names=routing.valid_names,
        )
        if isinstance(assignee, str) and assignee.strip() and assignee.strip() not in routing.valid_names:
            logger.info(
                "decompose: task %s child %d picked unknown assignee %r — "
                "routing to default_assignee %r",
                task_id, idx, assignee, routing.default_assignee,
            )
        parents = entry.get("parents") or []
        if not isinstance(parents, list):
            parents = []
        children.append({
            "title": title.strip()[:200],
            "body": body.strip() if isinstance(body, str) else "",
            "assignee": chosen,
            # Kept so the duplicate pre-check can honour the model's own answer.
            "supersedes": entry.get("supersedes"),
            # Drop non-int, out-of-range and self parent indices.
            "parents": [p for p in parents if isinstance(p, int) and 0 <= p < len(raw_tasks) and p != idx],
        })
    return children, ""


def _dedupe_children(children: list[dict], existing: list[dict], *, enabled: bool) -> tuple[list[dict], list[dict]]:
    """Drop children that only re-state a card already on the board.

    ``([kept, skipped])``. Two triggers: the model declared ``supersedes``, or the
    title lexically covers an existing card. Dropped siblings are also removed
    from the survivors' parent lists (index remap); a survivor whose upstream step
    was itself a duplicate gets that card named in its body, so the worker still
    knows what it was written to wait for.
    """
    if not enabled or not existing:
        return children, []
    kept: list[dict] = []
    kept_orig: list[int] = []
    dropped: dict[int, dict] = {}
    skipped: list[dict] = []
    for idx, child in enumerate(children):
        declared = _normalize_supersedes(child.get("supersedes"), existing)
        if declared:
            hit = next(card for card in existing if card["id"] == declared)
            why = "model declared it duplicates an existing card"
        else:
            hit = next(
                (card for card in existing if _lexical_duplicate(child["title"], card["tokens"])),
                None,
            )
            why = "title already matches a card on the board"
        if hit is not None:
            logger.info(
                "decompose: dropping child %r — %s (%s [%s])",
                child["title"], why, hit["id"], hit["status"],
            )
            skipped.append({
                "title": child["title"],
                "duplicate_of": hit["id"],
                "duplicate_status": hit["status"],
                "reason": why,
                "shipped_to": "not created",
            })
            dropped[idx] = {"card": hit}
            continue
        kept_orig.append(idx)
        kept.append(child)
    if not dropped:
        return children, []
    remap = {orig: new for new, orig in enumerate(kept_orig)}
    for child, orig in zip(kept, kept_orig):
        parents: list[int] = []
        notes: list[str] = []
        for p in child.get("parents") or []:
            if p in remap:
                parents.append(remap[p])
            elif p in dropped:
                card = dropped[p]["card"]
                notes.append(
                    f"Upstream step already on the board as {card['id']} "
                    f"[{card['status']}]: {card['title'][:140]} — not re-created."
                )
        child["parents"] = parents
        if notes:
            body = child.get("body") or ""
            child["body"] = (body + "\n\n" if body else "") + "\n".join(notes)
    return kept, skipped


def _promote_unchanged(task: kb.Task, routing: _Routing, author: str, *, reason: str,
                       skipped: list[dict]) -> DecomposeOutcome:
    """Move the card out of triage without inventing children or rewriting it.

    The all-duplicates case: fanning out would mint copies of work already on the
    board and freeze the card behind them, so the card proceeds as one work item.
    Title/body are left exactly as the owner wrote them.
    """
    with kbc.connect_closing() as conn:
        ok = kb.specify_triage_task(conn, task.id, assignee=task.assignee, author=author)
    if not ok:
        return DecomposeOutcome(task.id, False, "task moved out of triage before promotion",
                                skipped_duplicates=skipped)
    return DecomposeOutcome(task.id, True, reason, fanout=False, skipped_duplicates=skipped)


def _apply_fanout(task: kb.Task, parsed: dict, routing: _Routing, author: str,
                  existing: list[dict]) -> DecomposeOutcome:
    task_id = task.id
    raw_tasks = parsed.get("tasks") or []
    if not isinstance(raw_tasks, list) or not raw_tasks:
        return DecomposeOutcome(task_id, False, "decomposer returned fanout=true with empty tasks list")
    children, reason = _clean_children(task_id, raw_tasks, routing)
    if reason:
        return DecomposeOutcome(task_id, False, reason)
    children, skipped = _dedupe_children(children, existing, enabled=routing.dedupe)
    if not children:
        # Every candidate already exists. Minting none is the fix for t_19e0f24f:
        # the card moves forward instead of being buried under its own duplicates.
        outcome = _promote_unchanged(
            task, routing, author,
            reason=(f"every proposed child ({len(skipped)}) already exists on the board; "
                    f"promoted as one work item"),
            skipped=skipped,
        )
        _record_skipped(task_id, author, skipped, outcome.ok)
        return outcome
    try:
        with kbc.connect_closing() as conn:
            child_ids = decompose_triage_task(
                conn,
                task_id,
                root_assignee=routing.orchestrator,
                children=children,
                author=author,
                auto_promote=routing.auto_promote,
            )
    except ValueError as exc:
        return DecomposeOutcome(task_id, False, f"DB rejected graph: {exc}", skipped_duplicates=skipped)
    except Exception as exc:
        logger.exception("decompose: DB error on task %s", task_id)
        return DecomposeOutcome(task_id, False, f"DB error: {type(exc).__name__}",
                                skipped_duplicates=skipped)
    if child_ids is None:
        return DecomposeOutcome(task_id, False, "task already decomposed or moved out of triage",
                                skipped_duplicates=skipped)
    _record_skipped(task_id, author, skipped, True)
    return DecomposeOutcome(
        task_id, True, f"decomposed into {len(child_ids)} children", fanout=True,
        child_ids=child_ids, skipped_duplicates=skipped,
    )


def _record_skipped(task_id: str, author: str, skipped: list[dict], ok: bool) -> None:
    """Leave the skip on the card: a silently shortened workgraph looks complete."""
    if not skipped or not ok or not (author or "").strip():
        return
    lines = [
        f"- {item['title']} → not created; {item['reason']} "
        f"({item['duplicate_of']} [{item['duplicate_status']}])"
        for item in skipped
    ]
    body = (
        "Decomposer duplicate pre-check skipped "
        f"{len(skipped)} candidate(s) already on this board:\n" + "\n".join(lines)
    )
    try:
        with kbc.connect_closing() as conn:
            kb.add_comment(conn, task_id, author.strip(), body)
    except Exception:  # a bookkeeping comment must never fail the decomposition
        logger.warning("decompose: could not record skipped duplicates on %s", task_id)


def decompose_task(
    task_id: str,
    *,
    author: Optional[str] = None,
    timeout: Optional[int] = None,
) -> DecomposeOutcome:
    """Decompose a triage task into a graph of child tasks. Expected failures
    (not in triage, no aux client, API error, malformed/empty reply) surface
    as ``ok=False``.

    A card that is waiting on a human is refused before the aux call and flagged
    ``restore_blocked`` so the caller can park it back in ``blocked``: fanning it
    out is what froze t_19e0f24f behind its own children.
    """
    task, reason = _load_triage_task(task_id)
    if task is None:
        return DecomposeOutcome(task_id, False, reason)

    routing = _load_routing(root_assignee=task.assignee)
    with kbc.connect_closing() as conn:
        blocker = kb.awaiting_human_release(conn, task_id)
        if blocker:
            return DecomposeOutcome(
                task_id, False,
                f"{blocker} — a decomposition cannot clear this; not decomposing",
                restore_blocked=True,
            )
        existing = _existing_cards(conn, exclude_id=task_id) if routing.dedupe else []
        activity = _recent_activity(conn, task_id)

    raw, reason = _call_aux(
        "decompose", task_id, aux_task="kanban_decomposer", system=_SYSTEM_PROMPT,
        user=_USER_TEMPLATE.format(
            **_task_prompt_fields(task),
            activity=activity,
            board=_board_listing(existing),
            roster=_format_roster(routing.roster),
            default_assignee=routing.default_assignee,
        ),
        max_tokens=4000, timeout=timeout or 180, log=logger,
    )
    if raw is None:
        return DecomposeOutcome(task_id, False, reason)

    parsed = _extract_json_blob(raw, _FENCE_RE)
    if parsed is None:
        return DecomposeOutcome(task_id, False, "LLM returned malformed JSON")

    audit_author = author or _profile_author()
    if not parsed.get("fanout"):
        return _apply_single(task, parsed, routing, audit_author)
    return _apply_fanout(task, parsed, routing, audit_author, existing)


def list_triage_ids(*, tenant: Optional[str] = None) -> list[str]:
    """Return task ids currently in the triage column."""
    with kbc.connect_closing() as conn:
        rows = kb.list_tasks(conn, status="triage", tenant=tenant, limit=1000)
    return [row.id for row in rows]
