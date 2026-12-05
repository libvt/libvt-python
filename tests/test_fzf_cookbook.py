"""Drive fzf through its terminal and inspect its separate selection output."""

from __future__ import annotations

import asyncio
import os
import pathlib
import shutil
import sys

import pytest

from libvt.aio import open_pty
from libvt.testing import assert_screen


@pytest.fixture(scope="module", autouse=True)
def available_pty() -> None:
    """Skip the picker if the host cannot allocate a terminal."""
    if sys.platform == "win32":
        pytest.skip("requires a POSIX terminal")

    import pty

    try:
        master, slave = pty.openpty()
    except OSError as error:
        pytest.skip(f"cannot allocate a POSIX terminal: {error}")
    os.close(master)
    os.close(slave)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "status", "output"),
    [
        ("enter", 0, b"Cedar / invoice\n"),
        ("escape", 130, b""),
        ("ctrl+c", 130, b""),
    ],
)
async def test_select_or_cancel(
    tmp_path: pathlib.Path, key: str, status: int, output: bytes
) -> None:
    """Follow the pointer to an invoice, then check what fzf returned."""
    fzf = shutil.which("fzf")
    if fzf is None:
        pytest.skip("install fzf to run the picker example")
    (tmp_path / "jobs").write_text(
        "Birch / crate\nCedar / manifest\nCedar / invoice\n", encoding="ascii"
    )
    command = (
        "printf 'primary-before\\n' >/dev/tty; "
        'exec "$1" --sync --no-sort --layout=reverse --pointer=+ <jobs >choice'
    )
    argv = ["/bin/sh", "-c", command, "sh", str(pathlib.Path(fzf).absolute())]
    env = {"HOME": str(tmp_path), "TMPDIR": str(tmp_path), "TERM": "xterm-256color"}
    async with open_pty(argv, rows=8, cols=40, cwd=tmp_path, env=env) as picker:
        await picker.wait_for("Birch / crate", timeout=5)
        picker.paste("cedar")
        await picker.wait_for(
            lambda s: "Cedar / invoice" in s.text and "Birch / crate" not in s.text,
            timeout=5,
        )
        picker.send_key("down")
        highlighted = await picker.wait_for(
            lambda s: any(
                row.startswith("+") and "Cedar / invoice" in row for row in s.lines
            ),
            timeout=5,
        )
        assert highlighted.active_is_alt is True
        assert highlighted.lines[0].rstrip() == "> cedar"
        assert (highlighted.cursor.row, highlighted.cursor.col) == (0, 7)
        assert any(
            "Cedar / manifest" in row and not row.startswith("+")
            for row in highlighted.lines
        )
        picker.send_key(key)
        assert await asyncio.wait_for(picker.process.wait(), timeout=5) == status
    final = picker.terminal.committed
    assert final.active_is_alt is False
    assert_screen(final, ["primary-before"])
    assert (tmp_path / "choice").read_bytes() == output


test_select_or_cancel = pytest.mark.integration(test_select_or_cancel)

_PYTHON_PICKER = r"""
import os, sys, termios, tty

items = [line.rstrip("\r\n") for line in sys.stdin if line.strip()]
tty_fd = os.open("/dev/tty", os.O_RDWR)
old = termios.tcgetattr(tty_fd)
query = ""
selected = 0

def filtered() -> list[str]:
    q = query.lower()
    return [item for item in items if q in item.lower()]

def draw() -> None:
    shown = filtered()
    lines = [f"> {query}", f"  {len(shown)}/{len(items)}"]
    for idx, item in enumerate(shown):
        prefix = "+ " if idx == selected else "  "
        lines.append(f"{prefix}{item}")
    frame = (
        "\x1b[?2026h\x1b[2J\x1b[H"
        + "\r\n".join(lines)
        + f"\x1b[1;{len(query) + 3}H\x1b[?2026l"
    )
    os.write(tty_fd, frame.encode("utf-8"))

code = 130
try:
    tty.setraw(tty_fd)
    os.write(tty_fd, b"\x1b[?1049h\x1b[?2004h")
    draw()
    while True:
        # Handle bare Escape without blocking when no trailing CSI bytes arrive.
        ch = os.read(tty_fd, 1)
        if ch == b"\r" or ch == b"\n":
            shown = filtered()
            if shown:
                sys.stdout.write(shown[selected] + "\n")
                sys.stdout.flush()
            code = 0
            break
        if ch == b"\x03":
            code = 130
            break
        if ch == b"\x1b":
            import select
            if not select.select([tty_fd], [], [], 0.05)[0]:
                code = 130
                break
            seq = os.read(tty_fd, 2)
            if seq == b"[B":
                shown = filtered()
                if selected + 1 < len(shown):
                    selected += 1
            elif seq == b"[2":
                buf = bytearray(b"\x1b[2")
                while not buf.endswith(b"\x1b[201~"):
                    buf.extend(os.read(tty_fd, 1))
                query += buf[6:-6].decode("utf-8")
                selected = 0
            draw()
finally:
    os.write(tty_fd, b"\x1b[?2004l\x1b[?1049l")
    termios.tcsetattr(tty_fd, termios.TCSADRAIN, old)
    os.close(tty_fd)
sys.exit(code)
"""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "status", "output"),
    [
        ("enter", 0, b"Cedar / invoice\n"),
        ("escape", 130, b""),
        ("ctrl+c", 130, b""),
    ],
)
async def test_tty_picker_protocol_select_and_cancel(
    tmp_path: pathlib.Path, key: str, status: int, output: bytes
) -> None:
    """Exercise stdin/TTY/stdout separation, ?1049, and ?2026 on every POSIX host."""
    (tmp_path / "jobs").write_text(
        "Birch / crate\nCedar / manifest\nCedar / invoice\n", encoding="ascii"
    )
    picker_py = tmp_path / "picker.py"
    picker_py.write_text(_PYTHON_PICKER, encoding="utf-8")
    command = 'printf \'primary-before\\n\' >/dev/tty; exec "$1" -u "$2" <jobs >choice'
    argv = ["/bin/sh", "-c", command, "sh", sys.executable, str(picker_py)]
    env = {"HOME": str(tmp_path), "TMPDIR": str(tmp_path), "TERM": "xterm-256color"}
    async with open_pty(argv, rows=8, cols=40, cwd=tmp_path, env=env) as picker:
        await picker.wait_for("Birch / crate", timeout=5)
        picker.paste("cedar")
        await picker.wait_for(
            lambda s: "Cedar / invoice" in s.text and "Birch / crate" not in s.text,
            timeout=5,
        )
        picker.send_key("down")
        highlighted = await picker.wait_for(
            lambda s: any(
                row.startswith("+ ") and "Cedar / invoice" in row for row in s.lines
            ),
            timeout=5,
        )
        assert highlighted.active_is_alt is True
        assert_screen(
            highlighted,
            [
                "> cedar",
                "  2/3",
                "  Cedar / manifest",
                "+ Cedar / invoice",
            ],
            cursor=(0, 7),
        )
        picker.send_key(key)
        assert await asyncio.wait_for(picker.process.wait(), timeout=5) == status
    final = picker.terminal.committed
    assert final.active_is_alt is False
    assert_screen(final, ["primary-before"])
    assert (tmp_path / "choice").read_bytes() == output
