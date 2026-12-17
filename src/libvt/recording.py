"""Versioned portable emulator state and ordered byte/action journals."""

from __future__ import annotations

import base64
import codecs
import copy
import dataclasses
import enum
import json
import os
import pathlib
import re
import tempfile
import typing as t
from collections import abc
from dataclasses import dataclass

from . import (
    _checkpoint,
    _implementation,
    _notifications,
    config,
    events,
    frame,
    graphics,
    host,
    input as keyboard,
    parser,
    status,
    style,
)
from ._packed import Viewport, as_packed
from .config import _DEFAULT_CONFIG, Limits, _count
from .errors import CheckpointError, IncompleteRecording, ProtocolError, ScreenMismatch
from .grid import Grid, _same_row_objects
from .observation import Publications
from .terminal import _IDS, Boundary, HoldToken, Terminal, _ShellRun

if t.TYPE_CHECKING:
    from ._failure_replay import AssertionView, UnavailableView


type _Path = str | os.PathLike[str]
type _Json = str | int | float | list[_Json] | None
type _Kind = t.Literal["checkpoint", "recording"]

_COLLECTION_TAGS: dict[type, str] = {list: "l", tuple: "t", set: "s", frozenset: "f"}
_OLD_FIELD_COUNTS: dict[type, tuple[int, ...]] = {
    parser.Params: (1,),
    config.ScreenBehavior: (3, 4, 14, 15, 16, 17, 18, 19, 20, 21),
    config.QueryBehavior: (5,),
    config.InputBehavior: (4,),
    config.UnicodeBehavior: (5,),
    config.Policy: (6, 8, 10),
    config.Limits: (19, 20, 22),
}
_DERIVED_FIELDS = frozenset(
    (
        "_width_model",
        "_phantom_column",
        "_source_grid",
        "_history_start",
        "_source_revision",
        "_source_at",
        "_cursor_missing",
        "_byte_charge",
        "_crop_origin",
        "_scope",
    )
)
_FORMATS = {
    "checkpoint": {1: "published-frame/1", _checkpoint.FORMAT: _checkpoint.SCHEMA},
    "recording": {1: "published-frame/1", 2: "journal/2"},
}
_OMIT = {
    "_native",
    "_native_binding",
    "_native_engines",
    "_native_grid",
    "_native_hist",
    "_native_template",
    "_eng",
    "_listeners",
    "_pubs",
    "_scope",
    "_working_cache",
    "_working_serial",
    "_recorders",
    "_raw_recorder",
    "_requests",
    "_recorded_clipboard_targets",
    "_replay_sender_limits",
    "_transfer_sizes",
    "_on_event",
    "_request_owner",
    "_reply_listener",
    "_feed_origin",
}
_CLASSES = {
    c.__name__: c
    for module in (
        config,
        frame,
        graphics,
        host,
        keyboard,
        parser,
        status,
        style,
        _notifications,
    )
    for c in vars(module).values()
    if isinstance(c, type)
    and c.__module__ == module.__name__
    and c not in (config._ReplayLimits, graphics._TransferBudget)
    and (dataclasses.is_dataclass(c) or issubclass(c, (enum.Enum, tuple)))
}
_CLASSES.update(
    {
        "Grid": Grid,
        "Parser": parser.Parser,
        "HoldToken": HoldToken,
        "_ShellRun": _ShellRun,
        "Boundary": Boundary,
    }
)


def _state(term: Terminal) -> dict[str, object]:
    if term._requests:
        msg = "resolve pending host requests before saving"
        raise CheckpointError(msg)
    result = {k: v for k, v in vars(term).items() if k not in _OMIT}
    latest = {number: i for i, number in term._numbered_images.items()}
    result["_image_numbers"] = latest
    # Earlier files expose one image per number. Save extra owners only for ties.
    if len(latest) == len(term._numbered_images):
        del result["_numbered_images"]
    return result


def _install(
    state: dict[str, object], on_event: abc.Callable[[events.Event], None] | None = None
) -> Terminal:
    term = Terminal.__new__(Terminal)
    term.__dict__.update(state)
    old_saves = state.get("_saved_modes")
    if isinstance(old_saves, set):
        # These files retained only enabled bits and treated missing named bits as off.
        term._saved_modes = {int(n): True for n in old_saves if isinstance(n, int)}
        term._legacy_mode_resets = True
        if term._alt and {47, 1047, 1049} <= term._modes:
            term._modes.difference_update({47, 1047})
    if "_placements" in state:
        term._primary.placements, term._alternate.placements = [], []
        term._g.placements = term.__dict__.pop("_placements")
        term._next_image = max(1 << 31, max(term._images, default=0))
    latest = term.__dict__.pop("_image_numbers", {})
    if "_numbered_images" not in state:
        term._numbered_images = {
            i: number for number, i in latest.items() if i in term._images
        }
    if "_dec_save" not in state:
        g = term._g
        term._dec_save = g.saved, g.saved_charset, g.saved_modes
        term._has_alt_save = term._alt
    if "_modify" in state:
        term._g.modify_other_keys = term.__dict__.pop("_modify")
    for grid in (term._primary, term._alternate):
        if "glyph_sequence" not in vars(grid):
            _restore_origins(grid, term)
    if "_inactive_rows" not in state:
        inactive = term._primary if term._alt else term._alternate
        term._inactive_rows = (
            () if term.sync_hold else (*inactive.history, *inactive.lines)
        )
    if "_window_name" not in state:
        term._window_name = term._frame.window_name
    if "_using_utf8" not in state:
        term._using_utf8 = term._parser.encoding == "utf-8"
        term._saved_docs_charset = None
    if "_runs" not in state:
        term._runs = []
        term._pending_command = None
        term._last_mark = None
        old_start = term.__dict__.pop("_command_start", None)
        if old_start:
            grid = term._g
            line, col = old_start
            before = []
            for row in (*grid.history, *grid.lines):
                before.extend(
                    c._origin for c in (row[:col] if row.identity == line else row)
                )
                if row.identity == line:
                    break
            term._runs.append(
                _ShellRun(
                    term._shell.current.text if term._shell.current else None,
                    grid.primary,
                    line,
                    col,
                    max(map(abs, before), default=0),
                    (term._alternate if grid.primary else term._primary).glyph_sequence,
                )
            )
    if "_host_theme" not in state:
        previous = term._theme
        host = term._config.theme
        term._host_theme = host
        term._guest_palette = {
            i: rgb for i, rgb in enumerate(previous.palette) if rgb != host.palette[i]
        }
        term._guest_colors = {
            code: getattr(previous, field)
            for code, field in ((10, "foreground"), (11, "background"), (12, "cursor"))
            if getattr(previous, field) != getattr(host, field)
        }
    if "_notices" not in state:
        term._notices = {}
        term._icon_title = None
        term._saved_titles = {1: [], 2: []}
    if "_sixel_colors" not in state:
        term._sixel_colors = term._config.profile.queries.sixel_registers
        term._sixel_canvas = None
    term._transfer_sizes = {
        key: graphics._pending_charge(
            attrs, data, term._config.limits.max_transfer_bytes
        )
        for key, (attrs, data) in term._transfers.items()
    }
    term._source = next(_IDS)
    term._scope = frame._SourceScope()
    term._on_event = on_event
    term._request_owner = None
    term._reply_listener = None
    term._pubs = Publications()
    term._working_cache = {}
    term._working_serial = 0
    term._recorders = []
    term._raw_recorder = None
    term._requests = set()
    term._frame = dataclasses.replace(
        term._frame,
        revision=dataclasses.replace(
            term._frame.revision, source=term._source, _scope=term._scope
        ),
        _width_model=term._config.profile.unicode,
        _phantom_column=term._config.profile.screen.pending_wrap_phantom_col,
    )
    if term.sync_hold:
        term._hold = dataclasses.replace(
            term.sync_hold, source=term._source, _scope=term._scope
        )
    term._pubs.publish(term._frame)
    if term._finished:
        term._pubs.finish()
    return term


