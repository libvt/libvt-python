"""Packed physical columns for terminal-owned rows and frozen history."""

from __future__ import annotations

import dataclasses
import functools
import struct
import typing as t
import zlib
from collections import abc

from .frame import BLANK, Cell, Row, Run
from .style import Hyperlink, Style

# The zero word represents an unwritten default space. Origins are signed so
# alternate-buffer glyphs keep the same identities through a reflow.
_COLUMN = struct.Struct("<IIq")
_CHAR = (1 << 21) - 1
_EMPTY = 0x110000
_ROLES = ("normal", "wide", "continuation", "spacer")
_WIDTHS = (1, 2, 0, 0)
_ROLE_IDS = {role: i for i, role in enumerate(_ROLES)}
_WRITTEN = 1 << 23
_PROTECTED = 1 << 24
_EXTRA = 1 << 25
_ASCII_FLAGS = bytes(range(0, 256, 32))
_UNMASK = bytes(i ^ 32 for i in range(256))
# Byte 2 of an ASCII cell may carry the written flag.
_FLAT_WORDS = b"\x00\x80"
# Byte 3 of a word that is not an extra: only "protected" may be set.
_FLAT_FLAGS = b"\x00\x01"


def _cell(
    data: bytes | bytearray,
    index: int,
    styles: abc.Sequence[Style],
    extras: dict[int, Cell],
) -> Cell:
    word, pen, origin = _COLUMN.unpack_from(data, index * _COLUMN.size)
    if word & _EXTRA:
        return extras[index]
    if not (word or pen or origin):
        return BLANK
    role = (word >> 21) & 3
    code = word & _CHAR
    return Cell(
        "" if code == _EMPTY else chr(code ^ 32),
        _WIDTHS[role],
        _ROLES[role],
        styles[pen],
        None,
        bool(word & _WRITTEN),
        bool(word & _PROTECTED),
        _origin=origin,
    )


