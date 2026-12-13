"""Project explicit substitutions into captured display cells for visual assertions."""

from __future__ import annotations

import bisect
import dataclasses
import difflib
import os
import pathlib
import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass

from .config import UnicodeBehavior
from .frame import (
    BLANK,
    Cell,
    Frame,
    Position,
    Region,
    Row,
    _continuation,
    _spacer_pair,
)
from .style import Style
from .unicode import joins, prop, width

type ScrubberSpec = tuple[str | re.Pattern[str] | os.PathLike[str], str]
type MaskSpec = str | re.Pattern[str] | os.PathLike[str]
type _Hit = tuple[int, int, str]
_URI = re.compile(r"(?<![\w./+:-])[A-Za-z][A-Za-z0-9.+-]*:[^\s]*")
_SEPARATORS = re.compile(r"[\\/]+")
# What follows a Windows path prefix: a separator and the rest of the word.
_TAIL = re.compile(r"[\\/]\S*")
_MIXED = re.compile(r"[\\/]*\\[\\/]*")
# macOS lists /var, /tmp and /etc as links into /private.
_ALIASED = re.compile(r"(?:/private)?(/(?:var|tmp|etc)(?:/|$))")


@dataclass(frozen=True, slots=True)
class _Rule:
    pattern: re.Pattern[str]
    replacement: str
    path: bool = False
    drive: str = ""
    windows: bool = False


def _path_rule(pat: os.PathLike[str], replacement: str) -> _Rule:
    literal = os.fspath(pat)
    if not isinstance(literal, str):
        msg = "PathLike must return str"
        raise TypeError(msg)
    if not literal:
        msg = "path scrubber must not be empty"
        raise ValueError(msg)
    if isinstance(pat, pathlib.PureWindowsPath):
        # Both separators, any case, and a run of separators where one is written.
        drive = pat.drive.lower() if len(pat.drive) == 2 else ""
        pattern = r"[\\/]+".join(re.escape(s) for s in _SEPARATORS.split(literal))
        return _Rule(re.compile(pattern, re.IGNORECASE), replacement, True, drive, True)
    drive = ""
    # A generic path provider specifies its own exact drive spelling.
    if not isinstance(pat, pathlib.PurePath) and re.match(r"^[a-zA-Z]:[\\/]", literal):
        drive = literal[:2]
    alias = _ALIASED.match(literal)
    pattern = (
        "(?:/private)?" + re.escape(literal[alias.start(1) :])
        if alias
        else re.escape(literal)
    )
    return _Rule(re.compile(pattern), replacement, True, drive)


def compile_rules(rules: Sequence[ScrubberSpec]) -> tuple[_Rule, ...]:
    """Resolve each path provider once, including when comparing two frames."""
    compiled = []
    for pat, replacement in rules:
        if not isinstance(replacement, str):
            msg = "scrubber replacement must be text"
            raise TypeError(msg)
        if isinstance(pat, os.PathLike):
            compiled.append(_path_rule(pat, replacement))
        else:
            if not isinstance(pat, (str, re.Pattern)):
                msg = "scrubber pattern must be str, a compiled expression or a path"
                raise TypeError(msg)
            if isinstance(pat, re.Pattern) and isinstance(pat.pattern, bytes):
                msg = "bytes pattern cannot match display text"
                raise TypeError(msg)
            compiled.append(_Rule(re.compile(pat), replacement))
    return tuple(compiled)


def compile_masks(masks: Iterable[MaskSpec]) -> tuple[_Rule, ...]:
    """Compile display masks with the matching rules that scrubbers use."""
    return compile_rules([(mask, "") for mask in masks])


@dataclass(frozen=True, slots=True)
class _Scalar:
    text: str
    pen: Cell
    at: int = -1


def _chains(region: Region) -> Iterator[tuple[int, int]]:
    """Group rows joined by a stored soft wrap, as first and last row indexes."""
    rows = region.rows
    top = 0
    while top < rows:
        bottom = top
        while bottom + 1 < rows and region._wrap_margin(bottom) is not None:
            bottom += 1
        yield top, bottom
        top = bottom + 1


def _line_text(rows: Sequence[Row], *, padded: bool) -> str:
    """Join the written text of soft-wrapped rows; a wide-glyph spacer has none.

    A row that is written through its last column gives its text without
    decoding a cell; only a wrapped row with erased columns at its end does.
    """
    last = len(rows) - 1
    if padded:
        return "".join(cell.text for row in rows for cell in row.cells)
    return "".join(
        row.text
        if i == last or row.text_used == len(row)
        else "".join(cell.text for cell in row.cells)
        for i, row in enumerate(rows)
    )


