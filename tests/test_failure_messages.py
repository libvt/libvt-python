"""A failure shows the screen, the cells that differ, the wait and the reason."""

from __future__ import annotations

import asyncio
import collections.abc
import copy
import dataclasses
import os
import pathlib
import pickle
import re
import subprocess
import sys
import textwrap
import time
import typing as t
from unittest.mock import Mock

import pytest

from libvt import Terminal, aio, run, spawn
from libvt.aio import AsyncProcess
from libvt.errors import EndOfStream, RunTimeout, WaitTimeout
from libvt.recording import Recording
from libvt.testing import Golden, ScriptedTransport, _explain_difference, golden

if t.TYPE_CHECKING:
    from libvt.frame import Frame
    from libvt.observation import Condition
    from libvt.session import Process


def terminal(text: str, *, rows: int = 3, cols: int = 12) -> Terminal:
    """Return a terminal that has been fed ``text``."""
    term = Terminal(rows=rows, cols=cols)
    term.feed_text(text)
    return term


class TestShortRepr:
    """A screen prints as its size, cursor and first lines, not every cell."""

    def test_a_subclass_can_print_itself_before_initializing(self) -> None:
        """A subclass can include itself in a log before creating a screen."""

        class Child(Terminal):
            def __init__(self) -> None:
                self.start = repr(self)
                super().__init__()

        assert Child().start == "Terminal(uninitialized)"

    def test_each_picture_names_its_size_cursor_and_text(self) -> None:
        """Frame, region, row, cell and terminal each print one short line."""
        term = terminal("\x1b[1;31mhello\x1b[m 界\r\nsecond", rows=24, cols=80)
        frame = term.frame
        assert repr(frame) == (
            "Frame(rows=24, cols=80, cursor=(1, 6), lines={0: 'hello 界', 1: 'second'})"
        )
        assert repr(term) == repr(frame).replace("Frame(", "Terminal(", 1)
        assert repr(frame[0:1, 0:5]) == (
            "Region(rows=1, cols=5, cursor=None, lines={0: 'hello'})"
        )
        assert repr(frame[0]) == "Row(cols=80, text='hello 界')"
        assert repr(frame[0, 0]) == "Cell(text='h', style=<bold fg=red>, written=True)"
        assert repr(frame[0, 6]) == (
            "Cell(text='界', width=2, role='wide', written=True)"
        )

    def test_a_full_screen_stays_short(self) -> None:
        """Twenty-four rows of eighty columns print as an excerpt."""
        term = Terminal(rows=24, cols=80)
        term.feed_text("\r\n".join("x" * 80 for _ in range(24)))
        text = repr(term.frame)
        assert len(text) < 250 and "+21 more" in text, text
        assert "x" * 41 not in text

    def test_blank_hidden_and_alternate_screens_say_so(self) -> None:
        """A blank screen, a hidden cursor and the alternate buffer are named."""
        term = Terminal(rows=2, cols=4)
        assert repr(term.frame).endswith("lines=blank)")
        term.feed(b"\x1b[?25l\x1b[?1049hZ")
        text = repr(term.frame)
        assert "hidden" in text and "alternate" in text and "'Z'" in text, text


def rendered(case: pathlib.Path) -> str:
    """Run a test module in a fresh pytest, as a user sees it with no CI variable."""
    return subprocess.run(
        [sys.executable, "-P", "-s", "-m", "pytest", "-p", "no:cacheprovider", "-q"],
        cwd=case.parent,
        env={k: v for k, v in os.environ.items() if k not in {"CI", "BUILD_NUMBER"}},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    ).stdout


