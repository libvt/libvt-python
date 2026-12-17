"""Build and decode native tmux command batches without opening a connection."""

from __future__ import annotations

import dataclasses
import re
import secrets
from collections import abc
from dataclasses import dataclass
from types import MappingProxyType

from ..config import _DEFAULT_CONFIG, Limits
from ..frame import Frame, Rect, Size
from ..style import Color, Indexed, Style, sgr
from .tmux_capture import (
    CaptureData,
    MetadataValue,
    PaneCapture,
    SavedPrimaryCapture,
    _lines,
    decode_capture,
    parse_version,
    profile,
)
from .tmux_window import (
    Layout,
    PaneBorder,
    _is_lines,
    _is_status,
    compose,
    parse_layout,
)

type _Args = tuple[str, ...]
type _Step = tuple[str, _Args]
type _Output = abc.Mapping[str, list[bytes]]
_DEFAULT_LIMITS = _DEFAULT_CONFIG.limits


class _CaptureRaceError(ValueError):
    """The native source changed before the capture bracket closed."""


def _target(target: str | None) -> _Args:
    if target is None:
        return ()
    if not target or any(ch in target for ch in "\r\n\0"):
        msg = "invalid tmux command target"
        raise ValueError(msg)
    return "-t", target


def _nonce(value: str | None) -> str:
    if value is None:
        return "libvt_" + secrets.token_hex(16)
    if not re.fullmatch(r"[a-zA-Z0-9_-]{8,96}", value):
        msg = "invalid tmux command nonce"
        raise ValueError(msg)
    return value


@dataclass(frozen=True, slots=True)
class CaptureCommand[T]:
    """A tmux argv and a decoder for that invocation's standard output."""

    nonce: str
    _steps: tuple[_Step, ...]
    _decode: abc.Callable[[_Output], T]
    _limits: Limits

    @property
    def argv(self) -> tuple[str, ...]:
        """Return arguments after the tmux executable and its socket options."""
        args: list[str] = []
        for label, command in self._steps:
            args.extend(("display-message", "-p", self.nonce + ":" + label, ";"))
            # The tmux CLI treats a trailing semicolon as its own command separator.
            args.extend(
                arg[:-1] + "\\;" if arg.endswith(";") else arg for arg in command
            )
            args.append(";")
        args.extend(("display-message", "-p", self.nonce + ":end"))
        return tuple(args)

    def parse(self, output: CaptureData) -> T:
        """Decode the complete bounded response and reject ambiguous boundaries."""
        lines = _lines(output, self._limits)
        marker = (self.nonce + ":").encode("ascii")
        labels = [label for label, _ in self._steps] + ["end"]
        markers = {marker + label.encode("ascii"): i for i, label in enumerate(labels)}
        sections: dict[str, list[bytes]] = {}
        section = -1
        for line in lines:
            number = markers.get(line)
            if number is not None:
                if number != section + 1:
                    msg = "ambiguous or incomplete tmux command response"
                    raise ValueError(msg)
                section = number
                sections[labels[number]] = []
            elif 0 <= section < len(self._steps):
                sections[labels[section]].append(line)
            elif line:
                msg = "incomplete tmux command response"
                raise ValueError(msg)
        if section != len(self._steps):
            msg = "incomplete tmux command response"
            raise ValueError(msg)
        return self._decode(sections)


