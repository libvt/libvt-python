"""Native process and channel lifetimes as observed by external callers."""

from __future__ import annotations

import collections.abc
import os
import pathlib
import sys
import time
import typing as t

import pytest

import libvt as vt


@pytest.mark.skipif(
    sys.platform not in ("linux", "win32"),
    reason="Linux and Windows kernel handle counts",
)
@pytest.mark.parametrize("driver", ["blocking", "async"])
def test_closed_capture_releases_the_native_channel_before_context_exit(
    driver: str,
) -> None:
    """Completed Process objects release stream resources before context exit."""
    import json
    import subprocess

    program = """import asyncio, concurrent.futures, contextlib, ctypes, json, os, sys
import libvt as vt
from libvt import aio
def count():
    if sys.platform == 'win32':
        from ctypes import wintypes
        value = wintypes.DWORD()
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        assert kernel.GetProcessHandleCount(wintypes.HANDLE(-1), ctypes.byref(value))
        return value.value
    return len(os.listdir('/proc/self/fd'))
command = [sys.executable, '-u', '-c', "print('DONE')"]
async def finished(owners):
    if sys.argv[1] == 'async':
        process = await owners.enter_async_context(aio.spawn(command))
        assert await process.wait_exit(timeout=15) == 0
        capture = await process.wait_closed(timeout=15)
    else:
        process = owners.enter_context(vt.spawn(command))
        assert process.wait_exit(timeout=15) == 0
        capture = process.wait_closed(timeout=15)
    assert capture.eof and 'DONE' in capture.frame.lines
async def main():
    # Hold the caller's executor size constant while measuring its native children.
    loop = asyncio.get_running_loop()
    loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=1))
    async with contextlib.AsyncExitStack() as warm:
        await finished(warm)
    before = count()
    async with contextlib.AsyncExitStack() as owners:
        readings = []
        for i in range(6):
            await finished(owners)
            readings.append(count() - before)
    print(json.dumps([readings, count() - before]))
asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", program, driver],
        check=True,
        capture_output=True,
        text=True,
        timeout=90,
    )
    readings, after = json.loads(result.stdout)
    assert max(readings) <= 0, readings
    assert after <= 0


@pytest.mark.skipif(sys.platform != "linux", reason="Linux controlling terminal hangup")
def test_wait_closed_releases_a_linux_master_with_a_still_running_leader(
    tmp_path: pathlib.Path,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """Natural EOF publishes the frame before releasing a controlling master."""
    from libvt.errors import WaitTimeout

    hup = tmp_path / "hangup"
    finish = tmp_path / "finish"
    program = """import os, pathlib, signal, sys, time
hup, finish = (pathlib.Path(x) for x in sys.argv[1:])
signal.signal(signal.SIGHUP, lambda *_: hup.touch())
os.write(1, b'READY\\n')
input()
for fd in (0, 1, 2): os.close(fd)
end = time.monotonic() + 15
while not finish.exists() and time.monotonic() < end: time.sleep(.005)
sys.exit(23)
"""
    with vt.spawn([sys.executable, "-u", "-c", program, hup, finish]) as p:
        p.wait_for(
            lambda frame: (
                frame.lines[0] == "READY"
                and frame.cursor is not None
                and frame.cursor.position.row == 1
            ),
            timeout=vt_timeout(10),
        )
        with pytest.raises(WaitTimeout):
            p.wait_closed(timeout=0)
        p.send_line("finish output")
        published = p.wait_eof(timeout=vt_timeout(10))
        assert "READY" in published.lines and not hup.exists()
        assert p.returncode is None
        capture = p.wait_closed(timeout=vt_timeout(10))
        assert capture.frame is published and capture.eof
        end = time.monotonic() + vt_timeout(10)
        while not hup.exists() and time.monotonic() < end:
            time.sleep(0.005)
        assert hup.exists()
        assert p.returncode is None
        finish.touch()
        assert p.wait_exit(timeout=vt_timeout(10)) == 23


def test_live_process_frames_and_nonzero_completion() -> None:
    """Drive a real TTY and read both its retained frame and combined stderr."""
    from libvt.errors import ProcessFailed, UnsafePasteError
    from libvt.testing import serialize_vt_snapshot, vt_screen

    program = """import os, sys