class PackedCells:
    """Immutable column bytes with a row-local palette and exceptional cells."""

    __slots__ = (
        "compressed",
        "data",
        "extras",
        "length",
        "needs_width_check",
        "styles",
    )

    def __init__(
        self,
        data: bytes,
        length: int,
        styles: tuple[Style, ...],
        extras: dict[int, Cell],
        *,
        compressed: bool = False,
        needs_width_check: bool = True,
    ) -> None:
        self.data = data
        self.length = length
        self.styles = styles
        self.extras = extras
        self.compressed = compressed
        self.needs_width_check = needs_width_check

    def raw(self) -> bytes:
        return zlib.decompress(self.data) if self.compressed else self.data

    def archive(self) -> PackedCells:
        if self.compressed:
            return self
        encoded = zlib.compress(self.data, level=1)
        if len(encoded) >= len(self.data):
            return self
        return PackedCells(
            encoded,
            self.length,
            self.styles,
            self.extras,
            compressed=True,
            needs_width_check=self.needs_width_check,
        )

    def cells(self) -> abc.Iterator[Cell]:
        data = self.raw()
        for index in range(self.length):
            yield _cell(data, index, self.styles, self.extras)

    def metrics(self) -> tuple[int, int, int]:
        used = written = 0
        charge = 16 + 16 * self.length
        previous_link = None
        for i, (word, pen, _) in enumerate(_COLUMN.iter_unpack(self.raw()), 1):
            if word & _EXTRA:
                exceptional = self.extras[i - 1]
                visible = exceptional != BLANK
                marked = exceptional.written
                charge += len(exceptional.text.encode())
                link = exceptional.hyperlink
                if link is not None and link is not previous_link:
                    charge += len(link.uri.encode()) + len((link.id or "").encode())
                previous_link = link
            else:
                visible = bool(word or pen)
                marked = bool(word & _WRITTEN)
                code = word & _CHAR
                if code != _EMPTY:
                    scalar = code ^ 32
                    charge += 1 + (scalar >= 128) + (scalar >= 2048) + (scalar >= 65536)
                previous_link = None
            if visible:
                used = i
            if marked:
                written = i
        return used, written, charge

    def text(self, stop: int, *, display: bool) -> str:
        data = self.raw()
        end = stop * _COLUMN.size
        low = data[0:end:16]
        if (
            low.isascii()
            and data[1:end:16].count(0) == stop
            and not data[2:end:16].translate(None, _FLAT_WORDS)
            and not data[3:end:16].translate(None, _FLAT_FLAGS)
        ):
            return low.translate(_UNMASK).decode("ascii")
        text = []
        wide = False
        for i, (word, _, _) in enumerate(_COLUMN.iter_unpack(memoryview(data)[:end])):
            if word & _EXTRA:
                cell = self.extras[i]
                if display and cell.role == "spacer" and not wide:
                    text.append(" ")
                else:
                    text.append(cell.text)
                wide = cell.width == 2
            else:
                role = (word >> 21) & 3
                if display and role == 3 and not wide:
                    text.append(" ")
                elif (code := word & _CHAR) != _EMPTY:
                    text.append(chr(code ^ 32))
                wide = role == 1
        return "".join(text)

    def glyphs(self, stop: int) -> t.Iterator[tuple[int, int, str]]:
        """Read the column, width and text without materializing a row of cells."""
        for i, (word, _, _) in enumerate(
            _COLUMN.iter_unpack(memoryview(self.raw())[: stop * _COLUMN.size])
        ):
            if word & _EXTRA:
                cell = self.extras[i]
                if cell.width:
                    yield i, cell.width, cell.text
                continue
            role = (word >> 21) & 3
            if role <= 1:
                code = word & _CHAR
                yield i, _WIDTHS[role], "" if code == _EMPTY else chr(code ^ 32)

    def runs(self, used: int) -> tuple[Run, ...]:
        """Return the style and hyperlink runs of the first ``used`` columns.

        The runs are those of ``Row.runs`` and no Cell is made: a column's style is
        its palette entry, and only a cluster or a linked cell is read from the side
        table, where it already exists.
        """
        out: list[Run] = []
        styles = self.styles
        extras = self.extras
        start = 0
        text: list[str] = []
        style, link = BLANK.style, BLANK.hyperlink
        for i, (word, pen, _) in enumerate(
            _COLUMN.iter_unpack(memoryview(self.raw())[: used * _COLUMN.size])
        ):
            if word & _EXTRA:
                cell = extras[i]
                column_style, column_link, column_text = (
                    cell.style,
                    cell.hyperlink,
                    cell.text,
                )
            else:
                column_style, column_link = styles[pen], None
                code = word & _CHAR
                column_text = "" if code == _EMPTY else chr(code ^ 32)
            if i and (column_style, column_link) != (style, link):
                out.append(Run(start, i, "".join(text), style, link))
                start = i
                text = []
            if not text:
                style, link = column_style, column_link
            text.append(column_text)
        if text:
            out.append(Run(start, used, "".join(text), style, link))
        return tuple(out)


class ColumnWriter:
    """Mutable row bytes. A freeze leaves the next write independently owned."""

    def __init__(self, source: PackedCells) -> None:
        self.data = bytearray(source.raw())
        self.styles = list(source.styles)
        self.style_ids = {style: i for i, style in enumerate(self.styles)}
        self.extras = source.extras.copy()
        self.needs_width_check = source.needs_width_check
        self._palette_limit = source.length + 1

    def _compact_styles(self) -> None:
        # Keep pen zero for the default blank, even in a completely painted row.
        styles = [self.styles[0]]
        remap = {0: 0}
        for index, (word, pen, origin) in enumerate(_COLUMN.iter_unpack(self.data)):
            active = remap.get(pen)
            if active is None:
                active = remap[pen] = len(styles)
                styles.append(self.styles[pen])
            if active != pen:
                _COLUMN.pack_into(self.data, index * _COLUMN.size, word, active, origin)
        self.styles = styles
        self.style_ids = {style: index for index, style in enumerate(styles)}

    def _pen(self, style: Style) -> int:
        pen = self.style_ids.get(style)
        if pen is None:
            # Leave room for new pens between scans, including during a held repaint.
            if len(self.styles) >= 2 * self._palette_limit:
                self._compact_styles()
            pen = self.style_ids[style] = len(self.styles)
            self.styles.append(style)
        return pen

    def set(self, index: int, cell: Cell) -> None:
        role = _ROLE_IDS.get(cell.role)
        if role != 0 or cell.width != 1:
            self.needs_width_check = True
        if (
            role is None
            or cell.width != _WIDTHS[role]
            or cell.hyperlink is not None
            or len(cell.text) > 1
            or not -(1 << 63) <= cell._origin < (1 << 63)
        ):
            self.extras[index] = cell
            _COLUMN.pack_into(self.data, index * _COLUMN.size, _EXTRA, 0, 0)
            return
        self.extras.pop(index, None)
        word = (ord(cell.text) ^ 32 if cell.text else _EMPTY) | (role << 21)
        if cell.written:
            word |= _WRITTEN
        if cell.protected:
            word |= _PROTECTED
        _COLUMN.pack_into(
            self.data, index * _COLUMN.size, word, self._pen(cell.style), cell._origin
        )

    def ascii(
        self,
        start: int,
        text: str,
        style: Style,
        link: Hyperlink | None,
        protected: bool,
        first_origin: int,
        direction: int,
    ) -> None:
        pen = self._pen(style)
        flags = _WRITTEN | (_PROTECTED if protected else 0)
        origin = first_origin
        for index, char in enumerate(text, start):
            if link is None and -(1 << 63) <= origin < (1 << 63):
                self.extras.pop(index, None)
                _COLUMN.pack_into(
                    self.data,
                    index * _COLUMN.size,
                    (ord(char) ^ 32) | flags,
                    pen,
                    origin,
                )
            else:
                self.set(
                    index,
                    Cell(
                        char, 1, "normal", style, link, True, protected, _origin=origin
                    ),
                )
            origin += direction

    def freeze(self) -> PackedCells:
        if len(self.styles) > self._palette_limit:
            self._compact_styles()
        return PackedCells(
            bytes(self.data),
            len(self.data) // _COLUMN.size,
            tuple(self.styles),
            self.extras.copy(),
            needs_width_check=self.needs_width_check,
        )


