"""Read the independent observations supplied by tmux capture-pane and its formats."""

from __future__ import annotations

import dataclasses
import itertools
import re
from collections import abc, deque
from dataclasses import dataclass
from types import MappingProxyType

from .. import parser
from ..config import (
    _DEFAULT_CONFIG,
    Config,
    Identity,
    InputBehavior,
    Limits,
    Profile,
    QueryBehavior,
    ScreenBehavior,
    UnicodeBehavior,
)
from ..errors import LimitExceeded
from ..frame import Cursor, Fidelity, Frame, Position, PromptKind, PromptZone, Row
from ..host import reported
from ..style import Style, sgr
from ..terminal import _DEC, _MOUSE_ENCODING, _MOUSE_TRACKING, Terminal
from ..unicode import joins, width as display_width


def parse_version(version: str | tuple[int, int]) -> tuple[int, int]:
    """Read a native release, vendor development tag or numeric version pair."""
    if isinstance(version, tuple):
        if len(version) == 2 and all(type(v) is int and 0 <= v <= 999 for v in version):
            return version
    elif isinstance(version, str):
        parsed = version.strip().removeprefix("tmux ").strip()
        if parsed == "master":
            return 3, 9
        match = re.fullmatch(
            r"(?:next-)?([0-9]{1,3})\.([0-9]{1,3})(?:[a-z]|-[\w.-]+)?", parsed, re.ASCII
        )
        if match:
            return int(match[1]), int(match[2])
    else:
        msg = "tmux version must be a string or an integer pair"
        raise TypeError(msg)
    msg = "invalid tmux version"
    raise ValueError(msg)


def profile(
    version: str | tuple[int, int] = "3.8a",
    *,
    sixel: bool = False,
    clipboard: bool = False,
) -> Profile:
    """Select the inner-pane version, SIXEL build and clipboard advertisement."""
    v = parse_version(version)
    name = (
        version.strip().removeprefix("tmux ").strip()
        if isinstance(version, str)
        else f"{v[0]}.{v[1]}"
    )
    attrs = "1;2" + (";4" if sixel else "") + (";52" if clipboard else "")
    return Profile(
        version="tmux/" + name,
        identity=Identity(
            name="tmux",
            term="tmux-256color",
            da1=f"\x1b[?{attrs}c".encode(),
            da2=b"\x1b[>84;0;0c",
            version_reply=("tmux " + name) if v >= (3, 2) else "",
        ),
        screen=ScreenBehavior(
            pending_wrap_phantom_col=True,
            erase_to_history=True,
            top_margin_scrolls_to_history=True,
            rep_wraps=v >= (3, 9),
            sixel_erase_policy="cell_mask" if v >= (3, 9) else "whole_image",
            dec_soft_reset=False,
            left_right_margins=False,
            reset_active_buffer=True,
            clear_primary_history_on_alt=True,
            relative_horizontal_vertical=False,
            line_edits_home_column=False,
            preserve_alternate_cursor=True,
            column_change="clear",
            xtsave_enabled=False,
            separate_alt_save_cursor=True,
            allow_esc_k_title=True,
        ),
        input=InputBehavior(kitty_keyboard=False),
        unicode=UnicodeBehavior(vs15_narrows=False),
        queries=QueryBehavior(
            status_queries=v >= (3, 9),
            rex_capabilities="?",
            xtgettcap=False,
            decrqss=v >= (3, 6),
            sixel_registers=1024 if sixel else None,
            sixel_geometry=False,
            set_sixel_registers=False,
        ),
    )


PROFILE = profile()

type CaptureData = str | abc.Buffer | abc.Sequence[str | abc.Buffer]
type MetadataValue = str | int | tuple[int, ...] | frozenset[int] | list[int] | None
type Metadata = abc.Mapping[str, MetadataValue] | str

