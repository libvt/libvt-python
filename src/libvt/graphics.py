"""Inline image validation and immutable terminal placement geometry."""

from __future__ import annotations

import base64
import collections
import dataclasses
import re
import struct
import typing as t
import zlib
from collections import abc
from dataclasses import dataclass

from .config import Limits, _ReplayLimits
from .frame import Position, Rect

type GraphicsProtocol = t.Literal["sixel", "kitty"]


@dataclass(frozen=True, slots=True)
class Placement:
    """A guest image in retained row coordinates, with its cell and pixel extent."""

    protocol: GraphicsProtocol
    image_id: int
    placement_id: int
    rect: Rect
    z_index: int = 0
    pixel_size: tuple[int, int] | None = None
    virtual: bool = False
    parent: tuple[int, int] | None = None
    offset: Position = dataclasses.field(default_factory=lambda: Position(0, 0))

    source_x: int = 0
    source_y: int = 0
    source_width: int = 0
    source_height: int = 0
    cell_offset_x: int = 0
    cell_offset_y: int = 0
    visible_mask: int | None = None

    @property
    def layer(self) -> t.Literal["below_bg", "below_text", "above_text"]:
        """Read the image's plane relative to the cell backgrounds and text."""
        if not self.virtual and self.z_index < -(1 << 30):
            return "below_bg"
        return "below_text" if self.virtual or self.z_index < 0 else "above_text"

    def occupies(self, row: int, col: int) -> bool:
        """Check whether the given retained cell lies inside this footprint."""
        if (
            isinstance(row, bool)
            or not isinstance(row, int)
            or isinstance(col, bool)
            or not isinstance(col, int)
        ):
            msg = "placement coordinates must be integers"
            raise TypeError(msg)
        r = self.rect
        dy, dx = row - r.row, col - r.col
        if self.virtual or not (0 <= dy < r.rows and 0 <= dx < r.cols):
            return False
        mask = self.visible_mask
        return mask is None or bool(mask & (1 << (dy * r.cols + dx)))


def _anchored(
    placements: list[Placement],
    project: abc.Callable[[int, Placement, Placement | None], Placement | None]
    | None = None,
) -> list[Placement]:
    """Resolve surviving parents first and return placements in drawing order."""
    if not placements:
        return []
    children: dict[tuple[int, int], list[int]] = {}
    ready: collections.deque[tuple[int, Placement | None]] = collections.deque()
    for i in reversed(range(len(placements))):
        key = placements[i].parent
        if key is None:
            ready.append((i, None))
        else:
            children.setdefault(key, []).append(i)

    # A refresh can move a parent after its children in drawing order.
    # Only a visible parent can anchor another placement.
    resolved: dict[int, Placement] = {}
    while ready:
        i, parent = ready.popleft()
        p = placements[i]
        if project is not None:
            moved = project(i, p, parent)
            if moved is None:
                continue
            p = moved
        resolved[i] = p
        if p.protocol == "kitty" and not p.virtual:
            for pid in (p.placement_id, 0):
                pending = children.pop((p.image_id, pid), [])
                ready.extend((child, p) for child in pending)
    return [resolved[i] for i in range(len(placements)) if i in resolved]


