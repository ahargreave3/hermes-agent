"""A gateway restart must not spend a card's failure budget.

Measured on 2026-12-06: two deliberate restarts (01:37, 02:07:52) killed every admitted kanban
session, and the next boot's crash sweep booked each kill as a ``crashed`` run against the card —
``t_f0d3d05e`` collected two strikes and blocked with ``failures=2, limit_source=dispatcher``
without ever executing a turn, and ``t_c116ae15`` read as "worker exited cleanly (rc=0) without
kanban_complete" (a protocol violation) for the same restart.

The owner's own admission ledger already says what happened: a gateway generation that ends
settles the admissions it still owns ``terminal/interrupted``. That is a host event, so these
tests pin both sides of the line:

  * an attempt its owner settled ``interrupted`` books as ``interrupted`` on EVERY reclaim path
    (crash sweep, TTL claim, heartbeat-stale), returns the card to its prior lane and charges
    NOTHING to ``consecutive_failures``; repeated restarts still park the card, with the restarts
    named as the cause and resolution on the block record;
  * a real crash — rc=1, no interruption evidence — still spends a strike and still blocks at
    the limit exactly as before. The fix must not widen into "ignore failures".
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from hermes_cli import kanban_block_cause as kbc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc_db
from hermes_cli import kanban_db_dispatch as kbd
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_admission, seed_session

NOW = int(time.time())
HOST = kb._claimer_id().split(":", 1)[0]
FINGERPRINT = "9b7f0e00-6d33-4a10-8a4e-5e0d3b7f1c22:1208|4162240"
CRASH_RC = 1
# Literals, not the implementation's constants: these are the strings an operator reads on the
# card, and the test must stay honest if the code is reverted (it fails, it does not ImportError).
INTERRUPTED = "interrupted"
RESTART_CAUSE = "infra_restart"
RESTART_REASON = "blocked because the host gateway was restarted 2 times during this card's attempts"
RESTART_RESOLUTION = "unblock and let it run; no code change needed"


def _absent_pid(base: int = 3_800_000) -> int:
    """A pid that provably does not exist on this host, so a fixture can never hit a process."""
    pid = base
    while psutil.pid_exists(pid):
        pid += 1
    return pid


def _dead_rc1_pid() -> int:
    """A worker pid whose process really exited with rc=1 (the crash case, not a simulation)."""
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(1)"])
    child.wait()
    return child.pid


class _Board:
    """A scratch board plus the scratch admission ledger the owner receipt points at."""

    def __init__(self, root: Path):
        self.root = root
        self.path = root / "kanban.db"
        kbc_db.init_db(self.path)
        self.conn = kbc_db.connect(self.path)
        self.ledger = root / "state.db"
        self.store = open_persistence(profile_scope(home=root), eager=True)
        seed_session(self.store, "sess-1", "cli")

    def close(self) -> None:
        self.conn.close()
        self.store.close()

    # --- seeding --------------------------------------------------------------------------
    def attempt(
        self, tid: str, *, admission=("terminal", "interrupted"), worker_pid=None,
        owner_pid=None, dead_hours: int = 15, exit_log_rc=None, worker_bound=False,
        expires_in: int | None = None,
    ) -> int:
        """One dying attempt of ``tid``: a ``running`` card, its run, and the owner's receipt.

        ``admission`` is what the owner's ledger says about the attempt; ``None`` leaves the
        ledger empty (a plain dispatcher worker, no receipt row of its own). ``expires_in`` is
        the claim's remaining TTL: positive keeps the crash sweep as the reclaimer (the
        measured incident), negative/None-expired hands the card to the TTL path first.
        """
        worker_pid = _absent_pid() if worker_pid is None else worker_pid
        owner_pid = _absent_pid(base=3_900_000) if owner_pid is None else owner_pid
        lock = f"{HOST}:{owner_pid}"
        started = NOW - dead_hours * 3600
        expires = NOW + expires_in if expires_in is not None else NOW - dead_hours * 3600
        run_id = int(self.conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, claim_lock, claim_expires, "
            "worker_pid, started_at) VALUES (?, 'default', 'running', ?, ?, ?, ?)",
            (tid, lock, expires, worker_pid, started),
        ).lastrowid)
        self.conn.execute(
            "INSERT INTO tasks (id, title, assignee, status, created_at, claim_lock, claim_expires, "
            "worker_pid, worker_started_at, current_run_id, started_at, priority) "
            "VALUES (?, ?, 'default', 'running', ?, ?, ?, ?, ?, ?, ?, 5) "
            "ON CONFLICT(id) DO UPDATE SET status = 'running', claim_lock = excluded.claim_lock, "
            "claim_expires = excluded.claim_expires, worker_pid = excluded.worker_pid, "
            "worker_started_at = excluded.worker_started_at, current_run_id = excluded.current_run_id, "
            "started_at = excluded.started_at",
            (tid, tid, NOW - 86400, lock, expires, worker_pid, FINGERPRINT,
             run_id, started),
        )
        self.event(tid, run_id, "claimed", {"source_status": "ready"}, started)
        self.event(tid, run_id, "spawned", {"pid": worker_pid, "started_at": FINGERPRINT}, started)
        payload = {"db": str(self.ledger), "session_id": "sess-1", "pid": owner_pid,
                   "request_id": f'kanban:["default","{tid}",{run_id}]'}
        self.event(tid, run_id, "owner_admitted", payload, started + 30)
        if worker_bound:
            self.event(tid, run_id, "worker_bound",
                       {"pid": worker_pid, "claim_lock": lock, "started_at": FINGERPRINT}, started + 60)
        if admission:
            seed_admission(self.store, "sess-1", payload["request_id"], *admission)
        if exit_log_rc is not None:
            # The worker's own exit trailer: what a per-tick dispatcher reads to classify a
            # process it never reaped (hermes_cli.quiet_single_query.exit_single_query).
            log = kb.worker_log_path(tid)
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(f"\n[kanban-worker-exit] rc={int(exit_log_rc)}\n")
        self.conn.commit()
        return run_id

    def event(self, tid: str, run: int, kind: str, payload: dict, ts: int) -> None:
        self.conn.execute(
            "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)", (tid, run, kind, json.dumps(payload), ts))

    # --- reading --------------------------------------------------------------------------
    def state(self, tid: str) -> dict:
        return dict(self.conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone())

    def runs(self, tid: str) -> list:
        return self.conn.execute(
            "SELECT id, status, outcome, error, metadata FROM task_runs WHERE task_id = ? ORDER BY id",
            (tid,)).fetchall()

    def events(self, tid: str) -> list:
        return self.conn.execute(
            "SELECT kind, payload FROM task_events WHERE task_id = ? ORDER BY id", (tid,)).fetchall()

    def last_run(self, tid: str):
        return self.runs(tid)[-1]

    def events_of(self, tid: str, kind: str) -> list[dict]:
        return [json.loads(e["payload"]) for e in self.events(tid) if e["kind"] == kind]


@pytest.fixture
def board(tmp_path, monkeypatch):
    # No launch-window grace: the fixture's worker pid was never spawned by this tick.
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    scratch = _Board(tmp_path)
    yield scratch
    scratch.close()


# --- the incident shape: a restart is not a failure of the card -----------------------------

def test_a_restart_returns_the_card_ready_and_charges_no_failure(board, monkeypatch):
    """The measured 02:07:52 shape: dead pid, admission settled interrupted, nothing charged."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    board.attempt("t_restart", admission=("terminal", "interrupted"), expires_in=1800)

    assert kbd.detect_crashed_workers(board.conn) == []          # not a crash
    assert kbd.detect_crashed_workers._last_interrupted == ["t_restart"]
    assert kbd.detect_crashed_workers._last_auto_blocked == []

    row = board.state("t_restart")
    assert (row["status"], row["consecutive_failures"], row["claim_lock"]) == ("ready", 0, None)
    run = board.last_run("t_restart")
    assert run["outcome"] == INTERRUPTED
    assert "owner admission settled interrupted" in run["error"]
    assert f"cause={RESTART_CAUSE}" in run["error"]
    assert json.loads(run["metadata"])["infrastructure"] is True

    event = board.events_of("t_restart", INTERRUPTED)[-1]
    assert event["cause"] == RESTART_CAUSE
    assert event["interrupted"] is True
    assert event["infrastructure"] is True
    assert "host gateway generation ended" in event["attempt_note"]
    assert not board.events_of("t_restart", "crashed")