class _FrozenExtras(dict[int, Cell]):
    """The side cells of a shared row: empty, and refusing every write."""

    __slots__ = ()

    def _refuse(self, *_args: object, **_kwargs: object) -> t.NoReturn:
        msg = "the extras of a shared blank row are read-only"
        raise TypeError(msg)

    __setitem__ = __delitem__ = setdefault = pop = popitem = update = clear = _refuse

    def __reduce__(self) -> tuple[type[dict[int, Cell]], tuple[()]]:
        return dict, ()


@functools.lru_cache(maxsize=64)
def blank_columns(count: int) -> PackedCells:
    """Return the columns of an untouched blank row, one immutable set per width.

    Every blank row of a width shares these bytes, palette and (empty) extras, so a
    terminal allocates no column data for rows nothing has written, and the native
    attach recognizes them by identity instead of reading them.
    """
    return PackedCells(
        bytes(count * _COLUMN.size),
        count,
        (BLANK.style,),
        _FrozenExtras(),
        needs_width_check=False,
    )


@functools.lru_cache(maxsize=64)
def blank_metrics(count: int) -> tuple[int, int, int]:
    """Return (used, written, charge) for a blank row, without scanning one.

    A blank row has no text, 16 bytes of header and 17 bytes a column.
    PackedCells.metrics returns the same triple (the tests compare them), but a scan
    per width would put a scan on the path of every new terminal.
    """
    return 0, 0, 16 + (_COLUMN.size + 1) * count


def pack(cells: tuple[Cell, ...]) -> PackedCells:
    writer = ColumnWriter(blank_columns(len(cells)))
    for index, cell in enumerate(cells):
        if cell is not BLANK:
            writer.set(index, cell)
    return writer.freeze()


class _RowHandle(t.Protocol):
    """The read-only operations an engine supplies for a sealed row."""

    @property
    def cols(self) -> int: ...
    @property
    def archived(self) -> bool: ...
    def materialize(
        self,
    ) -> tuple[bytes, tuple[Style, ...], dict[int, Cell] | None, bool]: ...
    def metrics(self) -> tuple[int, int, int]: ...
    def text(self, stop: int, display: bool, /) -> str: ...
    def runs(self) -> tuple[Run, ...]: ...
    def same(self, other: _RowHandle, /) -> bool: ...


