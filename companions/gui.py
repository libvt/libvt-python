"""A Tk terminal view backed by a live child. The smoke check captures X11 pixels."""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import ctypes.util
import json
import os
import pathlib
import shutil
import struct
import subprocess
import sys
import tkinter as tk
import zlib
from tkinter import font as tkfont

import libvt
from libvt.backends import PosixPty

CW, CH = 12, 23
WORKER = r"""
import os
os.write(1,"\x1b[1;32m界A\x1b[0m ready\r\n".encode())
while (key:=os.read(0,1)):
    if key==b"!":break
    size=os.get_terminal_size()
    os.write(1,b"\r\nACK "+key+f" {size.columns}x{size.lines}".encode())
"""


def _font_from_file(path: pathlib.Path) -> str:
    """Register an installed font only in this process."""
    query = shutil.which("fc-query")
    library = ctypes.util.find_library("fontconfig")
    if not query or not library:
        msg = "loading a font file requires Fontconfig and fc-query"
        raise RuntimeError(msg)
    details = subprocess.run(
        [query, "--format=%{family[0]}\t%{charset}\n", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    for face in details.stdout.splitlines():
        family, _, charset = face.partition("\t")
        for element in charset.split():
            low, _, high = element.partition("-")
            if int(low, 16) <= ord("界") <= int(high or low, 16):
                config = ctypes.CDLL(library)
                register = config.FcConfigAppFontAddFile
                register.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
                register.restype = ctypes.c_int
                if register(None, os.fsencode(path)):
                    return family
                break
    msg = f"font {path} could not supply U+754C (界)"
    raise ValueError(msg)


def _choose_font(root: tk.Tk, path: pathlib.Path | None) -> str:
    if path is not None:
        return _font_from_file(path)
    listing = shutil.which("fc-list")
    if listing:
        faces = subprocess.run(
            [listing, "--format=%{family[0]}\n", ":charset=754c"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout.splitlines()
        if faces:
            return min(faces, key=lambda name: ("mono" not in name.lower(), name))
    if root.tk.call("tk", "windowingsystem") == "x11":
        # WSLg can use existing host fonts without copying them into the distribution.
        for filename in ("msgothic.ttc", "msyh.ttc", "simsun.ttc"):
            host_font = pathlib.Path("/mnt/c/Windows/Fonts") / filename
            if host_font.is_file():
                return _font_from_file(host_font)
    else:
        native_fonts = set(tkfont.families(root))
        for family in ("MS Gothic", "Microsoft YaHei", "PingFang SC", "Hiragino Sans"):
            if family in native_fonts:
                return family
    msg = (
        "The demo needs a font containing U+754C (界). "
        "Install a CJK font or pass --font-file /path/to/font.ttc."
    )
    raise RuntimeError(msg)


def _pixels(canvas: tk.Canvas, x: int, y: int, w: int, h: int) -> bytes:
    library = ctypes.util.find_library("X11")
    if library is None:
        msg = "pixel capture requires libX11"
        raise RuntimeError(msg)
    lib = ctypes.CDLL(library)
    ptr = ctypes.c_void_p
    ul = ctypes.c_ulong
    integer = ctypes.c_int
    lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    lib.XOpenDisplay.restype = ptr
    lib.XCloseDisplay.argtypes = [ptr]
    lib.XGetImage.argtypes = [
        ptr,
        ul,
        integer,
        integer,
        ctypes.c_uint,
        ctypes.c_uint,
        ul,
        integer,
    ]
    lib.XGetImage.restype = ptr
    lib.XGetPixel.argtypes = [ptr, integer, integer]
    lib.XGetPixel.restype = ul
    lib.XDestroyImage.argtypes = [ptr]
    display = lib.XOpenDisplay(None)
    if not display:
        msg = "an X11 display is required for pixel capture"
        raise RuntimeError(msg)
    try:
        image = lib.XGetImage(display, canvas.winfo_id(), x, y, w, h, ul(-1).value, 2)
        if not image:
            msg = "could not capture mapped Tk drawable"
            raise RuntimeError(msg)
        try:
            buf = bytearray()
            for row in range(h):
                for col in range(w):
                    rgb = int(lib.XGetPixel(image, col, row)) & 0xFFFFFF
                    buf.extend(rgb.to_bytes(3, "big"))
            return bytes(buf)
        finally:
            lib.XDestroyImage(image)
    finally:
        lib.XCloseDisplay(display)


def _green_ink(data: bytes) -> set[int]:
    return {
        i for i in range(0, len(data), 3) if data[i + 1] > max(data[i], data[i + 2])
    }


def snapshot(canvas: tk.Canvas, path: pathlib.Path) -> tuple[int, int, int]:
    """Write the mapped X11 canvas to a losslessly encoded PNG."""
    w, h = canvas.winfo_width(), canvas.winfo_height()
    data = _pixels(canvas, 0, 0, w, h)

    def chunk(name: bytes, body: bytes) -> bytes:
        return (
            struct.pack(">I", len(body))
            + name
            + body
            + struct.pack(">I", zlib.crc32(name + body))
        )

    stride = 3 * w
    scanlines = b"".join(
        b"\0" + data[i : i + stride] for i in range(0, len(data), stride)
    )
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(scanlines))
        + chunk(b"IEND", b"")
    )
    colors = len({data[i : i + 3] for i in range(0, len(data), 3)})
    return w, h, colors


def _verify_rendered_cells(canvas: tk.Canvas, frame: libvt.Frame) -> tuple[int, int]:
    wide = canvas.find_withtag("glyph-0-0")[0]
    ink = _green_ink(_pixels(canvas, 0, 0, 2 * CW, CH))
    narrow = _green_ink(_pixels(canvas, 2 * CW, 0, CW, CH))
    canvas.itemconfigure(wide, text="\u0378")
    canvas.update()
    missing = _green_ink(_pixels(canvas, 0, 0, 2 * CW, CH))
    canvas.itemconfigure(wide, text="界")
    canvas.update()
    if not ink or ink == missing:
        msg = "the mapped wide cell contains a missing glyph; supply a CJK font"
        raise AssertionError(msg)
    if not narrow or frame[0, 2].text != "A" or not frame[0, 2].style.bold:
        msg = "the styled narrow glyph did not render"
        raise AssertionError(msg)
    if frame.cursor is None or not frame.cursor.visible:
        msg = "expected a visible cursor after the child acknowledgment"
        raise AssertionError(msg)
    row, col = frame.cursor.position
    if _pixels(canvas, col * CW, row * CH, 1, 1) != b"\xff\xff\xff":
        msg = "the cursor outline is missing from the mapped canvas"
        raise AssertionError(msg)
    return len(ink), len(narrow)


def main() -> None:
    """Run an interactive terminal or verify its mapped display and child."""
    p = argparse.ArgumentParser()
    p.add_argument("--smoke", type=pathlib.Path)
    p.add_argument("--font-file", type=pathlib.Path, help="an installed CJK font file")
    args = p.parse_args()
    root = tk.Tk()
    root.title("Published Frame terminal")
    try:
        family = _choose_font(root, args.font_file)
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as error:
        root.destroy()
        p.exit(2, f"{p.prog}: {error}\n")
    fonts = {
        bold: tkfont.Font(
            root, family=family, size=12, weight="bold" if bold else "normal"
        )
        for bold in (False, True)
    }
    face = fonts[True]
    resolved = face.actual("family")
    tk_version = root.tk.call("package", "provide", "Tk")
    if face.measure("界") <= 0:
        root.destroy()
        p.exit(
            2,
            f"{p.prog}: Tk {tk_version} selected {resolved!r} for {family!r} "
            "and measured U+754C at zero pixels. On X11 use an Xft-enabled Tk "
            "that can open the selected CJK font.\n",
        )
    canvas = tk.Canvas(
        root, width=24 * CW, height=6 * CH, background="#000000", highlightthickness=0
    )
    canvas.pack(fill="both", expand=True)
    root.update()
    root.focus_force()
    with libvt.spawn(
        [sys.executable, "-u", "-c", WORKER],
        rows=6,
        cols=24,
        backend=PosixPty(mode="raw"),
    ) as proc:
        view = proc.open_view()
        baseline = None
        drawn = None

        def draw() -> None:
            nonlocal baseline, drawn
            result = view.changes_since(baseline)
            f = result.frame
            if result.full_repaint or result.spans or result.cursor_changed:
                canvas.delete("all")
                for y, row in enumerate(f.grid):
                    for x, c in enumerate(row):
                        if not c.width:
                            continue
                        fg, bg = f.appearance.colors(c)

                        canvas.create_rectangle(
                            x * CW,
                            y * CH,
                            (x + c.width) * CW,
                            (y + 1) * CH,
                            outline="",
                            fill="#{:02x}{:02x}{:02x}".format(*bg),
                        )
                        if c.written:
                            canvas.create_text(
                                x * CW,
                                y * CH,
                                anchor="nw",
                                text=c.text,
                                fill="#{:02x}{:02x}{:02x}".format(*fg),
                                font=fonts[c.style.bold],
                                tags=(f"glyph-{y}-{x}",),
                            )
                if f.cursor and f.cursor.visible:
                    y, x = f.cursor.position
                    canvas.create_rectangle(
                        x * CW,
                        y * CH,
                        (x + 1) * CW - 1,
                        (y + 1) * CH - 1,
                        outline="#ffffff",
                        tags=("cursor",),
                    )
            baseline = f.revision
            drawn = f

        def key(event: tk.Event) -> None:
            if event.char:
                proc.send_text(event.char)

        def resize(event: tk.Event) -> None:
            rows = max(1, event.height // CH)
            cols = max(1, event.width // CW)
            if proc.host_size != (rows, cols):
                proc.resize(rows=rows, cols=cols)

        root.bind("<KeyPress>", key)
        canvas.bind("<Configure>", resize)
        proc.wait_for("ready", timeout=5)
        draw()
        root.update()
        if args.smoke:
            root.geometry(f"{30 * CW}x{8 * CH}")
            root.update()
            assert proc.host_size == (8, 30)
            root.event_generate("<KeyPress-k>")
            root.update()
            frame = proc.wait_for("ACK k 30x8", timeout=5)
            draw()
            root.update()
            assert drawn is not None
            assert (
                drawn[0, 0].width == 2
                and drawn[0, 0].style.bold
                and canvas.find_withtag("cursor")
            )
            wide_ink, narrow_ink = _verify_rendered_cells(canvas, drawn)
            w, h, n = snapshot(canvas, args.smoke)
            sys.stdout.write(
                json.dumps(
                    {
                        "grid": frame.size,
                        "key": "k",
                        "ack": "ACK k 30x8",
                        "screenshot_pixels": [w, h],
                        "colors": n,
                        "font": family,
                        "resolved_font": resolved,
                        "tk_version": tk_version,
                        "wide_glyph_ink_pixels": wide_ink,
                        "styled_A_ink_pixels": narrow_ink,
                        "renderer": root.tk.call("tk", "windowingsystem"),
                    }
                )
                + "\n"
            )
        else:

            def tick() -> None:
                draw()
                root.after(32, tick)

            tick()
            root.mainloop()
        proc.send_text("!")
        proc.wait_exit(timeout=4)
    with contextlib.suppress(tk.TclError):
        root.destroy()


if __name__ == "__main__":
    main()
