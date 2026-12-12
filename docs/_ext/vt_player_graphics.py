"""Clean-room build-time wire tap and PNG encoder for docs terminal graphics."""

from __future__ import annotations

import base64
import collections.abc
import colorsys
import contextlib
import struct
import typing as t
import zlib
from dataclasses import dataclass, field

from docs._ext.vt_player_schema import GraphicsBox
from libvt.graphics import Placement, extract_png_dimensions, scan_sixel_geometry
from libvt.parser import Params, Parser
from libvt.terminal import Terminal

_SIXEL_DEFAULT_PALETTE: t.Final[tuple[tuple[int, int, int], ...]] = (
    (0, 0, 0),
    (51, 51, 204),
    (204, 34, 34),
    (51, 204, 51),
    (204, 51, 204),
    (51, 204, 204),
    (204, 204, 51),
    (204, 204, 204),
    (102, 102, 102),
    (102, 102, 255),
    (255, 102, 102),
    (102, 255, 102),
    (255, 102, 255),
    (102, 255, 255),
    (255, 255, 102),
    (255, 255, 255),
)


@dataclass(frozen=True, slots=True)
class CapturedWire:
    """Raw Kitty ``APC G`` or ``SIXEL`` wire payload tapped during execution."""

    protocol: t.Literal["sixel", "kitty"]
    width_px: int
    height_px: int
    wire: str
    wire_format: int = 0
    wire_compressed: bool = False


class _GfxTapEffects:
    """Minimal ``Effects`` sink extracting Kitty ``APC G`` and ``SIXEL`` payloads."""

    __slots__ = ("kitty_uploads", "pending_chunks", "pending_ctrl", "sixel_payloads")

    def __init__(self) -> None:
        self.pending_ctrl: dict[str, str] | None = None
        self.pending_chunks: list[str] = []
        self.kitty_uploads: list[tuple[int, int, CapturedWire]] = []
        self.sixel_payloads: list[bytes] = []

    def on_print(self, text: str) -> None:
        pass

    def on_execute(self, byte: int) -> None:
        pass

    def on_esc(self, intermediates: str, final: str) -> None:
        pass

    def on_csi(
        self,
        prefix: str,
        params: Params,
        intermediates: str,
        final: str,
    ) -> None:
        pass

    def on_osc(self, code: int, data: bytes, terminator: bytes) -> None:
        pass

    def on_dcs(
        self,
        prefix: str,
        params: Params,
        intermediates: str,
        final: str,
        data: bytes,
    ) -> None:
        if not prefix and not intermediates and final == "q":
            self.sixel_payloads.append(data)

    def on_diagnostic(self, kind: str, offset: int, detail: str) -> None:
        pass

    def on_apc(self, data: bytes) -> None:
        if not data.startswith(b"G"):
            return
        body = data[1:]
        sep = body.find(b";")
        ctrl_bytes = body if sep == -1 else body[:sep]
        payload = b"" if sep == -1 else body[sep + 1 :]
        control: dict[str, str] = {}
        for pair in ctrl_bytes.decode("ascii", errors="ignore").split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                control[k] = v
        action = control.get("a")
        if action in ("d", "q", "p"):
            self.pending_ctrl = None
            self.pending_chunks.clear()
            return
        if self.pending_ctrl is None:
            merged = dict(control)
            self.pending_chunks = []
        else:
            merged = dict(self.pending_ctrl)
            for k, v in control.items():
                if k not in ("m", "q"):
                    merged.setdefault(k, v)
        chunk_b64 = payload.decode("ascii", errors="ignore")
        if chunk_b64:
            self.pending_chunks.append(chunk_b64)
        if control.get("m") == "1":
            self.pending_ctrl = merged
            return
        self.pending_ctrl = None
        full_b64 = "".join(self.pending_chunks)
        self.pending_chunks.clear()
        if not full_b64:
            return
        fmt = int(merged.get("f", "32") or 32)
        w_px = int(merged.get("s", "0") or 0)
        h_px = int(merged.get("v", "0") or 0)
        img_id = int(merged.get("i", "0") or 0)
        img_num = int(merged.get("I", "0") or 0)
        compressed = merged.get("o") == "z"
        self.kitty_uploads.append(
            (
                img_id,
                img_num,
                CapturedWire(
                    protocol="kitty",
                    width_px=w_px,
                    height_px=h_px,
                    wire=full_b64,
                    wire_format=fmt,
                    wire_compressed=compressed,
                ),
            )
        )


