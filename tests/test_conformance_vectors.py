"""Replay authored byte, input, resize and row-update vectors through a Terminal.

Each vector table is a list of hand-written cases. A byte vector says what the
terminal shows after a stream of bytes. An input vector says what the terminal
sends for a key, mouse, focus or paste event. A resize vector says how both
buffers reshape. An update vector says what a row-by-row reader must be told
after a change. These tests run every case against the real emulator and compare
named projections of the published frame.
"""

from __future__ import annotations

import dataclasses
import typing as t

import pytest

import libvt
from libvt import host
from libvt.config import Config, Limits, Profile, ScreenBehavior
from libvt.errors import UnsafePasteError
from libvt.frame import CellPixels, Frame, Row, RowChanges
from libvt.style import AnsiColor, Indexed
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
    Value,
    step,
)

type _Observed = Value | None

# The vectors measure replies in 8 by 16 pixel cells.
_PIXELS = CellPixels(8, 16)
_HOLD = b"\x1b[?2026h"
_RELEASE = b"\x1b[?2026l"


# ECMA-48, fifth edition, sections 8.3.19 and 8.3.21: CUP 2;4 lands on zero-based
# (1, 3) and CUD advances the row by the count while the column stays put.
_CURSOR_DOWN_BY_COUNT = FrameCase(
    "cursor-cud-moves-by-count",
    (
        step("place-cursor", b"\x1b[2;4H", cursor=(1, 3)),
        step("move-down", b"\x1b[2B", cursor=(3, 3)),
    ),
    size=(6, 9),
)

_FRAME_CASES = (
    *PARSING_CASES,
    *CURSOR_CASES,
    _CURSOR_DOWN_BY_COUNT,
    *GRID_CASES,
    *RENDITION_CASES,
    *REPLY_CASES,
    *PUBLICATION_CASES,
)

# The vectors say "terminal_mismatch" for a baseline from another terminal and
# "epoch_changed" when a reset replaces the whole screen. A resize now reports
# its own geometry change.
_REASONS: dict[str, str | None] = {
    "none": None,
    "terminal_mismatch": "foreign revision",
    "epoch_changed": "epoch changed",
    "history_evicted": "history evicted",
}
_RESIZE_REASONS = _REASONS | {"epoch_changed": "geometry changed"}


def _color(color: AnsiColor | Indexed | tuple[int, int, int] | None) -> str:
    if color is None:
        return "default"
    if isinstance(color, AnsiColor):
        return f"ansi:{int(color)}"
    if isinstance(color, Indexed):
        return f"index:{color.index}"
    red, green, blue = color
    return f"rgb:{red:02x}{green:02x}{blue:02x}"


def _cell_state(frame: Frame, row: int, col: int) -> dict[str, _Observed]:
    cell = frame.grid[row][col]
    style = cell.style
    link = cell.hyperlink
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
        "hidden": style.conceal,
        "strikethrough": style.strike,
        "overline": style.overline,
        "has_hyperlink": link is not None,
        "link_uri": link.uri if link else "",
        "link_id": (link.id or "") if link else "",
    }


def _texts(rows: t.Iterable[Row]) -> tuple[str, ...]:
    return tuple(row.text for row in rows)


def _directory(frame: Frame) -> str:
    if frame.cwd is None:
        return ""
    path = host.directory_path(frame.cwd, flavor="posix", authorities=())
    return "" if path is None else str(path)


def _state(frame: Frame) -> dict[str, _Observed]:
    cursor = frame.cursor
    assert cursor is not None
    theme = frame.appearance.theme
    return {
        "geometry": (frame.rows, frame.cols),
        "rows": frame.lines,
        "cursor": (cursor.row, cursor.col),
        "pending_wrap": cursor.pending_wrap,
        "cursor_visible": cursor.visible,
        "cursor_shape": cursor.shape,
        "cursor_blinking": cursor.blinking,
        "title": frame.title,
        "cwd": _directory(frame),
        "alt": frame.buffer_kind == "alternate",
        "history": _texts(frame.history),
        "scrolled_viewport": frame.viewport(offset=1).lines,
        "wrapped": tuple(i for i, row in enumerate(frame.grid) if row.wrapped),
        "fg_rgb": tuple(theme.foreground),
        "bg_rgb": tuple(theme.background),
        "reverse_video": frame.appearance.reverse,
    }


