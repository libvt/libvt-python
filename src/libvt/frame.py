"""Frozen display cells, row slices, search positions and repaint damage."""

from __future__ import annotations

import bisect
import dataclasses
import enum
import itertools
import typing as t
from collections import abc
from dataclasses import dataclass, field

from . import _short_repr
from .config import Theme, UnicodeBehavior
from .modes import ModeSet
from .status import ProgramStatus
from .style import Appearance, Hyperlink, Style

if t.TYPE_CHECKING:
    from .graphics import Placement
    from .host import ReportedDirectory
    from .input import InputState


class Position(t.NamedTuple):
    """Zero-based row and display column."""

    row: int
    col: int


class Size(t.NamedTuple):
    """Viewport extent in rows and display columns."""

    rows: int
    cols: int


class CellPixels(t.NamedTuple):
    """Measured pixel width and height of one display cell."""

    width: int
    height: int


class PixelPosition(t.NamedTuple):
    """Pixel offset from the top-left corner of the cell grid."""

    x: int
    y: int


class Rect(t.NamedTuple):
    """A display rectangle with a cell origin and row and column extents."""

    row: int
    col: int
    rows: int
    cols: int


class Span(t.NamedTuple):
    """A half-open interval of display columns on one row."""

    row: int
    start: int
    stop: int


type CellRole = t.Literal["normal", "wide", "continuation", "spacer"]
type CursorShape = t.Literal["block", "underline", "bar"]
type BufferKind = t.Literal["primary", "alternate", "composite"]


def _occurrences(source: str, needle: str, start: int, stop: int) -> t.Iterator[int]:
    while (offset := source.find(needle, start, stop)) >= 0:
        yield offset
        start = offset + 1


class _SourceScope:
    """In-memory identity shared by one live source and its retained values."""

    __slots__ = ()

    def __deepcopy__(self, memo: dict[int, object]) -> t.Self:
        return self


@dataclass(frozen=True, slots=True)
class Revision:
    """An opaque comparison token scoped to a source, epoch and view."""

    source: int
    epoch: int
    serial: int
    view: int = 0
    _scope: _SourceScope | None = field(default=None, repr=False, kw_only=True)

    def _same_source(self, other: Revision) -> bool:
        return self._scope is other._scope and self.source == other.source


@dataclass(frozen=True, slots=True)
class Cell:
    """One captured display column, with its grapheme, width, style and link."""

    __repr__ = _short_repr.cell_repr
    text: str = " "
    width: int = 1
    role: CellRole = "normal"
    style: Style = field(default_factory=Style)
    hyperlink: Hyperlink | None = None
    written: bool = False
    protected: bool = False
    _origin: int = field(default=0, compare=False, repr=False, kw_only=True)


BLANK = Cell()


def _spacer_pair(cells: abc.Sequence[Cell], col: int) -> bool:
    """Return whether a wrap spacer also completes a wide glyph."""
    return col > 0 and cells[col].role == "spacer" and cells[col - 1].width == 2


def _display_glyph(cells: tuple[Cell, ...], col: int) -> str:
    """Pad a free wrap column without widening the glyph that already covers it."""
    cell = cells[col]
    if cell.role == "spacer" and not _spacer_pair(cells, col):
        return " "
    return cell.text


def _continuation(lead: Cell) -> Cell:
    """Return the second column of a wide glyph with its original attributes."""
    return dataclasses.replace(lead, text="", width=0, role="continuation")


def _unwrapped(cells: tuple[Cell, ...]) -> tuple[Cell, ...]:
    """Remove a wrap marker while keeping the full width of a retained glyph."""
    if not cells or cells[-1].role != "spacer":
        return cells
    if _spacer_pair(cells, len(cells) - 1):
        tail = _continuation(cells[-2])
    else:
        tail = Cell(style=Style(bg=cells[-1].style.bg))
    return (*cells[:-1], tail)


@dataclass(frozen=True, slots=True)
class Run:
    """A contiguous interval of cells with the same style and hyperlink."""

    start: int
    stop: int
    text: str
    style: Style
    hyperlink: Hyperlink | None