def _restore_origins(grid: Grid, term: Terminal) -> None:
    """Give pre-bookmark checkpoints content identities within the restored source."""
    rows: dict[int, frame.Row] = {}

    def restored(row: frame.Row) -> frame.Row:
        if id(row) in rows:
            return rows[id(row)]
        cells = []
        origin = 0
        for cell in row:
            if cell.width or cell.role != "continuation":
                origin = grid.new_origin() if cell.written and cell.width else 0
            cells.append(dataclasses.replace(cell, _origin=origin))
        rows[id(row)] = result = dataclasses.replace(row, cells=tuple(cells))
        return result

    grid.glyph_sequence = 0
    if grid is term._g:
        current = term._frame
        term._frame = dataclasses.replace(
            current,
            grid=tuple(map(restored, current.grid)),
            history=tuple(map(restored, current.history)),
        )
    grid.lines[:] = list(map(restored, grid.lines))
    grid.restore_history(tuple(map(restored, grid.history)))


def clone(term: Terminal) -> Terminal:
    """Copy emulator values into an independent source with fresh observers."""
    term._quiesce_native()  # an optional engine hands the viewport back first
    return _install(copy.deepcopy(_state(term)))


_BY_VALUE = (style.Style, style.Indexed, style.RGB)


def _encode(value: object) -> bytes:
    table = []
    ids = {}
    held = []
    # Equal renditions share one record. Each link opening has its own
    # scrollback charge, even when its URI and ID match another opening.
    interned: dict[tuple[type, object], object] = {}

    def pack(o: object) -> _Json:
        # Store rendition values in the original checkpoint format.
        if isinstance(o, style.UnderlineStyle):
            return int(o)
        if isinstance(o, enum.Enum):
            return ["e", type(o).__name__, o.value]
        if o is None or isinstance(o, (str, int, float)):
            return o
        if isinstance(o, (bytes, bytearray)):
            return ["b" if type(o) is bytes else "a", base64.b64encode(o).decode()]
        if isinstance(o, _BY_VALUE):
            o = interned.setdefault((type(o), o), o)
        ident = id(o)
        if ident in ids:
            return ["r", ids[ident]]
        index = len(table)
        ids[ident] = index
        held.append(o)
        table.append(None)
        if isinstance(o, frame.Row):
            args = [pack(o.cells), pack(o.wrapped), pack(o.identity)]
            if o._reflow_glyph:
                args.append(o._reflow_glyph)
            record = ["v", "Row", args]
        elif dataclasses.is_dataclass(o):
            values = [
                pack(getattr(o, f.name))
                for f in dataclasses.fields(o)
                if f.name not in _DERIVED_FIELDS
            ]
            if isinstance(o, config.Policy):
                # Version one reserved the fifth field for checksum reports.
                values.insert(4, False)
            record = [
                "v",
                "Frame" if isinstance(o, frame.Frame) else type(o).__name__,
                values,
            ]
        elif isinstance(o, style.RGB):
            record = ["t", list(o)]
        elif isinstance(o, tuple) and hasattr(o, "_fields"):
            record = ["n", type(o).__name__, list(map(pack, o))]
        elif isinstance(o, dict):
            record = ["d", [[pack(k), pack(v)] for k, v in o.items()]]
        elif isinstance(o, (list, tuple, set, frozenset)):
            tag_type = (
                list
                if isinstance(o, list)
                else frozenset
                if isinstance(o, frozenset)
                else type(o)
            )
            record = [
                _COLLECTION_TAGS[tag_type],
                list(map(pack, o)),
            ]
        elif isinstance(o, (Grid, parser.Parser)):
            attrs = vars(o).copy()
            if isinstance(o, Grid):
                attrs.pop("_history_snapshot", None)
                attrs["lines"] = list(o.lines)
            if isinstance(o, parser.Parser):
                attrs.pop("_native_scan", None)
                attrs["decoder"] = o.decoder.getstate()
            record = ["o", type(o).__name__, pack(attrs)]
        else:
            msg = f"unsupported stored value {type(o).__name__}"
            raise CheckpointError(msg)
        table[index] = record
        return ["r", index]

    root = pack(value)
    return json.dumps([root, table], ensure_ascii=True, separators=(",", ":")).encode()


def _decode(raw: bytes, limits: Limits) -> object:
    if len(raw) > limits.max_checkpoint_bytes:
        msg = "state exceeds byte ceiling"
        raise CheckpointError(msg)
    try:
        return _decode_table(raw, limits)
    except (
        ValueError,
        TypeError,
        IndexError,
        KeyError,
        AttributeError,
        RecursionError,
    ) as exc:
        msg = "malformed emulator state"
        raise CheckpointError(msg) from exc