def test_a_restart_that_left_a_clean_exit_is_not_a_protocol_violation(board, monkeypatch):
    """t_c116ae15's shape: rc=0 after its managed turn was lost read as a violation; it isn't."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    board.attempt("t_clean", admission=("terminal", "interrupted"), exit_log_rc=0, expires_in=1800)

    assert kbd.detect_crashed_workers(board.conn) == []
    run = board.last_run("t_clean")
    assert run["outcome"] == INTERRUPTED
    assert "protocol_violation" not in (run["metadata"] or "")
    assert board.state("t_clean")["consecutive_failures"] == 0


def test_a_restart_loop_parks_the_card_naming_the_restarts(board, monkeypatch):
    """Repeated interruptions spend no budget, but the card is still parked past the limit,
    with the persisted block record naming the HOST — never "Agent crash"."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    for _ in range(2):  # DEFAULT_FAILURE_LIMIT
        board.attempt("t_loop", admission=("terminal", "interrupted"), expires_in=1800)
        kbd.detect_crashed_workers(board.conn)
        if board.state("t_loop")["status"] == "blocked":
            break
        kbd.account_interruption(board.conn, "t_loop")

    row = board.state("t_loop")
    assert (row["status"], row["consecutive_failures"]) == ("blocked", 0)
    # The record a reader sees: cause as data, the exact sentence, the exact next action.
    assert row["block_cause"] == RESTART_CAUSE
    assert row["block_reason"] == RESTART_REASON
    assert row["block_resolution"] == RESTART_RESOLUTION
    assert row["block_kind"] == "transient"

    payload = board.events_of("t_loop", "blocked")[-1]
    assert payload["cause"] == RESTART_CAUSE
    assert payload["reason"] == RESTART_REASON
    assert payload["resolution"] == RESTART_RESOLUTION
    assert "crash" not in payload["reason"].lower()

    # The renderer the dashboard/CLI use says the same thing.
    view = kbc.block_view(
        task_id="t_loop", block_cause=row["block_cause"], block_reason=row["block_reason"],
        block_resolution=row["block_resolution"], block_kind=row["block_kind"],
    )
    assert (view.cause, view.reason, view.resolution) == (RESTART_CAUSE, RESTART_REASON, RESTART_RESOLUTION)