@dataclass(frozen=True, slots=True)
class Row:
    """An immutable sequence of display columns and its soft-wrap boundary."""

    __repr__ = _short_repr.row_repr
    cells: tuple[Cell, ...]
    wrapped: bool = False
    identity: int = field(default=0, compare=False)
    _byte_charge: int = field(default=-1, init=False, compare=False, repr=False)
    _crop_origin: tuple[Row, int] | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )
    # A one-column viewport draws a space until a wide glyph fits again.
    _reflow_glyph: str = field(default="", kw_only=True, repr=False, compare=False)

    @property
    def columns(self) -> range:
        """Display columns this row covers in its original captured viewport."""
        start = self._crop_origin[1] if self._crop_origin is not None else 0
        return range(start, start + len(self))

    @property
    def full_row(self) -> Row:
        """Return the complete immutable row from which this selection was cropped."""
        return self._crop_origin[0] if self._crop_origin is not None else self

    @property
    def _retained_bytes(self) -> int:
        """Charge cell storage, glyphs and hyperlink runs once per immutable row."""
        if self._byte_charge < 0:
            size = 16 + 16 * len(self.cells)
            previous = None
            for cell in self.cells:
                size += len(cell.text.encode())
                link = cell.hyperlink
                if link is not None and link is not previous:
                    size += len(link.uri.encode()) + len((link.id or "").encode())
                previous = link
            if self._reflow_glyph:
                size += 16 + len(self._reflow_glyph.encode())
            object.__setattr__(self, "_byte_charge", size)
        return self._byte_charge

    def __iter__(self) -> t.Iterator[Cell]:
        """Visit every display column, including wide continuations."""
        return iter(self.cells)

    def __len__(self) -> int:
        """Count display columns."""
        return len(self.cells)

    @t.overload
    def __getitem__(self, index: int) -> Cell: ...
    @t.overload
    def __getitem__(self, index: slice) -> Row: ...
    def __getitem__(self, index: int | slice) -> Cell | Row:
        """Read a cell or crop to a half-open display-column interval."""
        if isinstance(index, int):
            if not -len(self.cells) <= index < len(self.cells):
                msg = f"col index {index} out of range for size {len(self.cells)}"
                raise IndexError(msg)
            return self.cells[index]
        start, stop, step = index.indices(len(self.cells))
        if step != 1:
            msg = "column slices require unit stride (step=1)"
            raise ValueError(msg)
        if start == 0 and stop == len(self.cells):
            return self
        cells = list(_unwrapped(self.cells[start:stop]))
        if cells and cells[0].role == "continuation":
            cells[0] = Cell(
                style=cells[0].style,
                hyperlink=cells[0].hyperlink,
                protected=cells[0].protected,
            )
        if cells and cells[-1].width == 2:
            cells[-1] = Cell(
                style=cells[-1].style,
                hyperlink=cells[-1].hyperlink,
                protected=cells[-1].protected,
            )
        return Row(
            tuple(cells),
            False,
            self.identity,
            _crop_origin=(self.full_row, self.columns.start + start),
        )

    def _unwrapped_cells(self) -> tuple[Cell, ...]:
        """Keep a wide glyph intact when a wrap ceases to link two rows."""
        return _unwrapped(self.cells)

    def _at_width(self, cols: int) -> Row:
        if len(self) == cols:
            return self
        if len(self) > cols:
            cropped = self[:cols]
            return Row(cropped.cells, self.wrapped and self.used <= cols, self.identity)
        cells = self._unwrapped_cells()
        wrapped = self.wrapped and (not self.cells or self.cells[-1].role != "spacer")
        return Row(cells + (BLANK,) * (cols - len(cells)), wrapped, self.identity)

    @property
    def used(self) -> int:
        """Number of columns through the last written or styled cell."""
        return next(
            (n for n in range(len(self.cells), 0, -1) if self.cells[n - 1] != BLANK), 0
        )

    @property
    def text_used(self) -> int:
        """Number of columns through the last explicitly written cell."""
        return next(
            (n for n in range(len(self.cells), 0, -1) if self.cells[n - 1].written), 0
        )

    @property
    def text(self) -> str:
        """Return written text, preserving explicit trailing spaces."""
        return "".join(c.text for c in self.cells[: self.text_used])

    @property
    def display_text(self) -> str:
        """Return the entire padded row in display order."""
        cells = self.cells
        return "".join(_display_glyph(cells, col) for col in range(len(cells)))

    @property
    def runs(self) -> tuple[Run, ...]:
        """Return half-open style and hyperlink runs through the used columns."""
        out = []
        start = 0
        used = self.used
        if not used:
            return ()
        cells = self.cells
        while start < used:
            first = cells[start]
            stop = start + 1
            while stop < used and (
                cells[stop].style,
                cells[stop].hyperlink,
            ) == (first.style, first.hyperlink):
                stop += 1
            out.append(
                Run(
                    start,
                    stop,
                    "".join(c.text for c in cells[start:stop]),
                    first.style,
                    first.hyperlink,
                )
            )
            start = stop
        return tuple(out)

    def _head_text(self, columns: int) -> str:
        """Return the text of the first ``columns`` columns, unwritten ones included."""
        return "".join(text for _, _, text in self._glyphs(columns))

    def _glyphs(self, stop: int) -> t.Iterator[tuple[int, int, str]]:
        """Yield the column, width and text of each glyph, including blank gaps."""
        for col, cell in enumerate(self.cells[:stop]):
            if cell.width:
                yield col, cell.width, cell.text

    def _text_bounds(self, line: str) -> dict[int, int] | None:
        """Map complete glyph boundaries to columns, or return None for a direct map."""
        bounds = {0: 0}
        offset = 0
        for col, width, glyph in self._glyphs(self.text_used):
            offset += len(glyph)
            bounds[offset] = col + width
        return bounds

    def _origin_reader(self) -> abc.Callable[[int], int]:
        """Read the glyph origin of a matched column in this row."""
        return lambda column: self.cells[column]._origin