print('TTY', *(os.isatty(fd) for fd in range(3)))
print('DATA', input()[::-1])
print('SIZE', *os.get_terminal_size())
print('STDERR', file=sys.stderr)
sys.exit(23)
"""
    command = [sys.executable, "-u", "-c", program]
    with vt.spawn(command, rows=8, cols=38) as child:
        initial = child.wait_for("TTY True True True", timeout=15)
        assert "TTY True True True" in serialize_vt_snapshot(child)
        child.resize(rows=10, cols=56)
        with pytest.raises(UnsafePasteError, match="newline"):
            child.paste("one\rtwo")
        child.paste("pear")
        child.send_key("enter")
        assert child.wait_exit(timeout=15) == 23
        frame = child.wait_eof(timeout=15)
        capture = child.wait_closed(timeout=15)
        assert initial.size == (8, 38) and frame.size == (10, 56)
        assert capture.frame is frame and capture.eof
        for expected in ("DATA raep", "SIZE 56 10", "STDERR"):
            assert expected in frame.lines
            assert expected in serialize_vt_snapshot(vt_screen(capture))
    child.close()
    assert child.returncode == 23 and "DATA raep" in serialize_vt_snapshot(child)
    result = vt.run(command, rows=10, cols=56, input=b"plum\r", timeout=15)
    assert "DATA mulp" in serialize_vt_snapshot(result)
    assert result.returncode == 23 and result.frame is result.capture.frame
    with pytest.raises(ProcessFailed) as refused:
        result.check_returncode()
    assert refused.value.result is result


def test_native_wide_rendition_and_strided_input() -> None:
    """Receive a synchronized wide repaint and a second child's raw-input ACK."""
    from libvt.testing import assert_box, serialize_vt_snapshot

    program = (
        "import sys; "
        "sys.stdout.buffer.write('OLD\\x1b[?2026h\\r\\x1b[2K\\x1b[1;32m"
        "日本OK\\x1b[0m\\x1b[?2026l'.encode()); sys.stdout.buffer.flush()"
    )
    result = vt.run(
        [sys.executable, "-u", "-c", program], rows=2, cols=10, timeout=15, check=True
    )
    assert_box(
        result,
        """
        ┌──────────┐
        │日本OK    │
        │          │
        └──────────┘
        """,
        cursor=(0, 6),
    )
    assert "fg=ansi:green bg=default bold" in serialize_vt_snapshot(result)
    assert [result.frame[0, col].width for col in range(6)] == [2, 0, 2, 0, 1, 1]
    data = bytearray(b"aXbYcZ\r!")
    with memoryview(data) as full, full[::2] as wire:
        answer = vt.run(
            [sys.executable, "-u", "-c", "print('GOT', input())"],
            input=wire,
            timeout=15,
            check=True,
        )
    data.clear()
    assert "GOT abc" in answer.frame.lines
    assert answer.input_delivery and answer.input_delivery.accepted_bytes == 4


def test_line_rejection_precedes_native_input_and_survives_close() -> None:
    """A driver can catch unsafe lines, send a clean one and keep the final frame."""
    from libvt.errors import ClosedSession, UnsafePasteError

    program = """print('PROMPT_1')
print('GOT1=' + input())
print('PROMPT_2')
print('GOT2=' + input())
"""
    with vt.spawn([sys.executable, "-u", "-c", program], rows=8, cols=40) as child:
        child.wait_for("PROMPT_1", timeout=15)
        with pytest.raises(UnsafePasteError, match="embedded line break") as rejected:
            child.send_line("bad\nline")
        assert isinstance(rejected.value, ValueError)
        child.send_line("pear")
        child.wait_for("GOT1=pear", timeout=15)
        child.wait_for("PROMPT_2", timeout=15)
        with pytest.raises(UnsafePasteError, match="embedded line break"):
            child.send_line("a\nb\x1bc", sanitize=True)
        child.send_line("ab\x1bc", sanitize=True)
        assert "GOT2=abc" in child.wait_for("GOT2=abc", timeout=15).lines
        assert child.wait_exit(timeout=15) == 0
    with pytest.raises(ClosedSession):
        child.send_line("after-close")