class TestComparison:
    """Two frames that differ explain the cells, not the dataclass fields."""

    def pair(self) -> tuple[Frame, Frame]:
        """Return two frames that differ in text, style, cursor and last row."""
        left = terminal("\x1b[1;31mhello\x1b[m world\r\nsecond")
        right = terminal("\x1b[1;32mhallo\x1b[m world\r\nsecond!")
        return left.frame, right.frame

    def test_the_first_cells_come_with_their_styles(self) -> None:
        """The first differing cells are listed with both styles."""
        left, right = self.pair()
        lines = _explain_difference(left, right)
        assert lines is not None
        assert lines[0] == "Frame == Frame: 2 of 3 rows differ"
        assert lines[1].startswith("  cursor differs: left (1, 6) block")
        assert lines[2:5] == [
            "  row 0, col 0: left 'h' [bold fg=red], right 'h' [bold fg=green]",
            "  row 0, col 1: left 'e' [bold fg=red], right 'a' [bold fg=green]",
            "  row 0, col 2: left 'l' [bold fg=red], right 'l' [bold fg=green]",
        ]
        assert "  and more differing cells" in lines
        assert "  diff (- right, + left):" in lines
        assert any("row 0 cols 1..2: 'a' -> 'e'" in line for line in lines)

    def test_a_difference_the_cells_do_not_show_is_named(self) -> None:
        """Equal cells with a different title or history still explain themselves."""
        left = terminal("\x1b]2;one\x07").frame
        right = terminal("\x1b]2;two\x07").frame
        assert _explain_difference(left, right) == [
            "Frame == Frame: title: left 'one', right 'two'"
        ]
        scrolled = terminal("a\r\nb\r\nc", rows=2).frame
        flat = terminal("b\r\nc", rows=2).frame
        assert _explain_difference(scrolled, flat) == [
            "Frame == Frame: history rows: left 1, right 0"
        ]

    def test_size_wrap_and_goldens_are_explained(self) -> None:
        """A size change, a wrap flag and a pair of goldens each have a summary."""
        tall, flat = terminal("x", rows=3).frame, terminal("x", rows=2).frame
        lines = _explain_difference(tall, flat)
        assert lines is not None and lines[0] == (
            "Frame == Frame: size differs: left 3x12, right 2x12"
        )
        wrapped, broken = terminal("abcd", cols=3), terminal("abc\r\nd", cols=3)
        lines = _explain_difference(wrapped.frame, broken.frame)
        assert lines is not None
        assert "  row 0: left soft-wrapped, right not wrapped" in lines
        lines = _explain_difference(golden(wrapped), golden(broken))
        assert lines is not None and lines[0] == "Golden == Golden: 1 line differs"

    def test_nontext_differences_identify_the_field_or_style(self) -> None:
        """An explanation shows both values even when the visible text agrees."""
        frame = terminal("x").frame
        assert frame.cursor is not None
        cursor = dataclasses.replace(frame.cursor, blinking=not frame.cursor.blinking)
        changed = dataclasses.replace(frame, cursor=cursor)
        cursor_diff = _explain_difference(frame, changed)
        assert cursor_diff and cursor_diff[0].count("blinking") == 1
        one, two = (terminal(s + "\r\nx", rows=1).frame for s in ("a", "b"))
        history = _explain_difference(one, two)
        assert history and "history row 0" in history[0]
        assert "'a'" in history[0] and "'b'" in history[0]
        links = [
            terminal(f"\x1b]8;id={name};https://example.org/\x07x").frame
            for name in ("one", "two")
        ]
        href = _explain_difference(*links)
        assert href and "id='one'" in href[1] and "id='two'" in href[1]
        lines = _explain_difference(
            terminal("\x1b[4:2mx").frame, terminal("\x1b[4:3mx").frame
        )
        assert lines and "double" in lines[1] and "curly" in lines[1]
        text = golden(frame).serialize()
        ending = _explain_difference(Golden(text), Golden(text + "\n"))
        assert ending and "trailing newline" in ending[0]

    def test_long_common_prefixes_leave_the_difference_visible(self) -> None:
        """The part that changed may be at the end of a long title or URI."""
        for start, end in (
            ("\x1b]2;", "\x07"),
            ("\x1b]8;;https://example.org/", "\x07x"),
        ):
            left, right = (
                terminal(start + "x" * 150 + name + end).frame
                for name in ("first", "second")
            )
            lines = _explain_difference(left, right)
            assert lines
            summary = next(line for line in lines if "left " in line)
            assert "first" in summary and "second" in summary
            assert "x" * 64 not in summary

    def test_a_proxy_is_not_inspected(self, pytestconfig: pytest.Config) -> None:
        """The hook must leave other libraries' lazy proxies alone."""
        from libvt.contrib.pytest import pytest_assertrepr_compare

        class Proxy:
            @property
            def __class__(self) -> type:
                raise RuntimeError

        assert pytest_assertrepr_compare(pytestconfig, "==", Proxy(), 1) is None

    def test_anything_else_is_left_to_pytest(self) -> None:
        """Equal pictures and other operand types get no explanation."""
        frame = terminal("x").frame
        assert _explain_difference(frame, frame) is None
        assert _explain_difference(frame, "x") is None
        assert _explain_difference(golden(frame), golden(frame)) is None

    @pytest.mark.slow  # Run assertion rewriting in a separate pytest session.
    def test_pytest_shows_it_by_default_and_leaves_a_snapshot_alone(
        self, tmp_path: pathlib.Path
    ) -> None:
        """Run pytest at default verbosity; a snapshot operand is not explained."""
        case = tmp_path / "test_case.py"
        case.write_text(
            textwrap.dedent(
                """
                import libvt

                def term(text):
                    t = libvt.Terminal(rows=3, cols=12)
                    t.feed_text(text)
                    return t

                def test_frames():
                    assert term("\\x1b[1mhello").frame == term("\\x1b[1mhallo").frame

                def test_text():
                    assert "missing" in term("hello").frame.text

                def test_snapshot(vt_snapshot):
                    assert term("hello").frame == vt_snapshot
                """
            ),
            encoding="utf-8",
        )
        report = rendered(case)
        assert "Frame == Frame: 1 of 3 rows differ" in report, report
        assert "row 0, col 1: left 'e' [bold], right 'a' [bold]" in report, report
        assert "Differing attributes" not in report
        assert "where Frame(rows=3, cols=12, cursor=(0, 5)" in report, report
        assert len(report) < 4000, len(report)
        # An unrelated operand reaches Syrupy's own report.
        snapshot = report[report.index("_ test_snapshot _") :]
        snapshot = snapshot.split("short test summary")[0]
        assert "Snapshot 'test_snapshot' does not exist" in snapshot, snapshot
        assert "Frame == Frame" not in snapshot, snapshot