@dataclass(frozen=True, slots=True)
class Cursor:
    """The cursor's local cell position, presentation and pending wrap."""

    position: Position
    visible: bool = True
    shape: CursorShape = "block"
    blinking: bool = True
    pending_wrap: bool = False

    @property
    def row(self) -> int:
        """The cursor's zero-based display row."""
        return self.position.row

    @property
    def col(self) -> int:
        """The cursor's zero-based display column."""
        return self.position.col


@dataclass(frozen=True, slots=True)
class Fidelity:
    """Which cell, wrap and generation guarantees a capture can establish."""

    exact_cells: bool = True
    exact_wraps: bool = True
    single_generation: bool = True
    unavailable: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class Match:
    """A literal search result with physical spans and its source revision."""

    text: str
    spans: tuple[Span, ...]
    revision: Revision
    _origin: int = field(default=0, compare=False, repr=False, kw_only=True)
    _anchor: tuple[int, int] | None = field(
        default=None, compare=False, repr=False, kw_only=True
    )


@dataclass(frozen=True, slots=True)
class CommandOutput:
    """Text bounded by shell integration marks and its completeness."""

    text: str
    complete: bool


@dataclass(frozen=True, slots=True)
class Command:
    """Reported shell command text, exit status and captured output."""

    text: str | None = None
    exit_code: int | None = None
    output: CommandOutput = CommandOutput("", False)


@dataclass(frozen=True, slots=True)
class Shell:
    """Current, last-finished and retained shell command records."""

    current: Command | None = None
    last_finished: Command | None = None
    commands: tuple[Command, ...] = ()


class PromptKind(enum.StrEnum):
    """Four shell boundaries reported by OSC 133 and OSC 633."""

    PROMPT_START = "A"
    COMMAND_START = "B"
    COMMAND_EXECUTED = "C"
    COMMAND_FINISHED = "D"


@dataclass(frozen=True, slots=True)
class PromptZone:
    """A primary-screen shell boundary in retained absolute coordinates."""

    kind: PromptKind
    abs_row: int
    col: int
    exit_code: int | None = None


@dataclass(frozen=True, slots=True)
class StatusMap(abc.Mapping[str, ProgramStatus]):
    """Immutable OSC 7501 records keyed by program identifier."""

    entries: tuple[tuple[str, ProgramStatus], ...] = ()

    @property
    def most_urgent(self) -> ProgramStatus | None:
        """Select the highest-urgency task, preferring the root on a tie."""
        return max(
            (v for _, v in self.entries), key=lambda r: r._priority, default=None
        )

    def __iter__(self) -> abc.Iterator[str]:
        """Iterate retained program identifiers."""
        return (k for k, _ in self.entries)

    def __len__(self) -> int:
        """Count retained program records."""
        return len(self.entries)

    def __getitem__(self, key: str) -> ProgramStatus:
        """Read one retained program record by identifier."""
        for k, v in self.entries:
            if k == key:
                return v
        raise KeyError(key)


class _Backed:
    """Holds the engine snapshot behind a frame whose fields are filled on first use."""

    __slots__ = ("_lazy",)
    _lazy: _Sealed | None


class _Sealed:
    """A sealed engine snapshot and the frame that supplies the fields it lacks."""

    __slots__ = ("lines", "snapshot", "template")

    def __init__(self, snapshot: _Snapshot, template: Frame) -> None:
        self.snapshot = snapshot
        self.template = template
        self.lines: tuple[str, ...] | None = None


class _Snapshot(t.Protocol):
    """What a sealed engine publication offers: counts, text and rows on demand."""

    serial: int
    charge: int
    scrolled: int
    nrows: int
    cursor: tuple[int, int, bool]
    hist_count: int

    def rows(self) -> tuple[Row, ...]: ...
    def lines(self) -> tuple[str, ...]: ...
    def history(self) -> tuple[Row, ...]: ...
    def shared_history_bytes(self, added: int, /) -> int: ...


