"""Direct FIRE cases for terminal state, replies, and resynchronization."""

from __future__ import annotations

import collections.abc
import json
import pathlib
import sys
import typing as t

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

type _Value = tuple[str, ...] | tuple[int, ...] | bytes | bool | str

_PUBLICATION_EXPECTED: dict[str, _Value] = {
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


class _Attempt:
    def __init__(self, *, bytewise: bool) -> None:
        self.bytewise = bytewise
        self.viewports: dict[str, dict[str, int]] = {}
        self.feeds: list[dict[str, str]] = []
        self.checks: dict[str, dict[str, _Value | None]] = {}

    def feed(
        self,
        terminal: libvt.Terminal,
        action: str,
        data: bytes,
        *,
        target: str = "main",
    ) -> None:
        self.viewports.setdefault(
            target, {"rows": terminal.rows, "cols": terminal.cols}
        )
        chunks = [bytes((byte,)) for byte in data] if self.bytewise else [data]
        for chunk in chunks:
            self.feeds.append(
                {"action": action, "target": target, "bytes_hex": chunk.hex()}
            )
            terminal.feed(chunk)

    def differences(
        self,
        expected: collections.abc.Mapping[str, _Value],
        observed: collections.abc.Mapping[str, _Value],
    ) -> dict[str, tuple[_Value, _Value | None]]:
        differences = {}
        for name, value in expected.items():
            actual = observed.get(name)
            self.checks[name] = {"expected": value, "actual": actual}
            if actual != value:
                differences[name] = (value, actual)
        return differences

    def expect(self, name: str, *, expected: _Value, actual: _Value) -> None:
        assert self.differences({name: expected}, {name: actual}) == {}


def _encode_bytes(value: bytes) -> dict[str, str]:
    return {"bytes_hex": value.hex()}


@pytest.fixture(params=(False, True), ids=("whole-action", "one-byte"))
def attempt(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path
) -> t.Iterator[_Attempt]:
    """Write each case's feed calls and named observations for inspection."""
    trace = _Attempt(bytewise=request.param is True)
    yield trace
    evidence = {
        "pytest_node": request.node.nodeid,
        "attempt": tmp_path.name,
        "partition": "one-byte" if trace.bytewise else "whole-action",
        "libvt_version": libvt.__version__,
        "python_version": sys.version.split()[0],
        "profile": "DEFAULT_PROFILE",
        "encoding": "utf-8",
        "ambiguous_width": DEFAULT_PROFILE.unicode.ambiguous_width,
        "viewports": trace.viewports,
        "feeds": trace.feeds,
        "checks": trace.checks,
    }
    (tmp_path / "fire.json").write_text(
        json.dumps(evidence, default=_encode_bytes, ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8",
    )


def _cursor_observations(attempt: _Attempt, move: bytes) -> dict[str, tuple[int, int]]:
    terminal = libvt.Terminal(rows=6, cols=9, profile=DEFAULT_PROFILE)
    attempt.feed(terminal, "place_cursor", _POSITION_CURSOR)
    start = terminal.cursor
    attempt.feed(terminal, "move_down", move)
    finish = terminal.cursor
    return {
        "start_position": (start.row, start.col),
        "cursor_after_move": (finish.row, finish.col),
    }


def _publication_observations(attempt: _Attempt, release: bytes) -> dict[str, _Value]:
    policy = Policy(emit_replies=True)
    terminal = libvt.Terminal(rows=2, cols=8, profile=DEFAULT_PROFILE, policy=policy)
    peer = libvt.Terminal(rows=2, cols=8, profile=DEFAULT_PROFILE, policy=policy)
    attempt.feed(peer, "write_peer", b"peer", target="peer")
    attempt.feed(terminal, "write_base", _BASE)
    before_hold = terminal.snapshot()

    attempt.feed(terminal, "hold_and_rewrite", _HELD_UPDATE)
    working = terminal.snapshot()
    held = terminal.committed
    peer_working = peer.snapshot().lines
    # A shared queue would hand the primary reply to the peer here.
    peer_reply = peer.drain_replies()
    reply = terminal.drain_replies()

    if release:
        attempt.feed(terminal, "release", release)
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


def test_fire_cursor_movement(attempt: _Attempt) -> None:
    """Observe the working cursor at both action boundaries."""
    observed = _cursor_observations(attempt, _MOVE_DOWN_TWO)
    assert attempt.differences(_CURSOR_EXPECTED, observed) == {}


def test_fire_short_move_changes_one_expectation(attempt: _Attempt) -> None:
    """A valid CUD with the wrong count fails only the movement check."""
    observed = _cursor_observations(attempt, _MOVE_DOWN_ONE)
    assert attempt.differences(_CURSOR_EXPECTED, observed) == {
        "cursor_after_move": ((3, 3), (2, 3)),
    }


def test_fire_working_and_committed_frames(attempt: _Attempt) -> None:
    """Observe the held frame, one-shot reply, and isolated snapshots."""
    observed = _publication_observations(attempt, _RELEASE)
    assert attempt.differences(_PUBLICATION_EXPECTED, observed) == {}


def test_fire_missing_release_changes_one_expectation(attempt: _Attempt) -> None:
    """A dropped release leaves the working row correct and the old frame held."""
    observed = _publication_observations(attempt, b"")
    assert attempt.differences(_PUBLICATION_EXPECTED, observed) == {
        "committed_after_release": (("è", ""), ("base", "")),
    }


def test_fire_replica_recovers_after_screen_switch(attempt: _Attempt) -> None:
    """Rebuild from foreign and stale watermarks, then apply an incremental delta."""
    terminal = libvt.Terminal(rows=2, cols=8, profile=DEFAULT_PROFILE)
    peer = libvt.Terminal(rows=2, cols=8, profile=DEFAULT_PROFILE)
    attempt.feed(terminal, "write_base", _BASE)
    attempt.feed(peer, "write_base", _BASE, target="peer")
    foreign = terminal.changes_since(peer.sync_token())
    attempt.expect(
        "foreign_token_reason",
        expected=ResyncReason.TERMINAL_MISMATCH,
        actual=foreign.resync_reason,
    )
    attempt.expect(
        "foreign_token_full_resync", expected=True, actual=foreign.full_resync
    )

    history: list[RowView] = []
    viewport: list[RowView] = []
    foreign.apply_rows(history, viewport)
    attempt.expect(
        "foreign_token_rows",
        expected=("base", ""),
        actual=tuple(row.text for row in viewport),
    )

    attempt.feed(terminal, "enter_alternate", b"\x1b[?1049hALT")
    alternate = terminal.changes_since()
    alternate.apply_rows(history, viewport)
    attempt.feed(terminal, "leave_alternate", b"\x1b[?1049l")
    attempt.expect(
        "replica_before_epoch_recovery",
        expected=("ALT", ""),
        actual=tuple(row.text for row in viewport),
    )
    restored = terminal.changes_since(alternate.token)
    attempt.expect(
        "stale_epoch_reason",
        expected=ResyncReason.EPOCH_CHANGED,
        actual=restored.resync_reason,
    )
    attempt.expect(
        "stale_epoch_full_resync", expected=True, actual=restored.full_resync
    )
    restored.apply_rows(history, viewport)
    attempt.expect(
        "replica_after_epoch_recovery",
        expected=("base", ""),
        actual=tuple(row.text for row in viewport),
    )

    attempt.feed(terminal, "write_second_row", b"\x1b[2;1Hnext")
    incremental = terminal.changes_since(restored.token)
    attempt.expect(
        "incremental_reason",
        expected=ResyncReason.NONE,
        actual=incremental.resync_reason,
    )
    attempt.expect(
        "incremental_dirty_rows", expected=(1,), actual=incremental.dirty_rows
    )
    incremental.apply_rows(history, viewport)
    attempt.expect(
        "replica_after_incremental_update",
        expected=("base", "next"),
        actual=tuple(row.text for row in viewport),
    )