_CAPTURE = "capture"
_FORMAT = [
    "cols",
    "rows",
    "cursor_x",
    "cursor_y",
    "cursor_visible",
    "alternate_on",
    "alternate_saved_x",
    "alternate_saved_y",
    "scroll_region_upper",
    "scroll_region_lower",
    "insert_flag",
    "origin_flag",
    "wrap_flag",
    "keypad_cursor_flag",
    "bracketed_paste_flag",
    "mouse_standard_flag",
    "mouse_button_flag",
    "mouse_any_flag",
    "mouse_sgr_flag",
    "private_modes",
    "pane_tabs",
    "history_size",
    "history_limit",
    "synchronized",
    "output_generation",
]
_MODE_FLAGS = (
    ("keypad_cursor_flag", 1),
    ("origin_flag", 6),
    ("wrap_flag", 7),
    ("cursor_visible", 25),
    ("keypad_flag", 66),
    ("mouse_standard_flag", 1000),
    ("mouse_button_flag", 1002),
    ("mouse_any_flag", 1003),
    ("focus_events_flag", 1004),
    ("mouse_sgr_flag", 1006),
    ("bracketed_paste_flag", 2004),
    ("synchronized", 2026),
    ("insert_flag", 10004),
)
_HIDDEN = frozenset(
    [
        "active_pen_sgr",
        "decom_saved_cursor",
        "decsc_saved_cursor",
        "g0_g3_charsets",
        "gl_shift",
        "grapheme_continuation",
        "kitty_keyboard_flags",
        "preceding_graphic",
        "utf8_prefix",
    ]
)


def _meta(value: Metadata | None) -> dict[str, MetadataValue]:
    if isinstance(value, str):
        parts = value.rstrip("\r\n").split("\t")
        extended = len(parts) >= 31 and parts[25] in (
            "",
            "default",
            "block",
            "underline",
            "bar",
        )
        tail = (
            ["cursor_shape", "cursor_blinking", "keypad_flag", "modify_other_keys"]
            if extended
            else []
        )
        names = [*_FORMAT, *tail, "cwd", "title"]
        entries: dict[str, MetadataValue] = dict(
            zip(names, parts[: len(names)], strict=False)
        )
        if len(parts) > len(names):
            entries["title"] = "\t".join(parts[len(names) - 1 :])
        raw = entries.get("private_modes")
        if raw in ("0", "1"):
            entries["focus_events_flag"] = raw
            del entries["private_modes"]
        return entries
    return dict(value or {})


def _num(value: MetadataValue, default: int | None = None) -> int | None:
    if isinstance(value, int):
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        return int(value)
    return default


def _flag(value: MetadataValue) -> bool | None:
    number = _num(value)
    return bool(number) if number in (0, 1) else None


def _private_modes(value: MetadataValue) -> frozenset[int] | None:
    """Read a complete inventory, treating a blank native format as unknown."""
    if isinstance(value, str):
        if not re.fullmatch(r"\??[0-9]{1,5}(?:,\??[0-9]{1,5})*", value):
            return None
        codes = [int(item.removeprefix("?")) for item in value.split(",")]
    elif isinstance(value, (list, tuple, frozenset)):
        codes = value
    else:
        return None
    if any(
        not isinstance(code, int) or isinstance(code, bool) or not 0 <= code <= 65535
        for code in codes
    ):
        return None
    return frozenset(codes)


def _numbers(value: MetadataValue) -> frozenset[int]:
    if isinstance(value, (tuple, list, frozenset)):
        return frozenset(v for v in value if 0 <= v <= 65535)
    if isinstance(value, str):
        return frozenset(
            int(v)
            for v in value.replace("?", "").split(",")
            if re.fullmatch("[0-9]{1,5}", v)
        )
    return frozenset()


def _lines(data: CaptureData, limits: Limits) -> list[bytes]:
    if isinstance(data, str):
        data = data.encode()
    if isinstance(data, abc.Buffer):
        with memoryview(data) as raw:
            if raw.nbytes > limits.max_checkpoint_bytes:
                msg = "capture exceeds byte ceiling"
                raise LimitExceeded(_CAPTURE, msg)
            lines = raw.tobytes().split(b"\n")
        if lines[-1] == b"":
            lines.pop()
        return [line.removesuffix(b"\r") for line in lines]
    lines = []
    total = 0
    for line in data:
        with memoryview(line.encode() if isinstance(line, str) else line) as raw:
            total += raw.nbytes + 1
            if total > limits.max_checkpoint_bytes:
                msg = "capture exceeds byte ceiling"
                raise LimitExceeded(_CAPTURE, msg)
            lines.append(raw.tobytes().removesuffix(b"\n").removesuffix(b"\r"))
    return lines


@dataclass(frozen=True, slots=True)
class PaneCapture:
    """An imported pane, optional saved primary screen and native evidence."""

    frame: Frame
    pane_id: str | None
    fidelity: Fidelity
    primary: Frame | None = None
    primary_history: tuple[Row, ...] = ()
    metadata: abc.Mapping[str, MetadataValue] = dataclasses.field(
        default_factory=lambda: MappingProxyType({})
    )
    line_flags: tuple[frozenset[str], ...] = ()