def is_ready(frame: Frame) -> bool:
    """Never hold, so a wait on it times out."""
    return "never" in frame.text


WAITS = [
    ("never", False, "text 'never'"),
    ("never", True, "text 'never' to appear"),
    (re.compile("never"), False, "pattern 'never'"),
    (re.compile("never"), True, "pattern 'never' to appear"),
    (is_ready, False, r"predicate is_ready \(test_failure_messages\.py:\d+\)"),
    (
        lambda frame: False,
        True,
        r"a lambda \(test_failure_messages\.py:\d+\) to become true",
    ),
]
CASES = [
    pytest.param(where, *wait, id=f"{where}-{wait[2].split()[0]}-{wait[1]}")
    for where in ("observer", "process", "async observer", "async process")
    for wait in WAITS
    # A process checks the screen as it is; only an observer waits to see it appear.
    if not (wait[1] and where.endswith("process"))
]


async def _async_timeout(
    process: Process, where: str, condition: Condition, appearance: bool
) -> None:
    child = AsyncProcess(process)
    if where == "async process":
        await child.wait_for(condition, timeout=0)
    else:
        seen = child.observe()
        wait = seen.wait_for_appearance if appearance else seen.wait_for
        await wait(condition, timeout=0)


def _sync_timeout(
    process: Process, where: str, condition: Condition, appearance: bool
) -> None:
    if where == "process":
        process.wait_for(condition, timeout=0)
        return
    with process.observe() as seen:
        wait = seen.wait_for_appearance if appearance else seen.wait_for
        wait(condition, timeout=0)


def timed_out(where: str, condition: Condition, *, appearance: bool) -> WaitTimeout:
    """Wait for a condition that never holds, on a screen that reads READY."""
    peer = ScriptedTransport()
    with peer.open(rows=3, cols=12) as process:
        peer.feed(b"READY")
        process.wait_for("READY", timeout=1)
        run = (
            (lambda: asyncio.run(_async_timeout(process, where, condition, appearance)))
            if where.startswith("async")
            else (lambda: _sync_timeout(process, where, condition, appearance))
        )
        with pytest.raises(WaitTimeout) as caught:
            run()
    return caught.value