def test_the_restart_cause_is_in_the_stable_block_enum():
    assert RESTART_CAUSE in kbc.BLOCK_CAUSES
    # A legacy card (no stored record) whose error quotes the owner still classifies as a
    # restart instead of an unclassified/worker failure.
    diagnosis = kbc.classify_failure(
        error_text="pid 21568 not alive [owner admission settled interrupted (host gateway generation ended)]",
        task_id="t_legacy",
    )
    assert diagnosis.cause == RESTART_CAUSE
    assert diagnosis.resolution == RESTART_RESOLUTION


def test_a_ttl_reclaim_of_an_interrupted_attempt_charges_nothing(board):
    """The 16h stale-claim path books the same host event, not a strike — and says so on the
    dispatcher result, so the tick line can count it apart from ``reclaimed``."""
    board.attempt("t_stale", admission=("terminal", "interrupted"))
    result = kbd._dispatch_once_locked(board.conn, spawn_fn=lambda *a, **k: None, dry_run=True)

    assert result.reclaimed == 1
    assert result.interrupted == ["t_stale"]
    row = board.state("t_stale")
    assert (row["status"], row["consecutive_failures"]) == ("ready", 0)
    run = board.last_run("t_stale")
    assert run["outcome"] == INTERRUPTED
    assert "owner admission settled interrupted" in run["error"]
    assert json.loads(run["metadata"]).get("infrastructure") is None  # metadata is the termination report
    assert board.events_of("t_stale", INTERRUPTED)[-1]["cause"] == RESTART_CAUSE


def test_heartbeat_stale_evidence_does_not_outrank_a_restart(board):
    """The order matters: ``detect_stale_running`` runs before the crash sweep, so an owner
    ledger that says ``terminal/interrupted`` must book ``interrupted`` — not ``stale``."""
    board.attempt("t_stale_restart", admission=("terminal", "interrupted"), dead_hours=15)

    assert kbd.detect_stale_running(board.conn, stale_timeout_seconds=1) == []
    assert kbd.detect_stale_running._last_interrupted == ["t_stale_restart"]
    assert board.state("t_stale_restart")["consecutive_failures"] == 0
    run = board.last_run("t_stale_restart")
    assert run["outcome"] == INTERRUPTED
    assert "no heartbeat" in run["error"]
    assert f"cause={RESTART_CAUSE}" in run["error"]
    assert not board.events_of("t_stale_restart", "stale")
    assert board.events_of("t_stale_restart", INTERRUPTED)[-1]["cause"] == RESTART_CAUSE