@dataclass(slots=True)
class _Rows:
    rows: list[Row]
    flags: list[frozenset[str]]
    missing: set[str]


def _capture_style(style: Style, params: parser.Params) -> Style:
    """Apply tmux's capture-only overline while preserving extended-color channels."""
    groups = params.groups
    normalized = []
    i = 0
    while i < len(groups):
        group = groups[i]
        i += 1
        if group[0] in (38, 48, 58) and len(group) == 1 and i < len(groups):
            encoding = groups[i]
            if encoding in ((2,), (5,)):
                count = 3 if encoding == (2,) else 1
                i += 1
                channels = groups[i : i + count]
                if len(channels) == count and all(len(c) == 1 for c in channels):
                    normalized.extend((group, encoding, *channels))
                    i += count
                continue
        normalized.append((53,) if group == (5, 3) else group)
    return sgr(style, tuple(normalized))


def _paint(
    data: CaptureData,
    *,
    width: int,
    config: Config,
    flagged: bool,
    tabs: frozenset[int] | None,
    old_widths: bool,
) -> _Rows:
    lines = _lines(data, config.limits)
    if (
        len(lines) * width * 16
        > config.limits.max_scrollback_bytes + config.limits.max_cells * 16
    ):
        msg = "capture exceeds row storage ceiling"
        raise LimitExceeded(_CAPTURE, msg)
    term = Terminal(rows=1, cols=width, config=config)
    term._charsets[1] = "0"
    g = term._g
    rows: list[Row] = []
    flags: list[frozenset[str]] = []
    unknown: set[str] = set()
    for raw in lines:
        mask = frozenset[str]()
        if flagged:
            prefix, sep, raw = raw.partition(b" ")
            if not sep or not re.fullmatch(rb"(?:-|[DHOPWX]+)", prefix):
                msg = "invalid capture-pane line flags"
                raise ValueError(msg)
            mask = frozenset(prefix.decode().strip("-"))
        g.lines[:] = [g.blank()]
        g.goto(0, 0)
        for a in term._parser.feed(raw):
            if isinstance(a, parser.Print):
                for ch in a.text:
                    if old_widths and ch == "\ufe0f" and g.anchor is not None:
                        base = g.lines[0][g.anchor.col].text
                        if display_width(base + ch) > display_width(base):
                            unknown.add("grapheme_widths")
                    if g.pending and (
                        g.anchor is None or not joins(g.lines[0][g.anchor.col].text, ch)
                    ):
                        continue
                    term._dispatch(parser.Print(ch))
            elif (
                type(a) is parser.Csi
                and a.final == "m"
                and not (a.prefix or a.intermediates)
            ):
                term._pen = _capture_style(term._pen, a.params)
            elif isinstance(a, parser.Osc) and a.code == 8:
                term._dispatch(a)
            elif isinstance(a, parser.Execute):
                if a.byte in (14, 15):
                    term._dispatch(a)
                elif a.byte == 9:
                    unknown.add("historical_tabstops")
                    stops = g.tabs if tabs is None else tabs
                    x = g.x
                    next_stop = min((n for n in stops if n > x), default=width - 1)
                    for _ in range(max(0, min(next_stop, width - 1) - x)):
                        g.put(" ", term._pen, term._link, False, term._modes)
        rows.append(dataclasses.replace(g.lines[0], wrapped="W" in mask))
        flags.append(mask)
    return _Rows(rows, flags, unknown)


def _unwrite(row: Row, start: int) -> Row:
    return dataclasses.replace(
        row,
        cells=row.cells[:start]
        + tuple(
            dataclasses.replace(c, written=False, _origin=0) for c in row.cells[start:]
        ),
    )


def _merge(main: _Rows, other: _Rows) -> bool:
    if len(main.rows) != len(other.rows) or main.flags != other.flags:
        return False
    assembled = []
    for row, styled in zip(main.rows, other.rows, strict=True):
        end = row.text_used
        if row.cells[:end] != styled.cells[:end] or any(
            c.text != " " for c in styled.cells[end:]
        ):
            return False
        assembled.append(
            dataclasses.replace(
                row, cells=(*row.cells[:end], *_unwrite(styled, end).cells[end:])
            )
        )
    main.rows = assembled
    main.missing.update(other.missing)
    return True


