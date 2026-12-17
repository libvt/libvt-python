"""Checkpoint schema 2: emulator state as named JSON fields.

The schema is specified in ``docs/topics/checkpoint-format.md`` without reference to
Python objects, so another language can write or read it. This module is the Python
writer and reader. The writer reads state through attributes only and never
serializes ``vars()``. The reader returns the field mapping that
``recording._install`` consumes, so schema 2 and the earlier object-graph format
share one installer and one set of recipient bounds.

Everything in the output is a function of the emulator state, never of how the
state was reached: no source number, publication counter, object identity, cache,
compression form or interpreter detail is written. Rows live in one table of
distinct row values, in order of first reference. A holder refers to a row by index,
so the table is also where shared rows are recorded.
"""

from __future__ import annotations

import base64
import binascii
import codecs
import dataclasses
import json
import re
import typing as t

from . import (
    _notifications,
    config,
    frame,
    graphics,
    host,
    input as keyboard,
    modes,
    parser as vt_parser,
    status,
    style,
)
from ._packed import (
    _CHAR,
    _COLUMN,
    _EMPTY,
    _EXTRA,
    _PROTECTED,
    _ROLES,
    _WIDTHS,
    _WRITTEN,
    PackedCells,
    PackedRow,
    Viewport,
    as_packed,
    blank_columns,
    blank_metrics,
)
from .errors import CheckpointError
from .grid import Grid, _same_row_objects
from .terminal import Boundary, HoldToken, _ShellRun

if t.TYPE_CHECKING:
    from .config import Limits
    from .terminal import Terminal

FORMAT = 2
SCHEMA = "state/2"
_I64 = (1 << 63) - 1
_I31 = (1 << 31) - 1
_PARSER_STATES = frozenset(
    (
        *("ground", "esc", "csi", "dcs_header", "csi_ignore", "dcs_ignore"),
        *("dcs", "osc", "apc", "ignored", "rename"),
    )
)
_DEFAULT_KIND = 1 << 2  # a normal, width-1, unwritten, unprotected column
_ROLE_IDS = {name: number for number, name in enumerate(_ROLES)}
_SPECIAL_KIND_MASK = 0b1111  # role and width bits; the others are flags


def _fail(what: str) -> t.NoReturn:
    msg = f"invalid checkpoint: {what}"
    raise CheckpointError(msg)


def _b64(data: bytes | bytearray) -> str:
    return base64.b64encode(bytes(data)).decode("ascii")


def _color(value: style.Color) -> object:
    if value is None:
        return None
    if isinstance(value, style.AnsiColor):
        return {"ansi": int(value)}
    if isinstance(value, style.Indexed):
        return {"index": value.index}
    return {"rgb": list(value)}


_STYLE_DEFAULTS = style.Style()
_STYLE_FIELDS = tuple(f.name for f in dataclasses.fields(style.Style))


def _style(value: style.Style) -> dict[str, object]:
    out: dict[str, object] = {}
    for name in _STYLE_FIELDS:
        item = getattr(value, name)
        if item == getattr(_STYLE_DEFAULTS, name) and type(item) is type(
            getattr(_STYLE_DEFAULTS, name)
        ):
            continue
        if name in ("fg", "bg", "underline_color"):
            out[name] = _color(item)
        elif name == "underline":
            out[name] = int(item)
        else:
            out[name] = bool(item)
    return out


def _link(value: style.Hyperlink | None) -> object:
    return None if value is None else {"id": value.id, "uri": value.uri}


def _rgb(value: tuple[int, int, int]) -> list[int]:
    return [int(c) for c in value]


def _theme(value: config.Theme) -> dict[str, object]:
    return {
        "background": _rgb(value.background),
        "cursor": _rgb(value.cursor),
        "foreground": _rgb(value.foreground),
        "palette": "".join(f"{r:02x}{g:02x}{b:02x}" for r, g, b in value.palette),
        "scheme": value.scheme,
    }


def _plain(value: object) -> object:
    """Write a configuration value: records by field name, bytes as base64."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: _plain(getattr(value, f.name)) for f in dataclasses.fields(value)
        }
    if isinstance(value, (bytes, bytearray)):
        return _b64(value)
    if isinstance(value, tuple):
        return [_plain(v) for v in value]
    if isinstance(value, frozenset):
        return sorted(value)
    return value


def _config(value: config.Config) -> dict[str, object]:
    for part in (value.profile, value.policy, value.limits):
        if type(part) not in (
            config.Profile,
            config.Policy,
            config.Limits,
        ):
            msg = "a terminal inside a limited replay cannot be saved"
            raise CheckpointError(msg)
    out = {
        f.name: _plain(getattr(value, f.name))
        for f in dataclasses.fields(value)
        if f.name != "theme"
    }
    out["theme"] = _theme(value.theme)
    return out


class _Links:
    """The checkpoint's link table: one entry per hyperlink object the state holds.

    Retained-byte accounting charges a link once for each run of neighbouring cells
    that hold the same object, so two links with equal text stay two entries.
    """

    def __init__(self) -> None:
        self.table: list[object] = []
        self._by_object: dict[int, int] = {}
        self._keep: list[style.Hyperlink] = []  # holds each id() stable while writing

    def ref(self, link: style.Hyperlink | None) -> int:
        """Return a link's table position, adding it on first sight; 0 is no link."""
        if link is None:
            return 0
        number = self._by_object.get(id(link))
        if number is None:
            self.table.append(_link(link))
            number = self._by_object[id(link)] = len(self.table)
            self._keep.append(link)
        return number


class _Rows:
    """The checkpoint's row table: one entry per distinct row value."""

    def __init__(self) -> None:
        self.links = _Links()
        self.table: list[dict[str, object]] = []
        self._by_value: dict[str, int] = {}
        self._by_object: dict[int, int] = {}
        self._keep: list[frame.Row] = []  # holds each id() stable while writing

    def ref(self, row: frame.Row) -> int:
        number = self._by_object.get(id(row))
        if number is None:
            record = _row(row, self.links)
            key = json.dumps(record, sort_keys=True, separators=(",", ":"))
            number = self._by_value.get(key)
            if number is None:
                number = self._by_value[key] = len(self.table)
                self.table.append(record)
            self._by_object[id(row)] = number
            self._keep.append(row)
        return number

    def refs(self, rows: t.Iterable[frame.Row]) -> list[int]:
        return [self.ref(row) for row in rows]


def _rle(values: list[int]) -> list[int]:
    out: list[int] = []
    for value in values:
        if out and out[-2] == value:
            out[-1] += 1
        else:
            out += [value, 1]
    return out


def _role(name: str) -> int:
    number = _ROLE_IDS.get(name)
    if number is None:
        msg = f"unsupported cell role {name!r}"
        raise CheckpointError(msg)
    return number


_Part = tuple[str, int, int, bool, bool, style.Style, style.Hyperlink | None, int]


