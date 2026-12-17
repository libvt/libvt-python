"""Compare serialized terminal pictures at their physical viewport positions."""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from itertools import groupby, zip_longest

from .config import UnicodeBehavior
from .unicode import graphemes, width

type _Line = tuple[str | None, str | None, str]
_BOX_TOP = re.compile(r"┌(─*)┐")
_EMPTY_CELL = re.compile(r"cell (\d+),(\d+) width=0 role=(continuation|spacer)")
_ROW_EXTENT = re.compile(r"row (\d+) used=(\d+) written=(\d+)")
_UNWRITTEN = re.compile(r"unwritten (\d+),(\d+):(\d+)")
_GOLDEN_STYLE = re.compile(r"style (\d+),(\d+):(\d+) (.+)")
_GOLDEN_COLORS = re.compile(r"fg=(\S+) bg=(\S+)(?: (.*))?")
_STYLE = re.compile(r"  r[0-9]+\[[0-9]+\.\.[0-9]+\]: .+")


_GOLDEN_SIZE = re.compile(r"libvt-frame 1 ([0-9]+)x([0-9]+)")
_GOLDEN_ROW = re.compile(
    r"(row ([0-9]+) used=([0-9]+) written=([0-9]+))"
    r"(?: gaps=([0-9]+:[0-9]+(?:,[0-9]+:[0-9]+)*))?"
)
_OLD_WRITTEN = re.compile(r"written ([0-9]+),([0-9]+):([0-9]+)")


def _canonical_golden_gaps(text: str) -> str:
    """Read both early spellings of written columns in a version-one footer."""
    if not text.startswith("libvt-frame 1 ") or (
        " gaps=" not in text and "\nwritten " not in text and "\nunwritten " not in text
    ):
        return text
    lines = text.split("\n")
    size = _GOLDEN_SIZE.fullmatch(lines[0])
    if size is None:
        return text
    try:
        rows, cols = map(int, size.groups())
        last = rows + 2
        top = _BOX_TOP.fullmatch(lines[1]) if last < len(lines) else None
        if top is None or len(top[1]) != cols or lines[last] != "└" + "─" * cols + "┘":
            return text
        output = lines[: last + 1]
        i = last + 1
        while i < len(lines):
            line = lines[i]
            i += 1
            row = _GOLDEN_ROW.fullmatch(line)
            if row is None:
                output.append(line)
                continue
            number, used, end = map(int, (row[2], row[3], row[4]))
            if number >= rows or not 0 <= end <= used <= cols:
                return text
            gaps: list[tuple[int, int]] = []
            if inline := row[5]:
                prior = -1
                for part in inline.split(","):
                    left, right = map(int, part.split(":"))
                    if not prior < left < right < end:
                        return text
                    gaps.append((left, right))
                    prior = right
            elif i < len(lines) and lines[i].startswith("written "):
                position = 0
                while i < len(lines) and (span := _OLD_WRITTEN.fullmatch(lines[i])):
                    y, left, right = map(int, span.groups())
                    if y != number or not position <= left < right <= end:
                        return text
                    if position < left:
                        gaps.append((position, left))
                    position = right
                    i += 1
                if position != end or not gaps:
                    return text
            output.append(row[1])
            output.extend(f"unwritten {number},{left}:{right}" for left, right in gaps)
        # Extent-only rows cannot distinguish typed spaces from a cursor jump.
        if any(_UNWRITTEN.fullmatch(line) for line in output[last + 1 :]):
            output[0] = f"libvt-frame 2 {rows}x{cols}"
        return "\n".join(output)
    except ValueError:
        return text


def column_lengths(text: str, cols: int) -> list[int]:
    """Infer code-point lengths per physical column under each supported width."""
    if "\ufe0e" in text or "\ufe0f" in text:
        return []
    parts = graphemes(text)
    for options in (UnicodeBehavior(), UnicodeBehavior(ambiguous_width=2)):
        lengths = []
        for glyph in parts:
            span = width(glyph, options)
            if span:
                lengths.append(len(glyph))
                lengths.extend([0] * (span - 1))
        if len(lengths) == cols and sum(lengths) == len(text):
            return lengths
    return []


def golden_column_lengths(text: str, cols: int, empty: Mapping[int, str]) -> list[int]:
    """Reconstruct a golden using its recorded wide continuations and spacers."""
    glyphs = graphemes(text)
    if len(glyphs) == cols - len(empty):
        lengths = iter(map(len, glyphs))
        return [0 if x in empty else next(lengths) for x in range(cols)]
    # A width-preserving mask may print two placeholders for one wide glyph.
    sizes = column_lengths(text, cols)
    if sizes:
        for x, role in empty.items():
            if role == "continuation" and x:
                sizes[x - 1] += sizes[x]
                sizes[x] = 0
    return sizes