def _joined_text(
    data: CaptureData, config: Config, tabs: frozenset[int] | None
) -> list[str]:
    lines = []
    graphics = False
    for raw in _lines(data, config.limits):
        pieces = []
        col = 0
        for token in parser.Parser(limits=config.limits).feed(raw):
            if isinstance(token, parser.Print):
                text = (
                    "".join(_DEC.get(ch, ch) for ch in token.text)
                    if graphics
                    else token.text
                )
                pieces.append(text)
                col += sum(
                    max(0, display_width(ch, config.profile.unicode)) for ch in text
                )
            elif isinstance(token, parser.Execute):
                if token.byte in (14, 15):
                    graphics = token.byte == 14
                elif token.byte == 9:
                    next_col = (
                        min((n for n in tabs if n > col), default=col)
                        if tabs is not None
                        else col + 8 - col % 8
                    )
                    pieces.append(" " * (next_col - col))
                    col = next_col
        lines.append("".join(pieces))
    return lines


def _joined(rows: list[Row], logical: list[str], *, trimmed: bool) -> list[Row] | None:
    result = []
    index = 0
    at = 0
    for row in rows:
        if index >= len(logical):
            return None
        target = logical[index]
        value = row.text
        plain = value.rstrip(" ")
        if not target.startswith(plain, at):
            return None
        end = at + len(plain)
        removed = len(value) - len(plain)
        while removed and target.startswith(" ", end):
            removed -= 1
            end += 1
        wrap = end < len(target)
        if (wrap and end == at) or (trimmed and removed):
            return None
        result.append(
            dataclasses.replace(_unwrite(row, row.text_used - removed), wrapped=wrap)
        )
        if wrap:
            at = end
        else:
            index += 1
            at = 0
    return result if index == len(logical) and at == 0 else None


def _screen(
    data: CaptureData,
    *,
    config: Config,
    cols: int,
    flagged: bool,
    trim: bool,
    untrimmed: CaptureData | None,
    joined: CaptureData | None,
    tabs: frozenset[int] | None,
    old_widths: bool,
) -> tuple[_Rows, bool]:
    main = _paint(
        data,
        width=cols,
        config=config,
        flagged=flagged,
        tabs=tabs,
        old_widths=old_widths,
    )
    wraps = flagged
    if trim:
        paired = untrimmed is not None and _merge(
            main,
            _paint(
                untrimmed,
                width=cols,
                config=config,
                flagged=flagged,
                tabs=tabs,
                old_widths=old_widths,
            ),
        )
        if not paired and any(r.text_used < cols for r in main.rows):
            main.missing.add("trailing_cells")
    elif any(row.text.endswith(" ") for row in main.rows):
        main.missing.add("trailing_cells")
    if joined is not None and not flagged:
        aligned = _joined(main.rows, _joined_text(joined, config, tabs), trimmed=trim)
        if aligned is not None:
            main.rows = aligned
            wraps = True
    if not trim and (not wraps or flagged):
        main.rows = [
            _unwrite(r, r.text_used - len(r.text) + len(r.text.rstrip(" ")))
            for r in main.rows
        ]
    for i in range(len(main.rows) - 1):
        row = main.rows[i]
        if row.wrapped and row.text_used == cols - 1 and main.rows[i + 1][0].width == 2:
            spacer = dataclasses.replace(
                row[-1], text="", width=0, role="spacer", written=True, _origin=0
            )
            main.rows[i] = dataclasses.replace(row, cells=(*row.cells[:-1], spacer))
    return main, wraps


def _number_rows(rows: tuple[Row, ...], primary: bool) -> tuple[Row, ...]:
    """Scope imported row and grapheme identities to this captured buffer."""
    result = []
    origin = 0
    for number, row in enumerate(rows, 1):
        cells = []
        for cell in row:
            if cell._origin:
                if cell.width:
                    origin += 1
                cells.append(
                    dataclasses.replace(cell, _origin=origin if primary else -origin)
                )
            else:
                cells.append(cell)
        result.append(dataclasses.replace(row, identity=number, cells=tuple(cells)))
    return tuple(result)


def _prompt_zones(
    flags: abc.Iterable[frozenset[str]], first: int, limit: int
) -> tuple[PromptZone, ...]:
    if not limit:
        return ()
    marks = deque[PromptZone](maxlen=limit)
    for absolute, row_flags in enumerate(flags, first):
        if "P" in row_flags:
            marks.append(PromptZone(PromptKind.PROMPT_START, absolute, 0))
        if "O" in row_flags:
            marks.append(PromptZone(PromptKind.COMMAND_EXECUTED, absolute, 0))
    return tuple(marks)


