"""Exercise real child processes through the synchronous terminal controller."""

from __future__ import annotations

import asyncio
import ctypes
import enum
import gc
import math
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import threading
import typing as t

import pytest

import libvt
from libvt.contrib import subprocess as sp
from libvt.contrib._darwin_pty import open_darwin_pty
from libvt.exc import LibVtError, TerminalTimeoutError
from libvt.input import MouseAction, MouseButton, MouseEvent
from libvt.testing import (
    SupportsVtTarget,
    assert_screen_box,
    serialize_vt_snapshot,
    vt_screen,
)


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


class _SizeEnum(enum.IntEnum):
    ROWS = 6
    COLS = 32


def test_vt_and_argument_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Validate VT geometry/limits, open_terminal args, run_terminal input/timeout."""
    assert sp.VT(rows=_SizeEnum.ROWS, cols=_SizeEnum.COLS).rows == 6
    assert sp.VT(raw_limit=0).raw_limit == 0
    assert sp.VT(raw_limit=1).raw_limit == 1
    assert sp.VT(raw_limit=63).raw_limit == 63

    for bad_size in (0, -1, 32768, True, False):
        with pytest.raises(ValueError, match="rows"):
            sp.VT(rows=bad_size)
        with pytest.raises(ValueError, match="cols"):
            sp.VT(cols=bad_size)
    for bad_limit in (-1, -64, True, False):
        with pytest.raises(ValueError, match="scrollback"):
            sp.VT(scrollback=bad_limit)
        with pytest.raises(ValueError, match="raw_limit"):
            sp.VT(raw_limit=bad_limit)

    with pytest.raises(TypeError, match="VT configuration"):
        sp.open_terminal([sys.executable], vt=True)  # ty: ignore[invalid-argument-type]
    for bad_args in ("ls", b"ls", bytearray(b"ls"), 123):
        with pytest.raises(TypeError, match="nonempty sequence"):
            sp.open_terminal(bad_args)  # ty: ignore[invalid-argument-type]
    for bad_argv in ([], [""], ["ok", "bad\0arg"], [123]):
        with pytest.raises(ValueError, match="NUL-free"):
            sp.open_terminal(bad_argv)  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="cwd must be a string"):
        sp.open_terminal([sys.executable], cwd=b"/tmp")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="cwd must be a text path"):
        sp.open_terminal([sys.executable], cwd="/tmp/bad\0dir")
    with pytest.raises(TypeError, match="env must be a mapping"):
        sp.open_terminal(
            [sys.executable],
            env=[("A", "B")],  # ty: ignore[invalid-argument-type]
        )
    with pytest.raises(TypeError, match="env keys and values"):
        sp.open_terminal(
            [sys.executable],
            env={"A": 1},  # ty: ignore[invalid-argument-type]
        )
    for bad_env in ({"": "v"}, {"A=B": "v"}, {"A\0": "v"}, {"A": "v\0"}):
        with pytest.raises(ValueError, match="invalid environment"):
            sp.open_terminal([sys.executable], env=bad_env)

    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(ValueError, match="duplicate case-insensitive"):
        sp.open_terminal([sys.executable], env={"Path": "a", "PATH": "b"})
    monkeypatch.undo()

    for bad_timeout in (-0.1, math.nan, math.inf, -math.inf, True, "1"):
        with pytest.raises(ValueError, match="timeout"):
            sp.run_terminal(
                [sys.executable],
                timeout=bad_timeout,  # ty: ignore[invalid-argument-type]
            )
    with pytest.raises(TypeError, match="input requires a bytes-like buffer"):
        sp.run_terminal(
            [sys.executable],
            input="text",  # ty: ignore[invalid-argument-type]
        )
    assert issubclass(sp.CalledTerminalError, LibVtError)
    assert issubclass(sp.TerminalTimeoutExpired, LibVtError)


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
    assert libvt.strip(result.raw_tail).rstrip().endswith("COMPLETE")
    assert len(result.snapshot.history) <= 2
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
def test_timeout_leaves_wait_handle_live_and_run_reaps(
    tmp_path: pathlib.Path,
) -> None:
    """Retry a live wait and verify run_terminal reaps a timed-out child."""
    pid_file = tmp_path / "pid"
    command = _command(
        f"import os, pathlib; "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()));"
        "print('WAITING'); input()"
    )
    with sp.open_terminal(command) as child:
        child.wait_for("WAITING", timeout=8)
        with pytest.raises(sp.TerminalTimeoutExpired) as failure:
            child.wait(0)
        assert isinstance(failure.value, LibVtError)
        assert failure.value.phase == "process"
        assert "phase=process" in str(failure.value)
        assert child.poll() is None
        child.send(bytearray(b"\r"))
        assert child.wait(8) == 0
    pid_file.unlink()
    with pytest.raises(sp.TerminalTimeoutExpired) as failure:
        sp.run_terminal(command, timeout=0.8)
    assert failure.value.phase == "process"
    assert "phase=process" in str(failure.value)
    assert failure.value.timeout == 0.8
    assert failure.value.cmd == tuple(command)
    if os.name == "posix":
        assert pid_file.exists()
        reaped_pid = int(pid_file.read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(reaped_pid, 0)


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


@pytest.mark.usefixtures("_terminal_platform")
def test_kill_thread_ownership_post_close_and_wait_for_errors(
    descendant_command: list[str],
) -> None:
    """Verify kill(), thread ownership, predicate re-entry, post-close, and wait_for."""
    # kill() stops a live child while keeping the terminal open.
    with sp.open_terminal(_command("print('ALIVE'); input()")) as child:
        child.wait_for("ALIVE", timeout=8)

        # Calling from another thread raises RuntimeError.
        worker_errors: list[BaseException] = []

        def probe() -> None:
            try:
                child.poll()
            except RuntimeError as exc:
                worker_errors.append(exc)

        t_other = threading.Thread(target=probe)
        t_other.start()
        t_other.join(timeout=5)
        assert len(worker_errors) == 1
        assert isinstance(worker_errors[0], RuntimeError)
        assert "creating thread" in str(worker_errors[0])

        # Calling handle methods inside a wait_for predicate raises RuntimeError.
        with pytest.raises(RuntimeError, match="creating thread"):
            child.wait_for(lambda _snap: child.poll() is not None, timeout=2)

        # wait_for timeout leaves the handle live.
        with pytest.raises(TerminalTimeoutError) as timeout_err:
            child.wait_for("NEVER_APPEARS", timeout=0.05)
        assert timeout_err.value.eof is False
        assert child.poll() is None

        # Invalid send / resize arguments rejected cleanly on a live handle.
        with pytest.raises(TypeError, match="bytes-like buffer"):
            child.send("text")  # ty: ignore[invalid-argument-type]
        with pytest.raises(ValueError, match="rows"):
            child.resize(rows=0, cols=40)

        # Live kill() terminates the child while keeping the terminal handle usable.
        child.kill()
        status = child.wait(timeout=8)
        assert status != 0
        # Calling kill() again on an exited child is a safe no-op.
        child.kill()
        eof_cap = child.wait_eof(timeout=8)
        assert eof_cap.eof is True

    # Post-close contract: read-only getters succeed; mutating/waiting calls fail.
    assert child.wait() == status
    assert child.poll() == status
    assert child.capture().eof is True
    assert child.wait_eof().eof is True
    assert "ALIVE" in child.snapshot().text
    for action in (
        lambda: child.send(b"x"),
        lambda: child.send_event(MouseEvent(MouseButton.LEFT, MouseAction.PRESS, 0, 0)),
        lambda: child.send_key("enter"),
        lambda: child.paste("x"),
        lambda: child.drain(),
        lambda: child.resize(rows=8, cols=40),
        lambda: child.wait_for("ALIVE", timeout=1),
        lambda: child.kill(),
    ):
        with pytest.raises(ValueError, match="closed"):
            action()

    # wait_eof() after close when EOF was never reached raises ValueError.
    no_eof = sp.open_terminal(descendant_command)
    try:
        assert no_eof.wait(timeout=8) == 17
        no_eof.wait_for("DESCENDANT READY", timeout=8)
    finally:
        closed_no_eof = no_eof.close()
    assert closed_no_eof.eof is False
    with pytest.raises(ValueError, match="closed"):
        no_eof.wait_eof(timeout=1)

    # wait_for premature EOF sets exc.eof = True and attaches diagnostic notes.
    with sp.open_terminal(_command("print('SHORT')")) as short:
        with pytest.raises(TerminalTimeoutError) as eof_err:
            short.wait_for("MISSING", timeout=5)
        assert eof_err.value.eof is True
        assert getattr(eof_err.value, "__notes__", None)


@pytest.mark.usefixtures("_terminal_platform")
def test_vt_fidelity_sync_2026_wide_send_event_drain_and_buffers() -> None:
    """Verify exact boxed screen, wide chars, ?2026, send_event, drain, and Buffers."""
    # Exact rows, styles, wide CJK, and ?2026 synchronized output framing.
    vt_script = (
        "import sys; out = sys.stdout.buffer\n"
        "out.write('OLD\\x1b[?2026h\\r\\x1b[2K\\x1b[1;32m日本OK\\x1b[0m\\x1b[?2026l'.encode())\n"
        "out.flush()\n"
    )
    res = sp.run_terminal(
        _command(vt_script),
        vt=sp.VT(rows=2, cols=10),
        check=True,
        timeout=8,
    )
    assert_screen_box(
        res.snapshot,
        """
        ┌──────────┐
        │日本OK    │
        │          │
        └──────────┘
        """,
        cursor=(0, 6),
    )
    assert "bold fg=green" in serialize_vt_snapshot(res)

    # Buffer protocol (bytearray & strided memoryview) + drain() + run_terminal input.
    buf = bytearray(b"aXbYcZ\r!")
    strided = memoryview(buf)[::2]
    buf_res = sp.run_terminal(
        _command("print('GOT', input())"),
        input=strided,
        check=True,
        timeout=8,
    )
    assert "GOT abc" in buf_res.snapshot.text

    # send_event (MouseEvent) + ?2048 in-band resize + drain() on POSIX raw terminal.
    if os.name == "posix":
        raw_script = (
            "import os, sys, termios, tty\n"
            "old = termios.tcgetattr(0)\n"
            "tty.setraw(0)\n"
            "try:\n"
            "    os.write(1, b'\\x1b[?1000;1006;2048hRAW_OK')\n"
            "    data = bytearray()\n"
            "    while b'M' not in data or b't' not in data:\n"
            "        chunk = os.read(0, 64)\n"
            "        if not chunk:\n"
            "            break\n"
            "        data.extend(chunk)\n"
            "    os.write(1, b'\\r\\nGOT ' + bytes(data).replace(b'\\x1b', b'ESC'))\n"
            "finally:\n"
            "    termios.tcsetattr(0, termios.TCSADRAIN, old)\n"
        )
        with sp.open_terminal(_command(raw_script), vt=sp.VT(rows=4, cols=40)) as p:
            p.wait_for("RAW_OK", timeout=8)
            p.resize(rows=6, cols=44)
            p.send_event(MouseEvent(MouseButton.LEFT, MouseAction.PRESS, 1, 2))
            p.drain(timeout=5)
            frame = p.wait_for("GOT ", timeout=8)
            assert "ESC[48;6;44;" in frame.unwrapped_text
            assert "ESC[<0;3;2M" in frame.unwrapped_text
            assert p.wait(timeout=8) == 0


@pytest.mark.skipif(
    sys.platform == "win32" or os.name != "posix",
    reason="requires POSIX PTY and socketpair",
)
async def test_darwin_helper_repeated_kill_does_not_drop_session() -> None:
    """Repeated kill() on Darwin helper handles ProcessLookupError cleanly."""
    async with open_darwin_pty(
        tuple(_command("print('D_ALIVE'); input()")), sp.VT(), None, None
    ) as attached:
        await attached.io.wait_for("D_ALIVE", timeout=8)
        attached.process.kill()
        attached.process.kill()
        assert await asyncio.wait_for(attached.process.wait(), timeout=8) != 0
        attached.process.kill()
        await attached.io.wait_for(lambda _: attached.io.eof, timeout=8)


@pytest.mark.usefixtures("_terminal_platform")
def test_unclosed_handle_exits_promptly_and_import_isolation() -> None:
    """Unclosed open_terminal() does not hang exit; lazy imports stay isolated."""
    # Clean interpreter import isolation.
    iso = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, libvt\n"
                "assert 'libvt.contrib.subprocess' not in sys.modules\n"
                "import libvt.contrib.subprocess\n"
                "for forbidden in ('pty', 'termios', 'ctypes', 'pytest', 'syrupy'):\n"
                "    assert forbidden not in sys.modules, forbidden\n"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert iso.returncode == 0, iso.stdout + iso.stderr

    # Leaving an open_terminal() handle unclosed with a live child exits cleanly
    # with ResourceWarning and reaps the child process.
    with tempfile.TemporaryDirectory() as folder:
        live_pid_file = pathlib.Path(folder) / "live.pid"
        exit_check = subprocess.run(
            [
                sys.executable,
                "-W",
                "default::ResourceWarning",
                "-c",
                (
                    "import os, pathlib, sys\n"
                    "from libvt.contrib import subprocess as sp\n"
                    f"pid_file = pathlib.Path({str(live_pid_file)!r})\n"
                    "child = sp.open_terminal([\n"
                    "    sys.executable, '-u', '-c',\n"
                    "    'import os, pathlib, time; '\n"
                    "    f'pathlib.Path({str(pid_file)!r})'\n"
                    "    '.write_text(str(os.getpid())); '\n"
                    "    'print(\"LIVE\"); time.sleep(60)',\n"
                    "])\n"
                    "child.wait_for('LIVE', timeout=8)\n"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert exit_check.returncode == 0, exit_check.stdout + exit_check.stderr
        assert "ResourceWarning" in exit_check.stderr
        if os.name == "posix":
            reaped_pid = int(live_pid_file.read_text())
            with pytest.raises(ProcessLookupError):
                os.kill(reaped_pid, 0)

    # Mid-process garbage collection of an unclosed live handle emits
    # ResourceWarning and reaps its child process.
    with tempfile.TemporaryDirectory() as folder:
        gc_pid_file = pathlib.Path(folder) / "gc.pid"
        child = sp.open_terminal(
            _command(
                f"import os, pathlib, time; "
                f"pathlib.Path({str(gc_pid_file)!r}).write_text(str(os.getpid())); "
                "print('GC_LIVE'); time.sleep(60)"
            )
        )
        child.wait_for("GC_LIVE", timeout=8)
        gc_pid = child.pid
        child_ref: list[sp.TerminalProcess] = [child]
        del child

        def _drop_handle() -> None:
            child_ref.clear()
            gc.collect()

        with pytest.warns(ResourceWarning, match="unclosed TerminalProcess"):
            _drop_handle()
        if os.name == "posix":
            with pytest.raises(ProcessLookupError):
                os.kill(gc_pid, 0)


@pytest.mark.usefixtures("_terminal_platform")
def test_live_capture_nonzero_run_buffer_rewrite_and_drain_backpressure(
    tmp_path: pathlib.Path,
) -> None:
    """Exercise live capture, check=True/False, BufferError rewrite, and drain()."""
    # Live capture() before close and BufferError rewrite for both session & stream.
    with sp.open_terminal(_command("print('LIVE_CAP'); input()")) as child:
        child.wait_for("LIVE_CAP", timeout=8)
        live = child.capture()
        assert live.eof is False
        assert live.raw_total > 0
        assert b"LIVE_CAP" in live.raw_tail
        assert "LIVE_CAP" in live.snapshot.text

        for async_msg in (
            "PTY write buffer exceeded 10 bytes; await session.drain()",
            "stream write buffer exceeded 10 bytes; await stream.drain()",
        ):

            async def _raise_buffer(message: str = async_msg) -> None:
                raise BufferError(message)

            with pytest.raises(BufferError, match=r"call drain\(\)") as err:
                child._owner.submit(_raise_buffer)
            assert "await " not in str(err.value)
        child.send(b"\r")
        assert child.wait(timeout=8) == 0

    # run_terminal check=False returns nonzero; check=True raises CalledTerminalError.
    nonzero = sp.run_terminal(
        _command("print('FAIL_OUT'); raise SystemExit(7)"),
        check=False,
        timeout=8,
    )
    assert nonzero.returncode == 7
    assert "FAIL_OUT" in nonzero.snapshot.text

    with pytest.raises(sp.CalledTerminalError) as called:
        sp.run_terminal(
            _command("print('CHECK_FAIL'); raise SystemExit(9)"),
            check=True,
            timeout=8,
        )
    assert isinstance(called.value, LibVtError)
    assert called.value.returncode == 9
    assert called.value.result.returncode == 9
    assert "CHECK_FAIL" in called.value.result.snapshot.text

    # Early-exiting child with input does not raise BrokenPipeError/EIO.
    early_marker = tmp_path / "early.txt"
    early = sp.run_terminal(
        _command(
            "import pathlib; "
            f"pathlib.Path({str(early_marker)!r}).write_text('EARLY_DONE')"
        ),
        input=b"x" * 70_000,
        check=True,
        timeout=8,
    )
    assert early.returncode == 0
    assert early.eof is True
    assert early_marker.read_text() == "EARLY_DONE"

    # Real POSIX drain() blocks while PTY kernel buffer is full and raises
    # TerminalTimeoutExpired(phase="drain"), then drains once the child reads.
    if os.name == "posix":
        # Multi-chunk (>64 KiB) run_terminal(input=...) exercises chunked drain().
        big_reader = (
            "import sys\n"
            "count = 0\n"
            "for line in sys.stdin:\n"
            "    if line.strip() == 'END':\n"
            "        break\n"
            "    count += 1\n"
            "print(f'LINES={count}')\n"
        )
        chunked = sp.run_terminal(
            _command(big_reader),
            input=(b"a" * 63 + b"\n") * 1250 + b"END\n",
            check=True,
            timeout=10,
        )
        assert "LINES=1250" in chunked.snapshot.text

        # Stalled reader triggers real drain(timeout=...) phase="drain" expiry.
        stalled = (
            "import os, signal, termios, tty\n"
            "old = termios.tcgetattr(0)\n"
            "tty.setraw(0)\n"
            "go = False\n"
            "def _wake(_sig, _frame):\n"
            "    global go\n"
            "    go = True\n"
            "signal.signal(signal.SIGUSR1, _wake)\n"
            "try:\n"
            "    os.write(1, b'STALL_READY\\r\\n')\n"
            "    while not go:\n"
            "        signal.pause()\n"
            "    total = 0\n"
            "    while total < 32768:\n"
            "        chunk = os.read(0, 4096)\n"
            "        if not chunk:\n"
            "            break\n"
            "        total += len(chunk)\n"
            "    os.write(1, f'DRAINED={total}\\r\\n'.encode())\n"
            "finally:\n"
            "    termios.tcsetattr(0, termios.TCSADRAIN, old)\n"
        )
        with sp.open_terminal(_command(stalled), vt=sp.VT(rows=4, cols=40)) as p:
            p.wait_for("STALL_READY", timeout=8)
            p.send(b"z" * 32_768)
            with pytest.raises(sp.TerminalTimeoutExpired) as drain_err:
                p.drain(timeout=0.05)
            assert drain_err.value.phase == "drain"
            assert "phase=drain" in str(drain_err.value)
            assert p.poll() is None
            os.kill(p.pid, signal.SIGUSR1)
            p.drain(timeout=5)
            p.wait_for("DRAINED=32768", timeout=8)
            assert p.wait(timeout=8) == 0


@pytest.mark.usefixtures("_terminal_platform")
def test_terminal_process_send_line() -> None:
    """``TerminalProcess.send_line`` submits mode-aware lines and enforces safety."""
    from libvt.exc import UnsafePasteError

    script = (
        "print('PROMPT_1')\n"
        "a = input()\n"
        "print(f'GOT1={a}')\n"
        "print('PROMPT_2')\n"
        "b = input()\n"
        "print(f'GOT2={b}')\n"
    )
    with sp.open_terminal(_command(script), vt=sp.VT(rows=8, cols=40)) as child:
        child.wait_for("PROMPT_1", timeout=8)
        with pytest.raises(UnsafePasteError):
            child.send_line("bad\nline")
        child.send_line("pear")
        child.wait_for("GOT1=pear", timeout=8)
        child.wait_for("PROMPT_2", timeout=8)
        child.send_line("a\nb\x1bc", sanitize=True)
        child.wait_for("GOT2=abc", timeout=8)
        assert child.wait(timeout=8) == 0
    with pytest.raises(ValueError, match="closed"):
        child.send_line("after-close")

    if os.name == "posix":
        bracket_guest = (
            "import os, termios, tty\n"
            "old = termios.tcgetattr(0)\n"
            "tty.setraw(0)\n"
            "try:\n"
            "    os.write(1, b'\\x1b[?2004hBP_READY\\r\\n')\n"
            "    for n in range(2):\n"
            "        seen = b''\n"
            "        while not seen.endswith(b'\\r'):\n"
            "            seen += os.read(0, 1)\n"
            "        out = f'HEX{n}='.encode() + seen.hex().encode() + b'\\r\\n'\n"
            "        os.write(1, out)\n"
            "finally:\n"
            "    termios.tcsetattr(0, termios.TCSADRAIN, old)\n"
        )
        with sp.open_terminal(
            _command(bracket_guest), vt=sp.VT(rows=6, cols=60)
        ) as bp_child:
            bp_child.wait_for("BP_READY", timeout=8)
            # Even with ?2004h active, send_line rejects CR/LF (unlike paste()).
            with pytest.raises(UnsafePasteError, match="embedded line break"):
                bp_child.send_line("bad\nline")
            bp_child.send_line("pear")
            bp_child.wait_for("HEX0=", timeout=8)
            # Empty or sanitized-empty line omits empty ?2004 brackets.
            bp_child.send_line("\n\r", sanitize=True)
            snap = bp_child.wait_for("HEX1=", timeout=8)
            hex0 = next(line for line in snap.lines if line.startswith("HEX0="))
            hex1 = next(line for line in snap.lines if line.startswith("HEX1="))
            assert (
                bytes.fromhex(hex0.removeprefix("HEX0=")) == b"\x1b[200~pear\x1b[201~\r"
            )
            assert bytes.fromhex(hex1.removeprefix("HEX1=")) == b"\r"
            assert bp_child.wait(timeout=8) == 0
