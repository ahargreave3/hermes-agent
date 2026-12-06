"""A fail-closed skill preload must say WHICH skill and WHICH profile — on the card and in the log.

The dead review lane used to exit 2 s in with ``ValueError('kanban_skills_unavailable')``: the
traceback went to ``managed-worker.log``, the per-task log stayed empty, and the dispatcher reaped
the run as "managed worker lost: managed_worker_failed". Every card read as "Agent crash".

The refusal keeps its teeth (no unguided run) but now carries the cause:

* ``last_failure_error`` = ``skill '<name>' not loadable on profile '<profile>'``
* the same line appended to the attempt's per-task worker log, which the dispatcher's dead-worker
  diagnostic folds into the run error — so the cause survives the reap that overwrites the stamp.
"""

import json
import os
from contextlib import closing

import pytest


def _board(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect

    monkeypatch.setenv('HERMES_KANBAN_HOME', str(tmp_path))
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    monkeypatch.delenv('HERMES_KANBAN_DB', raising=False)
    kb.create_board('default')
    with closing(connect(board='default')) as conn:
        task_id = kb.create_task(conn, title='Skill refusal', body='body', assignee='reviewer',
                                 workspace_kind='dir', workspace_path=str(tmp_path))
        kb.recompute_ready(conn)
        task = kb.claim_task(conn, task_id)
        conn.execute(
            "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
            "VALUES (?, ?, 'worker_bound', ?, strftime('%s','now'))",
            (task.id, task.current_run_id,
             json.dumps({'pid': os.getpid(), 'claim_lock': task.claim_lock})),
        )
        conn.commit()
    return task


@pytest.fixture
def claimed(tmp_path, monkeypatch):
    task = _board(tmp_path, monkeypatch)
    assert task is not None
    return task


def _context(task, tmp_path):
    from hermes_cli import kanban_db as kb
    return {'task_id': task.id, 'run_id': task.current_run_id, 'claim_lock': task.claim_lock,
            'board': 'default', 'db': str(kb.kanban_db_path(board='default')),
            'profile': 'reviewer', 'skills': ['sdlc-review']}


class TestDetailWording:
    def test_names_the_skill_and_the_profile(self):
        from gateway.session_kanban import skills_unavailable_detail
        assert skills_unavailable_detail({'profile': 'reviewer'}, ['sdlc-review']) == (
            "skill 'sdlc-review' not loadable on profile 'reviewer'")

    def test_names_every_missing_skill(self):
        from gateway.session_kanban import skills_unavailable_detail
        assert skills_unavailable_detail({'profile': 'dev'}, ['a', 'b']) == (
            "skill 'a' not loadable on profile 'dev'; skill 'b' not loadable on profile 'dev'")

    def test_refusal_is_still_a_value_error_with_the_detail(self):
        """Existing ValueError handlers (turn exit codes) must keep catching it."""
        from gateway.session_kanban import KanbanSkillsUnavailable
        exc = KanbanSkillsUnavailable("skill 'sdlc-review' not loadable on profile 'reviewer'")
        assert isinstance(exc, ValueError)
        assert "sdlc-review" in exc.detail and 'reviewer' in exc.detail


class TestRecordUnavailable:
    def test_stamps_the_card_and_the_task_log(self, claimed, tmp_path):
        from gateway.session_kanban import _record_skills_unavailable
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect

        detail = "skill 'sdlc-review' not loadable on profile 'reviewer'"
        _record_skills_unavailable(_context(claimed, tmp_path), detail)

        with closing(connect(board='default')) as conn:
            row = conn.execute('SELECT last_failure_error FROM tasks WHERE id=?', (claimed.id,)).fetchone()
        assert row['last_failure_error'] == detail
        log = kb.read_worker_log(claimed.id, board='default')
        assert log is not None and detail in log

    def test_an_unbound_interpreter_does_not_stamp(self, claimed, tmp_path, monkeypatch):
        """Only the interpreter bound to this attempt may write its card."""
        from gateway.session_kanban import _record_skills_unavailable
        from hermes_cli import kanban_db as kb
        from hermes_cli.kanban_db_connect import connect

        monkeypatch.setattr('gateway.session_kanban._bound_worker_matches', lambda conn, context: False)
        _record_skills_unavailable(_context(claimed, tmp_path), 'skill x not loadable')

        with closing(connect(board='default')) as conn:
            row = conn.execute('SELECT last_failure_error FROM tasks WHERE id=?', (claimed.id,)).fetchone()
        assert row['last_failure_error'] is None


class TestReviewLanePolicy:
    def test_review_claim_carries_the_skill_and_its_fallback(self, tmp_path, monkeypatch):
        """The worker learns both the forced name and that it may resolve from the install tree."""
        from types import SimpleNamespace

        from gateway.session_contract import SessionActor
        from gateway.session_kanban import build_kanban_policy
        from hermes_cli import kanban_db as kb

        task = _board(tmp_path, monkeypatch)
        monkeypatch.setattr('hermes_cli.profiles.resolve_profile_env', lambda name: str(tmp_path))
        monkeypatch.setattr('hermes_cli.kanban_db._retry_status_for_run', lambda conn, tid, rid: 'review')
        monkeypatch.setattr(kb, '_retry_status_for_run', lambda conn, tid, rid: 'review')

        actor = SessionActor('owner', str(tmp_path), frozenset({'session:create'}), 'transport')
        connection = SimpleNamespace(authority=SimpleNamespace(profile_id=str(tmp_path)), actor=actor,
                                     native_owner=True)
        params = dict(board='default', task_id=task.id, run_id=task.current_run_id, claim_lock=task.claim_lock)
        config = {'model': {'default': 'probe-model', 'provider': 'custom'},
                  'platform_toolsets': {'cli': ['terminal', 'file']}}
        policy, _secrets = build_kanban_policy(connection, params, config)
        context = json.loads(policy.kanban_json)

        assert context['skills'] == ['sdlc-review']
        assert context['review_skills'] == ['sdlc-review']