def _crop(
    p: Placement, row: int, col: int, top: int, bottom: int, columns: int
) -> Placement | None:
    """Move the placement to its new origin and clip the retained raster."""
    h, w = p.rect.rows, p.rect.cols
    top_skip, bottom_cut = max(0, top - row), min(h, bottom - row)
    left, right = max(0, -col), min(w, columns - col)
    if top_skip >= bottom_cut or left >= right:
        return None
    mask = p.visible_mask
    if mask is not None:
        # Pack the surviving rows into the stride used by the new rectangle.
        stride = right - left
        band_top = top_skip
        if left or right != w:
            line = (1 << stride) - 1
            mask = sum(
                ((mask >> (y * w + left)) & line) << ((y - band_top) * stride)
                for y in range(top_skip, bottom_cut)
            )
        else:
            mask = (mask >> (top_skip * w)) & ((1 << ((bottom_cut - top_skip) * w)) - 1)
        if not mask:
            return None
        first_visible = ((mask & -mask).bit_length() - 1) // stride
        bottom_cut = band_top + (mask.bit_length() + stride - 1) // stride
        top_skip = band_top + first_visible
        mask >>= first_visible * stride
        if mask == (1 << ((bottom_cut - top_skip) * stride)) - 1:
            mask = None
    rect = Rect(row + top_skip, col + left, bottom_cut - top_skip, right - left)
    if (top_skip, bottom_cut, left, right) == (0, h, 0, w) and mask == p.visible_mask:
        return p if rect == p.rect else dataclasses.replace(p, rect=rect)
    # Pixel edges follow the original cell-to-image scale after each clip.
    x0 = p.source_width * left // w
    y0 = p.source_height * top_skip // h
    return dataclasses.replace(
        p,
        rect=rect,
        visible_mask=mask,
        source_x=p.source_x + x0,
        source_y=p.source_y + y0,
        source_width=(p.source_width * right + w - 1) // w - x0,
        source_height=(p.source_height * bottom_cut + h - 1) // h - y0,
    )


_MASK_LIMIT = 16_384


def _erase_sixel(
    p: Placement, row: int, start: int, stop: int, *, whole: bool, rows: int = 1
) -> Placement | None:
    """Remove a rectangle of covered cells and trim empty edge bands."""
    r = p.rect
    left, right = max(start, r.col), min(stop, r.col + r.cols)
    top, bottom = max(row, r.row), min(row + rows, r.row + r.rows)
    if p.protocol != "sixel" or top >= bottom or left >= right:
        return p
    if whole or r.cols * r.rows > _MASK_LIMIT:
        return None
    band = ((1 << (right - left)) - 1) << (left - r.col)
    if right - left == r.cols:
        bits = ((1 << ((bottom - top) * r.cols)) - 1) << ((top - r.row) * r.cols)
    else:
        bits = 0
        for y in range(top, bottom):
            bits |= band << ((y - r.row) * r.cols)
    prior = (1 << (r.cols * r.rows)) - 1 if p.visible_mask is None else p.visible_mask
    mask = prior & ~bits
    if mask == prior:
        return p
    if not mask:
        return None
    partial = dataclasses.replace(p, visible_mask=mask)
    return _crop(partial, r.row, r.col, r.row, r.row + r.rows, r.col + r.cols)


def _move_rows(p: Placement, offset: int) -> Placement:
    if not offset:
        return p
    return dataclasses.replace(p, rect=p.rect._replace(row=p.rect.row + offset))


def _scroll_placement(
    p: Placement,
    area: Rect,
    *,
    origin: int,
    delta: int,
    archived: int,
    line_edit: bool,
    cols: int,
) -> Placement | None:
    """Map one placement across a scrolling rectangle in retained coordinates."""
    if p.virtual:
        return p
    r = p.rect
    y, end = r.row, r.row + r.rows
    top, bottom = area.row, area.row + area.rows
    left, right = area.col, area.col + area.cols
    if archived:
        if end <= origin or (top == origin and end <= bottom):
            return p
        if y >= bottom or (origin <= y and end <= top):
            return _move_rows(p, archived)
        if top > origin:
            if y < origin < end:
                return _crop(p, y, r.col, y, origin, cols)
            if top <= y and end <= top + archived:
                return _move_rows(p, origin - top)
            if y >= top + archived and end <= bottom:
                return p

    intersects = y < bottom and end > top and r.col < right and r.col + r.cols > left
    if not intersects:
        return p
    inside = top <= y and end <= bottom and left <= r.col and r.col + r.cols <= right
    if inside and (p.protocol == "sixel" or not line_edit):
        return _crop(
            p, y + delta + archived, r.col, top + archived, bottom + archived, cols
        )

    # A placement crossing the margins keeps its anchor. SIXEL loses the cells
    # edited inside the scrolling rectangle, including disjoint visible bands.
    offset = archived if y >= origin else 0
    if p.protocol == "sixel" and r.rows * r.cols <= _MASK_LIMIT:
        if archived and not offset:
            top, bottom = bottom, end
        remaining = _erase_sixel(p, top, left, right, whole=False, rows=bottom - top)
        return _move_rows(remaining, offset) if remaining is not None else None
    return _move_rows(p, offset)