def _decode_table(raw: bytes, limits: Limits) -> object:
    root, table = json.loads(raw)
    done = {}
    busy = set()

    def unpack(item: object) -> object:
        if item is None or isinstance(item, (str, int, float)):
            return item
        if not isinstance(item, list):
            msg = "invalid stored scalar"
            raise TypeError(msg)
        tag = item[0]
        if tag in ("a", "b"):
            data = base64.b64decode(item[1], validate=True)
            return bytearray(data) if tag == "a" else data
        if tag == "e":
            cls = _CLASSES[item[1]]
            if not issubclass(cls, enum.Enum):
                msg = "invalid enum"
                raise ValueError(msg)
            return cls(item[2])
        if tag != "r":
            msg = "invalid reference"
            raise ValueError(msg)
        i = item[1]
        if type(i) is not int or i < 0 or i >= len(table) or i in busy:
            msg = "invalid object reference"
            raise ValueError(msg)
        if i in done:
            return done[i]
        busy.add(i)
        rec = table[i]
        kind = rec[0]
        if kind in ("t", "l", "s", "f"):
            v = {"t": tuple, "l": list, "s": set, "f": frozenset}[kind](
                unpack(x) for x in rec[1]
            )
        elif kind == "d":
            v = {unpack(k): unpack(val) for k, val in rec[1]}
        elif kind in ("v", "n"):
            cls = _CLASSES[rec[1]]
            args = [unpack(x) for x in rec[2]]
            if kind == "n" and issubclass(cls, tuple):
                v = cls(*args)
            elif kind == "v" and dataclasses.is_dataclass(cls):
                if cls is config.Policy:
                    if len(args) < 5 or type(args[4]) is not bool:
                        msg = "invalid saved checksum permission"
                        raise ValueError(msg)
                    del args[4]
                if cls is frame.Row and len(args) == 3:
                    args.append("")
                if cls is frame.Fidelity and isinstance(args[-1], tuple):
                    args[-1] = frozenset(args[-1])
                if cls is frame.Cell and len(args) == 7:
                    args.append(0)
                if len(args) in _OLD_FIELD_COUNTS.get(cls, ()):
                    missing = dataclasses.fields(cls)[len(args) :]
                    args.extend(
                        True
                        if cls is config.ScreenBehavior
                        and f.name == "allow_encoding_switch"
                        else f.default
                        for f in missing
                    )
                if cls is keyboard.InputState and len(args) == 8:
                    args.extend((True, False, False))
                if cls is status.ProgramStatus and len(args) == 6:
                    args.extend((None, args[5]))
                if cls is graphics.Placement and len(args) == 6:
                    args.extend((False, None, frame.Position(0, 0)))
                if cls is graphics.Placement and len(args) == 9:
                    args.extend((0, 0, 0, 0, 0, 0))
                if cls is graphics.Placement and len(args) == 15:
                    args.append(None)
                if cls is frame.Frame and len(args) == 16:
                    args.extend((0, (0, 0), True))
                if cls is frame.Frame and len(args) == 19:
                    args.append(None)
                if cls is frame.Frame and len(args) == 20:
                    args.append(())
                if cls is frame.Frame and len(args) == 21:
                    args.append(None)
                v = cls(
                    **dict(
                        zip(
                            [
                                f.name
                                for f in dataclasses.fields(cls)
                                if f.name not in _DERIVED_FIELDS
                            ],
                            args,
                            strict=True,
                        )
                    )
                )
                if isinstance(v, frame.Cell) and len(v.text) > max(
                    1, limits.max_grapheme_codepoints
                ):
                    msg = "saved grapheme exceeds recipient codepoint ceiling"
                    raise CheckpointError(msg)
                if isinstance(v, frame.Row) and (
                    not isinstance(v._reflow_glyph, str)
                    or (
                        v._reflow_glyph
                        and (
                            len(v) != 1
                            or len(v._reflow_glyph)
                            > max(1, limits.max_grapheme_codepoints)
                            or v[0].text != " "
                            or v[0].width != 1
                            or not v[0].written
                        )
                    )
                ):
                    msg = "invalid saved one-column glyph"
                    raise CheckpointError(msg)
                if isinstance(v, frame.Row):
                    # The first native read needs the published rows as well as
                    # the working rows in the same layout as a fresh terminal.
                    v = as_packed(v)
                if (
                    isinstance(v, frame.Shell)
                    and len(v.commands) > limits.max_shell_marks
                ):
                    msg = "saved shell commands exceed recipient mark ceiling"
                    raise CheckpointError(msg)
                if isinstance(v, frame.Frame):
                    if v.rows * v.cols > limits.max_cells:
                        msg = "published viewport exceeds recipient cell ceiling"
                        raise CheckpointError(msg)
                    if not isinstance(v.history, tuple) or not all(
                        isinstance(row, frame.Row) for row in v.history
                    ):
                        msg = "invalid published scrollback rows"
                        raise CheckpointError(msg)
                    if (
                        sum(row._retained_bytes for row in v.history)
                        > limits.max_scrollback_bytes
                    ):
                        msg = "published scrollback exceeds recipient byte ceiling"
                        raise CheckpointError(msg)
            else:
                msg = "invalid record"
                raise ValueError(msg)
        elif kind == "o" and rec[1] in ("Grid", "Parser"):
            cls = _CLASSES[rec[1]]
            attrs = unpack(rec[2])
            if not isinstance(attrs, dict) or not all(
                isinstance(k, str) and not k.startswith("__") for k in attrs
            ):
                msg = "invalid stored fields"
                raise ValueError(msg)
            v = cls.__new__(cls)
            if cls is Grid:
                attrs.pop("_history_snapshot", None)
                size = attrs["size"]
                if (
                    not isinstance(size, frame.Size)
                    or min(size) <= 0
                    or size.rows * size.cols > limits.max_cells
                    or len(attrs["lines"]) != size.rows
                    or any(
                        not isinstance(r, frame.Row) or len(r) != size.cols
                        for r in attrs["lines"]
                    )
                ):
                    msg = "invalid checkpoint grid geometry"
                    raise ValueError(msg)
                if len(attrs["keys"]) - 1 > limits.max_keyboard_depth:
                    msg = "saved keyboard stack exceeds recipient depth"
                    raise CheckpointError(msg)
                if max(len(attrs.get("leading", "")), len(attrs["last"])) > max(
                    1, limits.max_grapheme_codepoints
                ):
                    msg = "saved grapheme prefix exceeds recipient codepoint ceiling"
                    raise CheckpointError(msg)
                history = attrs["history"]
                owner = attrs["config"]
                if (
                    not isinstance(owner, config.Config)
                    or not isinstance(history, list)
                    or len(history) > owner.scrollback
                    or not all(isinstance(row, frame.Row) for row in history)
                ):
                    msg = "invalid saved scrollback"
                    raise CheckpointError(msg)
                attrs["hist_bytes"] = sum(row._retained_bytes for row in history)
                if attrs["hist_bytes"] > min(
                    limits.max_scrollback_bytes, owner.limits.max_scrollback_bytes
                ):
                    msg = "saved scrollback exceeds its byte ceiling"
                    raise CheckpointError(msg)
            else:
                if attrs["encoding"] not in ("utf-8", "latin-1"):
                    msg = "invalid wire encoding"
                    raise ValueError(msg)
                # Older decoders always honored the DOCS wire switch.
                attrs.setdefault("allow_encoding_switch", True)
                if "tmux_passthrough" not in attrs:
                    old_dcs = attrs.get("dcs")
                    payload = attrs.get("payload")
                    if (
                        attrs["state"] == "dcs"
                        and not attrs["header"]
                        and isinstance(old_dcs, parser.Csi)
                        and old_dcs.final == "t"
                        and isinstance(payload, bytearray)
                        and payload.startswith(b"mux;")
                    ):
                        attrs["payload"] = payload.replace(b"\x1b\x1b", b"\x1b")
                    attrs["tmux_passthrough"] = True
                    attrs["tmux_window_rename"] = False
                    attrs["abort_dispatch_osc"] = False
                pending = attrs.pop("decoder")
                decoder = codecs.getincrementaldecoder(attrs["encoding"])("replace")
                decoder.setstate(pending)
                attrs["decoder"] = decoder
            v.__dict__.update(attrs)
            if isinstance(v, parser.Parser):
                if not hasattr(v, "_tmux_prefix"):
                    v._tmux_prefix = -1
                    if (
                        v.tmux_passthrough
                        and v.state == "dcs"
                        and v.dcs is not None
                        and v.dcs.final == "t"
                        and not v.header
                    ):
                        prefix = bytes(v.payload[:4])
                        if prefix == b"mux;" or (
                            not v.overflow and b"mux;".startswith(prefix)
                        ):
                            v._tmux_prefix = len(prefix)
                if v.state in ("csi", "dcs_header") and not re.fullmatch(
                    r"[<=>?]?[0-9:;]*[ -/]*", v.header
                ):
                    # Older writers retained invalid parameters after an intermediate.
                    v._open("csi_ignore" if v.state == "csi" else "dcs_ignore")
                if v.state == "ignored":
                    # Older checkpoints flagged every SOS/PM payload as over budget.
                    v.overflow = False
                if not 0 <= v.start <= v.offset:
                    msg = "invalid continuation offsets"
                    raise CheckpointError(msg)
                if v.state in ("csi", "dcs", "dcs_header") and (
                    v._header_slots() > limits.max_params
                    or len(v.header) > max(16, limits.max_params * 12)
                ):
                    msg = "saved control header exceeds recipient parameter ceiling"
                    raise CheckpointError(msg)
                if len(v.payload) > getattr(limits, v._payload_field()):
                    msg = "saved control payload exceeds recipient byte ceiling"
                    raise CheckpointError(msg)
                if v.continuation_bytes > limits.max_continuation_bytes:
                    msg = (
                        f"continuation ({v.continuation_bytes} bytes) exceeds "
                        f"Limits.max_continuation_bytes "
                        f"({limits.max_continuation_bytes})"
                    )
                    raise CheckpointError(msg)
        else:
            msg = "unsupported stored value"
            raise ValueError(msg)
        busy.remove(i)
        done[i] = v
        return v

    return unpack(root)