class TestTimeoutMessages:
    """A timeout says what was awaited, how long it waited and what was on screen."""

    def test_a_callable_can_hide_its_implementation(self) -> None:
        """A timeout never introspects an arbitrary property on a predicate."""

        class Missing:
            def __call__(self, frame: Frame) -> bool:
                return "never" in frame.text

            @property
            def func(self) -> None:
                raise RuntimeError

        condition = Missing()
        error = timed_out("process", condition, appearance=False)
        assert "predicate Missing" in str(error)
        assert copy.deepcopy(error).condition is condition
        sent = pickle.loads(pickle.dumps(error))
        assert sent.condition is None and str(sent) == str(error)

    def test_mock_predicates_and_subclasses_do_not_mask_the_timeout(self) -> None:
        """A diagnostic uses the actual type and the underlying string or number."""

        class Seconds(float):
            def __format__(self, spec: str) -> str:
                raise RuntimeError

        class Needle(str):
            def __repr__(self) -> str:
                raise RuntimeError

        check = Mock(spec=is_ready, return_value=False)
        term = terminal("hello")
        with term.observe() as seen:
            term.feed(b"!")
            with pytest.raises(WaitTimeout) as caught:
                seen.wait_for_next(check, timeout=0)
        check.assert_called_once()
        assert caught.value.condition is check
        with term.observe() as seen, pytest.raises(WaitTimeout) as caught:
            seen.wait_for(Needle("missing"), timeout=Seconds(0))
        assert "after 0 s waiting for text 'missing'" in str(caught.value)

    def test_escaping_the_wait_and_display_stays_bounded(self) -> None:
        """Escaped quotes and directional controls fit on one diagnostic line."""
        term = terminal(("\u202e" * 40 + "x\r\n") * 3, rows=4, cols=41)
        with term.observe() as seen, pytest.raises(WaitTimeout) as raised:
            seen.wait_for("\u202e" * 1000, timeout=0)
        text = str(raised.value)
        assert len(text) <= 360
        assert "\u202e" not in text and r"\u202e" in text
        assert "last screen" in text

    @pytest.mark.asyncio
    async def test_async_phases_report_the_requested_timeout(self) -> None:
        """An internal nonblocking poll must keep the caller's deadline."""
        peer = ScriptedTransport(write_credit=0)
        with peer.open(rows=2, cols=8) as process:
            child = AsyncProcess(process)
            await child.send(b"x")
            for wait in (
                child.wait_exit,
                child.drain,
                child.wait_closed,
                child.wait_eof,
            ):
                with pytest.raises(WaitTimeout) as raised:
                    await wait(timeout=0.005)
                assert raised.value.timeout == 0.005
                assert "after 0.005 s" in str(raised.value)
            peer.allow_write()
            peer.finish()
            peer.exit()

    @pytest.mark.parametrize(("where", "condition", "appearance", "awaited"), CASES)
    def test_the_message_names_the_wait(
        self, where: str, condition: Condition, appearance: bool, awaited: str
    ) -> None:
        """Text, a named predicate and a lambda each name what was awaited."""
        error = timed_out(where, condition, appearance=appearance)
        text = str(error)
        assert re.fullmatch(
            rf"timed out after 0 s waiting for {awaited} during observation; "
            r"last screen \{0: 'READY'\}",
            text,
        ), text
        # Nothing in it names this machine.
        assert "0x" not in text and os.sep not in text
        assert error.timeout == 0 and error.condition is condition

    def test_a_phase_wait_names_the_phase_and_the_deadline(self) -> None:
        """A wait for exit has no condition and still names its deadline."""
        peer = ScriptedTransport()
        with peer.open(rows=3, cols=12) as process:
            peer.feed(b"READY")
            process.wait_for("READY", timeout=1)
            with pytest.raises(WaitTimeout) as caught:
                process.wait_exit(timeout=0)
        assert str(caught.value) == (
            "timed out after 0 s during exit; last screen {0: 'READY'}"
        )
        assert caught.value.condition is None

    def test_a_deadline_prints_without_trailing_zeros(self) -> None:
        """The seconds read as given, and are left out when unknown."""
        frame = terminal("x").frame
        assert str(WaitTimeout("exit", frame, timeout=1.5)) == (
            "timed out after 1.5 s during exit; last screen {0: 'x'}"
        )
        assert str(WaitTimeout("exit", frame)) == (
            "timed out during exit; last screen {0: 'x'}"
        )
        with ScriptedTransport().open(rows=3, cols=12) as process:
            capture = process.capture()
        error = RunTimeout("exit", capture, ("true",), 7, None)
        assert t.assert_type(error.timeout, float) == 7
        assert str(error).startswith("timed out after 7 s during exit")

    def test_the_end_of_output_keeps_its_note_and_names_the_wait(self) -> None:
        """The note added when the peer closed survives the rebuilt message."""
        peer = ScriptedTransport()
        with peer.open(rows=3, cols=12) as process:
            peer.feed(b"READY")
            process.wait_for("READY", timeout=1)
            peer.exit(0)
            peer.finish()
            process.wait_eof(timeout=2)
            with pytest.raises(EndOfStream) as caught:
                process.wait_for("never", timeout=1)
        assert str(caught.value) == (
            "output ended waiting for text 'never' during observation; "
            "last screen {0: 'READY'} (peer EOF)"
        )

    def test_a_screen_with_no_text_says_so(self) -> None:
        """A blank screen reads blank, not as an empty mapping."""
        assert str(WaitTimeout("exit", Terminal(rows=2, cols=4).frame)).endswith(
            "last screen blank"
        )