def _wire_text(cells: Iterable[Cell]) -> str:
    return "".join(c.text for c in cells if c.role != "spacer")


def _context(region: Region, y: int, visible_rows: range) -> tuple[str, str]:
    source = region._source_grid if region._source_grid is not None else region.grid
    index = y + region._source_at.row
    left = region._source_at.col
    row = source[index]
    leading = [_wire_text(row.cells[:left])]
    trailing = [_wire_text(row.cells[left + region.cols : row.text_used])]
    before = after = index
    while before > visible_rows.start and source[before - 1].wrapped:
        before -= 1
        line = _wire_text(source[before].cells)
        leading.append(line)
        if any(c.isspace() for c in line):
            break
    while after + 1 < visible_rows.stop and source[after].wrapped:
        after += 1
        line = _wire_text(source[after].cells[: source[after].text_used])
        trailing.append(line)
        if any(c.isspace() for c in line):
            break
    return "".join(reversed(leading)), "".join(trailing)


def _line_context(
    region: Region, top: int, bottom: int, visible_rows: range
) -> tuple[str, str]:
    """Read the text a joined line continues into above and below its rows."""
    first = _context(region, top, visible_rows)
    last = first if top == bottom else _context(region, bottom, visible_rows)
    return first[0], last[1]


def _matches(
    text: str, rule: _Rule, context: tuple[str, str], *, tails: bool = True
) -> Iterator[_Hit]:
    """Yield each span to replace in a line and the text that replaces it.

    With ``tails``, a Windows path match also rewrites the separators in the rest
    of its word, so they read as they do after a POSIX path.
    """
    if not rule.path:
        for found in rule.pattern.finditer(text):
            yield found.start(), found.end(), found.expand(rule.replacement)
        return
    prefix, suffix = context
    offset = len(prefix)
    uris: list[tuple[int, int]] | None = None
    at = 0
    while match := rule.pattern.search(text, at):
        if uris is None:
            uris = [
                (m.start() - offset, m.end() - offset)
                for m in _URI.finditer(prefix + text + suffix)
            ]

        def protected(start: int, end: int) -> bool:
            return (
                match.start() < end
                and start < match.end()
                and not (
                    rule.drive
                    and start == match.start()
                    and match[0][:2].casefold() == rule.drive.casefold()
                )
            )

        if any(protected(begin, end) for begin, end in uris):
            at = match.start() + 1
            continue
        end = match.end()
        yield match.start(), end, rule.replacement
        if tails and rule.windows and (tail := _TAIL.match(text, end)):
            # One golden serves every operating system when the separators agree.
            end = tail.end()
            yield tail.start(), end, _MIXED.sub("/", tail[0])
        at = end


def _replacement(old: list[_Scalar], text: str) -> list[_Scalar]:
    # Equal subsequences keep their stored color, hyperlink and measured width.
    result: list[_Scalar] = []
    raw = "".join(s.text for s in old)
    for tag, a, b, x, y in difflib.SequenceMatcher(
        None, raw, text, autojunk=False
    ).get_opcodes():
        if tag == "equal":
            result.extend(old[a:b])
        else:
            for i, ch in enumerate(text[x:y]):
                pen = (
                    old[min(a + i, b - 1)].pen
                    if a < b
                    else (old[-1].pen if old else BLANK)
                )
                result.append(_Scalar(ch, pen))
    return result