def _check_saved_graphics(
    images: object,
    numbers: object,
    numbered_images: object,
    transfers: object,
    canvas: object,
    buffers: tuple[object, ...],
    limits: Limits,
) -> None:
    if (
        not isinstance(images, dict)
        or not isinstance(transfers, dict)
        or max(len(images), len(transfers)) > limits.max_images
    ):
        msg = "saved images exceed the recipient ceiling"
        raise CheckpointError(msg)

    def valid_id(value: object) -> bool:
        return type(value) is int and 0 <= value <= graphics._MAX_IDENTIFIER

    if (
        not all(map(valid_id, images))
        or not isinstance(numbers, dict)
        or not all(valid_id(n) and valid_id(i) for n, i in numbers.items())
        or not isinstance(numbered_images, dict)
        or len(numbered_images) > len(images)
        or not all(
            valid_id(i) and i in images and valid_id(n)
            for i, n in numbered_images.items()
        )
    ):
        msg = "invalid saved Kitty identifier"
        raise CheckpointError(msg)
    occupied = 0
    for key, transfer in transfers.items():
        if type(key) is not int or not valid_id(abs(key)):
            msg = "invalid unfinished Kitty identifier"
            raise CheckpointError(msg)
        if not isinstance(transfer, tuple) or len(transfer) != 2:
            msg = "invalid unfinished image"
            raise CheckpointError(msg)
        attrs, body = transfer
        if not isinstance(attrs, dict) or not isinstance(body, bytes):
            msg = "invalid unfinished image body"
            raise CheckpointError(msg)
        if any(
            not isinstance(attrs.get(k, ""), str)
            or graphics._identifier(attrs.get(k, "")) is None
            for k in graphics._KITTY_IDENTIFIERS
        ):
            msg = "invalid unfinished Kitty control identifier"
            raise CheckpointError(msg)
        available = min(
            limits.max_transfer_bytes, limits.max_active_transfer_bytes - occupied
        )
        charge = graphics._pending_charge(attrs, body, available)
        if charge > available:
            msg = "saved image transfers exceed recipient byte ceilings"
            raise CheckpointError(msg)
        occupied += charge
    for pixels in (*images.values(), canvas if canvas is not None else (0, 0)):
        if (
            not isinstance(pixels, tuple)
            or len(pixels) != 2
            or any(type(value) is not int or value < 0 for value in pixels)
            or max(pixels) > limits.max_image_dimension
        ):
            msg = "saved raster exceeds recipient dimension ceiling"
            raise CheckpointError(msg)
    for placements in buffers:
        if (
            not isinstance(placements, (list, tuple))
            or len(placements) > limits.max_placements
        ):
            msg = "saved graphics placements exceed the recipient ceiling"
            raise CheckpointError(msg)
        for placement in placements:
            if (
                not isinstance(placement, graphics.Placement)
                or not isinstance(placement.rect, frame.Rect)
                or (
                    placement.pixel_size
                    and max(placement.pixel_size) > limits.max_image_dimension
                )
                or placement.rect.rows > limits.max_image_dimension
            ):
                msg = "saved placement exceeds recipient dimension ceiling"
                raise CheckpointError(msg)
            if placement.protocol == "kitty" and not all(
                valid_id(i)
                for i in (
                    placement.image_id,
                    placement.placement_id,
                    *(placement.parent or ()),
                )
            ):
                msg = "invalid saved Kitty placement identifier"
                raise CheckpointError(msg)