POSIX = os.name == "posix"
LINUX = sys.platform == "linux"
needs_proc = pytest.mark.skipif(not LINUX, reason="the state is read from Linux /proc")

BLOCKED = "print('ready', flush=True); input()"
BUSY = "print('ready', flush=True)\nwhile True: pass"
STOPPED = (
    "import os, signal; print('ready', flush=True); "
    "os.kill(os.getpid(), signal.SIGSTOP)"
)
ORPHAN = """
import os, signal, time
signal.signal(signal.SIGHUP, signal.SIG_IGN)
print("ready", flush=True)
if os.fork():
    os._exit(3)
time.sleep(60)
"""


def settle(pid: int, letter: str, timeout: float = 30.0) -> None:
    """Wait until the kernel reports ``letter`` as the state of ``pid``."""
    stat = pathlib.Path(f"/proc/{pid}/stat")
    deadline = time.monotonic() + timeout
    while True:
        raw = stat.read_bytes()
        after = raw.rpartition(b") ")[2]
        if after and after[:1].decode("ascii", "replace") == letter:
            return
        assert time.monotonic() < deadline, raw
        time.sleep(0.005)


@needs_proc
@pytest.mark.parametrize(
    ("program", "letter", "state"),
    [
        (BLOCKED, "S", "sleeping"),
        (BUSY, "R", "running"),
        (STOPPED, "T", "stopped"),
    ],
)
def test_every_blocking_wait_names_the_state(
    program: str,
    letter: str,
    state: str,
    vt_timeout: collections.abc.Callable[[float], float],
) -> None:
    """Screen, observer, exit, output and close waits all report it."""
    with spawn([sys.executable, "-c", program], rows=3, cols=12) as child:
        child.wait_for("ready", timeout=vt_timeout(30))
        settle(child.pid, letter, timeout=vt_timeout(30))
        with child.observe() as frames:
            for wait in (
                lambda: child.wait_for("never", timeout=0),
                lambda: frames.wait_for_next("never", timeout=0),
                lambda: child.wait_exit(timeout=0),
                lambda: child.wait_eof(timeout=0),
                lambda: child.wait_closed(timeout=0),
            ):
                with pytest.raises(WaitTimeout) as caught:
                    wait()
                assert str(caught.value).endswith(
                    f"; last screen {{0: 'ready'}}; child {state}"
                )


@needs_proc
@pytest.mark.asyncio
async def test_every_async_wait_names_the_state(
    vt_timeout: collections.abc.Callable[[float], float],
) -> None:
    """The awaitable waits report the same state as the blocking ones."""
    argv = [sys.executable, "-c", STOPPED]
    async with aio.spawn(argv, rows=3, cols=12) as child:
        await child.wait_for("ready", timeout=vt_timeout(30))
        await asyncio.to_thread(settle, child.pid, "T", vt_timeout(30))
        async with child.observe() as frames:
            for wait in (
                lambda: child.wait_for("never", timeout=0),
                lambda: frames.wait_for_next("never", timeout=0),
                lambda: child.wait_exit(timeout=0),
                lambda: child.wait_eof(timeout=0),
                lambda: child.wait_closed(timeout=0),
            ):
                with pytest.raises(WaitTimeout) as caught:
                    await wait()
                assert str(caught.value).endswith("; child stopped")


@needs_proc
def test_a_run_reports_the_state_before_it_ended_the_child() -> None:
    """Cleanup kills the child, which is not what the caller waited on."""
    argv = [sys.executable, "-c", BLOCKED]

    async def drive() -> None:
        await aio.run(argv, timeout=0.2, rows=3, cols=12)

    # A slow machine can still be starting the child, in any live state.
    with pytest.raises(RunTimeout, match="; child ") as caught:
        run(argv, timeout=0.2, rows=3, cols=12)
    assert "exited" not in str(caught.value)
    with pytest.raises(RunTimeout, match="; child ") as caught:
        asyncio.run(drive())
    assert "exited" not in str(caught.value)


@needs_proc
def test_an_exited_child_reports_its_status(
    vt_timeout: collections.abc.Callable[[float], float],
) -> None:
    """A descendant can hold the terminal open after the child is gone."""
    import contextlib
    import signal

    with spawn([sys.executable, "-c", ORPHAN], rows=3, cols=12) as child:
        try:
            child.wait_for("ready", timeout=vt_timeout(30))
            assert child.wait_exit(timeout=vt_timeout(30)) == 3
            with pytest.raises(WaitTimeout) as caught:
                child.wait_eof(timeout=0)
        finally:
            if sys.platform == "linux":
                with contextlib.suppress(ProcessLookupError, OSError):
                    os.killpg(child.pid, signal.SIGKILL)
    assert str(caught.value).endswith("; child exited with status 3")