class PackedRow(Row):
    """A published row that builds public cells on demand.

    A native handle can answer text, run and size queries directly. Other
    reads unpack the native row into bytes and a style palette once.
    """

    __slots__ = ("__weakref__", "_metrics", "_native", "_packed")
    _packed: PackedCells | None
    _native: _RowHandle | None
    _metrics: tuple[int, int, int] | None

    def __init__(
        self,
        cells: tuple[Cell, ...],
        wrapped: bool = False,
        identity: int = 0,
        *,
        _crop_origin: tuple[Row, int] | None = None,
        _reflow_glyph: str = "",
    ) -> None:
        self._initialize(pack(cells), wrapped, identity, _crop_origin, _reflow_glyph)

    def _initialize(
        self,
        columns: PackedCells | None,
        wrapped: bool,
        identity: int,
        crop_origin: tuple[Row, int] | None,
        reflow_glyph: str,
        native: _RowHandle | None = None,
    ) -> None:
        object.__setattr__(self, "_packed", columns)
        object.__setattr__(self, "_native", native)
        object.__setattr__(self, "_metrics", None)
        object.__setattr__(self, "wrapped", wrapped)
        object.__setattr__(self, "identity", identity)
        object.__setattr__(self, "_byte_charge", -1)
        object.__setattr__(self, "_crop_origin", crop_origin)
        object.__setattr__(self, "_reflow_glyph", reflow_glyph)

    @classmethod
    def _from_native(
        cls, native: _RowHandle, wrapped: bool, identity: int
    ) -> PackedRow:
        """Wrap an immutable engine row without unpacking its cells."""
        row = cls.__new__(cls)
        row._initialize(None, wrapped, identity, None, "", native)
        return row

    @classmethod
    def from_columns(
        cls,
        columns: PackedCells,
        wrapped: bool,
        identity: int,
        *,
        reflow_glyph: str = "",
        metrics: tuple[int, int, int] | None = None,
    ) -> PackedRow:
        row = cls.__new__(cls)
        row._initialize(columns, wrapped, identity, None, reflow_glyph)
        if metrics is not None:
            object.__setattr__(row, "_metrics", metrics)
        return row

    @property
    def _columns(self) -> PackedCells:
        columns = self._packed
        if columns is None:
            # Read the engine row once: archived() releases it after it fills the slot.
            native = self._native
            if native is None:
                # A concurrent archive filled the columns before releasing the handle.
                columns = self._packed
                assert columns is not None
                return columns
            # Racing readers build equal columns; one wins the slot.
            data, styles, extras, check = native.materialize()
            columns = PackedCells(
                data,
                native.cols,
                styles,
                {} if extras is None else extras,
                needs_width_check=check,
            )
            if native.archived:
                columns = columns.archive()
            object.__setattr__(self, "_packed", columns)
        return columns

    @property
    def cells(self) -> tuple[Cell, ...]:
        return tuple(self._columns.cells())

    def __iter__(self) -> t.Iterator[Cell]:
        return self._columns.cells()

    def __len__(self) -> int:
        native = self._native
        if native is not None:
            return native.cols
        return self._columns.length

    def _measure(self) -> tuple[int, int, int]:
        metrics = self._metrics
        if metrics is None:
            native = self._native
            metrics = (
                native.metrics() if native is not None else self._columns.metrics()
            )
            if self._reflow_glyph:
                used, written, charge = metrics
                metrics = used, written, charge + 16 + len(self._reflow_glyph.encode())
            object.__setattr__(self, "_metrics", metrics)
        return metrics

    @property
    def used(self) -> int:
        return self._measure()[0]

    @property
    def text_used(self) -> int:
        return self._measure()[1]

    @property
    def _retained_bytes(self) -> int:
        if self._metrics is not None:
            return self._metrics[2]
        if self._byte_charge >= 0:
            return self._byte_charge
        if self._native is not None:
            return self._measure()[2]
        columns = self._columns
        if not (columns.compressed or columns.extras or self._reflow_glyph):
            data, stride = columns.data, _COLUMN.size
            # Bits 7 through 20 are zero for a one-byte character.
            if (
                data[::stride].isascii()
                and data[1::stride].count(0) == len(self)
                and not data[2::stride].translate(None, _ASCII_FLAGS)
            ):
                charge = 16 + (stride + 1) * len(self)
                object.__setattr__(self, "_byte_charge", charge)
                return charge
        return self._measure()[2]

    @property
    def runs(self) -> tuple[Run, ...]:
        native = self._native
        if native is None:
            return self._columns.runs(self.used)
        # Cached on the native row, outside the byte charge as in pure Python.
        return native.runs()

    @property
    def text(self) -> str:
        native = self._native
        if native is not None and self._packed is None:
            return native.text(self.text_used, False)
        return self._columns.text(self.text_used, display=False)

    @property
    def display_text(self) -> str:
        native = self._native
        if native is not None and self._packed is None:
            return native.text(len(self), True)
        return self._columns.text(len(self), display=True)

    def _head_text(self, columns: int) -> str:
        columns = min(columns, len(self))
        native = self._native
        if native is not None and self._packed is None:
            return native.text(columns, False)
        if self._columns.needs_width_check:
            return super()._head_text(columns)
        return self._columns.text(columns, display=False)

    def _glyphs(self, stop: int) -> t.Iterator[tuple[int, int, str]]:
        return self._columns.glyphs(stop)

    def _text_bounds(self, line: str) -> dict[int, int] | None:
        # An untouched native row can answer an ASCII search without materializing.
        columns = self._packed
        direct = (
            line.isascii()
            if columns is None
            else not columns.needs_width_check and not columns.extras
        )
        if direct and len(line) == self.text_used:
            return None
        return super()._text_bounds(line)

    def _origin_reader(self) -> abc.Callable[[int], int]:
        # Keep one decoded archive row while a search visits its matches.
        columns = self._columns
        data = columns.raw()

        def origin_at(index: int) -> int:
            word, _, origin = _COLUMN.unpack_from(data, index * _COLUMN.size)
            return columns.extras[index]._origin if word & _EXTRA else origin

        return origin_at

    @t.overload
    def __getitem__(self, index: int) -> Cell: ...
    @t.overload
    def __getitem__(self, index: slice) -> Row: ...
    def __getitem__(self, index: int | slice) -> Cell | Row:
        if isinstance(index, slice):
            return super().__getitem__(index)
        if not -len(self) <= index < len(self):
            msg = f"col index {index} out of range for size {len(self)}"
            raise IndexError(msg)
        if index < 0:
            index += len(self)
        c = self._columns
        return _cell(c.raw(), index, c.styles, c.extras)

    def __copy__(self) -> PackedRow:
        return self

    def __deepcopy__(self, memo: dict[int, object]) -> PackedRow:
        return self

    def __reduce__(
        self,
    ) -> tuple[
        abc.Callable[..., PackedRow],
        tuple[tuple[Cell, ...], bool, int, tuple[Row, int] | None, str],
    ]:
        """Rebuild from immutable values without persisting the private layout."""
        return (
            _row_from_state,
            (
                self.cells,
                self.wrapped,
                self.identity,
                self._crop_origin,
                self._reflow_glyph,
            ),
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Row):
            return NotImplemented
        if self is other:
            return True
        if isinstance(other, PackedRow):
            mine, theirs = self._native, other._native
            if mine is not None and theirs is not None:
                if mine.same(theirs):
                    return self.wrapped == other.wrapped
            elif (
                mine is None
                and theirs is None
                and self._columns is other._columns
                and self.wrapped == other.wrapped
            ):
                return True
        return (
            self.wrapped == other.wrapped
            and len(self) == len(other)
            and all(a == b for a, b in zip(self, other, strict=True))
        )

    def __hash__(self) -> int:
        return hash((self.cells, self.wrapped))

    def archived(self) -> PackedRow:
        columns = self._columns.archive()
        if columns is self._columns:
            if self._native is not None:
                # Python keeps an incompressible row as itself, so a frame and history
                # share it. Let go of the engine row: history must not pin its memory.
                self._measure()
                object.__setattr__(self, "_native", None)
            return self
        charge = self._retained_bytes
        result = self.from_columns(
            columns, self.wrapped, self.identity, reflow_glyph=self._reflow_glyph
        )
        object.__setattr__(result, "_metrics", self._metrics)
        object.__setattr__(result, "_byte_charge", charge)
        return result


