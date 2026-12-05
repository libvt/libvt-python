"""Exercise real child processes through the synchronous terminal controller."""

from __future__ import annotations

import asyncio
import ctypes
import os
import pathlib
import signal
import sys
import tempfile
import threading
import typing as t

import pytest

from libvt.contrib import subprocess as sp
from libvt.contrib._darwin_pty import open_darwin_pty
from libvt.recorder import CompositeRecorder
from libvt.testing import SupportsVtTarget, serialize_vt_snapshot, vt_screen


def _command(script: str) -> list[str]:
    return [sys.executable, "-u", "-c", script]


def test_public_exports_omit_stdlib_aliases() -> None:
    """Expose only terminal subprocess symbols without stdlib re-exports."""
    assert not hasattr(sp, "Popen")
    assert not hasattr(sp, "run")
    assert "Popen" not in sp.__all__
    assert "run" not in sp.__all__
    assert set(sp.__all__) == {
        "VT",
        "CalledTerminalError",
        "Capture",
        "CompletedTerminal",
        "TerminalProcess",
        "TerminalTimeoutExpired",
        "open_terminal",
        "run_terminal",
    }
    if t.TYPE_CHECKING:
        command = [sys.executable]
        proc = sp.open_terminal(command)
        t.assert_type(proc, sp.TerminalProcess)
        result = sp.run_terminal(command)
        t.assert_type(result, sp.CompletedTerminal)
        t.assert_type(serialize_vt_snapshot(proc), str)
        t.assert_type(serialize_vt_snapshot(result), str)


def test_vt_raw_limit_validation() -> None:
    """Allow any nonnegative integer raw_limit and reject negatives or bools."""
    assert sp.VT(raw_limit=0).raw_limit == 0
    assert sp.VT(raw_limit=1).raw_limit == 1
    assert sp.VT(raw_limit=63).raw_limit == 63
    for bad in (-1, -64, True):
        with pytest.raises(ValueError, match="raw_limit"):
            sp.VT(raw_limit=bad)


@pytest.fixture
def _terminal_platform() -> None:
    if sys.platform == "win32" and not hasattr(
        ctypes.WinDLL("kernel32"), "ReleasePseudoConsole"
    ):
        pytest.skip("ConPTY terminal EOF requires ReleasePseudoConsole")
    if os.name not in ("nt", "posix"):
        pytest.skip("native terminal unavailable")


@pytest.mark.usefixtures("_terminal_platform")
def test_terminal_interaction() -> None:
    """Change the child geometry, drive input, and support VT snapshot targets."""
    script = (
        "import os, sys; print('TTY', *(os.isatty(fd) for fd in range(3)));"
        "print('DATA', input()[::-1]);"
        "print('SIZE', *os.get_terminal_size());"
        "print('STDERR', file=sys.stderr); sys.exit(23)"
    )
    with sp.open_terminal(_command(script), vt=sp.VT(rows=8, cols=38)) as child:
        before = child.wait_for("TTY True True True", timeout=8)
        assert isinstance(child, SupportsVtTarget)
        assert "TTY True True True" in serialize_vt_snapshot(child)
        child.resize(rows=10, cols=56)
        child.paste("pear")
        child.send_key("enter")
        assert child.wait(8) == 23
        capture = child.wait_eof(8)
        assert before.cols == 38
        assert capture.eof
        assert isinstance(capture, SupportsVtTarget)
        rendered_capture = serialize_vt_snapshot(vt_screen(capture))
        for expected in ("DATA raep", "SIZE 56 10", "STDERR"):
            assert expected in capture.snapshot.text
            assert expected in rendered_capture
    result = child.close()
    assert child.returncode == 23
    assert result is child.close()
    assert isinstance(result, SupportsVtTarget)
    assert "DATA raep" in serialize_vt_snapshot(result)
    assert "DATA raep" in serialize_vt_snapshot(child)
    with pytest.raises(sp.CalledTerminalError) as failure:
        result.check_returncode()
    assert failure.value.result is result


