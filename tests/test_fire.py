"""Direct FIRE cases for terminal state, replies, and resynchronization."""

from __future__ import annotations

import collections.abc
import dataclasses
import json
import pathlib
import sys
import typing as t

import pytest

import libvt
from libvt.config import DEFAULT_PROFILE, Limits, Policy
from libvt.exc import UnsafePasteError
from libvt.screen import Cell, RowView
from libvt.style import AnsiColor, Color, IndexedColor, RgbColor
from libvt.terminal import ResyncReason, ScreenDelta, Snapshot
from tests.fire_interaction_vectors import (
    INPUT_CASES,
    RESIZE_CASES,
    InputCase,
    ResizeCase,
)
from tests.fire_protocol_vectors import RENDITION_CASES, REPLY_CASES
from tests.fire_state_vectors import DELTA_CASES, PUBLICATION_CASES, DeltaCase
from tests.fire_vectors import (
    CURSOR_CASES,
    GRID_CASES,
    PARSING_CASES,
    CellCheck,
    FrameCase,
    Value as _Value,
)

_POSITION_CURSOR = b"\x1b[2;4H"
_MOVE_DOWN_TWO = b"\x1b[2B"
_MOVE_DOWN_ONE = b"\x1b[1B"
_RELEASE = b"\x1b[?2026l"
_BASE = b"base"
_HELD_UPDATE = b"\x1b[?2026h\r\x1b[2K\xc3\xa8\x1b[6n"

# ECMA-48, fifth edition, §§8.3.19 and 8.3.21. Wire (2, 4) is (1, 3)
# in libvt. CUD advances the zero-based row by two and leaves col at three.
_CURSOR_EXPECTED = {"start_position": (1, 3), "cursor_after_move": (3, 3)}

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

type _OperationValue = _Value | dict[str, str | int | bool | None] | None


class _Attempt:
    def __init__(self, *, bytewise: bool) -> None:
        self.bytewise = bytewise
        self.settings: dict[str, _Value] = {}
        self.viewports: dict[str, dict[str, int]] = {}
        self.feeds: list[dict[str, str]] = []
        self.operations: list[dict[str, _OperationValue]] = []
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

    def record_operation(self, action: str, **fields: _OperationValue) -> None:
        self.operations.append(
            {"action": action, "after_feeds": len(self.feeds), **fields}
        )


def _encode_bytes(value: bytes) -> dict[str, str]:
    return {"bytes_hex": value.hex()}