def test_a_genuine_stale_claim_without_owner_evidence_still_books_stale(board):
    """The restart rule must not launder a real no-heartbeat reclaim."""
    board.attempt("t_plain_stale", admission=None, owner_pid=0, dead_hours=15)

    assert kbd.detect_stale_running(board.conn, stale_timeout_seconds=1) == ["t_plain_stale"]
    assert kbd.detect_stale_running._last_interrupted == []
    assert board.last_run("t_plain_stale")["outcome"] == "stale"
    assert board.events_of("t_plain_stale", "stale")


# --- a real crash keeps behaving exactly as before -----------------------------------------

def test_an_rc1_crash_still_spends_a_strike_and_still_blocks_at_the_limit(board, monkeypatch):
    """No interruption evidence: rc=1 is the card's failure, twice, and then it is parked."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    board.attempt("t_crash", admission=("terminal", "failed"), worker_pid=_dead_rc1_pid(),
                  exit_log_rc=CRASH_RC, expires_in=1800)

    assert kbd.detect_crashed_workers(board.conn) == ["t_crash"]
    first = board.state("t_crash")
    assert (first["status"], first["consecutive_failures"]) == ("ready", 1)
    assert board.last_run("t_crash")["outcome"] == "crashed"
    assert not board.events_of("t_crash", INTERRUPTED)

    board.attempt("t_crash", admission=("terminal", "failed"), worker_pid=_dead_rc1_pid(),
                  exit_log_rc=CRASH_RC, expires_in=1800)
    kbd.detect_crashed_workers(board.conn)

    blocked = board.state("t_crash")
    assert (blocked["status"], blocked["consecutive_failures"]) == ("blocked", 2)
    gave_up = board.events_of("t_crash", "gave_up")[-1]
    assert (gave_up["failures"], gave_up["effective_limit"], gave_up["limit_source"]) == (2, 2, "dispatcher")
    assert gave_up["trigger_outcome"] == "crashed"
    # A real crash is never blamed on the host: no restart cause, no restart wording.
    assert gave_up.get("cause") != RESTART_CAUSE
    assert "restart" not in json.dumps(gave_up).lower()


def test_a_crash_beside_a_restart_still_counts_only_the_crash(board, monkeypatch):
    """The fix narrows blame, it does not launder a genuine crash that follows a restart."""
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    board.attempt("t_mixed", admission=("terminal", "interrupted"), expires_in=1800)
    kbd.detect_crashed_workers(board.conn)
    assert board.state("t_mixed")["consecutive_failures"] == 0

    board.attempt("t_mixed", admission=("terminal", "failed"), worker_pid=_dead_rc1_pid(),
                  exit_log_rc=CRASH_RC, expires_in=1800)
    assert kbd.detect_crashed_workers(board.conn) == ["t_mixed"]
    assert board.state("t_mixed")["consecutive_failures"] == 1


# --- the dispatcher says which one happened -------------------------------------------------

def test_the_tick_summary_names_interrupted_apart_from_crashed(board, monkeypatch):
    """One line, two counts — formatted from a REAL dispatch tick, not a hand-built result."""
    from gateway import kanban_watchers_dispatcher as kwd

    monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
    board.attempt("t_restart", admission=("terminal", "interrupted"), expires_in=1800)
    board.attempt("t_crash", admission=("terminal", "failed"), worker_pid=_dead_rc1_pid(),
                  exit_log_rc=CRASH_RC, expires_in=1800)

    result = kbd._dispatch_once_locked(board.conn, spawn_fn=lambda *a, **k: None, dry_run=True)
    assert result.interrupted == ["t_restart"]
    assert result.crashed == ["t_crash"]

    logged: list[str] = []
    # Mirror logging's own substitution: one dict arg formats the mapping-style message.
    monkeypatch.setattr(kwd.logger, "info",
                        lambda msg, *a: logged.append(msg % (a[0] if len(a) == 1 else a)))
    assert kwd._log_spawn_results([("default", result)]) is True  # the reclaimed cards re-spawn
    assert len(logged) == 1  # work happened, so the line is not silent
    assert "interrupted=1" in logged[0] and "crashed=1" in logged[0]
    assert logged[0].index("interrupted=") > logged[0].index("crashed=")
