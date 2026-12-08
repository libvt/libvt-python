# Compatibility

Use Python 3.12 or newer. The base package has no runtime dependencies.
The [test matrix](https://github.com/libvt/libvt-python/tree/master/.github/workflows)
covers CPython and PyPy.

{func}`~libvt.session.spawn` runs children through a POSIX PTY or Windows
ConPTY. {func}`~libvt.aio.open_pty` requires POSIX. The
{doc}`native process guide </topics/native-child>` describes stream ordering,
platform limits and closing a child on macOS when the host ignores `SIGCHLD`.

Use {func}`~libvt.aio.attach` with an existing reader and optional writer.
A {class}`~libvt.terminal.Terminal` can also consume a saved byte stream
without a process or transport.