@pytest.fixture
def descendant_command(tmp_path: pathlib.Path) -> list[str]:
    """Return a program whose descendant retains the terminal."""
    ready = str(tmp_path / "ready")
    descendant = (
        "import os, pathlib, signal, sys, threading;\n"
        "if sys.platform != 'win32': signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
        "watchdog = threading.Timer(15, os._exit, (3,))\n"
        "watchdog.daemon = True; watchdog.start()\n"
        f"pathlib.Path({ready!r}).touch();"
        "print('DESCENDANT READY'); print('LATE', input()[::-1])"
    )
    main = (
        "import pathlib, subprocess, sys, time;\n"
        f"worker = subprocess.Popen([sys.executable, '-u', '-c', {descendant!r}])\n"
        "until = time.monotonic() + 5\n"
        f"while not pathlib.Path({ready!r}).exists():\n"
        "    if worker.poll() is not None or time.monotonic() > until: sys.exit(2)\n"
        "    time.sleep(0.01)\n"
        "sys.exit(17)"
    )
    return _command(main)


@pytest.mark.usefixtures("_terminal_platform")
def test_terminal_eof_after_descendant_output(descendant_command: list[str]) -> None:
    """Keep serving the terminal after the process that launched it exits."""
    with sp.open_terminal(descendant_command) as child:
        assert child.wait(8) == 17
        child.wait_for("DESCENDANT READY", timeout=8)
        with pytest.raises(sp.TerminalTimeoutExpired) as failure:
            child.wait_eof(0)
        assert failure.value.phase == "eof"
        assert failure.value.capture.eof is False
        child.paste("pine")
        child.send_key("enter")
        capture = child.wait_eof(8)
    assert "LATE enip" in capture.snapshot.text


@pytest.mark.usefixtures("_terminal_platform")
def test_run_timeout_while_descendant_holds_terminal(
    descendant_command: list[str],
) -> None:
    """Apply the one-shot deadline to terminal EOF after the direct child exits."""
    with pytest.raises(sp.TerminalTimeoutExpired) as failure:
        sp.run_terminal(descendant_command, timeout=3)
    assert failure.value.phase == "eof"
    assert failure.value.timeout == 3
    result = failure.value.capture
    assert isinstance(result, sp.CompletedTerminal)
    assert result.returncode == 17
    assert not result.eof


@pytest.mark.usefixtures("_terminal_platform")
def test_run_retains_bounded_tail() -> None:
    """Drain large output with bounded tail retention including raw_limit=0."""
    result = sp.run_terminal(
        _command("print('x' * 100_000); print('COMPLETE')"),
        vt=sp.VT(rows=4, cols=40, scrollback=2, raw_limit=128),
        check=True,
        timeout=20,
    )
    assert result.eof
    assert len(result.raw_tail) == 128 < result.raw_total
    assert result.truncated
    assert "COMPLETE" in result.snapshot.text

    zero = sp.run_terminal(
        _command("print('ZERO_TAIL')"),
        vt=sp.VT(rows=4, cols=40, raw_limit=0),
        check=True,
        timeout=10,
    )
    assert zero.eof
    assert zero.raw_tail == b""
    assert zero.raw_total > 0
    assert zero.truncated
    assert "ZERO_TAIL" in zero.snapshot.text


@pytest.mark.usefixtures("_terminal_platform")
def test_capture_unwraps_composite_recorder() -> None:
    """Resolve the FlightRecorder through find_flight_recorder on wrapped terminals."""

    class _NoopRecorder:
        def on_feed(self, data: memoryview, /) -> None:
            pass

        def on_resize(self, rows: int, cols: int, reflow: bool, /) -> None:
            pass

    with sp.open_terminal(_command("print('WRAPPED'); input()")) as child:
        child.wait_for("WRAPPED", timeout=8)

        def _wrap() -> None:
            term = child._attachment.io.terminal
            assert term.recorder is not None
            term._recorder = CompositeRecorder(_NoopRecorder(), term.recorder)

        child._call(_wrap)
        cap = child.capture()
        assert b"WRAPPED" in cap.raw_tail
        assert cap.raw_total >= len(b"WRAPPED")
        child.send(b"\r")
        assert child.wait(8) == 0