@dataclass(frozen=True, slots=True)
class Region(_Backed):
    """An immutable rectangular selection in local display coordinates."""

    __repr__ = _short_repr.region_repr
    grid: tuple[Row, ...]
    cols: int
    cursor: Cursor | None = None
    revision: Revision = field(default=Revision(0, 0, 0), compare=False)
    appearance: Appearance = field(default_factory=lambda: Appearance(Theme()))

    _width_model: UnicodeBehavior = field(
        default_factory=UnicodeBehavior, repr=False, compare=False, kw_only=True
    )
    _source_grid: tuple[Row, ...] | None = field(
        default=None, repr=False, compare=False, kw_only=True
    )
    _source_revision: Revision | None = field(
        default=None, repr=False, compare=False, kw_only=True
    )
    _history_start: int = field(default=0, repr=False, compare=False, kw_only=True)
    _source_at: Position = field(
        default=Position(0, 0), repr=False, compare=False, kw_only=True
    )
    _cursor_missing: frozenset[str] = field(
        default=frozenset(), repr=False, kw_only=True
    )

    def _unknown_cursor_fields(self) -> frozenset[str]:
        return self._cursor_missing

    @property
    def rows(self) -> int:
        """Height of the region in physical rows."""
        return len(self.grid)

    @property
    def columns(self) -> range:
        """Display columns covered in the source viewport, including an empty crop."""
        return range(self._source_at.col, self._source_at.col + self.cols)

    def __len__(self) -> int:
        """Return the number of physical rows."""
        return len(self.grid)

    def __iter__(self) -> t.Iterator[Row]:
        """Visit the captured physical rows in display order."""
        return iter(self.grid)

    @property
    def size(self) -> Size:
        """Height and width in display cells."""
        return Size(self.rows, self.cols)

    @property
    def lines(self) -> tuple[str, ...]:
        """Written contents of each physical row."""
        return tuple(row.text for row in self.grid)

    @property
    def display_lines(self) -> tuple[str, ...]:
        """Physical rows padded to the region's full width."""
        return tuple(row.display_text for row in self.grid)

    def _wrap_margin(self, index: int) -> int | None:
        row = self.grid[index]
        if not row.wrapped or self._source_at.col:
            return None
        source = self._source_grid
        margin = len(row if source is None else source[self._source_at.row + index])
        return margin if margin <= self.cols else None

    def _logical_lines(
        self, *, styled: bool = False
    ) -> t.Iterator[tuple[tuple[Row, int], ...]]:
        group: list[tuple[Row, int]] = []
        filled = 0
        end = 0
        for index, row in enumerate(self.grid):
            margin = self._wrap_margin(index)
            used = row.used if styled else row.text_used
            group.append((row, len(row) if margin is None else margin))
            if used:
                filled, end = len(group), used
            if margin is None or index + 1 == self.rows:
                if filled:
                    group[filled - 1] = (group[filled - 1][0], end)
                for i in range(filled, len(group)):
                    group[i] = (group[i][0], 0)
                yield tuple(group)
                group.clear()
                filled = 0

    @property
    def text(self) -> str:
        """Physical text with trailing unwritten rows omitted."""
        return "\n".join(self.lines).rstrip("\n")

    @property
    def unwrapped_text(self) -> str:
        """Read the published logical rows joined across soft wraps."""
        return self.logical_text

    @property
    def logical_text(self) -> str:
        """Join soft wraps at visible margins and preserve interior display gaps."""
        return "\n".join(
            "".join(row._head_text(stop) for row, stop in parts)
            for parts in self._logical_lines()
        ).rstrip("\n")

    @t.overload
    def __getitem__(self, key: int) -> Row: ...
    @t.overload
    def __getitem__(self, key: tuple[int, int]) -> Cell: ...
    @t.overload
    def __getitem__(self, key: tuple[int, slice]) -> Row: ...
    @t.overload
    def __getitem__(self, key: slice | tuple[slice, int | slice]) -> Region: ...
    def __getitem__(
        self,
        key: int
        | slice
        | tuple[int, int]
        | tuple[int, slice]
        | tuple[slice, int | slice],
    ) -> Row | Cell | Region:
        """Read a row, cell, row slice or rectangular region."""
        if isinstance(key, int):
            if not -self.rows <= key < self.rows:
                msg = f"row index {key} out of range for size {self.rows}"
                raise IndexError(msg)
            return self.grid[key]
        r, c = (key, slice(None)) if isinstance(key, slice) else key
        if isinstance(r, int):
            if not -self.rows <= r < self.rows:
                msg = f"row index {r} out of range for size {self.rows}"
                raise IndexError(msg)
            return self.grid[r][c]
        if isinstance(c, int):
            column = self.cols + c if c < 0 else c
            if not 0 <= column < self.cols:
                msg = f"col index {c} out of range for size {self.cols}"
                raise IndexError(msg)
            c = slice(column, column + 1)
        elif not isinstance(c, slice):
            msg = "a region requires an integer column or a slice"
            raise TypeError(msg)
        top, bottom, rs = r.indices(self.rows)
        left, right, cs = c.indices(self.cols)
        if rs != 1 or cs != 1:
            msg = "region slices require unit strides (step=1)"
            raise ValueError(msg)
        cur = self.cursor
        if (
            cur
            and top <= cur.position.row < bottom
            and left <= cur.position.col < right
        ):
            cur = dataclasses.replace(
                cur, position=Position(cur.position.row - top, cur.position.col - left)
            )
        else:
            cur = None
        return Region(
            tuple(row[c] for row in self.grid[top:bottom]),
            max(0, right - left),
            cur,
            self.revision,
            self.appearance,
            _width_model=self._width_model,
            _source_grid=self._source_grid
            if self._source_grid is not None
            else self.grid,
            _source_revision=self._source_revision,
            _history_start=self._history_start,
            _source_at=Position(self._source_at.row + top, self._source_at.col + left),
            _cursor_missing=self._unknown_cursor_fields(),
        )

    def find_cells(self, text: str, /) -> tuple[Span, ...]:
        """Find overlapping single-row literals across complete display cells.

        Parameters
        ----------
        text
            Non-empty single-line substring to match at complete glyph edges.

        Returns
        -------
        tuple[Span, ...]
            Physical row and half-open column spans for every match.

        Raises
        ------
        TypeError
            If ``text`` is not ``str``.
        ValueError
            If ``text`` is empty or contains line breaks.
        """
        if not isinstance(text, str):
            msg = f"text must be str, got {type(text).__name__}"
            raise TypeError(msg)
        if not text or "\n" in text or "\r" in text:
            msg = "physical search text must be nonempty and occupy one row"
            raise ValueError(msg)
        hits: list[Span] = []
        for y, row in enumerate(self.grid):
            line = row.text
            if text not in line:
                continue
            bounds = row._text_bounds(line)
            for start in _occurrences(line, text, 0, len(line)):
                end = start + len(text)
                if bounds is None:
                    hits.append(Span(y, start, end))
                elif start in bounds and end in bounds:
                    hits.append(Span(y, bounds[start], bounds[end]))
        return tuple(hits)

    def find(self, text: str, /, *, across_wraps: bool = True) -> tuple[Match, ...]:
        """Find overlapping literal matches at complete grapheme boundaries.

        Parameters
        ----------
        text
            Non-empty substring to locate in rendered text.
        across_wraps
            Allow matches to span soft-wrapped physical row boundaries.

        Returns
        -------
        tuple[Match, ...]
            Logical matches paired with their physical cell spans.

        Raises
        ------
        TypeError
            If ``text`` is not ``str``.
        ValueError
            If ``text`` is empty.
        """
        if not isinstance(text, str):
            msg = f"text must be str, got {type(text).__name__}"
            raise TypeError(msg)
        if not text:
            msg = "empty search"
            raise ValueError(msg)
        # Keep offsets in the joined text. A hit on an ASCII row already names
        # its columns. Only rows with more complex glyphs need a column map.
        pieces: list[str] = []
        starts: list[int] = []
        lines: list[tuple[str, int]] = []
        sections = [0]
        offset = 0
        for parts in self._logical_lines():
            for index, (row, stop) in enumerate(parts):
                line = row._head_text(stop)
                starts.append(offset)
                lines.append((line, stop))
                pieces.append(line)
                offset += len(line)
                if index + 1 == len(parts):
                    pieces.append("\n")
                    offset += 1
                elif not across_wraps:
                    sections.append(offset)
        joined = "".join(pieces).rstrip("\n")
        if text not in joined:
            return ()
        sections.append(len(joined))
        mapped: dict[int, list[Span]] = {}

        def span_at(point: int) -> Span:
            y = bisect.bisect_right(starts, point) - 1
            pos = point - starts[y]
            line, limit = lines[y]
            if pos == len(line):
                return Span(y, limit, limit)
            if line.isascii() and len(line) == limit:
                return Span(y, pos, pos + 1)
            if y not in mapped:
                spans: list[Span] = []
                for col, width, glyph in self.grid[y]._glyphs(limit):
                    spans.extend([Span(y, col, col + width)] * len(glyph))
                mapped[y] = spans
            return mapped[y][pos]

        def boundary(point: int) -> bool:
            return (
                point == 0
                or point == len(joined)
                or span_at(point - 1) != span_at(point)
            )

        current: Row | None = None
        origin_at: abc.Callable[[int], int] | None = None
        out = []
        for start, stop in itertools.pairwise(sections):
            for n in _occurrences(joined, text, start, stop):
                end = n + len(text)
                if not boundary(n) or not boundary(end):
                    continue
                found: list[Span] = []
                for point in range(n, end):
                    span = span_at(point)
                    if (
                        found
                        and found[-1].row == span.row
                        and found[-1].stop >= span.start
                    ):
                        prev = found[-1]
                        found[-1] = Span(
                            prev.row, prev.start, max(span.stop, prev.stop)
                        )
                    else:
                        found.append(span)
                first = next((s for s in found if s.start < s.stop), found[0])
                row = self.grid[first.row]
                origin = 0
                if first.start < first.stop:
                    if current is not row or origin_at is None:
                        current = row
                        origin_at = row._origin_reader()
                    origin = origin_at(first.start)
                anchor = row.identity, row.columns.start + first.start
                out.append(
                    Match(
                        text,
                        tuple(found),
                        self.revision,
                        _origin=origin,
                        _anchor=anchor,
                    )
                )
        return tuple(out)