@dataclass(frozen=True, slots=True)
class _Box:
    header: str | None
    border: str
    rows: tuple[str, ...]
    bottom: str
    cols: int
    footer: tuple[str, ...]
    styles: tuple[str, ...]
    cursor: str | None
    lengths: dict[int, tuple[int, ...]]
    empty: dict[int, dict[int, str]]
    extents: dict[int, int]
    gaps: dict[int, list[tuple[int, int]]]

    def writing(self, y: int) -> bytearray:
        """Read the recorded written bit for each display column."""
        extent = self.extents.get(y, 0)
        result = bytearray(self.cols)
        result[:extent] = b"\x01" * extent
        for start, stop in self.gaps.get(y, ()):
            result[start:stop] = bytes(stop - start)
        return result

    def cells(self, y: int) -> list[str] | None:
        text = self.rows[y][1:].rpartition("│")[0]
        sizes: Sequence[int] | None = self.lengths.get(y)
        if sizes is None:
            sizes = (
                golden_column_lengths(text, self.cols, self.empty.get(y, {}))
                if self.header and self.header.startswith("libvt-frame ")
                else column_lengths(text, self.cols)
            )
        if len(sizes) != self.cols or sum(sizes) != len(text):
            return None
        out = []
        i = 0
        for n in sizes:
            out.append(text[i : i + n])
            i += n
        return out

    def glyph_columns(self, y: int, cells: list[str]) -> list[tuple[str, bool, bool]]:
        roles = self.empty.get(y, {})
        columns = []
        for x, value in enumerate(cells):
            tail = roles.get(x) == "continuation"
            wide = roles.get(x + 1) == "continuation"
            columns.append((cells[x - 1] if tail else value, tail, wide))
        return columns


def _read(lines: list[str]) -> _Box | None:
    if not lines:
        return None
    published = bool(re.fullmatch(r"libvt-frame [12] \d+x\d+", lines[0]))
    head = lines[0] if published or lines[0].startswith("size=") else None
    start = 1 if head is not None else 0
    if start >= len(lines) or not (top := _BOX_TOP.fullmatch(lines[start])):
        return None
    cols = len(top[1])
    bottom = "└" + "─" * cols + "┘"
    try:
        end = lines.index(bottom, start + 1)
    except ValueError:
        return None
    rows = tuple(lines[start + 1 : end])
    if any(
        not row.startswith("│") or not row.endswith(("│", "│W", "│↪")) for row in rows
    ):
        return None
    footer = tuple(lines[end + 1 :])
    sizes: dict[int, tuple[int, ...]] = {}
    styles = []
    cursor = None
    empty: dict[int, dict[int, str]] = {}
    extents: dict[int, int] = {}
    gaps: dict[int, list[tuple[int, int]]] = {}
    for line in footer:
        if published and (cell := _EMPTY_CELL.fullmatch(line)):
            y, x = int(cell[1]), int(cell[2])
            if not (0 <= y < len(rows) and 0 <= x < cols) or (
                x == 0 and cell[3] == "continuation"
            ):
                return None
            empty.setdefault(y, {})[x] = cell[3]
        elif published and (extent := _ROW_EXTENT.fullmatch(line)):
            y, used, written = map(int, extent.groups())
            if not 0 <= y < len(rows) or not 0 <= written <= used <= cols:
                return None
            extents[y] = written
        elif published and (gap := _UNWRITTEN.fullmatch(line)):
            y, left, right = map(int, gap.groups())
            if not 0 <= left < right < extents.get(y, 0):
                return None
            gaps.setdefault(y, []).append((left, right))
        elif published and (style := _GOLDEN_STYLE.fullmatch(line)):
            y, start, stop, description = style.groups()
            if colors := _GOLDEN_COLORS.fullmatch(description):
                fg, bg, rest = colors.groups()
                parts = [rest] if rest else []
                for name, token in (("fg", fg), ("bg", bg)):
                    if token != "default":
                        color = (
                            f"idx({token[6:]})"
                            if token.startswith("index:")
                            else token.removeprefix("ansi:")
                        )
                        parts.append(f"{name}={color}")
                description = " ".join(parts)
            styles.append(f"r{y}[{start}..{stop}]: {description}")
        elif published and line.startswith("cursor "):
            cursor = line.removeprefix("cursor ")
        elif line == "styles:":
            continue
        elif _STYLE.fullmatch(line):
            styles.append(line.strip())
        elif line.startswith("columns: "):
            try:
                values = json.loads(line.removeprefix("columns: "))
                if not isinstance(values, dict):
                    return None
                for key, lengths in values.items():
                    if not isinstance(lengths, list) or any(
                        type(n) is not int or n < 0 for n in lengths
                    ):
                        return None
                    sizes[int(key)] = tuple(lengths)
            except (TypeError, ValueError):
                return None
        elif not published:
            return None
    return _Box(
        head,
        top[0],
        rows,
        bottom,
        cols,
        footer,
        tuple(styles),
        cursor,
        sizes,
        empty,
        extents,
        gaps,
    )