def test_exited_status_is_reported_without_linux_proc(
    monkeypatch: pytest.MonkeyPatch,
    vt_timeout: collections.abc.Callable[[float], float],
) -> None:
    """Exit status reporting works on every platform once returncode is known."""
    with spawn([sys.executable, "-c", "import sys; sys.exit(7)"], rows=3, cols=12) as p:
        assert p.wait_exit(timeout=vt_timeout(30)) == 7
        with monkeypatch.context() as patch:
            patch.setattr(sys, "platform", "darwin")
            assert p._child_state() == "exited with status 7"
            error = p._timed_out("exit", 0)
    assert str(error).endswith("; child exited with status 7")


@needs_proc
def test_lost_child_and_invalid_pid_report_no_state(
    monkeypatch: pytest.MonkeyPatch,
    vt_timeout: collections.abc.Callable[[float], float],
) -> None:
    """A lost child status or non-positive PID never queries another process."""
    from libvt._posix import child_state

    assert child_state(-1) is None
    with spawn([sys.executable, "-c", BLOCKED], rows=3, cols=12) as child:
        child.wait_for("ready", timeout=vt_timeout(30))
        with monkeypatch.context() as patch:
            patch.setattr(child, "_child_error", ChildProcessError("lost"))
            assert child._child_state() is None
        with monkeypatch.context() as patch:
            patch.setattr(child, "pid", 0)
            assert child._child_state() is None


@needs_proc
@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (b"R", "running"),
        (b"D", "in uninterruptible sleep"),
        (b"t", "stopped by a tracer"),
        (b"Z", "exited"),
        (b"X", "exited"),
    ],
)
def test_child_state_parses_tricky_comm_names(
    monkeypatch: pytest.MonkeyPatch, code: bytes, expected: str
) -> None:
    """Parentheses, spaces and newlines in comm do not break /proc parsing."""
    from libvt._posix import child_state

    ppid = os.getpid()
    sample = f"42 (weird ) name\n(2)) {code.decode()} {ppid} 1 1 0".encode()
    monkeypatch.setattr(pathlib.Path, "read_bytes", lambda _self: sample)
    assert child_state(42) == expected
    other = f"42 (cmd) S {ppid + 1} 1 1 0".encode()
    monkeypatch.setattr(pathlib.Path, "read_bytes", lambda _self: other)
    assert child_state(42) is None


@needs_proc
def test_drain_timeout_reports_child_state(
    monkeypatch: pytest.MonkeyPatch,
    vt_timeout: collections.abc.Callable[[float], float],
) -> None:
    """A timed-out drain includes the direct child's process state."""
    with spawn([sys.executable, "-c", BLOCKED], rows=3, cols=12) as child:
        child.wait_for("ready", timeout=vt_timeout(30))
        settle(child.pid, "S", timeout=vt_timeout(30))
        monkeypatch.setattr(child, "_drained", lambda _target: False)
        with pytest.raises(WaitTimeout) as caught:
            child.drain(timeout=0)
    assert str(caught.value).endswith("; last screen {0: 'ready'}; child sleeping")


@needs_proc
def test_submit_timeout_reports_child_state_without_locks(
    monkeypatch: pytest.MonkeyPatch,
    vt_timeout: collections.abc.Callable[[float], float],
) -> None:
    """Process._submit releases _writers and _cv before reading child state."""
    import threading

    with spawn([sys.executable, "-c", BLOCKED], rows=3, cols=12) as child:
        child.wait_for("ready", timeout=vt_timeout(30))
        settle(child.pid, "S", timeout=vt_timeout(30))
        observed: dict[str, bool] = {}
        real_state = child._child_state

        def check_unlocked() -> str | None:
            observed["writers_locked"] = child._writers.locked()
            free = False

            def probe() -> None:
                nonlocal free
                if child._cv.acquire(blocking=False):
                    free = True
                    child._cv.release()

            t_probe = threading.Thread(target=probe)
            t_probe.start()
            t_probe.join(timeout=vt_timeout(5))
            observed["cv_free"] = free
            return real_state()

        monkeypatch.setattr(child, "_admit", lambda _op, _queued: None)
        monkeypatch.setattr(child, "_child_state", check_unlocked)
        with pytest.raises(WaitTimeout) as caught:
            child._submit(b"x", deadline=time.monotonic())
    assert observed == {"writers_locked": False, "cv_free": True}
    assert str(caught.value).endswith("; last screen {0: 'ready'}; child sleeping")