_EMPTY_MODES = ModeSet()


@dataclass(frozen=True, slots=True)
class Frame(Region):
    """One immutable publication of a terminal viewport and its metadata."""

    __repr__ = _short_repr.frame_repr
    history: tuple[Row, ...] = ()
    cell_pixels: CellPixels | None = None
    buffer_kind: BufferKind = "primary"
    modes: ModeSet = _EMPTY_MODES
    input_state: InputState | None = None
    title: str = ""
    cwd: ReportedDirectory | None = None
    shell: Shell = Shell()
    statuses: StatusMap = StatusMap()
    graphics: tuple[Placement, ...] = ()
    fidelity: Fidelity = Fidelity()
    _scrolled: int = field(default=0, compare=False, repr=False)
    _last_clear: tuple[int, int] = field(default=(0, 0), compare=False, repr=False)
    _archives: bool = field(default=True, compare=False, repr=False)
    _phantom_column: bool = field(
        default=False, kw_only=True, compare=False, repr=False
    )
    icon_title: str | None = field(default=None, kw_only=True)
    prompt_zones: tuple[PromptZone, ...] = field(default=(), kw_only=True)
    window_name: str | None = field(default=None, kw_only=True)
    _byte_charge: int = field(default=-1, init=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        """Normalize mode sets constructed directly by callers or fixtures."""
        if type(self.modes) is not ModeSet:
            object.__setattr__(self, "modes", ModeSet(self.modes))

    @classmethod
    def _sealed(cls, snapshot: _Snapshot, template: Frame, revision: Revision) -> Frame:
        """Wrap a sealed engine snapshot without touching a row.

        Only the revision is set. The first read of any other field takes it from the
        snapshot or the template frame, so a publication nobody reads builds no row,
        cursor or history. The result is an ordinary Frame in every other respect.
        """
        frame = cls.__new__(cls)
        object.__setattr__(frame, "_lazy", _Sealed(snapshot, template))
        object.__setattr__(frame, "revision", revision)
        return frame

    if not t.TYPE_CHECKING:  # a typed Frame must not accept any attribute name

        def __getattr__(self, name: str) -> object:
            """Fill a slot a sealed frame left unset, from its snapshot or template."""
            if name == "_lazy":
                object.__setattr__(self, "_lazy", None)  # an ordinary frame
                return None
            lazy = self._lazy
            if lazy is None or name.startswith("__"):
                msg = f"{type(self).__name__!r} object has no attribute {name!r}"
                raise AttributeError(msg)
            snap = lazy.snapshot
            if name == "grid":
                value: object = snap.rows()
            elif name == "history":
                value = snap.history()
            elif name == "cursor":
                y, x, pending = snap.cursor
                proto = lazy.template.cursor
                assert proto is not None
                value = Cursor(
                    Position(y, x), proto.visible, proto.shape, proto.blinking, pending
                )
            elif name == "_scrolled":
                value = snap.scrolled if lazy.template.buffer_kind == "primary" else 0
            elif name == "_byte_charge":
                return snap.charge  # frame_bytes stores its own sum; this one is shared
            else:
                value = getattr(lazy.template, name)
            object.__setattr__(self, name, value)
            return value

    @property
    def _template(self) -> Frame:
        """The frame that supplies the fields a sealed frame has not read yet."""
        lazy = self._lazy
        return self if lazy is None else lazy.template

    def _unknown_cursor_fields(self) -> frozenset[str]:
        return self.fidelity.unavailable & {
            "cursor_position",
            "cursor_shape",
            "cursor_visible",
        }

    @property
    def lines(self) -> tuple[str, ...]:
        """Written contents of each physical row, read without building a row."""
        lazy = self._lazy
        if lazy is None:
            return tuple(row.text for row in self.grid)
        if lazy.lines is None:
            lazy.lines = lazy.snapshot.lines()
        return lazy.lines

    @property
    def frame(self) -> Frame:
        """Return this publication to callers accepting a frame source."""
        return self

    @property
    def scrolled_total(self) -> int:
        """Absolute row number at the top of this captured viewport."""
        return (
            max(self._scrolled, len(self.history))
            if self.buffer_kind == "primary"
            else 0
        )

    def _shared_history_bytes(self, added: int, total: int | None) -> int:
        """Exclude previously charged rows from a subscriber's next publication."""
        lazy = self._lazy
        if lazy is not None:
            return lazy.snapshot.shared_history_bytes(added)
        if added >= len(self.history):
            return 0
        if total is None:
            total = sum(row._retained_bytes for row in self.history)
        if not added:
            return total
        return total - sum(row._retained_bytes for row in self.history[-added:])

    @property
    def _row_counts(self) -> tuple[int, int]:
        """Count the viewport rows and the scrollback rows, building no row."""
        lazy = self._lazy
        if lazy is None:
            return len(self.grid), len(self.history)
        return lazy.snapshot.nrows, lazy.snapshot.hist_count

    @property
    def evicted_total(self) -> int:
        """First absolute row still available in this publication."""
        return self.scrolled_total - len(self.history)

    def viewport_row(self, abs_row: int) -> int | None:
        """Locate a visible absolute row in this viewport."""
        if isinstance(abs_row, bool) or not isinstance(abs_row, int):
            msg = f"abs_row must be an integer, got {type(abs_row).__name__}"
            raise TypeError(msg)
        offset = abs_row - self.scrolled_total
        return offset if 0 <= offset < self.rows else None

    def at_abs(self, abs_row: int) -> Row:
        """Read an absolute row from the captured history or viewport."""
        visible = self.viewport_row(abs_row)
        if visible is not None:
            return self.grid[visible]
        index = abs_row - self.evicted_total
        if 0 <= index < len(self.history):
            return self.history[index]
        msg = f"absolute row {abs_row} is outside the retained rows"
        raise IndexError(msg)

    def _history_region(self, offset: int, height: int) -> Region:
        start = len(self.history) - offset
        archived = self.history[start : start + height]
        count = height - len(archived)
        source = self._source_grid
        origin = self._source_at
        if archived:
            visible = (
                self.grid[:count]
                if source is None
                else source[origin.row : origin.row + count]
            )
            source = archived + visible
            origin = Position(0, 0)
        grid = tuple(row._at_width(self.cols) for row in archived) + self.grid[:count]
        cursor = self.cursor
        if cursor and offset:
            row = cursor.position.row + offset
            cursor = (
                dataclasses.replace(cursor, position=Position(row, cursor.position.col))
                if row < height
                else None
            )
        return Region(
            grid,
            self.cols,
            cursor,
            self.revision,
            self.appearance,
            _width_model=self._width_model,
            _source_grid=source,
            _source_revision=self._source_revision,
            _history_start=start if archived else self._history_start,
            _source_at=origin,
            _cursor_missing=self._unknown_cursor_fields(),
        )

    def viewport(self, offset: int = 0) -> Region:
        """Scroll up from this saved viewport, clamping at its oldest archived row."""
        if isinstance(offset, bool) or not isinstance(offset, int):
            msg = f"offset must be an integer, got {type(offset).__name__}"
            raise TypeError(msg)
        if offset < 0:
            msg = f"offset must be nonnegative, got {offset}"
            raise ValueError(msg)
        return self._history_region(min(offset, len(self.history)), self.rows)

    @property
    def retained(self) -> Region:
        """Chronological archived and visible rows at this capture's width."""
        return self._history_region(len(self.history), len(self.history) + self.rows)

    def row_changes_since(self, previous: Frame | None = None) -> RowChanges:
        """Describe how a row consumer can advance from an earlier captured frame."""
        return _row_changes(previous, self)

    def to_html(self, *, unwrap: bool = False) -> str:
        """Format the physical viewport or its logical lines as styled HTML.

        Only HTTP, HTTPS and mailto links are active. With ``unwrap=True``
        the transcript joins soft wraps and keeps background colors while
        omitting the cursor overlay.

        Parameters
        ----------
        unwrap
            Join soft-wrapped rows into logical lines without cursor overlay.

        Returns
        -------
        str
            Self-contained HTML fragment representing the frame.
        """
        from ._paint import html_frame

        return html_frame(self, unwrap=unwrap)

    def to_vt(self) -> bytes:
        """Paint the cells, appearance and cursor on a UTF-8 terminal.

        At one column a clipped wide glyph paints an unwritten blank with its
        background. Recreating its other attributes needs a second column.

        Returns
        -------
        bytes
            UTF-8 VT escape sequence stream recreating this frame.
        """
        from ._paint import vt_frame

        return vt_frame(self)


class FrameSource(t.Protocol):
    """A provider of a synchronous immutable frame."""

    @property
    def frame(self) -> Frame:
        """Read the current published frame without performing process I/O."""
        ...


@dataclass(frozen=True, slots=True)
class Changes:
    """A new publication and the damage since a reader's previous revision."""

    frame: Frame
    from_revision: Revision | None
    full_repaint: bool
    spans: tuple[Span, ...]
    scroll_rows: int = 0
    history_added: int = 0
    history_evicted: int = 0
    cursor_changed: bool = False
    appearance_changed: bool = False
    metadata_changed: bool = False
    graphics_changed: bool = False
    reason: str | None = None


def _rebuild_reason(
    old: Frame | None, new: Frame, revision: Revision | None
) -> str | None:
    if revision is None:
        return "missing baseline"
    if not revision._same_source(new.revision) or revision.view != new.revision.view:
        return "foreign revision"
    if revision.epoch != new.revision.epoch:
        return "epoch changed"
    if old is None:
        return "expired revision"
    if revision.serial > new.revision.serial:
        return "future revision"
    if old.size != new.size:
        return "geometry changed"
    if old.buffer_kind != new.buffer_kind:
        return "buffer changed"
    return None


def changes(old: Frame | None, new: Frame, revision: Revision | None) -> Changes:
    """Compute cell and metadata changes for one renderer's baseline."""
    reason = _rebuild_reason(old, new, revision)
    if reason is None and old is not None:
        return _changed_rows(old, new)
    return Changes(
        new,
        revision,
        True,
        tuple(Span(i, 0, new.cols) for i in range(new.rows)),
        reason=reason,
    )


def _scroll_rows(old: Frame, new: Frame) -> int:
    """Measure viewport movement independently of archive retention."""
    if new.revision.view > 0:
        # A scrolled-back view may stay anchored while the terminal advances.
        first_id = new.grid[0].identity if new.grid else None
        return next(
            (i for i, row in enumerate(old.grid) if row.identity == first_id), 0
        )
    return min(new.rows, max(0, new._scrolled - old._scrolled))


def _changed_rows(old: Frame, new: Frame) -> Changes:
    spans = []
    cursor_changed = old.cursor != new.cursor
    positions = (
        {c.position for c in (old.cursor, new.cursor) if c and c.visible}
        if cursor_changed
        else set()
    )
    for i, (a, b) in enumerate(zip(old.grid, new.grid, strict=True)):
        start = None
        if (
            a == b
            and not any(p.row == i for p in positions)
            and old.appearance == new.appearance
        ):
            continue
        for j in range(new.cols + 1):
            dirty = j < new.cols and (
                a[j] != b[j] or (i, j) in positions or old.appearance != new.appearance
            )
            if dirty and start is None:
                start = j
            if not dirty and start is not None:
                spans.append(Span(i, start, j))
                start = None
    left = {r.identity for r in old.history}
    right = {r.identity for r in new.history}
    added, evicted = len(right - left), len(left - right)
    return Changes(
        new,
        old.revision,
        False,
        tuple(spans),
        _scroll_rows(old, new),
        added,
        evicted,
        cursor_changed,
        old.appearance != new.appearance,
        (
            old.title,
            old.icon_title,
            old.window_name,
            old.cwd,
            old.shell,
            old.prompt_zones,
            old.statuses,
            old.modes,
        )
        != (
            new.title,
            new.icon_title,
            new.window_name,
            new.cwd,
            new.shell,
            new.prompt_zones,
            new.statuses,
            new.modes,
        ),
        old.graphics != new.graphics,
    )


@dataclass(frozen=True, slots=True)
class RowChanges:
    """Physical row replacements and archive operations from a captured baseline."""

    frame: Frame
    dirty_rows: tuple[int, ...] = ()
    scroll_rows: int = 0
    new_history: tuple[Row, ...] = ()
    history_evicted: int = 0
    history_cleared: bool = False
    cursor_changed: bool = False
    modes_changed: bool = False
    appearance_changed: bool = False
    metadata_changed: bool = False
    graphics_changed: bool = False
    reason: str | None = None

    @property
    def full_rebuild(self) -> bool:
        """Whether the replica must replace its complete viewport and archive."""
        return self.reason is not None

    @property
    def has_changes(self) -> bool:
        """Whether this comparison advances any captured screen state."""
        return any(
            (
                self.reason,
                self.dirty_rows,
                self.scroll_rows,
                self.new_history,
                self.history_evicted,
                self.history_cleared,
                self.cursor_changed,
                self.modes_changed,
                self.appearance_changed,
                self.metadata_changed,
                self.graphics_changed,
            )
        )

    def apply_rows(self, history: list[Row], viewport: list[Row]) -> None:
        """Advance the caller's chronological archive and physical viewport in place."""
        if self.full_rebuild:
            history[:] = self.frame.history
            viewport[:] = self.frame.grid
            return
        if len(viewport) != self.frame.rows or len(history) < self.history_evicted:
            msg = "row replica does not match the supplied baseline"
            raise ValueError(msg)
        del history[: self.history_evicted]
        history.extend(self.new_history)
        if self.scroll_rows:
            del viewport[: self.scroll_rows]
            viewport.extend(self.frame.grid[-self.scroll_rows :])
        for index in self.dirty_rows:
            viewport[index] = self.frame.grid[index]


def _row_changes(old: Frame | None, new: Frame) -> RowChanges:
    if old is new:
        return RowChanges(new)
    reason = _rebuild_reason(old, new, old.revision if old else None)
    if reason is not None or old is None:
        return RowChanges(new, tuple(range(new.rows)), reason=reason)
    scrolled = new._scrolled - old._scrolled
    cleared = old._last_clear != new._last_clear
    appended = new._scrolled - new._last_clear[1] if cleared else scrolled
    lost = new._archives and appended > len(new.history)
    scroll_rows = _scroll_rows(old, new)
    retained = 0
    if new.history and not (cleared or lost):
        first_id = new.history[0].identity
        start = next(
            (i for i, row in enumerate(old.history) if row.identity == first_id),
            len(old.history),
        )
        match = old.history[start:]
        if len(match) <= len(new.history) and match == new.history[: len(match)]:
            retained = len(match)
    dirty = tuple(
        i
        for i, row in enumerate(new.grid)
        if lost
        or i + scroll_rows >= new.rows
        or old.grid[i + scroll_rows].identity != row.identity
        or old.grid[i + scroll_rows] != row
    )
    return RowChanges(
        new,
        dirty,
        scroll_rows,
        new.history[retained:],
        len(old.history) - retained,
        cleared,
        old.cursor != new.cursor,
        (old.modes, old.input_state) != (new.modes, new.input_state),
        old.appearance != new.appearance,
        (
            old.title,
            old.icon_title,
            old.window_name,
            old.cwd,
            old.shell,
            old.prompt_zones,
            old.statuses,
            old.cell_pixels,
            old.fidelity,
        )
        != (
            new.title,
            new.icon_title,
            new.window_name,
            new.cwd,
            new.shell,
            new.prompt_zones,
            new.statuses,
            new.cell_pixels,
            new.fidelity,
        ),
        old.graphics != new.graphics,
        reason="history evicted" if lost else None,
    )


__all__ = [
    "BLANK",
    "BufferKind",
    "Cell",
    "CellPixels",
    "CellRole",
    "Changes",
    "Command",
    "CommandOutput",
    "Cursor",
    "CursorShape",
    "Fidelity",
    "Frame",
    "FrameSource",
    "Match",
    "PixelPosition",
    "Position",
    "PromptKind",
    "PromptZone",
    "Rect",
    "Region",
    "Revision",
    "Row",
    "RowChanges",
    "Run",
    "Shell",
    "Size",
    "Span",
    "StatusMap",
    "changes",
]
