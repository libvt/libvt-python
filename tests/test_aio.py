"""Asynchronous streams and POSIX terminal sessions."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import textwrap
import typing as t

import pytest

from libvt.aio import AsyncTerminalStream, open_pty
from libvt.errors import EndOfStream
from libvt.testing import assert_screen

if t.TYPE_CHECKING:
    import pathlib


class _CountingReader(asyncio.StreamReader):
    """A reader that records how many reads wait at the same time."""

    def __init__(self) -> None:
        super().__init__()
        self.reading = asyncio.Event()
        self.active_reads = 0
        self.peak_reads = 0

    async def read(self, n: int = -1) -> bytes:
        self.active_reads += 1
        self.peak_reads = max(self.peak_reads, self.active_reads)
        self.reading.set()
        try:
            return await super().read(n)
        finally:
            self.active_reads -= 1


class _SlowUnwindReader(asyncio.StreamReader):
    """A reader whose interrupted read stays unfinished until the test lets go."""

    def __init__(self) -> None:
        super().__init__()
        self.reading = asyncio.Event()
        self.unwinding = asyncio.Event()
        self.release = asyncio.Event()
        self.finished = asyncio.Event()

    async def read(self, n: int = -1) -> bytes:
        self.reading.set()
        try:
            return await super().read(n)
        finally:
            self.unwinding.set()
            await self.release.wait()
            self.finished.set()


class _Writer:
    """A writer that counts how often it is closed."""

    def __init__(self) -> None:
        self.closed = 0
        self.waited = 0

    def write(self, data: bytes) -> None:
        """Accept bytes."""

    async def drain(self) -> None:
        """Accept bytes at once."""

    def write_eof(self) -> None:
        """Accept a half close."""

    def close(self) -> None:
        """Count one close."""
        self.closed += 1

    async def wait_closed(self) -> None:
        """Count one wait for the close."""
        self.waited += 1
        await asyncio.sleep(0)


_POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX PTY required")

_BLOCK_POSIX_MODULES = """
import asyncio, os, sys

for name in ("pty", "termios", "tty", "fcntl"):
    sys.modules[name] = None

import libvt.aio as aio


async def main():
    stream = aio.AsyncTerminalStream(asyncio.StreamReader(), rows=2, cols=10)
    assert stream.frame.rows == 2
    os.name = "nt"
    try:
        async with aio.open_pty(["python"]):
            raise SystemExit("opened a PTY without POSIX")
    except NotImplementedError as error:
        print(error)


