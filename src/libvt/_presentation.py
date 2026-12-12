"""Project explicit substitutions into captured display cells for visual assertions."""

from __future__ import annotations

import dataclasses
import difflib
import os
import pathlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from .config import UnicodeBehavior
from .frame import BLANK, Cell, Position, Region, Row
from .unicode import joins, prop, width

type ScrubberSpec = tuple[str | re.Pattern[str] | os.PathLike[str], str]
_URI = re.compile(r"(?<![\w./+:-])[A-Za-z][A-Za-z0-9.+-]*:[^\s]*")


@dataclass(frozen=True, slots=True)
class _Rule:
    pattern: re.Pattern[str]
    replacement: str
    path: bool = False
    drive: str = ""


def compile_rules(rules: Sequence[ScrubberSpec]) -> tuple[_Rule, ...]:
    """Resolve each path provider once, including when comparing two frames."""
    compiled = []
    for pat, replacement in rules:
        if not isinstance(replacement, str):
            msg = "scrubber replacement must be text"
            raise TypeError(msg)
        if isinstance(pat, os.PathLike):
            literal = os.fspath(pat)
            if not isinstance(literal, str):
                msg = "PathLike must return str"
                raise TypeError(msg)
            if not literal:
                msg = "path scrubber must not be empty"
                raise ValueError(msg)
            drive = ""
            if isinstance(pat, pathlib.PureWindowsPath):
                drive = pat.drive.lower() if len(pat.drive) == 2 else ""
                tail = literal[len(drive) :]
                prefix = "(?i:" + re.escape(drive) + ")" if drive else ""
                pattern = prefix + r"[/\\]".join(
                    re.escape(s) for s in re.split(r"[/\\]", tail)
                )
            else:
                pattern = re.escape(literal)
                # A generic path provider specifies its own exact drive spelling.
                if not isinstance(pat, pathlib.PurePath) and re.match(
                    r"^[a-zA-Z]:[\\/]", literal
                ):
                    drive = literal[:2]
            compiled.append(_Rule(re.compile(pattern), replacement, True, drive))
        else:
            if not isinstance(pat, (str, re.Pattern)):
                msg = "scrubber pattern must be str, a compiled expression or a path"
                raise TypeError(msg)
            if isinstance(pat, re.Pattern) and isinstance(pat.pattern, bytes):
                msg = "bytes pattern cannot match display text"
                raise TypeError(msg)
            compiled.append(_Rule(re.compile(pat), replacement))
    return tuple(compiled)


@dataclass(frozen=True, slots=True)
class _Scalar:
    text: str
    pen: Cell
    col: int = -1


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


def _matches(
    text: str, rule: _Rule, context: tuple[str, str]
) -> Iterable[re.Match[str]]:
    if not rule.path:
        yield from rule.pattern.finditer(text)
        return
    prefix, suffix = context
    offset = len(prefix)
    uris = [
        (m.start() - offset, m.end() - offset)
        for m in _URI.finditer(prefix + text + suffix)
    ]
    at = 0
    while match := rule.pattern.search(text, at):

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
        else:
            yield match
            at = match.end()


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
    old: Row,
    cursor_index: int,
    tail: int,
    model: UnicodeBehavior,
    clustered: bool,
) -> tuple[Row, int]:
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
                first.col >= 0
                and scalars[end].col == first.col + first.pen.width
                and glyph == first.pen.text
            ):
                break
            glyph += scalars[end].text
            end += 1
        unchanged = first.col >= 0 and glyph == first.pen.text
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
            cells.append(
                old[first.col + 1]
                if unchanged
                else dataclasses.replace(lead, text="", width=0, role="continuation")
            )
        pos = end
    if cursor < 0:
        cursor = len(cells) + tail
    room = max(0, len(old) - len(cells))
    cells.extend(old.cells[old.text_used : old.text_used + room])
    cells.extend([BLANK] * (len(old) - len(cells)))
    return Row(tuple(cells), old.wrapped, old.identity), max(0, cursor)


def _substitute(
    row: Row,
    rule: _Rule,
    context: tuple[str, str],
    cursor: int,
    model: UnicodeBehavior,
    clustered: bool,
) -> tuple[Row, int]:
    original = [
        _Scalar(ch, c, x)
        for x, c in enumerate(row.cells[: row.text_used])
        if c.role != "spacer"
        for ch in c.text
    ]
    text = "".join(s.text for s in original)
    written = row.text_used
    index = next(
        (i for i, s in enumerate(original) if cursor < s.col + s.pen.width),
        len(original),
    )
    tail = cursor - (original[index].col if index < len(original) else written)
    changed: list[_Scalar] = []
    last = 0
    mapped = index
    found = False
    for match in _matches(text, rule, context):
        a, b = match.span()
        repl = rule.replacement if rule.path else match.expand(rule.replacement)
        if match[0] == repl:
            continue
        found = True
        changed.extend(original[last:a])
        start = len(changed)
        changed.extend(_replacement(original[a:b], repl))
        if b <= index:
            mapped += len(repl) - (b - a)
        elif a <= index < b:
            mapped = start + min(index - a, len(repl))
        last = b
    if not found:
        return row, cursor
    changed.extend(original[last:])
    return _rebuild(changed, row, mapped, max(tail, 0), model, clustered)


def prepare(
    region: Region,
    rules: Sequence[_Rule],
    model: UnicodeBehavior,
    clustered: bool,
    visible_rows: range,
) -> Region:
    """Apply substitutions per physical row with its captured URI and width context."""
    if not rules:
        return region
    cursor = region.cursor
    rows = list(region.grid)
    has_paths = any(rule.path for rule in rules)
    for y, original in enumerate(rows):
        context = _context(region, y, visible_rows) if has_paths else ("", "")
        row = original
        col = cursor.position.col if cursor and cursor.position.row == y else 0
        for rule in rules:
            row, col = _substitute(row, rule, context, col, model, clustered)
        if len(row) > len(original):
            cells = row.cells[: len(original)]
            if cells and cells[-1].width == 2:
                cells = (*cells[:-1], BLANK)
            row = Row(cells, original.wrapped, original.identity)
        rows[y] = row
        if cursor and cursor.position.row == y:
            cursor = dataclasses.replace(
                cursor, position=Position(y, min(col, region.cols - 1))
            )
    return dataclasses.replace(region, grid=tuple(rows), cursor=cursor)