_PANE_FIELDS = {
    "pane_id": "pane_id",
    "pane_pid": "pane_pid",
    "version": "version",
    "rows": "pane_height",
    "cols": "pane_width",
    "cursor_x": "cursor_x",
    "cursor_y": "cursor_y",
    "cursor_visible": "cursor_flag",
    "alternate_on": "alternate_on",
    "alternate_saved_x": "alternate_saved_x",
    "alternate_saved_y": "alternate_saved_y",
    "scroll_region_upper": "scroll_region_upper",
    "scroll_region_lower": "scroll_region_lower",
    "insert_flag": "insert_flag",
    "origin_flag": "origin_flag",
    "wrap_flag": "wrap_flag",
    "keypad_cursor_flag": "keypad_cursor_flag",
    "bracketed_paste_flag": "bracket_paste_flag",
    "mouse_standard_flag": "mouse_standard_flag",
    "mouse_button_flag": "mouse_button_flag",
    "mouse_any_flag": "mouse_all_flag",
    "mouse_sgr_flag": "mouse_sgr_flag",
    "private_modes": "pane_private_modes",
    "pane_tabs": "pane_tabs",
    "history_size": "history_size",
    "history_limit": "history_limit",
    "synchronized": "synchronized_output_flag",
    "output_generation": "pane_output_generation",
    "cursor_shape": "cursor_shape",
    "cursor_blinking": "cursor_blinking",
    "keypad_flag": "keypad_flag",
    "modify_other_keys": "pane_key_mode",
}
_THEME_NAMES = (
    "themeblack",
    "themewhite",
    "themelightgrey",
    "themedarkgrey",
    "themegreen",
    "themeyellow",
    "themered",
    "themeblue",
    "themecyan",
    "thememagenta",
)
_WINDOW_FIELDS = (
    "window_id",
    "window_width",
    "window_height",
    "window_zoomed_flag",
    "pane-border-lines",
    "pane-border-status",
    "window_layout",
    "pane_id",
    "client_colours",
    *("cf:" + name for name in _THEME_NAMES),
)
_GEOMETRY_FIELDS = (
    "pane_id",
    "pane_index",
    "pane_left",
    "pane_top",
    "pane_width",
    "pane_height",
    "pane_active",
    "pane_floating_flag",
    "E:pane-border-style",
    "E:pane-active-border-style",
    "E:pane-border-format",
)


def _format(fields: abc.Iterable[str]) -> str:
    return "\t".join("#{" + key + "}" for key in fields)


def _only(lines: list[bytes]) -> str:
    if len(lines) != 1:
        msg = "incomplete tmux metadata record"
        raise ValueError(msg)
    return lines[0].decode("utf-8", "replace")


def _pane_plan(
    target: str | None,
    version: str | tuple[int, int],
    history: int | None,
    saved_primary: bool,
    limits: Limits,
    prefix: str = "",
) -> tuple[tuple[_Step, ...], abc.Callable[[_Output], PaneCapture]]:
    if history is not None and type(history) is not int:
        msg = "history_lines must be an integer or None"
        raise TypeError(msg)
    if history is not None and history < 0:
        msg = "history_lines must be nonnegative"
        raise ValueError(msg)
    native = parse_version(version)
    flagged = native >= (3, 7)
    trimmed = native >= (3, 4)
    address = _target(target)
    query = ("display-message", "-p", *address)
    meta = (*query, _format(_PANE_FIELDS.values()))
    steps: list[_Step] = [
        (prefix + "before", meta),
        (prefix + "cwd", (*query, "#{pane_current_path}")),
        (prefix + "title", (*query, "#{pane_title}")),
    ]
    for saved in (False, True) if saved_primary else (False,):
        start = "0" if saved else "-" if history is None else str(-history)
        base = (
            "capture-pane",
            "-S",
            start,
            "-E",
            "-",
            "-e",
            "-p",
            *(("-a", "-q") if saved else ()),
            *address,
        )
        name = prefix + ("saved" if saved else "active")
        columns = ("-N", *(("-F",) if flagged else ()))
        steps.append((name, (*base, *columns, *(("-T",) if trimmed else ()))))
        if trimmed:
            steps.append((name + "_untrimmed", (*base, *columns)))
        if not flagged:
            steps.append((name + "_joined", (*base, "-J")))
    steps.append((prefix + "after", meta))

    def decode(records: _Output) -> PaneCapture:
        def read_meta(key: str) -> dict[str, MetadataValue]:
            fields = _only(records[prefix + key]).split("\t")
            if len(fields) != len(_PANE_FIELDS):
                msg = "incomplete tmux pane metadata"
                raise ValueError(msg)
            return dict(zip(_PANE_FIELDS, fields, strict=True))

        before, after = read_meta("before"), read_meta("after")
        if (
            before["pane_id"] != after["pane_id"]
            or before["pane_pid"] != after["pane_pid"]
        ):
            msg = "tmux pane occupant changed during capture"
            raise _CaptureRaceError(msg)
        before.update(
            (key, b"\n".join(records[prefix + key]).decode("utf-8", "replace"))
            for key in ("cwd", "title")
        )
        saved = records.get(prefix + "saved") if before["alternate_on"] == "1" else None
        return decode_capture(
            records[prefix + "active"],
            metadata=before,
            post_metadata=after,
            flagged=flagged,
            trim_trailing=trimmed,
            untrimmed_capture=records.get(prefix + "active_untrimmed"),
            joined_capture=records.get(prefix + "active_joined"),
            saved_primary=(
                SavedPrimaryCapture(
                    capture=saved,
                    untrimmed=records.get(prefix + "saved_untrimmed"),
                    joined=records.get(prefix + "saved_joined"),
                )
                if saved is not None
                else None
            ),
            tmux_version=version,
            profile=profile(version),
            history_lines=history,
            limits=limits,
        )

    return tuple(steps), decode


