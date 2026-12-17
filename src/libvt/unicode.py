"""Unicode 17 display widths and extended grapheme boundaries."""

from __future__ import annotations

import array
import base64
import sys
import zlib

from ._properties import PACKED
from .config import _DEFAULT_CONFIG, UnicodeBehavior


def _tables() -> tuple[array.array[int], array.array[int]]:
    raw = zlib.decompress(base64.b85decode(PACKED))
    cut = 4 + int.from_bytes(raw[:4], "little")
    stages = (array.array("H", raw[4:cut]), array.array("H", raw[cut:]))
    if sys.byteorder == "big":
        for table in stages:
            table.byteswap()
    return stages


_INDEX, _BLOCKS = _tables()


def prop(c: str) -> int:
    """Read the pinned Unicode property word for one code point."""
    cp = ord(c)
    return _BLOCKS[(_INDEX[cp >> 8] << 8) + (cp & 255)]


def joins(cluster: str, c: str, enabled: bool = True) -> bool:
    """Apply UAX #29 at the boundary preceding one scalar."""
    if not cluster:
        return False
    left, right = prop(cluster[-1]), prop(c)
    a, b = (left >> 2) & 15, (right >> 2) & 15
    if not enabled:
        return b == 4
    if a == 1 and b == 2:
        return True
    if a in (1, 2, 3) or b in (1, 2, 3):
        return False
    if (
        (a == 9 and b in (9, 10, 12, 13))
        or (a in (10, 12) and b in (10, 11))
        or (a in (11, 13) and b == 11)
    ):
        return True
    if b in (4, 5, 8) or a == 7:
        return True
    if (right >> 6) & 3 == 2:
        linker = False
        for ch in reversed(cluster):
            incb = (prop(ch) >> 6) & 3
            if incb == 2:
                return linker
            if incb not in (1, 3):
                break
            linker |= incb == 1
    if a == 5 and right & 256:
        for ch in reversed(cluster[:-1]):
            p = prop(ch)
            if ((p >> 2) & 15) != 4:
                return bool(p & 256)
    if a == 6 and b == 6:
        count = 0
        for ch in reversed(cluster):
            if ((prop(ch) >> 2) & 15) != 6:
                break
            count += 1
        return bool(count % 2)
    return False


def width(
    cluster: str, options: UnicodeBehavior = _DEFAULT_CONFIG.profile.unicode
) -> int:
    """Compute one grapheme's display width under the selected profile."""
    if not cluster:
        return 0
    previous = prop(cluster[0])
    span = _columns(previous, options)
    single_base = bool(span)
    for ch in cluster[1:]:
        current = prop(ch)
        columns = _columns(current, options)
        if ch == "\ufe0e" and options.vs15_narrows and single_base and previous & 1024:
            span = 1
        elif (
            ch == "\ufe0f"
            and options.vs16_widens
            and (previous & 1024 or (span and options.vs16_always_wide))
        ) or (span and (columns or ((current >> 2) & 15) == 8)):
            span = 2
        elif not span and columns:
            span = columns
            previous, single_base = current, True
            continue
        previous, single_base = current, False
    return span


def _columns(properties: int, options: UnicodeBehavior) -> int:
    native = properties & 3
    if native == 1 and properties & 4096:
        return options.ambiguous_width
    return native


def graphemes(text: str, *, clustered: bool = True) -> list[str]:
    """Split Unicode text into extended grapheme clusters."""
    out: list[str] = []
    for ch in text:
        if out and joins(out[-1], ch, clustered) and (clustered or width(out[-1])):
            out[-1] += ch
        else:
            out.append(ch)
    return out


__all__ = ["graphemes", "joins", "prop", "width"]
