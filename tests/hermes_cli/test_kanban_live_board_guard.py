"""Live-board guard: a pytest-context process may never open the operator's board.

Field evidence (2026-12-08): ``pytest --noconftest`` on
``test_kanban_review_lifecycle.py`` skipped ``tests/conftest.py`` — the only
place that strips a dispatched worker shell's ``HERMES_KANBAN_DB`` pin and
patches ``connect``. ``kanban_db_path`` honours that pin over ``HERMES_HOME``,
so every ``create_task`` in the suite landed on the live default board (20+
fixture cards: "changes requested", "recent success", "already PRed" ...) and
the dispatcher spawned real workers for them.

The guard lives in ``kanban_db_connect`` so it also covers runs that skip
conftest; these tests pin the refusal, the temp-board pass-through and the
bypass, without touching the real board (the guard raises before any open).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db_connect as kbc
from persistence.sqlite._state import guard as state_guard


@pytest.fixture
def install_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Stand-in for the operator's Hermes root, so nothing real is touched."""
    root = tmp_path / "hermes"
    root.mkdir()
    monkeypatch.setattr(state_guard, "_real_platform_state_root", lambda: root)
    return root


def test_refuses_the_live_default_board(install_root: Path) -> None:
    """``<root>/kanban.db`` is refused on connect AND on an explicit init."""
    with pytest.raises(RuntimeError, match="live-system guard"):
        kbc.connect(db_path=install_root / "kanban.db")
    with pytest.raises(RuntimeError, match="live-system guard"):
        kbc.init_db(install_root / "kanban.db")


def test_refuses_a_named_live_board(install_root: Path) -> None:
    """A named board under the install root is refused on the same rule."""
    named = install_root / "kanban" / "boards" / "probe" / "kanban.db"

    with pytest.raises(RuntimeError, match="live-system guard"):
        kbc.connect(db_path=named)
    assert not named.parent.exists(), "the guard must refuse before any mkdir"


def test_allows_a_temporary_board(tmp_path: Path, install_root: Path) -> None:
    """Hermetic tests keep working: a temp board is not the live board."""
    temp_db = tmp_path / "board" / "kanban.db"
    kbc.init_db(temp_db)

    assert temp_db.exists()


def test_a_workspace_under_the_root_is_not_the_board(install_root: Path) -> None:
    """Only the board DB files match — a per-task workspace still opens."""
    workspace_db = install_root / "kanban" / "workspaces" / "t_x" / "kanban.db"

    kbc.init_db(workspace_db)

    assert workspace_db.exists()


def test_bypass_env_disarms_the_guard(
    install_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``HERMES_KANBAN_GUARD_BYPASS=1`` is the documented escape hatch."""
    monkeypatch.setenv("HERMES_KANBAN_GUARD_BYPASS", "1")

    live_looking = install_root / "kanban.db"
    kbc.init_db(live_looking)

    assert live_looking.exists()


def test_outside_a_test_context_the_live_board_opens(
    install_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production is untouched: no test context, no refusal."""
    monkeypatch.setattr(state_guard, "_in_test_context", lambda: False)

    kbc._refuse_live_board_open_in_test_context(install_root / "kanban.db")
