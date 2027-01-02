"""Native process and stream boundary checks."""

from __future__ import annotations

import errno
import hashlib
import os
import pathlib
import sys
import time
import typing as t
from collections import abc

import pytest

import libvt as vt

if t.TYPE_CHECKING:
    from libvt.frame import CellPixels, Size
    from libvt.session import Capture, Completed


def test_session_drives_a_master_above_the_select_limit(
    monkeypatch: pytest.MonkeyPatch,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """A host with many open files can still read and write an echoing PTY."""
    if sys.platform == "win32":
        pytest.skip("POSIX PTY descriptors")
    import fcntl
    import resource

    soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft != resource.RLIM_INFINITY and soft <= 1024:
        pytest.skip("descriptor limit does not permit a high master")
    openpty = os.openpty

    def open_high_master() -> tuple[int, int]:
        master, slave = openpty()
        try:
            return fcntl.fcntl(master, fcntl.F_DUPFD_CLOEXEC, 1024), slave
        except BaseException:
            os.close(slave)
            raise
        finally:
            os.close(master)

    monkeypatch.setattr(os, "openpty", open_high_master)
    with vt.spawn([sys.executable, "-c", "print(input()[::-1])"]) as p:
        p.send_line("pine")
        p.drain(timeout=vt_timeout(10))
        assert p.wait_eof(timeout=vt_timeout(10)).lines[:2] == ("pine", "enip")
        assert p.wait_exit(timeout=vt_timeout(10)) == 0


def test_process_ack_and_rejected_resize() -> None:
    """A real child acknowledges input after an invalid resize."""
    program = "import sys; print('READY'); word=input(); print('ACK:'+word[::-1])"
    with vt.spawn([sys.executable, "-u", "-c", program], rows=5, cols=20) as p:
        assert p.wait_for("READY", timeout=5).text == "READY"
        with pytest.raises(ValueError, match="positive"):
            p.resize(rows=0, cols=18)
        assert p.frame.cols == 20 and p.host_size == (5, 20)
        with p.observe() as seen:
            p.send_line("pine")
            assert "ACK:enip" in seen.wait_for_appearance("ACK:enip", timeout=5).lines
        assert p.wait_exit(timeout=5) == 0
        assert "ACK:enip" in p.wait_eof(timeout=5).lines
        assert b"ACK:enip" in p.capture().raw_tail


def test_a_session_wait_survives_a_wide_screen_with_full_scrollback() -> None:
    """The private observer behind a wait is not ended by scrollback it shares."""
    program = (
        "import sys\n"
        "for i in range(2200):\n"
        "    print('line', i)\n"
        "print('READY', flush=True)\n"
        "input()\n"
        "print('DONE', flush=True)\n"
        "input()\n"
    )
    with vt.spawn([sys.executable, "-u", "-c", program], rows=24, cols=250) as p:
        p.wait_for("READY", timeout=10)
        p.send_line("go")
        p.wait_for("DONE", timeout=10)


@pytest.mark.skipif(
    os.name != "posix", reason="POSIX descendant owns an inherited slave"
)
def test_direct_exit_precedes_last_publication(tmp_path: pathlib.Path) -> None:
    """Observe how this controlling PTY handles slave writes after leader exit."""
    gate = tmp_path / "leader-exited"
    receipt = tmp_path / "slave-write"
    program = """import os, pathlib, signal, sys, time
signal.signal(signal.SIGHUP, signal.SIG_IGN)
print('READY', flush=True)
input()
if os.fork(): os._exit(17)
gate, receipt = map(pathlib.Path, sys.argv[1:])
deadline = time.monotonic() + 5
while not gate.exists() and time.monotonic() < deadline: time.sleep(.01)
try: outcome = str(os.write(1, b'LATE'))
except OSError as exc: outcome = f'errno={exc.errno}'
pending = receipt.with_suffix('.pending')
pending.write_text(outcome, encoding='ascii')
pending.replace(receipt)
"""
    with vt.spawn([sys.executable, "-u", "-c", program, gate, receipt]) as process:
        process.wait_for("READY", timeout=4)
        process.send_line("go")
        assert process.wait_exit(timeout=4) == 17
        gate.touch()
        final = process.wait_eof(timeout=4)
        deadline = time.monotonic() + 4
        while not receipt.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        outcome = receipt.read_text(encoding="ascii")
        if sys.platform.startswith("freebsd"):
            assert outcome == f"errno={errno.ENXIO}"
            assert "LATE" not in final.text
        elif sys.platform == "darwin":
            assert outcome == f"errno={errno.EIO}"
            assert "LATE" not in final.text
        else:
            assert outcome == "4"
            assert "LATE" in final.text
        assert "READY" in final.text and process.capture().eof


def test_native_resize_failure_after_acceptance() -> None:
    """A failed local commit reports the host size and last published frame."""
    from libvt import events
    from libvt.errors import BackendError

    def reject_resize(event: events.Event) -> None:
        if isinstance(event, events.Resized):
            msg = "frontend refused accepted size"
            raise MemoryError(msg)  # noqa: TRY004 - inject a post-acceptance failure

    with vt.spawn(
        [
            sys.executable,
            "-u",
            "-c",
            "import os,time; os.write(1, b'READY'); time.sleep(30)",
        ],
        rows=3,
        cols=12,
        on_event=reject_resize,
    ) as process:
        previous = process.wait_for("READY", timeout=4)
        with pytest.raises(BackendError) as failed:
            process.resize(rows=4, cols=17)
        assert process.host_size == (4, 17)
        assert failed.value.operation == "resize"
        assert failed.value.capture.frame is previous
        assert failed.value.capture.end_reason == "error"


def test_cancel_async_launch_reaps_owned_child(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancellation during startup waits for the owned child's cleanup."""
    import asyncio
    import contextlib
    import threading

    from libvt import aio, session

    entered = threading.Event()
    released = threading.Event()
    closed = threading.Event()
    original = session.spawn
    contexts = []

    def delayed(
        argv: session.Argv, **options: t.Unpack[session.SpawnOptions]
    ) -> contextlib.AbstractContextManager[session.Process]:
        @contextlib.contextmanager
        def start() -> abc.Generator[session.Process, None, None]:
            with original(argv, **options) as process:
                entered.set()
                assert released.wait(4)
                yield process
            closed.set()

        context = start()
        contexts.append(context)
        return context

    monkeypatch.setattr(session, "spawn", delayed)

    async def check() -> None:
        async def launch() -> None:
            async with aio.spawn([sys.executable, "-c", "import time; time.sleep(20)"]):
                pytest.fail("cancelled launch yielded a process")

        task = asyncio.create_task(launch())
        assert await asyncio.to_thread(entered.wait, 4)
        task.cancel()
        released.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()

    try:
        asyncio.run(check())
    finally:
        for context in contexts:
            context.__exit__(None, None, None)


@pytest.mark.parametrize("budget", [0, 9, 90000])
def test_completed_raw_capture_uses_the_launch_budget(budget: int) -> None:
    """Capture preserves the exact byte suffix, total, child status and frame."""
    from libvt.errors import ProcessFailed

    child = [
        sys.executable,
        "-u",
        "-c",
        (
            "import os\n"
            "data = b'X' * 70000 + b'ACK.done'\n"
            "sent = 0\n"
            "while sent < len(data):\n"
            "    sent += os.write(1, data[sent:])\n"
            "raise SystemExit(17)"
        ),
    ]
    result = vt.run(
        child,
        rows=2,
        cols=16,
        config=vt.Config(scrollback=2),
        raw_limit=budget,
        timeout=20,
    )
    assert len(result.frame.history) <= 2
    original = b"X" * 70000 + b"ACK.done"
    if os.name == "posix":
        assert result.capture.raw_total == len(original)
        assert result.capture.raw_tail == (original[-budget:] if budget else b"")
    assert result.capture.raw_total > 0
    assert len(result.capture.raw_tail) == min(budget, result.capture.raw_total)
    assert result.capture.truncated is (budget < result.capture.raw_total)
    assert "ACK.done" in result.frame.text and result.capture.eof
    with pytest.raises(ProcessFailed) as caught:
        result.check_returncode()
    assert caught.value.result is result and caught.value.returncode == 17


@pytest.mark.parametrize("asynchronous", [False, True])
def test_one_shot_early_peer_exit_counts_native_input(
    asynchronous: bool, tmp_path: pathlib.Path
) -> None:
    """An early child returns its own status while input delivery stays observable."""
    import asyncio

    from libvt import aio
    from libvt.backends import PosixPty

    marker = tmp_path / "early"
    command = [
        sys.executable,
        "-u",
        "-c",
        (
            f"import pathlib; pathlib.Path({str(marker)!r}).write_bytes(b'exited'); "
            "print('EARLY'); raise SystemExit(17)"
        ),
    ]
    payload = b"x" * 70_000
    backend = PosixPty(mode="raw") if os.name == "posix" else None
    if asynchronous:
        result = asyncio.run(
            aio.run(command, input=payload, backend=backend, raw_limit=0, timeout=8)
        )
    else:
        result = vt.run(command, input=payload, backend=backend, raw_limit=0, timeout=8)
    assert marker.read_bytes() == b"exited"
    assert result.returncode == 17 and result.capture.eof
    assert result.capture.raw_total > 0 and result.capture.raw_tail == b""
    delivery = result.input_delivery
    assert delivery and delivery.requested_bytes == len(payload)
    assert 0 <= delivery.accepted_bytes <= delivery.requested_bytes
    assert delivery.complete == (delivery.accepted_bytes == len(payload))
    if sys.platform.startswith("linux"):
        assert not delivery.complete
        assert "EARLY" in result.frame.text


@pytest.fixture
def verify_volume_wire(
    monkeypatch: pytest.MonkeyPatch,
) -> abc.Callable[[Capture, bytes | None], None]:
    """Check native reads against the capture and any expected output."""
    if sys.platform == "win32":
        pytest.skip("native PTY read observation requires POSIX")
    from libvt._posix import Channel

    observed = hashlib.sha256()
    read = Channel.read

    def watch(channel: Channel) -> bytes | None:
        chunk = read(channel)
        if chunk:
            observed.update(chunk)
        return chunk

    monkeypatch.setattr(Channel, "read", watch)

    def verify(capture: Capture, expected: bytes | None) -> None:
        wire = capture.raw_tail
        assert capture.eof and capture.raw_total == len(wire)
        assert hashlib.sha256(wire).digest() == observed.digest()
        if expected is None:
            return
        if sys.platform.startswith("freebsd"):
            # The native line discipline can ring the bell under input pressure.
            assert wire.replace(b"\x07", b"") == expected
        else:
            assert wire == expected

    return verify


@pytest.mark.parametrize("asynchronous", [False, True])
def test_one_shot_streams_past_admission_bound_and_records_deadline(
    asynchronous: bool,
    monkeypatch: pytest.MonkeyPatch,
    verify_volume_wire: abc.Callable[[Capture, bytes], None],
) -> None:
    """Input larger than the queue reaches a cooperative reader exactly once."""
    import asyncio

    if sys.platform == "win32":
        pytest.skip("raw POSIX PTY")
    from libvt import _posix, aio
    from libvt.backends import PosixPty
    from libvt.errors import WaitTimeout

    payload = (bytes(range(256)) * 32769) + b"end"
    backend = PosixPty(mode="raw")
    command = [
        sys.executable,
        "-u",
        "-c",
        (
            "import hashlib, os, sys\n"
            f"left={len(payload)}\n"
            "h=hashlib.sha256()\n"
            "while left:\n"
            "    block=os.read(0,min(32768,left))\n"
            "    if not block: raise SystemExit(7)\n"
            "    h.update(block); left -= len(block)\n"
            "print(h.hexdigest())"
        ),
    ]
    if asynchronous:
        result = asyncio.run(
            aio.run(
                command,
                input=payload,
                backend=backend,
                timeout=90,
                raw_limit=len(payload),
            )
        )
    else:
        result = vt.run(
            command, input=payload, backend=backend, timeout=90, raw_limit=len(payload)
        )
    digest = hashlib.sha256(payload).hexdigest()
    verify_volume_wire(result.capture, digest.encode("ascii") + b"\n")
    assert result.returncode == 0 and digest in result.frame.text
    assert result.input_delivery and result.input_delivery.complete
    assert result.input_delivery.accepted_bytes == len(payload)
    waited: list[int] = []
    native_wait = _posix.Channel.wait

    def wait_channel(channel: _posix.Channel) -> int:
        status = native_wait(channel)
        waited.append(channel.pid)
        return status

    monkeypatch.setattr(_posix.Channel, "wait", wait_channel)
    stall = [
        sys.executable,
        "-u",
        "-c",
        "import time; print('STALLED'); time.sleep(30)",
    ]
    if asynchronous:
        with pytest.raises(WaitTimeout) as timed:
            asyncio.run(
                aio.run(stall, input=payload, backend=backend, timeout=1, raw_limit=0)
            )
    else:
        with pytest.raises(WaitTimeout) as timed:
            vt.run(stall, input=payload, backend=backend, timeout=1, raw_limit=0)
    error = timed.value
    # The one-shot deadline begins before native startup. It can precede any output.
    assert error.phase == "drain"
    assert error.capture and error.capture.end_reason in ("closed", "eof")
    assert error.capture.raw_tail == b""
    (pid,) = waited
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_one_shot_chunked_native_console_lines(
    asynchronous: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The native console receives all complete lines across admission boundaries."""
    import asyncio

    from libvt import aio, session

    monkeypatch.setattr(session, "_MAX_PENDING_INPUT", 71)
    expected = [f"line-{index:03}" for index in range(28)]
    payload = "".join(f"{line}\r" for line in expected)
    command = [
        sys.executable,
        "-u",
        "-c",
        (
            f"lines=[input() for _ in range({len(expected)})]; "
            f"print('LINES_OK' if lines=={expected!r} else 'DIFFERENT')"
        ),
    ]
    if asynchronous:
        result = asyncio.run(aio.run(command, input=payload, timeout=10))
    else:
        result = vt.run(command, input=payload, timeout=10)
    assert result.returncode == 0 and "LINES_OK" in result.frame.text
    assert result.input_delivery == session.InputDelivery(len(payload), len(payload))


def _blocked_reader(gate: pathlib.Path, count: int) -> list[str]:
    return [
        sys.executable,
        "-u",
        "-c",
        """import hashlib, os, pathlib, sys, time
gate=pathlib.Path(sys.argv[1])
print('READY', flush=True)
while not gate.exists(): time.sleep(.005)
print('FLASH', flush=True)
while not gate.with_suffix('.read').exists(): time.sleep(.005)
h=hashlib.sha256()
left=int(sys.argv[2])
while left:
    block=os.read(0,min(8192,left))
    if not block: raise SystemExit(5)
    left-=len(block)
    h.update(block)
print(h.hexdigest(), flush=True)
""",
        str(gate),
        str(count),
    ]


@pytest.mark.skipif(os.name != "posix", reason="raw POSIX PTY backpressure")
def test_live_drain_timeout_preserves_read_progress_and_retries(
    tmp_path: pathlib.Path,
) -> None:
    """An independent guest write stays visible while the OS input queue is full."""
    import hashlib

    from libvt.backends import PosixPty
    from libvt.errors import WaitTimeout

    gate = tmp_path / "emit"
    wire = bytes(range(256)) * 256
    with vt.spawn(
        _blocked_reader(gate, len(wire)), backend=PosixPty(mode="raw"), raw_limit=0
    ) as p:
        p.wait_for("READY", timeout=4)
        source = bytearray(wire)
        p.send(source)
        source.clear()
        with pytest.raises(WaitTimeout) as stalled:
            p.drain(timeout=0.05)
        assert stalled.value.phase == "drain" and p.returncode is None
        assert "READY" in stalled.value.frame.text
        capture = stalled.value.capture
        assert capture and capture.raw_total > 0 and capture.raw_tail == b""
        gate.touch()
        assert "FLASH" in p.wait_for("FLASH", timeout=4).text
        assert not p.capture().eof
        gate.with_suffix(".read").touch()
        p.drain(timeout=4)
        assert hashlib.sha256(wire).hexdigest() in p.wait_eof(timeout=4).text
        assert p.wait_exit(timeout=4) == 0
    with pytest.raises(ProcessLookupError):
        os.kill(p.pid, 0)


@pytest.mark.skipif(os.name != "posix", reason="raw POSIX PTY backpressure")
def test_cancelling_blocked_native_admission_sends_no_prefix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """A cancelled second send cannot precede the next admitted sentinel."""
    import asyncio
    import hashlib

    from libvt import aio, session
    from libvt.backends import PosixPty
    from libvt.errors import WaitTimeout

    gate = tmp_path / "emit"
    first = b"x" * 65536
    monkeypatch.setattr(session, "_MAX_PENDING_INPUT", len(first))

    async def exercise() -> None:
        async with aio.spawn(
            _blocked_reader(gate, len(first) + 1),
            backend=PosixPty(mode="raw"),
            raw_limit=0,
        ) as p:
            await p.wait_for("READY", timeout=4)
            await p.send(first)
            with pytest.raises(WaitTimeout) as stalled:
                await p.drain(timeout=0.05)
            assert stalled.value.phase == "drain"
            assert "READY" in stalled.value.frame.text
            capture = stalled.value.capture
            assert capture and capture.raw_total > 0 and capture.raw_tail == b""
            blocked = asyncio.create_task(p.send(b"z" * len(first)))
            gate.touch()
            assert "FLASH" in (await p.wait_for("FLASH", timeout=4)).text
            assert not blocked.done()
            blocked.cancel()
            with pytest.raises(asyncio.CancelledError):
                await blocked
            gate.with_suffix(".read").touch()
            await p.send(b"!")
            await p.drain(timeout=4)
            final = await p.wait_eof(timeout=4)
            assert hashlib.sha256(first + b"!").hexdigest() in final.text
            assert await p.wait_exit(timeout=4) == 0
        with pytest.raises(ProcessLookupError):
            os.kill(p.pid, 0)

    asyncio.run(exercise())


@pytest.mark.skipif(os.name != "posix", reason="POSIX line discipline echo")
@pytest.mark.parametrize("asynchronous", [False, True])
def test_cooked_input_keeps_the_echo_and_final_ack(
    asynchronous: bool, verify_volume_wire: abc.Callable[[Capture, bytes | None], None]
) -> None:
    """Check the child's input, final acknowledgment and the captured native echo."""
    import asyncio

    from libvt import aio

    line = b"a" * 63 + b"\n"
    payload = line * 1250 + b"END\n"
    command = [
        sys.executable,
        "-u",
        "-c",
        (
            "import hashlib,sys,termios\ndigest=hashlib.sha256()\ncount=0\n"
            "for line in sys.stdin.buffer:\n"
            " digest.update(line)\n"
            " if line==b'END\\n': break\n"
            " count+=1\n"
            "else: raise SystemExit(1)\n"
            "print('CHILD-SHA256',digest.hexdigest())\n"
            # FreeBSD can revoke unread slave output when the session leader exits.
            "print('COOKED-ACK',count)\ntermios.tcdrain(1)"
        ),
    ]
    digest = b"CHILD-SHA256 " + hashlib.sha256(payload).hexdigest().encode("ascii")
    ack = b"COOKED-ACK 1250\r\n"
    reply = digest + b"\r\n" + ack
    expected = payload.replace(b"\n", b"\r\n") + reply
    capacity = len(expected) + len(payload)
    if asynchronous:

        async def exercise() -> Capture:
            async with aio.spawn(command, raw_limit=capacity) as child:
                await child.send(line * 1024)
                await child.drain(timeout=120)
                for _ in range(226):
                    await child.send(line)
                await child.send(b"END\n")
                await child.drain(timeout=120)
                capture = await child.wait_closed(timeout=120)
                assert await child.wait_exit(timeout=120) == 0
                return capture

        capture = asyncio.run(exercise())
    else:
        result = vt.run(command, input=payload, raw_limit=capacity, timeout=120)
        assert result.returncode == 0 and result.input_delivery
        assert result.input_delivery.complete
        capture = result.capture

    assert capture.raw_tail.endswith(ack)
    assert capture.raw_tail.endswith(reply)
    assert "COOKED-ACK 1250" in capture.frame.text
    # FreeBSD can discard echo bytes under pressure after accepting the input.
    verify_volume_wire(
        capture, None if sys.platform.startswith("freebsd") else expected
    )


@pytest.mark.skipif(os.name != "posix", reason="POSIX direct child reaping")
def test_cancel_native_one_shot_while_input_is_blocked(
    tmp_path: pathlib.Path,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """Cancellation joins the blocked input owner and reaps the native process."""
    import asyncio
    import concurrent.futures

    from libvt import aio
    from libvt.backends import PosixPty

    pidfile = tmp_path / "pid"
    command = [
        sys.executable,
        "-u",
        "-c",
        (
            "import os,pathlib,sys,time;p=pathlib.Path(sys.argv[1]);os.read(0,1);"
            "q=p.with_suffix('.tmp');q.write_text(str(os.getpid()));q.replace(p);"
            "print('BUSY')\nwhile p.exists(): time.sleep(.005)"
        ),
        str(pidfile),
    ]

    async def exercise() -> None:
        # Closing the child must not queue behind the write that close releases.
        loop = asyncio.get_running_loop()
        loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=1))
        running = asyncio.create_task(
            aio.run(command, input=b"k" * 200_000, backend=PosixPty(mode="raw"))
        )
        try:
            async with asyncio.timeout(vt_timeout(10)):
                while not pidfile.exists():
                    await asyncio.sleep(0.005)
        finally:
            running.cancel()
            try:
                done, _ = await asyncio.wait([running], timeout=vt_timeout(10))
                assert running in done
                with pytest.raises(asyncio.CancelledError):
                    await running
                with pytest.raises(ProcessLookupError):
                    os.kill(int(pidfile.read_bytes()), 0)
            finally:
                pidfile.unlink(missing_ok=True)
                await asyncio.gather(running, return_exceptions=True)

    asyncio.run(exercise())


@pytest.mark.parametrize("asynchronous", [False, True])
def test_completed_input_receipts_distinguish_empty_and_absent(
    asynchronous: bool,
) -> None:
    """No offered bytes and an explicit empty send remain distinguishable."""
    import asyncio

    from libvt import aio, session

    command = [sys.executable, "-c", "pass"]
    for value, expected in ((None, None), (b"", session.InputDelivery(0, 0))):
        if asynchronous:
            completed = asyncio.run(
                aio.run(command, input=value, check=True, timeout=5)
            )
        else:
            completed = vt.run(command, input=value, check=True, timeout=5)
        assert completed.input_delivery == expected


@pytest.mark.skipif(os.name != "posix", reason="controlling POSIX terminal")
def test_cbreak_child_observes_geometry_job_control_and_input() -> None:
    """A foreground child receives bytes immediately and still handles Ctrl-C."""
    import asyncio

    from libvt import aio
    from libvt.backends import PosixPty

    command = [
        sys.executable,
        "-u",
        "-c",
        """import os, signal, sys, termios, time
fd=os.open('/dev/tty', os.O_RDWR)
rows,cols=termios.tcgetwinsize(fd)
attr=termios.tcgetattr(fd)[3]
flags=[bool(attr & mode) for mode in (termios.ICANON, termios.ISIG, termios.ECHO)]
print('CTTY',os.tcgetpgrp(fd)==os.getpid(),f'{rows}x{cols}',*flags)
def resized(*_):
    print('SIZE %sx%s' % termios.tcgetwinsize(fd),flush=True)
signal.signal(signal.SIGWINCH,resized)
signal.signal(signal.SIGINT,lambda *_:sys.exit(19))
os.write(1,b'\\x1b[6n')
answer=b''
while not answer.endswith(b'R'): answer+=os.read(fd,1)
print('CPR='+answer.hex(),flush=True)
while True: time.sleep(.01)
""",
    ]

    async def exercise() -> None:
        async with aio.spawn(
            command, rows=5, cols=64, backend=PosixPty(mode="cbreak")
        ) as p:
            startup = await p.wait_for("CPR=1b5b323b3152", timeout=5)
            assert "CTTY True 5x64 False True False" in startup.text
            assert "CPR=1b5b323b3152" in startup.text
            await p.resize(rows=6, cols=72)
            assert "SIZE 6x72" in (await p.wait_for("SIZE 6x72", timeout=5)).text
            await p.send(b"\x03")
            assert await p.wait_exit(timeout=5) == 19
            assert p.returncode == 19
            assert (await p.wait_closed(timeout=5)).eof

    asyncio.run(exercise())


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux PTY master EIO")
def test_live_master_eio_preserves_the_error_and_previous_prefix(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only loss of every slave maps Linux EIO to EOF; a live read error survives."""
    from libvt import _posix
    from libvt.errors import BackendError

    gate = tmp_path / "write"
    command = [
        sys.executable,
        "-u",
        "-c",
        (
            "import pathlib,sys,time\np=pathlib.Path(sys.argv[1]); print('ACCEPTED')\n"
            "while not p.exists(): time.sleep(.005)\nprint('MORE');time.sleep(20)"
        ),
        str(gate),
    ]
    with vt.spawn(command) as child:
        child.wait_for("ACCEPTED", timeout=5)
        channel = child._ch
        assert isinstance(channel, _posix.Channel)
        master = channel.fd
        original_read = os.read
        cause = OSError(errno.EIO, "injected live-device failure")

        def read(fd: int, n: int) -> bytes:
            if fd == master:
                raise cause
            return original_read(fd, n)

        monkeypatch.setattr(os, "read", read)
        gate.touch()
        with pytest.raises(BackendError) as failed:
            child.wait_closed(timeout=5)
        assert failed.value.__cause__ is cause
        assert (
            failed.value.operation == "read"
            and failed.value.capture.end_reason == "error"
        )
        assert b"ACCEPTED" in failed.value.capture.raw_tail
        assert not child.eof


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux PTY master EIO")
def test_live_write_failure_keeps_the_native_error_and_readable_guest(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure on the input direction leaves the output stream available."""
    from libvt import _posix
    from libvt.errors import BackendError

    finish = tmp_path / "finish"
    program = (
        "import pathlib, sys, time\n"
        "p=pathlib.Path(sys.argv[1]); print('OPEN', flush=True)\n"
        "while not p.exists(): time.sleep(.005)\n"
        "print('FINISHED', flush=True)"
    )
    with vt.spawn([sys.executable, "-c", program, str(finish)]) as child:
        child.wait_for("OPEN", timeout=5)
        channel = child._ch
        assert isinstance(channel, _posix.Channel)
        native_write = os.write
        cause = OSError(errno.EIO, "live master write failed")

        def write(fd: int, data: memoryview) -> int:
            if fd == channel.fd:
                raise cause
            return native_write(fd, data)

        monkeypatch.setattr(os, "write", write)
        child.send(b"x")
        with pytest.raises(BackendError) as failed:
            child.drain(timeout=5)
        assert failed.value.operation == "write" and failed.value.__cause__ is cause
        assert failed.value.capture.raw_tail.startswith(b"OPEN")
        with pytest.raises(BackendError):
            child.send(b"y")
        assert not child.eof and child.returncode is None
        finish.touch()
        assert child.wait_exit(timeout=5) == 0
        assert b"FINISHED" in child.wait_closed(timeout=5).raw_tail


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux PTY hangup")
def test_master_write_eio_after_hangup_reports_input_closure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Distinguish a failed native write after the last slave has closed."""
    from libvt import _posix
    from libvt.errors import ClosedSession

    program = "import os,time\nfor fd in (0,1,2): os.close(fd)\ntime.sleep(30)"
    with vt.spawn([sys.executable, "-c", program]) as child:
        child.wait_eof(timeout=5)
        channel = child._ch
        assert isinstance(channel, _posix.Channel)
        assert channel._hung_up() and child.returncode is None
        cause = OSError(errno.EIO, "lost PTY slave")
        native_write = os.write

        def write(fd: int, data: memoryview) -> int:
            if fd == channel.fd:
                raise cause
            return native_write(fd, data)

        monkeypatch.setattr(os, "write", write)
        with memoryview(b"x") as data, pytest.raises(ClosedSession) as failed:
            channel.write(data)
        assert failed.value.__cause__ is cause


def test_close_preserves_bytes_already_in_the_hung_up_native_channel(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """Native master reads cover every accepted guest byte across concurrent close."""
    import threading

    if sys.platform != "linux":
        pytest.skip("Linux retained master bytes")
    from libvt import _posix
    from libvt.backends import PosixPty
    from libvt.errors import ClosedSession, WaitTimeout

    accepted = tmp_path / "accepted"
    release = threading.Event()
    started = threading.Event()
    freeing = threading.Event()
    release_fd = threading.Event()
    program = (
        "import os,pathlib,sys,time\n"
        "wire=b'0123456789abcdef'*512+b'TAIL_END'\n"
        "printn=os.write(1,wire)\n"
        "p=pathlib.Path(sys.argv[1]);q=p.with_suffix('.tmp');"
        "q.write_text(str(printn));q.replace(p)\n"
        "time.sleep(30)"
    )
    native_read = _posix.Channel.read
    native_close = _posix.Channel.close

    def gated_read(channel: _posix.Channel) -> bytes | None:
        started.set()
        assert release.wait(vt_timeout(25))
        return native_read(channel)

    monkeypatch.setattr(_posix.Channel, "read", gated_read)

    def gated_close(channel: _posix.Channel) -> None:
        freeing.set()
        assert release_fd.wait(vt_timeout(25))
        native_close(channel)

    monkeypatch.setattr(_posix.Channel, "close", gated_close)
    command = [sys.executable, "-u", "-c", program, str(accepted)]
    with vt.spawn(command, backend=PosixPty(mode="raw"), raw_limit=10000) as p:
        closer = threading.Thread(target=p.close)
        try:
            deadline = time.monotonic() + vt_timeout(10)
            while not accepted.exists() and time.monotonic() < deadline:
                time.sleep(0.005)
            assert accepted.exists() and int(accepted.read_bytes()) == 8200
            assert started.wait(vt_timeout(10))
            assert p.capture().raw_total == 0
            closer.start()
            assert p.wait_exit(timeout=vt_timeout(10)) < 0
            with pytest.raises(WaitTimeout) as blocked:
                p.wait_closed(timeout=0.01)
            assert blocked.value.phase == "close"
            release.set()
            assert freeing.wait(vt_timeout(10))
            with pytest.raises(WaitTimeout) as trailer:
                p.wait_closed(timeout=0.01)
            assert trailer.value.capture and trailer.value.capture.raw_total == 8200
        finally:
            release.set()
            release_fd.set()
            if closer.ident:
                closer.join(vt_timeout(10))
        assert not closer.is_alive()
        capture = p.wait_closed(timeout=vt_timeout(10))
        assert capture.raw_tail == b"0123456789abcdef" * 512 + b"TAIL_END"
        assert capture.raw_total == 8200 and "TAIL_END" in capture.frame.text
        assert capture.end_reason == "closed" and capture.eof
        with pytest.raises(ClosedSession):
            p.wait_eof(timeout=0)


@pytest.mark.skipif(
    os.name != "posix", reason="POSIX terminal and process signal masks"
)
def test_exec_restores_blocked_sigpipe_and_foreground_signal() -> None:
    """An embedding process may ignore and block signals before opening the PTY."""
    import json
    import signal
    import subprocess

    if sys.platform == "win32":
        pytest.skip("POSIX process signal masks")
    program = """import json,signal
import libvt as vt
signals=[signal.SIGPIPE,signal.SIGINT]
for sig in signals:
    signal.signal(sig,signal.SIG_IGN)
signal.pthread_sigmask(signal.SIG_BLOCK, signals)
out=[]
for sig in signals:
    result=vt.run(['/bin/sh','-c',f'kill -{int(sig)} $$; echo SURVIVED'],timeout=5)
    out.append([result.returncode,result.frame.text,result.capture.eof])
print(json.dumps(out))
"""

    data = subprocess.check_output([sys.executable, "-I", "-c", program], timeout=15)
    assert json.loads(data) == [
        [-int(sig), "", True] for sig in (signal.SIGPIPE, signal.SIGINT)
    ]


def test_native_wait_failure_retains_diagnostics_and_leaves_child_live() -> None:
    """A native wait can time out on a partial OSC, then collect later child output."""
    from libvt.errors import WaitTimeout

    command = [
        sys.executable,
        "-u",
        "-c",
        (
            "import sys;print('READY',flush=True);sys.stdout.write('\\x1b]0;partial');"
            "sys.stdout.flush();input();print('\\x07ACK',flush=True)"
        ),
    ]
    with vt.spawn(command, raw_limit=128) as child:
        child.wait_for("READY", timeout=5)
        if os.name == "posix":
            deadline = time.monotonic() + 5
            while not child.capture().raw_tail.endswith(b"\x1b]0;partial"):
                if time.monotonic() >= deadline:
                    pytest.fail("child did not emit the unfinished OSC")
                time.sleep(0.005)
        with pytest.raises(WaitTimeout) as timeout:
            child.wait_for("missing", timeout=0.03, attach_note=False)
        error = timeout.value
        assert error.capture and not error.capture.eof and error.condition == "missing"
        if os.name == "posix":
            assert error.parser_state == "osc" and error.recent_bytes.endswith(
                b"0;partial"
            )
        child.send_key("enter")
        assert "ACK" in child.wait_for("ACK", timeout=5).text
        assert child.wait_exit(timeout=5) == 0


@pytest.mark.parametrize("asynchronous", [False, True])
def test_launch_rejects_invalid_values_before_opening_native_resources(
    monkeypatch: pytest.MonkeyPatch, asynchronous: bool
) -> None:
    """Invalid host inputs never reach native probing or child creation."""
    import asyncio
    import json

    from libvt import aio, session

    def unexpected(*args: object) -> t.Never:
        pytest.fail("validated arguments reached the native backend")

    monkeypatch.setattr(session, "probe", unexpected)
    for raw, error in (
        ('{"timeout":true}', ValueError),
        ('{"timeout":-0.1}', ValueError),
        ('{"timeout":NaN}', ValueError),
        ('{"timeout":Infinity}', ValueError),
        ('{"timeout":"2"}', ValueError),
        ('{"input":[1]}', TypeError),
        ('{"sync_timeout":NaN}', ValueError),
        ('{"sync_timeout":true}', ValueError),
        ('{"env":[["A","B"]]}', TypeError),
        ('{"env":{"A":3}}', TypeError),
        ('{"env":{"A=B":"value"}}', ValueError),
        ('{"config":true}', TypeError),
        ('{"rows":true}', ValueError),
        ('{"cols":65536}', ValueError),
        ('{"raw_limit":false}', ValueError),
        ('{"cell_pixels":[0,22]}', ValueError),
    ):
        options = json.loads(raw)
        if asynchronous:
            with pytest.raises(error):
                asyncio.run(aio.run([sys.executable], **options))
        else:
            with pytest.raises(error):
                vt.run([sys.executable], **options)
    if os.name == "nt":
        with pytest.raises(ValueError, match="duplicate"):
            vt.run([sys.executable], env={"Path": "one", "PATH": "two"})
    for argv in ('"ls"', "123"):
        with pytest.raises(TypeError, match="argument sequence"):
            vt.run(json.loads(argv))
    for argv in ('[""]', "[]", '["ok","a\\u0000b"]', "[12]"):
        with pytest.raises(ValueError, match=r"text|executable"):
            vt.run(json.loads(argv))
    with pytest.raises(TypeError, match="text path"):
        vt.run([sys.executable], cwd=b"/tmp")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="text path"):
        vt.run([sys.executable], cwd="broken\x00dir")


def test_invalid_live_deadlines_do_not_consume_input_or_publish() -> None:
    """A bad timeout leaves the observer and writable endpoint usable."""
    import asyncio
    import math

    from libvt import aio

    async def exercise() -> None:
        reader = asyncio.StreamReader()
        async with aio.attach(reader) as stream, stream.observe() as changes:
            with pytest.raises(ValueError, match="timeout"):
                await changes.wait_for("", timeout=math.nan)
            with pytest.raises(ValueError, match="timeout"):
                await stream.wait_closed(timeout=-1)
            reader.feed_data(b"OK")
            assert (await changes.wait_for("OK", timeout=2)).text == "OK"

    asyncio.run(exercise())


def test_host_geometry_counts_and_limits_are_integers() -> None:
    """Integer subclasses can declare geometry, while booleans cannot size a PTY."""
    import enum
    import json

    from libvt.frame import CellPixels

    class Count(enum.IntEnum):
        ROWS = 2
        COLS = 6

    term = vt.Terminal(rows=Count.ROWS, cols=Count.COLS)
    assert term.frame.size == (2, 6)
    assert type(term.frame.size.rows) is int
    for raw in ("true", "false", "2.8", "-1", "null"):
        number = json.loads(raw)
        for name in ("rows", "cols"):
            with pytest.raises(ValueError, match=name):
                vt.Terminal(**{name: number})
        with pytest.raises(ValueError, match="scrollback"):
            vt.Config(scrollback=number)
        with pytest.raises(ValueError, match="max_cells"):
            vt.Limits(max_cells=number)
        with pytest.raises(ValueError, match="pixel"):
            term.resize(rows=2, cols=6, cell_pixels=CellPixels(number, 8))
    assert term.frame.size == (2, 6)


def test_native_long_finite_deadline_waits_for_real_input_and_exit() -> None:
    """A very long timeout can block and wake on publication, drain, exit and EOF."""
    program = (
        "import sys,time;time.sleep(.08);print('READY',flush=True);"
        "text=input();time.sleep(.08);print('SEEN.'+text[::-1],flush=True)"
    )
    with vt.spawn([sys.executable, "-u", "-c", program], sync_timeout=1e100) as child:
        assert "READY" in child.wait_for("READY", timeout=1e100).text
        child.send_line("oven")
        child.drain(timeout=1e100)
        assert child.wait_exit(timeout=1e100) == 0
        capture = child.wait_closed(timeout=1e100)
        assert "SEEN.nevo" in capture.frame.text


@pytest.mark.skipif(os.name != "posix", reason="native POSIX pixel geometry")
@pytest.mark.parametrize("driver", ["spawn", "open_pty"])
def test_native_pixel_geometry_matches_the_accepted_resize(
    driver: str,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """Read native pixels and negotiated resize replies from the same child."""
    import asyncio

    from libvt import aio
    from libvt.backends import PosixPty
    from libvt.frame import CellPixels

    guest = """import fcntl, os, struct, termios
def report(stage, wire):
    size = struct.unpack("HHHH", fcntl.ioctl(0, termios.TIOCGWINSZ, bytes(8)))
    out = f"{stage}:{','.join(map(str, size))}:{wire.hex()}\\r\\n"
    os.write(1, out.encode())
os.write(1, b"\\x1b[?2048h")
report("start", b"")
for stage in ("next", "large", "clear"):
    wire = bytearray()
    while True:
        key = os.read(0, 1)
        if key == b"!": break
        if not key: raise SystemExit(2)
        wire += key
    report(stage, wire)
"""
    argv = [sys.executable, "-u", "-c", guest]
    cases = [
        ("next", CellPixels(7, 11), (4, 32, 224, 44), (44, 224)),
        (
            "large",
            CellPixels(10_000, 30_000),
            (4, 32, 65_535, 65_535),
            (120_000, 320_000),
        ),
        ("clear", None, (4, 32, 0, 0), (0, 0)),
    ]

    def expected(stage: str, native: tuple[int, ...], reply: tuple[int, int]) -> str:
        height, width = reply
        wire = f"\x1b[48;4;32;{height};{width}t".encode().hex()
        return f"{stage}:{','.join(map(str, native))}:{wire}"

    if driver == "spawn":
        with vt.spawn(
            argv,
            rows=3,
            cols=18,
            cell_pixels=CellPixels(9, 17),
            backend=PosixPty(mode="raw"),
        ) as child:
            assert (
                "start:3,18,162,51:"
                in child.wait_for("start:", timeout=vt_timeout(10)).logical_text
            )
            for stage, pixels, native, reply in cases:
                child.resize(rows=4, cols=32, cell_pixels=pixels)
                child.send(b"!")
                assert (
                    child.wait_for(
                        expected(stage, native, reply), timeout=vt_timeout(10)
                    ).cell_pixels
                    == pixels
                )
            assert child.wait_exit(timeout=vt_timeout(10)) == 0
        return

    async def exercise() -> None:
        async with aio.open_pty(argv, rows=3, cols=18, tty_mode="raw") as child:
            frame = await child.wait_for("start:", timeout=vt_timeout(10))
            assert "start:3,18,144,48:" in frame.logical_text
            for stage, pixels, native, reply in cases:
                await child.resize(rows=4, cols=32, cell_pixels=pixels)
                await child.send(b"!")
                frame = await child.wait_for(
                    expected(stage, native, reply), timeout=vt_timeout(10)
                )
                assert frame.cell_pixels == pixels
            assert await child.process.wait() == 0

    asyncio.run(exercise())


@pytest.mark.skipif(
    os.name != "posix", reason="child must control the literal VT bytes"
)
@pytest.mark.parametrize("fail", [False, True])
def test_idle_native_hold_expires_on_the_reader_and_reaps_a_failed_callback(
    fail: bool,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """The same reader delivers the open and timeout while the slave is idle."""
    import threading

    from libvt import events
    from libvt.backends import PosixPty
    from libvt.errors import BackendError

    visits = []
    problem = LookupError("repaint rejected")

    def event(e: events.Event) -> None:
        if isinstance(e, events.HoldChanged):
            visits.append((e.reason, threading.get_ident()))
            if fail and e.reason == "timeout":
                raise problem

    guest = (
        "import os; os.write(1,b'base\\x1b[?2026h\\rheld');"
        "os.read(0,1); os.write(1,b'!')"
    )
    with vt.spawn(
        [sys.executable, "-u", "-c", guest],
        backend=PosixPty(mode="raw"),
        on_event=event,
        sync_timeout=0.02,
    ) as process:
        if fail:
            with pytest.raises(BackendError) as caught:
                process.wait_for("held", timeout=vt_timeout(10))
            assert caught.value.__cause__ is problem
            assert caught.value.operation == "sync_timeout"
            assert caught.value.capture.frame.text == "base"
            assert process.wait_exit(timeout=vt_timeout(10)) != 0
        else:
            assert process.wait_for("held", timeout=vt_timeout(10)).text == "held"
            process.send(b"x")
            assert process.wait_closed(timeout=vt_timeout(10)).frame.text == "held!"
        assert [reason for reason, _ in visits] == ["stream", "timeout"]
        assert visits[0][1] == visits[1][1] != threading.get_ident()


@pytest.mark.skipif(os.name != "nt", reason="ConPTY uses native Windows pipes")
def test_windows_deadline_read_distinguishes_quiet_output_from_pipe_eof() -> None:
    """The native reader can wake a held redraw on a quiet pipe and then drain it."""
    import contextlib

    from libvt._windows import Channel, Functions

    channel = Channel.__new__(Channel)
    channel.api = Functions()
    channel.read_fd, writer = os.pipe()
    with contextlib.ExitStack() as cleanup:
        cleanup.callback(os.close, channel.read_fd)
        with os.fdopen(writer, "wb", buffering=0) as send:
            assert channel.read(timeout=0) is None
            send.write(b"ready")
            assert channel.read(timeout=0.05) == b"ready"
        assert channel.read(timeout=0.05) == b""


def test_native_resize_and_exit_callbacks_share_the_guest_event_thread() -> None:
    """A real PTY or ConPTY retains its final ACK and prunes only transient status."""
    import threading

    from libvt import events

    calls: list[tuple[str, int]] = []

    def on_event(event: events.Event) -> None:
        if isinstance(event, events.TitleChanged) and event.title == "owned":
            name = "title"
        elif isinstance(event, events.StatusChanged):
            name = event.id if event.status else "clear " + event.id
        elif isinstance(event, events.Resized):
            name = "resize"
        else:
            return
        calls.append((name, threading.get_ident()))

    guest = """import sys
sys.stdout.buffer.write(b'\\x1b]2;owned\\x07\\x1b]7501;state=working:id=ci\\x07'
                        b'\\x1b]7501;state=done:id=done\\x07READY\\r\\n')
sys.stdout.buffer.flush()
reply = input()
print('ACK.'+reply[::-1],flush=True)
input()
print('FINAL',flush=True)
"""
    with vt.spawn(
        [sys.executable, "-u", "-c", guest], rows=6, cols=40, on_event=on_event
    ) as p:
        p.wait_for(
            lambda f: (
                "READY" in f.text
                and f.title == "owned"
                and set(f.statuses) == {"ci", "done"}
            ),
            timeout=8,
        )
        prior = p.frame
        with pytest.raises(ValueError, match="positive"):
            p.resize(rows=0, cols=48)
        assert p.host_size == prior.size == (6, 40)
        assert "resize" not in [name for name, _ in calls]
        p.resize(rows=7, cols=48)
        assert p.host_size == p.frame.size == (7, 48)
        p.send_line("north")
        assert "ACK.htron" in p.wait_for("ACK.htron", timeout=8).text
        p.send_line("exit")
        assert p.wait_exit(timeout=8) == 0
        assert set(p.frame.statuses) == {"done"}
        cap = p.wait_closed(timeout=8)
        assert "FINAL" in cap.frame.text and cap.eof
    names = [name for name, _ in calls]
    assert names.count("resize") == names.count("clear ci") == 1
    assert names.index("ci") < names.index("resize") < names.index("clear ci")
    assert "clear done" not in names and set(p.frame.statuses) == {"done"}
    assert {ident for _, ident in calls} == {calls[0][1]}
    assert calls[0][1] != threading.get_ident()


@pytest.mark.skipif(
    os.name != "posix", reason="a POSIX child can close its slave before exiting"
)
def test_exit_status_after_output_eof_keeps_the_final_observer_closed(
    tmp_path: pathlib.Path,
) -> None:
    """An EOF subscriber drains once while the process can still clear a status."""
    import threading

    from libvt import events
    from libvt.errors import EndOfStream

    gate = tmp_path / "finish-child"
    visits = []
    released = threading.Event()

    def callback(e: events.Event) -> None:
        if isinstance(e, events.StatusChanged):
            visits.append(threading.get_ident())
            if e.status is None:
                released.set()

    guest = """import os,pathlib,sys,time
os.write(1,b'\\x1b]7501;state=working:id=ci\\x07READY')
os.read(0,1)
for fd in (0,1,2): os.close(fd)
gate = pathlib.Path(sys.argv[1])
while not gate.exists(): time.sleep(.01)
"""
    from libvt.backends import PosixPty

    with vt.spawn(
        [sys.executable, "-u", "-c", guest, gate],
        rows=2,
        cols=15,
        backend=PosixPty(mode="raw"),
        on_event=callback,
    ) as p:
        ready = p.wait_for("READY", timeout=5)
        with p.observe() as reader:
            p.send(b"x")
            assert p.wait_eof(timeout=5).text == ready.text
            assert p.returncode is None and next(reader, None) is None
            gate.touch()
            assert p.wait_exit(timeout=5) == 0 and released.wait(5)
            assert "ci" not in p.frame.statuses
            with pytest.raises(EndOfStream):
                reader.wait_for(lambda frame: "ci" not in frame.statuses, timeout=0)
    assert len(visits) == 2 and visits[0] == visits[1]


@pytest.mark.skipif(os.name != "posix", reason="literal POSIX PTY read ordering")
def test_reaped_childs_buffered_status_is_cleared_after_its_last_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The direct child can exit while its final bytes await delivery."""
    import threading

    if sys.platform == "win32":
        pytest.skip("literal POSIX PTY read ordering")

    from libvt import _posix, events
    from libvt.backends import PosixPty

    pulled = threading.Event()
    release = threading.Event()
    original = _posix.Channel.read
    reports = []

    def delayed(channel: _posix.Channel, timeout: float | None = None) -> bytes | None:
        data = original(channel, timeout)
        if data:
            pulled.set()
            assert release.wait(8)
        return data

    def event(e: events.Event) -> None:
        if isinstance(e, events.StatusChanged):
            reports.append((e.id, e.status is not None, threading.get_ident()))

    monkeypatch.setattr(_posix.Channel, "read", delayed)
    guest = "import os;os.write(1,b'\\x1b]7501;state=working:id=late\\x07LAST')"
    with vt.spawn(
        [sys.executable, "-u", "-c", guest],
        rows=2,
        cols=8,
        backend=PosixPty(mode="raw"),
        on_event=event,
    ) as p:
        try:
            assert p.wait_exit(timeout=5) == 0 and pulled.wait(5)
            assert p.frame.text == ""
        finally:
            release.set()
        capture = p.wait_closed(timeout=5)
        assert capture.raw_tail.endswith(b"LAST") and capture.frame.text == "LAST"
        assert not capture.frame.statuses
    assert [(k, exists) for k, exists, _ in reports] == [
        ("late", True),
        ("late", False),
    ]
    assert reports[0][2] == reports[1][2]


def test_child_output_during_native_resize_is_retained_in_commit_order(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reader ingests pending child bytes after the native resize completes."""
    import concurrent.futures
    import threading

    from libvt import events
    from libvt.errors import WaitTimeout

    if sys.platform == "win32":
        from libvt._windows import Channel
    else:
        from libvt._posix import Channel

    resize = Channel.resize
    write = Channel.write
    blocked_writer, release_writer = threading.Event(), threading.Event()
    began = threading.Event()
    proceed = threading.Event()
    gate = tmp_path / "go"
    emitted = tmp_path / "written"
    calls = []
    problem = OSError("native size refused")

    def block(ch: Channel, dims: Size, pixels: CellPixels | None) -> None:
        if dims.rows == 8:
            raise problem
        began.set()
        assert proceed.wait(10)
        return resize(ch, dims, pixels)

    def hold_write(ch: Channel, data: memoryview) -> int:
        blocked_writer.set()
        assert release_writer.wait(12)
        return write(ch, data)

    def event(e: events.Event) -> None:
        if isinstance(e, events.TitleChanged):
            calls.append((e.title, threading.get_ident()))
        if isinstance(e, events.Resized):
            calls.append(("resize", threading.get_ident()))

    guest = """import os,pathlib,sys,time
gate,emitted=map(pathlib.Path,sys.argv[1:])
print('READY',flush=True)
while not gate.exists(): time.sleep(.005)
os.write(1,b'\\x1b]2;pending\\x07PENDING\\r\\n')
emitted.touch()
value=input()
print('ACK.'+value[::-1],flush=True)
input()
"""
    with vt.spawn(
        [sys.executable, "-u", "-c", guest, gate, emitted],
        rows=6,
        cols=32,
        on_event=event,
    ) as p:
        p.wait_for("READY", timeout=8)
        monkeypatch.setattr(Channel, "resize", block)
        monkeypatch.setattr(Channel, "write", hold_write)
        p.send_line("west")
        assert blocked_writer.wait(8)
        with pytest.raises(WaitTimeout):
            p.drain(timeout=0)
        with p.record() as journal:
            with pytest.raises(OSError, match="native size refused") as refusal:
                p.resize(rows=8, cols=40)
            assert refusal.value is problem and p.frame.size == p.host_size == (6, 32)
            with concurrent.futures.ThreadPoolExecutor(1) as executor:
                resize_done = executor.submit(p.resize, rows=7, cols=40)
                try:
                    assert began.wait(8)
                    gate.touch()
                    deadline = time.monotonic() + 8
                    while not emitted.exists() and time.monotonic() < deadline:
                        time.sleep(0.005)
                    assert emitted.exists()
                finally:
                    proceed.set()
                resize_done.result(8)
            p.wait_for(
                lambda f: f.title == "pending" and "PENDING" in f.text, timeout=8
            )
            release_writer.set()
            p.drain(timeout=8)
            a = p.wait_for("ACK.tsew", timeout=8)
            assert a.size == p.host_size == (7, 40)
            p.send_line("exit")
            assert p.wait_exit(timeout=8) == 0 and p.wait_closed(timeout=8).eof
        replay = journal.replay().frame
        assert (
            replay.size == (7, 40)
            and "PENDING" in replay.text
            and "ACK.tsew" in replay.text
        )
        relevant = [
            (label, tid) for label, tid in calls if label in {"resize", "pending"}
        ]
        assert [label for label, _ in relevant] == ["resize", "pending"]
        assert relevant[0][1] == relevant[1][1]


@pytest.mark.parametrize("discard", ["ignore", "other reaper"])
@pytest.mark.parametrize("asynchronous", [False, True])
def test_discarded_child_status_preserves_the_output_channel(
    discard: str, asynchronous: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kernel-discarded or externally consumed status leaves its output readable."""
    if sys.platform == "win32":
        pytest.skip("POSIX child status ownership")

    import asyncio
    import signal
    import threading

    from libvt import _posix, aio
    from libvt.backends import PosixPty
    from libvt.errors import BackendError

    proceed = threading.Event()
    native_wait = _posix.Channel.wait
    previous = signal.getsignal(signal.SIGCHLD)

    def wait_after_other_reaper(channel: _posix.Channel) -> int:
        assert proceed.wait(15)
        return native_wait(channel)

    def reap_elsewhere(pid: int) -> None:
        if discard == "other reaper":
            try:
                reaped, status = os.waitpid(pid, 0)
                assert reaped == pid and os.waitstatus_to_exitcode(status) == 23
            finally:
                proceed.set()

    def verify(error: BackendError, capture: Capture) -> None:
        assert error.operation == "wait_exit"
        assert isinstance(error.__cause__, ChildProcessError)
        assert error.__cause__.errno == errno.ECHILD
        assert capture.end_reason == "eof" and capture.eof
        assert capture.raw_tail == wire and capture.raw_total == len(wire)
        assert capture.frame.text == "TAIL" and not capture.frame.statuses

    wire = b"\x1b]7501;state=working:id=job\x07TAIL"
    command = [sys.executable, "-c", f"import os; os.write(1,{wire!r}); os._exit(23)"]
    backend = PosixPty(mode="raw")

    async def drive() -> None:
        async with aio.spawn(command, backend=backend) as child:
            await asyncio.to_thread(reap_elsewhere, child.pid)
            with pytest.raises(BackendError) as failure:
                await child.wait_exit(timeout=10)
            assert (await child.wait_eof(timeout=10)).text == "TAIL"
            verify(failure.value, await child.wait_closed(timeout=10))
            assert child.returncode is None
        with pytest.raises(BackendError) as repeated:
            await child.wait_exit(timeout=0)
        verify(repeated.value, child.capture())

    if discard == "ignore":
        signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    else:
        monkeypatch.setattr(_posix.Channel, "wait", wait_after_other_reaper)
    try:
        if asynchronous:
            asyncio.run(drive())
        else:
            with vt.spawn(command, backend=backend) as child:
                reap_elsewhere(child.pid)
                with pytest.raises(BackendError) as failure:
                    child.wait_exit(timeout=10)
                assert child.wait_eof(timeout=10).text == "TAIL"
                verify(failure.value, child.wait_closed(timeout=10))
                assert child.returncode is None
            child.close()
            with pytest.raises(BackendError) as repeated:
                child.wait_exit(timeout=0)
            verify(repeated.value, child.capture())
        assert signal.getsignal(signal.SIGCHLD) == (
            signal.SIG_IGN if discard == "ignore" else previous
        )
    finally:
        proceed.set()
        if discard == "ignore":
            signal.signal(signal.SIGCHLD, previous)


def test_signal_request_keeps_a_completed_childs_real_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signal operation that reaps a zombie leaves its status for the watcher."""
    if (
        sys.platform == "win32"
        or not hasattr(os, "waitid")
        or not hasattr(os, "WNOWAIT")
    ):
        pytest.skip("observing a real zombie requires waitid(WNOWAIT)")

    import threading

    from libvt import _posix

    gate = threading.Event()
    native_wait = _posix.Channel.wait

    def wait_after_signals(channel: _posix.Channel) -> int:
        assert gate.wait(15)
        return native_wait(channel)

    monkeypatch.setattr(_posix.Channel, "wait", wait_after_signals)
    with vt.spawn([sys.executable, "-c", "import os; os._exit(23)"]) as child:
        try:
            observed = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
            assert observed and observed.si_status == 23
            child.terminate()
            child.kill()
        finally:
            gate.set()
        assert child.wait_exit(timeout=10) == 23
        assert child.wait_closed(timeout=10).eof
    assert child.returncode == 23
    with pytest.raises(ChildProcessError):
        os.waitpid(child.pid, os.WNOHANG)


def test_termination_with_exhausted_process_descriptors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An optional pidfd allocation failure leaves native child cleanup available."""
    if sys.platform == "win32":
        pytest.skip("POSIX signal delivery")

    import signal

    from libvt import _posix

    def exhausted(pid: int) -> int:
        raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))

    with vt.spawn([sys.executable, "-u", "-c", "print('READY'); input()"]) as child:
        child.wait_for("READY", timeout=10)
        monkeypatch.setattr(_posix, "_open_pidfd", exhausted)
        child.terminate()
        assert child.wait_exit(timeout=10) == -signal.SIGTERM
        assert child.wait_closed(timeout=10).eof


def test_deferred_native_clipboard_answers_use_the_readers_order() -> None:
    """A host thread can make a single-use decision while the child waits for bytes."""
    if sys.platform == "win32":
        pytest.skip("Windows ConPTY consumes child OSC 52 before the host PTY reader")
    import dataclasses
    import threading

    from libvt import events
    from libvt.backends import PosixPty
    from libvt.errors import RequestExpired

    seen: list[tuple[str, int]] = []
    requests: list[events.ClipboardRead] = []

    def receive(event: events.Event) -> None:
        if isinstance(event, events.TitleChanged):
            seen.append(("title", threading.get_ident()))
        elif isinstance(event, events.ClipboardRead):
            requests.append(event)
            seen.append((event.selection, threading.get_ident()))
        elif isinstance(event, events.Diagnostic):
            seen.append((event.kind, threading.get_ident()))

    config = vt.Config(
        policy=vt.Policy(clipboard_read="ask"),
        limits=dataclasses.replace(vt.Limits(), max_reply_bytes=16),
    )
    query = b"\x1b]2;ask\x07\x1b]52;c;?\x07\x1b]52;p;?\x07\x1b]52;s;?\x07\x1b[6nREADY"
    expected = b"\x1b[1;1R\x1b]52;p;b2s=\x1b\\"
    program = (
        "import os\nos.read(0, 1)\n"
        f"os.write(1,{query!r})\n"
        "got=b''\n"
        f"while len(got)<{len(expected)}: got+=os.read(0,64)\n"
        f"os.write(1,b'ACK' if got=={expected!r} else b'BAD')\n"
    )
    with vt.spawn(
        [sys.executable, "-c", program],
        config=config,
        on_event=receive,
        backend=PosixPty(mode="raw"),
    ) as child:
        with child.record() as recording:
            child.send(b"G")
            child.wait_for("READY", timeout=10)
            requests[0].reply("more than sixteen bytes")
            requests[1].reply("ok")
            with pytest.raises(RequestExpired):
                requests[1].decline()
            child.wait_for("ACK", timeout=10)
        assert child.wait_exit(timeout=10) == 0
        capture = child.wait_closed(timeout=10)
        assert capture.frame.text == "READYACK" and capture.raw_tail == query + b"ACK"
        assert recording.replay().frame.text == "READYACK"
    with pytest.raises(RequestExpired):
        requests[2].decline()
    assert [kind for kind, _ in seen] == ["title", "c", "p", "s", "limit"]
    assert {thread for _, thread in seen} == {seen[0][1]}
    assert seen[0][1] != threading.get_ident()


def test_observer_cannot_wait_on_its_own_event_callback(
    vt_timeout: t.Callable[[float], float],
) -> None:
    """A callback cannot block the reader that publishes its next frame."""
    if sys.platform == "win32":
        pytest.skip("requires a transparent PTY for the child bell")
    from libvt import events

    seen = []

    def receive(event: events.Event) -> None:
        if isinstance(event, events.Bell):
            with pytest.raises(RuntimeError, match="callback"):
                reader.wait_for("ACK", timeout=0)
            with pytest.raises(RuntimeError, match="callback"):
                reader.wait_for_appearance("ACK", timeout=0)
            seen.append(event)

    guest = "print('ready', flush=True); input(); print('\\aACK')"
    with vt.spawn([sys.executable, "-c", guest], on_event=receive) as child:
        child.wait_for("ready", timeout=vt_timeout(10))
        with child.observe() as reader:
            child.send_line("go")
            assert "ACK" in reader.wait_for("ACK", timeout=vt_timeout(10)).text
        assert child.wait_exit(timeout=vt_timeout(10)) == 0
    assert len(seen) == 1


def test_nested_clipboard_diagnostic_keeps_the_outer_reentrancy_guard() -> None:
    """A nested reply diagnostic preserves the active outer callback."""
    if sys.platform == "win32":
        pytest.skip("Windows ConPTY consumes child OSC 52 before the host PTY reader")
    import dataclasses

    from libvt import events

    results: list[str] = []

    def receive(event: events.Event) -> None:
        if isinstance(event, events.ClipboardRead):
            event.reply("too many response bytes")
            with pytest.raises(RuntimeError, match="callback"):
                child.send(b"X")
            results.append("guarded")
        elif isinstance(event, events.Diagnostic):
            results.append(event.kind)

    query = b"\x1b]52;c;?\x07ACK"
    guest = (
        "import os;print('READY',flush=True);input();os.write(1," + repr(query) + ")"
    )
    config = vt.Config(
        policy=vt.Policy(clipboard_read="ask"),
        limits=dataclasses.replace(vt.Limits(), max_reply_bytes=8),
    )
    with vt.spawn(
        [sys.executable, "-c", guest], config=config, on_event=receive
    ) as child:
        child.wait_for("READY", timeout=10)
        child.send_line("go")
        assert "ACK" in child.wait_eof(timeout=10).text
    assert results == ["limit", "guarded"]


def test_native_theme_reply_diagnostic_uses_the_publishers_thread() -> None:
    """A negotiated theme report can reach a user callback and fail the process."""
    if sys.platform == "win32":
        pytest.skip("requires a transparent PTY for private mode 2031")
    import dataclasses
    import threading

    from libvt import events
    from libvt.backends import PosixPty
    from libvt.errors import BackendError

    config = vt.Config(limits=dataclasses.replace(vt.Limits(), max_reply_bytes=4))
    seen = []
    problem = ValueError("host report rejected")

    def receive(event: events.Event) -> None:
        if isinstance(event, (events.TitleChanged, events.Diagnostic)):
            seen.append(threading.get_ident())
        if isinstance(event, events.Diagnostic):
            raise problem

    guest = "import os;os.write(1,b'\\x1b]2;T\\x07\\x1b[?2031hREADY');os.read(0,1)"
    with vt.spawn(
        [sys.executable, "-c", guest],
        on_event=receive,
        config=config,
        backend=PosixPty(mode="raw"),
    ) as proc:
        original = proc.wait_for("READY", timeout=5)
        with pytest.raises(BackendError) as failed:
            proc.set_theme(vt.Theme(scheme="light"))
        assert failed.value.operation == "theme" and failed.value.__cause__ is problem
        assert seen[0] == seen[1] != threading.get_ident()
        assert original.appearance.theme.scheme == "dark"
        assert failed.value.capture.frame.appearance.theme.scheme == "light"
        with pytest.raises(BackendError) as final:
            proc.wait_closed(timeout=5)
        assert final.value is failed.value
        assert proc.wait_exit(timeout=5) != 0


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("checked", [False, True])
def test_run_retains_the_exact_arguments_passed_to_the_child(
    asynchronous: bool, checked: bool
) -> None:
    """Shared PathLike objects are read once per position, including on failure."""
    import asyncio

    from libvt import aio
    from libvt.errors import ProcessFailed

    class ChangingArgument(os.PathLike[str]):
        def __init__(self) -> None:
            self.reads = 0

        def __fspath__(self) -> str:
            self.reads += 1
            return f"read-{self.reads}"

    item = ChangingArgument()
    program = "import sys; print('GUEST:' + '|'.join(sys.argv[1:])); sys.exit(23)"
    argv = [sys.executable, "-u", "-c", program, item, "", item]

    def invoke() -> Completed:
        if asynchronous:
            return asyncio.run(aio.run(argv, timeout=10, check=checked))
        return vt.run(argv, timeout=10, check=checked)

    if checked:
        with pytest.raises(ProcessFailed) as failure:
            invoke()
        result = failure.value.result
    else:
        result = invoke()
    assert "GUEST:read-1||read-2" in result.frame.lines
    assert item.reads == 2
    assert result.args == (sys.executable, "-u", "-c", program, "read-1", "", "read-2")
    assert result.returncode == 23


def _wait_for_run_output(
    monkeypatch: pytest.MonkeyPatch, text: str, *, returncode: int | None = None
) -> None:
    """Publish the expected frame before run() checks the remaining budget."""
    import contextlib

    from libvt import session

    spawn = session.spawn

    @contextlib.contextmanager
    def ready(
        argv: session.Argv, /, **options: t.Unpack[session.SpawnOptions]
    ) -> abc.Generator[session.Process, None, None]:
        with spawn(argv, **options) as child:
            child.wait_for(text, timeout=10)
            if returncode is not None:
                child.wait_exit(timeout=10)
            assert child.returncode == returncode and not child.eof
            yield child

    # Both drivers start their deadline before spawning the child.
    monkeypatch.setattr(session, "spawn", ready)


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.skipif(
    sys.platform not in ("win32", "linux"),
    reason="Linux and Windows retain the terminal at controlling-leader exit",
)
def test_run_reports_the_descendants_eof_deadline(
    asynchronous: bool, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real direct exit, an open descendant and local cleanup stay distinguishable."""
    import asyncio

    from libvt import aio, errors

    ready = tmp_path / "ready"
    release = tmp_path / "release"
    worker = """import os, pathlib, signal, sys, time
if os.name == 'posix': signal.signal(signal.SIGHUP, signal.SIG_IGN)
ready, release = map(pathlib.Path, sys.argv[1:])
print('STILL OPEN', flush=True)
ready.touch()
end = time.monotonic() + 20
while not release.exists() and time.monotonic() < end: time.sleep(.01)
"""
    leader = """import pathlib, subprocess, sys, time
subprocess.Popen([sys.executable, '-u', '-c', *sys.argv[1:]])
ready = pathlib.Path(sys.argv[2])
end = time.monotonic() + 10
while not ready.exists() and time.monotonic() < end: time.sleep(.01)
sys.exit(17 if ready.exists() else 3)
"""
    command = [sys.executable, "-u", "-c", leader, worker, str(ready), str(release)]
    _wait_for_run_output(monkeypatch, "STILL OPEN", returncode=17)
    budget = 0.1

    def invoke() -> None:
        if asynchronous:
            asyncio.run(aio.run(command, timeout=budget))
        else:
            vt.run(command, timeout=budget)

    try:
        with pytest.raises(errors.WaitTimeout) as failure:
            invoke()
        error = failure.value
        assert ready.exists() and error.phase == "eof"
        assert isinstance(error, errors.RunTimeout)
        assert error.command == tuple(command)
        assert error.timeout == budget
        assert error.returncode == 17
        assert error.capture.end_reason == "closed"
        assert error.frame is error.capture.frame
        assert "STILL OPEN" in error.frame.lines
        assert b"STILL OPEN" in error.capture.raw_tail
        assert error.eof is error.capture.eof
        assert error.eof is (os.name == "nt")
    finally:
        release.touch()


def test_native_signals_respect_exited_and_closed_ownership() -> None:
    """Signals retry harmlessly after direct exit until the handle is released."""
    from libvt.errors import ClosedSession

    with vt.spawn([sys.executable, "-u", "-c", "print('LIVE'); input()"]) as child:
        before = child.wait_for("LIVE", timeout=10)
        child.kill()
        status = child.wait_exit(timeout=10)
        assert status != 0
        child.kill()
        child.terminate()
        final = child.wait_eof(timeout=10)
    for signal_child in (child.kill, child.terminate):
        with pytest.raises(ClosedSession):
            signal_child()
    assert child.returncode == status
    assert child.frame is final and before.text == "LIVE"


@pytest.mark.skipif(
    sys.platform != "win32", reason="TerminateProcess on an exited handle"
)
def test_conpty_repeated_signals_before_the_watcher_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signaled native handle can precede publication of the Windows exit status."""
    import threading

    if sys.platform != "win32":
        pytest.skip("Windows process handle")
    from libvt import _windows

    exited, resume = threading.Event(), threading.Event()
    wait = _windows.Channel.wait

    def delay(channel: _windows.Channel) -> int:
        status = wait(channel)
        exited.set()
        assert resume.wait(10)
        return status

    monkeypatch.setattr(_windows.Channel, "wait", delay)
    with vt.spawn([sys.executable, "-c", "raise SystemExit(23)"]) as child:
        try:
            assert exited.wait(10)
            assert child.returncode is None
            child.terminate()
            child.kill()
        finally:
            resume.set()
        assert child.wait_exit(timeout=10) == 23


@pytest.mark.parametrize("asynchronous", [False, True])
def test_run_deadline_reaps_the_direct_child_and_retains_its_capture(
    asynchronous: bool, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exit timeout carries the launched command and the direct cleanup status."""
    import asyncio

    from libvt import aio, errors

    marker = tmp_path / "pid"
    command = [
        sys.executable,
        "-u",
        "-c",
        (
            "import os, pathlib, sys;"
            "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()));"
            "print('WAITING'); input()"
        ),
        str(marker),
    ]
    _wait_for_run_output(monkeypatch, "WAITING")
    budget = 0.1

    def invoke() -> None:
        if asynchronous:
            asyncio.run(aio.run(command, timeout=budget, raw_limit=0))
        else:
            vt.run(command, timeout=budget, raw_limit=0)

    with pytest.raises(errors.RunTimeout) as failure:
        invoke()
    error = failure.value
    assert error.phase == "exit" and error.timeout == budget
    assert error.command == tuple(command)
    assert error.returncode == (1 if os.name == "nt" else -9)
    assert error.capture.raw_tail == b"" and error.capture.raw_total > 0
    assert error.capture.truncated and "WAITING" in error.frame.lines
    assert error.capture.end_reason == "closed"
    if os.name == "posix":
        with pytest.raises(ProcessLookupError):
            os.kill(int(marker.read_text(encoding="ascii")), 0)


@pytest.mark.skipif(sys.platform != "win32", reason="optional ConPTY lifetime")
@pytest.mark.parametrize("initiator", ["caller", "direct child"])
def test_conpty_capture_identifies_the_first_shutdown_owner(initiator: str) -> None:
    """The pump preserves who initiated console close and its independent pipe EOF."""
    from libvt.backends import ConPty, Feature
    from libvt.errors import UnsupportedFeature

    command = [sys.executable, "-u", "-c", "print('ALIVE'); input(); print('FINAL')"]
    with vt.spawn(command, backend=ConPty(eof="close_on_exit")) as child:
        initial = child.wait_for("ALIVE", timeout=10)
        assert Feature.NATURAL_EOF not in child.backend.features
        with pytest.raises(UnsupportedFeature):
            child.wait_eof(timeout=0)
        if initiator == "caller":
            child.close()
        else:
            child.send_line("go")
            assert child.wait_exit(timeout=10) == 0
        capture = child.wait_closed(timeout=10)
    expected = "closed" if initiator == "caller" else "child_exit_close"
    assert capture.end_reason == expected
    assert capture.eof and capture.frame is child.frame
    assert ("FINAL" in capture.frame.lines) is (initiator == "direct child")
    assert initial.text == "ALIVE"


@pytest.mark.skipif(sys.platform != "win32", reason="ConPTY console and handle state")
def test_conpty_resize_after_end_console_raises_closed_session() -> None:
    """Resizing after console release or broken pipe raises ClosedSession."""
    if sys.platform != "win32":
        pytest.skip("ConPTY console and handle state")
    import ctypes.wintypes as win
    import threading

    from libvt._windows import Channel, Coord, Functions
    from libvt.backends import ConPty
    from libvt.errors import ClosedSession
    from libvt.frame import Size

    closed_hr = -2147024787  # HRESULT_FROM_WIN32(ERROR_BROKEN_PIPE) = 0x8007006D
    size_calls: list[tuple[int | None, int, int]] = []
    closed_handles: list[int | None] = []

    api = object.__new__(Functions)

    def fake_size(console: win.HANDLE, coord: Coord) -> int:
        size_calls.append((console.value, coord.X, coord.Y))
        return closed_hr

    def fake_close(console: win.HANDLE) -> None:
        closed_handles.append(console.value)

    api.size = fake_size
    api.close = fake_close

    channel = Channel.__new__(Channel)
    channel._lock = threading.Lock()
    channel._status = None
    channel.api = api
    channel.console = win.HANDLE(42)
    channel.process = win.HANDLE()
    channel.read_fd = channel.write_fd = -1

    with pytest.raises(ClosedSession, match="closed"):
        channel.resize(Size(10, 50), None)
    assert size_calls == [(42, 50, 10)]

    channel.end_console()
    assert closed_handles == [42]
    with pytest.raises(ClosedSession, match="closed"):
        channel.resize(Size(12, 60), None)
    assert size_calls == [(42, 50, 10)]

    command = [sys.executable, "-u", "-c", "print('ALIVE'); input(); print('BYE')"]
    with vt.spawn(command, rows=6, cols=40, backend=ConPty(eof="close_on_exit")) as p:
        p.wait_for("ALIVE", timeout=10)
        p._ch.end_console()
        with pytest.raises(ClosedSession, match="closed"):
            p.resize(rows=10, cols=50)
        assert p.host_size == p.frame.size == (6, 40)


@pytest.mark.skipif(sys.platform != "win32", reason="ConPTY handle lifecycle")
def test_conpty_channel_handle_lifecycle_and_hresult() -> None:
    """Process handles close at most once and HRESULT preserves non-Win32 errors."""
    if sys.platform != "win32":
        pytest.skip("ConPTY handle lifecycle")
    import ctypes as ct
    import ctypes.wintypes as win
    import threading

    from libvt._windows import Channel, Functions, _hr

    with pytest.raises(OSError, match=r".") as win32_err:
        _hr(-2147024809)  # 0x80070057 -> ERROR_INVALID_PARAMETER (87)
    assert win32_err.value.winerror == 87

    e_fail = -2147467259  # 0x80004005 (E_FAIL)
    with pytest.raises(OSError, match=r".") as generic_err:
        _hr(e_fail)
    assert generic_err.value.winerror == e_fail

    stops: list[int | None] = []
    closed_handles: list[int | None] = []

    api = object.__new__(Functions)

    def fake_wait(_handle: win.HANDLE, _timeout: int) -> int:
        return 0

    def fake_status(_handle: win.HANDLE, out: ct.c_void_p) -> int:
        ptr = ct.cast(out, ct.POINTER(win.DWORD))
        ptr[0] = 17
        return 1

    def fake_stop(handle: win.HANDLE, _code: int) -> int:
        stops.append(handle.value)
        return 1

    def fake_close(_console: win.HANDLE) -> None:
        pass

    def fake_close_handle(handle: win.HANDLE) -> int:
        closed_handles.append(handle.value)
        return 1

    api.wait = fake_wait
    api.status = fake_status
    api.stop = fake_stop
    api.close = fake_close
    api.close_handle = fake_close_handle

    channel = Channel.__new__(Channel)
    channel._lock = threading.Lock()
    channel._status = None
    channel.api = api
    channel.console = win.HANDLE()
    channel.process = win.HANDLE(99)
    channel.read_fd = channel.write_fd = -1

    assert channel.wait() == 17
    assert channel.wait() == 17
    channel.terminate()
    channel.close()
    channel.close()
    assert closed_handles == [99]
    assert stops == []

    second = Channel.__new__(Channel)
    second._lock = threading.Lock()
    second._status = None
    second.api = api
    second.console = win.HANDLE()
    second.process = win.HANDLE(101)
    second.read_fd = second.write_fd = -1

    second.close()
    second.close()
    second.terminate()
    with pytest.raises(ChildProcessError, match="closed"):
        second.wait()
    assert closed_handles == [99, 101]
    assert stops == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY input and event queue")
@pytest.mark.parametrize(
    ("extra", "budget", "expected"),
    [
        (b"\x1b]2;ready\x07", 512, "ready"),
        (b"\x1bc\x1b]2;reset\x07", 512, "reset"),
        (b"", 65, None),
    ],
    ids=["evicted", "expired", "too-large"],
)
def test_a_pty_releases_clipboard_requests_it_cannot_deliver(
    extra: bytes,
    budget: int,
    expected: str | None,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """Losing a buffered decision frees its slot before the next read."""
    import asyncio

    from libvt import aio, events

    first = b"\x1b]52;cp;?\x07" + extra
    guest = (
        f"import os; os.write(1, {first!r} + b'READY'); "
        r"assert os.read(0, 1) == b'x'; os.write(1, b'\x1b]52;c;?\x07NEXT'); "
        "os.read(0, 1)"
    )

    async def check() -> None:
        async with aio.open_pty(
            [sys.executable, "-c", guest],
            tty_mode="raw",
            record_events=True,
            policy=vt.Policy(clipboard_read="ask"),
            limits=vt.Limits(
                max_events=1, max_event_bytes=budget, max_pending_requests=1
            ),
        ) as child:
            await child.wait_for("READY", timeout=vt_timeout(10))
            buffered = child.terminal.drain_events()
            if expected is None:
                assert buffered == ()
            else:
                assert buffered == (events.TitleChanged(expected, "window"),)
            await child.send(b"x")
            await child.wait_for("NEXT", timeout=vt_timeout(10))
            (request,) = child.terminal.drain_events()
            assert isinstance(request, events.ClipboardRead)
            assert request.selection == "c"
            request.decline()
            await child.send(b"y")
            assert await child.process.wait() == 0

    asyncio.run(check())


def test_ignored_sigchld_with_live_sibling_does_not_block_or_inherit(
    monkeypatch: pytest.MonkeyPatch,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """An ignored SIGCHLD with a slow sibling stays non-blocking and resets in child."""
    if sys.platform == "win32":
        pytest.skip("POSIX SIGCHLD semantics")

    import contextlib
    import select
    import signal
    import subprocess

    from libvt.errors import BackendError

    blocking_calls: list[int] = []
    real_waitpid = os.waitpid

    def guard_waitpid(pid: int, options: int) -> tuple[int, int]:
        if pid > 0 and options == 0:
            blocking_calls.append(pid)
        return real_waitpid(pid, options)

    monkeypatch.setattr(os, "waitpid", guard_waitpid)

    previous = signal.getsignal(signal.SIGCHLD)
    sibling: subprocess.Popen[bytes] | None = None
    try:
        signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        sibling = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"]
        )
        script = (
            "import signal; print('DFL', "
            "signal.getsignal(signal.SIGCHLD) == signal.SIG_DFL)"
        )
        with vt.spawn([sys.executable, "-u", "-c", script]) as child:
            assert child.wait_for("DFL True", timeout=vt_timeout(10))
            with pytest.raises(BackendError):
                child.wait_exit(timeout=vt_timeout(10))
            child.wait_closed(timeout=vt_timeout(10))
        assert sibling.poll() is None
        has_exit_monitor = (
            sys.platform == "linux"
            and hasattr(os, "pidfd_open")
            and hasattr(signal, "pidfd_send_signal")
        ) or (hasattr(select, "kqueue") and hasattr(select, "KQ_FILTER_PROC"))
        if has_exit_monitor:
            assert blocking_calls == []
    finally:
        signal.signal(signal.SIGCHLD, previous)
        if sibling is not None:
            sibling.kill()
            with contextlib.suppress(ChildProcessError):
                sibling.wait(timeout=vt_timeout(10))


def test_kqueue_spawned_child_wait_avoids_blocking_waitpid_and_popen_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """macOS/BSD kqueue path waits on target PID alone without Popen.wait."""
    if sys.platform == "win32":
        pytest.skip("POSIX child reaping")

    import select
    import signal
    import subprocess

    from libvt import _posix

    events_seen: list[tuple[int, int, int, int]] = []
    closed_kqs = 0
    control_behavior = {"esrch": False}

    class FakeKevent:
        def __init__(self, ident: int, **kwargs: int) -> None:
            events_seen.append(
                (ident, kwargs["filter"], kwargs["flags"], kwargs["fflags"])
            )

    class FakeKqueue:
        def control(
            self,
            changelist: list[FakeKevent] | None,
            max_events: int,
        ) -> list[FakeKevent]:
            if control_behavior["esrch"]:
                raise OSError(errno.ESRCH, os.strerror(errno.ESRCH))
            assert changelist is not None
            assert max_events == 1
            return changelist

        def close(self) -> None:
            nonlocal closed_kqs
            closed_kqs += 1

    class FakePopen(subprocess.Popen[bytes]):
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self.returncode = None

        def __del__(self) -> None:
            pass

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            msg = "blocking Popen.wait must not run"
            raise AssertionError(msg)

    monkeypatch.setattr(_posix, "_open_pidfd", lambda _pid: None)
    monkeypatch.setattr(select, "kqueue", FakeKqueue, raising=False)
    monkeypatch.setattr(select, "kevent", FakeKevent, raising=False)
    monkeypatch.setattr(select, "KQ_FILTER_PROC", -5, raising=False)
    monkeypatch.setattr(select, "KQ_NOTE_EXIT", 0x80000000, raising=False)
    monkeypatch.setattr(select, "KQ_EV_ADD", 1, raising=False)
    monkeypatch.setattr(select, "KQ_EV_ONESHOT", 16, raising=False)

    proc_a = FakePopen(4242)
    child_a = _posix._SpawnedChild(proc_a)
    calls_a = 0

    def waitpid_ignored(pid: int, options: int) -> tuple[int, int]:
        nonlocal calls_a
        assert pid == 4242
        assert options == os.WNOHANG, "must never call blocking waitpid(pid, 0)"
        calls_a += 1
        if calls_a == 1:
            return (0, 0)
        raise ChildProcessError(errno.ECHILD, os.strerror(errno.ECHILD))

    monkeypatch.setattr(os, "waitpid", waitpid_ignored)
    monkeypatch.setattr(signal, "getsignal", lambda _sig: signal.SIG_IGN)
    with pytest.raises(ChildProcessError):
        child_a.wait()
    assert proc_a.returncode == 0
    assert events_seen == [(4242, -5, 17, 0x80000000)]
    assert closed_kqs == 1

    events_seen.clear()
    control_behavior["esrch"] = True
    proc_b = FakePopen(5151)
    child_b = _posix._SpawnedChild(proc_b)
    calls_b = 0

    def waitpid_esrch(pid: int, options: int) -> tuple[int, int]:
        nonlocal calls_b
        assert pid == 5151
        assert options == os.WNOHANG
        calls_b += 1
        if calls_b == 1:
            return (0, 0)
        return (pid, 0)

    monkeypatch.setattr(os, "waitpid", waitpid_esrch)
    assert child_b.wait() == 0
    assert proc_b.returncode == 0
    assert events_seen == [(5151, -5, 17, 0x80000000)]
    assert closed_kqs == 2


def test_scripted_process_orders_short_writes_refused_resize_and_late_output() -> None:
    """A deterministic child controls write credit, window size, exit and EOF."""
    from libvt.frame import Size
    from libvt.testing import ScriptedTransport

    peer = ScriptedTransport(write_credit=2, reject_size=Size(4, 12))
    with peer.open(rows=3, cols=12) as process, process.record() as log:
        process.send(b"abcdef")
        assert peer.take_input(2, timeout=2) == b"ab"
        peer.fail_read(InterruptedError())
        peer.fail_read(BlockingIOError())
        peer.feed(b"READY\x1b[6n")
        ready = process.wait_for("READY", timeout=2)
        with pytest.raises(OSError, match="resize"):
            process.resize(rows=4, cols=12)
        assert process.host_size == ready.size and process.frame is ready
        with pytest.raises(TimeoutError):
            process.drain(timeout=0)
        peer.allow_write()
        process.drain(timeout=2)
        assert peer.take_input(10, timeout=2) == b"cdef\x1b[1;6R"
        peer.exit(23)
        assert process.wait_exit(timeout=2) == 23 and not process.eof
        peer.feed(b"\r\nFINAL")
        peer.finish()
        assert process.wait_eof(timeout=2).lines == ("READY", "FINAL", "")
    assert log.replay().frame.lines == ("READY", "FINAL", "")


def test_wait_for_coalesces_busy_bursts_without_observation_gap() -> None:
    """Session.wait_for() coalesces bursts while public observe() still reports gaps."""
    import asyncio
    import re

    from libvt import aio
    from libvt.errors import ObservationGap
    from libvt.testing import ScriptedTransport

    burst = b"".join(
        f"\x1b[?2026h\rFRAME-{i:03}\x1b[?2026l".encode() for i in range(130)
    )
    peer = ScriptedTransport()
    with peer.open(rows=2, cols=16) as process:
        with process.observe(capacity=4) as strict:
            peer.feed(burst)
            matched = process.wait_for(re.compile(r"FRAME-129$"), timeout=5)
            assert matched.text == "FRAME-129"
            with pytest.raises(ObservationGap):
                strict.wait_for("FRAME-000", timeout=0)
        peer.finish()

    async def check_async() -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(burst)
        reader.feed_eof()
        async with aio.attach(reader, rows=2, cols=16) as stream:
            matched = await stream.wait_for(re.compile(r"FRAME-129$"), timeout=5)
            assert matched.text == "FRAME-129"

    asyncio.run(check_async())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX interactive REPL required")
def test_send_line_executes_statement_in_live_python_repl() -> None:
    """send_line() executes immediately in CPython's interactive REPL."""
    with vt.spawn([sys.executable, "-i", "-q"], rows=8, cols=60, backend=None) as repl:
        repl.wait_for(">>> ", timeout=10)
        repl.send_line("print('REPL_' + 'OK')")
        assert "REPL_OK" in repl.wait_for("REPL_OK", timeout=10).logical_text
        repl.send_line("raise SystemExit(0)")
        assert repl.wait_exit(timeout=10) == 0
