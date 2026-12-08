"""Publication and hold tokens identify a live local owner across saved streams."""

from __future__ import annotations

import concurrent.futures
import copy
import multiprocessing
import os
import pathlib
import pickle
import subprocess
import sys
import time
import uuid

import pytest

import libvt as vt
from libvt.errors import EndOfStream, ForeignSourceError
from libvt.frame import Match, Revision
from libvt.observation import Bookmark
from libvt.recording import Checkpoint
from libvt.terminal import HoldToken

type HeldSource = tuple[HoldToken, Revision, Match, Bookmark]


def _first_source(path: pathlib.Path) -> HeldSource:
    term = vt.Terminal(rows=1, cols=8)
    term.feed(b"base\x1b[?2026h\rheld")
    held = term.sync_hold
    assert held is not None
    match = term.frame.find("base")[0]
    mark = term.open_view().bookmark(match)
    saved = term.checkpoint()
    saved.save(path)
    saved.save(path.with_suffix(".repeat"))
    assert term.expire_sync(held)
    assert term.frame.text == "held"
    return held, match.revision, match, mark


def _first_restore(path: pathlib.Path, foreign: list[HeldSource]) -> None:
    term = Checkpoint.load(path).restore()
    own = term.sync_hold
    assert own is not None
    assert term.frame.text == "base"
    assert term.working_frame().text == "held"
    view = term.open_view()
    for held, previous, match, mark in foreign:
        assert held.source == own.source and held.serial == own.serial
        assert held != own
        assert term.frame.revision != previous
        assert term.changes_since(previous).reason == "foreign revision"
        with pytest.raises(ForeignSourceError):
            view.bookmark(match)
        with pytest.raises(ForeignSourceError):
            view.locate(mark)
        assert not term.expire_sync(held)
        assert term.frame.text == "base"
    assert term.expire_sync(copy.deepcopy(own))
    assert term.frame.text == "held"
    assert not term.expire_sync(own)


def _spawn_first_terminals(folder: pathlib.Path) -> None:
    """Allocate first terminals in fresh interpreters and restore across them."""
    fresh = multiprocessing.get_context("spawn")
    foreign = []
    for name in ("source", "unrelated"):
        path = folder / name
        with concurrent.futures.ProcessPoolExecutor(1, mp_context=fresh) as worker:
            foreign.append(worker.submit(_first_source, path).result(60))
        assert path.read_bytes() == path.with_suffix(".repeat").read_bytes()
    with concurrent.futures.ProcessPoolExecutor(1, mp_context=fresh) as worker:
        worker.submit(_first_restore, folder / "source", foreign).result(60)


def test_first_restore_rejects_actual_tokens_from_two_fresh_interpreters(
    tmp_path: pathlib.Path,
) -> None:
    """Two senders and the receiver each allocate their first terminal.

    A short-lived interpreter spawns the workers. Spawning starts
    multiprocessing's resource tracker as a child of the spawning process, and
    one left under pytest is a child that later tests would wait on.
    """
    program = (
        "import pathlib, sys\n"
        "from tests.test_publication_owners import _spawn_first_terminals\n"
        "_spawn_first_terminals(pathlib.Path(sys.argv[1]))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", program, str(tmp_path)],
        cwd=pathlib.Path(__file__).parents[1],
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_eof_is_final_for_registered_and_late_readers() -> None:
    """A following input epoch cannot reopen an already-finished subscription."""
    term = vt.Terminal(rows=1, cols=8)
    term.feed(b"base")
    with term.observe() as fast, term.observe() as queued:
        term.feed(b"\x1b[?2026h\rfinal")
        term.finish()
        term.finish()
        assert next(fast).text == "final"
        assert next(fast, None) is None
        with term.observe() as after_finish:
            assert after_finish.initial.text == "final"
            term.reset()
            with term.observe() as after_reset:
                term.feed(b"next")
                assert next(after_reset).text == "next"
                term.reset()
                assert next(after_reset).text == ""
            assert next(queued).text == "final"
            for observer in (fast, queued, after_finish):
                with pytest.raises(EndOfStream):
                    observer.wait_for("next", timeout=0)


