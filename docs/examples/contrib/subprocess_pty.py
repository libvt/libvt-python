# /// vt-example
# id = "subprocess-pty"
# title = "Drive a PTY subprocess"
# category = "Contrib"
# topic = "subprocesses-async"
# nav_title = "Drive a PTY"
# recipe_title = "How to drive an interactive PTY subprocess in Python"
# seo_description = "Launch an interactive child command inside a real PTY, wait for prompt output with wait_for(), send input lines atomically, and assert exit status in Python."
# modules = ["libvt.session", "libvt.backends"]
# primary_module = "libvt.session"
# api_refs = ["libvt.spawn", "libvt.session.Process", "libvt.backends.probe"]
# summary = "Launch a live Python PTY child, wait_for() text, and send_line()."
# keywords = ["readme", "subprocess", "pty", "conpty", "spawn", "wait_for", "send_line", "interactive"]
# icon = "subprocess"
# order = 3
# requires = ["posix"]
# rows = 4
# cols = 34
# ///
# @step0: tip="No child process started", caption="No PTY/ConPTY child process has launched yet."
import sys
from collections.abc import Generator

import libvt
from libvt.backends import probe
from libvt.frame import Frame


# @step: tip="Launch child PTY and wait for prompt", caption="Spawn a real PTY and observe the publication that contains Quay.", call="child.wait_for(..., timeout=8)", returns="Frame"
def conversation() -> Generator[Frame, None, int]:
    backend = probe()
    if not backend.available:
        raise RuntimeError(backend.reason)
    cmd = [sys.executable, "-u", "-c", "print('Quay'); print('Taken: ' + input())"]
    with libvt.spawn(cmd, rows=4, cols=34) as child:
        yield child.wait_for(
            lambda f: (
                f.lines[0] == "Quay"
                and f.cursor is not None
                and f.cursor.position.row >= 1
            ),
            timeout=8,
        )
        child.send_line("key")
        yield child.wait_for(
            lambda f: (
                "Taken: key" in f.lines
                and f.cursor is not None
                and f.cursor.position.row >= 3
            ),
            timeout=8,
        )
        rc = child.wait_exit(timeout=8)
        child.wait_eof(timeout=8)
        return rc


dialog = conversation()
snap1 = next(dialog)
# @capture: target=snap1, result={"lines": list(snap1.lines[:2]), "cursor": list(snap1.cursor.position)}

# @step: tip="Submit a line and wait for the child's reply", caption="Submit key and sample the child's acknowledgement.", call="child.send_line('key')", returns="None"
snap2 = next(dialog)
assert "Taken: key" in snap2.lines
# @capture: target=snap2, result={"lines": list(snap2.lines[:3]), "cursor": list(snap2.cursor.position)}

# @step: tip="Reap the child", caption="Read the child's exit code and drain the PTY through EOF.", call="child.wait_exit(timeout=8)", returns="int"
try:
    next(dialog)
except StopIteration as done:
    rc = done.value
assert rc == 0
# @capture: target=snap2, result={"returncode": rc}