@pytest.mark.skipif(sys.platform == "win32", reason="raw POSIX PTY application")
def test_native_line_frames_and_pointer_replies_reach_the_guest(
    vt_timeout: collections.abc.Callable[[float], float],
) -> None:
    """Check the PTY bytes received by a mode-aware application after resize."""
    from libvt.backends import PosixPty
    from libvt.input import Mouse

    program = r"""import os
os.write(1, b'\x1b[?2004;1000;1006;2048hREADY\r\n')
for i in range(2):
    data = bytearray()
    while not data.endswith(b'\r'):
        data.extend(os.read(0, 1))
    os.write(1, f'HEX{i}={data.hex()}\r\n'.encode())
data = bytearray()
while b'm' not in data or b't' not in data:
    data.extend(os.read(0, 64))
os.write(1, b'RECEIVED ' + data.replace(b'\x1b', b'ESC') + b'\r\n')
"""
    with vt.spawn(
        [sys.executable, "-u", "-c", program],
        rows=5,
        cols=80,
        backend=PosixPty(mode="raw"),
    ) as child:
        child.wait_for("READY", timeout=vt_timeout(15))
        child.send_line("pear")
        child.send_line("")
        frame = child.wait_for("HEX1=0d", timeout=vt_timeout(15))
        encoded = next(line[5:] for line in frame.lines if line.startswith("HEX0="))
        assert bytes.fromhex(encoded) == b"pear\r"
        child.resize(rows=6, cols=44)
        child.send_event(Mouse("click", (1, 2), "left"))
        child.drain(timeout=vt_timeout(15))
        received = child.wait_for("ESC[<0;3;2MESC[<0;3;2m", timeout=vt_timeout(15))
        assert "RECEIVED ESC[48;6;44;" in received.unwrapped_text
        assert child.wait_exit(timeout=vt_timeout(15)) == 0


@pytest.mark.skipif(sys.platform == "win32", reason="application-controlled raw PTY")
def test_concurrent_lines_use_the_held_guest_mode() -> None:
    """Two sending threads submit complete lines after a held mode change."""
    import concurrent.futures
    import threading

    from libvt.backends import PosixPty

    program = r"""import os
os.write(1, b'READY\r\n')
os.read(0, 1)
os.write(1, b'\x1b[?2026h\x1b[?2004h\x1b[>31uworking')
for i in range(2):
    wire = bytearray()
    while not wire.endswith(b'\x1b[13u'):
        wire.extend(os.read(0, 1))
    os.write(1, f'\r\nLINE{i} {wire.hex()}'.encode())
os.write(1, b'\r\nDONE\x1b[?2026l')
"""
    with vt.spawn(
        [sys.executable, "-u", "-c", program],
        cols=80,
        backend=PosixPty(mode="raw"),
        sync_timeout=None,
    ) as child:
        ready = child.wait_for("READY", timeout=15)
        child.send(b"!")
        deadline = time.monotonic() + 15
        while (
            not (
                child.input_state.keyboard_flags == 31
                and child.input_state.bracketed_paste
            )
            and time.monotonic() < deadline
        ):
            time.sleep(0.005)
        assert child.input_state.keyboard_flags == 31 and child.frame is ready
        gate = threading.Barrier(2)

        def write(line: str) -> None:
            gate.wait(timeout=10)
            child.send_line(line)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as senders:
            list(senders.map(write, ["pine", "lime"]))
        child.drain(timeout=15)
        frame = child.wait_for("DONE", timeout=15)
        wire = {
            bytes.fromhex(s.split()[1]) for s in frame.lines if s.startswith("LINE")
        }
        assert wire == {
            b"\x1b[0;;112:105:110:101u\x1b[13u",
            b"\x1b[0;;108:105:109:101u\x1b[13u",
        }
        assert child.wait_exit(timeout=15) == 0