def extract_png_dimensions(header: bytes) -> tuple[int, int] | None:
    """Read the declared width and height from a PNG signature and IHDR prefix."""
    if len(header) < 24 or not header.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    length, kind, width, height = struct.unpack_from(">I4sII", header, 8)
    if kind != b"IHDR" or length < 13 or not width or not height:
        return None
    return width, height


def scan_sixel_geometry(
    payload: bytes, *, max_dimension: int = 10_000
) -> tuple[int, int]:
    """Measure painted sixel bands and the last declared raster within a pixel bound."""
    if max_dimension < 0:
        msg = "SIXEL dimension bound must be nonnegative"
        raise ValueError(msg)

    def number(digits: bytes) -> int:
        significant = digits.lstrip(b"0")
        if len(significant) > len(str(max_dimension)):
            return max_dimension
        return min(max_dimension, int(significant or b"0"))

    x = y = painted_w = painted_h = raster_w = raster_h = 0
    for token in re.finditer(rb'["#][0-9;]*|![0-9]*[?-~]|[?-~$-]', payload):
        seq = token[0]
        code = seq[0]
        if code == ord('"'):
            fields = seq[1:].split(b";", 4)
            if len(fields) >= 4:
                raster_w, raster_h = number(fields[2]), number(fields[3])
        elif code == ord("$"):
            x = 0
        elif code == ord("-"):
            x = 0
            y = min(max_dimension, y + 6)
        elif code != ord("#"):
            repeated = max(1, number(seq[1:-1])) if code == ord("!") else 1
            x = min(max_dimension, x + repeated)
            painted_w = max(painted_w, x)
            painted_h = max(painted_h, min(max_dimension, y + 6))
    return max(raster_w, painted_w), max(raster_h, painted_h)


class _ImageLimitError(ValueError):
    """An inline image exceeded its decoded transfer budget."""


def _encoded_charge(data: bytes) -> int:
    """Count decoded octets described by a complete or partial base64 quartet."""
    digits = len(data) - int(data.endswith(b"=")) - int(data.endswith(b"=="))
    return max(0, digits) * 3 // 4


@dataclass(frozen=True, slots=True)
class _TransferBudget:
    """One upload shares the active byte pool with all other unfinished uploads."""

    limits: Limits
    other_bytes: int

    def available(self, limits: Limits) -> int:
        return min(
            limits.max_transfer_bytes,
            limits.max_active_transfer_bytes - self.other_bytes,
        )

    def measuring_ceiling(self) -> int:
        policy = self.limits
        return self.available(
            policy.sender if isinstance(policy, _ReplayLimits) else policy
        )

    def require(self, size: int) -> None:
        if size <= self.available(self.limits):
            return
        if isinstance(self.limits, _ReplayLimits) and size <= self.available(
            self.limits.sender
        ):
            self.limits._refuse(
                "max_transfer_bytes"
                if size > self.limits.max_transfer_bytes
                else "max_active_transfer_bytes"
            )
        msg = "graphics transfer budget"
        raise _ImageLimitError(msg)