asyncio.run(main())
"""


def test_aio_imports_without_posix_modules() -> None:
    """The async module loads on a host that lacks the POSIX terminal modules."""
    done = subprocess.run(
        [sys.executable, "-I", "-c", _BLOCK_POSIX_MODULES],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "POSIX" in done.stdout


@pytest.mark.asyncio
async def test_prepared_stream_shares_one_read() -> None:
    """Every waiter and pump on a stream shares one pending read."""
    reader = _CountingReader()
    stream = AsyncTerminalStream(reader, rows=2, cols=8)
    first = asyncio.create_task(stream.wait_for("OLD"))
    await reader.reading.wait()
    second = asyncio.create_task(stream.wait_for(lambda frame: frame[0].text == "NEXT"))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    reader.feed_data(b"NEXT")
    assert (await second).lines == ("NEXT", "")
    assert reader.peak_reads == 1

    background = stream.start()
    direct = asyncio.create_task(stream.pump_once())
    await asyncio.sleep(0)
    reader.feed_data(b"!")
    async with asyncio.timeout(1):
        assert await direct
    reader.feed_eof()
    await background
    assert stream.frame.lines == ("NEXT!", "")
    assert reader.peak_reads == 1
    await stream.aclose()

    after = _CountingReader()
    closed = AsyncTerminalStream(after, rows=2, cols=8)
    waiter = asyncio.create_task(closed.wait_for("NEXT"))
    await after.reading.wait()
    await closed.aclose()
    after.feed_data(b"NEXT")
    after.feed_eof()
    with pytest.raises(EndOfStream):
        await waiter
    assert await after.read() == b"NEXT"
    assert closed.frame.lines == ("", "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interruption", ["pump-cancelled", "cancelled-again", "last-observer-cancelled"]
)
async def test_prepared_stream_close_joins_reads(interruption: str) -> None:
    """Close waits for an interrupted read to finish before it closes the writer."""
    reader = _SlowUnwindReader()
    writer = _Writer()
    stream = AsyncTerminalStream(reader, writer)
    if interruption == "pump-cancelled":
        pump = stream.start()
        await reader.reading.wait()
        pump.cancel()
        await reader.unwinding.wait()
        closing = asyncio.create_task(stream.aclose())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not writer.closed
        reader.release.set()
        await closing
    elif interruption == "cancelled-again":
        direct = asyncio.create_task(stream.pump_once())
        await reader.reading.wait()
        direct.cancel()
        await reader.unwinding.wait()
        closing = asyncio.create_task(stream.aclose())
        await asyncio.sleep(0)
        direct.cancel("cancelled again while close is joining the read")
        await asyncio.sleep(0)
        assert not closing.done()
        reader.release.set()
        await closing
        with pytest.raises(asyncio.CancelledError):
            await direct
    else:
        direct = asyncio.create_task(stream.pump_once())
        await reader.reading.wait()
        closing = asyncio.create_task(stream.aclose())
        await reader.unwinding.wait()
        direct.cancel()
        await asyncio.sleep(0)
        assert not closing.done()
        reader.release.set()
        await asyncio.gather(direct, closing, return_exceptions=True)
        assert direct.cancelled()
    assert reader.finished.is_set()
    assert (writer.closed, writer.waited) == (1, 1)


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_open_pty_validates_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bad arguments raise before any terminal or child process is created."""
    from libvt import session

    def unexpected(*args: object) -> t.NoReturn:
        pytest.fail("a bad argument reached the native terminal")

    monkeypatch.setattr(session, "probe", unexpected)
    child = [sys.executable, "-c", "pass"]
    for argv, options, error, message in (
        (sys.executable, {}, TypeError, "argument sequence"),
        ([], {}, ValueError, "nonempty"),
        (child, {"encoding": "latin-2"}, ValueError, "latin-2"),
        (child, {"tty_mode": "sideways"}, ValueError, "tty_mode"),
        (child, {"rows": 0}, ValueError, "rows"),
    ):
        with pytest.raises(error, match=message):
            async with open_pty(argv, **options):  # ty: ignore[invalid-argument-type]
                pytest.fail("a bad argument started a child")


_PASTE_CHILD = textwrap.dedent(
    r"""
    import sys

    out, source = sys.stdout, sys.stdin.buffer
    out.write("\x1b[?2004hREADY\n")
    out.flush()
    received = bytearray(source.read(512))
    out.write("\x1b[6n")
    out.flush()
    whole = 6 + 24_576 + 6
    while len(received) < whole:
        received.extend(source.read(min(4096, whole - len(received))))
    while not received.endswith(b"R"):
        received.extend(source.read(1))
    wanted = b"\x1b[200~" + b"P" * 24_576 + b"\x1b[201~"
    reply = bytes(received[whole:])
    ok = reply.startswith(b"\x1b[") and reply.endswith(b"R")
    out.write(f"PASTE={received[:whole] == wanted} REPLY={ok} END")
    out.flush()
    """
)


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_pty_session_paste_stays_whole() -> None:
    """A paste larger than the terminal buffer arrives whole, before the next reply."""
    async with open_pty(
        (sys.executable, "-u", "-c", _PASTE_CHILD),
        rows=6,
        cols=60,
        tty_mode="raw",
        sync_timeout=10,
        write_high_water=0,
    ) as pty_session:
        with pytest.raises(ValueError, match="native range"):
            await pty_session.resize(rows=70_000, cols=50)
        with pytest.raises(TypeError):
            await t.cast("t.Any", pty_session).send(12345)
        with pytest.raises(TypeError, match="send_text"):
            await t.cast("t.Any", pty_session).send("text")
        await pty_session.wait_for("READY", timeout=5)
        await pty_session.paste("P" * 24_576)
        await pty_session.drain()
        frame = await pty_session.wait_for("END", timeout=5)
    assert "PASTE=True" in frame.text
    assert "REPLY=True" in frame.text


