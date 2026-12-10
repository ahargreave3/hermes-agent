"""Regression for the 2026-12-08 live-board incident.

A ``--noconftest`` pytest run of
``tests/hermes_cli/test_kanban_review_lifecycle.py`` inside a dispatched worker
shell wrote 30 fixture cards per run into the operator's LIVE board. Two holes
in ``tests/conftest.py`` let it through:

1. The autouse write guard's deny-list root fell back to
   ``Path.home() / ".hermes"``. On Windows the Hermes root is
   ``%LOCALAPPDATA%\\hermes``, so the deny-list named a directory that does not
   exist and the guard's containment check passed vacuously.
2. A pre-set ``HERMES_KANBAN_DB`` pin — exactly what a dispatched worker shell
   carries — was not named in the deny-list at all.

These tests pin the guard's DECISION for the live path (the predicate its write
guard calls). They never open, resolve or stat the live file: the test home I/O
guard rightly refuses that, and the write guard must refuse before any I/O.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from persistence.sqlite._state.guard import _real_platform_state_root
from tests import conftest as conftest_module


@pytest.fixture
def custom_home_pre_set() -> bool:
    """True when the operator ran pytest from a genuinely custom Hermes root.

    Then ``_REAL_KANBAN_ROOT`` legitimately is that root, not the platform
    default, and the root-equality assertion below does not apply.
    """
    pre = conftest_module._PRE_SANDBOX_HERMES_HOME
    return bool(pre) and not conftest_module._hermes_home_points_at_production(pre)


def test_deny_root_is_the_platform_hermes_root(custom_home_pre_set: bool) -> None:
    """The deny-list root must be the real Hermes root, not a ``~/.hermes`` guess.

    On Windows the guess pointed at ``C:\\Users\\<user>\\.hermes`` — no board
    lives there, so every write to ``%LOCALAPPDATA%\\hermes\\kanban.db`` passed
    the guard.
    """
    if custom_home_pre_set:
        pytest.skip("pytest launched with a custom HERMES_HOME; platform root N/A")
    platform_root = _real_platform_state_root()
    assert platform_root is not None
    assert conftest_module._REAL_KANBAN_ROOT == platform_root.resolve()


def test_live_board_db_path_is_denied() -> None:
    live = conftest_module._REAL_KANBAN_ROOT / "kanban.db"
    assert conftest_module._is_live_kanban_write_target(live) is True


def test_named_live_board_db_path_is_denied() -> None:
    named = conftest_module._REAL_KANBAN_ROOT / "kanban" / "boards" / "default" / "kanban.db"
    assert conftest_module._is_live_kanban_write_target(named) is True


def test_a_dispatched_worker_pin_resolves_onto_the_live_board(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``kanban_db_path()`` resolves a worker's pin onto the denied target.

    This is the resolution line the incident used: the ``HERMES_KANBAN_DB`` pin
    wins over ``HERMES_HOME`` in ``_board_path``. Resolving a Path opens nothing,
    so the live file is never touched.
    """
    live = conftest_module._REAL_KANBAN_ROOT / "kanban.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(live))
    monkeypatch.setenv(
        "HERMES_HOME", str(conftest_module._REAL_KANBAN_ROOT / "profiles" / "someprofile")
    )
    resolved = kb.kanban_db_path()
    assert os.path.normcase(str(resolved)) == os.path.normcase(str(live))
    assert conftest_module._is_live_kanban_write_target(resolved) is True


def test_test_created_board_never_equals_the_live_board(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The per-test board a suite builds must be somewhere else entirely.

    Mirrors the fixture shape used by the kanban suites: isolate ``HERMES_HOME``
    and ``Path.home()``, then resolve. If this ever equals the live file, a
    fixture regression is writing fixture cards to the operator's board again.
    """
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)

    resolved = kb.kanban_db_path().resolve()
    live = conftest_module._REAL_KANBAN_ROOT / "kanban.db"

    assert os.path.normcase(str(resolved)) != os.path.normcase(str(live))
    assert conftest_module._is_live_kanban_write_target(resolved) is False


def test_temp_board_is_not_a_denied_write_target(tmp_path: Path) -> None:
    assert conftest_module._is_live_kanban_write_target(tmp_path / "kanban.db") is False