@pytest.mark.usefixtures("_terminal_platform")
def test_timeout_leaves_wait_handle_live_and_run_reaps() -> None:
    """Retry a live wait and report the phase of a one-shot timeout."""
    command = _command("print('WAITING'); input()")
    with sp.open_terminal(command) as child:
        child.wait_for("WAITING", timeout=8)
        with pytest.raises(sp.TerminalTimeoutExpired) as failure:
            child.wait(0)
        assert failure.value.phase == "process"
        assert child.poll() is None
        child.send(b"\r")
        assert child.wait(8) == 0
    with pytest.raises(sp.TerminalTimeoutExpired) as failure:
        sp.run_terminal(command, timeout=0.5)
    assert failure.value.phase == "process"
    assert failure.value.timeout == 0.5
    assert failure.value.cmd == tuple(command)


@pytest.mark.usefixtures("_terminal_platform")
def test_run_with_input_and_launch_options(tmp_path: pathlib.Path) -> None:
    """Pass quoted arguments, a working directory, and a replacement environment."""
    command = _command(
        "import os, sys; print('INPUT', input()); print('ARG', sys.argv[1]);"
        "print('CWD', os.path.basename(os.getcwd()));"
        "print('ENV', os.environ['TEST_VALUE'])"
    )
    command.append('space "quote"')
    result = sp.run_terminal(
        command,
        cwd=tmp_path,
        env={**os.environ, "TEST_VALUE": "example"},
        input=b"pear\r",
        timeout=10,
        check=True,
    )
    for expected in (
        "INPUT pear",
        'ARG space "quote"',
        f"CWD {tmp_path.name}",
        "ENV example",
    ):
        assert expected in result.snapshot.text


@pytest.mark.usefixtures("_terminal_platform")
def test_invalid_executable_releases_worker(tmp_path: pathlib.Path) -> None:
    """Propagate native exec failure without leaving a terminal worker running."""
    before = set(threading.enumerate())
    with pytest.raises(FileNotFoundError):
        sp.open_terminal([str(tmp_path / "missing-executable")])
    assert not any(
        thread.name.startswith("libvt-terminal") and thread not in before
        for thread in threading.enumerate()
    )


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX terminal job control")
def test_posix_foreground_and_signal_exit() -> None:
    """Deliver a terminal interrupt to the foreground and reap its session owner."""
    script = (
        "import os, signal;\n"
        "signal.signal(signal.SIGINT, signal.SIG_DFL)\n"
        "if os.getpid() != os.getsid(0):\n"
        "    os.setpgid(0, 0)\n"
        "    signal.signal(signal.SIGTTOU, signal.SIG_IGN)\n"
        "    os.tcsetpgrp(0, os.getpgrp())\n"
        "with open('/dev/tty', 'rb', buffering=0) as tty:\n"
        "    assert os.tcgetpgrp(tty.fileno()) == os.getpgrp()\n"
        "print(f'FOREGROUND {os.getpid()} {os.getsid(0)}')\n"
        "signal.pause()"
    )
    with sp.open_terminal(_command(script)) as child:
        frame = child.wait_for("FOREGROUND", timeout=8)
        pid, sid = map(int, frame.lines[0].split()[1:])
        assert child.pid == pid
        child.send_key("ctrl+c")
        assert child.wait(8) == -signal.SIGINT
    assert child.returncode == -signal.SIGINT
    with pytest.raises(ProcessLookupError):
        os.kill(sid, 0)


