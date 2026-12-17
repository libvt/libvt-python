"""Consumer checks for the optional namespaces and pytest discovery paths."""

from __future__ import annotations

import os
import subprocess
import sys
import typing as t
from importlib import metadata
from pathlib import Path

import pytest

if t.TYPE_CHECKING:
    from libvt.contrib.pytest import PtyFactory


def test_base_import_and_packaged_optional_integrations(tmp_path: Path) -> None:
    """Import the base without optional software and decode a stored tmux capture."""
    dist = metadata.distribution("libvt")
    assert set(dist.metadata.get_all("Provides-Extra") or ()) == {"pytest", "syrupy"}
    assert all("extra ==" in requirement for requirement in dist.requires or ())
    registered = {
        ep.name: ep.module for ep in dist.entry_points if ep.group == "pytest11"
    }
    assert registered == {
        "libvt": "libvt.contrib.pytest",
        "libvt_syrupy": "libvt.contrib.syrupy",
    }
    source = """
import sys
class BlockOptional:
    def find_spec(self, fullname, path, target=None):
        if fullname.split('.')[0] in {'pytest', 'syrupy'}:
            raise AssertionError(f'unrequested import: {fullname}')
sys.meta_path.insert(0, BlockOptional())
import libvt, libvt.contrib
names = set(dir(libvt))
assert set(libvt.__all__) <= names
modules = set('aio backends errors events input modes profiles style testing'.split())
assert modules <= names
assert not {"_buffers", "annotations", "importlib", "t"} & names
assert all('libvt.' + m not in sys.modules for m in modules)
assert all(m not in sys.modules for m in ('asyncio', 'pty', 'ctypes', 'libvt.terminal'))
from libvt.contrib import accelerator, syrupy, tmux
from libvt.accelerator import select
assert select is accelerator.select
assert tmux.decode_capture(b'READY', rows=1, cols=5).frame.text == 'READY'
term = libvt.Terminal(rows=1, cols=5)
select(term, None)
term.feed(b'LIVE')
assert term.frame.text == 'LIVE'
"""
    subprocess.run([sys.executable, "-I", "-c", source], cwd=tmp_path, check=True)