def _sequence(old: Sequence[str], new: Sequence[str]) -> list[_Line]:
    pairs: list[_Line] = []
    for tag, a, b, x, y in difflib.SequenceMatcher(
        None, old, new, autojunk=False
    ).get_opcodes():
        if tag == "equal":
            pairs.extend((line, line, "") for line in old[a:b])
        else:
            pairs.extend((line, None, "") for line in old[a:b])
            pairs.extend((None, line, "") for line in new[x:y])
    return pairs


def _style_list(names: Sequence[str]) -> str:
    result = ", ".join(names[:3]) or "(none)"
    return f"{result} (+{len(names) - 3} more)" if len(names) > 3 else result


def _box_lines(before: _Box, after: _Box) -> tuple[list[str], list[_Line]]:
    summary = []
    pairs: list[_Line] = []
    if before.header is not None or after.header is not None:
        pairs.append((before.header, after.header, ""))
        if before.header != after.header:
            summary.append(
                f"header: {before.header or '(none)'} -> {after.header or '(none)'}"
            )
    if before.cursor != after.cursor:
        summary.append(
            f"cursor: {before.cursor or '(omitted)'} -> {after.cursor or '(omitted)'}"
        )
    pairs.append((before.border, after.border, ""))
    for y, (a, b) in enumerate(zip_longest(before.rows, after.rows)):
        guide = ""
        if (
            a is not None
            and b is not None
            and (
                a != b
                or before.empty.get(y) != after.empty.get(y)
                or before.lengths.get(y) != after.lengths.get(y)
            )
        ):
            old, new = before.cells(y), after.cells(y)
            if old is not None and new is not None:
                flags = [
                    left != right
                    for left, right in zip_longest(
                        before.glyph_columns(y, old), after.glyph_columns(y, new)
                    )
                ]
                indices = [i for i, changed in enumerate(flags) if changed]
                if indices:
                    left, right = indices[0], indices[-1] + 1
                    was, now = "".join(old[left:right]), "".join(new[left:right])
                    summary.append(f"row {y} cols {left}..{right}: {was!r} -> {now!r}")
                    guide = (
                        "  │"
                        + "".join("^" if changed else " " for changed in flags)
                        + "│"
                    )
        if (
            a is not None
            and a == b
            and before.cols == after.cols
            and before.header is not None
            and before.header.startswith("libvt-frame 2 ")
            and after.header is not None
            and after.header.startswith("libvt-frame 2 ")
            and (
                before.extents.get(y, 0) != after.extents.get(y, 0)
                or before.gaps.get(y) != after.gaps.get(y)
            )
        ):
            writing = zip(before.writing(y), after.writing(y), strict=True)
            marks = []
            left = 0
            for (was_written, now_written), run in groupby(writing):
                size = sum(1 for _ in run)
                if was_written != now_written:
                    change = (
                        "written -> unwritten"
                        if was_written
                        else "unwritten -> written"
                    )
                    summary.append(f"row {y} cols {left}..{left + size}: {change}")
                marks.append(("^" if was_written != now_written else " ") * size)
                left += size
            if not guide:
                guide = "  │" + "".join(marks) + "│"
        pairs.append((a, b, guide))
    pairs.append((before.bottom, after.bottom, ""))
    pairs.extend(_sequence(before.footer, after.footer))
    if before.styles != after.styles:
        removed = [s for s in before.styles if s not in after.styles]
        added = [s for s in after.styles if s not in before.styles]
        if not removed and not added:
            removed, added = list(before.styles), list(after.styles)
        summary.append(f"styles: {_style_list(removed)} -> {_style_list(added)}")
    return summary, pairs


def format_vt_diff_lines(
    serialized_data: str,
    snapshot_data: str,
    *,
    color: bool = False,
    context_lines: int = 2,
    snapshot_style_fn: Callable[[str], str] | None = None,
    received_style_fn: Callable[[str], str] | None = None,
) -> list[str]:
    """Compare the received frame with its saved baseline in display columns."""
    old, new = [
        _canonical_golden_gaps(s.replace("\r\n", "\n")).split("\n")
        for s in (snapshot_data, serialized_data)
    ]
    if old == new:
        return []
    before, after = _read(old), _read(new)
    if before is None or after is None:
        result, pairs = [], _sequence(old, new)
    else:
        result, pairs = _box_lines(before, after)
    context = max(0, context_lines)
    keep: set[int] = set()
    for i, (left, right, guide) in enumerate(pairs):
        if left != right or guide:
            keep.update(range(max(0, i - context), min(len(pairs), i + context + 1)))
    for i in sorted(keep):
        left, right, guide = pairs[i]
        if left == right and not guide:
            result.append("  " + (left or ""))
            continue
        if left is not None:
            line = "- " + left
            result.append(
                snapshot_style_fn(line) if color and snapshot_style_fn else line
            )
        if right is not None:
            line = "+ " + right
            result.append(
                received_style_fn(line) if color and received_style_fn else line
            )
        if guide and not color:
            result.append(guide)
    return result
