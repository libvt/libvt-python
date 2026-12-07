# /// vt-example
# id = "subprocess-pty"
# title = "Drive a PTY subprocess"
# category = "Contrib"
# topic = "subprocesses-async"
# nav_title = "Drive a PTY"
# recipe_title = "How to drive an interactive PTY subprocess in Python"
# seo_description = "Launch an interactive child command inside a real PTY, wait for prompt output with wait_for(), send input lines atomically, and assert exit status in Python."
# modules = ["libvt.contrib.subprocess"]
# primary_module = "libvt.contrib.subprocess"
# api_refs = ["libvt.contrib.subprocess.open_terminal", "libvt.contrib.subprocess.VT"]
# summary = "Launch a live Python PTY child, wait_for() text, and send_line()."
# keywords = ["readme", "subprocess", "pty", "conpty", "open_terminal", "wait_for", "send_line", "interactive"]
# icon = "subprocess"
# order = 3
# requires = ["posix"]
# rows = 4
# cols = 34
# ///
# @step0: tip="No child process started", caption="No PTY/ConPTY child process has launched yet."
import sys

from libvt.contrib import subprocess as sp

# @step: tip="Launch child PTY and wait for prompt", caption="Spawns Python in a real PTY and waits for 'Quay'.", call='child.wait_for("Quay")', returns="Snapshot"
cmd = [
    sys.executable,
    "-u",
    "-c",
    "print('Quay'); print('Taken: ' + input())",
]
child = sp.open_terminal(cmd, vt=sp.VT(rows=4, cols=34))
snap1 = child.wait_for(
    lambda s: s.lines[0] == "Quay" and s.cursor.row >= 1,
    timeout=8,
)
# @capture: target=snap1, result={"lines": list(snap1.lines[:2]), "cursor": [snap1.cursor.row, snap1.cursor.col]}

# @step: tip="Submit input line and wait for echo", caption="Submits 'key' atomically via send_line() and awaits output.", call="child.wait_for(predicate)", returns="Snapshot"
child.send_line("key")
snap2 = child.wait_for(
    lambda s: "Taken: key" in s.lines and s.cursor.row >= 3,
    timeout=8,
)
# @capture: target=snap2, result={"lines": list(snap2.lines[:3]), "cursor": [snap2.cursor.row, snap2.cursor.col]}

# @step: tip="Reap child exit code", caption="Child process exited cleanly with exit status 0.", call="child.wait()", returns="int"
rc = child.wait(timeout=8)
child.close()
assert rc == 0
# @capture: target=snap2, result={"returncode": rc}