def test_scanner_selection_and_restore_are_local_to_one_terminal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only the selected terminal calls the scanner, until Python takes over."""
    import ctypes
    from unittest.mock import Mock

    from libvt import Terminal
    from libvt.contrib.accelerator import select

    first, second = Terminal(rows=1, cols=10), Terminal(rows=1, cols=10)
    first.feed(b"\x1b[31m")
    library = tmp_path / "scanner"
    loader = Mock()
    scan = loader.return_value.libvt_printable_end_v1
    scan.return_value = 5
    monkeypatch.setattr(ctypes, "CDLL", loader)
    select(first, library, mode="scanner")
    first.feed(b"HELLO")
    second.feed(b"THERE")
    select(first, None)
    first.feed(b" HOME")
    loader.assert_called_once_with(os.fspath(library))
    scan.assert_called_once_with(b"HELLO", 5, 1, False)
    assert first.frame.text == "HELLO HOME"
    assert second.frame.text == "THERE"


@pytest.mark.parametrize(
    ("names", "autoload"),
    [
        ((), True),
        (("libvt.contrib.pytest",), True),
        (("libvt.pytest_plugin",), True),
        (("libvt", "libvt.contrib.pytest", "libvt.pytest_plugin"), False),
        (("libvt.pytest_plugin", "libvt.contrib.pytest", "libvt"), False),
    ],
)
def test_explicit_and_automatic_fixtures_share_one_owner(
    tmp_path: Path, names: tuple[str, ...], autoload: bool
) -> None:
    """The actual isolated consumer sees one fixture, one option and one owner."""
    case = tmp_path / "test_consumer.py"
    case.write_text(
        "from libvt.contrib import pytest as plugin\n"
        "from libvt.pytest_plugin import TerminalFactory, vt_factory as old_factory\n"
        "def test_fixture(vt_factory: TerminalFactory, request):\n"
        "    assert old_factory is plugin.vt_factory\n"
        "    manager = request.config.pluginmanager\n"
        "    assert manager.get_plugin('libvt.contrib.pytest') is plugin\n"
        "    term = vt_factory(rows=1, cols=5)\n"
        "    term.feed(b'READY')\n"
        "    assert term.frame.text == 'READY'\n",
        encoding="utf-8",
    )
    args = [sys.executable, "-I", "-m", "pytest", "-q", "--vt-replay-dir=logs"]
    for name in names:
        args.extend(("-p", name))
    environ = dict(os.environ)
    for key in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD"):
        environ.pop(key, None)
    if not autoload:
        environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    subprocess.run([*args, str(case)], cwd=tmp_path, env=environ, check=True)


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY required")
def test_first_native_output_through_the_async_fixture(vt_pty: PtyFactory) -> None:
    """An immediate child retains its Latin-1 glyph, first bell and final cursor."""
    import asyncio

    from libvt.aio import AsyncSession, open_pty
    from libvt.contrib.pytest import PtyFactory
    from libvt.events import Bell
    from libvt.pytest_plugin import PtyFactory as LegacyPtyFactory

    assert PtyFactory is LegacyPtyFactory

    async def collect() -> None:
        child = [sys.executable, "-c", r"import os; os.write(1,b'\x1b[32mcaf\xe9\x07')"]
        for launch in (open_pty, vt_pty):
            async with launch(
                child,
                rows=2,
                cols=6,
                tty_mode="raw",
                encoding="latin-1",
                record_events=True,
            ) as child_session:
                assert isinstance(child_session, AsyncSession)
                seen = await child_session.wait_for(
                    lambda _frame: child_session.eof, timeout=5
                )
                assert seen.lines == ("café", "")
                assert seen.cursor is not None and seen.cursor.col == 4
                assert seen[0, 3].style.fg == 2 and not seen[0].wrapped
                assert child_session.terminal.frame is seen
                assert child_session.terminal.drain_events() == (Bell(),)
                assert child_session.terminal.drain_events() == ()
                assert await child_session.process.wait() == 0
                from libvt.errors import EndOfStream

                with pytest.raises(EndOfStream, match="EOF"):
                    await child_session.wait_for("missing")

    asyncio.run(collect())


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY required")
def test_async_fixture_owns_input_resize_and_cancel(
    vt_pty: PtyFactory, tmp_path: Path
) -> None:
    """Acquisition is deferred, and cleanup reaps a waiting child on cancellation."""
    import asyncio

    async def exercise() -> None:
        program = (
            "import os,pathlib; pathlib.Path('opened').touch(); "
            "print('READY',flush=True); "
            "a=input(); z=os.get_terminal_size(); "
            "print(f'ACK {a} {z.columns}x{z.lines}',flush=True); "
            "input()"
        )
        context = vt_pty(
            [sys.executable, "-u", "-c", program],
            rows=3,
            cols=20,
            cwd=tmp_path,
            max_write_buffer=8,
            write_high_water=0,
        )
        assert not (tmp_path / "opened").exists()
        reached = asyncio.Event()
        pids = []

        async def drive() -> None:
            async with context as child:
                pids.append(child.process.pid)
                await child.wait_for("READY", timeout=5)
                await child.resize(rows=4, cols=22)
                with pytest.raises(BufferError):
                    await child.send(b"x" * 9)
                await child.paste("lime")
                await child.send_key("enter")
                await child.drain()
                assert "ACK lime 22x4" in (await child.wait_for("ACK", timeout=5)).text
                reached.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(drive())
        try:
            await asyncio.wait_for(reached.wait(), 8)
        finally:
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(ProcessLookupError):
            os.kill(pids[0], 0)

    asyncio.run(exercise())


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY required")
def test_async_pty_failure_keeps_its_recording_before_cleanup(tmp_path: Path) -> None:
    """A real intentional test failure records startup and reply before teardown."""
    from libvt.recording import Recording

    source = tmp_path / "test_child.py"
    source.write_text(
        r"""import asyncio
import sys
from libvt.testing import assert_screen

def test_child(vt_pty):
    async def drive():
        argv = [sys.executable, '-u', '-c',
                "import os; os.write(1,b'caf\\xe9\\n'); print('reply ' + input())"]
        async with vt_pty(argv, rows=4, cols=18, encoding='latin-1') as child:
            await child.wait_for('café', timeout=5)
            await child.resize(rows=5, cols=22)
            await child.send_line('ok')
            await child.wait_for('reply ok', timeout=5)
            assert_screen(child.terminal, ['wrong'])
    asyncio.run(drive())
""",
        encoding="utf-8",
    )
    folder = tmp_path / "journals"
    env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    out = subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "pytest",
            "-q",
            "-p",
            "libvt.pytest_plugin",
            f"--vt-replay-dir={folder}",
            source,
        ],
        cwd=tmp_path,
        capture_output=True,
        env=env,
        check=False,
    )
    assert out.returncode == 1 and b"ScreenMismatch" in out.stdout
    (path,) = folder.glob("*.vtr")
    replay = Recording.load(path).replay(chunk_size=1)
    assert replay.frame.size == (5, 22)
    assert "café" in replay.frame.lines and "reply ok" in replay.frame.lines


@pytest.mark.parametrize("release", [False, True], ids=["close-pending", "drain-first"])
def test_close_during_a_full_pty_write_reports_cancelled_input(
    vt_pty: PtyFactory, monkeypatch: pytest.MonkeyPatch, release: bool
) -> None:
    """The peer confirms the prefix before close or delivery of the suffix."""
    import asyncio
    import errno
    import threading

    if sys.platform == "win32":
        pytest.skip("native PTY write observation requires POSIX")
    from libvt._posix import Channel

    original_write = Channel.write
    suffix = threading.Event()
    resume = threading.Event()
    report = threading.Event()
    accepted: list[int] = []

    def write(channel: Channel, data: memoryview) -> int:
        if accepted:
            suffix.set()
            if not resume.wait(0.02):
                return 0
        n = original_write(channel, data if accepted else data[:1])
        if n:
            accepted.append(n)
            if sum(accepted) == 1024:
                assert report.wait(5)
        return n

    monkeypatch.setattr(Channel, "write", write)

    async def exercise() -> None:
        child_code = """