def capture_pane(
    target: str | None = None,
    *,
    tmux_version: str | tuple[int, int] = "3.4",
    history_lines: int | None = None,
    include_saved_primary: bool = True,
    nonce: str | None = None,
    limits: Limits = _DEFAULT_LIMITS,
) -> CaptureCommand[PaneCapture]:
    """Collect a pane, its history and saved primary in a single invocation.

    Defaults to tmux ``"3.4"`` so captures work on tmux 3.4-3.6 servers where
    ``capture-pane -F`` is unavailable; pass a server version such as ``"3.7"``
    or ``"3.8a"`` when querying newer servers to enable ``-F`` line flags.
    """
    steps, decode = _pane_plan(
        target, tmux_version, history_lines, include_saved_primary, limits
    )
    return CaptureCommand(_nonce(nonce), steps, decode, limits)


def _list_steps(target: str | None, prefix: str) -> tuple[_Step, ...]:
    address = _target(target)
    return (
        (
            prefix + "window",
            ("display-message", "-p", *address, _format(_WINDOW_FIELDS)),
        ),
        (prefix + "panes", ("list-panes", *address, "-F", _format(_GEOMETRY_FIELDS))),
    )


def _theme_colors(depth: str, codes: list[str]) -> tuple[tuple[str, Color], ...]:
    """Read the client's theme from tmux foreground SGR formats."""
    if not depth:
        return ()
    colors: list[tuple[str, Color]] = []
    for name, code in zip(_THEME_NAMES, codes, strict=True):
        matched = re.fullmatch(r"\x1b\[([0-9]{1,3}(?:;[0-9]{1,3}){0,4})m", code)
        if not matched:
            continue
        groups = tuple((int(n),) for n in matched[1].split(";"))
        color = sgr(Style(), groups).fg
        if depth == "256" and isinstance(color, tuple):
            # The first sixteen colors belong to the user's terminal.
            rgb = color
            palette = _DEFAULT_CONFIG.theme.palette
            nearest = min(
                range(16, 256),
                key=lambda i: sum(
                    (a - b) ** 2 for a, b in zip(rgb, palette[i], strict=True)
                ),
            )
            color = Indexed(nearest)
        colors.append((name, color))
    return tuple(colors)


