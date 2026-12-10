"""Task-id and claimer-id generation: the ``t_`` id, the ``host:pid`` claimer and the
``<host>:`` claim-lock prefix."""

from __future__ import annotations

import os
import secrets
import socket


def _new_task_id() -> str:
    """``t_`` + 4 hex bytes (collision ~1e-3 at 100k tasks; 2 bytes would hit 50%
    by 10k). Idempotency belongs to ``idempotency_key``, not id uniqueness."""
    return "t_" + secrets.token_hex(4)


def _claimer_id() -> str:
    """Return a ``host:pid`` string that identifies this claimer."""
    try:
        host = socket.gethostname() or "unknown"
    except (OSError, UnicodeError):
        # An unresolvable hostname is a bad host config, not a reason to lose a claim.
        host = "unknown"
    return f"{host}:{os.getpid()}"


def _host_prefix() -> str:
    """``"<host>:"`` prefix shared by every claim lock issued from this host."""
    return f"{_claimer_id().split(':', 1)[0]}:"
