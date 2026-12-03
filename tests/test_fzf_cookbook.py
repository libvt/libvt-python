"""Drive fzf through its terminal and inspect its separate selection output."""

from __future__ import annotations

import asyncio
import os
import pathlib
import shutil
import sys

import pytest

from libvt.aio import open_pty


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
    [("enter", 0, b"Cedar / invoice\n"), ("escape", 130, b"")],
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
    command = 'exec "$1" --sync --no-sort --layout=reverse --pointer=+ <jobs >choice'
    argv = ["/bin/sh", "-c", command, "sh", str(pathlib.Path(fzf).resolve())]
    env = {"HOME": str(tmp_path), "TMPDIR": str(tmp_path), "TERM": "xterm-256color"}
    async with open_pty(argv, rows=8, cols=40, cwd=tmp_path, env=env) as picker:
        await picker.wait_for("Birch / crate", timeout=5)
        picker.paste("cedar")
        await picker.wait_for(
            lambda s: "Cedar / invoice" in s.text and "Birch / crate" not in s.text,
            timeout=5,
        )
        picker.send_key("down")
        await picker.wait_for(
            lambda s: any(
                row.startswith("+") and "Cedar / invoice" in row for row in s.lines
            ),
            timeout=5,
        )
        picker.send_key(key)
        assert await asyncio.wait_for(picker.process.wait(), timeout=5) == status
    assert (tmp_path / "choice").read_bytes() == output


pytestmark = pytest.mark.integration
