"""Tests for libvt."""

from __future__ import annotations

import secrets


def new_tmux_socket_name() -> str:
    """Return a short, private name for one live test's ``tmux -L`` server."""
    return f"libvt-{secrets.token_hex(8)}"