def _cell_parts(row: frame.Row) -> tuple[int, list[_Part]]:
    """Read each used column as (text, role, width, ..., origin) without a cell.

    A packed row is read from its column bytes: only an exceptional column (a
    hyperlink, a cluster of several scalars, an odd width) is a ``Cell``. Any other
    row falls back to its public cells.
    """
    columns = getattr(row, "_columns", None)
    out: list[_Part] = []
    if isinstance(columns, PackedCells):
        data = columns.raw()
        used = -(-len(data.rstrip(b"\x00")) // _COLUMN.size)
        styles, extras = columns.styles, columns.extras
        for index, (word, pen, origin) in enumerate(_COLUMN.iter_unpack(data)):
            if index >= used:
                break
            if word & _EXTRA:
                cell = extras[index]
                out.append(
                    (
                        cell.text,
                        _role(cell.role),
                        cell.width,
                        cell.written,
                        cell.protected,
                        cell.style,
                        cell.hyperlink,
                        cell._origin,
                    )
                )
                continue
            role = (word >> 21) & 3
            code = word & _CHAR
            out.append(
                (
                    "" if code == _EMPTY else chr(code ^ 32),
                    role,
                    _WIDTHS[role],
                    bool(word & _WRITTEN),
                    bool(word & _PROTECTED),
                    styles[pen],
                    None,
                    origin,
                )
            )
        return len(data) // _COLUMN.size, out
    cells = list(row.cells)
    while cells and cells[-1] == frame.BLANK and cells[-1]._origin == 0:
        cells.pop()
    out.extend(
        (
            cell.text,
            _role(cell.role),
            cell.width,
            cell.written,
            cell.protected,
            cell.style,
            cell.hyperlink,
            cell._origin,
        )
        for cell in cells
    )
    return len(row), out


def _row(row: frame.Row, links: _Links) -> dict[str, object]:
    cols, parts = _cell_parts(row)
    record: dict[str, object] = {
        "cols": cols,
        "identity": row.identity,
        "wrapped": bool(row.wrapped),
    }
    if row._reflow_glyph:
        record["glyph"] = row._reflow_glyph
    if not parts:
        return record
    palette: dict[style.Style, int] = {_STYLE_DEFAULTS: 0}
    texts, kinds, pens, ties, origins = [], [], [], [], []
    previous = 0
    for text, role, width, written, protected, cell_style, link, origin in parts:
        texts.append(text)
        kinds.append(role | width << 2 | written << 4 | protected << 5)
        pens.append(palette.setdefault(cell_style, len(palette)))
        ties.append(links.ref(link))
        origins.append(origin - previous)
        previous = origin
    if any(t != " " for t in texts):
        record["text"] = "".join(texts) if all(len(t) == 1 for t in texts) else texts
    if any(k != _DEFAULT_KIND for k in kinds):
        record["kind"] = _rle(kinds)
    if len(palette) > 1:
        record["style"] = _rle(pens)
        record["styles"] = [_style(s) for s in list(palette)[1:]]
    if any(ties):
        record["link"] = _rle(ties)
    if any(origins):
        record["origin"] = _rle(origins)
    return record


def _position(value: tuple[int, int]) -> list[int]:
    return [int(value[0]), int(value[1])]


def _cursor_save(
    value: tuple[int, int, bool, style.Style, style.Hyperlink | None, bool],
    links: _Links,
) -> object:
    y, x, pending, pen, link, protected = value
    return {
        "link": links.ref(link),
        "pen": _style(pen),
        "pending": bool(pending),
        "protected": bool(protected),
        "x": x,
        "y": y,
    }


def _charset_save(value: tuple[tuple[str, ...], int, int | None]) -> object:
    sets, active, single = value
    return {"active": active, "single_shift": single, "sets": list(sets)}


def _csi(value: vt_parser.Csi) -> object:
    return {
        "discarded_colons": value.params._discarded_colons,
        "final": value.final,
        "groups": [list(g) for g in value.params.groups],
        "intermediates": value.intermediates,
        "prefix": value.prefix,
    }


def _command(value: frame.Command | None) -> object:
    if value is None:
        return None
    return {
        "exit_code": value.exit_code,
        "output": {"complete": value.output.complete, "text": value.output.text},
        "text": value.text,
    }


def _shell(value: frame.Shell) -> object:
    return {
        "commands": [_command(c) for c in value.commands],
        "current": _command(value.current),
        "last_finished": _command(value.last_finished),
    }


def _status(value: status.ProgramStatus) -> object:
    return {
        "app": value.app,
        "effective_app": value.effective_app,
        "id": value.id,
        "kind": None if value.kind is None else str(value.kind),
        "message": value.message,
        "progress": value.progress,
        "state": str(value.state),
        "title": value.title,
    }


def _directory(value: host.ReportedDirectory | None) -> object:
    if value is None:
        return None
    return {
        "authority": value.authority,
        "family": value.family,
        "raw": _b64(value.raw),
        "spelling": value.spelling,
    }


def _placement(value: graphics.Placement) -> object:
    mask = value.visible_mask
    return {
        "cell_offset_x": value.cell_offset_x,
        "cell_offset_y": value.cell_offset_y,
        "image_id": value.image_id,
        "offset": _position(value.offset),
        "parent": None if value.parent is None else list(value.parent),
        "pixel_size": None if value.pixel_size is None else list(value.pixel_size),
        "placement_id": value.placement_id,
        "protocol": value.protocol,
        "rect": list(value.rect),
        "source_height": value.source_height,
        "source_width": value.source_width,
        "source_x": value.source_x,
        "source_y": value.source_y,
        "virtual": bool(value.virtual),
        "visible_mask": None
        if mask is None
        else _b64(mask.to_bytes((mask.bit_length() + 7) // 8, "little")),
        "z_index": value.z_index,
    }


def _zone(value: frame.PromptZone) -> object:
    return {
        "abs_row": value.abs_row,
        "col": value.col,
        "exit_code": value.exit_code,
        "kind": str(value.kind),
    }


def _input_state(value: keyboard.InputState) -> object:
    return {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}


def _buffer(g: Grid, rows: _Rows) -> dict[str, object]:
    return {
        "anchor": None if g.anchor is None else _position(g.anchor),
        "bottom": g.bottom,
        "glyph_sequence": g.glyph_sequence,
        "history": rows.refs(g.history),
        "history_clear": _position(g.history_clear),
        "keys": list(g.keys),
        "last": g.last,
        "leading": g.leading,
        "left": g.left,
        "lines": rows.refs(g.lines),
        "modify_other_keys": g.modify_other_keys,
        "pending": bool(g.pending),
        "placements": [_placement(p) for p in g.placements],
        "right": g.right,
        "saved": _cursor_save(g.saved, rows.links),
        "saved_charset": _charset_save(g.saved_charset),
        "saved_modes": [bool(m) for m in g.saved_modes],
        "scrolled_total": g.scrolled_total,
        "sequence": g.sequence,
        "size": [g.size.rows, g.size.cols],
        "tabs": sorted(g.tabs),
        "top": g.top,
        "x": g.x,
        "y": g.y,
        "zones": [_zone(z) for z in g.zones],
    }


def _parser(p: vt_parser.Parser) -> dict[str, object]:
    pending, flag = p.decoder.getstate()
    return {
        "abort_dispatch_osc": bool(p.abort_dispatch_osc),
        "allow_encoding_switch": bool(p.allow_encoding_switch),
        "dcs": None if p.dcs is None else _csi(p.dcs),
        "decoder": {"flag": flag, "pending": _b64(pending)},
        "encoding": p.encoding,
        "ended": bool(p.ended),
        "extra_colons": p._extra_colons,
        "extra_slots": p._extra_slots,
        "header": p.header,
        "initial_encoding": p.initial_encoding,
        "offset": p.offset,
        "overflow": bool(p.overflow),
        "payload": _b64(p.payload),
        "start": p.start,
        "state": p.state,
        "string_escape": bool(p.string_escape),
        "tmux_passthrough": bool(p.tmux_passthrough),
        "tmux_prefix": p._tmux_prefix,
        "tmux_window_rename": bool(p.tmux_window_rename),
    }


def _published(
    f: frame.Frame, rows: _Rows, theme: dict[str, object]
) -> dict[str, object]:
    cursor = f.cursor
    return {
        "archives": bool(f._archives),
        "buffer": f.buffer_kind,
        "cell_pixels": None if f.cell_pixels is None else list(f.cell_pixels),
        "cols": f.cols,
        "cursor": None
        if cursor is None
        else {
            "blinking": bool(cursor.blinking),
            "pending_wrap": bool(cursor.pending_wrap),
            "position": _position(cursor.position),
            "shape": cursor.shape,
            "visible": bool(cursor.visible),
        },
        "cwd": _directory(f.cwd),
        "epoch": f.revision.epoch,
        "fidelity": {
            "exact_cells": bool(f.fidelity.exact_cells),
            "exact_wraps": bool(f.fidelity.exact_wraps),
            "single_generation": bool(f.fidelity.single_generation),
            "unavailable": sorted(f.fidelity.unavailable),
        },
        "grid": rows.refs(f.grid),
        "graphics": [_placement(p) for p in f.graphics],
        "history": rows.refs(f.history),
        "icon_title": f.icon_title,
        "input_state": None if f.input_state is None else _input_state(f.input_state),
        "last_clear": _position(f._last_clear),
        "modes": sorted(f.modes),
        "prompt_zones": [_zone(z) for z in f.prompt_zones],
        "reverse": bool(f.appearance.reverse),
        "scrolled": f._scrolled,
        "shell": _shell(f.shell),
        "statuses": [[k, _status(v)] for k, v in f.statuses.entries],
        "theme": None if (u := _theme(f.appearance.theme)) == theme else u,
        "title": f.title,
        "window_name": f.window_name,
    }


def _inactive_current(term: Terminal) -> bool:
    """Preserve the sharing that determines whether the next feed publishes."""
    inactive = term._primary if term._alt else term._alternate
    return _same_row_objects(term._inactive_rows, (*inactive.history, *inactive.lines))


def capture(term: Terminal) -> dict[str, object]:
    """Describe the emulator as schema 2 fields; the caller serializes them."""
    rows = _Rows()
    cfg = term._config
    theme = _theme(cfg.theme)
    out: dict[str, object] = {
        "buffers": {
            "alternate": _buffer(term._alternate, rows),
            "primary": _buffer(term._primary, rows),
        },
        "config": _config(cfg),
        "format": FORMAT,
        "parser": _parser(term._parser),
        "unicode": cfg.profile.unicode.table_version,
    }
    hold = term._hold
    out["terminal"] = {
        "alt": bool(term._alt),
        "blinking": bool(term._blinking),
        "charset": term._charset,
        "charsets": list(term._charsets),
        "cursor_shape": term._shape,
        "cwd": _directory(term._cwd),
        "dec_save": {
            "charset": _charset_save(term._dec_save[1]),
            "cursor": _cursor_save(term._dec_save[0], rows.links),
            "modes": [bool(m) for m in term._dec_save[2]],
        },
        "dirty": bool(term._dirty),
        "epoch": term._epoch,
        "failed": bool(term._failed),
        "finished": bool(term._finished),
        "guest_colors": [[k, _rgb(v)] for k, v in sorted(term._guest_colors.items())],
        "guest_palette": [[k, _rgb(v)] for k, v in sorted(term._guest_palette.items())],
        "has_alt_save": bool(term._has_alt_save),
        "hold": None if hold is None else {"epoch": hold.epoch},
        "host_theme": None if (h := _theme(term._host_theme)) == theme else h,
        "icon_title": term._icon_title,
        "images": [[k, list(v)] for k, v in sorted(term._images.items())],
        "inactive": rows.refs(term._inactive_rows),
        "inactive_current": _inactive_current(term),
        "last_mark": None if term._last_mark is None else list(term._last_mark),
        "legacy_mode_resets": bool(term._legacy_mode_resets),
        "link": rows.links.ref(term._link),
        "modes": sorted(term._modes),
        "mouse_encoding": term._mouse_encoding,
        "native_status": bool(term._native_status),
        "next_image": term._next_image,
        "notices": [
            [
                k,
                {
                    "body": _b64(v.body),
                    "title": _b64(v.title),
                    "urgency": v.urgency,
                },
            ]
            for k, v in term._notices.items()
        ],
        "numbered_images": list(term._numbered_images.items()),
        "pen": _style(term._pen),
        "pending_command": term._pending_command,
        "pixels": None if term._pixels is None else list(term._pixels),
        "protected": bool(term._protected),
        "replies": _b64(term._replies),
        "runs": [
            {
                "begin": r.begin,
                "col": r.col,
                "line": r.line,
                "other_begin": r.other_begin,
                "primary": bool(r.primary),
                "text": r.text,
            }
            for r in term._runs
        ],
        "saved_docs_charset": None
        if term._saved_docs_charset is None
        else _charset_save(term._saved_docs_charset),
        "saved_modes": [[k, bool(v)] for k, v in term._saved_modes.items()],
        "saved_titles": [[k, list(v)] for k, v in sorted(term._saved_titles.items())],
        "shell": _shell(term._shell),
        "single_shift": term._single_shift,
        "sixel_canvas": None
        if term._sixel_canvas is None
        else list(term._sixel_canvas),
        "sixel_colors": term._sixel_colors,
        "statuses": [[k, _status(v)] for k, v in term._statuses.items()],
        "theme": None if (u := _theme(term._theme)) == theme else u,
        "title": term._title,
        "tracking": term._tracking,
        "transfers": [
            [
                k,
                {
                    "attrs": [[a, b] for a, b in attrs.items()],
                    "body": _b64(body),
                },
            ]
            for k, (attrs, body) in term._transfers.items()
        ],
        "using_utf8": bool(term._using_utf8),
        "window_name": term._window_name,
    }
    out["published"] = _published(term._frame, rows, theme)
    out["links"] = rows.links.table
    out["rows"] = rows.table
    return out


def dumps(document: dict[str, object]) -> bytes:
    """Serialize canonically: sorted keys, no spaces, ASCII, finite numbers only."""
    return json.dumps(
        document,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("ascii")


def _int(value: object, what: str, low: int = 0, high: int = _I64) -> int:
    if type(value) is not int or not low <= value <= high:
        _fail(what)
    return value


def _bool(value: object, what: str) -> bool:
    if type(value) is not bool:
        _fail(what)
    return value


def _str(value: object, what: str, limit: int | None = None) -> str:
    if type(value) is not str or (limit is not None and len(value) > limit):
        _fail(what)
    return value


def _choice[T: str](value: object, what: str, options: tuple[T, ...]) -> T:
    for option in options:
        if value == option:
            return option
    _fail(what)


def _opt_str(value: object, what: str) -> str | None:
    return None if value is None else _str(value, what)


def _list(value: object, what: str, limit: int = 1 << 24) -> list[object]:
    if not isinstance(value, list) or len(value) > limit:
        _fail(what)
    return value


def _fields(
    value: object,
    what: str,
    required: t.Collection[str],
    optional: t.Collection[str] = (),
) -> dict[str, object]:
    if not isinstance(value, dict):
        _fail(what)
    names = set(value)
    if not set(required) <= names or not names <= set(required) | set(optional):
        _fail(f"{what} fields")
    return value


def _bytes(value: object, what: str, limit: int) -> bytes:
    text = _str(value, what, limit * 4 // 3 + 4)
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        _fail(what)
    if len(data) > limit:
        _fail(what)
    return data


def _pair(value: object, what: str, high: int = _I64) -> tuple[int, int]:
    items = _list(value, what, 2)
    if len(items) != 2:
        _fail(what)
    return _int(items[0], what, 0, high), _int(items[1], what, 0, high)


def _unpixels(value: object) -> frame.CellPixels:
    width, height = _pair(value, "cell pixels")
    if not width or not height:
        _fail("cell pixels")
    return frame.CellPixels(width, height)


def _unrgb(value: object, what: str) -> tuple[int, int, int]:
    items = _list(value, what, 3)
    if len(items) != 3:
        _fail(what)
    r, g, b = (_int(c, what, 0, 255) for c in items)
    return r, g, b


def _uncolor(value: object) -> style.Color:
    if value is None:
        return None
    record = _fields(value, "color", (), ("ansi", "index", "rgb"))
    if len(record) != 1:
        _fail("color")
    if "ansi" in record:
        return style.AnsiColor(_int(record["ansi"], "color", 0, 15))
    if "index" in record:
        return style.Indexed(_int(record["index"], "color", 0, 255))
    return style.RGB(*_unrgb(record["rgb"], "color"))


def _unstyle(value: object) -> style.Style:
    record = _fields(value, "style", (), _STYLE_FIELDS)
    # Each field has a different constructor type. Validate each value by name
    # before passing the keyword arguments to Style.
    out: dict[str, t.Any] = {}
    for name, item in record.items():
        if name in ("fg", "bg", "underline_color"):
            out[name] = _uncolor(item)
        elif name == "underline":
            out[name] = _int(item, "style", 0, 255)
        else:
            out[name] = _bool(item, "style")
    return style.Style(**out)


def _unlink(value: object, limit: int) -> style.Hyperlink | None:
    if value is None:
        return None
    record = _fields(value, "hyperlink", ("id", "uri"))
    return style.Hyperlink(
        _str(record["uri"], "hyperlink", limit),
        None if record["id"] is None else _str(record["id"], "hyperlink", limit),
    )


_DEFAULT_PALETTE = "".join(f"{r:02x}{g:02x}{b:02x}" for r, g, b in config._PALETTE)


def _untheme(value: object) -> config.Theme:
    record = _fields(
        value, "theme", ("background", "cursor", "foreground", "palette", "scheme")
    )
    palette = _str(record["palette"], "theme palette", 1536)
    if palette == _DEFAULT_PALETTE:
        colors = config._PALETTE
    else:
        if len(palette) != 1536 or not all(c in "0123456789abcdef" for c in palette):
            _fail("theme palette")
        colors = tuple(
            (
                int(palette[i : i + 2], 16),
                int(palette[i + 2 : i + 4], 16),
                int(palette[i + 4 : i + 6], 16),
            )
            for i in range(0, 1536, 6)
        )
    return config.Theme(
        foreground=_unrgb(record["foreground"], "theme"),
        background=_unrgb(record["background"], "theme"),
        cursor=_unrgb(record["cursor"], "theme"),
        palette=colors,
        scheme=_choice(record["scheme"], "theme scheme", ("light", "dark")),
    )


def _unplain[T](cls: type[T], value: object, what: str, ceiling: int) -> T:
    """Require the saved fields, including permissions and resource limits."""
    default = cls()
    assert dataclasses.is_dataclass(default)
    names = [f.name for f in dataclasses.fields(default)]
    record = _fields(value, what, names)
    kwargs: dict[str, object] = {}
    for name, item in record.items():
        template = getattr(default, name)
        place = f"{what}.{name}"
        if dataclasses.is_dataclass(template):
            kwargs[name] = _unplain(type(template), item, place, ceiling)
        elif cls is config.QueryBehavior and name == "terminfo_name":
            kwargs[name] = _opt_str(item, place)
        elif cls is config.QueryBehavior and name == "sixel_registers" and item is None:
            kwargs[name] = None
        elif isinstance(template, bytes):
            kwargs[name] = _bytes(item, place, ceiling)
        elif isinstance(template, tuple):
            kwargs[name] = tuple(
                _str(i, place, ceiling) for i in _list(item, place, ceiling)
            )
        elif type(item) is not type(template):
            _fail(place)
        else:
            kwargs[name] = item
    return cls(**kwargs)


def _unconfig(value: object, ceiling: int) -> config.Config:
    record = _fields(
        value, "config", [f.name for f in dataclasses.fields(config.Config)]
    )
    # The saved keys select different dataclass constructors. Check each
    # value against the corresponding field before assembling Config.
    kwargs: dict[str, t.Any] = {}
    default = config.Config()
    for name, item in record.items():
        template = getattr(default, name)
        if name == "theme":
            kwargs[name] = _untheme(item)
        elif dataclasses.is_dataclass(template):
            kwargs[name] = _unplain(type(template), item, f"config.{name}", ceiling)
        elif type(item) is not type(template):
            _fail(f"config.{name}")
        else:
            kwargs[name] = item
    return config.Config(**kwargs)


def _unpairs(
    value: object, what: str, limit: int = 1 << 20
) -> list[tuple[object, object]]:
    out = []
    for item in _list(value, what, limit):
        pair = _list(item, what, 2)
        if len(pair) != 2:
            _fail(what)
        out.append((pair[0], pair[1]))
    return out


def _uncursor_save(
    value: object, what: str, links: list[style.Hyperlink]
) -> tuple[int, int, bool, style.Style, style.Hyperlink | None, bool]:
    record = _fields(value, what, ("link", "pen", "pending", "protected", "x", "y"))
    number = _int(record["link"], what, 0, len(links))
    return (
        _int(record["y"], what, 0, _I31),
        _int(record["x"], what, 0, _I31),
        _bool(record["pending"], what),
        _unstyle(record["pen"]),
        links[number - 1] if number else None,
        _bool(record["protected"], what),
    )


def _uncharset(value: object, what: str) -> tuple[tuple[str, ...], int, int | None]:
    record = _fields(value, what, ("active", "single_shift", "sets"))
    sets = _list(record["sets"], what, 4)
    if len(sets) != 4:
        _fail(what)
    single = record["single_shift"]
    return (
        tuple(_str(s, what, 4) for s in sets),
        _int(record["active"], what, 0, 3),
        None if single is None else _int(single, what, 0, 3),
    )


def _uncsi(value: object, limits: Limits) -> vt_parser.Csi:
    record = _fields(
        value,
        "control header",
        ("discarded_colons", "final", "groups", "intermediates", "prefix"),
    )
    slots = max(1, limits.max_params) + 8
    groups = []
    total = 0
    for group in _list(record["groups"], "control header", slots):
        entries = _list(group, "control header", slots)
        if not entries:
            _fail("control header")
        total += len(entries)
        groups.append(
            tuple(
                None if n is None else _int(n, "control header", 0, _I31)
                for n in entries
            )
        )
    if not groups or total > slots:
        _fail("control header")
    return vt_parser.Csi(
        _str(record["prefix"], "control header", 4),
        vt_parser.Params(
            tuple(groups),
            _discarded_colons=_int(
                record["discarded_colons"], "control header", 0, _I31
            ),
        ),
        _str(
            record["intermediates"], "control header", max(16, limits.max_params * 12)
        ),
        _str(record["final"], "control header", 1),
    )


def _uncommand(value: object) -> frame.Command | None:
    if value is None:
        return None
    record = _fields(value, "shell command", ("exit_code", "output", "text"))
    output = _fields(record["output"], "shell command", ("complete", "text"))
    code = record["exit_code"]
    return frame.Command(
        _opt_str(record["text"], "shell command"),
        None
        if code is None
        else _int(code, "shell command", -9_999_999_999, 9_999_999_999),
        frame.CommandOutput(
            _str(output["text"], "shell command"),
            _bool(output["complete"], "shell command"),
        ),
    )


def _unshell(value: object, limits: Limits) -> frame.Shell:
    record = _fields(value, "shell", ("commands", "current", "last_finished"))
    commands = _list(record["commands"], "shell")
    if len(commands) > limits.max_shell_marks:
        msg = "saved shell commands exceed recipient mark ceiling"
        raise CheckpointError(msg)
    items = []
    for entry in commands:
        command = _uncommand(entry)
        if command is None:
            _fail("shell")
        items.append(command)
    last = _uncommand(record["last_finished"])
    # The last command shares its storage and observer charge with the history.
    if items and items[-1] == last:
        last = items[-1]
    return frame.Shell(_uncommand(record["current"]), last, tuple(items))


def _unstatus(value: object) -> status.ProgramStatus:
    record = _fields(
        value,
        "status record",
        ("app", "effective_app", "id", "kind", "message", "progress", "state", "title"),
    )
    progress = record["progress"]
    return status.ProgramStatus(
        _str(record["id"], "status record", 1 << 12),
        status.StatusState(_str(record["state"], "status record", 16)),
        None if progress is None else _int(progress, "status record", 0, 100),
        _opt_str(record["title"], "status record"),
        _opt_str(record["message"], "status record"),
        _opt_str(record["app"], "status record"),
        None
        if record["kind"] is None
        else status.BlockKind(_str(record["kind"], "status record", 16)),
        _opt_str(record["effective_app"], "status record"),
    )


def _undirectory(value: object, ceiling: int) -> host.ReportedDirectory | None:
    if value is None:
        return None
    record = _fields(value, "directory", ("authority", "family", "raw", "spelling"))
    return host.ReportedDirectory(
        _str(record["family"], "directory", 64),
        _bytes(record["raw"], "directory", ceiling),
        _str(record["spelling"], "directory"),
        _opt_str(record["authority"], "directory"),
    )


def _unplacement(value: object) -> graphics.Placement:
    names = [
        "cell_offset_x",
        "cell_offset_y",
        "image_id",
        "offset",
        "parent",
        "pixel_size",
        "placement_id",
        "protocol",
        "rect",
        "source_height",
        "source_width",
        "source_x",
        "source_y",
        "virtual",
        "visible_mask",
        "z_index",
    ]
    record = _fields(value, "placement", names)
    rect = _list(record["rect"], "placement", 4)
    if len(rect) != 4:
        _fail("placement")
    row, col = (_int(n, "placement", -_I64) for n in rect[:2])
    rows, cols = (_int(n, "placement", 1) for n in rect[2:])
    offset = _list(record["offset"], "placement", 2)
    if len(offset) != 2:
        _fail("placement")
    pixels, parent, mask = (
        record["pixel_size"],
        record["parent"],
        record["visible_mask"],
    )
    visible = None
    if mask is not None:
        cells = rows * cols
        if record["protocol"] != "sixel" or not 0 < cells <= graphics._MASK_LIMIT:
            _fail("visibility mask")
        raw = _bytes(mask, "visibility mask", (cells + 7) // 8)
        visible = int.from_bytes(raw, "little")
        if not raw or not raw[-1] or visible.bit_length() > cells:
            _fail("visibility mask")
    protocol_name = _str(record["protocol"], "placement", 16)
    if protocol_name == "sixel":
        protocol: graphics.GraphicsProtocol = "sixel"
    elif protocol_name == "kitty":
        protocol = "kitty"
    else:
        _fail("placement")
    return graphics.Placement(
        protocol,
        _int(record["image_id"], "placement"),
        _int(record["placement_id"], "placement"),
        frame.Rect(row, col, rows, cols),
        _int(record["z_index"], "placement", -9_999_999_999, 9_999_999_999),
        None if pixels is None else _pair(pixels, "placement"),
        _bool(record["virtual"], "placement"),
        None if parent is None else _pair(parent, "placement"),
        frame.Position(
            _int(offset[0], "placement", -9_999_999_999, 9_999_999_999),
            _int(offset[1], "placement", -9_999_999_999, 9_999_999_999),
        ),
        _int(record["source_x"], "placement"),
        _int(record["source_y"], "placement"),
        _int(record["source_width"], "placement"),
        _int(record["source_height"], "placement"),
        _int(record["cell_offset_x"], "placement"),
        _int(record["cell_offset_y"], "placement"),
        visible,
    )


def _unzone(value: object) -> frame.PromptZone:
    record = _fields(value, "prompt zone", ("abs_row", "col", "exit_code", "kind"))
    code = record["exit_code"]
    return frame.PromptZone(
        frame.PromptKind(_str(record["kind"], "prompt zone", 1)),
        _int(record["abs_row"], "prompt zone", 0, _I64),
        _int(record["col"], "prompt zone", 0, _I31),
        None
        if code is None
        else _int(code, "prompt zone", -9_999_999_999, 9_999_999_999),
    )


def _uninput_state(value: object) -> keyboard.InputState | None:
    if value is None:
        return None
    names = [f.name for f in dataclasses.fields(keyboard.InputState)]
    record = _fields(value, "input state", names)
    template = keyboard.InputState()
    # The input protocols store booleans and integers under different keys.
    # Validate each field before forwarding the constructor arguments.
    kwargs: dict[str, t.Any] = {}
    for name, item in record.items():
        if type(item) is not type(getattr(template, name)):
            _fail("input state")
        kwargs[name] = item
    return keyboard.InputState(**kwargs)


class _Reader:
    """Rebuild the installer's field mapping from one parsed document."""

    def __init__(self, limits: Limits) -> None:
        self.limits = limits
        self.styles: dict[str, style.Style] = {}
        self.charge = 0
        self.budget = 0
        self.rows: list[frame.Row] = []
        self.links: list[style.Hyperlink] = []
        self.owner: dict[int, int] = {}  # id of a row built here -> its table index
        self._archives: dict[int, frame.Row] = {}

    # -- rows

    def _row(self, record: object) -> frame.Row:
        names = [
            "cols",
            "identity",
            "wrapped",
            "glyph",
            "text",
            "kind",
            "style",
            "styles",
            "link",
            "origin",
        ]
        record = _fields(record, "row", ("cols", "identity", "wrapped"), names[3:])
        limits = self.limits
        # Archived rows may predate a narrower recipient. Charge their full
        # width here and check each viewport separately when resolving its rows.
        cols = _int(record["cols"], "row width", 1, _I31)
        identity = _int(record["identity"], "row identity")
        wrapped = _bool(record["wrapped"], "row wrap flag")
        glyph = record.get("glyph", "")
        glyph_limit = max(1, limits.max_grapheme_codepoints)
        if type(glyph) is not str or len(glyph) > glyph_limit:
            msg = "invalid saved one-column glyph"
            raise CheckpointError(msg)
        used = self._used(record, cols)
        self.charge += 16 + 17 * cols
        if self.charge > self.budget:
            msg = "saved rows exceed the recipient byte ceiling"
            raise CheckpointError(msg)
        if used == 0:
            if glyph:
                _fail("row glyph")
            return PackedRow.from_columns(
                blank_columns(cols),
                wrapped,
                identity,
                metrics=blank_metrics(cols),
            )
        texts = self._texts(record, used, glyph_limit)
        kinds = self._runs(record.get("kind"), used, _DEFAULT_KIND, 0, 63)
        pens_list = self._pen_table(record, used)
        pens = self._runs(record.get("style"), used, 0, 0, len(pens_list))
        ties = self._runs(record.get("link"), used, 0, 0, len(self.links))
        deltas = self._runs(record.get("origin"), used, 0, -_I64, _I64)
        data = bytearray(cols * _COLUMN.size)
        extras: dict[int, frame.Cell] = {}
        check = False
        origin = 0
        for index in range(used):
            origin += deltas[index]
            kind, text = kinds[index], texts[index]
            role, width = kind & 3, (kind >> 2) & 3
            if width > 2:
                _fail("cell width")
            link = self.links[ties[index] - 1] if ties[index] else None
            written, protected = bool(kind & 16), bool(kind & 32)
            if kind & 0b11000000 or not -_I64 - 1 <= origin <= _I64:
                _fail("cell flags")
            if (kind & _SPECIAL_KIND_MASK) != _DEFAULT_KIND:
                check = True
            if (
                width != _WIDTHS[role]
                or link is not None
                or len(text) > 1
                or not -(1 << 63) <= origin < (1 << 63)
            ):
                extras[index] = frame.Cell(
                    text,
                    width,
                    _ROLES[role],
                    pens_list[pens[index]],
                    link,
                    written,
                    protected,
                    _origin=origin,
                )
                _COLUMN.pack_into(data, index * _COLUMN.size, _EXTRA, 0, 0)
                continue
            word = (ord(text) ^ 32 if text else _EMPTY) | (role << 21)
            if written:
                word |= _WRITTEN
            if protected:
                word |= _PROTECTED
            _COLUMN.pack_into(data, index * _COLUMN.size, word, pens[index], origin)
        columns = PackedCells(
            bytes(data),
            cols,
            tuple(pens_list),
            extras,
            needs_width_check=check or bool(extras),
        )
        row = PackedRow.from_columns(columns, wrapped, identity, reflow_glyph=glyph)
        if glyph and (
            cols != 1 or row[0].text != " " or row[0].width != 1 or not row[0].written
        ):
            msg = "invalid saved one-column glyph"
            raise CheckpointError(msg)
        return row

    @staticmethod
    def _used(record: dict[str, object], cols: int) -> int:
        lengths = set()
        text = record.get("text")
        if text is not None:
            if type(text) is str or type(text) is list:
                lengths.add(len(text))
            else:
                _fail("row text")
        for name in ("kind", "style", "link", "origin"):
            runs = record.get(name)
            if runs is not None:
                if type(runs) is not list or len(runs) % 2:
                    _fail(f"row {name}")
                total = 0
                for count in runs[1::2]:
                    total += _int(count, f"row {name}", 1, cols)
                    if total > cols:
                        _fail(f"row {name}")
                lengths.add(total)
        if len(lengths) > 1 or any(n > cols for n in lengths):
            _fail("row column count")
        return lengths.pop() if lengths else 0

    @staticmethod
    def _texts(record: dict[str, object], used: int, limit: int) -> list[str]:
        text = record.get("text")
        if text is None:
            return [" "] * used
        if type(text) is str:
            return list(text)
        out = []
        for item in _list(text, "row text", used):
            if type(item) is not str or len(item) > limit:
                msg = "saved grapheme exceeds recipient codepoint ceiling"
                raise CheckpointError(msg)
            out.append(item)
        return out

    @staticmethod
    def _runs(value: object, used: int, default: int, low: int, high: int) -> list[int]:
        if value is None:
            return [default] * used
        out: list[int] = []
        items = _list(value, "row columns", 2 * used)
        for number, count in zip(items[0::2], items[1::2], strict=True):
            out.extend(
                [_int(number, "row column", low, high)]
                * _int(count, "row count", 1, used)
            )
        return out

    def _pen_table(self, record: dict[str, object], used: int) -> list[style.Style]:
        out = [style.Style()]
        for item in _list(record.get("styles", []), "row styles", used):
            key = json.dumps(item, sort_keys=True)
            found = self.styles.get(key)
            if found is None:
                found = self.styles[key] = _unstyle(item)
            out.append(found)
        return out

    def _link(self, value: object) -> style.Hyperlink | None:
        number = _int(value, "link reference", 0, len(self.links))
        return self.links[number - 1] if number else None

    def _inactive(
        self,
        term: dict[str, object],
        primary: Grid,
        alternate: Grid,
        cfg: config.Config,
    ) -> tuple[frame.Row, ...]:
        """Rebuild the rows kept for the inactive buffer, as the same objects or not.

        The terminal skips a publication when the kept rows are the inactive
        buffer's own, object for object. A saved terminal where that held gets the
        buffer's rows back; where it did not, each row is a separate object that
        shares its columns.
        """
        # The kept rows are the inactive buffer's scrollback and viewport.
        room = cfg.scrollback + self.limits.max_cells
        kept = [
            _int(v, "row reference", 0, len(self.rows) - 1)
            for v in _list(term["inactive"], "inactive rows", room)
        ]
        current = _bool(term["inactive_current"], "terminal")
        if current:
            grid = primary if _bool(term["alt"], "active buffer") else alternate
            own = (*grid.history, *grid.lines)
            if len(own) != len(kept) or any(
                self.owner.get(id(row)) != number
                for row, number in zip(own, kept, strict=True)
            ):
                _fail("inactive rows")
            return tuple(own)
        copies: dict[int, frame.Row] = {}  # one object for each distinct row
        for number in kept:
            if number not in copies:
                row = as_packed(self.rows[number])
                copies[number] = PackedRow.from_columns(
                    row._columns,
                    row.wrapped,
                    row.identity,
                    reflow_glyph=row._reflow_glyph,
                )
        return tuple(copies[number] for number in kept)

    def _ref(self, value: object) -> frame.Row:
        return self.rows[_int(value, "row reference", 0, len(self.rows) - 1)]

    def _refs(self, value: object, what: str, limit: int = 1 << 24) -> list[frame.Row]:
        return [self._ref(v) for v in _list(value, what, limit)]

    def _archived(
        self, value: object, what: str, limit: int = 1 << 24
    ) -> list[frame.Row]:
        """Read history rows in archived form, one object for each table entry.

        A live terminal holds a history row once, compressed, for the archive, the
        published frame and the rows it keeps for the inactive buffer. Doing the
        same here keeps one object where the saved terminal had one.
        """
        out = []
        for item in _list(value, what, limit):
            number = _int(item, "row reference", 0, len(self.rows) - 1)
            row = self._archives.get(number)
            if row is None:
                row = as_packed(self.rows[number]).archived()
                self._archives[number] = row
                self.owner[id(row)] = number
            out.append(row)
        return out

    # -- sections

    def _buffer(self, value: object, primary: bool, cfg: config.Config) -> Grid:
        limits = self.limits
        record = _fields(
            value,
            "buffer",
            [
                "anchor",
                "bottom",
                "glyph_sequence",
                "history",
                "history_clear",
                "keys",
                "last",
                "leading",
                "left",
                "lines",
                "modify_other_keys",
                "pending",
                "placements",
                "right",
                "saved",
                "saved_charset",
                "saved_modes",
                "scrolled_total",
                "sequence",
                "size",
                "tabs",
                "top",
                "x",
                "y",
                "zones",
            ],
        )
        rows, cols = _pair(record["size"], "buffer size", _I31)
        if min(rows, cols) <= 0 or rows * cols > limits.max_cells:
            msg = "invalid checkpoint grid geometry"
            raise CheckpointError(msg)
        lines = self._refs(record["lines"], "buffer rows", rows)
        if len(lines) != rows or any(len(r) != cols for r in lines):
            msg = "invalid checkpoint grid geometry"
            raise CheckpointError(msg)
        history = self._archived(record["history"], "scrollback", cfg.scrollback)
        depth = min(cfg.limits.max_keyboard_depth, limits.max_keyboard_depth)
        keys = [
            _int(k, "keyboard flags", 0, _I31)
            for k in _list(record["keys"], "keyboard stack", depth + 1)
        ]
        if not keys:
            _fail("keyboard stack")
        prefix_limit = max(1, limits.max_grapheme_codepoints)
        last = _str(record["last"], "grapheme prefix", prefix_limit)
        leading = _str(record["leading"], "grapheme prefix", prefix_limit)
        y, x = (
            _int(record["y"], "cursor", 0, rows - 1),
            _int(record["x"], "cursor", 0, cols - 1),
        )
        top, bottom = (
            _int(record["top"], "margins", 0, rows - 1),
            _int(record["bottom"], "margins", 0, rows - 1),
        )
        left, right = (
            _int(record["left"], "margins", 0, cols - 1),
            _int(record["right"], "margins", 0, cols - 1),
        )
        if top > bottom or left > right:
            _fail("margins")
        # A smaller recipient can retain more stops than it can display.
        tabs = [
            _int(n, "tab stops", 0, _I31) for n in _list(record["tabs"], "tab stops")
        ]
        anchor = record["anchor"]
        modes = _list(record["saved_modes"], "saved modes", 2)
        if len(modes) != 2:
            _fail("saved modes")
        g = Grid.__new__(Grid)
        attrs = {
            "size": frame.Size(rows, cols),
            "primary": primary,
            "config": cfg,
            "sequence": _int(record["sequence"], "row sequence"),
            "glyph_sequence": _int(record["glyph_sequence"], "glyph sequence"),
            "placements": [
                _unplacement(p)
                for p in _list(
                    record["placements"], "placements", limits.max_placements + 1
                )
            ],
            "y": y,
            "x": x,
            "top": top,
            "left": left,
            "bottom": bottom,
            "right": right,
            "pending": _bool(record["pending"], "pending wrap"),
            "anchor": None
            if anchor is None
            else frame.Position(
                *(
                    _int(n, "anchor", 0, m)
                    for n, m in zip(
                        _list(anchor, "anchor", 2), (rows - 1, cols - 1), strict=True
                    )
                )
            ),
            "last": last,
            "leading": leading,
            "tabs": set(tabs),
            "saved": _uncursor_save(record["saved"], "saved cursor", self.links),
            "saved_charset": _uncharset(
                record["saved_charset"], "saved character sets"
            ),
            "saved_modes": (
                _bool(modes[0], "saved modes"),
                _bool(modes[1], "saved modes"),
            ),
            "keys": keys,
            "modify_other_keys": _int(
                record["modify_other_keys"], "keyboard mode", 0, 2
            ),
            "scrolled_total": _int(record["scrolled_total"], "scrolled total"),
            "history_clear": _pair(record["history_clear"], "history clear"),
            "zones": tuple(
                _unzone(z)
                for z in _list(
                    record["zones"], "prompt zones", limits.max_shell_marks + 1
                )
            ),
            "hist_bytes": 0,
            "history": [],
        }
        g.__dict__.update(attrs)
        g.lines = Viewport(lines)
        total = sum(row._retained_bytes for row in history)
        owner = cfg.limits.max_scrollback_bytes
        if total > min(limits.max_scrollback_bytes, owner):
            msg = "saved scrollback exceeds its byte ceiling"
            raise CheckpointError(msg)
        g.restore_history(tuple(history))
        return g

    def _parser(self, value: object, cfg: config.Config) -> vt_parser.Parser:
        limits = self.limits
        record = _fields(
            value,
            "parser",
            [
                "abort_dispatch_osc",
                "allow_encoding_switch",
                "dcs",
                "decoder",
                "encoding",
                "ended",
                "extra_colons",
                "extra_slots",
                "header",
                "initial_encoding",
                "offset",
                "overflow",
                "payload",
                "start",
                "state",
                "string_escape",
                "tmux_passthrough",
                "tmux_prefix",
                "tmux_window_rename",
            ],
        )
        encoding = _str(record["encoding"], "encoding")
        if encoding not in ("utf-8", "latin-1") or record["initial_encoding"] not in (
            "utf-8",
            "latin-1",
        ):
            msg = "invalid wire encoding"
            raise CheckpointError(msg)
        state = record["state"]
        if state not in _PARSER_STATES:
            _fail("parser state")
        decoder = _fields(record["decoder"], "decoder", ("flag", "pending"))
        pending = _bytes(decoder["pending"], "decoder", 16)
        flag = _int(decoder["flag"], "decoder", 0, 0xFFFF)
        header = _str(
            record["header"], "control header", max(16, limits.max_params * 12)
        )
        p = vt_parser.Parser.__new__(vt_parser.Parser)
        text_decoder = codecs.getincrementaldecoder(encoding)("replace")
        text_decoder.setstate((pending, flag))
        p.__dict__.update(
            {
                "tmux_passthrough": _bool(record["tmux_passthrough"], "parser"),
                "tmux_window_rename": _bool(record["tmux_window_rename"], "parser"),
                "abort_dispatch_osc": _bool(record["abort_dispatch_osc"], "parser"),
                "initial_encoding": record["initial_encoding"],
                "allow_encoding_switch": _bool(
                    record["allow_encoding_switch"], "parser"
                ),
                "limits": cfg.limits,
                "encoding": encoding,
                "decoder": text_decoder,
                "state": state,
                "header": header,
                "payload": bytearray(
                    _bytes(
                        record["payload"],
                        "control payload",
                        limits.max_checkpoint_bytes,
                    )
                ),
                "dcs": None if record["dcs"] is None else _uncsi(record["dcs"], limits),
                "start": _int(record["start"], "continuation offsets"),
                "offset": _int(record["offset"], "continuation offsets"),
                "overflow": _bool(record["overflow"], "parser"),
                "_extra_slots": _int(record["extra_slots"], "parser", 0, _I31),
                "_extra_colons": _int(record["extra_colons"], "parser", 0, _I31),
                "_tmux_prefix": _int(record["tmux_prefix"], "parser", -1, 4),
                "string_escape": _bool(record["string_escape"], "parser"),
                "ended": _bool(record["ended"], "parser"),
            }
        )
        if state in ("csi", "dcs_header") and not _HEADER.fullmatch(header):
            _fail("control header")
        if not 0 <= p.start <= p.offset:
            msg = "invalid continuation offsets"
            raise CheckpointError(msg)
        if state in ("csi", "dcs", "dcs_header") and (
            p._header_slots() > limits.max_params
            or len(header) > max(16, limits.max_params * 12)
        ):
            msg = "saved control header exceeds recipient parameter ceiling"
            raise CheckpointError(msg)
        if len(p.payload) > getattr(limits, p._payload_field()):
            msg = "saved control payload exceeds recipient byte ceiling"
            raise CheckpointError(msg)
        if p.continuation_bytes > limits.max_continuation_bytes:
            msg = (
                f"continuation ({p.continuation_bytes} bytes) exceeds "
                f"Limits.max_continuation_bytes ({limits.max_continuation_bytes})"
            )
            raise CheckpointError(msg)
        return p

    def _frame(self, value: object, cfg: config.Config) -> frame.Frame:
        limits = self.limits
        record = _fields(
            value,
            "published frame",
            [
                "archives",
                "buffer",
                "cell_pixels",
                "cols",
                "cursor",
                "cwd",
                "epoch",
                "fidelity",
                "grid",
                "graphics",
                "history",
                "icon_title",
                "input_state",
                "last_clear",
                "modes",
                "prompt_zones",
                "reverse",
                "scrolled",
                "shell",
                "statuses",
                "theme",
                "title",
                "window_name",
            ],
        )
        grid = self._refs(record["grid"], "published rows", limits.max_cells)
        cols = _int(record["cols"], "published width", 1, limits.max_cells)
        if len(grid) * cols > limits.max_cells or any(len(r) != cols for r in grid):
            msg = "published viewport exceeds recipient cell ceiling"
            raise CheckpointError(msg)
        history = self._archived(
            record["history"], "published scrollback", cfg.scrollback
        )
        if sum(r._retained_bytes for r in history) > limits.max_scrollback_bytes:
            msg = "published scrollback exceeds recipient byte ceiling"
            raise CheckpointError(msg)
        cursor = record["cursor"]
        if cursor is not None:
            c = _fields(
                cursor,
                "cursor",
                ("blinking", "pending_wrap", "position", "shape", "visible"),
            )
            position = _list(c["position"], "cursor", 2)
            if len(position) != 2:
                _fail("cursor")
            shape_name = _str(c["shape"], "cursor", 16)
            if shape_name == "block":
                shape: frame.CursorShape = "block"
            elif shape_name == "underline":
                shape = "underline"
            elif shape_name == "bar":
                shape = "bar"
            else:
                _fail("cursor")
            cursor = frame.Cursor(
                frame.Position(
                    _int(position[0], "cursor", -_I31, _I31),
                    _int(position[1], "cursor", -_I31, _I31),
                ),
                _bool(c["visible"], "cursor"),
                shape,
                _bool(c["blinking"], "cursor"),
                _bool(c["pending_wrap"], "cursor"),
            )
        fidelity = _fields(
            record["fidelity"],
            "fidelity",
            ("exact_cells", "exact_wraps", "single_generation", "unavailable"),
        )
        buffer = _str(record["buffer"], "buffer")
        if buffer not in ("primary", "alternate"):
            _fail("published buffer")
        pixels = record["cell_pixels"]
        statuses = tuple(
            (_str(k, "status key", 1 << 12), _unstatus(v))
            for k, v in _unpairs(
                record["statuses"], "statuses", limits.max_status_records + 1
            )
        )
        return frame.Frame(
            tuple(grid),
            cols,
            cursor,
            frame.Revision(0, _int(record["epoch"], "epoch"), 1, 0),
            style.Appearance(
                cfg.theme if record["theme"] is None else _untheme(record["theme"]),
                _bool(record["reverse"], "published frame"),
            ),
            history=tuple(history),
            cell_pixels=None if pixels is None else _unpixels(pixels),
            buffer_kind=buffer,
            modes=modes.ModeSet(
                _int(m, "mode", 0, _I31)
                for m in _list(record["modes"], "modes", 1 << 12)
            ),
            input_state=_uninput_state(record["input_state"]),
            title=_str(record["title"], "title"),
            cwd=_undirectory(record["cwd"], limits.max_checkpoint_bytes),
            shell=_unshell(record["shell"], limits),
            statuses=frame.StatusMap(statuses),
            graphics=tuple(
                _unplacement(p)
                for p in _list(
                    record["graphics"], "graphics", limits.max_placements + 1
                )
            ),
            fidelity=frame.Fidelity(
                _bool(fidelity["exact_cells"], "fidelity"),
                _bool(fidelity["exact_wraps"], "fidelity"),
                _bool(fidelity["single_generation"], "fidelity"),
                frozenset(
                    _str(s, "fidelity", 64)
                    for s in _list(fidelity["unavailable"], "fidelity", 64)
                ),
            ),
            _scrolled=_int(record["scrolled"], "scrolled count"),
            _last_clear=_pair(record["last_clear"], "last clear"),
            _archives=_bool(record["archives"], "published frame"),
            icon_title=_opt_str(record["icon_title"], "icon title"),
            prompt_zones=tuple(
                _unzone(z)
                for z in _list(
                    record["prompt_zones"], "prompt zones", limits.max_shell_marks + 1
                )
            ),
            window_name=_opt_str(record["window_name"], "window name"),
        )

    def build(self, document: object) -> dict[str, object]:
        limits = self.limits
        top = _fields(
            document,
            "checkpoint",
            (
                "buffers",
                "config",
                "format",
                "links",
                "parser",
                "published",
                "rows",
                "terminal",
                "unicode",
            ),
        )
        if top["format"] != FORMAT or type(top["format"]) is not int:
            _fail("format number")
        if top["unicode"] != "17.0":
            _fail("Unicode table version")
        ceiling = limits.max_checkpoint_bytes
        cfg = _unconfig(top["config"], ceiling)
        buffers = _fields(top["buffers"], "buffers", ("alternate", "primary"))
        # Row storage is bounded by the geometry and scrollback the checkpoint declares.
        table = _list(top["rows"], "rows", 1 << 24)
        cells = 0
        row_count = 0
        for name in ("primary", "alternate"):
            buffer = buffers[name]
            if type(buffer) is not dict:
                _fail("buffer")
            rows, columns = _pair(buffer.get("size"), "buffer size", _I31)
            if rows * columns > limits.max_cells:
                _fail("buffer size")
            cells += rows * columns
            row_count += rows
        published = top["published"]
        if type(published) is not dict:
            _fail("published frame")
        shown = _list(published.get("grid"), "published rows")
        shown_cells = len(shown) * _int(
            published.get("cols"), "published width", 0, _I31
        )
        if shown_cells > limits.max_cells:
            _fail("published size")
        # A resize under a hold keeps the published viewport and its inactive
        # counterpart at the old size until the next publication.
        cells += 2 * shown_cells
        row_count += 2 * len(shown)
        self.budget = (
            16 * row_count
            + 17 * cells
            + 2 * min(limits.max_scrollback_bytes, cfg.limits.max_scrollback_bytes)
            + (1 << 20)
        )
        # Cells, saved cursors and the pen hold every link, so the row budget bounds it.
        for item in _list(top["links"], "links", self.budget // 17 + 16):
            link = _unlink(item, ceiling)
            if link is None:
                _fail("links")
            self.links.append(link)
        for number, record in enumerate(table):
            row = self._row(record)
            self.rows.append(row)
            self.owner[id(row)] = number
        term = _fields(
            top["terminal"],
            "terminal",
            [
                "alt",
                "blinking",
                "charset",
                "charsets",
                "cursor_shape",
                "cwd",
                "dec_save",
                "dirty",
                "epoch",
                "failed",
                "finished",
                "guest_colors",
                "guest_palette",
                "has_alt_save",
                "hold",
                "host_theme",
                "icon_title",
                "images",
                "inactive",
                "inactive_current",
                "last_mark",
                "legacy_mode_resets",
                "link",
                "modes",
                "mouse_encoding",
                "native_status",
                "next_image",
                "notices",
                "numbered_images",
                "pen",
                "pending_command",
                "pixels",
                "protected",
                "replies",
                "runs",
                "saved_docs_charset",
                "saved_modes",
                "saved_titles",
                "shell",
                "single_shift",
                "sixel_canvas",
                "sixel_colors",
                "statuses",
                "theme",
                "title",
                "tracking",
                "transfers",
                "using_utf8",
                "window_name",
            ],
        )
        primary = self._buffer(buffers["primary"], True, cfg)
        alternate = self._buffer(buffers["alternate"], False, cfg)
        parser_ = self._parser(top["parser"], cfg)
        # Parser.finish closes the decoder before the terminal emits its EOF
        # events. A callback can save the state before the last publication.
        if (parser_.ended and not parser_.at_ground_state) or (
            term["finished"] and not parser_.ended
        ):
            _fail("inconsistent end of input")
        published_frame = self._frame(published, cfg)
        epoch = _int(term["epoch"], "epoch")
        hold = term["hold"]
        charsets = _list(term["charsets"], "character sets", 4)
        if len(charsets) != 4:
            _fail("character sets")
        dec = _fields(term["dec_save"], "saved cursor", ("charset", "cursor", "modes"))
        dec_modes = _list(dec["modes"], "saved cursor", 2)
        if len(dec_modes) != 2:
            _fail("saved cursor")
        shape = term["cursor_shape"]
        if shape not in ("block", "underline", "bar"):
            _fail("cursor shape")
        mark = term["last_mark"]
        if mark is not None:
            items = _list(mark, "shell mark", 7)
            if len(items) != 7:
                _fail("shell mark")
            mark = (
                _int(items[0], "shell mark", -_I63, _I63),
                _str(items[1], "shell mark", 16),
                _bool(items[2], "shell mark"),
                _int(items[3], "shell mark", -_I63, _I63),
                _int(items[4], "shell mark", -_I63, _I63),
                _int(items[5], "shell mark", -_I63, _I63),
                _bool(items[6], "shell mark"),
            )
        host_theme = (
            cfg.theme if term["host_theme"] is None else _untheme(term["host_theme"])
        )
        pixels = term["pixels"]
        saved_titles: dict[int, list[str]] = {}
        for key, titles in _unpairs(term["saved_titles"], "saved titles", 4):
            saved_titles[_int(key, "saved titles", 0, 8)] = [
                _str(s, "saved titles") for s in _list(titles, "saved titles", 1 << 12)
            ]
        notices = {}
        for key, item in _unpairs(
            term["notices"], "notifications", limits.max_pending_notifications + 1
        ):
            n = _fields(item, "notification", ("body", "title", "urgency"))
            notices[_str(key, "notification")] = _notifications.PendingNotice(
                bytearray(_bytes(n["title"], "notification", ceiling)),
                bytearray(_bytes(n["body"], "notification", ceiling)),
                _choice(
                    n["urgency"], "notification urgency", ("low", "normal", "high")
                ),
            )
        transfers = {}
        for key, item in _unpairs(
            term["transfers"], "image transfers", limits.max_images + 1
        ):
            r = _fields(item, "image transfer", ("attrs", "body"))
            attrs = {}
            for k, v in _unpairs(r["attrs"], "image transfer", 1 << 10):
                attrs[_str(k, "image transfer", 64)] = _str(v, "image transfer")
            transfers[_int(key, "image transfer", -_I64, _I64)] = (
                attrs,
                _bytes(r["body"], "image transfer", ceiling),
            )
        canvas = term["sixel_canvas"]
        state: dict[str, object] = {
            "_config": cfg,
            "_host_theme": host_theme,
            "_pixels": None if pixels is None else _unpixels(pixels),
            "_epoch": epoch,
            "_serial": 1,
            "_token_serial": 0 if hold is None else 1,
            "_primary": primary,
            "_alternate": alternate,
            "_alt": _bool(term["alt"], "active buffer"),
            "_parser": parser_,
            "_using_utf8": _bool(term["using_utf8"], "terminal"),
            "_saved_docs_charset": None
            if term["saved_docs_charset"] is None
            else _uncharset(term["saved_docs_charset"], "saved character sets"),
            "_modes": {
                _int(m, "mode", 0, _I31) for m in _list(term["modes"], "modes", 1 << 12)
            },
            "_pen": _unstyle(term["pen"]),
            "_link": self._link(term["link"]),
            "_protected": _bool(term["protected"], "terminal"),
            "_theme": cfg.theme if term["theme"] is None else _untheme(term["theme"]),
            "_guest_colors": {
                _int(k, "guest color", 0, 255): _unrgb(v, "guest color")
                for k, v in _unpairs(term["guest_colors"], "guest colors", 256)
            },
            "_guest_palette": {
                _int(k, "guest palette", 0, 255): _unrgb(v, "guest palette")
                for k, v in _unpairs(term["guest_palette"], "guest palette", 256)
            },
            "_title": _str(term["title"], "title"),
            "_window_name": _opt_str(term["window_name"], "window name"),
            "_icon_title": _opt_str(term["icon_title"], "icon title"),
            "_saved_titles": saved_titles,
            "_notices": notices,
            "_cwd": _undirectory(term["cwd"], ceiling),
            "_statuses": {
                _str(k, "status key", 1 << 12): _unstatus(v)
                for k, v in _unpairs(
                    term["statuses"], "statuses", limits.max_status_records + 1
                )
            },
            "_native_status": _bool(term["native_status"], "terminal"),
            "_sixel_colors": None
            if term["sixel_colors"] is None
            else _int(
                term["sixel_colors"],
                "sixel registers",
                2,
                cfg.profile.queries.maximum_sixel_registers,
            ),
            "_sixel_canvas": None
            if canvas is None
            else _pair(canvas, "sixel canvas", _I31),
            "_next_image": _int(term["next_image"], "image number", 0, _I64),
            "_numbered_images": {
                _int(k, "image number"): _int(v, "image number")
                for k, v in _unpairs(
                    term["numbered_images"], "image numbers", limits.max_images + 1
                )
            },
            "_images": {
                _int(k, "image"): _pair(v, "image")
                for k, v in _unpairs(term["images"], "images", limits.max_images + 1)
            },
            "_transfers": transfers,
            "_shell": _unshell(term["shell"], limits),
            "_runs": [
                self._run(r)
                for r in _list(term["runs"], "shell runs", limits.max_shell_marks + 2)
            ],
            "_pending_command": _opt_str(term["pending_command"], "pending command"),
            "_last_mark": mark,
            "_replies": bytearray(_bytes(term["replies"], "replies", ceiling)),
            "_tracking": _int(term["tracking"], "mouse tracking", 0, _I31),
            "_mouse_encoding": _int(term["mouse_encoding"], "mouse encoding", 0, _I31),
            "_shape": shape,
            "_blinking": _bool(term["blinking"], "terminal"),
            "_hold": None
            if hold is None
            else HoldToken(
                0, _int(_fields(hold, "hold", ("epoch",))["epoch"], "hold epoch"), 1
            ),
            "_finished": _bool(term["finished"], "terminal"),
            "_failed": _bool(term["failed"], "terminal"),
            "_charsets": [_str(s, "character sets", 4) for s in charsets],
            "_charset": _int(term["charset"], "character set", 0, 3),
            "_single_shift": None
            if term["single_shift"] is None
            else _int(term["single_shift"], "character set", 0, 3),
            "_saved_modes": {
                _int(k, "saved mode", 0, _I31): _bool(v, "saved mode")
                for k, v in _unpairs(term["saved_modes"], "saved modes", 1 << 12)
            },
            "_legacy_mode_resets": _bool(term["legacy_mode_resets"], "terminal"),
            "_dec_save": (
                _uncursor_save(dec["cursor"], "saved cursor", self.links),
                _uncharset(dec["charset"], "saved cursor"),
                (
                    _bool(dec_modes[0], "saved cursor"),
                    _bool(dec_modes[1], "saved cursor"),
                ),
            ),
            "_has_alt_save": _bool(term["has_alt_save"], "terminal"),
            "_dirty": _bool(term["dirty"], "terminal"),
            "_flags": Boundary(0),
            "_inactive_rows": self._inactive(term, primary, alternate, cfg),
            "_frame": published_frame,
        }
        return state

    @staticmethod
    def _run(value: object) -> _ShellRun:
        r = _fields(
            value,
            "shell run",
            ("begin", "col", "line", "other_begin", "primary", "text"),
        )
        return _ShellRun(
            _opt_str(r["text"], "shell run"),
            _bool(r["primary"], "shell run"),
            _int(r["line"], "shell run", -_I63, _I63),
            _int(r["col"], "shell run", 0, _I31),
            _int(r["begin"], "shell run", 0, _I63),
            _int(r["other_begin"], "shell run", 0, _I63),
        )


_I63 = _I64
_HEADER = re.compile(r"[<=>?]?[0-9:;]*[ -/]*")


def read(raw: bytes, limits: Limits) -> dict[str, object]:
    """Parse and validate a schema 2 document into the installer's field mapping."""
    if len(raw) > limits.max_checkpoint_bytes:
        msg = "state exceeds byte ceiling"
        raise CheckpointError(msg)
    try:
        document = json.loads(
            raw, object_pairs_hook=_no_duplicates, parse_constant=_no_constant
        )
        if not isinstance(document, dict) or dumps(document) != raw:
            _fail("noncanonical JSON")
        return _Reader(limits).build(document)
    except (CheckpointError, MemoryError):
        raise
    except Exception as exc:
        msg = f"malformed checkpoint ({type(exc).__name__}: {exc})"
        raise CheckpointError(msg) from exc


def _no_constant(name: str) -> t.NoReturn:
    msg = f"invalid checkpoint: number {name}"
    raise CheckpointError(msg)


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out = dict(pairs)
    if len(out) != len(pairs):
        _fail("repeated field name")
    return out