@pytest.mark.parametrize("chunks", [(b"A\x1b[M",), (b"A", b"\x1b[M")])
def test_deleting_a_line_publishes_its_replacement(chunks: tuple[bytes, ...]) -> None:
    """A cursor move after deleting a line leaves both blank rows clean."""
    term = vt.Terminal(rows=2, cols=4)
    initial = term.frame
    for chunk in chunks:
        term.feed(chunk)
    current = term.frame
    assert current.lines == ("", "")
    assert current[0].identity == initial[1].identity
    assert current[1].identity > current[0].identity
    assert current.row_changes_since(initial).dirty_rows == (0, 1)
    for live in (term, term.checkpoint().restore()):
        before = live.frame
        live.feed(b"\x1b[C")
        assert live.frame.row_changes_since(before).dirty_rows == ()
        assert live.frame.cursor is not None
        assert live.frame.cursor.position == (0, 1)


def test_discarded_view_never_matches_a_new_views_revision() -> None:
    """Keeping a renderer's token is sufficient to distinguish its old view."""
    term = vt.Terminal(rows=1, cols=8)
    previous = set()
    for _ in range(128):
        view = term.open_view()
        frame = view.frame
        assert frame.revision not in previous
        for revision in previous:
            assert view.changes_since(revision).reason == "foreign revision"
        previous.add(frame.revision)
        del view


def test_detached_hold_lifecycle_needs_no_clock_pid_or_entropy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller can fork, restore and expire a hold without consulting the host."""

    def forbid(*_: object) -> None:
        pytest.fail("detached emulation read the host clock, process ID or entropy")

    with monkeypatch.context() as patched:
        for name in ("monotonic", "monotonic_ns", "time", "time_ns", "perf_counter"):
            patched.setattr(time, name, forbid)
        patched.setattr(uuid, "uuid4", forbid)
        for name in ("urandom", "getpid", "getrandom"):
            if hasattr(os, name):
                patched.setattr(os, name, forbid)
        term = vt.Terminal(rows=1, cols=8)
        term.feed(b"base\x1b[?2026h\rheld")
        token = term.sync_hold
        assert token is not None
        term.feed(b"\x1b[?2026h")
        assert term.sync_hold == token
        for other in (term.fork(), term.checkpoint().restore()):
            assert not other.expire_sync(token)
            current = other.sync_hold
            assert current is not None and other.expire_sync(current)
            assert other.frame.text == "held"
        term.reset()
        term.feed(b"next\x1b[?2026h\rLAST")
        assert not term.expire_sync(token)
        assert term.frame.text == "next"
        term.finish()
        assert term.frame.text == "LAST"


class _AttemptTimeout(vt.errors.WaitTimeout):
    __slots__ = ("attempt",)

    def __init__(self, frame: vt.Frame, attempt: int) -> None:
        self.attempt = attempt
        super().__init__("read", frame)


def test_structured_errors_survive_copy_and_pickle() -> None:
    """A worker can forward structured failures without rerunning their constructors."""
    from libvt import errors
    from libvt.session import Capture, Completed, Source

    term = vt.Terminal(rows=2, cols=8)
    term.feed_text("a界\r\nready")
    frame = term.frame
    capture = Capture(
        frame, Source("native", "pty", None), b"ready", 5, False, "eof", True
    )
    result = Completed(("child",), 17, frame, capture)
    timeout = errors.WaitTimeout("wait", frame, capture)
    timeout.condition = "done"
    timeout.parser_state = "ground"
    failures = (
        timeout,
        _AttemptTimeout(frame, 3),
        errors.EndOfStream("wait", frame, capture),
        errors.RunTimeout("exit", capture, result.args, 0.25, 17),
        errors.ProtocolError("CSI", "bad parameter", 10),
        errors.LimitExceeded("OSC", "too long", 12),
        errors.BackendError("pty", "read", capture),
        errors.ProcessFailed(result),
        errors.ObservationGap("overflow", frame.revision, frame),
    )
    for error in failures:
        error.add_note("from worker")
        for restored in (
            copy.copy(error),
            copy.deepcopy(error),
            pickle.loads(pickle.dumps(error)),
        ):
            assert type(restored) is type(error)
            assert restored.args == error.args and str(restored) == str(error)
            assert restored.__dict__.keys() == error.__dict__.keys()
            for key, value in vars(error).items():
                if isinstance(value, Revision):
                    other = getattr(restored, key)
                    assert (other.source, other.epoch, other.serial, other.view) == (
                        value.source,
                        value.epoch,
                        value.serial,
                        value.view,
                    )
                else:
                    assert getattr(restored, key) == value
            if isinstance(restored, _AttemptTimeout):
                assert restored.attempt == 3
            if isinstance(restored, errors.RunTimeout):
                assert restored.frame is restored.capture.frame
            restored.add_note("copy")
            assert error.__notes__ == ["from worker"]
