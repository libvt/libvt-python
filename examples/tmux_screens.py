"""Compare tmux pane and attached-client screens, then click after a resize."""

from __future__ import annotations

import argparse
import asyncio
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

from libvt.aio import open_pty
from libvt.contrib.tmux import (
    build_tmux_capture_command,
    parse_tmux_version,
    tmux_profile,
)
from libvt.input import MouseAction, MouseButton, MouseEvent
from libvt.profiles import XTERM_PROFILE
from libvt.style import AnsiColor

START = (12, 84)
RESIZED = (14, 68)
PIN = (2, 3)


def _guest(role: str) -> None:
    if sys.platform == "win32":
        msg = "The tmux example requires a POSIX terminal"
        raise NotImplementedError(msg)

    import tty

    if role == "archive":
        for number in range(32):
            sys.stdout.write(f"Ledger entry {number:02}\n")
        sys.stdout.write("ARCHIVE LIVE\n")
        sys.stdout.flush()
        sys.stdin.read()
        return

    tty.setraw(0)
    os.write(1, b"\x1b[?1000;1006hPicker READY\x1b[3;4H[Pin]")
    for label, edge, line in (("press", b"M", 5), ("release", b"m", 6)):
        packet = bytearray()
        while (byte := os.read(0, 1)) not in (b"M", b"m"):
            if not byte:
                msg = "Incomplete mouse report"
                raise EOFError(msg)
            packet.extend(byte)
        assert packet.startswith(b"\x1b[<") and byte == edge, bytes(packet)
        button, col, row = map(int, packet[3:].split(b";"))
        assert button == 0, button
        os.write(
            1, f"\x1b[{line};1HPicker {label} row={row - 1} col={col - 1}".encode()
        )
    key = os.read(0, 1)
    os.write(1, b"\x1b[7;1HPicker key " + key)
    sys.stdin.read()