def _rebuild(
    scalars: list[_Scalar],
    old: list[Cell],
    cursor_index: int,
    tail: int,
    model: UnicodeBehavior,
    clustered: bool,
) -> tuple[list[Cell], int]:
    cells: list[Cell] = []
    pos = 0
    cursor = -1
    while pos < len(scalars):
        first = scalars[pos]
        glyph = first.text
        end = pos + 1
        while end < len(scalars) and joins(glyph, scalars[end].text, clustered):
            # Captures can contain adjacent leads drawn under an earlier width mode.
            if (
                first.at >= 0
                and scalars[end].at == first.at + first.pen.width
                and glyph == first.pen.text
            ):
                break
            glyph += scalars[end].text
            end += 1
        unchanged = first.at >= 0 and glyph == first.pen.text
        if unchanged:
            span = first.pen.width
        elif not clustered and (prop(glyph[0]) >> 2) & 15 == 6:
            span = 1
        else:
            span = width(glyph if clustered else glyph[0], model)
        if not span:
            pos = end
            continue
        if pos <= cursor_index < end:
            cursor = len(cells) + min(tail, span - 1)
        lead = (
            first.pen
            if unchanged
            else dataclasses.replace(
                first.pen,
                text=glyph,
                width=span,
                role="wide" if span == 2 else "normal",
                written=True,
            )
        )
        cells.append(lead)
        if span == 2:
            cells.append(old[first.at + 1] if unchanged else _continuation(lead))
        pos = end
    if cursor < 0:
        cursor = len(cells) + tail
    return cells, max(0, cursor)


def _flatten(rows: Sequence[Row]) -> tuple[list[Cell], list[int]]:
    """Drop free wrap padding and keep both columns of each wide glyph."""
    cells: list[Cell] = []
    starts: list[int] = []
    last = len(rows) - 1
    for i, row in enumerate(rows):
        starts.append(len(cells))
        source = row.cells if i < last else row.cells[: row.text_used]
        cells.extend(
            cell
            for x, cell in enumerate(source)
            if cell.role != "spacer" or _spacer_pair(source, x)
        )
    starts.append(len(cells))
    return cells, starts


def _apply(
    cells: list[Cell],
    cursor: int,
    hits: Sequence[_Hit],
    model: UnicodeBehavior,
    clustered: bool,
) -> tuple[list[Cell], int]:
    original = [_Scalar(ch, c, x) for x, c in enumerate(cells) for ch in c.text]
    index = next(
        (i for i, s in enumerate(original) if cursor < s.at + s.pen.width),
        len(original),
    )
    tail = cursor - (original[index].at if index < len(original) else len(cells))
    changed: list[_Scalar] = []
    last = 0
    mapped = index
    for a, b, replacement in hits:
        changed.extend(original[last:a])
        start = len(changed)
        changed.extend(_replacement(original[a:b], replacement))
        if b <= index:
            mapped += len(replacement) - (b - a)
        elif a <= index < b:
            mapped = start + min(index - a, len(replacement))
        last = b
    changed.extend(original[last:])
    return _rebuild(changed, cells, mapped, max(tail, 0), model, clustered)


def _fit(
    rows: Sequence[Row], cells: list[Cell], cursor: int
) -> tuple[list[Row], int, int]:
    """Wrap a rewritten line over at most the rows it had, clipping what overflows.

    Keep the insertion column beyond the margin until the caller restores wrap.
    """
    cols = len(rows[0])
    final = rows[-1]
    trailing = final.cells[final.text_used :]
    if cols < 2:
        cells = [BLANK if c.width == 2 else c for c in cells if c.width]
    out: list[Row] = []
    starts: list[int] = []
    i = 0
    while True:
        k = len(out)
        starts.append(i)
        remaining = len(cells) - i
        chunk = cells[i : i + cols]
        identity = rows[min(k, len(rows) - 1)].identity
        wraps = remaining > cols and k < len(rows) - 1
        for x in range(len(chunk)):
            if x == cols - 1 and (wraps or final.wrapped):
                break
            if _spacer_pair(chunk, x):
                chunk[x] = _continuation(chunk[x - 1])
        if not wraps:
            if remaining > cols and chunk[-1].width == 2:
                chunk[-1] = BLANK
            chunk += trailing[: cols - len(chunk)]
            chunk += [BLANK] * (cols - len(chunk))
            out.append(Row(tuple(chunk), final.wrapped, identity))
            break
        step = cols
        if chunk[-1].width == 2:
            # A wide glyph that cannot start in the last column moves down.
            chunk[-1] = Cell(
                "", 0, "spacer", Style(bg=chunk[-1].style.bg), written=True
            )
            step -= 1
        out.append(Row(tuple(chunk), True, identity))
        i += step
    at = bisect.bisect_right(starts, cursor) - 1
    return out, at, cursor - starts[at]


def _flat_cursor(at: Position, top: int, starts: Sequence[int]) -> int:
    rel = at.row - top
    flat = starts[rel] + at.col
    # Only the last row can hold the cursor past its written text.
    return flat if rel == len(starts) - 2 else min(flat, starts[rel + 1])