def _list_result(records: _Output, prefix: str) -> Layout:
    fields = _only(records[prefix + "window"]).split("\t")
    if len(fields) != len(_WINDOW_FIELDS):
        msg = "incomplete tmux window metadata"
        raise ValueError(msg)
    name, width, height, zoom, lines, status, raw, active, depth, *colors = fields
    if not _is_lines(lines) or not _is_status(status):
        msg = "invalid native tmux border metadata"
        raise ValueError(msg)
    layout = parse_layout(
        raw,
        window_id=name,
        active=active,
        zoomed=zoom == "1",
        border_lines=lines,
        border_status=status,
    )
    panes: list[tuple[str, Rect]] = []
    indexes: list[tuple[str, int]] = []
    floating = list(layout.floating)
    borders: list[tuple[str, PaneBorder]] = []
    for encoded in records[prefix + "panes"]:
        info = encoded.decode("utf-8", "replace").split("\t", len(_GEOMETRY_FIELDS) - 1)
        if len(info) != len(_GEOMETRY_FIELDS):
            msg = "incomplete tmux pane geometry"
            raise ValueError(msg)
        pane, idx, x, y, w, h, focused, raised, inactive, active_style, label = info
        borders.append((pane, PaneBorder(inactive, active_style, label)))
        panes.append((pane, Rect(int(y), int(x), int(h), int(w))))
        indexes.append((pane, int(idx)))
        if focused == "1":
            active = pane
        if raised == "1" and pane not in floating:
            floating.append(pane)
    order = {p: n for n, (p, _) in enumerate(layout.panes)}
    panes.sort(key=lambda pair: order.get(pair[0], len(order)))
    return dataclasses.replace(
        layout,
        size=Size(int(height), int(width)),
        panes=tuple(panes),
        indexes=tuple(indexes),
        borders=tuple(borders),
        _theme=_theme_colors(depth, colors),
        active=active,
        floating=tuple(floating),
    )


def list_window(
    target: str | None = None,
    *,
    nonce: str | None = None,
    limits: Limits = _DEFAULT_LIMITS,
) -> CaptureCommand[Layout]:
    """Read a window's dimensions, layout, focus and visible pane rectangles."""
    return CaptureCommand(
        _nonce(nonce),
        _list_steps(target, ""),
        lambda data: _list_result(data, ""),
        limits,
    )


@dataclass(frozen=True, slots=True)
class WindowCapture:
    """A composed window, its pane evidence and the sampled layout bracket."""

    frame: Frame
    layout: Layout
    panes: abc.Mapping[str, PaneCapture]
    layout_stable: bool


def capture_window(
    layout: Layout,
    *,
    tmux_version: str | tuple[int, int] = "3.4",
    history_lines: int | None = 0,
    refresh_layout: bool = False,
    nonce: str | None = None,
    limits: Limits = _DEFAULT_LIMITS,
) -> CaptureCommand[WindowCapture]:
    """Collect addressed panes in one queue and check focus and layout on both sides.

    Defaults to tmux ``"3.4"`` so captures omit ``capture-pane -F`` on tmux
    3.4-3.6 servers; pass ``tmux_version`` from the live server when available.
    """
    steps = list(_list_steps(layout.window_id, "before_"))
    decoders = {}
    for i, (name, _) in enumerate(layout.panes):
        pane_steps, decode = _pane_plan(
            name, tmux_version, history_lines, True, limits, f"p{i}_"
        )
        steps.extend(pane_steps)
        decoders[name] = decode
    steps.extend(_list_steps(layout.window_id, "after_"))

    def collect(records: _Output) -> WindowCapture:
        before = _list_result(records, "before_")
        after = _list_result(records, "after_")
        stable = (
            before == after
            and layout.size == before.size
            and layout.zoomed == before.zoomed
            and layout.border_lines == before.border_lines
            and layout.border_status == before.border_status
        )
        if layout.borders:
            stable &= (
                layout.borders == before.borders and layout._theme == before._theme
            )
        if layout.active is not None:
            stable &= layout.active == before.active
        if layout.descriptor is not None:
            stable &= layout.descriptor == before.descriptor
        else:
            stable &= layout.panes == before.panes
        selected = before if refresh_layout else layout
        if not selected.borders:
            selected = dataclasses.replace(
                selected, borders=before.borders, _theme=before._theme
            )
        panes = {name: decode(records) for name, decode in decoders.items()}
        return WindowCapture(
            compose(selected, panes, tmux_version=tmux_version),
            selected,
            MappingProxyType(panes),
            stable,
        )

    return CaptureCommand(_nonce(nonce), tuple(steps), collect, limits)


__all__ = [
    "CaptureCommand",
    "WindowCapture",
    "capture_pane",
    "capture_window",
    "list_window",
]
