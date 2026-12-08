# /// vt-example
# id = "aio-pty-session"
# title = "Async POSIX PTY session"
# category = "Async"
# modules = ["libvt.aio"]
# primary_module = "libvt.aio"
# api_refs = ["libvt.aio.spawn", "libvt.aio.AsyncProcess"]
# summary = "Spawn a subprocess on a live async POSIX PTY with spawn()."
# keywords = ["aio", "pty", "spawn", "AsyncProcess", "posix", "asyncio"]
# icon = "subprocess"
# order = 26
# requires = ["posix"]
# rows = 3
# cols = 28
# ///
# @step0: tip="No async PTY started", caption="spawn() session has not launched yet."
import asyncio
import sys

from libvt import Frame
from libvt.aio import spawn


# @step: tip="Run interactive script via spawn()", caption="Sends a line, waits for the child to print 'got async' and collects the final frame at EOF.", call="asyncio.run(run_pty())", returns="tuple[int, Frame]"
async def run_pty() -> tuple[int, Frame]:
    argv = [sys.executable, "-u", "-c", "print('PTY:'); print('got', input())"]
    async with spawn(argv, rows=3, cols=28) as session:
        await session.wait_for(
            lambda f: (
                f.lines[0] == "PTY:"
                and f.cursor is not None
                and f.cursor.position.row == 1
            ),
            timeout=5,
        )
        await session.send_line("async")
        await session.wait_for(
            lambda s: (
                "got async" in s.lines
                and s.cursor is not None
                and s.cursor.position.row >= 2
            ),
            timeout=5,
        )
        rc = await session.wait_exit(timeout=5)
        final_frame = await session.wait_eof(timeout=5)
        return (rc, final_frame)


rc, final_snap = asyncio.run(run_pty())
assert rc == 0 and final_snap.lines == ("async", "got async", "")
# @capture: target=final_snap, result={"returncode": rc, "lines": list(final_snap.lines)}