import os
print('ready', flush=True)
assert os.read(0, 1) == b'z'
print('prefix z', flush=True)
rest = bytearray()
while len(rest) < 1023:
    part = os.read(0, 1023 - len(rest))
    if not part:
        break
    rest.extend(part)
print('confirmed' if rest == b'z' * 1023 else 'incomplete', flush=True)
"""
        async with vt_pty(
            [sys.executable, "-u", "-c", child_code],
            tty_mode="raw",
            write_high_water=0,
        ) as child:
            await child.wait_for("ready", timeout=30)
            await child.send(b"z" * 1024)
            await child.wait_for("prefix z", timeout=30)
            # The peer can read the first byte before the writer accounts for it.
            # Its next write proves the queue now holds only the suffix.
            assert await asyncio.to_thread(suffix.wait, 1)
            pending = asyncio.create_task(child.drain())
            await asyncio.sleep(0)
            assert not pending.done() and child.write_buffer_size == 1023
            if release:
                resume.set()
                try:
                    await child.wait_for("confirmed", timeout=5)
                    async with asyncio.timeout(5):
                        while not child.eof:
                            await asyncio.sleep(0.002)
                        assert await child.process.wait() == 0
                    assert not pending.done()
                finally:
                    report.set()
                await asyncio.wait_for(pending, 1)
                assert sum(accepted) == 1024
                await child.aclose()
                assert child.returncode == 0
                await child.drain()
            else:
                closing = asyncio.create_task(child.aclose())
                await asyncio.sleep(0)
                with pytest.raises(OSError, match="closing") as refused:
                    await child.send_line("late input")
                assert refused.value.errno == errno.EBADF
                await closing
                with pytest.raises(OSError, match="closed") as error:
                    await pending
                assert error.value.errno == errno.ECANCELED
                assert accepted == [1]

    asyncio.run(exercise())


def test_ungated_pty_close_reports_actual_native_write_progress(
    vt_pty: PtyFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A native master can accept all the bytes while its slave is asleep."""
    import asyncio
    import errno

    if sys.platform == "win32":
        pytest.skip("native PTY write observation requires POSIX")
    from libvt._posix import Channel

    original_write = Channel.write
    accepted: list[int] = []

    def write(channel: Channel, data: memoryview) -> int:
        n = original_write(channel, data)
        accepted.append(n)
        return n

    monkeypatch.setattr(Channel, "write", write)

    async def exercise() -> None:
        argv = [
            sys.executable,
            "-u",
            "-c",
            "import time; print('ready'); time.sleep(60)",
        ]
        async with vt_pty(
            argv, tty_mode="raw", max_write_buffer=1_048_576, write_high_water=0
        ) as child:
            await child.wait_for("ready", timeout=30)
            payload = b"z" * 524_288
            await child.send(payload)
            pending = asyncio.create_task(child.drain())
            await asyncio.sleep(0)
            await child.aclose()
            total = sum(accepted)
            assert 0 <= total <= len(payload)
            if total == len(payload):
                await pending
            else:
                with pytest.raises(OSError, match="closed") as failure:
                    await pending
                assert failure.value.errno == errno.ECANCELED

    asyncio.run(exercise())


@pytest.mark.skipif(sys.platform != "linux", reason="Linux group pidfd required")
@pytest.mark.parametrize("finish", ["natural", "abort", "cancel"])
def test_owned_pty_group_after_its_direct_child_exits(
    finish: str, tmp_path: Path
) -> None:
    """Run the original subreaper against an independently observed working frame."""
    fixture = Path(__file__).parent / "fixtures" / "pty_process_group.py"
    result = subprocess.run(
        [sys.executable, "-I", fixture, finish],
        cwd=tmp_path,
        capture_output=True,
        start_new_session=True,
        timeout=15,
        check=False,
    )
    if result.returncode == 77:
        pytest.skip("kernel or interpreter lacks process-group pidfd support")
    assert result.returncode == 0, result.stderr.decode(errors="replace")