@needs_proc
@pytest.mark.parametrize("delay", [0.0, 0.05])
def test_async_submit_timeout_reports_child_state_without_locks(
    monkeypatch: pytest.MonkeyPatch,
    delay: float,
    vt_timeout: collections.abc.Callable[[float], float],
) -> None:
    """AsyncProcess._submit releases _writers and _cv before reading child state."""
    import threading

    async def drive() -> tuple[dict[str, bool], str, BaseException | None]:
        async with aio.spawn([sys.executable, "-c", BLOCKED], rows=3, cols=12) as child:
            await child.wait_for("ready", timeout=vt_timeout(30))
            settle(child.pid, "S", timeout=vt_timeout(30))
            observed: dict[str, bool] = {}
            real_state = child._process._child_state

            def check_unlocked() -> str | None:
                observed["writers_locked"] = child._writers.locked()
                free = False

                def probe() -> None:
                    nonlocal free
                    if child._process._cv.acquire(blocking=False):
                        free = True
                        child._process._cv.release()

                t_probe = threading.Thread(target=probe)
                t_probe.start()
                t_probe.join(timeout=vt_timeout(5))
                observed["cv_free"] = free
                return real_state()

            monkeypatch.setattr(child._process, "_admit", lambda _op, _queued: None)
            monkeypatch.setattr(child._process, "_child_state", check_unlocked)
            with pytest.raises(WaitTimeout) as caught:
                await child._submit(b"x", deadline=time.monotonic() + delay)
            return observed, str(caught.value), caught.value.__cause__

    observed, message, cause = asyncio.run(drive())
    assert observed == {"writers_locked": False, "cv_free": True}
    assert message.endswith("; last screen {0: 'ready'}; child sleeping")
    if delay > 0:
        assert isinstance(cause, TimeoutError)


@needs_proc
def test_the_state_survives_copying_and_pickling(
    vt_timeout: collections.abc.Callable[[float], float],
) -> None:
    """A worker process sends the whole message to the reporting one."""
    with spawn([sys.executable, "-c", STOPPED], rows=3, cols=12) as child:
        child.wait_for("ready", timeout=vt_timeout(30))
        settle(child.pid, "T", timeout=vt_timeout(30))
        with pytest.raises(WaitTimeout) as caught:
            child.wait_for("never", timeout=0)
    error = caught.value
    for other in (copy.copy(error), pickle.loads(pickle.dumps(error))):
        assert str(other) == str(error)
        other.condition = "later"
        assert str(other).endswith("; child stopped")


@needs_proc
def test_a_recycled_process_id_is_not_described() -> None:
    """Only a process this one started can be the child."""
    from libvt._posix import child_state

    assert child_state(1) is None
    assert child_state(0) is None
    assert child_state(2**22 + 1) is None


@needs_proc
def test_an_unreadable_state_leaves_the_timeout_alone(
    monkeypatch: pytest.MonkeyPatch,
    vt_timeout: collections.abc.Callable[[float], float],
) -> None:
    """Running out of descriptors cannot replace the error being reported."""

    def refuse(path: pathlib.Path) -> t.NoReturn:
        raise OSError(24, "Too many open files", str(path))

    with spawn([sys.executable, "-c", BLOCKED], rows=3, cols=12) as child:
        child.wait_for("ready", timeout=vt_timeout(30))
        with monkeypatch.context() as patch:
            patch.setattr(pathlib.Path, "read_bytes", refuse)
            with pytest.raises(WaitTimeout) as caught:
                child.wait_for("never", timeout=0)
    assert str(caught.value).endswith("; last screen {0: 'ready'}")


