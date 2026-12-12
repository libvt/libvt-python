"""Malformed Kitty uploads are refused, and alternate-screen images crop at the top."""

from __future__ import annotations

import base64
import struct
import zlib

import pytest

import libvt as vt
from libvt.frame import CellPixels, Rect

CELLS = CellPixels(8, 16)


def packet(fields: bytes, payload: bytes = b"") -> bytes:
    """Wrap Kitty control fields and a base64 payload in an APC G command."""
    return b"\x1b_G" + fields + b";" + payload + b"\x1b\\"


def png_header(width: int, height: int) -> bytes:
    """Build a PNG signature and IHDR chunk with the given dimensions."""
    body = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    crc = struct.pack(">I", zlib.crc32(b"IHDR" + body))
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + body + crc


@pytest.mark.parametrize(
    ("fields", "payload"),
    [
        pytest.param(
            b"a=t,i=8,f=24,s=8,v=16",
            base64.b64encode(b"short"),
            id="truncated-raw-payload",
        ),
        pytest.param(
            b"a=t,i=8,f=100,o=z",
            base64.b64encode(zlib.compress(png_header(16, 32))[:-4]),
            id="truncated-zlib-stream",
        ),
    ],
)
def test_malformed_kitty_uploads_reply_einval_and_create_no_image(
    fields: bytes, payload: bytes
) -> None:
    """A short raw payload or cut zlib stream is refused and stores nothing."""
    term = vt.Terminal(rows=6, cols=10, cell_pixels=CELLS)
    term.feed(packet(fields, payload))
    assert b"EINVAL" in term.take_replies()
    term.feed(packet(b"a=p,i=8"))
    assert b"ENOENT" in term.take_replies()
    assert term.frame.graphics == ()


TALL = packet(b"a=T,f=24,s=8,v=80", base64.b64encode(b"\xff" * (8 * 80 * 3)))
SMALL = packet(b"a=T,f=24,s=16,v=32", base64.b64encode(b"\xaa" * (16 * 32 * 3)))
SIXEL = b'\x1bP0;1;0q"1;1;16;80#0!16~\x1b\\'


@pytest.mark.parametrize(
    ("setup", "resize_rows", "rect", "source_y", "source_height"),
    [
        pytest.param(
            b"\x1b[3;1H" + TALL, None, Rect(0, 0, 4, 1), 16, 64, id="tall-kitty"
        ),
        pytest.param(b"\x1b[3;1H" + SIXEL, None, Rect(0, 0, 3, 2), 32, 48, id="sixel"),
        pytest.param(
            b"\x1b[2;1H" + SMALL + b"\x1b[4;1H",
            2,
            Rect(0, 0, 1, 2),
            16,
            16,
            id="shrinking-resize",
        ),
    ],
)
def test_alternate_screen_graphics_crop_at_the_top_edge(
    setup: bytes, resize_rows: int | None, rect: Rect, source_y: int, source_height: int
) -> None:
    """Rows pushed off the top of the alternate screen crop the image, not move it."""
    term = vt.Terminal(rows=4, cols=10, cell_pixels=CELLS)
    term.feed(b"\x1b[?1049h" + setup)
    if resize_rows is not None:
        term.resize(rows=resize_rows, cols=10)
    (image,) = term.frame.graphics
    assert image.rect == rect
    assert (image.source_y, image.source_height) == (source_y, source_height)
    assert term.frame.viewport_row(image.rect.row) == 0
    assert term.frame.at_abs(image.rect.row).text == term.frame[0].text