async def _demo(binary: str, version: str, *, stale_origin: bool) -> None:
    env = dict(os.environ, TERM="xterm-256color")
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    profile = tmux_profile(version)

    with tempfile.TemporaryDirectory(prefix="vt-tmux-") as folder:
        socket = pathlib.Path(folder) / "s"
        server = [binary, "-u", "-S", str(socket), "-f", "/dev/null"]

        def tm(*args: str) -> str:
            return subprocess.check_output(
                [*server, *args],
                env=env,
                text=True,
                timeout=5,
            ).rstrip("\n")

        flags = tm("list-commands", "capture-pane").partition("[")[2].partition("]")[0]
        if "N" not in flags:
            msg = "This example requires a tmux build with capture-pane -N"
            raise RuntimeError(msg)

        def geometry(pane: str) -> tuple[int, int, int, int]:
            value = tm(
                "display-message",
                "-p",
                "-t",
                pane,
                "#{pane_top} #{pane_left} #{pane_height} #{pane_width}",
            )
            top, left, height, width = map(int, value.split())
            return top, left, height, width

        def capture(pane: str) -> tuple[str, ...]:
            bundle = build_tmux_capture_command(pane, tmux_version=version)
            return bundle.parse(tm(*bundle.argv), profile=profile).snapshot.lines

        guest = [sys.executable, "-u", str(pathlib.Path(__file__).resolve()), "--guest"]
        try:
            archive = tm(
                "new-session",
                "-d",
                "-s",
                "desk",
                "-x",
                str(START[1]),
                "-y",
                str(START[0]),
                "-P",
                "-F",
                "#{pane_id}",
                *guest,
                "archive",
            )
            tm("set", "-g", "status", "on")
            tm("set", "-g", "status-position", "top")
            tm("set", "-g", "mouse", "on")
            tm("set", "-g", "mode-style", "fg=yellow,bg=blue")
            picker = tm(
                "split-window",
                "-dh",
                "-t",
                archive,
                "-P",
                "-F",
                "#{pane_id}",
                *guest,
                "picker",
            )
            tm("select-pane", "-t", archive)
            async with open_pty(
                [*server, "attach-session", "-t", "=desk"],
                rows=START[0],
                cols=START[1],
                profile=XTERM_PROFILE,
                env=env,
            ) as client:
                await client.wait_for("ARCHIVE LIVE", timeout=6)
                await client.wait_for("Picker READY", timeout=6)

                # Compare the application grid with the rendered client.
                tm("copy-mode", "-t", archive)
                tm("send-keys", "-X", "-t", archive, "history-top")
                tm("send-keys", "-X", "-t", archive, "begin-selection")
                tm("send-keys", "-X", "-t", archive, "cursor-right")
                pane_y, pane_x, height, width = geometry(archive)
                # This example puts one status row above the window.
                client_y = 1 + pane_y
                rows = slice(client_y, client_y + height)
                cols = slice(pane_x, pane_x + width)
                ledger = tuple(f"Ledger entry {index:02}" for index in range(height))
                visible = await client.wait_for(
                    lambda snap: (
                        snap[client_y, pane_x].style.bg == AnsiColor.BLUE
                        and all(
                            row.startswith(label)
                            for row, label in zip(
                                snap[rows, cols].lines, ledger, strict=True
                            )
                        )
                    ),
                    timeout=6,
                )
                assert visible[client_y, pane_x].text == "L"
                assert visible[client_y, pane_x + 4].style.bg != AnsiColor.BLUE
                app = capture(archive)
                assert "ARCHIVE LIVE" in app and "Ledger entry 00" not in app
                sys.stdout.write(
                    "app pane: ARCHIVE LIVE\nattached copy mode: Ledger entry 00\n"
                )

                # Read the mode grid at the current scroll offset.
                if "M" in flags:
                    scroll = int(
                        tm("display-message", "-p", "-t", archive, "#{scroll_position}")
                    )
                    mode_rows = tm(
                        "capture-pane",
                        "-p",
                        "-M",
                        "-t",
                        archive,
                        "-S",
                        str(-scroll),
                        "-E",
                        str(height - 1 - scroll),
                    )
                    attached_rows = visible[rows, cols].lines
                    # Compare ledger labels before any copy-mode decorations.
                    label_width = len(ledger[0])
                    assert tuple(
                        row[:label_width] for row in mode_rows.splitlines()
                    ) == tuple(row[:label_width] for row in attached_rows)
                    sys.stdout.write("mode capture at scroll offset: Ledger entry 00\n")

                # Leave copy mode before sending application input.
                tm("send-keys", "-X", "-t", archive, "cancel")
                await client.wait_for("ARCHIVE LIVE", timeout=6)
                old_left = geometry(picker)[1]
                client.resize(rows=RESIZED[0], cols=RESIZED[1])
                deadline = asyncio.get_running_loop().time() + 6
                while True:
                    native = tm(
                        "list-clients",
                        "-F",
                        "#{client_height} #{client_width} "
                        "#{window_height} #{window_width}",
                    )
                    top, left, pane_rows, pane_cols = geometry(picker)
                    snap = client.terminal.committed
                    outer_row = 1 + top + PIN[0]
                    outer_col = left + PIN[1]
                    if (
                        native
                        == f"{RESIZED[0]} {RESIZED[1]} {RESIZED[0] - 1} {RESIZED[1]}"
                        and left != old_left
                        and (snap.rows, snap.cols) == RESIZED
                        and 0 <= PIN[0] < pane_rows
                        and 0 <= PIN[1] < pane_cols
                        and snap[outer_row, outer_col].text == "["
                    ):
                        break
                    if asyncio.get_running_loop().time() >= deadline:
                        msg = (
                            f"Client and picker did not settle after resize: {native!r}"
                        )
                        raise AssertionError(msg)
                    await asyncio.sleep(0.025)

                assert (
                    tm("display-message", "-p", "-t", "desk:", "#{pane_id}") == archive
                )
                if stale_origin:
                    outer_col = old_left + PIN[1]

                # MouseEvent accepts zero-based outer coordinates and encodes them.
                for edge in (MouseAction.PRESS, MouseAction.RELEASE):
                    client.send_event(
                        MouseEvent(MouseButton.LEFT, edge, outer_row, outer_col)
                    )
                receipt = await client.wait_for("Picker release", timeout=6)
                want = f"Picker release row={PIN[0]} col={PIN[1]}"
                actual = receipt[1 + top + 5, left : left + pane_cols].lines[0]
                assert actual == want, (
                    f"Picker reported {actual.removeprefix('Picker ')}, wanted {want}"
                )
                assert f"Picker press row={PIN[0]} col={PIN[1]}" in receipt.text
                assert (
                    tm("display-message", "-p", "-t", "desk:", "#{pane_id}") == picker
                )
                client.send_key("v")
                await client.wait_for("Picker key v", timeout=6)
                # The child has received both button edges and the key.
                sys.stdout.write(f"Picker received press, release and key at {PIN}\n")
        finally:
            await asyncio.to_thread(
                subprocess.run,
                [*server, "kill-server"],
                env=env,
                capture_output=True,
                timeout=5,
                check=False,
            )


def _main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tmux", default="tmux", help="tmux executable")
    parser.add_argument(
        "--stale-origin", action="store_true", help="Reuse the old pane origin"
    )
    parser.add_argument(
        "--guest", choices=("archive", "picker"), help=argparse.SUPPRESS
    )
    args = parser.parse_args()
    if args.guest:
        _guest(args.guest)
    else:
        binary = shutil.which(args.tmux)
        if binary is None:
            parser.error(f"Cannot find tmux executable {args.tmux!r}")
        version = subprocess.check_output([binary, "-V"], text=True, timeout=5).strip()
        if parse_tmux_version(version) < (3, 1):
            parser.error("The example requires tmux 3.1 or newer with capture-pane -N")
        asyncio.run(_demo(binary, version, stale_origin=args.stale_origin))


if __name__ == "__main__":
    _main()