def _expanded_prefix(data: bytes, ceiling: int) -> tuple[int, bytes]:
    """Measure available decompressed octets using a bounded scratch buffer."""
    stream = zlib.decompressobj()
    total = 0
    header = bytearray()
    while not stream.eof and total <= ceiling:
        output = stream.decompress(data, min(8192, ceiling + 1 - total))
        header.extend(output[: 33 - len(header)])
        total += len(output)
        data = stream.unconsumed_tail
        if not data and not output:
            break
    return total, bytes(header)


def _pending_charge(attrs: dict[str, str], data: bytes, ceiling: int) -> int:
    charge = _encoded_charge(data)
    compressed = attrs.get("o") == "z"
    if charge <= ceiling:
        try:
            png = _integer(attrs, "f", 32) == 100
            if not compressed and not png:
                return charge
            encoded = data if compressed else data[:44]
            complete = encoded[:-1] if len(encoded) % 4 == 1 else encoded
            header = base64.b64decode(
                complete + b"=" * (-len(complete) % 4), validate=True
            )
            if compressed:
                expanded, header = _expanded_prefix(header, ceiling)
                charge = max(charge, expanded)
            if png and len(header) >= 33:
                charge = max(charge, _png_layout(header).scanline_bytes)
        except (ValueError, zlib.error):
            # The final packet supplies the protocol error for an invalid image.
            pass

    return charge


def _inflate(
    data: bytes, limit: int, *, transfer: _TransferBudget | None = None
) -> bytes:
    stream = zlib.decompressobj()
    result = stream.decompress(data, max_length=limit + 1)
    if len(result) > limit or stream.unconsumed_tail:
        if transfer is not None and isinstance(transfer.limits, _ReplayLimits):
            size, _ = _expanded_prefix(data, transfer.measuring_ceiling())
            transfer.require(size)
        msg = "decoded image exceeds transfer budget"
        raise _ImageLimitError(msg)
    if not stream.eof:
        msg = "truncated zlib stream"
        raise ValueError(msg)
    if stream.unused_data:
        msg = "trailing compressed image"
        raise ValueError(msg)
    return result


def _paeth(left: int, above: int, diagonal: int) -> int:
    target = left + above - diagonal
    a, b, c = abs(target - left), abs(target - above), abs(target - diagonal)
    if a <= b and a <= c:
        return left
    return above if b <= c else diagonal


def _decode_scanlines(data: bytes, stride: int, channels: int, height: int) -> None:
    if len(data) != (stride + 1) * height:
        msg = "PNG raster length disagrees with IHDR"
        raise ValueError(msg)
    previous = bytes(stride)
    for start in range(0, len(data), stride + 1):
        method = data[start]
        if method > 4:
            msg = "unknown PNG row filter"
            raise ValueError(msg)
        row = bytearray(data[start + 1 : start + stride + 1])
        if method:
            for x, sample in enumerate(row):
                left = row[x - channels] if x >= channels else 0
                up = previous[x]
                diagonal = previous[x - channels] if x >= channels else 0
                if method == 1:
                    predictor = left
                elif method == 2:
                    predictor = up
                elif method == 3:
                    predictor = (left + up) // 2
                else:
                    predictor = _paeth(left, up, diagonal)
                row[x] = (sample + predictor) & 255
        previous = row


class _PngLayout(t.NamedTuple):
    width: int
    height: int
    channels: int

    @property
    def scanline_bytes(self) -> int:
        return (self.width * self.channels + 1) * self.height


def _png_layout(data: bytes) -> _PngLayout:
    if not data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") or len(data) < 33:
        msg = "PNG requires an IHDR"
        raise ValueError(msg)
    w, h, depth, color, compression, filtering, interlace = struct.unpack(
        ">IIBBBBB", data[16:29]
    )
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color, 0)
    if (
        not w
        or not h
        or depth != 8
        or not channels
        or compression
        or filtering
        or interlace
    ):
        msg = "unsupported PNG encoding"
        raise ValueError(msg)
    if zlib.crc32(data[12:29]) != int.from_bytes(data[29:33]):
        msg = "invalid PNG chunk checksum or length"
        raise ValueError(msg)
    return _PngLayout(w, h, channels)