@dataclass(slots=True)
class _TapRegistry:
    parsers: dict[int, tuple[Parser, _GfxTapEffects]] = field(default_factory=dict)
    wires: dict[tuple[str, int], CapturedWire] = field(default_factory=dict)
    kitty_by_number: dict[int, CapturedWire] = field(default_factory=dict)
    cell_metrics: tuple[int, int] = (8, 16)
    sixel_seq: int = 0


@contextlib.contextmanager
def capture_graphics_wires() -> collections.abc.Generator[_TapRegistry]:
    """Tap ``Terminal.feed`` during example execution without altering ``libvt``."""
    reg = _TapRegistry()
    orig_feed = Terminal.feed

    def _wrapped_feed(
        self: Terminal,
        data: collections.abc.Buffer,
        /,
    ) -> None:
        raw = bytes(data)
        reg.cell_metrics = self.frame.cell_pixels or (8, 16)
        tid = id(self)
        pair = reg.parsers.get(tid)
        if pair is None:
            sink = _GfxTapEffects()
            pair = (Parser(), sink)
            reg.parsers[tid] = pair
        parser, sink = pair
        before_k = len(sink.kitty_uploads)
        before_s = len(sink.sixel_payloads)
        before_placements = {(p.protocol, p.image_id) for p in self.frame.graphics}
        parser.feed_to(raw, sink)
        orig_feed(self, data)
        after_placements = self.frame.graphics
        new_kitty_ids = [
            p.image_id
            for p in after_placements
            if p.protocol == "kitty" and ("kitty", p.image_id) not in before_placements
        ]
        new_sixel_ids = [
            p.image_id
            for p in after_placements
            if p.protocol == "sixel" and ("sixel", p.image_id) not in before_placements
        ]
        for idx, (explicit_id, explicit_num, wire_obj) in enumerate(
            sink.kitty_uploads[before_k:]
        ):
            if explicit_num > 0:
                reg.kitty_by_number[explicit_num] = wire_obj
            target_id = explicit_id
            if target_id <= 0 and idx < len(new_kitty_ids):
                target_id = new_kitty_ids[idx]
            if target_id > 0:
                reg.wires[("kitty", target_id)] = wire_obj
        for p in after_placements:
            if (
                p.protocol == "kitty"
                and ("kitty", p.image_id) not in reg.wires
                and len(new_kitty_ids) == 1
                and reg.kitty_by_number
            ):
                # Fallback resolution when a placement displays via I= image_number
                last_wire = next(reversed(reg.kitty_by_number.values()))
                reg.wires[("kitty", p.image_id)] = last_wire
        for idx, raw_sixel in enumerate(sink.sixel_payloads[before_s:]):
            reg.sixel_seq += 1
            target_id = (
                new_sixel_ids[idx]
                if idx < len(new_sixel_ids)
                else (1 << 31) + reg.sixel_seq
            )
            sw, sh = scan_sixel_geometry(raw_sixel)
            reg.wires[("sixel", target_id)] = CapturedWire(
                protocol="sixel",
                width_px=sw,
                height_px=sh,
                wire=raw_sixel.decode("latin1"),
            )

    Terminal.feed = _wrapped_feed  # type: ignore[method-assign]
    try:
        yield reg
    finally:
        Terminal.feed = orig_feed  # type: ignore[method-assign]


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
    return struct.pack(">I4s", len(payload), tag) + payload + struct.pack(">I", crc)