@pytest.mark.skipif(
    sys.platform == "win32" or os.name != "posix",
    reason="requires POSIX PTY and socketpair",
)
async def test_darwin_helper_uses_socketpair_without_temp_socket(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    """Run the Darwin single-trampoline helper over socketpair with no Unix path."""

    def _forbid(*_args: object, **_kwargs: object) -> t.NoReturn:
        msg = "Darwin helper must use socketpair, not temp files or start_unix_server"
        raise AssertionError(msg)

    long_tmp = tmp_path / ("x" * 120)
    long_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(long_tmp))
    monkeypatch.setattr(tempfile, "TemporaryDirectory", _forbid)
    if hasattr(asyncio, "start_unix_server"):
        monkeypatch.setattr(asyncio, "start_unix_server", _forbid)

    command = (
        sys.executable,
        "-u",
        "-c",
        (
            "import os; print('ready');"
            "line = input();"
            "print('done', line[::-1], *os.get_terminal_size())"
        ),
    )
    async with open_darwin_pty(
        command, sp.VT(rows=6, cols=40, raw_limit=0), None, None
    ) as attached:
        await attached.io.wait_for("ready", timeout=5)
        attached.resize(rows=9, cols=52)
        attached.io.send(b"plum\n")
        snap = await attached.io.wait_for("done mulp 52 9", timeout=5)
        assert snap.cols == 52
        assert await attached.process.wait() == 0
        await attached.io.wait_for(lambda _: attached.io.eof, timeout=5)

    with pytest.raises(FileNotFoundError):
        async with open_darwin_pty(
            (str(tmp_path / "missing-darwin-exec"),), sp.VT(), None, None
        ):
            pass

    monkeypatch.setattr(sys, "platform", "darwin")
    result = sp.run_terminal(
        _command("print('DARWIN_DISPATCH')"),
        vt=sp.VT(rows=4, cols=40, raw_limit=0),
        check=True,
        timeout=10,
    )
    assert result.eof
    assert result.raw_tail == b""
    assert result.raw_total > 0
    assert "DARWIN_DISPATCH" in result.snapshot.text


@pytest.mark.skipif(
    sys.platform == "win32" or os.name != "posix",
    reason="requires POSIX PTY and socketpair",
)
async def test_darwin_helper_preserves_session_for_descendant_and_sigint(
    descendant_command: list[str],
) -> None:
    """Keep the Darwin session leader alive for descendants and reap it on close."""
    async with open_darwin_pty(
        tuple(descendant_command), sp.VT(), None, None
    ) as attached:
        assert await asyncio.wait_for(attached.process.wait(), timeout=8) == 17
        await attached.io.wait_for("DESCENDANT READY", timeout=8)
        assert not attached.io.eof
        attached.io.paste("fig")
        attached.io.send_key("enter")
        await attached.io.wait_for("LATE gif", timeout=8)
        await attached.io.wait_for(lambda _: attached.io.eof, timeout=8)

    fg_script = (
        "import os, signal;\n"
        "signal.signal(signal.SIGINT, signal.SIG_DFL)\n"
        "os.setpgid(0, 0)\n"
        "signal.signal(signal.SIGTTOU, signal.SIG_IGN)\n"
        "os.tcsetpgrp(0, os.getpgrp())\n"
        "with open('/dev/tty', 'rb', buffering=0) as tty:\n"
        "    assert os.tcgetpgrp(tty.fileno()) == os.getpgrp()\n"
        "print(f'DARWIN_FG {os.getpid()} {os.getsid(0)}')\n"
        "signal.pause()"
    )
    async with open_darwin_pty(
        tuple(_command(fg_script)), sp.VT(), None, None
    ) as attached:
        frame = await attached.io.wait_for("DARWIN_FG", timeout=8)
        pid, sid = map(int, frame.lines[0].split()[1:])
        assert attached.process.pid == pid
        assert pid != sid
        attached.io.send_key("ctrl+c")
        assert (
            await asyncio.wait_for(attached.process.wait(), timeout=8) == -signal.SIGINT
        )
    with pytest.raises(ProcessLookupError):
        os.kill(sid, 0)