def _scrub_line(
    region: Region,
    top: int,
    bottom: int,
    rules: Sequence[_Rule],
    model: UnicodeBehavior,
    clustered: bool,
    visible_rows: range,
    at: Position | None,
) -> tuple[list[Row], int, int] | None:
    """Rewrite one joined line, or return ``None`` when no rule changes it."""
    rows = region.grid[top : bottom + 1]
    text = _line_text(rows, padded=False)
    cells: list[Cell] | None = None
    cursor = 0
    context: tuple[str, str] | None = None
    for rule in rules:
        if cells is not None:
            text = "".join(c.text for c in cells)
        if rule.path and context is None and rule.pattern.search(text):
            context = _line_context(region, top, bottom, visible_rows)
        hits = [
            hit
            for hit in _matches(text, rule, context or ("", ""))
            if text[hit[0] : hit[1]] != hit[2]
        ]
        if not hits:
            continue
        if cells is None:
            cells, starts = _flatten(rows)
            cursor = _flat_cursor(at, top, starts) if at is not None else 0
        cells, cursor = _apply(cells, cursor, hits, model, clustered)
    return None if cells is None else _fit(rows, cells, cursor)


def prepare(
    region: Region,
    rules: Sequence[_Rule],
    model: UnicodeBehavior,
    clustered: bool,
    visible_rows: range,
) -> Region:
    """Apply substitutions to each soft-wrapped line with its captured URI context.

    A line that a replacement shortens leaves its wrap rows behind: later rows
    move up and blank rows fill the bottom, so equal text gives an equal frame.
    """
    if not rules or not region.rows:
        return region
    cursor = region.cursor
    out: list[Row] = []
    placed = cursor
    changed = False
    for top, bottom in _chains(region):
        at = None
        if cursor is not None and top <= cursor.row <= bottom:
            # Pending wrap displays the cursor on the previous column. Map
            # the insertion point through substitutions, including wide cells.
            at = Position(cursor.row, cursor.col + int(cursor.pending_wrap))
        fitted = _scrub_line(
            region, top, bottom, rules, model, clustered, visible_rows, at
        )
        if fitted is None:
            rows = list(region.grid[top : bottom + 1])
            if cursor is not None and at is not None:
                pos = Position(len(out) + at.row - top, cursor.col)
                placed = dataclasses.replace(cursor, position=pos)
        else:
            changed = True
            rows, row, col = fitted
            if cursor is not None and at is not None:
                wraps = not isinstance(region, Frame) or 7 in region.modes
                placed = dataclasses.replace(
                    cursor,
                    position=Position(len(out) + row, min(col, region.cols - 1)),
                    pending_wrap=wraps and col >= region.cols,
                )
        out.extend(rows)
    if not changed:
        return region
    out.extend(
        [Row((BLANK,) * len(region.grid[-1]), False, 0)] * (region.rows - len(out))
    )
    return dataclasses.replace(region, grid=tuple(out[: region.rows]), cursor=placed)


def masked_cells(
    region: Region, rules: Sequence[_Rule], visible_rows: range
) -> dict[int, frozenset[int]]:
    """Find the display columns of each row that a mask rule covers.

    A mask keeps the layout: it names cells, and the caller draws a placeholder
    of the same width over each one.
    """
    found: dict[int, set[int]] = {}
    for top, bottom in _chains(region):
        rows = region.grid[top : bottom + 1]
        text = _line_text(rows, padded=True)
        context: tuple[str, str] | None = None
        spans: list[tuple[int, int]] = []
        for rule in rules:
            if rule.path and context is None and rule.pattern.search(text):
                context = _line_context(region, top, bottom, visible_rows)
            spans.extend(
                (a, b)
                for a, b, _ in _matches(text, rule, context or ("", ""), tails=False)
            )
        if not spans:
            continue
        offset = 0
        for i, row in enumerate(rows):
            for x, cell in enumerate(row.cells):
                size = len(cell.text)
                if size and any(a < offset + size and offset < b for a, b in spans):
                    found.setdefault(top + i, set()).add(x)
                offset += size
        for i, row in enumerate(rows[:-1]):
            # A spacer inside a masked run is masked with it.
            if (
                row.cells[-1].role == "spacer"
                and len(row) - 2 in found.get(top + i, ())
                and 0 in found.get(top + i + 1, ())
            ):
                found[top + i].add(len(row) - 1)
    return {y: frozenset(cols) for y, cols in found.items()}