def _working_state(terminal: libvt.Terminal) -> dict[str, _Observed]:
    """Project the working frame, with scrollback read from the primary buffer."""
    frame = terminal.working_frame()
    state = _state(frame)
    if frame.buffer_kind == "alternate":
        state["history"] = _texts(terminal.working_frame(buffer="primary").history)
    return state


def _differences(
    expected: t.Mapping[str, _Observed], observed: t.Mapping[str, _Observed]
) -> dict[str, tuple[_Observed, _Observed]]:
    return {
        name: (value, observed.get(name))
        for name, value in expected.items()
        if observed.get(name) != value
    }


def _check_terminal(
    terminal: libvt.Terminal,
    label: str,
    expected: t.Mapping[str, Value],
    cells: tuple[CellCheck, ...] = (),
) -> None:
    """Compare the named fields and cells that a vector expects right now."""
    observed = _working_state(terminal)
    if any(name.startswith("committed_") for name in expected):
        observed |= {
            f"committed_{name}": value for name, value in _state(terminal.frame).items()
        }
    if "replies" in expected:
        observed["replies"] = terminal.take_replies()
    if "alternate_buffer_rows" in expected:
        observed["alternate_buffer_rows"] = terminal.working_frame(
            buffer="alternate"
        ).lines
    wanted: dict[str, _Observed] = {f"{label}.{k}": v for k, v in expected.items()}
    seen: dict[str, _Observed] = {f"{label}.{k}": v for k, v in observed.items()}
    frame = terminal.working_frame()
    for check in cells:
        prefix = f"{label}.cell[{check.row},{check.col}]"
        wanted |= {f"{prefix}.{k}": v for k, v in check.expected.items()}
        seen |= {
            f"{prefix}.{k}": v
            for k, v in _cell_state(frame, check.row, check.col).items()
        }
    assert _differences(wanted, seen) == {}


def _feed(terminal: libvt.Terminal, data: bytes, *, bytewise: bool) -> None:
    if bytewise:
        for offset in range(len(data)):
            terminal.feed(data[offset : offset + 1])
    else:
        terminal.feed(data)


@pytest.mark.parametrize("bytewise", [False, True], ids=["whole", "one-byte"])
@pytest.mark.parametrize(
    "case", [pytest.param(case, id=case.name) for case in _FRAME_CASES]
)
def test_frame_vectors(case: FrameCase, bytewise: bool) -> None:
    """Each byte vector shows the same frame whole or fed one byte at a time."""
    rows, cols = case.size
    terminal = libvt.Terminal(rows=rows, cols=cols, cell_pixels=_PIXELS)
    if case.setup:
        _feed(terminal, case.setup, bytewise=bytewise)
    for checkpoint in case.steps:
        if checkpoint.data:
            _feed(terminal, checkpoint.data, bytewise=bytewise)
        _check_terminal(
            terminal, checkpoint.name, checkpoint.expected, checkpoint.cells
        )


@pytest.mark.parametrize(
    "case", [pytest.param(case, id=case.name) for case in INPUT_CASES]
)
def test_input_vectors(case: InputCase) -> None:
    """Key, mouse, focus and paste events encode under the modes set by output."""
    terminal = libvt.Terminal(
        rows=8,
        cols=16,
        cell_pixels=_PIXELS,
        config=Config(limits=Limits(max_keyboard_depth=case.keyboard_stack)),
    )
    for each in case.steps:
        if each.setup:
            terminal.feed(each.setup)
        try:
            observed: bytes | str = terminal.encode(each.event)
        except UnsafePasteError:
            observed = "UnsafePasteError"
        assert observed == each.expected, each.name


