"""A tmux server on a private socket, owned by one test."""

from __future__ import annotations

import contextlib
import os
import pathlib
import select
import shutil
import subprocess
import tempfile
import typing as t

if t.TYPE_CHECKING:
    from collections import abc

    from ._tmux_client import ControlClient


def _short_root() -> str:
    """Pick a directory whose socket path fits the operating system's limit.

    A Unix socket path holds about 104 bytes. A long ``TMPDIR`` would exceed that
    and tmux would refuse to listen, so use ``/tmp`` when the default is long.
    """
    root = tempfile.gettempdir()
    if len(root) > 60 and pathlib.Path("/tmp").is_dir():
        return "/tmp"
    return root


class TmuxServer:
    """Run tmux commands against a server nothing else can reach.

    The server listens on a socket inside a fresh temporary directory, reads no
    configuration file and sees no ``TMUX`` variable, so it never touches the
    tmux server of the person running the tests. tmux starts the server on the
    first command that needs one, for example :meth:`new_session`.

    Attributes
    ----------
    socket : pathlib.Path
        The private socket path. The directory is short enough for the operating
        system's socket path limit and holds nothing else.
    argv : tuple[str, ...]
        A command prefix selecting this server, for
        :func:`libvt.spawn` or :mod:`subprocess`.
    env : dict[str, str]
        The environment for a process that attaches a client: the caller's
        environment without ``TMUX`` and ``TMUX_PANE``, and ``TERM`` set to
        ``xterm-256color``.
    """

    def __init__(self, executable: str) -> None:
        self.executable = executable
        self._folder = pathlib.Path(
            tempfile.mkdtemp(prefix="vt-tmux-", dir=_short_root())
        )
        self.socket = self._folder / "tmux.sock"
        self.argv: tuple[str, ...] = (
            executable,
            "-f",
            os.devnull,
            "-S",
            str(self.socket),
        )
        self.env: dict[str, str] = {
            name: value
            for name, value in os.environ.items()
            if name not in ("TMUX", "TMUX_PANE")
        } | {"TERM": "xterm-256color"}
        self._killed = False

    def run(self, *args: str, timeout: float = 30) -> str:
        """Run one tmux command on this server and return its standard output.

        Raises
        ------
        subprocess.CalledProcessError
            tmux exited with a nonzero status. The error carries tmux's message as
            a note.
        """
        done = subprocess.run(
            [*self.argv, *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if done.returncode:
            error = subprocess.CalledProcessError(
                done.returncode, [*self.argv, *args], done.stdout, done.stderr
            )
            error.add_note(f"tmux said: {done.stderr.strip() or '(nothing)'}")
            raise error
        return done.stdout

    def new_session(
        self, name: str = "libvt", *command: str, rows: int = 24, cols: int = 80
    ) -> str:
        """Start a detached session running ``command`` and return its pane ID.

        The first call starts the server. With no ``command`` tmux runs the
        default shell; several words run directly, without a shell.
        """
        return self.run(
            "new-session",
            *("-d", "-P", "-F", "#{pane_id}"),
            *("-s", name, "-x", str(cols), "-y", str(rows)),
            *command,
        ).strip()

    def connect(
        self, *, session: str | None = None
    ) -> contextlib.AbstractAsyncContextManager[ControlClient]:
        """Attach a control-mode client, as :func:`libvt.contrib.tmux.connect` does."""
        from ._tmux_client import connect

        return connect(socket=self.socket, executable=self.executable, session=session)

    def kill(self) -> None:
        """Stop the server, wait for it to exit and delete its directory.

        Calling it again does nothing. A server that already exited, or never
        started, is not an error.
        """
        if self._killed:
            return
        self._killed = True
        exited = None
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            exited = _exit_event(int(self.run("display-message", "-p", "#{pid}")))
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            self.run("kill-server")
        if exited is not None:
            exited(10)
        shutil.rmtree(self._folder, ignore_errors=True)


def _exit_event(pid: int) -> abc.Callable[[float], None]:
    """Return a function that blocks until a process exits, with no polling.

    The process need not be a child. Where the platform offers no exit event
    the function returns at once.
    """
    if hasattr(os, "pidfd_open"):
        try:
            fd = os.pidfd_open(pid)
        except OSError:
            return lambda timeout: None

        def wait(timeout: float) -> None:
            try:
                select.select([fd], [], [], timeout)
            finally:
                os.close(fd)

        return wait
    if hasattr(select, "kqueue"):
        queue = select.kqueue()
        watch = select.kevent(
            pid,
            select.KQ_FILTER_PROC,
            select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
            select.KQ_NOTE_EXIT,
        )
        try:
            queue.control([watch], 0)
        except OSError:
            queue.close()
            return lambda timeout: None

        def wait(timeout: float) -> None:
            try:
                queue.control(None, 1, timeout)
            finally:
                queue.close()

        return wait
    return lambda timeout: None


def servers() -> abc.Iterator[TmuxServer]:
    """Yield one private server for a fixture and stop it afterwards."""
    executable = shutil.which("tmux")
    if executable is None:
        import pytest

        pytest.skip("tmux is not installed")
    server = TmuxServer(executable)
    try:
        yield server
    finally:
        server.kill()