def decode_capture(
    data: CaptureData,
    /,
    *,
    rows: int = 24,
    cols: int = 80,
    metadata: Metadata | None = None,
    profile: Profile = PROFILE,
    flagged: bool = False,
    trim_trailing: bool = False,
    untrimmed_capture: CaptureData | None = None,
    joined_capture: CaptureData | None = None,
    history_lines: int | None = None,
    scrollback: int | None = None,
    saved_primary_capture: CaptureData | None = None,
    saved_primary_untrimmed_capture: CaptureData | None = None,
    saved_primary_joined_capture: CaptureData | None = None,
    saved_primary_flagged: bool | None = None,
    saved_primary_trim_trailing: bool | None = None,
    post_metadata: Metadata | None = None,
    tmux_version: str | tuple[int, int] | None = None,
    limits: Limits = _DEFAULT_CONFIG.limits,
) -> PaneCapture:
    """Decode a tmux viewport and the capture evidence supplied for this pane."""
    meta = _meta(metadata)
    if (h := _num(meta.get("rows"))) is not None:
        rows = h
    if (w := _num(meta.get("cols"))) is not None:
        cols = w
    cap = (
        scrollback if scrollback is not None else _num(meta.get("history_limit"), 2000)
    )
    if cap is None or cap < 0 or (history_lines is not None and history_lines < 0):
        msg = "history limits must be nonnegative"
        raise ValueError(msg)
    config = Config(profile=profile, limits=limits, scrollback=cap)
    term = Terminal(rows=rows, cols=cols, config=config)
    old_widths = tmux_version is None or parse_version(tmux_version) < (3, 5)
    tabs = _numbers(meta["pane_tabs"]) if meta.get("pane_tabs") is not None else None
    paint, wraps = _screen(
        data,
        config=config,
        cols=cols,
        flagged=flagged,
        trim=trim_trailing,
        untrimmed=untrimmed_capture,
        joined=joined_capture,
        tabs=tabs,
        old_widths=old_widths,
    )
    historic = _num(meta.get("history_size"), 0) or 0
    requested = min(history_lines, historic) if history_lines is not None else historic
    active_count = len(paint.rows)
    complete = active_count >= requested + rows
    history_count = max(0, active_count - rows)
    if (
        not flagged
        and untrimmed_capture is None
        and not isinstance(data, (str, abc.Buffer))
        and history_count < requested <= active_count
    ):
        history_count = requested
    primary_origin = max(historic, history_count)
    for row in paint.rows[max(0, history_count - cap) : history_count]:
        term._primary.remember(row)
    primary_history = tuple(term._primary.history)
    grid = paint.rows[history_count : history_count + rows]
    grid.extend(term._g.blank() for _ in range(rows - len(grid)))
    missing = set(_HIDDEN) | paint.missing
    key_mode = meta.get("modify_other_keys")
    level = _num(key_mode)
    if isinstance(key_mode, str):
        level = {"VT10x": 0, "Ext 1": 1, "Ext 2": 2}.get(key_mode, level)
    if level in (0, 1, 2):
        meta["modify_other_keys"] = level
    else:
        missing.add("modify_other_keys")
    if tabs is None:
        missing.add("pane_tabs")
    private = _private_modes(meta.get("private_modes"))
    if private is None:
        missing.add("private_modes")
    modes = set(private or ())
    modes.discard(10004)  # IRM is ANSI mode 4, outside the DEC private inventory.
    for name, mode in _MODE_FLAGS:
        raw = meta.get(name)
        if name == "cursor_visible" and name not in meta:
            raw = meta.get("cursor_flag")
        flag = _flag(raw)
        if flag is None:
            if private is None or name == "insert_flag":
                missing.add(name)
        elif flag:
            modes.add(mode)
        else:
            modes.discard(mode)
    shape = meta.get("cursor_shape")
    if shape == "default":
        shape = "block"
    elif not isinstance(shape, str) or shape not in ("block", "underline", "bar"):
        missing.add("cursor_shape")
        shape = "block"
    blinking = _flag(meta.get("cursor_blinking"))
    if blinking is None:
        missing.add("cursor_blinking")
    alternate = _flag(meta.get("alternate_on"))
    if alternate is None:
        missing.add("alternate_on")

    for group in (_MOUSE_TRACKING, _MOUSE_ENCODING):
        enabled = group & modes
        if enabled:
            modes.difference_update(enabled)
            modes.add(max(enabled))

    def cursor(y: MetadataValue, x: MetadataValue) -> Cursor | None:
        row, col = _num(y), _num(x)
        if (
            row is None
            or col is None
            or not (0 <= row < 0xFFFFFFFF and 0 <= col < 0xFFFFFFFF)
        ):
            return None
        return Cursor(
            Position(max(0, min(rows - 1, row)), max(0, min(cols - 1, col))),
            "cursor_visible" in missing or 25 in modes,
            shape,
            blinking is not False,
            col >= cols and ("wrap_flag" in missing or 7 in modes),
        )

    cur = cursor(meta.get("cursor_y"), meta.get("cursor_x"))
    after = _meta(post_metadata)
    gen = _num(meta.get("output_generation"))
    agreed = gen is not None and gen == _num(after.get("output_generation"))
    alt = alternate is True
    saved = None
    if saved_primary_capture is not None:
        saved, sw = _screen(
            saved_primary_capture,
            config=config,
            cols=cols,
            flagged=flagged if saved_primary_flagged is None else saved_primary_flagged,
            trim=trim_trailing
            if saved_primary_trim_trailing is None
            else saved_primary_trim_trailing,
            untrimmed=saved_primary_untrimmed_capture,
            joined=saved_primary_joined_capture,
            tabs=tabs,
            old_widths=old_widths,
        )
        missing.update(saved.missing)
        if len(saved.rows) < rows:
            complete = False
            missing.add("saved_primary_screen")
        wraps = wraps and sw
    elif alt:
        missing.add("saved_primary_screen")
    if not complete:
        missing.add("capture_rows")
    if not wraps or not complete:
        missing.add("soft_wraps")
    fidelity = Fidelity(
        complete
        and not bool(
            {"trailing_cells", "historical_tabstops", "grapheme_widths"} & missing
        ),
        complete and wraps,
        agreed,
        frozenset(missing) if cur else frozenset((*missing, "cursor_position")),
    )
    cwd = meta.get("cwd")
    title = meta.get("title", meta.get("pane_title"))
    first_abs = primary_origin - len(primary_history)
    history_flags = paint.flags[history_count - len(primary_history) : history_count]

    def zones(view_flags: abc.Iterable[frozenset[str]]) -> tuple[PromptZone, ...]:
        return _prompt_zones(
            itertools.chain(history_flags, view_flags),
            first_abs,
            limits.max_shell_marks,
        )

    frame = dataclasses.replace(
        term.frame,
        grid=tuple(grid),
        cursor=cur,
        history=() if alt else primary_history,
        _scrolled=0 if alt else primary_origin,
        prompt_zones=()
        if alt
        else zones(paint.flags[history_count : history_count + rows]),
        buffer_kind="alternate" if alt else "primary",
        modes=frozenset(modes),
        cwd=reported(cwd.encode(), "tmux") if isinstance(cwd, str) and cwd else None,
        title=title if isinstance(title, str) else "",
        icon_title=None,
        window_name=None,
        input_state=None,
        fidelity=fidelity,
    )
    primary = None
    if saved is not None:
        output = saved.rows[-rows:]
        output.extend(term._g.blank() for _ in range(rows - len(output)))
        saved_cursor = cursor(
            meta.get("alternate_saved_y"), meta.get("alternate_saved_x")
        )
        primary = dataclasses.replace(
            frame,
            grid=tuple(output),
            buffer_kind="primary",
            history=primary_history,
            _scrolled=primary_origin,
            prompt_zones=zones(saved.flags[-rows:]),
            cursor=saved_cursor,
            fidelity=dataclasses.replace(
                fidelity,
                unavailable=frozenset(missing)
                if saved_cursor
                else frozenset((*missing, "cursor_position")),
            ),
        )
    if alt:
        frame = dataclasses.replace(frame, grid=_number_rows(frame.grid, False))
        if primary:
            stored = _number_rows(primary_history + primary.grid, True)
            primary_history = stored[: len(primary_history)]
            primary = dataclasses.replace(
                primary, grid=stored[len(primary_history) :], history=primary_history
            )
        else:
            primary_history = _number_rows(primary_history, True)
    else:
        stored = _number_rows(primary_history + frame.grid, True)
        primary_history = stored[: len(primary_history)]
        frame = dataclasses.replace(
            frame, grid=stored[len(primary_history) :], history=primary_history
        )
    ident = meta.get("pane_id")
    normalized = {k: tuple(v) if isinstance(v, list) else v for k, v in meta.items()}
    return PaneCapture(
        frame,
        ident if isinstance(ident, str) else None,
        fidelity,
        primary,
        primary_history,
        MappingProxyType(normalized),
        tuple(paint.flags),
    )
