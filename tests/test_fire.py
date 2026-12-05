"""Direct FIRE cases for terminal state, replies, and resynchronization."""

from __future__ import annotations

import pytest

import libvt
from libvt.config import DEFAULT_PROFILE, Policy
from libvt.screen import RowView
from libvt.terminal import ResyncReason

_POSITION_CURSOR = b"\x1b[2;4H"
_MOVE_DOWN_TWO = b"\x1b[2B"
_MOVE_DOWN_ONE = b"\x1b[1B"
_RELEASE = b"\x1b[?2026l"
_BASE = b"base"
_HELD_UPDATE = b"\x1b[?2026h\r\x1b[2K\xc3\xa8\x1b[6n"

# ECMA-48, fifth edition, §§8.3.19 and 8.3.21. Wire (2, 4) is (1, 3)
# in libvt. CUD advances the zero-based row by two and leaves col at three.
_CURSOR_EXPECTED = {"start_position": (1, 3), "cursor_after_move": (3, 3)}

type _PublicationValue = tuple[str, ...] | tuple[int, int] | bytes

_PUBLICATION_EXPECTED: dict[str, _PublicationValue] = {
    "working_during_hold": ("è", ""),
    "working_cursor_during_hold": (0, 1),
    "committed_during_hold": ("base", ""),
    "peer_working_during_hold": ("peer", ""),
    "peer_reply_while_primary_pending": b"",
    "reply_bytes": b"\x1b[1;2R",
    "committed_after_release": ("è", ""),
    "reply_queue_empty_after_drain": b"",
    "snapshot_before_hold": ("base", ""),
    "peer_committed": ("peer", ""),
}


@pytest.fixture(params=(False, True), ids=("whole-action", "one-byte"))
def bytewise(request: pytest.FixtureRequest) -> bool:
    """Run each case on complete actions and on single-byte fragments."""
    return request.param is True


def _feed(terminal: libvt.Terminal, data: bytes, *, bytewise: bool) -> None:
    if bytewise:
        for byte in data:
            terminal.feed(bytes((byte,)))
    else:
        terminal.feed(data)


def _differences[Value](
    expected: dict[str, Value],
    observed: dict[str, Value],
) -> dict[str, tuple[Value, Value]]:
    return {
        name: (value, observed[name])
        for name, value in expected.items()
        if value != observed[name]
    }


def _cursor_observations(move: bytes, *, bytewise: bool) -> dict[str, tuple[int, int]]:
    terminal = libvt.Terminal(rows=6, cols=9, profile=DEFAULT_PROFILE)
    _feed(terminal, _POSITION_CURSOR, bytewise=bytewise)
    start = terminal.cursor
    _feed(terminal, move, bytewise=bytewise)
    finish = terminal.cursor
    return {
        "start_position": (start.row, start.col),
        "cursor_after_move": (finish.row, finish.col),
    }


def _publication_observations(
    release: bytes, *, bytewise: bool
) -> dict[str, _PublicationValue]:
    policy = Policy(emit_replies=True)
    terminal = libvt.Terminal(rows=2, cols=8, profile=DEFAULT_PROFILE, policy=policy)
    peer = libvt.Terminal(rows=2, cols=8, profile=DEFAULT_PROFILE, policy=policy)
    _feed(peer, b"peer", bytewise=bytewise)
    _feed(terminal, _BASE, bytewise=bytewise)
    before_hold = terminal.snapshot()

    _feed(terminal, _HELD_UPDATE, bytewise=bytewise)
    working = terminal.snapshot()
    held = terminal.committed
    peer_working = peer.snapshot().lines
    # A shared queue would hand the primary reply to the peer here.
    peer_reply = peer.drain_replies()
    reply = terminal.drain_replies()

    _feed(terminal, release, bytewise=bytewise)
    return {
        "working_during_hold": working.lines,
        "working_cursor_during_hold": (working.cursor.row, working.cursor.col),
        "committed_during_hold": held.lines,
        "peer_working_during_hold": peer_working,
        "peer_reply_while_primary_pending": peer_reply,
        "reply_bytes": reply,
        "committed_after_release": terminal.committed.lines,
        "reply_queue_empty_after_drain": terminal.drain_replies(),
        "snapshot_before_hold": before_hold.lines,
        "peer_committed": peer.committed.lines,
    }


def test_fire_cursor_movement(bytewise: bool) -> None:
    """Observe the working cursor at both action boundaries."""
    observed = _cursor_observations(_MOVE_DOWN_TWO, bytewise=bytewise)
    assert _differences(_CURSOR_EXPECTED, observed) == {}


def test_fire_short_move_changes_one_expectation(bytewise: bool) -> None:
    """A valid CUD with the wrong count fails only the movement check."""
    observed = _cursor_observations(_MOVE_DOWN_ONE, bytewise=bytewise)
    assert _differences(_CURSOR_EXPECTED, observed) == {
        "cursor_after_move": ((3, 3), (2, 3)),
    }


def test_fire_working_and_committed_frames(bytewise: bool) -> None:
    """Observe the held frame, one-shot reply, and isolated snapshots."""
    observed = _publication_observations(_RELEASE, bytewise=bytewise)
    assert _differences(_PUBLICATION_EXPECTED, observed) == {}


def test_fire_missing_release_changes_one_expectation(bytewise: bool) -> None:
    """A dropped release leaves the working row correct and the old frame held."""
    observed = _publication_observations(b"", bytewise=bytewise)
    assert _differences(_PUBLICATION_EXPECTED, observed) == {
        "committed_after_release": (("è", ""), ("base", "")),
    }


def test_fire_replica_recovers_after_screen_switch(bytewise: bool) -> None:
    """Reject foreign and stale watermarks, then apply a fresh incremental delta."""
    terminal = libvt.Terminal(rows=2, cols=8, profile=DEFAULT_PROFILE)
    peer = libvt.Terminal(rows=2, cols=8, profile=DEFAULT_PROFILE)
    _feed(terminal, _BASE, bytewise=bytewise)
    _feed(peer, _BASE, bytewise=bytewise)
    foreign = terminal.changes_since(peer.sync_token())
    assert foreign.resync_reason is ResyncReason.TERMINAL_MISMATCH
    assert foreign.full_resync

    history: list[RowView] = []
    viewport: list[RowView] = []
    foreign.apply_rows(history, viewport)
    assert tuple(row.text for row in viewport) == ("base", "")

    _feed(terminal, b"\x1b[?1049hALT", bytewise=bytewise)
    assert terminal.committed.lines == ("ALT", "")
    _feed(terminal, b"\x1b[?1049l", bytewise=bytewise)
    restored = terminal.changes_since(foreign.token)
    assert restored.resync_reason is ResyncReason.EPOCH_CHANGED
    assert restored.full_resync
    restored.apply_rows(history, viewport)
    assert tuple(row.text for row in viewport) == ("base", "")

    _feed(terminal, b"\x1b[2;1Hnext", bytewise=bytewise)
    incremental = terminal.changes_since(restored.token)
    assert incremental.resync_reason is ResyncReason.NONE
    assert incremental.dirty_rows == (1,)
    incremental.apply_rows(history, viewport)
    assert tuple(row.text for row in viewport) == ("base", "next")
