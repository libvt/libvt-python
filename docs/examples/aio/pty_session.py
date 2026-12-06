# /// vt-example
# id = "aio-pty-session"
# title = "Async POSIX PTY (open_pty)"
# category = "Async"
# modules = ["libvt.aio.pty", "libvt.aio.core"]
# primary_module = "libvt.aio.pty"
# api_refs = ["libvt.aio.open_pty", "libvt.aio.PtySession"]
# summary = "Spawn a subprocess on a live async POSIX PTY with open_pty()."
# keywords = ["aio", "pty", "open_pty", "PtySession", "posix", "asyncio"]
# icon = "subprocess"
# order = 26
# requires = ["posix"]
# rows = 3
# cols = 28
# ///
# @step0: tip="No async PTY started", caption="open_pty() session has not launched yet."
import asyncio
import sys

from libvt.aio import open_pty
from libvt.snapshot import Snapshot


# @step: tip="Run interactive script via open_pty()", caption="Starts asyncio PtySession, sends input line, waits for echoed screen output, and waits for process exit.", call="asyncio.run(run_pty())", returns="tuple[int, Snapshot]"
async def run_pty() -> tuple[int, Snapshot]:
    argv = [sys.executable, "-u", "-c", "print('PTY:'); print('got', input())"]
    async with open_pty(argv, rows=3, cols=28, tty_mode="cbreak") as session:
        await session.wait_for("PTY:", timeout=5)
        session.send_line("async")
        snap = await session.wait_for(
            lambda s: "got async" in s.lines and s.cursor.row >= 2,
            timeout=5,
        )
        rc = await asyncio.wait_for(session.process.wait(), timeout=5)
        return (rc, snap)


rc, final_snap = asyncio.run(run_pty())
assert rc == 0
# @capture: target=final_snap, result={"returncode": rc, "lines": list(final_snap.lines)}
