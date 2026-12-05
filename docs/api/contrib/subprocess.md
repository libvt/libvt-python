# Synchronous terminal processes

Use {mod}`libvt.contrib.subprocess` to drive a terminal application from
synchronous Python. The session reads merged terminal output in the
background while your test waits for text, sends keys, or resizes the
viewport.

```python
>>> import ctypes
>>> import sys
>>> from libvt.contrib import subprocess as sp
>>> command = [sys.executable, "-u", "-c",
...            "print('Ready'); print('Result:', input()[::-1])"]
>>> supported = sys.platform != "win32" or hasattr(
...     ctypes.WinDLL("kernel32"), "ReleasePseudoConsole",
... )
>>> if supported:
...     with sp.open_terminal(command, vt=sp.VT(rows=6, cols=40)) as child:
...         _ = child.wait_for("Ready", timeout=8)
...         child.resize(rows=8, cols=48)
...         child.paste("pear")
...         child.send_key("enter")
...         status = child.wait(timeout=8)
...         final = child.wait_eof(timeout=8)
...         assert status == 0 and final.snapshot.cols == 48
...         assert "Result: raep" in final.snapshot.text
```

{meth}`~libvt.contrib.subprocess.TerminalProcess.wait` returns the direct
child's exit status. Use
{meth}`~libvt.contrib.subprocess.TerminalProcess.wait_eof` to collect the
final output after every process attached to the terminal has closed its
terminal handles. Descendants can keep the terminal open after the direct
child exits. Both waits accept timeouts and leave the live handle available
when they time out.
{meth}`~libvt.contrib.subprocess.TerminalProcess.wait_for` times out through
{exc}`libvt.exc.TerminalTimeoutError`.

For a command that finishes on its own, call
{func}`~libvt.contrib.subprocess.run_terminal`. It waits for both the direct
child and terminal EOF. Its timeout covers both waits after launch. It closes
the terminal and reaps the direct child before raising
{exc}`~libvt.contrib.subprocess.TerminalTimeoutExpired`. Use the exception's
`phase` and `capture` to inspect where it timed out and what it recorded. The
optional `input` bytes are queued after launch. Interactive commands that
wait for a prompt before accepting input work with
{func}`~libvt.contrib.subprocess.open_terminal`.

Use the live handle from its creating thread.
{meth}`~libvt.contrib.subprocess.TerminalProcess.close` and context exit shut
down the terminal and may interrupt its remaining clients. Call `wait_eof()`
first when their output matters. On POSIX, a descendant that ignores hangup
can outlive the terminal after the direct child exits. This also applies when
`run_terminal()` closes a terminal after a timeout.
{class}`~libvt.contrib.subprocess.Capture`,
{class}`~libvt.contrib.subprocess.CompletedTerminal`, and
{class}`~libvt.contrib.subprocess.TerminalProcess` implement
{class}`~libvt.testing.SupportsVtTarget` so you can pass them directly to
{func}`~libvt.testing.vt_screen` and
{func}`~libvt.testing.serialize_vt_snapshot`.

The result includes a snapshot, the retained raw tail, and the total number
of recorded bytes. The terminal and recorder retain only the configured
scrollback and byte tail (`raw_limit=0` disables raw tail retention while
still counting `raw_total`). Raw bytes include terminal control sequences and
native console translation.

Terminal mode uses a POSIX PTY or native ConPTY. On macOS a single-trampoline
helper owns the terminal session over a socketpair so the direct child's exit
leaves the terminal available to descendants.

Opening `/dev/tty` can leave a Darwin kernel reference to the terminal until
the session closes. If that reference keeps EOF pending, use `close()` after
collecting the output you need.
[Apple's controlling-terminal driver](https://github.com/apple-oss-distributions/xnu/blob/f6217f891ac0bb64f3d375211650a4c1ff8ca1ea/bsd/kern/tty_tty.c)

On Windows terminal mode requires `ReleasePseudoConsole` (Windows 11 24H2 or
Windows Server 2025, build 26100) to observe natural EOF after the last
console client exits. Pass an absolute executable path when you need
consistent executable selection across operating systems.
[Microsoft's ReleasePseudoConsole documentation](https://learn.microsoft.com/en-us/windows/console/releasepseudoconsole)

```{eval-rst}
.. automodule:: libvt.contrib.subprocess
   :members: VT, Capture, CompletedTerminal, TerminalProcess, CalledTerminalError, TerminalTimeoutExpired, open_terminal, run_terminal
```
