"""The ``git -C <checkout> ...`` calls the board makes while resolving a verdict's
stamped sha against the card's checkout."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional


def _git_out(cwd: Path, *args: str, timeout: int = 30) -> Optional[str]:
    """Run ``git -C cwd args`` and return stripped stdout, or ``None`` on any failure / empty output."""
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        # Narrowed: a missing git binary, a timeout or an unusable argv is a "cannot answer",
        # not a crash of the board read — the caller reads None as "no such checkout/branch".
        return None
    if result.returncode != 0:
        return None
    return (result.stdout or "").strip() or None


def _git_ok(cwd: Path, *args: str, timeout: int = 30) -> bool:
    """Run ``git -C cwd args`` and report the exit status.

    ``_git_out`` cannot answer existence questions: ``git cat-file -e`` and
    ``git merge-base --is-ancestor`` are silent on success, so an empty stdout
    means "yes" there and "failed" for every other consumer.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, stdin=subprocess.DEVNULL, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        # Narrowed: an exit status is only unknowable when git could not be run at all.
        return False
    return result.returncode == 0