def encode_png_rgba(
    width: int,
    height: int,
    rgba: bytes | bytearray | memoryview,
) -> str:
    """Encode an ``RGBA`` pixel buffer into a ``data:image/png;base64,...`` URI."""
    if width <= 0 or height <= 0:
        return ""
    stride = width * 4
    mv = memoryview(rgba)
    if len(mv) != stride * height:
        return ""
    row_bytes = stride + 1
    scanlines = bytearray(row_bytes * height)
    for y in range(height):
        dst = y * row_bytes
        scanlines[dst] = 0
        scanlines[dst + 1 : dst + row_bytes] = mv[y * stride : (y + 1) * stride]
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(scanlines), level=9)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def _unfilter_png_to_rgba(raw_png: bytes) -> tuple[int, int, bytearray] | None:
    """Decode standard 8-bit non-interlaced PNG (color types 2, 6, 0, 4) to RGBA."""
    if len(raw_png) < 33 or raw_png[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos = 8
    width = 0
    height = 0
    bit_depth = 0
    color_type = -1
    interlace = 0
    idat_parts: list[bytes] = []
    while pos + 8 <= len(raw_png):
        length, ctype = struct.unpack(">I4s", raw_png[pos : pos + 8])
        end = pos + 8 + length
        if end + 4 > len(raw_png):
            return None
        payload = raw_png[pos + 8 : end]
        if ctype == b"IHDR":
            if length != 13:
                return None
            width, height, bit_depth, color_type, _, _, interlace = struct.unpack(
                ">IIBBBBB", payload
            )
        elif ctype == b"IDAT":
            idat_parts.append(payload)
        elif ctype == b"IEND":
            break
        pos = end + 4
    if (
        width <= 0
        or height <= 0
        or bit_depth != 8
        or interlace != 0
        or color_type not in (0, 2, 4, 6)
        or not idat_parts
    ):
        return None
    try:
        decomp = zlib.decompress(b"".join(idat_parts))
    except zlib.error:
        return None
    channels = {0: 1, 2: 3, 4: 2, 6: 4}[color_type]
    stride = width * channels
    if len(decomp) < (stride + 1) * height:
        return None
    prev = bytearray(stride)
    out = bytearray(width * height * 4)
    for y in range(height):
        row_off = y * (stride + 1)
        flt = decomp[row_off]
        cur = bytearray(decomp[row_off + 1 : row_off + 1 + stride])
        if flt == 1:
            for i in range(channels, stride):
                cur[i] = (cur[i] + cur[i - channels]) & 0xFF
        elif flt == 2:
            for i in range(stride):
                cur[i] = (cur[i] + prev[i]) & 0xFF
        elif flt == 3:
            for i in range(stride):
                left = cur[i - channels] if i >= channels else 0
                cur[i] = (cur[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif flt == 4:
            for i in range(stride):
                a = cur[i - channels] if i >= channels else 0
                b = prev[i]
                c = prev[i - channels] if i >= channels else 0
                p = a + b - c
                pa = abs(p - a)
                pb = abs(p - b)
                pc = abs(p - c)
                pr = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                cur[i] = (cur[i] + pr) & 0xFF
        elif flt != 0:
            return None
        prev = cur
        dst_base = y * width * 4
        if color_type == 6:
            out[dst_base : dst_base + width * 4] = cur
        elif color_type == 2:
            out[dst_base : dst_base + width * 4 : 4] = cur[0::3]
            out[dst_base + 1 : dst_base + width * 4 : 4] = cur[1::3]
            out[dst_base + 2 : dst_base + width * 4 : 4] = cur[2::3]
            out[dst_base + 3 : dst_base + width * 4 : 4] = b"\xff" * width
        elif color_type == 0:
            out[dst_base : dst_base + width * 4 : 4] = cur
            out[dst_base + 1 : dst_base + width * 4 : 4] = cur
            out[dst_base + 2 : dst_base + width * 4 : 4] = cur
            out[dst_base + 3 : dst_base + width * 4 : 4] = b"\xff" * width
        else:
            out[dst_base : dst_base + width * 4 : 4] = cur[0::2]
            out[dst_base + 1 : dst_base + width * 4 : 4] = cur[0::2]
            out[dst_base + 2 : dst_base + width * 4 : 4] = cur[0::2]
            out[dst_base + 3 : dst_base + width * 4 : 4] = cur[1::2]
    return width, height, out


def decode_kitty_to_rgba(
    wire_b64: str,
    *,
    width_px: int,
    height_px: int,
    fmt: int,
    compressed: bool,
) -> tuple[int, int, bytearray | None, bytes | None]:
    """Decode Kitty ``APC G`` wire bytes into RGBA buffer or passthrough PNG bytes."""
    if not wire_b64:
        return width_px, height_px, None, None
    try:
        raw = base64.b64decode(wire_b64.encode("ascii"), validate=False)
    except (ValueError, UnicodeEncodeError):
        return width_px, height_px, None, None
    if compressed:
        try:
            raw = zlib.decompress(raw)
        except zlib.error:
            return width_px, height_px, None, None
    if not raw:
        return width_px, height_px, None, None
    if fmt == 100:
        dims = extract_png_dimensions(raw[:24])
        if dims is None:
            return width_px, height_px, None, None
        w_out = dims[0] if dims[0] > 0 else width_px
        h_out = dims[1] if dims[1] > 0 else height_px
        unfiltered = _unfilter_png_to_rgba(raw)
        rgba_buf = unfiltered[2] if unfiltered is not None else None
        return w_out, h_out, rgba_buf, raw
    if width_px <= 0 or height_px <= 0 or fmt not in (8, 24, 32):
        return width_px, height_px, None, None
    bpp = 4 if fmt == 32 else (3 if fmt == 24 else 1)
    expected = width_px * height_px * bpp
    if len(raw) < expected:
        return width_px, height_px, None, None
    if fmt == 32:
        return width_px, height_px, bytearray(raw[:expected]), None
    px_count = width_px * height_px
    buf = bytearray(px_count * 4)
    src = raw[:expected]
    if fmt == 24:
        buf[0::4] = src[0::3]
        buf[1::4] = src[1::3]
        buf[2::4] = src[2::3]
    else:
        buf[0::4] = src
        buf[1::4] = src
        buf[2::4] = src
    buf[3::4] = b"\xff" * px_count
    return width_px, height_px, buf, None


def decode_sixel_to_rgba(
    payload: bytes,
    *,
    max_dimension: int = 10_000,
) -> tuple[int, int, bytearray | None]:
    """Decode a ``SIXEL`` DCS payload into ``(width_px, height_px, rgba)``."""
    w_px, h_px = scan_sixel_geometry(payload, max_dimension=max_dimension)
    if w_px <= 0 or h_px <= 0:
        return 0, 0, None
    rgba = bytearray(w_px * h_px * 4)
    palette: dict[int, tuple[int, int, int]] = dict(enumerate(_SIXEL_DEFAULT_PALETTE))
    cur_color = 0
    cur_x = 0
    cur_y = 0
    n = len(payload)
    idx = 0

    def _plot_columns(bits: int, count: int) -> None:
        if bits == 0 or cur_x >= w_px or cur_y >= h_px or count <= 0:
            return
        x_end = min(w_px, cur_x + count)
        if x_end <= cur_x:
            return
        r, g, b = palette.get(cur_color, (226, 232, 240))
        active_rows = [
            cur_y + bit_i
            for bit_i in range(6)
            if ((bits >> bit_i) & 1) and 0 <= cur_y + bit_i < h_px
        ]
        for py in active_rows:
            row_base = py * w_px
            for px_x in range(cur_x, x_end):
                off = (row_base + px_x) * 4
                rgba[off] = r
                rgba[off + 1] = g
                rgba[off + 2] = b
                rgba[off + 3] = 255

    while idx < n:
        ch = payload[idx]
        if 0x3F <= ch <= 0x7E:
            _plot_columns(ch - 0x3F, 1)
            cur_x = min(max_dimension, cur_x + 1)
            idx += 1
        elif ch == 0x21:
            idx += 1
            rep = 0
            has_digits = False
            while idx < n and 0x30 <= payload[idx] <= 0x39:
                has_digits = True
                rep = min(max_dimension, rep * 10 + (payload[idx] - 0x30))
                idx += 1
            if idx < n and 0x3F <= payload[idx] <= 0x7E:
                count = max(1, rep) if has_digits else 1
                _plot_columns(payload[idx] - 0x3F, count)
                cur_x = min(max_dimension, cur_x + count)
                idx += 1
        elif ch == 0x22:
            idx += 1
            while idx < n and (0x30 <= payload[idx] <= 0x39 or payload[idx] == 0x3B):
                idx += 1
        elif ch == 0x23:
            idx += 1
            nums: list[int] = []
            cur_num = 0
            has_num = False
            while idx < n and (0x30 <= payload[idx] <= 0x39 or payload[idx] == 0x3B):
                if payload[idx] == 0x3B:
                    nums.append(cur_num)
                    cur_num = 0
                    has_num = False
                else:
                    cur_num = cur_num * 10 + (payload[idx] - 0x30)
                    has_num = True
                idx += 1
            if has_num or nums:
                nums.append(cur_num)
            if nums:
                cur_color = nums[0]
                if len(nums) >= 5 and nums[1] == 2:
                    palette[cur_color] = (
                        min(255, max(0, (nums[2] * 255 + 50) // 100)),
                        min(255, max(0, (nums[3] * 255 + 50) // 100)),
                        min(255, max(0, (nums[4] * 255 + 50) // 100)),
                    )
                elif len(nums) >= 5 and nums[1] == 1:
                    rf, gf, bf = colorsys.hls_to_rgb(
                        ((nums[2] + 240) % 360) / 360.0,
                        max(0, min(100, nums[3])) / 100.0,
                        max(0, min(100, nums[4])) / 100.0,
                    )
                    palette[cur_color] = (
                        round(rf * 255),
                        round(gf * 255),
                        round(bf * 255),
                    )
        elif ch == 0x24:
            cur_x = 0
            idx += 1
        elif ch == 0x2D:
            cur_x = 0
            cur_y = min(max_dimension, cur_y + 6)
            idx += 1
        else:
            idx += 1

    return w_px, h_px, rgba


def _crop_and_mask_rgba(
    w_px: int,
    h_px: int,
    rgba: bytearray,
    *,
    source_x: int,
    source_y: int,
    source_width: int,
    source_height: int,
    rows: int,
    cols: int,
    visible_mask: int | None,
) -> tuple[int, int, bytearray]:
    """Crop source rect ``(source_x, source_y, source_width, source_height)`` + mask."""
    sx = max(0, min(w_px, source_x))
    sy = max(0, min(h_px, source_y))
    sw = w_px - sx if source_width <= 0 else max(0, min(w_px - sx, source_width))
    sh = h_px - sy if source_height <= 0 else max(0, min(h_px - sy, source_height))
    if sw <= 0 or sh <= 0:
        return 0, 0, bytearray()

    if sx == 0 and sy == 0 and sw == w_px and sh == h_px:
        cropped = bytearray(rgba)
    else:
        cropped = bytearray(sw * sh * 4)
        src_stride = w_px * 4
        dst_stride = sw * 4
        src_x_off = sx * 4
        for y in range(sh):
            s_off = (sy + y) * src_stride + src_x_off
            d_off = y * dst_stride
            cropped[d_off : d_off + dst_stride] = rgba[s_off : s_off + dst_stride]

    if visible_mask is not None and rows > 0 and cols > 0:
        for rr in range(rows):
            py0 = (rr * sh) // rows
            py1 = ((rr + 1) * sh) // rows
            for cc in range(cols):
                if (visible_mask >> (rr * cols + cc)) & 1:
                    continue
                px0 = (cc * sw) // cols
                px1 = ((cc + 1) * sw) // cols
                for py in range(py0, py1):
                    row_base = py * sw
                    for px_x in range(px0, px1):
                        off = (row_base + px_x) * 4
                        cropped[off : off + 4] = b"\x00\x00\x00\x00"

    return sw, sh, cropped


def render_wire_png_data_uri(
    captured: CapturedWire,
    *,
    source_x: int = 0,
    source_y: int = 0,
    source_width: int = 0,
    source_height: int = 0,
    rows: int = 0,
    cols: int = 0,
    visible_mask: int | None = None,
) -> tuple[str, int, int]:
    """Decode *captured* wire bytes with optional source crop and mask into PNG URI."""
    needs_transform = (
        source_x > 0
        or source_y > 0
        or source_width > 0
        or source_height > 0
        or visible_mask is not None
    )
    if captured.protocol == "kitty":
        w_px, h_px, rgba, passthrough_png = decode_kitty_to_rgba(
            captured.wire,
            width_px=captured.width_px,
            height_px=captured.height_px,
            fmt=captured.wire_format,
            compressed=captured.wire_compressed,
        )
        if passthrough_png is not None and (not needs_transform or rgba is None):
            return (
                "data:image/png;base64,"
                + base64.b64encode(passthrough_png).decode("ascii"),
                w_px,
                h_px,
            )
    else:
        w_px, h_px, rgba = decode_sixel_to_rgba(captured.wire.encode("latin1"))

    if rgba is None or w_px <= 0 or h_px <= 0:
        return "", w_px, h_px

    if needs_transform:
        w_px, h_px, rgba = _crop_and_mask_rgba(
            w_px,
            h_px,
            rgba,
            source_x=source_x,
            source_y=source_y,
            source_width=source_width,
            source_height=source_height,
            rows=rows,
            cols=cols,
            visible_mask=visible_mask,
        )
        if w_px <= 0 or h_px <= 0:
            return "", 0, 0

    return encode_png_rgba(w_px, h_px, rgba), w_px, h_px


def normalize_graphics(
    raw: object,
    *,
    tap_registry: _TapRegistry | None = None,
) -> tuple[GraphicsBox, ...]:
    """Normalize ``ImagePlacement`` objects or dicts into Schema v1 boxes."""
    if not raw:
        return ()
    wires = tap_registry.wires if tap_registry is not None else {}
    cw, ch = tap_registry.cell_metrics if tap_registry is not None else (8, 16)
    decoded_cache: dict[tuple[object, ...], tuple[str, int, int]] = {}
    out: list[GraphicsBox] = []
    for idx, item in enumerate(t.cast("t.Iterable[object]", raw), start=1):
        if isinstance(item, GraphicsBox):
            out.append(item)
        elif isinstance(item, dict):
            proto = str(item.get("protocol", "kitty"))
            lit_proto: t.Literal["sixel", "kitty"] = (
                "sixel" if proto == "sixel" else "kitty"
            )
            w_px = int(item.get("widthPx", 0))
            h_px = int(item.get("heightPx", 0))
            data_uri = str(item.get("imageDataUri", item.get("image_data_uri", "")))
            if not data_uri and item.get("wire"):
                data_uri, w_px, h_px = render_wire_png_data_uri(
                    CapturedWire(
                        protocol=lit_proto,
                        width_px=w_px,
                        height_px=h_px,
                        wire=str(item["wire"]),
                        wire_format=int(item.get("wireFormat", 0)),
                        wire_compressed=bool(item.get("wireCompressed", False)),
                    )
                )
            out.append(
                GraphicsBox(
                    placement_id=int(item.get("id", idx)),
                    protocol=lit_proto,
                    row=int(item.get("row", 0)),
                    col=int(item.get("col", 0)),
                    rows=int(item.get("rows", 1)),
                    cols=int(item.get("cols", 1)),
                    label=str(item.get("label", "")),
                    z_index=int(item.get("zIndex", 0)),
                    width_px=w_px,
                    height_px=h_px,
                    offset_x_pct=float(item.get("offsetXPct", 0.0)),
                    offset_y_pct=float(item.get("offsetYPct", 0.0)),
                    image_data_uri=data_uri,
                )
            )
        else:
            proto_attr = getattr(getattr(item, "protocol", None), "value", None)
            if proto_attr is None:
                proto_attr = str(getattr(item, "protocol", "kitty")).lower()
            lit_proto = "sixel" if "sixel" in str(proto_attr) else "kitty"
            image_id = int(getattr(item, "image_id", idx))
            rect = item.rect if isinstance(item, Placement) else None
            p_rows = rect.rows if rect else int(getattr(item, "rows", 1))
            p_cols = rect.cols if rect else int(getattr(item, "cols", 1))
            sx = int(getattr(item, "source_x", 0))
            sy = int(getattr(item, "source_y", 0))
            sw = int(getattr(item, "source_width", 0))
            sh = int(getattr(item, "source_height", 0))
            vis_mask = getattr(item, "visible_mask", None)
            off_x_px = int(getattr(item, "cell_offset_x", 0))
            off_y_px = int(getattr(item, "cell_offset_y", 0))
            box_w_px = max(1, p_cols * cw)
            box_h_px = max(1, p_rows * ch)
            off_x_pct = round((off_x_px / box_w_px) * 100.0, 4) if off_x_px else 0.0
            off_y_pct = round((off_y_px / box_h_px) * 100.0, 4) if off_y_px else 0.0
            key = (lit_proto, image_id)
            captured = wires.get(key)
            data_uri = ""
            w_px = 0
            h_px = 0
            if captured is not None:
                cache_key = (
                    lit_proto,
                    image_id,
                    sx,
                    sy,
                    sw,
                    sh,
                    p_rows,
                    p_cols,
                    vis_mask,
                )
                cached_dec = decoded_cache.get(cache_key)
                if cached_dec is None:
                    cached_dec = render_wire_png_data_uri(
                        captured,
                        source_x=sx,
                        source_y=sy,
                        source_width=sw,
                        source_height=sh,
                        rows=p_rows,
                        cols=p_cols,
                        visible_mask=t.cast("int | None", vis_mask),
                    )
                    decoded_cache[cache_key] = cached_dec
                data_uri, w_px, h_px = cached_dec
            out.append(
                GraphicsBox(
                    placement_id=int(getattr(item, "placement_id", idx)),
                    protocol=lit_proto,
                    row=rect.row if rect else int(getattr(item, "abs_row", 0)),
                    col=rect.col if rect else int(getattr(item, "col", 0)),
                    rows=p_rows,
                    cols=p_cols,
                    label=f"#{image_id} {lit_proto.upper()}",
                    z_index=int(getattr(item, "z_index", 0)),
                    width_px=w_px,
                    height_px=h_px,
                    offset_x_pct=off_x_pct,
                    offset_y_pct=off_y_pct,
                    image_data_uri=data_uri,
                )
            )
    return tuple(out)