@pytest.fixture(params=(False, True), ids=("whole-action", "one-byte"))
def attempt(
    request: pytest.FixtureRequest, tmp_path: pathlib.Path
) -> t.Iterator[_Attempt]:
    """Write each case's feed calls and named observations for inspection."""
    trace = _Attempt(bytewise=request.param is True)
    yield trace
    partition = "one-byte" if trace.bytewise else "whole-action"
    if request.param is None:
        partition = "semantic-only"
    evidence = {
        "pytest_node": request.node.nodeid,
        "attempt": tmp_path.name,
        "partition": partition,
        "libvt_version": libvt.__version__,
        "python_version": sys.version.split()[0],
        "profile": "DEFAULT_PROFILE",
        "encoding": "utf-8",
        "ambiguous_width": DEFAULT_PROFILE.unicode.ambiguous_width,
        "settings": trace.settings,
        "viewports": trace.viewports,
        "feeds": trace.feeds,
        "operations": trace.operations,
        "checks": trace.checks,
    }
    (tmp_path / "fire.json").write_text(
        json.dumps(evidence, default=_encode_bytes, ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8",
    )


def _state(snapshot: Snapshot) -> dict[str, _Value]:
    return {
        "geometry": (snapshot.rows, snapshot.cols),
        "rows": snapshot.lines,
        "cursor": (snapshot.cursor.row, snapshot.cursor.col),
        "pending_wrap": snapshot.cursor.pending_wrap,
        "cursor_visible": snapshot.cursor.visible,
        "cursor_shape": snapshot.cursor.shape.value,
        "cursor_blinking": snapshot.cursor.blinking,
        "title": snapshot.title,
        "cwd": snapshot.cwd,
        "alt": snapshot.active_is_alt,
        "history": tuple(row.text for row in snapshot.history),
        "scrolled_viewport": snapshot.viewport(offset=1).lines,
        "wrapped": tuple(row for row in range(snapshot.rows) if snapshot[row].wrapped),
        "fg_rgb": snapshot.appearance.fg_rgb,
        "bg_rgb": snapshot.appearance.bg_rgb,
        "reverse_video": snapshot.appearance.reverse_video,
    }


def _color(color: Color) -> str:
    if isinstance(color, AnsiColor):
        return f"ansi:{int(color)}"
    if isinstance(color, IndexedColor):
        return f"index:{color.index}"
    if isinstance(color, RgbColor):
        return f"rgb:{color.r:02x}{color.g:02x}{color.b:02x}"
    return "default"


def _cell_state(cell: Cell) -> dict[str, _Value]:
    style = cell.style
    return {
        "text": cell.text,
        "width": cell.width,
        "protected": cell.protected,
        "fg": _color(style.fg),
        "bg": _color(style.bg),
        "underline_color": _color(style.underline_color),
        "underline": int(style.underline),
        "bold": style.bold,
        "dim": style.dim,
        "italic": style.italic,
        "blink": style.blink,
        "reverse": style.reverse,
        "hidden": style.hidden,
        "strikethrough": style.strikethrough,
        "overline": style.overline,
        "has_hyperlink": cell.hyperlink is not None,
        "link_uri": cell.hyperlink.uri if cell.hyperlink else "",
        "link_id": cell.hyperlink.id if cell.hyperlink else "",
    }


def _check_snapshot(
    attempt: _Attempt,
    name: str,
    snapshot: Snapshot,
    fields: dict[str, _Value],
    cells: tuple[CellCheck, ...] = (),
    additional: dict[str, _Value] | None = None,
) -> None:
    state = _state(snapshot)
    if additional is not None:
        state.update(additional)
    expected = {f"{name}.{key}": value for key, value in fields.items()}
    actual = {f"{name}.{key}": value for key, value in state.items()}
    for check in cells:
        prefix = f"{name}.cell[{check.row},{check.col}]"
        expected.update(
            {f"{prefix}.{key}": value for key, value in check.expected.items()}
        )
        actual.update(
            {
                f"{prefix}.{key}": value
                for key, value in _cell_state(snapshot[check.row, check.col]).items()
            }
        )
    assert attempt.differences(expected, actual) == {}


def _check_terminal(
    attempt: _Attempt,
    name: str,
    terminal: libvt.Terminal,
    fields: dict[str, _Value],
    cells: tuple[CellCheck, ...] = (),
) -> None:
    working = terminal.snapshot()
    additional = {}
    if any(key.startswith("committed_") for key in fields):
        additional.update(
            {
                f"committed_{key}": value
                for key, value in _state(terminal.committed).items()
            }
        )
    if "replies" in fields:
        additional["replies"] = terminal.drain_replies()
    if "alternate_buffer_rows" in fields:
        additional["alternate_buffer_rows"] = terminal.screens.alternate.lines
    _check_snapshot(attempt, name, working, fields, cells, additional)


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(case, id=case.name)
        for case in (
            *PARSING_CASES,
            *CURSOR_CASES,
            *GRID_CASES,
            *RENDITION_CASES,
            *REPLY_CASES,
            *PUBLICATION_CASES,
        )
    ],
)
def test_fire_frame(attempt: _Attempt, case: FrameCase) -> None:
    """Replay an authored byte vector and compare its named checkpoints."""
    rows, cols = case.size
    terminal = libvt.Terminal(rows=rows, cols=cols, profile=DEFAULT_PROFILE)
    if case.setup:
        attempt.feed(terminal, "setup", case.setup)
    for checkpoint in case.steps:
        if checkpoint.data:
            attempt.feed(terminal, checkpoint.name, checkpoint.data)
        _check_terminal(
            attempt, checkpoint.name, terminal, checkpoint.expected, checkpoint.cells
        )


@pytest.mark.parametrize(
    ("attempt", "case"),
    [
        pytest.param(bytewise, case, id=f"{schedule}-{case.name}")
        for case in INPUT_CASES
        for bytewise, schedule in (
            ((False, "whole-action"), (True, "one-byte"))
            if any(step.setup for step in case.steps)
            else ((None, "semantic-only"),)
        )
    ],
    indirect=["attempt"],
)
def test_fire_input(attempt: _Attempt, case: InputCase) -> None:
    """Check encoded bytes at the application-facing boundary."""
    terminal = libvt.Terminal(
        rows=8,
        cols=16,
        profile=DEFAULT_PROFILE,
        limits=Limits(max_keyboard_stack=case.keyboard_stack),
    )
    attempt.settings.update(
        max_keyboard_stack=case.keyboard_stack,
        cell_width_px=DEFAULT_PROFILE.screen.cell_width_px,
        cell_height_px=DEFAULT_PROFILE.screen.cell_height_px,
    )
    attempt.viewports["main"] = {"rows": terminal.rows, "cols": terminal.cols}
    for step in case.steps:
        if step.setup:
            attempt.feed(terminal, step.name, step.setup)
        attempt.record_operation(
            "encode",
            checkpoint=step.name,
            event_type=type(step.event).__name__,
            event=dataclasses.asdict(step.event),
        )
        try:
            observed: _Value = terminal.encode(step.event)
        except UnsafePasteError:
            observed = "UnsafePasteError"
        attempt.expect(
            f"{step.name}.encoded_input", expected=step.expected, actual=observed
        )