_PYTHON_PICKER = r"""
import os, sys, termios, tty

items = [line.rstrip("\r\n") for line in sys.stdin if line.strip()]
tty_fd = os.open("/dev/tty", os.O_RDWR)
old = termios.tcgetattr(tty_fd)
query = ""
selected = 0

def filtered() -> list[str]:
    q = query.lower()
    return [item for item in items if q in item.lower()]

def draw() -> None:
    shown = filtered()
    lines = [f"> {query}", f"  {len(shown)}/{len(items)}"]
    for idx, item in enumerate(shown):
        prefix = "+ " if idx == selected else "  "
        lines.append(f"{prefix}{item}")
    frame = (
        "\x1b[?2026h\x1b[2J\x1b[H"
        + "\r\n".join(lines)
        + f"\x1b[1;{len(query) + 3}H\x1b[?2026l"
    )
    os.write(tty_fd, frame.encode("utf-8"))

code = 130
try:
    tty.setraw(tty_fd)
    os.write(tty_fd, b"\x1b[?1049h\x1b[?2004h")
    draw()
    while True:
        # Handle bare Escape without blocking when no trailing CSI bytes arrive.
        ch = os.read(tty_fd, 1)
        if ch == b"\r" or ch == b"\n":
            shown = filtered()
            if shown:
                sys.stdout.write(shown[selected] + "\n")
                sys.stdout.flush()
            code = 0
            break
        if ch == b"\x03":
            code = 130
            break
        if ch == b"\x1b":
            import select
            if not select.select([tty_fd], [], [], 0.25)[0]:
                code = 130
                break
            seq = os.read(tty_fd, 2)
            if seq == b"[B":
                shown = filtered()
                if selected + 1 < len(shown):
                    selected += 1
            elif seq == b"[2":
                buf = bytearray(b"\x1b[2")
                while not buf.endswith(b"\x1b[201~"):
                    buf.extend(os.read(tty_fd, 1))
                query += buf[6:-6].decode("utf-8")
                selected = 0
            draw()
finally:
    os.write(tty_fd, b"\x1b[?2004l\x1b[?1049l")
    termios.tcsetattr(tty_fd, termios.TCSADRAIN, old)
    os.close(tty_fd)
sys.exit(code)
"""