def _read_state(raw: bytes, limits: Limits) -> dict[str, object]:
    legacy = _state_format(raw) == 1
    if not legacy:
        state: object = _checkpoint.read(raw, limits)
    else:
        state = _decode(raw, limits)
    if not isinstance(state, dict):
        msg = "invalid checkpoint state"
        raise CheckpointError(msg)
    cfg = state.get("_config")
    primary = state.get("_primary")
    alternate = state.get("_alternate")
    pub = state.get("_frame")
    statuses = state.get("_statuses")
    replies = state.get("_replies")
    runs = state.get("_runs", [])
    if not (
        isinstance(cfg, config.Config)
        and isinstance(primary, Grid)
        and isinstance(alternate, Grid)
        and isinstance(pub, frame.Frame)
        and isinstance(statuses, dict)
        and isinstance(replies, bytearray)
        and isinstance(runs, list)
        and isinstance(state.get("_parser"), parser.Parser)
        and isinstance(state.get("_modes"), set)
        and isinstance(state.get("_alt"), bool)
        and isinstance(state.get("_epoch"), int)
        and isinstance(state.get("_serial"), int)
        and isinstance(state.get("_finished"), bool)
        and isinstance(state.get("_failed"), bool)
    ):
        msg = "invalid checkpoint state"
        raise CheckpointError(msg)
    limits = cfg.limits._intersection(limits)
    inactive = state.get("_inactive_rows", ())
    if not isinstance(inactive, tuple) or not all(
        isinstance(row, frame.Row) for row in inactive
    ):
        msg = "invalid retained inactive rows"
        raise CheckpointError(msg)
    if (
        sum(row._retained_bytes for row in inactive[: -pub.rows])
        > limits.max_scrollback_bytes
    ):
        msg = "published inactive history exceeds recipient byte ceiling"
        raise CheckpointError(msg)
    if legacy:
        # The old graph shares row references. Packing the viewport and
        # compressing scrollback can replace those objects.
        background = primary if state["_alt"] else alternate
        current = _same_row_objects(inactive, (*background.history, *background.lines))
        for grid in (primary, alternate):
            grid.lines = Viewport(grid.lines)
            grid.restore_history(tuple(grid.history))
        if current:
            state["_inactive_rows"] = (*background.history, *background.lines)
    if len(runs) > max(1, limits.max_shell_marks):
        msg = "saved shell runs exceed recipient mark ceiling"
        raise CheckpointError(msg)
    published_statuses = pub.statuses
    if (
        not isinstance(published_statuses, frame.StatusMap)
        or len(published_statuses) > limits.max_status_records
        or len(statuses) > limits.max_status_records
    ):
        msg = "saved status records exceed the recipient ceiling"
        raise CheckpointError(msg)
    if len(replies) > limits.max_reply_bytes:
        msg = "saved reply bytes exceed the recipient ceiling"
        raise CheckpointError(msg)
    _check_saved_graphics(
        state.get("_images", {}),
        state.get("_image_numbers", {}),
        state.get("_numbered_images", {}),
        state.get("_transfers", {}),
        state.get("_sixel_canvas"),
        (
            state.get("_placements", ()),
            getattr(primary, "placements", ()),
            getattr(alternate, "placements", ()),
            pub.graphics,
        ),
        limits,
    )
    for zones in (
        primary.zones,
        alternate.zones,
        pub.prompt_zones,
    ):
        if (
            not isinstance(zones, tuple)
            or len(zones) > limits.max_shell_marks
            or any(not isinstance(zone, frame.PromptZone) for zone in zones)
        ):
            msg = "saved prompt zones exceed recipient bounds or contain invalid state"
            raise CheckpointError(msg)
    if any(
        not isinstance(key, str)
        or not key.startswith("_")
        or key.startswith("__")
        or key in _OMIT
        for key in state
    ):
        msg = "invalid checkpoint state fields"
        raise CheckpointError(msg)
    notices = state.get("_notices", {})
    if (
        not isinstance(notices, dict)
        or len(notices) > limits.max_pending_notifications
        or any(
            not isinstance(key, str)
            or not isinstance(notice, _notifications.PendingNotice)
            or not isinstance(notice.title, bytearray)
            or not isinstance(notice.body, bytearray)
            or len(notice.title) + len(notice.body) > limits.max_notification_bytes
            for key, notice in notices.items()
        )
    ):
        msg = "saved notifications exceed bounds or contain invalid state"
        raise CheckpointError(msg)
    return state


def _state_format(raw: bytes | None) -> int:
    """Keep the original envelope when saving a version-one state again."""
    return _checkpoint.FORMAT if raw is not None and raw.startswith(b"{") else 1