@pytest.mark.parametrize(
    "case", [pytest.param(case, id=case.name) for case in RESIZE_CASES]
)
def test_fire_resize(attempt: _Attempt, case: ResizeCase) -> None:
    """Check native geometry changes and the readability of the pre-resize view."""
    rows, cols = case.size
    profile = dataclasses.replace(
        DEFAULT_PROFILE,
        screen=dataclasses.replace(
            DEFAULT_PROFILE.screen, reflow_on_resize=case.profile_reflow
        ),
    )
    terminal = libvt.Terminal(
        rows=rows, cols=cols, profile=profile, scrollback=case.scrollback
    )
    attempt.settings.update(
        scrollback=case.scrollback,
        reflow_on_resize=case.profile_reflow,
        cell_width_px=profile.screen.cell_width_px,
        cell_height_px=profile.screen.cell_height_px,
    )
    attempt.feed(terminal, "setup", case.setup)
    saved = terminal.snapshot()
    before = case.before | {"geometry": case.size}
    _check_snapshot(attempt, "before", saved, before)
    initial_delta = None
    history: list[RowView] = []
    viewport: list[RowView] = []
    if case.replica_after is not None:
        attempt.settings["replica_view"] = "working"
        attempt.record_operation("initialize_replica")
        initial_delta = terminal.changes_since(view="working")
        initial_delta.apply_rows(history, viewport)
    if "replies" in case.after:
        # Isolate notifications caused by resize from any pending setup replies.
        attempt.record_operation("drain_replies", reply_bytes=terminal.drain_replies())
    resized_rows, resized_cols = case.size_after
    attempt.record_operation(
        "resize", rows=resized_rows, cols=resized_cols, reflow=case.reflow
    )
    terminal.resize(rows=resized_rows, cols=resized_cols, reflow=case.reflow)
    _check_terminal(
        attempt,
        "after",
        terminal,
        case.after | {"geometry": case.size_after},
        case.cells,
    )
    _check_snapshot(attempt, "saved_snapshot", saved, before)
    if initial_delta is not None and case.replica_after is not None:
        before_rows = tuple(row.text for row in viewport)
        before_widths = tuple(len(row) for row in viewport)
        attempt.record_operation("update_replica")
        resized_delta = terminal.changes_since(initial_delta.token, view="working")
        resized_delta.apply_rows(history, viewport)
        assert (
            attempt.differences(
                {f"replica.{key}": value for key, value in case.replica_after.items()},
                {
                    "replica.before_rows": before_rows,
                    "replica.before_widths": before_widths,
                    "replica.full_resync": resized_delta.full_resync,
                    "replica.reason": resized_delta.resync_reason.value,
                    "replica.rows": tuple(row.text for row in viewport),
                    "replica.widths": tuple(len(row) for row in viewport),
                },
            )
            == {}
        )
    if case.final is not None:
        attempt.feed(terminal, "finish", case.finish)
        _check_terminal(attempt, "finish", terminal, case.final)


def _replica_state(
    snapshot: Snapshot, history: list[RowView], viewport: list[RowView]
) -> dict[str, _Value]:
    return _state(snapshot) | {
        "rows": tuple(row.text for row in viewport),
        "history": tuple(row.text for row in history),
    }


def _delta_state(delta: ScreenDelta) -> dict[str, _Value]:
    return {
        "reason": delta.resync_reason.value,
        "full_resync": delta.full_resync,
        "has_changes": delta.has_changes,
        "dirty_rows": delta.dirty_rows,
        "cursor_changed": delta.cursor_changed,
        "modes_changed": delta.modes_changed,
        "metadata_changed": delta.metadata_changed,
        "appearance_changed": delta.appearance_changed,
        "viewport_scroll_up": delta.viewport_scroll_up,
        "history_cleared": delta.history_cleared,
        "history_evicted": delta.history_evicted,
        "new_history": tuple(row.text for row in delta.new_history),
    }