def test_native_environment_snapshot_and_backend_advertisement(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read the native child's environment at exec and compare the parent afterward."""
    import json
    import os
    from collections.abc import Mapping
    from types import MappingProxyType

    from libvt import profiles
    from libvt.backends import Feature, probe

    for key in (
        "TERM",
        "TERM_PROGRAM",
        "TERM_PROGRAM_VERSION",
        "VTE_VERSION",
        "COLORTERM",
    ):
        monkeypatch.setenv(key, "outside")
    monkeypatch.setenv("LIBVT_INHERIT", "parent-value")
    monkeypatch.setenv("TERMINFO", str(tmp_path))
    monkeypatch.setenv("LC_ALL", "C")
    report = tmp_path / "env.json"
    parent = dict(os.environ)
    program = """import json, os, pathlib, sys
keys = ('TERM TERM_PROGRAM TERM_PROGRAM_VERSION VTE_VERSION COLORTERM '
        'LIBVT_INHERIT TERMINFO LC_ALL PATH').split()
values = {key: os.environ.get(key) for key in keys}
pathlib.Path(sys.argv[1]).write_text(json.dumps(values), encoding='utf-8')
print('ENV WRITTEN')
"""
    config = vt.Config(profile=profiles.GHOSTTY)
    command = [sys.executable, "-u", "-c", program, str(report)]
    inputs: tuple[Mapping[str, str] | None, ...] = (
        None,
        MappingProxyType({"TERM": "custom", "TERM_PROGRAM_VERSION": "child"}),
        {},
    )
    advertised = probe()
    assert advertised.available and advertised.reason is None
    assert Feature.RESIZE in advertised.features and isinstance(
        advertised.features, frozenset
    )
    for supplied in inputs:
        result = vt.run(command, config=config, env=supplied, timeout=15, check=True)
        observed = json.loads(report.read_text(encoding="utf-8"))
        assert "ENV WRITTEN" in result.frame.lines
        if supplied is None:
            assert result.capture.source.term == observed["TERM"] == "xterm-ghostty"
            assert observed["TERM_PROGRAM"] == "libvt"
            for key in ("TERM_PROGRAM_VERSION", "VTE_VERSION", "COLORTERM"):
                assert observed[key] is None
            for key in ("LIBVT_INHERIT", "TERMINFO", "LC_ALL", "PATH"):
                assert observed[key] == parent[key]
        else:
            assert observed == {k: supplied.get(k) for k in observed}
            assert result.capture.source.term == supplied.get("TERM")
        assert result.capture.source.backend == advertised.name
        assert dict(os.environ) == parent


def test_child_receives_explicitly_cleaned_environment(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child receives the clean mapping and keeps application preferences."""
    import json
    import os

    from libvt import profiles
    from libvt.backends import clean_environment

    dirty = dict(os.environ)
    dirty.update(
        TMUX="old-server",
        TMUX_PANE="%3",
        WT_SESSION="outer",
        COLUMNS="8",
        LINES="2",
        NO_COLOR="1",
        LIBVT_SCOPE="child",
        TERM="outer",
        TERM_PROGRAM="outer",
        LANG="C",
    )
    configured = vt.Config(profile=profiles.GHOSTTY)
    sent = clean_environment(dirty, term=configured.profile.identity.term)
    out = tmp_path / "observed.json"
    names = [
        "TMUX",
        "TMUX_PANE",
        "WT_SESSION",
        "COLUMNS",
        "LINES",
        "NO_COLOR",
        "LIBVT_SCOPE",
        "TERM",
        "TERM_PROGRAM",
        "LANG",
        "PATH",
    ]
    child = (
        "import os, sys, json; from pathlib import Path; "
        "values = [os.environ.get(k) for k in sys.argv[2:]]; "
        "Path(sys.argv[1]).write_text(json.dumps(values))"
    )
    result = vt.run(
        [sys.executable, "-c", child, str(out), *names],
        env=sent,
        config=configured,
        timeout=20,
        check=True,
    )
    assert result.capture.source.term == "xterm-ghostty" and result.capture.eof
    assert json.loads(out.read_text()) == [
        None,
        None,
        None,
        None,
        None,
        "1",
        "child",
        "xterm-ghostty",
        "libvt",
        "C",
        dirty["PATH"],
    ]
    assert dirty["TMUX"] == "old-server" and dirty["TERM"] == "outer"
    monkeypatch.setenv("TMUX", "parent")
    assert "TMUX" not in clean_environment() and os.environ["TMUX"] == "parent"


def test_native_capability_and_validation_precede_launch(
    tmp_path: pathlib.Path,
) -> None:
    """A prepared context or rejected backend never executes the sentinel child."""
    import os

    from libvt.backends import ConPty, Feature, PosixPty, probe
    from libvt.errors import UnsupportedFeature

    marker = tmp_path / "ran"
    program = "import pathlib, sys; pathlib.Path(sys.argv[1]).touch()"
    command = [sys.executable, "-c", program, str(marker)]
    foreign = PosixPty() if os.name == "nt" else ConPty()
    info = probe(foreign)
    assert not info.available and info.reason and not info.features
    assert not marker.exists()
    with pytest.raises(UnsupportedFeature), vt.spawn(command, backend=foreign):
        pass
    if os.name == "nt":
        optional = probe(ConPty(eof="close_on_exit"))
        assert optional.available and Feature.NATURAL_EOF not in optional.features
        with (
            pytest.raises(UnsupportedFeature),
            vt.spawn(command, config=vt.Config(encoding="latin-1")),
        ):
            pass
        with (
            pytest.raises(ValueError, match="duplicate environment key"),
            vt.spawn(command, env={"Term": "a", "TERM": "b"}),
        ):
            pass
    for env in ({"A=B": "v"}, {"A": "v\0"}, {"": "v"}):
        with (
            pytest.raises(ValueError, match="invalid environment"),
            vt.spawn(command, env=env),
        ):
            pass
    prepared = vt.spawn(command)
    assert not marker.exists()
    with prepared as child:
        assert child.wait_exit(timeout=15) == 0
    assert marker.is_file()


@pytest.mark.parametrize(
    "schedule",
    [
        "prepared",
        "closed",
        "exception",
        "manual",
        "completed",
        "drop",
        "callback",
        "exit",
    ],
)
def test_native_owner_finalization(tmp_path: pathlib.Path, schedule: str) -> None:
    """An abandoned acquired owner warns and reaps before the interpreter exits."""
    import ctypes
    import os
    import subprocess

    pidfile = tmp_path / "started.pid"
    program = """import gc, pathlib, sys, threading
from libvt import spawn
from libvt.events import Resized
kind, file = sys.argv[1:]
owners = []
def receive(event):
    if isinstance(event, Resized) and owners:
        owners.clear()
        gc.collect()
target = ("import os,pathlib,sys,time; "
          "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); "
          "print('READY', flush=True); " +
          ("pass" if kind == "completed" else "time.sleep(10)"))
manager = spawn([sys.executable, '-u', '-c', target, file], on_event=receive)
if kind in ('closed','exception'):
    try:
        with manager as child:
            child.wait_for('READY', timeout=10)
            if kind == 'exception': raise GeneratorExit
    except GeneratorExit:
        pass
elif kind != 'prepared':
    child = manager.__enter__()
    child.wait_for('READY', timeout=10)
    if kind == 'manual':
        child.close()
        del manager
        gc.collect()
    elif kind == 'completed':
        assert child.wait_exit(timeout=10) == 0
        child.wait_closed(timeout=10)
        del manager
        gc.collect()
    elif kind == 'callback':
        owners.append(manager)
        del manager
        child.resize(rows=7, cols=19)
        assert not owners
    elif kind == 'drop':
        held = [manager]
        del manager
        def discard():
            held.clear()
            gc.collect()
        worker = threading.Thread(target=discard)
        worker.start()
        worker.join(10)
        assert not worker.is_alive()
"""
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-W",
            "always::ResourceWarning",
            "-c",
            program,
            schedule,
            str(pidfile),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=35,
    )
    if schedule == "prepared":
        assert not pidfile.exists() and not result.stderr
        return
    pid = int(pidfile.read_text(encoding="utf-8"))
    if os.name == "posix":
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
    else:
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        handle = kernel.OpenProcess(0x100000, 0, pid)
        if handle:
            try:
                assert kernel.WaitForSingleObject(wintypes.HANDLE(handle), 0) == 0
            finally:
                kernel.CloseHandle(wintypes.HANDLE(handle))
    if schedule in ("exit", "drop", "callback"):
        assert result.stderr.count("ResourceWarning: unclosed native process") == 1
    else:
        assert not result.stderr
    assert "Traceback" not in result.stderr


def test_native_factory_defers_platform_imports() -> None:
    """Selecting the public factory leaves the actual host adapter unimported."""
    import subprocess

    program = """import sys
import libvt
assert "libvt.session" not in sys.modules
from libvt import spawn
assert callable(spawn)
for name in ("asyncio", "pty", "termios", "ctypes", "pytest", "syrupy",
             "libvt._posix", "libvt._windows"):
    assert name not in sys.modules, name
"""
    subprocess.run([sys.executable, "-I", "-c", program], check=True, timeout=15)


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY line discipline")
def test_canonical_line_budget_and_raw_bytes_reach_the_guest() -> None:
    """Validate the UTF-8 line including Enter before any bytes reach the PTY."""
    from libvt.backends import PosixPty, canonical_line
    from libvt.errors import UnsafePasteError

    assert canonical_line("界", max_bytes=4) == "界\r".encode()
    with pytest.raises(ValueError, match="5 bytes"):
        canonical_line("界!", max_bytes=4)
    with pytest.raises(UnsafePasteError, match="line break"):
        canonical_line(b"a\nb", max_bytes=12)
    for mode, entered in (("cooked", b"\n"), ("raw", b"\r")):
        guest = (
            "import os;os.write(1,b'READY\\r\\n');data=b''\n"
            "while len(data)<4: data+=os.read(0,4-len(data))\n"
            "os.write(1,b'ACK '+data.hex().encode())"
        )
        with vt.spawn(
            [sys.executable, "-u", "-c", guest], backend=PosixPty(mode=mode, echo=False)
        ) as child:
            child.wait_for("READY", timeout=5)
            child.send(canonical_line("界", max_bytes=4))
            ack = "ACK " + ("界".encode() + entered).hex()
            assert ack in child.wait_for(ack, timeout=5).lines


@pytest.mark.skipif(
    sys.platform not in ("linux", "darwin"), reason="POSIX PTY packet notifications"
)
@pytest.mark.parametrize(
    "operation", ["TCIFLUSH", "TCIOFLUSH", "TCSAFLUSH", "TCOFLUSH", "VINTR", "partial"]
)
def test_send_line_after_a_guest_flush(
    tmp_path: pathlib.Path,
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """Only bytes discarded by the guest free space on the canonical line."""
    import threading

    from libvt.backends import PosixPty

    gate = tmp_path / "flush"
    guest = r"""
import os, signal, sys, termios, time
signal.signal(signal.SIGINT, signal.SIG_IGN)
op, gate = sys.argv[1:]
limit = 4096 if sys.platform == "linux" else os.fpathconf(0, "PC_MAX_CANON")
os.write(1, b"\x00\x01READY")
while not os.path.exists(gate):
    time.sleep(0.005)
attrs = termios.tcgetattr(0)
attrs[3] &= ~termios.ECHO
termios.tcsetattr(0, termios.TCSAFLUSH if op == "TCSAFLUSH" else termios.TCSANOW, attrs)
if op == "partial":
    termios.tcflush(0, termios.TCIFLUSH)
elif op not in ("TCSAFLUSH", "VINTR"):
    termios.tcflush(0, getattr(termios, op))
os.write(1, b"\x00\x02ACK")
line = os.read(0, 8192)
kept = b"X" if op in ("TCOFLUSH", "VINTR") else b"yz" if op == "partial" else b""
expected = kept + b"a" * (limit - 1 - len(kept)) + b"\n"
os.write(1, b"OK" if line == expected else b"BAD")
"""
    args = [sys.executable, "-I", "-c", guest, operation, str(gate)]
    with vt.spawn(args, backend=PosixPty(echo=True)) as child:
        child.wait_for("READY", timeout=vt_timeout(10))
        if sys.platform == "linux":
            limit = 4096
        else:
            assert sys.platform != "win32", "POSIX only"
            from libvt._posix import Channel

            assert isinstance(child._ch, Channel)
            limit = os.fpathconf(child._ch.fd, "PC_MAX_CANON")
        resume = threading.Event()
        if operation == "partial":
            # Keep the rest of this write and a second submission in the parent.
            write = child._ch.write

            def partial(data: memoryview) -> int:
                if data == b"Xy":
                    return write(data[:1])
                if data == b"y":
                    assert resume.wait(vt_timeout(25))
                return write(data)

            monkeypatch.setattr(child._ch, "write", partial)
            child.send(b"Xy")
            child.send(b"z")
            room = limit - 3
        else:
            # A signal flushes the input before the suffix in the same write.
            child.send(b"discard\x03X" if operation == "VINTR" else b"X")
            room = limit - 2 if operation in {"TCOFLUSH", "VINTR"} else limit - 1
        try:
            # Echo confirms delivery to the line discipline before the flush.
            child.wait_for("X", timeout=vt_timeout(10))
            gate.touch()
            child.wait_for("ACK", timeout=vt_timeout(10))
            with pytest.raises(ValueError, match="canonical"):
                child.send_line("a" * (room + 1))
            child.send_line("a" * room)
        finally:
            resume.set()
        assert child.wait_exit(timeout=vt_timeout(10)) == 0
        child.wait_eof(timeout=vt_timeout(10))
        tail = child.capture().raw_tail
        assert tail.startswith(b"\x00\x01READY")
        assert tail.endswith(b"X\x00\x02ACKOK")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux N_TTY canonical limit")
@pytest.mark.parametrize("raw", [False, True])
def test_send_line_accounts_for_bytes_already_typed(raw: bool) -> None:
    """A child reads the admitted suffix after an earlier near-limit write."""
    import hashlib

    program = """
import hashlib, os, sys, termios, tty
if sys.argv[1] == 'raw':
    tty.setraw(0)
else:
    mode = termios.tcgetattr(0)
    mode[3] = (mode[3] | termios.ICANON) & ~termios.ECHO
    termios.tcsetattr(0, termios.TCSANOW, mode)
os.write(1, b'READY')
line = bytearray()
while not line.endswith((b'\\n', b'\\r')):
    line.extend(os.read(0, 8192))
os.write(1, b'\\r\\n' + hashlib.sha256(line).hexdigest().encode())
"""
    mode = "raw" if raw else "cooked"
    with vt.spawn([sys.executable, "-u", "-c", program, mode]) as child:
        child.wait_for("READY", timeout=5)
        prefix = b"w" * 4094
        child.send(prefix)
        if raw:
            child.send_line("yz")
            accepted = prefix + b"yz\r"
        else:
            with pytest.raises(ValueError, match="canonical"):
                child.send_line("yz")
            child.send_line("y")
            accepted = prefix + b"y\n"
        child.wait_for(hashlib.sha256(accepted).hexdigest(), timeout=5)
        assert child.wait_exit(timeout=5) == 0


@pytest.mark.skipif(
    sys.platform != "linux", reason="Linux N_TTY editing and byte limit"
)
@pytest.mark.parametrize("utf8", [False, True], ids=["byte-erase", "utf8-erase"])
def test_send_line_admission_tracks_edits_and_completed_lines(
    utf8: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux erase frees one byte or a whole scalar according to the slave mode."""
    import hashlib
    import termios

    monkeypatch.delattr(termios, "IUTF8", raising=False)

    program = """
import hashlib, os, sys, termios
mode = termios.tcgetattr(0)
flag = getattr(termios, 'IUTF8', 0o40000)
mode[0] = (mode[0] | flag) if sys.argv[1] == 'utf8' else (mode[0] & ~flag)
mode[3] = (mode[3] | termios.ICANON | termios.IEXTEN) & ~termios.ECHO
termios.tcsetattr(0, termios.TCSANOW, mode)
os.write(1, b'READY')
for i in range(4):
    data = os.read(0, 8192)
    os.write(1, b'\\r\\n' + hashlib.sha256(data).hexdigest().encode())
"""
    mode = "utf8" if utf8 else "bytes"
    with vt.spawn([sys.executable, "-u", "-c", program, mode]) as child:
        child.wait_for("READY", timeout=5)
        stem = b"w" * 4091
        child.send(stem + "界".encode())
        with pytest.raises(ValueError, match="canonical"):
            child.send_line("日")
        child.send(b"\x7f")
        if utf8:
            child.send_line("日X")
            first = stem + "日X\n".encode()
        else:
            with pytest.raises(ValueError, match="canonical"):
                child.send_line("日X")
            child.send_line("XY")
            first = stem + "界".encode()[:-1] + b"XY\n"
        child.wait_for(hashlib.sha256(first).hexdigest(), timeout=5)
        child.send(b"ignored\x15")
        second = "界" * 1365
        child.send_line(second)
        child.wait_for(hashlib.sha256((second + "\n").encode()).hexdigest(), timeout=5)
        for prefix, retained in (
            ("a.abc界", b"a." if utf8 else "a.abc界".encode()),
            ("abcא", "abcא".encode()),
        ):
            child.send(prefix.encode() + b"22\x17")
            suffix = "x" * (4095 - len(retained))
            with pytest.raises(ValueError, match="canonical"):
                child.send_line(suffix + "x")
            child.send_line(suffix)
            edited = retained + suffix.encode() + b"\n"
            child.wait_for(hashlib.sha256(edited).hexdigest(), timeout=5)
        assert child.wait_exit(timeout=5) == 0