@pytest.mark.parametrize(
    "case", [pytest.param(case, id=case.name) for case in RESIZE_CASES]
)
def test_resize_vectors(case: ResizeCase) -> None:
    """Resizing reflows or crops both buffers and leaves earlier frames readable."""
    rows, cols = case.size
    screen = dataclasses.replace(ScreenBehavior(), reflow_on_resize=case.profile_reflow)
    terminal = libvt.Terminal(
        rows=rows,
        cols=cols,
        cell_pixels=_PIXELS,
        config=Config(profile=Profile(screen=screen), scrollback=case.scrollback),
    )
    terminal.feed(case.setup)
    saved = terminal.working_frame()
    before = case.before | {"geometry": case.size}
    assert _differences(before, _state(saved)) == {}

    history: list[Row] = []
    viewport: list[Row] = []
    if case.replica_after is not None:
        saved.row_changes_since().apply_rows(history, viewport)
    if "replies" in case.after:
        # Keep replies queued by the setup out of the resize notification.
        terminal.take_replies()

    new_rows, new_cols = case.size_after
    terminal.resize(rows=new_rows, cols=new_cols, reflow=case.reflow)
    _check_terminal(
        terminal, "after", case.after | {"geometry": case.size_after}, case.cells
    )
    assert _differences(before, _state(saved)) == {}

    if case.replica_after is not None:
        old_rows, old_widths = _texts(viewport), tuple(len(row) for row in viewport)
        changes = terminal.working_frame().row_changes_since(saved)
        changes.apply_rows(history, viewport)
        expected: dict[str, _Observed] = dict(case.replica_after)
        expected["reason"] = _RESIZE_REASONS[str(expected["reason"])]
        observed: dict[str, _Observed] = {
            "before_rows": old_rows,
            "before_widths": old_widths,
            "full_resync": changes.full_rebuild,
            "reason": changes.reason,
            "rows": _texts(viewport),
            "widths": tuple(len(row) for row in viewport),
        }
        assert _differences(expected, observed) == {}

    if case.final is not None:
        terminal.feed(case.finish)
        _check_terminal(terminal, "finish", case.final)


def _view(terminal: libvt.Terminal, name: str) -> Frame:
    return terminal.frame if name == "committed" else terminal.working_frame()


def _replica_state(
    frame: Frame, history: list[Row], viewport: list[Row]
) -> dict[str, _Observed]:
    return _state(frame) | {"rows": _texts(viewport), "history": _texts(history)}


def _change_state(changes: RowChanges) -> dict[str, _Observed]:
    return {
        "reason": changes.reason,
        "full_resync": changes.full_rebuild,
        "has_changes": changes.has_changes,
        "dirty_rows": changes.dirty_rows,
        "cursor_changed": changes.cursor_changed,
        "modes_changed": changes.modes_changed,
        "metadata_changed": changes.metadata_changed,
        "appearance_changed": changes.appearance_changed,
        "viewport_scroll_up": changes.scroll_rows,
        "history_cleared": changes.history_cleared,
        "history_evicted": changes.history_evicted,
        "new_history": _texts(changes.new_history),
    }


@pytest.mark.parametrize(
    "case", [pytest.param(case, id=case.name) for case in DELTA_CASES]
)
def test_row_change_vectors(case: DeltaCase) -> None:
    """A row replica that applies the reported changes matches the new frame."""
    rows, cols = case.size
    terminal = libvt.Terminal(
        rows=rows, cols=cols, config=Config(scrollback=case.scrollback)
    )
    terminal.feed(case.setup)
    initial = _view(terminal, case.token_view)
    history: list[Row] = []
    viewport: list[Row] = []
    initial.row_changes_since().apply_rows(history, viewport)
    before = _replica_state(initial, history, viewport)

    terminal.feed(case.update)
    current = _view(terminal, case.view)
    changes = current.row_changes_since(initial)
    changes.apply_rows(history, viewport)
    after = _replica_state(current, history, viewport) | _change_state(changes)
    after["repeated_read_changed"] = (
        _view(terminal, case.view).row_changes_since(current).has_changes
    )

    expected: dict[str, _Observed] = {
        "reason": None,
        "full_resync": False,
        "repeated_read_changed": False,
    } | {
        name: _REASONS[value] if name == "reason" and isinstance(value, str) else value
        for name, value in case.after.items()
    }
    assert _differences(case.before, before) == {}
    assert _differences(case.before, _state(initial)) == {}
    assert _differences(expected, after) == {}