@pytest.mark.parametrize(
    "case", [pytest.param(case, id=case.name) for case in DELTA_CASES]
)
def test_fire_delta(attempt: _Attempt, case: DeltaCase) -> None:
    """Update a cached replica and check that its old snapshot remains readable."""
    rows, cols = case.size
    terminal = libvt.Terminal(
        rows=rows, cols=cols, scrollback=case.scrollback, profile=DEFAULT_PROFILE
    )
    attempt.settings.update(
        scrollback=case.scrollback, token_view=case.token_view, delta_view=case.view
    )
    attempt.feed(terminal, "setup", case.setup)
    initial = terminal.changes_since(view=case.token_view)
    history: list[RowView] = []
    viewport: list[RowView] = []
    initial.apply_rows(history, viewport)
    before = _replica_state(initial.snapshot, history, viewport)

    attempt.feed(terminal, "update", case.update)
    delta = terminal.changes_since(initial.token, view=case.view)
    delta.apply_rows(history, viewport)
    after = _replica_state(delta.snapshot, history, viewport) | _delta_state(delta)
    after["repeated_read_changed"] = terminal.changes_since(
        delta.token, view=case.view
    ).has_changes
    saved = _state(initial.snapshot)

    expected: dict[str, _Value] = {
        "reason": "none",
        "full_resync": False,
        "repeated_read_changed": False,
    } | case.after
    assert (
        attempt.differences(
            {f"before.{key}": value for key, value in case.before.items()}
            | {f"saved_snapshot.{key}": value for key, value in case.before.items()}
            | {f"after.{key}": value for key, value in expected.items()},
            {f"before.{key}": value for key, value in before.items()}
            | {f"saved_snapshot.{key}": value for key, value in saved.items()}
            | {f"after.{key}": value for key, value in after.items()},
        )
        == {}
    )


def test_fire_incremental_token_tracks_each_view(attempt: _Attempt) -> None:
    """Resume two consumers after each has read a different set of changes."""
    terminal = libvt.Terminal(rows=2, cols=8, profile=DEFAULT_PROFILE)
    attempt.feed(terminal, "initial_rows", b"\x1b[31mink\r\nlog")
    working_start = terminal.sync_token(view="working")
    initial = terminal.changes_since(view="committed")
    history: list[RowView] = []
    viewport: list[RowView] = []
    initial.apply_rows(history, viewport)

    attempt.feed(terminal, "hold_and_edit_first_row", b"\x1b[?2026h\x1b[1;1Hoak")
    first = terminal.changes_since(working_start, view="working")
    attempt.expect("working_first_rows", expected=(0,), actual=first.dirty_rows)
    attempt.expect(
        "committed_during_hold",
        expected=False,
        actual=terminal.changes_since(initial.token).has_changes,
    )
    attempt.expect(
        "working_read_again",
        expected=False,
        actual=terminal.changes_since(first.token, view="working").has_changes,
    )

    attempt.feed(terminal, "edit_second_row", b"\x1b[2;1Hmap")
    second = terminal.changes_since(first.token, view="working")
    attempt.expect("working_next_rows", expected=(1,), actual=second.dirty_rows)
    attempt.expect(
        "working_text", expected=("oak", "map"), actual=second.snapshot.lines
    )

    attempt.feed(terminal, "publish_both_edits", _RELEASE)
    published = terminal.changes_since(initial.token)
    published.apply_rows(history, viewport)
    attempt.expect("published_rows", expected=(0, 1), actual=published.dirty_rows)
    attempt.expect(
        "published_replica_ink",
        expected="ansi:1",
        actual=_color(viewport[0][0].style.fg),
    )
    attempt.expect(
        "published_read_again",
        expected=False,
        actual=terminal.changes_since(published.token).has_changes,
    )

    attempt.feed(terminal, "repaint_same_word", b"\x1b[1;1H\x1b[32moak")
    latest = terminal.changes_since(published.token)
    latest.apply_rows(history, viewport)
    attempt.expect("published_next_rows", expected=(0,), actual=latest.dirty_rows)
    attempt.expect(
        "published_text", expected=("oak", "map"), actual=latest.snapshot.lines
    )
    attempt.expect(
        "repainted_replica_ink",
        expected="ansi:2",
        actual=_color(viewport[0][0].style.fg),
    )
    attempt.expect(
        "saved_snapshot_ink",
        expected="ansi:1",
        actual=_color(published.snapshot[0, 0].style.fg),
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