def _save(path: _Path, kind: _Kind, number: int, raw: bytes) -> None:
    version = _FORMATS[kind][number]
    header = f"libvt {kind} {number} {version} unicode-17.0 {len(raw)}\n".encode()
    target = pathlib.Path(path).absolute()
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".libvt-")
    staged = pathlib.Path(name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(header)
            f.write(raw)
        staged.replace(target)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise


def _load(source: _Path | t.BinaryIO, kind: _Kind, limits: Limits) -> tuple[int, bytes]:
    if isinstance(source, (str, os.PathLike)):
        with pathlib.Path(source).open("rb") as handle:
            return _read_envelope(handle, kind, limits)
    return _read_envelope(source, kind, limits)


def _read_up_to(source: t.BinaryIO, size: int) -> bytes:
    """Read a finite source through EOF or a byte ceiling, accepting short reads."""
    data = bytearray()
    while len(data) < size:
        part = source.read(min(65536, size - len(data)))
        if not part:
            break
        data.extend(part)
    return bytes(data)


def _read_envelope(
    f: t.BinaryIO, kind: _Kind, limits: Limits, *, header: bytes | None = None
) -> tuple[int, bytes]:
    parts = (f.readline(256) if header is None else header).split()
    if len(parts) != 6 or parts[:2] != [b"libvt", kind.encode()]:
        msg = f"unsupported file version or header: not a libvt {kind} file"
        raise CheckpointError(msg)
    known = _FORMATS[kind]
    if not parts[2].isdigit() or not parts[-1].isdigit():
        msg = "unsupported file version or header: unreadable format or length"
        raise CheckpointError(msg)
    number = int(parts[2])
    if number not in known:
        reads = ", ".join(map(str, sorted(known)))
        why = (
            f"was written by a newer libvt; this one reads {reads}"
            if number > max(known)
            else f"is not one of {reads}"
        )
        msg = f"unsupported file version or header: {kind} format {number} {why}"
        raise CheckpointError(msg)
    if parts[3] != known[number].encode() or parts[4] != b"unicode-17.0":
        seen = " ".join(p.decode("ascii", "replace") for p in parts[3:5])
        msg = (
            "unsupported file version or header: "
            f"{seen} is not {known[number]} unicode-17.0"
        )
        raise CheckpointError(msg)
    n = int(parts[-1])
    if n > limits.max_checkpoint_bytes:
        msg = "declared file exceeds byte ceiling"
        raise CheckpointError(msg)
    data = _read_up_to(f, n + 1)
    if len(data) != n:
        msg = "truncated or oversized payload"
        raise CheckpointError(msg)
    if kind == "checkpoint" and number != _state_format(data):
        msg = f"checkpoint payload does not match its format {number} header"
        raise CheckpointError(msg)
    return number, data


def _restore_checkpoint(
    raw: bytes,
    limits: Limits,
    on_event: abc.Callable[[events.Event], None] | None,
    *,
    replay: bool = False,
) -> Terminal:
    # Restoring can construct the first terminal without calling its initializer.
    if not Terminal._resolved:
        _implementation.resolve(Terminal)
    try:
        term = _install(_read_state(raw, limits), on_event)
        _install_limits(term, term._config.limits._intersection(limits, replay=replay))
    except (CheckpointError, MemoryError):
        raise
    except Exception as exc:
        # A document that parses but cannot be installed is still a bad checkpoint.
        msg = f"malformed checkpoint ({type(exc).__name__}: {exc})"
        raise CheckpointError(msg) from exc
    return term


def _install_limits(term: Terminal, limits: Limits) -> None:
    if limits is not term._config.limits:
        term._config = dataclasses.replace(term._config, limits=limits)
        term._primary.config = term._alternate.config = term._config
        term._parser.limits = limits


@dataclass(frozen=True, slots=True)
class Checkpoint:
    """Portable state sufficient to resume at the next wire byte."""

    _data: bytes
    _limits: Limits

    @classmethod
    def from_terminal(cls, term: Terminal) -> Checkpoint:
        """Capture current decoder, both buffers, modes and queued replies."""
        term._quiesce_native()  # an optional engine hands the viewport back first
        lim = term._config.limits
        if term._parser.continuation_bytes > lim.max_continuation_bytes:
            msg = (
                f"continuation ({term._parser.continuation_bytes} bytes) exceeds "
                f"Limits.max_continuation_bytes ({lim.max_continuation_bytes})"
            )
            raise CheckpointError(msg)
        if term._requests:
            msg = "resolve pending host requests before saving"
            raise CheckpointError(msg)
        raw = _checkpoint.dumps(_checkpoint.capture(term))
        if len(raw) > lim.max_checkpoint_bytes:
            msg = "checkpoint exceeds byte ceiling"
            raise CheckpointError(msg)
        return cls(raw, lim)

    def restore(
        self,
        *,
        on_event: abc.Callable[[events.Event], None] | None = None,
        limits: Limits | None = None,
    ) -> Terminal:
        """Resume under the supplied resource ceilings or those used at load."""
        recipient = self._limits._intersection(limits) if limits else self._limits
        return _restore_checkpoint(self._data, recipient, on_event)

    def save(self, path: str | os.PathLike[str]) -> None:
        """Write the versioned state with private file permissions."""
        _save(path, "checkpoint", _state_format(self._data), self._data)

    @classmethod
    def load(
        cls, path: _Path | t.BinaryIO, *, limits: Limits = _DEFAULT_CONFIG.limits
    ) -> Checkpoint:
        """Validate a checkpoint against the recipient's resource ceilings.

        Pass a path or an open binary stream. The reader accepts short
        reads and leaves a supplied stream open. A truncated payload
        or trailing data raises :exc:`~libvt.errors.CheckpointError`.
        """
        _, raw = _load(path, "checkpoint", limits)
        _read_state(raw, limits)
        return cls(raw, limits)


class Recording:
    """A bounded journal of byte input, publications and external decisions."""

    def __init__(self, term: Terminal, *, max_bytes: int) -> None:
        max_bytes = _count(max_bytes, "max_bytes")
        self._term: Terminal | None = term
        self._limits = term._config.limits
        self._budget = max_bytes
        self._size = 0
        self._initial: bytes | None = None
        self._actions: list[tuple[str, object]] = []
        self._marks: dict[str, tuple[int, int | None]] = {}
        self._locations: dict[frame.Revision, tuple[int, int | None]] = {}
        self.complete = False
        self._active = False
        self._track_assertions = False
        self._assertion: AssertionView | UnavailableView | None = None
        self.source = "emulator"

    def __enter__(self) -> t.Self:
        """Capture the initial state and start retaining actions on this source."""
        term = self._term
        if term is None or self._active:
            msg = "a recording can be started only once"
            raise RuntimeError(msg)
        try:
            raw = term.checkpoint()._data
        except CheckpointError:
            pass
        else:
            if len(raw) <= self._budget:
                self._initial = raw
                self._size = len(raw)
                self.complete = True
        self._locations[term.frame.revision] = (0, None)
        term._recorders.append(self)
        self._active = True
        if term._config.policy.clipboard_read == "ask" and term._on_event is None:
            self._append("unhandled_clipboard", None)
        return self

    def __exit__(self, *exc: object) -> None:
        """Stop retaining actions and keep the journal available for replay."""
        if self._term and self._active:
            self._term._recorders.remove(self)
            self._term = None
            self._active = False

    @property
    def marks(self) -> tuple[str, ...]:
        """Names of retained publication marks in insertion order."""
        return tuple(self._marks)

    def _append(self, op: str, value: object) -> None:
        if not self.complete:
            return
        cost = 16 + (len(value) if isinstance(value, bytes) else len(_encode(value)))
        if self._reserve(cost):
            self._actions.append((op, value))
            if op == "protocol_error" and self._term is not None:
                # A theme change can publish before its reply hits a limit.
                # Replaying that publication must include the outcome too.
                rev = self._term.frame.revision
                if self._locations.get(rev) == (len(self._actions) - 1, None):
                    self._locations[rev] = (len(self._actions), None)

    def _reserve(self, cost: int) -> bool:
        if not self.complete or cost > self._budget - self._size:
            self.complete = False
            return False
        self._size += cost
        return True

    def _publication(self, f: frame.Frame) -> None:
        if not self.complete or self._term is None:
            return
        if self._reserve(32):
            self._locations[f.revision] = (len(self._actions), None)

    def mark(self, name: str, *, frame: frame.Frame) -> None:
        """Name one publication from this journal, including an earlier one."""
        if name in self._marks:
            msg = "mark already exists"
            raise ValueError(msg)
        if frame.revision.view or frame.revision not in self._locations:
            msg = "publication outside recording"
            raise IncompleteRecording(msg)
        if not self._reserve(24 + len(name.encode())):
            msg = "recording mark exceeds the retained budget"
            raise IncompleteRecording(msg)
        self._marks[name] = self._locations[frame.revision]

    def save(self, path: str | os.PathLike[str]) -> None:
        """Write this versioned journal, including its initial state and marks."""
        self._save_actions(
            path, self._actions, self._marks, self.complete, self._assertion
        )

    def _save_actions(
        self,
        path: _Path,
        actions: list[tuple[str, object]],
        marks: dict[str, tuple[int, int | None]],
        complete: bool,
        assertion: AssertionView | UnavailableView | None,
    ) -> None:
        state = (self.source, self._initial, actions, marks, complete)
        payload = (*state, tuple(assertion)) if assertion else state
        _save(path, "recording", _state_format(self._initial), _encode(payload))

    def _save_unavailable(
        self,
        path: _Path,
        view: frame.Region,
        difference: str | None,
        *,
        known_prefix: bool,
    ) -> None:
        from ._failure_replay import UnavailableView

        note = UnavailableView.capture(
            view, initial=self._initial is not None, difference=difference
        )
        self._save_actions(
            path,
            self._actions if known_prefix else [],
            self._marks if known_prefix else {},
            False,
            note,
        )

    def _save_assertion(self, path: _Path, error: ScreenMismatch) -> None:
        from ._failure_replay import AssertionView

        target = error.actual
        assert target is not None
        if id(self) in error._journal_ends:
            end = error._journal_ends[id(self)]
            cut = None
        else:
            revision = target._source_revision or target.revision
            end, cut = self._locations.get(revision, (None, None))
        if end is None:
            self._save_unavailable(
                path, target, str(error), known_prefix=id(self) in error._journal_ends
            )
            return
        actions = self._actions[:end]
        if cut is not None:
            op, data = actions[-1]
            assert isinstance(data, bytes)
            actions[-1] = op, data[:cut]
        marks = {key: point for key, point in self._marks.items() if point[0] <= end}
        self._save_actions(
            path,
            actions,
            marks,
            self._initial is not None,
            AssertionView.capture(target, str(error)),
        )

    @classmethod
    def load(
        cls, path: _Path | t.BinaryIO, *, limits: Limits = _DEFAULT_CONFIG.limits
    ) -> Recording:
        """Load and validate a journal from a path or borrowed binary stream.

        As with :meth:`Checkpoint.load`, the reader accepts short reads,
        checks for trailing data and leaves a supplied stream open.
        """
        number, raw = _load(path, "recording", limits)
        return cls._from_payload(number, raw, limits)

    @classmethod
    def _from_payload(cls, number: int, raw: bytes, limits: Limits) -> Recording:
        r = cls.__new__(cls)
        state = _decode(raw, limits)
        if not isinstance(state, tuple) or len(state) not in (5, 6):
            msg = "invalid recording envelope"
            raise CheckpointError(msg)
        source, seed, actions, marks, complete = state[:5]
        r._assertion = None
        r._track_assertions = False
        if len(state) == 6:
            from ._failure_replay import AssertionView, UnavailableView

            observation = state[5]
            if isinstance(observation, tuple) and observation[:1] == ("unavailable",):
                if complete is not False:
                    msg = "complete recording has an unavailable observation"
                    raise CheckpointError(msg)
                r._assertion = UnavailableView.read(observation)
            else:
                r._assertion = AssertionView.read(observation)
        if not (
            isinstance(source, str)
            and (seed is None or isinstance(seed, bytes))
            and isinstance(actions, list)
            and isinstance(marks, dict)
            and isinstance(complete, bool)
            and all(
                isinstance(a, tuple) and len(a) == 2 and isinstance(a[0], str)
                for a in actions
            )
            and all(
                isinstance(k, str)
                and isinstance(v, tuple)
                and len(v) == 2
                and type(v[0]) is int
                and 0 <= v[0] <= len(actions)
                and (v[1] is None or (type(v[1]) is int and v[1] >= 0))
                for k, v in marks.items()
            )
        ):
            msg = "invalid recording state"
            raise CheckpointError(msg)
        r.source, r._initial, r._actions, r._marks, r.complete = (
            source,
            seed,
            actions,
            marks,
            complete,
        )
        if number != _state_format(seed):
            msg = f"recording initial state does not match its format {number} header"
            raise CheckpointError(msg)
        if seed is not None:
            _read_state(seed, limits)
        r._limits = limits
        r._active = False
        r._term = None
        r._locations = {}
        r._size = len(raw)
        r._budget = limits.max_checkpoint_bytes
        return r

    def _replay_output(
        self, to: str | None, chunk_size: int | None
    ) -> tuple[str, int, str | None]:
        from ._failure_replay import AssertionView, UnavailableView

        if to is None and not self.complete:
            if isinstance(self._assertion, UnavailableView):
                return self._assertion.output(), 1, None
            return "Replay unavailable: requested interval was lost", 1, None
        terminal = self.replay(to=to, chunk_size=chunk_size)
        if to is None and isinstance(self._assertion, AssertionView):
            output, status = self._assertion.output(terminal)
            return output, status, self._assertion.diagnostic if status == 0 else None
        return terminal.frame.text, 0, None

    def replay(
        self, *, to: str | None = None, chunk_size: int | None = None
    ) -> Terminal:
        """Reconstruct the marked publication or final recorded state."""
        if chunk_size is not None and chunk_size <= 0:
            msg = "chunk size must be positive"
            raise ValueError(msg)
        if self._initial is None or (to is None and not self.complete):
            msg = "requested interval was lost"
            raise IncompleteRecording(msg)
        if to is not None and to not in self._marks:
            msg = "unknown recording mark"
            raise IncompleteRecording(msg)
        upto, cut = self._marks[to] if to is not None else (len(self._actions), None)
        stored_targets: set[str] = set()
        for action in self._actions:
            match action:
                case "answer", (str(target), text) if text is None or isinstance(
                    text, str
                ):
                    stored_targets.add(target)
        # Enable events so the terminal owns pending reads and expires them on RIS.
        t = _restore_checkpoint(
            self._initial, self._limits, lambda _: None, replay=True
        )
        t._recorded_clipboard_targets = frozenset(stored_targets)

        def apply(op: str, v: object, end: int | None) -> None:
            match op, v:
                case (("feed" | "bytes"), bytes(data)):
                    if end is not None:
                        data = data[:end]
                    size = chunk_size or max(1, len(data))
                    for j in range(0, len(data), size):
                        # The journal owns publication boundaries, even without a
                        # clipboard handler. Keep its reads on the recording path.
                        t._ingest(data[j : j + size], native=False)
                    if op == "feed":
                        t._publish()
                case "implicit_osc", None if (
                    t._parser.state == "osc"
                    and t._parser.string_escape
                    and t._parser.abort_dispatch_osc
                ):
                    # The later lookahead byte belongs to the following ESC sequence.
                    command = t._parser._done_string(b"\x1b\\")
                    if not isinstance(command, parser.Osc):
                        msg = "invalid implicit OSC recording boundary"
                        raise IncompleteRecording(msg)
                    t._dispatch(command)
                    t._parser._open("esc")
                    t._parser.start = t._parser.offset - 1
                case "callback_failed", None:
                    t._failed = True
                case "publish", None:
                    t._publish()
                case "resize", (int(rows), int(cols), reflow, pixels) if (
                    reflow is None or isinstance(reflow, bool)
                ) and (pixels is None or isinstance(pixels, frame.CellPixels)):
                    t.resize(rows=rows, cols=cols, reflow=reflow, cell_pixels=pixels)
                case "theme", config.Theme() as theme:
                    t.set_theme(theme)
                case "process_exit", None:
                    t.notify_process_exit()
                case "finish", None:
                    t.finish()
                case "reset", bool(soft):
                    t.reset(soft=soft)
                case "expire", None if t.sync_hold is not None:
                    t.expire_sync(t.sync_hold)
                case "unhandled_clipboard", None:
                    t._on_event = None
                case "host_reply", bytes(raw):
                    t.enqueue_reply(raw)
                case "take_replies", None:
                    t.take_replies()
                case "answer", (str(selection), text) if text is None or isinstance(
                    text, str
                ):
                    request = next(
                        (
                            r
                            for r in t._requests
                            if r.protocol == 52 and r.selection == selection
                        ),
                        None,
                    )
                    if request is None:
                        msg = "missing clipboard decision"
                        raise IncompleteRecording(msg)
                    if text is None:
                        request.decline()
                    else:
                        request.reply(text)
                case (("mime_answer" | "clipboard_limit"), tuple(fields)):
                    format_name = "text/plain"
                    if op == "mime_answer" and len(fields) == 5:
                        protocol = 5522
                        selection, ident, mimes, format_name, decision = fields
                    elif op == "clipboard_limit" and len(fields) == 5:
                        protocol, selection, ident, mimes, decision = fields
                    else:
                        msg = "malformed clipboard decision"
                        raise IncompleteRecording(msg)
                    request = next(
                        (
                            r
                            for r in t._requests
                            if r.protocol == protocol
                            and r.selection == selection
                            and r.request_id == ident
                            and r.mime_types == mimes
                        ),
                        None,
                    )
                    if (
                        request is None
                        or not isinstance(format_name, str)
                        or (
                            decision is not None
                            and not isinstance(decision, (str, bytes))
                        )
                    ):
                        msg = "missing or invalid clipboard decision"
                        raise IncompleteRecording(msg)
                    if op == "clipboard_limit":
                        if decision not in ("reply byte budget", "clipboard transfer"):
                            msg = "invalid clipboard limit"
                            raise IncompleteRecording(msg)
                        t._requests.remove(request)
                        t._diag("limit", decision)
                    elif decision is None:
                        request.decline()
                    else:
                        request.reply(decision, mime=format_name)
                case _:
                    msg = "unknown or malformed recording action"
                    raise IncompleteRecording(msg)

        actions = enumerate(self._actions[:upto], 1)
        for i, (op, value) in actions:
            try:
                apply(op, value, cut if i == upto else None)
            except ProtocolError as error:
                # A strict diagnostic interrupts dispatch. Resume only at the
                # same diagnostic and consumed wire boundary as the recorder.
                failure = error.family, error.detail, error.offset, t._parser.offset
                if next(actions, None) != (i + 1, ("protocol_error", failure)):
                    raise
        del t._recorded_clipboard_targets
        if isinstance(t._config.limits, config._ReplayLimits):
            _install_limits(t, t._config.limits.bounded)
        t._on_event = None
        return t


__all__ = ["Checkpoint", "Recording", "clone"]