class TestFailureReplay:
    """A saved replay of a failed test says why the test failed."""

    CASE = """
import pathlib
import sys
import time

def test_timeout(vt_spawn, vt_timeout):
    child = vt_spawn(
        [sys.executable, "-u", "-c", "input('booting')"],
        rows=3,
        cols=20,
    )
    child.wait_for("booting", timeout=vt_timeout(10))
    if sys.platform == "linux":
        stat = pathlib.Path(f"/proc/{child.pid}/stat")
        deadline = time.monotonic() + vt_timeout(10)
        while stat.read_bytes().rpartition(b") ")[2][:1] != b"S":
            assert time.monotonic() < deadline, stat.read_bytes()
            time.sleep(0.005)
    child.wait_for("never", timeout=0.2)


def test_cleanup(vt_factory):
    term = vt_factory(rows=1, cols=8)
    term.feed(b"busy")
    try:
        with term.observe() as observer:
            observer.wait_for("ready", timeout=0)
    finally:
        term.feed(b"\\r\\x1b[Kcleanup")


def test_strict(vt_factory):
    import libvt

    config = libvt.Config(policy=libvt.Policy(strict=True))
    term = vt_factory(rows=1, cols=8, config=config)
    term.feed(b"busy")
    try:
        term.feed(b"\\x1b[999z")
    finally:
        term.reset()


def test_plain(vt_terminal):
    vt_terminal.feed(b"hello")
    assert vt_terminal.frame.text == "world"


def test_raised(vt_factory):
    vt_factory(rows=2, cols=8).feed(b"abc")
    raise RuntimeError("boom " + "x" * 5000)


class Unprintable(Exception):
    def __str__(self):
        raise RuntimeError("cannot print")


def test_path(vt_terminal):
    vt_terminal.feed(b"ready")
    raise RuntimeError(b"file-\\xff".decode("utf-8", errors="surrogateescape"))


def test_unprintable(vt_terminal):
    vt_terminal.feed(b"before")
    raise Unprintable()


def test_passes(vt_terminal):
    vt_terminal.feed(b"fine")
"""

    @pytest.mark.skipif(not POSIX, reason="the first test starts a POSIX program")
    @pytest.mark.slow  # Replay saved failures from a separate pytest session.
    def test_each_kind_of_failure_keeps_its_reason(
        self,
        tmp_path: pathlib.Path,
        vt_timeout: collections.abc.Callable[[float], float],
    ) -> None:
        """Replay a timeout, a failed assert and a long exception message."""
        (tmp_path / "test_case.py").write_text(self.CASE, encoding="utf-8")
        done = subprocess.run(
            [
                sys.executable,
                "-P",
                "-s",
                "-m",
                "pytest",
                "-q",
                "--no-header",
                "-p",
                "no:cacheprovider",
                "-p",
                "libvt.contrib.pytest",
                f"--vt-replay-dir={tmp_path / 'logs'}",
                "test_case.py",
            ],
            cwd=tmp_path,
            env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
            capture_output=True,
            text=True,
            errors="backslashreplace",
            check=False,
            timeout=vt_timeout(60),
        )
        assert "7 failed, 1 passed" in done.stdout, done.stdout + done.stderr
        files = {p.name.split("-")[1]: p for p in (tmp_path / "logs").glob("*.vtr")}
        assert sorted(files) == [
            "test_cleanup",
            "test_path",
            "test_plain",
            "test_raised",
            "test_strict",
            "test_timeout",
            "test_unprintable",
        ]

        def replayed(name: str) -> tuple[list[str], list[str]]:
            """Return the screen lines on stdout and the reason lines on stderr."""
            shown = subprocess.run(
                [
                    sys.executable,
                    "-P",
                    "-s",
                    "-m",
                    "libvt",
                    "replay",
                    os.fspath(files[name]),
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=vt_timeout(30),
            )
            return shown.stdout.splitlines(), shown.stderr.splitlines()

        screen, reason = replayed("test_timeout")
        assert screen == ["booting"]
        assert reason == [
            (
                "WaitTimeout: timed out after 0.2 s waiting for text 'never' "
                "during observation; last screen {0: 'booting'}"
                + ("; child sleeping" if LINUX else "")
            )
        ]
        assert replayed("test_path") == (["ready"], [r"RuntimeError: file-\udcff"])
        screen, reason = replayed("test_cleanup")
        assert screen == ["busy"]
        assert reason == [
            (
                "WaitTimeout: timed out after 0 s waiting for text 'ready' "
                "during observation; last screen {0: 'busy'}"
            )
        ]
        assert replayed("test_strict") == (
            ["busy"],
            ["ProtocolError: unhandled at byte 4: CSI z"],
        )
        screen, reason = replayed("test_plain")
        assert screen == ["hello"]
        assert reason[0] == "AssertionError: assert 'hello' == 'world'"
        assert replayed("test_unprintable") == (["before"], ["Unprintable"])
        screen, reason = replayed("test_raised")
        assert screen == ["abc"]
        # The reason is bounded, and the screen it follows is still replayable.
        assert reason[0].startswith("RuntimeError: boom xxxx")
        assert sum(map(len, reason)) < 2200
        frame = Recording.load(files["test_raised"]).replay(chunk_size=1).frame
        assert frame.lines[0] == "abc"