@_POSIX_ONLY
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key", "status", "output"),
    [
        ("enter", 0, b"Cedar / invoice\n"),
        ("escape", 130, b""),
        ("ctrl+c", 130, b""),
    ],
)
async def test_tty_picker_protocol_select_and_cancel(
    tmp_path: pathlib.Path,
    key: str,
    status: int,
    output: bytes,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """Exercise stdin/TTY/stdout separation, ?1049, and ?2026 on every POSIX host."""
    (tmp_path / "jobs").write_text(
        "Birch / crate\nCedar / manifest\nCedar / invoice\n", encoding="ascii"
    )
    picker_py = tmp_path / "picker.py"
    picker_py.write_text(_PYTHON_PICKER, encoding="utf-8")
    command = 'printf \'primary-before\\n\' >/dev/tty; exec "$1" -u "$2" <jobs >choice'
    argv = ["/bin/sh", "-c", command, "sh", sys.executable, str(picker_py)]
    env = {"HOME": str(tmp_path), "TMPDIR": str(tmp_path), "TERM": "xterm-256color"}
    async with open_pty(argv, rows=8, cols=40, cwd=tmp_path, env=env) as picker:
        await picker.wait_for("Birch / crate", timeout=vt_timeout(10))
        await picker.paste("cedar")
        await picker.wait_for(
            lambda s: "Cedar / invoice" in s.text and "Birch / crate" not in s.text,
            timeout=vt_timeout(10),
        )
        await picker.send_key("down")
        highlighted = await picker.wait_for(
            lambda s: any(
                row.startswith("+ ") and "Cedar / invoice" in row for row in s.lines
            ),
            timeout=vt_timeout(10),
        )
        assert highlighted.buffer_kind == "alternate"
        assert_screen(
            highlighted,
            [
                "> cedar",
                "  2/3",
                "  Cedar / manifest",
                "+ Cedar / invoice",
            ],
            cursor=(0, 7),
        )
        await picker.send_key(key)
        assert (
            await asyncio.wait_for(picker.process.wait(), timeout=vt_timeout(10))
            == status
        )
    assert picker.returncode == status
    final = picker.terminal.frame
    assert final.buffer_kind == "primary"
    assert_screen(final, ["primary-before"])
    assert (tmp_path / "choice").read_bytes() == output


@_POSIX_ONLY
def test_async_session_contract_and_pty_send_text() -> None:
    """AsyncSession spans all writable async sessions without removed shims."""
    from libvt import aio

    async def check() -> None:
        async with open_pty(
            [sys.executable, "-u", "-c", "print(input(), flush=True)"],
            rows=2,
            cols=16,
        ) as session:
            assert isinstance(session, aio.AsyncSession)
            assert not hasattr(session.terminal, "committed")
            await session.send_text("hello")
            await session.send_key("enter")
            frame = await session.wait_for("hello", timeout=5)
            assert "hello" in frame.text
            assert await session.process.wait() == 0
            close_result = await session.aclose()
            assert close_result is None
            assert session.returncode == 0

        async with aio.spawn(
            [sys.executable, "-u", "-c", "print('ok', flush=True)"], rows=2, cols=8
        ) as proc:
            assert isinstance(proc, aio.AsyncSession)
            await proc.wait_for("ok", timeout=5)

        async with aio.attach(
            asyncio.StreamReader(), _Writer(), rows=2, cols=8
        ) as attached:
            assert isinstance(attached, aio.AsyncSession)
            await attached.resize(rows=3, cols=10)
            assert attached.frame.size == (3, 10)

    asyncio.run(check())


@_POSIX_ONLY
def test_pty_resize_does_not_block_loop_while_waiter_is_active() -> None:
    """Async resize completes while synchronized bursts and loop timers advance."""
    child_code = (
        "import os, sys, time\n"
        "for i in range(30):\n"
        "    sys.stdout.write(f'\\x1b[?2026hFRAME-{i}\\x1b[?2026l\\n')\n"
        "    sys.stdout.flush()\n"
        "    time.sleep(0.002)\n"
        "sys.stdin.read(1)\n"
        "print('RESIZED', *os.get_terminal_size(), flush=True)\n"
    )

    async def exercise() -> None:
        ticks = 0
        running = True

        async def tick() -> None:
            nonlocal ticks
            while running:
                ticks += 1
                await asyncio.sleep(0.005)

        ticker = asyncio.create_task(tick())
        try:
            async with open_pty(
                [sys.executable, "-u", "-c", child_code], rows=4, cols=24
            ) as pty_session:
                waiter = asyncio.create_task(pty_session.wait_for("FRAME-5", timeout=5))
                await waiter
                before_ticks = ticks
                await pty_session.resize(rows=10, cols=50)
                assert pty_session.frame.size == (10, 50)
                assert ticks >= before_ticks
                await pty_session.send_line("")
                final = await pty_session.wait_for("RESIZED 50 10", timeout=5)
                assert "RESIZED 50 10" in final.text
        finally:
            running = False
            await ticker

    asyncio.run(exercise())


def test_output_only_process_skips_writer_thread_until_input() -> None:
    """Process defers creating its writer thread until input or replies are queued."""
    import libvt as vt

    with vt.spawn(
        [sys.executable, "-u", "-c", "print('OUTPUT_ONLY')"], rows=2, cols=20
    ) as child:
        child.wait_for("OUTPUT_ONLY", timeout=5)
        child.wait_closed(timeout=5)
        assert not child._writer_started and child._writer.ident is None

    with vt.spawn(
        [sys.executable, "-u", "-c", "print('ECHO:' + input())"], rows=2, cols=20
    ) as interactive:
        interactive.send_line("ping")
        interactive.wait_for("ECHO:ping", timeout=5)
        interactive.wait_closed(timeout=5)
        assert interactive._writer_started and interactive._writer.ident is not None
        assert not interactive._writer.is_alive()
