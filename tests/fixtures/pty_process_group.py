"""Reap an owned PTY worker after its direct process has exited."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import os
import pathlib
import signal
import sys

from libvt.aio import open_pty

_GUEST = """
import os, signal, sys, time
from pathlib import Path

if os.fork():
    while not Path("worker").exists():
        time.sleep(0.005)
    os._exit(17)

signal.signal(signal.SIGHUP, signal.SIG_IGN)
if sys.argv[1] == "cancel":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
signal.alarm(
    max(1, int(float(os.environ.get("LIBVT_TIMEOUT_SCALE", "").strip() or "1") * 10))
)
os.write(1, b"head\\r\\n\\x1b[?2026htail")
Path("worker.tmp").write_text(str(os.getpid()))
Path("worker.tmp").replace("worker")
while not Path("release").exists():
    time.sleep(0.005)
try:
    os.write(1, b"-DONE")
except OSError:
    os._exit(19)
os._exit(0)
"""


async def _main() -> None:
    if sys.platform != "linux":
        raise SystemExit(77)
    try:
        fd = os.pidfd_open(os.getpid())
        try:
            signal.pidfd_send_signal(fd, 0, None, 4)
        finally:
            os.close(fd)
    except (AttributeError, OSError):
        raise SystemExit(77) from None
    # Only this test fixture adopts grandchildren.
    assert ctypes.CDLL(None).prctl(36, 1, 0, 0, 0) == 0

    finish = sys.argv[1]
    worker_pid = 0
    release = pathlib.Path("release")
    scale = float(os.environ.get("LIBVT_TIMEOUT_SCALE", "").strip() or "1")
    try:
        async with open_pty(
            (sys.executable, "-c", _GUEST, finish),
            rows=3,
            cols=12,
            tty_mode="raw",
            sync_timeout=10 * scale,
        ) as session:
            assert await asyncio.wait_for(session.process.wait(), 10 * scale) == 17
            worker_pid = int(pathlib.Path("worker").read_text())
            assert os.getpgid(worker_pid) == session.process.pid
            assert not session.eof

            async def wait_for_held_tail() -> None:
                while session.terminal.working_frame().text != "head\ntail":
                    await asyncio.sleep(0.005)

            await asyncio.wait_for(wait_for_held_tail(), 10 * scale)
            frozen = session.terminal.frame
            assert frozen.display_lines == (
                "head        ",
                "            ",
                "            ",
            )
            assert frozen.cursor is not None, "the held frame reports a cursor"
            assert (frozen.cursor.row, frozen.cursor.col) == (1, 0)
            if finish == "natural":
                release.touch()
                await session.wait_for(lambda _: session.eof, timeout=10 * scale)
            if finish == "cancel":
                closing = asyncio.create_task(session.aclose())
                await asyncio.sleep(0)
                closing.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await closing
    finally:
        if worker_pid:
            release.touch()
            _, status = await asyncio.to_thread(os.waitpid, worker_pid, 0)

    expected_exit = {"natural": 0, "abort": -signal.SIGTERM, "cancel": -signal.SIGKILL}
    worker_status = os.waitstatus_to_exitcode(status)
    assert worker_status == expected_exit[finish], worker_status
    final = session.terminal.frame
    last_line, column = (
        ("tail-DONE   ", 9) if finish == "natural" else ("tail        ", 4)
    )
    assert final.display_lines == ("head        ", last_line, "            ")
    assert final.cursor is not None, "the final frame reports a cursor"
    assert (final.cursor.row, final.cursor.col) == (1, column)
    assert frozen.display_lines[1] == "            "
    assert session.process.returncode == 17
    assert session.closed_before_eof == (finish != "natural")


if __name__ == "__main__":
    asyncio.run(_main())