def _png(data: bytes, budget: _TransferBudget) -> tuple[int, int, bool]:
    layout = _png_layout(data)
    w, h, channels = layout
    if not budget.limits._within("max_image_dimension", max(w, h)):
        msg = "image exceeds dimension limit"
        raise _ImageLimitError(msg)
    stride = w * channels
    size = layout.scanline_bytes
    budget.require(size)
    offset = 33
    pixels = bytearray()
    ended = False
    while offset < len(data):
        if len(data) - offset < 12 or ended:
            msg = "invalid PNG chunk boundary"
            raise ValueError(msg)
        length, kind = struct.unpack_from(">I4s", data, offset)
        stop = offset + 8 + length
        if stop + 4 > len(data) or zlib.crc32(
            data[offset + 4 : stop]
        ) != int.from_bytes(data[stop : stop + 4]):
            msg = "invalid PNG chunk checksum or length"
            raise ValueError(msg)
        if kind == b"IDAT":
            pixels.extend(data[offset + 8 : stop])
        elif kind == b"IEND":
            if length:
                msg = "invalid PNG IEND"
                raise ValueError(msg)
            ended = True
        elif kind == b"IHDR":
            msg = "duplicate PNG header"
            raise ValueError(msg)
        offset = stop + 4
    if len(data) == 33:
        return w, h, False
    if not ended or not pixels:
        msg = "PNG missing raster data or IEND"
        raise ValueError(msg)
    _decode_scanlines(_inflate(bytes(pixels), size), stride, channels, h)
    return w, h, True


_KITTY_IDENTIFIERS = ("i", "I", "p", "P", "Q")
_MAX_IDENTIFIER = (1 << 32) - 1


def _identifier(raw: str) -> int | None:
    """Return a bounded numeric ID, preserving absent and invalid fields."""
    if not raw:
        return 0
    if not raw.isascii() or not raw.isdecimal():
        return None
    digits = raw.lstrip("0")
    if len(digits) > 10:
        return None
    value = int(digits or "0")
    return value if value <= _MAX_IDENTIFIER else None


def _integer(control: dict[str, str], key: str, default: int = 0) -> int:
    val = control.get(key)
    if val is None:
        return default
    if key in _KITTY_IDENTIFIERS:
        parsed = _identifier(val)
        if parsed is None:
            msg = f"invalid uint32 {key}"
            raise ValueError(msg)
        return parsed
    if not re.fullmatch(r"-?[0-9]{1,10}", val):
        msg = f"invalid graphics integer {key}"
        raise ValueError(msg)
    return int(val)


def _image(
    control: dict[str, str], data: bytes, budget: _TransferBudget
) -> tuple[int, int, bool]:
    payload = base64.b64decode(data, validate=True)
    budget.require(len(payload))
    if compression := control.get("o"):
        if compression != "z":
            msg = "unsupported image compression"
            raise ValueError(msg)
        payload = _inflate(payload, budget.available(budget.limits), transfer=budget)
    fmt = _integer(control, "f", 32)
    if fmt == 100:
        return _png(payload, budget)
    w, h = _integer(control, "s"), _integer(control, "v")
    if fmt not in (24, 32) or min(w, h) <= 0:
        msg = "invalid inline RGB raster size"
        raise ValueError(msg)
    if not budget.limits._within("max_image_dimension", max(w, h)):
        msg = "image exceeds dimension limit"
        raise _ImageLimitError(msg)
    expected = w * h * (fmt // 8)
    if len(payload) != expected:
        msg = (
            "truncated raw payload"
            if len(payload) < expected
            else "trailing raw payload"
        )
        raise ValueError(msg)
    return w, h, True


__all__ = [
    "GraphicsProtocol",
    "Placement",
    "extract_png_dimensions",
    "scan_sixel_geometry",
]