def _row_from_state(
    cells: tuple[Cell, ...],
    wrapped: bool,
    identity: int,
    crop_origin: tuple[Row, int] | None,
    reflow_glyph: str,
) -> PackedRow:
    """Rebuild a pickled packed row from its public cells."""
    return PackedRow(
        cells,
        wrapped,
        identity,
        _crop_origin=crop_origin,
        _reflow_glyph=reflow_glyph,
    )


def blank_row(cols: int, identity: int, *, wrapped: bool = False) -> PackedRow:
    """Give a row its own identity while sharing untouched columns and metrics."""
    return PackedRow.from_columns(
        blank_columns(cols), wrapped, identity, metrics=blank_metrics(cols)
    )


def as_packed(row: Row) -> PackedRow:
    if isinstance(row, PackedRow):
        return row
    return PackedRow(
        row.cells,
        row.wrapped,
        row.identity,
        _crop_origin=row._crop_origin,
        _reflow_glyph=row._reflow_glyph,
    )


@dataclasses.dataclass(slots=True)
class _WorkingRow:
    columns: ColumnWriter
    wrapped: bool
    identity: int
    folded: tuple[str, int] | None = None


class Viewport(abc.MutableSequence[Row]):
    """Freeze the working rows independently as the grid changes."""

    def __init__(self, rows: abc.Iterable[Row]) -> None:
        self._rows: list[PackedRow | _WorkingRow] = [as_packed(r) for r in rows]

    def __len__(self) -> int:
        return len(self._rows)

    @t.overload
    def __getitem__(self, index: int) -> PackedRow: ...
    @t.overload
    def __getitem__(self, index: slice) -> list[Row]: ...
    def __getitem__(self, index: int | slice) -> PackedRow | list[Row]:
        if isinstance(index, slice):
            return [self[i] for i in range(*index.indices(len(self)))]
        row = self._rows[index]
        if isinstance(row, _WorkingRow):
            glyph = ""
            if row.folded is not None:
                saved, origin = row.folded
                cell = self.column(index, 0)
                if cell._origin == origin and cell.text == " " and cell.written:
                    glyph = saved
            row = PackedRow.from_columns(
                row.columns.freeze(), row.wrapped, row.identity, reflow_glyph=glyph
            )
            self._rows[index] = row
        return row

    @t.overload
    def __setitem__(self, index: int, value: Row) -> None: ...
    @t.overload
    def __setitem__(self, index: slice, value: abc.Iterable[Row]) -> None: ...
    def __setitem__(self, index: int | slice, value: Row | abc.Iterable[Row]) -> None:
        if isinstance(index, int) and isinstance(value, Row):
            self._rows[index] = as_packed(value)
        elif isinstance(index, slice) and not isinstance(value, Row):
            self._rows[index] = [as_packed(r) for r in value]
        else:
            msg = "a viewport index takes one row and a slice takes multiple rows"
            raise TypeError(msg)

    def __delitem__(self, index: int | slice) -> None:
        del self._rows[index]

    def insert(self, index: int, value: Row) -> None:
        self._rows.insert(index, as_packed(value))

    def __deepcopy__(self, memo: dict[int, object]) -> Viewport:
        return Viewport(self)

    def column(self, row: int, col: int) -> Cell:
        """Read one physical column without freezing a working row."""
        entry = self._rows[row]
        if isinstance(entry, PackedRow):
            return entry[col]
        c = entry.columns
        return _cell(c.data, col, c.styles, c.extras)

    def _writable(self, index: int) -> _WorkingRow:
        row = self._rows[index]
        if isinstance(row, PackedRow):
            folded = (row._reflow_glyph, row[0]._origin) if row._reflow_glyph else None
            row = _WorkingRow(
                ColumnWriter(row._columns), row.wrapped, row.identity, folded
            )
            self._rows[index] = row
        return row

    def set_column(self, row: int, col: int, cell: Cell) -> None:
        self._writable(row).columns.set(col, cell)

    def set_wrapped(self, index: int, wrapped: bool) -> None:
        if self._rows[index].wrapped != wrapped:
            self._writable(index).wrapped = wrapped

    def write_ascii(
        self,
        index: int,
        start: int,
        text: str,
        style: Style,
        link: Hyperlink | None,
        protected: bool,
        first_origin: int,
        direction: int,
    ) -> bool:
        """Write a contiguous single-width range without materializing public cells."""
        row = self._rows[index]
        columns = row.columns if isinstance(row, _WorkingRow) else row._columns
        if columns.needs_width_check:
            data = columns.raw() if isinstance(columns, PackedCells) else columns.data
            for column in range(start, start + len(text)):
                word = _COLUMN.unpack_from(data, column * _COLUMN.size)[0]
                if (word & _EXTRA and columns.extras[column].width != 1) or (
                    word >> 21
                ) & 3:
                    return False
        self._writable(index).columns.ascii(
            start, text, style, link, protected, first_origin, direction
        )
        return True