def test_published_and_working_baselines_advance_independently() -> None:
    """A held update reaches the working reader only, then the published one."""
    terminal = libvt.Terminal(rows=2, cols=8)
    terminal.feed(b"\x1b[31mink\r\nlog")
    published = terminal.frame
    working = terminal.working_frame()
    history: list[Row] = []
    viewport: list[Row] = []
    published.row_changes_since().apply_rows(history, viewport)

    terminal.feed(_HOLD + b"\x1b[1;1Hoak")
    assert terminal.working_frame().row_changes_since(working).dirty_rows == (0,)
    assert not terminal.frame.row_changes_since(published).has_changes

    terminal.feed(b"\x1b[2;1Hmap")
    terminal.feed(_RELEASE)
    released = terminal.frame.row_changes_since(published)
    released.apply_rows(history, viewport)
    assert released.dirty_rows == (0, 1)
    assert _texts(viewport) == ("oak", "map")
    assert viewport[0][0].style.fg == AnsiColor.RED
    assert not terminal.frame.row_changes_since(released.frame).has_changes

    # The same word in another color still dirties its row.
    terminal.feed(b"\x1b[1;1H\x1b[32moak")
    repainted = terminal.frame.row_changes_since(released.frame)
    repainted.apply_rows(history, viewport)
    assert repainted.dirty_rows == (0,)
    assert viewport[0][0].style.fg == AnsiColor.GREEN
    assert released.frame.grid[0][0].style.fg == AnsiColor.RED


def test_replica_rebuilds_after_foreign_revision_and_buffer_switch() -> None:
    """A reader rebuilds from a foreign or stale baseline, then follows increments."""
    terminal = libvt.Terminal(rows=2, cols=8)
    peer = libvt.Terminal(rows=2, cols=8)
    terminal.feed(b"base")
    peer.feed(b"base")
    history: list[Row] = []
    viewport: list[Row] = []

    foreign = terminal.frame.row_changes_since(peer.frame)
    assert foreign.reason == "foreign revision"
    assert foreign.full_rebuild
    foreign.apply_rows(history, viewport)
    assert _texts(viewport) == ("base", "")

    terminal.feed(b"\x1b[?1049hALT")
    alternate = terminal.frame
    alternate.row_changes_since().apply_rows(history, viewport)
    assert _texts(viewport) == ("ALT", "")
    terminal.feed(b"\x1b[?1049l")
    restored = terminal.frame.row_changes_since(alternate)
    assert restored.reason == "buffer changed"
    assert restored.full_rebuild
    restored.apply_rows(history, viewport)
    assert _texts(viewport) == ("base", "")

    terminal.feed(b"\x1b[2;1Hnext")
    incremental = terminal.frame.row_changes_since(restored.frame)
    assert incremental.reason is None
    assert incremental.dirty_rows == (1,)
    incremental.apply_rows(history, viewport)
    assert _texts(viewport) == ("base", "next")


def test_held_update_reply_and_peer_isolation() -> None:
    """A reply asked for during a hold is queued once for its own terminal only."""
    terminal = libvt.Terminal(rows=2, cols=8)
    peer = libvt.Terminal(rows=2, cols=8)
    peer.feed(b"peer")
    terminal.feed(b"base")
    before_hold = terminal.frame

    terminal.feed(_HOLD + b"\r\x1b[2K\xc3\xa8\x1b[6n")
    assert peer.take_replies() == b""
    assert terminal.take_replies() == b"\x1b[1;2R"
    assert terminal.take_replies() == b""

    terminal.feed(_RELEASE)
    assert terminal.frame.lines == ("è", "")
    assert before_hold.lines == ("base", "")
    assert peer.frame.lines == ("peer", "")
