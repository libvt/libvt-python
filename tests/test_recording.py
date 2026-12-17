"""A journal preserves intermediate publications, decision order and recovery limits."""

from __future__ import annotations

import dataclasses
import gzip
import io
import json
import pathlib

import pytest

import libvt as vt
from libvt import events
from libvt.errors import CheckpointError, IncompleteRecording
from libvt.recording import Recording


@pytest.mark.parametrize(
    ("cols", "wire", "digest", "text"),
    [
        (
            3,
            b"A",
            "7bfec826512813a7ec8fd76ce825d7b2685616475d88bd617a2f6f4d97f81a9f",
            "A",
        ),
        (
            1,
            b"\x1b]4;19;#102132\x07\x1b[4;58;5;19mU",
            "1ed4085dfd234ee7d3ef886042b69b8ef400fa83e33a80a07705413271342739",
            "U",
        ),
        (
            6,
            b"A\x1b[31m\x1b[4GB\x1b[0m",
            "8600964874dcd6cd249a1398b828e3c38672057921e4c56ff218cc6f0758234e",
            "A  B",
        ),
    ],
    ids=["padding", "underline", "sparse"],
)
def test_replay_verifies_version_one_assertions(
    cols: int, wire: bytes, digest: str, text: str
) -> None:
    """A recorded display matches only the original content and rendition."""
    from libvt._failure_replay import AssertionView

    saved = AssertionView.read(
        ("published", False, 0, 0, 1, cols, bytes.fromhex(digest))
    )
    term = vt.Terminal(rows=1, cols=cols)
    term.feed(wire)
    assert saved.output(term) == (text, 0)
    term.reset()
    term.feed(b"\x1b[1m" + wire)
    assert saved.output(term)[1] == 1


@pytest.mark.parametrize("quiet", [b"", b"\x07"], ids=["empty", "bell"])
def test_restoring_alternate_screen_keeps_the_observer_slot(quiet: bytes) -> None:
    """Restore the alternate screen with scrollback in the inactive buffer."""
    from libvt.recording import Checkpoint

    path = pathlib.Path(__file__).with_name("data") / "checkpoint-v1-alternate.vtc"
    term = Checkpoint.load(path).restore()
    with term.observe(capacity=1) as updates:
        before = term.frame
        term.feed(quiet)
        term.feed(b"X")
        assert next(updates).text == "X"
        assert term.frame.revision.serial == before.revision.serial + 1


@pytest.mark.parametrize("reopen", [False, True], ids=["shared", "reopened"])
@pytest.mark.parametrize("chunk", [None, 1], ids=["whole", "bytewise"])
def test_replaying_a_link_keeps_the_scrollback_charge(
    tmp_path: pathlib.Path, *, reopen: bool, chunk: int | None
) -> None:
    """Adjacent cells share a charge only while the same link stays open."""
    start = b"\x1b]8;;https://example.test/\x07"
    stop = b"\x1b]8;;\x07"
    wire = start + b"A" + (stop + start if reopen else b"") + b"B" + stop
    config = vt.Config(limits=vt.Limits(max_scrollback_bytes=75))
    term = vt.Terminal(rows=1, cols=2, config=config)
    for i in range(0, len(wire), chunk or len(wire)):
        term.feed(wire[i : i + (chunk or len(wire))])
    fork = term.fork()
    restored = term.checkpoint().restore()
    with term.record() as recording:
        term.feed(b"\r\nC")
    path = tmp_path / "links.vtr"
    recording.save(path)
    for copy in (fork, restored):
        copy.feed(b"\r\nC")
    for copy in (term, fork, restored, Recording.load(path).replay(chunk_size=chunk)):
        assert tuple(row.text for row in copy.frame.history) == (
            () if reopen else ("AB",)
        )
        assert copy.frame.lines == ("C",)


def test_recording_captures_the_state_at_entry(tmp_path: pathlib.Path) -> None:
    """The checkpoint and first action meet at the same input boundary."""
    term = vt.Terminal(rows=1, cols=6)
    journal = term.record()
    before = term.frame
    term.feed(b"A")
    with journal:
        journal.mark("entry", frame=term.frame)
        with pytest.raises(IncompleteRecording):
            journal.mark("before", frame=before)
        term.feed(b"B")
    term.feed(b"C")
    assert journal.replay(to="entry").frame.text == "A"
    assert journal.replay().frame.text == "AB"
    trace = tmp_path / "delayed.vtr"
    journal.save(trace)
    assert Recording.load(trace).replay(chunk_size=1).frame.text == "AB"


def test_recording_cannot_silently_skip_a_gap() -> None:
    """A second block needs its own initial checkpoint."""
    term = vt.Terminal(rows=1, cols=6)
    with term.record() as journal:
        term.feed(b"L")
        with pytest.raises(RuntimeError, match="once"), journal:
            pytest.fail("nested recording reused the same journal")
        term.feed(b"A")
    term.feed(b"B")
    with pytest.raises(RuntimeError, match="once"), journal:
        pytest.fail("a closed journal accepted a gap")
    assert journal.replay().frame.text == "LA"


@pytest.mark.parametrize("width", [7, 9, 11, 12])
def test_version_one_policy_fields_keep_their_meaning(width: int) -> None:
    """The reserved checksum flag must not shift the passthrough or strict flag."""
    from libvt.recording import _decode

    fields = [
        False,
        "ask",
        True,
        False,
        True,
        False,
        True,
        False,
        False,
        False,
        True,
        True,
    ]
    archived = json.dumps([["r", 0], [["v", "Policy", fields[:width]]]]).encode()
    assert _decode(archived, vt.Limits()) == vt.Policy(
        emit_replies=False,
        clipboard_read="ask",
        clipboard_write=True,
        strict=True,
        track_graphics=width < 9,
        allow_color_queries=width < 9,
        allow_notifications=width < 11,
        allow_notification_queries=width >= 11,
        abort_dispatch_osc=width == 12,
    )


def test_replay_skips_expired_requests_after_guest_reset(
    tmp_path: pathlib.Path,
) -> None:
    """A guest reset invalidates earlier reads even with the same selection."""
    received: list[events.Event] = []
    term = vt.Terminal(
        rows=1,
        cols=8,
        config=vt.Config(policy=vt.Policy(clipboard_read="ask")),
        on_event=received.append,
    )
    query = b"\x1b]52;c;?\x07"
    with term.record() as journal:
        term.feed(query + b"\x1bc" + query)
        requests = [e for e in received if isinstance(e, events.ClipboardRead)]
        assert len(requests) == 2
        requests[-1].reply("go")
    expected = term.take_replies()
    assert expected == b"\x1b]52;c;Z28=\x1b\\"
    path = tmp_path / "requests.vtr"
    journal.save(path)
    assert journal.replay().take_replies() == expected
    assert Recording.load(path).replay(chunk_size=1).take_replies() == expected


@pytest.mark.parametrize("reset", [True, False])
def test_recorded_strict_error_preserves_the_consumed_prefix(
    tmp_path: pathlib.Path, reset: bool
) -> None:
    """After a caught error only the bytes through the diagnostic were consumed."""
    from libvt.errors import ProtocolError

    term = vt.Terminal(rows=2, cols=12, config=vt.Config(policy=vt.Policy(strict=True)))
    with term.record() as journal:
        with pytest.raises(ProtocolError, match="unhandled"):
            term.feed(b"ok\x1b[999zignored")
        if reset:
            term.reset()
        term.feed(b"hello")
        journal.mark("done", frame=term.frame)
        term.feed(b"!")
    expected = "hello" if reset else "okhello"
    assert journal.complete and term.frame.text == expected + "!"
    path = tmp_path / "strict.vtr"
    journal.save(path)
    assert journal.replay(to="done").frame.text == expected
    assert Recording.load(path).replay(chunk_size=1).frame.text == term.frame.text

    # The same diagnostic at another wire boundary is a different failure.
    action = journal._actions.index(("bytes", b"\x1b[999z"))
    journal._actions[action] = ("bytes", b"\x1b[9z")
    with pytest.raises(ProtocolError, match="unhandled"):
        journal.replay()


def test_recorded_strict_diagnostic_precedes_callback_actions() -> None:
    """The callback can drain replies before the caller catches a strict error."""
    from libvt.errors import ProtocolError

    drained = []

    def on_event(event: events.Event) -> None:
        if isinstance(event, events.Diagnostic):
            drained.append(term.take_replies())

    term = vt.Terminal(
        rows=1,
        cols=12,
        config=vt.Config(policy=vt.Policy(strict=True)),
        on_event=on_event,
    )
    with term.record() as journal:
        with pytest.raises(ProtocolError):
            term.feed(b"ok\x1b[5n\x1b[999zignored")
        term.feed(b"hello")
        journal.mark("done", frame=term.frame)
    assert drained == [b"\x1b[0n"]
    replayed = journal.replay(to="done", chunk_size=1)
    assert replayed.frame.text == "okhello"
    assert replayed.take_replies() == b""


def test_recorded_strict_theme_failure_preserves_publication(
    tmp_path: pathlib.Path,
) -> None:
    """The theme publishes before the notification reaches its reply limit."""
    from libvt.errors import LimitExceeded

    term = vt.Terminal(
        rows=1,
        cols=6,
        config=vt.Config(
            limits=vt.Limits(max_reply_bytes=0), policy=vt.Policy(strict=True)
        ),
    )
    with term.record() as journal:
        term.feed(b"x\x1b[?2031h")
        before = term.frame.appearance
        journal.mark("before", frame=term.frame)
        with pytest.raises(LimitExceeded):
            term.set_theme(vt.Theme(scheme="light"))
        journal.mark("after", frame=term.frame)

    path = tmp_path / "theme.vtr"
    journal.save(path)
    loaded = Recording.load(path)
    assert before != term.frame.appearance
    assert loaded.replay(to="before").frame.appearance == before
    assert loaded.replay(to="after").frame.appearance == term.frame.appearance


@pytest.mark.parametrize("caught", [True, False])
def test_recorded_strict_callback_failure_requires_reset(
    tmp_path: pathlib.Path, caught: bool
) -> None:
    """Only a failure that leaves the host callback requires a hard reset."""
    from libvt.errors import LimitExceeded

    def answer(event: events.Event) -> None:
        if isinstance(event, events.ClipboardRead):
            try:
                event.reply("too long")
            except LimitExceeded:
                if not caught:
                    raise

    term = vt.Terminal(
        rows=1,
        cols=12,
        config=vt.Config(
            limits=vt.Limits(max_reply_bytes=1),
            policy=vt.Policy(strict=True, clipboard_read="ask"),
        ),
        on_event=answer,
    )
    query = b"go\x1b]52;c;?\x07"
    with term.record() as journal:
        if caught:
            term.feed(query)
        else:
            with pytest.raises(LimitExceeded):
                term.feed(query)

    path = tmp_path / "callback.vtr"
    journal.save(path)
    for restored in (term, journal.replay(), Recording.load(path).replay(chunk_size=1)):
        if not caught:
            with pytest.raises(ValueError, match="hard reset"):
                restored.feed(b"after")
            restored.reset()
        restored.feed(b"after")
        assert restored.frame.text == ("goafter" if caught else "after")


def test_answer_order_and_late_mark(tmp_path: pathlib.Path) -> None:
    """A later mark can replay an earlier commit with recorded answers in order."""

    def grant(event: events.Event) -> None:
        if isinstance(event, events.ClipboardRead):
            event.reply("A")

    term = vt.Terminal(
        rows=1,
        cols=8,
        config=vt.Config(policy=vt.Policy(clipboard_read="ask")),
        on_event=grant,
    )
    with term.record() as journal, term.observe() as seen:
        term.feed(
            b"\x1b]52;c;?\x07\x1b[6n\x1b[?2026hflash\x1b[?2026l\x1b[?2026h\r\x1b[Kbase\x1b[?2026l"
        )
        flash = seen.wait_for_appearance("flash", timeout=0)
        journal.mark("before-base", frame=flash)
    live = term.take_replies()
    assert live == b"\x1b]52;c;QQ==\x1b\\\x1b[1;1R"
    trace = tmp_path / "actions.vtr"
    journal.save(trace)
    loaded = Recording.load(trace)
    assert loaded.replay(to="before-base", chunk_size=1).frame.text == "flash"
    replayed = loaded.replay(chunk_size=2)
    assert replayed.frame.text == "base"
    assert replayed.take_replies() == live


@pytest.mark.parametrize("chunk_size", [None, 1, 4])
def test_historical_clipboard_answers_replay_the_issued_selection(
    chunk_size: int | None,
) -> None:
    """Replay the old wheel's interleaved approvals, including its empty target."""
    path = pathlib.Path(__file__).parent / "data/clipboard-answers-44ae1ed.vtr.gz"
    journal = Recording.load(io.BytesIO(gzip.decompress(path.read_bytes())))
    assert (
        journal.replay(to="before-answers", chunk_size=chunk_size).take_replies() == b""
    )
    term = journal.replay(chunk_size=chunk_size)
    assert term.frame.text == "OK"
    assert term.take_replies() == (
        b"\x1b]52;q8;aXJpcw==\x1b\\\x1b]52;c;Yw==\x1b\\\x1b]52;;d2lkZQ==\x1b\\"
    )
    received: list[events.Event] = []
    live = vt.Terminal.resume(term.checkpoint(), on_event=received.append)
    live.feed(b"\x1b]52;q8;?\x07\x1b]52;;?\x07")
    assert [e.selection for e in received if isinstance(e, events.ClipboardRead)] == [
        "c"
    ]
    assert live.take_replies() == b""


def test_an_answer_without_a_matching_recorded_request_is_incomplete() -> None:
    """A saved approval cannot synthesize a missing guest request."""
    term = vt.Terminal(rows=1, cols=8)
    with term.record() as journal:
        term.feed(b"no query")
    journal._actions.append(("answer", ("q8", "iris")))
    with pytest.raises(IncompleteRecording, match="missing clipboard decision"):
        journal.replay()


def test_copy_preserves_decoders_held_frame_and_pending_reply(
    tmp_path: pathlib.Path,
) -> None:
    """Resume both buffers, queued replies and a partial held control."""
    limits = dataclasses.replace(vt.Limits(), max_continuation_bytes=16)
    term = vt.Terminal(rows=2, cols=8, config=vt.Config(limits=limits))
    term.feed(b"base\x1b[6n\x1b[?2026h\r\x1b[31")
    cp = term.checkpoint()
    p = tmp_path / "held.vtc"
    cp.save(p)
    restored = vt.Terminal.resume(type(cp).load(p, limits=limits))
    assert restored.frame == term.frame and restored.frame.text == "base"
    assert restored.sync_hold != term.sync_hold
    for t in (term, restored):
        t.feed(b"mRED\x1b[?2026l")
    assert (
        restored.frame == term.frame and restored.take_replies() == term.take_replies()
    )
    with pytest.raises(CheckpointError):
        type(cp).load(p, limits=dataclasses.replace(limits, max_checkpoint_bytes=12))


def test_budget_refuses_unknown_end() -> None:
    """An exhausted recording refuses to replay an unknown end."""
    term = vt.Terminal(rows=1, cols=8)
    with term.record(max_bytes=0) as r:
        term.feed(b"a")
    assert not r.complete
    with pytest.raises(IncompleteRecording):
        r.replay()


@pytest.mark.parametrize(
    ("prefix", "end"), [(b"\x1b[1;", b"2HZ"), ("界".encode()[:2], "界".encode()[2:])]
)
def test_recipient_limits_saved_continuation(
    tmp_path: pathlib.Path, prefix: bytes, end: bytes
) -> None:
    """Load and resume enforce the recipient ceiling for CSI and UTF-8 prefixes."""
    limits = vt.Limits(max_continuation_bytes=16)
    term = vt.Terminal(rows=2, cols=6, config=vt.Config(limits=limits))
    term.feed(b"base\x1b[?2026h\rX" + prefix)
    checkpoint = term.checkpoint()
    path = tmp_path / "pending.vtc"
    checkpoint.save(path)
    strict = vt.Limits(max_continuation_bytes=len(prefix) - 1)
    exact = vt.Limits(max_continuation_bytes=len(prefix))
    with pytest.raises(CheckpointError, match="continuation"):
        type(checkpoint).load(path, limits=strict)
    with pytest.raises(CheckpointError, match="continuation"):
        vt.Terminal.resume(checkpoint, limits=strict)
    restored = vt.Terminal.resume(type(checkpoint).load(path, limits=exact))
    with term.record() as journal:
        term.feed(end + b"\x1b[?2026l")
    restored.feed(end + b"\x1b[?2026l")
    assert term.frame == restored.frame == journal.replay().frame
    path = tmp_path / "pending.vtr"
    journal.save(path)
    with pytest.raises(CheckpointError, match="continuation"):
        Recording.load(path, limits=strict)
    assert Recording.load(path, limits=exact).replay().frame == restored.frame


def test_recording_accounts_for_named_marks(tmp_path: pathlib.Path) -> None:
    """Exhausting a journal with a mark preserves already complete intervals."""
    term = vt.Terminal(rows=1, cols=2)
    with term.record(max_bytes=65536) as recording:
        recording.mark("initial", frame=term.frame)
        with pytest.raises(IncompleteRecording, match="budget"):
            recording.mark("x" * 65536, frame=term.frame)
    assert not recording.complete and recording.marks == ("initial",)
    path = tmp_path / "prefix.vtr"
    recording.save(path)
    saved = Recording.load(path)
    assert saved.replay(to="initial").frame == term.frame
    with pytest.raises(IncompleteRecording):
        saved.replay()


@pytest.mark.parametrize("kind", ["checkpoint", "recording"])
def test_saved_state_rejects_incompatible_root(
    tmp_path: pathlib.Path, kind: str
) -> None:
    """A valid envelope with the wrong state kind fails during load."""
    from libvt.recording import Checkpoint

    dest = tmp_path / "broken.state"
    data = b"[null,[]]"
    dest.write_bytes(
        f"libvt {kind} 1 published-frame/1 unicode-17.0 {len(data)}\n".encode() + data
    )
    load = Checkpoint.load if kind == "checkpoint" else Recording.load
    with pytest.raises(CheckpointError):
        load(dest)


def test_resume_pen_margins_and_hidden_working_state() -> None:
    """Checkpoints resume the pen and margins at each captured observation."""
    from libvt.style import AnsiColor, Hyperlink

    live = vt.Terminal(rows=4, cols=8)
    live.feed(b'head\x1b[2;4r\x1b[?69h\x1b[2;5s\x1b[?6h\x1b[32m\x1b[1"q')
    live.feed(b"\x1b]8;id=work;https://example.test/\x1b\\A")
    before = live.checkpoint()
    frozen = live.frame
    live.feed(b'\x1b[?2026h\x1b[?6;69l\x1b[1;2r\x1b[31m\x1b[0"q\x1b]8;;\x1b\\B')
    during = live.checkpoint()
    assert live.frame is frozen
    live.feed(b"\x1b[?2026l\x1b[2J")

    old, new = vt.Terminal.resume(before), vt.Terminal.resume(during)
    old.feed(b"\x1b[1;2HZ")
    new.feed(b"\x1b[1;2HZ\x1b[?2026l")
    previous, current = old.frame[1, 2], new.frame[0, 1]
    assert (
        previous.text,
        previous.style.fg,
        previous.protected,
        previous.hyperlink,
    ) == ("Z", AnsiColor.GREEN, True, Hyperlink("https://example.test/", "work"))
    assert (current.text, current.style.fg, current.protected, current.hyperlink) == (
        "Z",
        AnsiColor.RED,
        False,
        None,
    )


@pytest.mark.slow  # Run a failing suite and read its saved artifacts.
def test_pytest_failure_replays_its_assertion_before_worker_and_child_cleanup(
    tmp_path: pathlib.Path,
) -> None:
    """Save a matched owner's exact input prefix and each unrelated failure's owners."""
    import os
    import subprocess
    import sys

    script = tmp_path / "test_guest.py"
    script.write_text(
        r"""import sys
from concurrent.futures import ThreadPoolExecutor
from libvt.terminal import Boundary
from libvt.testing import assert_box, assert_screen

def test_prefix(vt_factory):
    other = vt_factory(rows=1, cols=10)
    other.feed(b'other')
    t = vt_factory(rows=2, cols=12)
    wire = b'ignore\x1b[?2026hOK\x1b[?2026lunused'
    step = t.feed_until(wire, offset=6, stop=Boundary.SYNC_END)
    assert wire[step.offset:] == b'unused'
    t.feed(b'\xe7')
    try:
        assert_screen(t, ['bad'])
    finally:
        t.feed(b'\x95\x8cAFTER')

def test_worker(vt_factory):
    t = vt_factory(rows=1, cols=8)
    t.feed(b'before')
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            pool.submit(assert_box,t,'┌────────┐\n│wrong   │\n└────────┘').result()
        finally:
            t.feed(b'\rlate!!!!')

def test_child(vt_spawn, vt_factory):
    other = vt_factory()
    other.feed(b'unrelated')
    program = "print('CHILD READY'); input(); print('AFTER CLEANUP'); input()"
    p = vt_spawn([sys.executable,'-u','-c',program], rows=4, cols=18)
    p.wait_for('CHILD READY',timeout=15)
    try:
        assert_screen(p,['wrong'])
    finally:
        p.send_line('continue')
        p.wait_for('AFTER CLEANUP',timeout=15)

def test_held(vt_factory):
    t = vt_factory(rows=2, cols=9)
    t.feed(b'BASE\x1b[?2026h\rBUSY')
    active = t.working_frame()
    t.feed(b'\rLATER')
    try:
        assert_screen(active,['wrong'])
    finally:
        t.feed(b'\x1b[?2026l')

def test_crop(vt_factory):
    t = vt_factory(rows=2,cols=6)
    t.feed(b'OLD\r\nabcdef\r\nghijkl')
    crop = t.frame.retained[:2, 1:4]
    t.feed(b'\rLATER')
    assert_screen(crop,['wrong'])

def test_scroll(vt_factory):
    t = vt_factory(rows=2, cols=6)
    t.feed(b'zero\r\none\r\ntwo\r\nthree\r\nfour')
    page = t.frame.viewport(1)
    t.feed(b'\rNEXT')
    assert_screen(page, ['wrong'])

def test_view(vt_factory):
    t = vt_factory(rows=2, cols=6)
    view = t.open_view()
    t.feed(b'READY')
    assert_screen(view, ['wrong'])

def test_scrolledview(vt_factory):
    t = vt_factory(rows=2, cols=6)
    t.feed(b'zero\r\none\r\ntwo\r\nthree\r\nfour')
    view = t.open_view()
    view.scroll(1)
    seen = view.frame
    view.scroll(2)
    t.feed(b'\rNEXT')
    assert_screen(seen, ['wrong'])

def test_viewcrop(vt_factory):
    t = vt_factory(rows=2, cols=6)
    t.feed(b'zero\r\none\r\ntwo\r\nthree\r\nfour')
    view = t.open_view()
    view.scroll(1)
    selection = view.frame.viewport(1)[1:, :4][:, 1:3]
    t.feed(b'\rNEXT')
    assert_screen(selection, ['wrong'])

def test_scrollcrop(vt_factory):
    t = vt_factory(rows=2, cols=6)
    t.feed(b'zero\r\none\r\ntwo\r\nthree\r\nfour')
    selection = t.working_frame().viewport(2)[1:, :4][:, 1:3]
    assert_screen(selection, ['wrong'])

def test_group(vt_factory):
    failures = []
    for label in ('one', 'two'):
        t = vt_factory(rows=1,cols=8)
        t.feed_text(label)
        try:
            assert_screen(t,['other'])
        except AssertionError as e:
            failures.append(e)
        t.feed(b'X')
    raise ExceptionGroup('two real assertions', failures)

def test_many(vt_factory):
    for word in ('left','right'):
        t=vt_factory(rows=1,cols=8)
        t.feed_text(word)
    assert False
""",
        encoding="utf-8",
    )
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    destination = tmp_path / "failures"
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "pytest",
            "-q",
            "-p",
            "libvt.contrib.pytest",
            f"--vt-replay-dir={destination}",
            str(script),
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        capture_output=True,
        check=False,
        timeout=75,
    )
    assert result.returncode == 1 and b"12 failed" in result.stdout, result.stdout
    for name, expected in (
        ("prefix", ["OK"]),
        ("worker", ["before"]),
        ("child", ["CHILD READY"]),
        ("held", ["BUSY"]),
        ("crop", ["LD\nbcd"]),
        ("scroll", ["two\nthree"]),
        ("scrollcrop", ["wo"]),
        ("view", ["READY"]),
        ("scrolledview", ["two\nthree"]),
        ("viewcrop", ["wo"]),
        ("group", ["one", "two"]),
        ("many", ["left", "right"]),
    ):
        paths = sorted(destination.glob(f"*-test_{name}-*.vtr"))
        rendered = []
        for path in paths:
            playback = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-m",
                    "libvt",
                    "replay",
                    "--chunk-size",
                    "1",
                    str(path),
                ],
                capture_output=True,
                check=False,
                timeout=20,
            )
            assert playback.returncode == 0, playback.stderr
            rendered.append(playback.stdout.decode("utf-8").strip())
        assert rendered == expected, name
        if name == "prefix":
            t = Recording.load(paths[0]).replay()
            t.feed(b"\x95\x8c")
            assert t.frame.text == "OK界"
        elif name == "held":
            t = Recording.load(paths[0]).replay()
            assert t.frame.text == "BASE" and t.working_frame().text == "BUSY"


@pytest.mark.slow  # Run a failing suite and read its saved artifacts.
def test_pytest_can_inspect_an_assertion_when_exact_capture_is_unavailable(
    tmp_path: pathlib.Path,
) -> None:
    """An exact replay can fail while an offline caller reads the observed display."""
    import base64
    import os
    import subprocess
    import sys

    script = tmp_path / "test_observed.py"
    script.write_text(
        """
import libvt as vt
from libvt.testing import assert_screen

def builder(vt_factory):
    limits = vt.Limits(max_checkpoint_bytes=1)
    return vt_factory(rows=2, cols=8, config=vt.Config(limits=limits))

def test_unavailable(vt_factory):
    term = builder(vt_factory)
    term.feed("late 界".encode())
    try:
        assert_screen(term, ["early"])
    finally:
        term.feed(b"\\r\\x1b[KAFTER")

def test_fallback(vt_factory):
    term = builder(vt_factory)
    term.feed("plain 界".encode())
    assert 1 == 2

def test_budget(vt_factory, monkeypatch):
    record = vt.Terminal.record
    def limited(owner, *, max_bytes=50000):
        return record(owner, max_bytes=min(max_bytes, 50000))
    monkeypatch.setattr(vt.Terminal, "record", limited)
    term = vt_factory(rows=2, cols=8)
    term.feed(b"prefix")
    term.feed(b"\\x00" * 10001)
    term.feed(b"\\r\\x1b[Klate gap")
    assert_screen(term, ["early"])

def test_complete(vt_factory):
    term = vt_factory(rows=1, cols=3)
    term.feed(b"\\x1b[31mOK!\\x1b[0m")
    assert_screen(term, ["bad"])
""",
        encoding="utf-8",
    )
    dest = tmp_path / "artifacts"
    failed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-m",
            "pytest",
            "-q",
            "-p",
            "libvt.contrib.pytest",
            f"--vt-replay-dir={dest}",
            str(script),
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert failed.returncode == 1 and b"4 failed" in failed.stdout
    for name, actual in (
        ("unavailable", "late 界"),
        ("fallback", "plain 界"),
        ("budget", "late gap"),
    ):
        (journal,) = dest.glob(f"*-test_{name}-*.vtr")
        saved = Recording.load(journal)
        assert not saved.complete
        with pytest.raises(IncompleteRecording):
            saved.replay()
        for argv, pipe in (
            ([str(journal)], None),
            (["-", "--chunk-size", "1"], journal.read_bytes()),
        ):
            result = subprocess.run(
                [sys.executable, "-I", "-m", "libvt", "replay", *argv],
                input=pipe,
                capture_output=True,
                check=False,
                timeout=10,
            )
            assert result.returncode == 1, result.stderr
            display = result.stdout.decode("utf-8")
            assert f"row 0: {actual!r}" in display and "Replay unavailable" in display
            assert "AFTER" not in display and not result.stderr
            if name == "budget":
                assert "outside the retained interval" in display
            else:
                assert "initial state was not retained" in display
            if name != "fallback":
                assert "expected 'e', actual 'l'" in display

    (complete,) = dest.glob("*-test_complete-*.vtr")
    original = complete.read_bytes()
    first = Recording.load(complete).replay().frame
    assert (
        first.text == "OK!" and first.cursor is not None and first.cursor.pending_wrap
    )
    reported = subprocess.run(
        [sys.executable, "-I", "-m", "libvt", "replay", str(complete)],
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert reported.returncode == 0 and reported.stdout == b"OK!\n"
    assert b"expected 'b', actual 'O'" in reported.stderr

    for before, after in ((b"\x1b[31m", b"\x1b[32m"), (b"\x1b[0m", b"\x1b[3G")):
        old = b'"' + base64.b64encode(before) + b'"'
        new = b'"' + base64.b64encode(after) + b'"'
        assert original.count(old) == 1
        changed = original.replace(old, new)
        path = tmp_path / "changed.vtr"
        path.write_bytes(changed)
        reconstructed = Recording.load(path).replay().frame
        assert reconstructed.text == first.text
        if before.endswith(b"31m"):
            assert reconstructed[0, 0].style.fg != first[0, 0].style.fg
        else:
            assert (
                reconstructed.cursor is not None
                and not reconstructed.cursor.pending_wrap
            )
        replayed = subprocess.run(
            [sys.executable, "-I", "-m", "libvt", "replay", str(path)],
            capture_output=True,
            check=False,
            timeout=10,
        )
        assert replayed.returncode == 1
        assert replayed.stdout.splitlines()[-2:] == [
            b"Replayed frame differs from the artifact",
            b"OK!",
        ]


@pytest.mark.parametrize("kind", ["checkpoint", "recording"])
def test_saving_over_a_public_file_installs_a_private_complete_artifact(
    tmp_path: pathlib.Path, kind: str
) -> None:
    """Readers of the old inode keep their data; new readers get the full artifact."""
    import os
    import stat

    from libvt.recording import Checkpoint

    term = vt.Terminal(rows=1, cols=8)
    with term.record() as recording:
        term.feed(b"saved")
    artifact = term.checkpoint() if kind == "checkpoint" else recording
    path = tmp_path / kind
    path.write_bytes(b"previous")
    if os.name == "posix":
        path.chmod(0o644)
        prior_link = tmp_path / "prior"
        prior_link.hardlink_to(path)
    artifact.save(path)
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert (tmp_path / "prior").read_bytes() == b"previous"
    if kind == "checkpoint":
        resumed = vt.Terminal.resume(Checkpoint.load(path))
    else:
        resumed = Recording.load(path).replay()
    assert resumed.frame.text == "saved"


@pytest.mark.parametrize("kind", ["checkpoint", "recording"])
def test_failed_artifact_install_retains_the_previous_file(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """An unsuccessful replacement leaves the previous artifact and no staging file."""
    import os

    term = vt.Terminal(rows=1, cols=8)
    with term.record() as recording:
        term.feed(b"saved")
    artifact = term.checkpoint() if kind == "checkpoint" else recording
    path = tmp_path / kind
    path.write_bytes(b"previous")

    def busy(source: object, destination: object) -> None:
        assert pathlib.Path(str(destination)) == path
        assert pathlib.Path(str(source)).read_bytes().startswith(b"libvt ")
        msg = "target busy"
        raise PermissionError(msg)

    monkeypatch.setattr(os, "replace", busy)
    with pytest.raises(PermissionError, match="target busy"):
        artifact.save(path)
    assert path.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.slow  # Run a failing suite and read its saved artifacts.
def test_pytest_write_error_preserves_other_owners_and_their_host_decisions(
    tmp_path: pathlib.Path,
) -> None:
    """A failed destination or file reports the problem beside the test failure."""
    import os
    import subprocess
    import sys

    script = tmp_path / "test_owners.py"
    script.write_text(
        """
import libvt as vt
from libvt import events
from libvt.errors import ScreenMismatch
from libvt.testing import assert_screen

def test_pair(vt_factory, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    def grant(event):
        if isinstance(event, events.ClipboardRead):
            event.reply("approved")

    first = vt_factory(rows=1, cols=12)
    second = vt_factory(rows=1, cols=12, on_event=grant,
                        config=vt.Config(policy=vt.Policy(clipboard_read="ask")))
    first.feed(b"left")
    second.feed(b"right\\x1b]52;c;?\\x07\\x1b[6n")
    errors = []
    for owner in (first, second):
        try:
            assert_screen(owner, ["wrong"])
        except ScreenMismatch as exc:
            errors.append(exc)
    raise ExceptionGroup("screens", errors)
""",
        encoding="utf-8",
    )
    destination = tmp_path / "journals"

    def run_case(directory: pathlib.Path) -> bytes:
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-m",
                "pytest",
                "-q",
                "-p",
                "libvt.contrib.pytest",
                f"--vt-replay-dir={directory.name}",
                str(script),
            ],
            cwd=tmp_path,
            env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
            capture_output=True,
            timeout=45,
            check=False,
        )
        assert result.returncode == 1 and b"1 failed" in result.stdout, result.stdout
        return result.stdout

    assert b"Could not write replay:" not in run_case(destination)
    files = {
        Recording.load(path).replay().frame.text: path for path in destination.iterdir()
    }
    assert set(files) == {"left", "right"}
    for path in files.values():
        path.unlink()
    files["left"].mkdir()
    report = run_case(destination)
    assert b"Could not write replay:" in report and files["left"].is_dir()
    assert files["right"].is_file(), "a separate owner's recording was lost"
    recovered = Recording.load(files["right"]).replay(chunk_size=1)
    assert recovered.frame.text == "right"
    assert recovered.take_replies() == b"\x1b]52;c;YXBwcm92ZWQ=\x1b\\\x1b[1;6R"

    occupied = tmp_path / "regular-file"
    occupied.write_text("keep", encoding="utf-8")
    assert b"Could not write replay:" in run_case(occupied)
    assert occupied.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("kind", ["checkpoint", "recording"])
def test_checkpoint_and_recording_load_accept_short_reads_from_borrowed_streams(
    tmp_path: pathlib.Path, kind: str
) -> None:
    """A borrowed stream can return a short chunk before its final byte."""
    import io

    from libvt.recording import Checkpoint

    class Chunked(io.BytesIO):
        def __init__(self, source: bytes, width: int) -> None:
            super().__init__(source)
            self.cap = width

        def read(self, size: int | None = -1, /) -> bytes:
            assert size is not None and size >= 0
            return super().read(min(size, self.cap))

    term = vt.Terminal(rows=1, cols=8)
    with term.record() as recording:
        term.feed(b"saved")
    path = tmp_path / kind
    if kind == "checkpoint":
        term.checkpoint().save(path)
    else:
        recording.save(path)
    wire = path.read_bytes()
    payload_size = len(wire.partition(b"\n")[2])
    with Chunked(wire, 7) as reader:
        if kind == "checkpoint":
            restored = vt.Terminal.resume(Checkpoint.load(reader))
        else:
            restored = Recording.load(reader).replay()
        assert not reader.closed and reader.tell() == len(wire)
        assert restored.frame.text == "saved"
    load = Checkpoint.load if kind == "checkpoint" else Recording.load
    for data in (wire[:-1], wire + b"x"):
        with Chunked(data, payload_size) as reader:
            with pytest.raises(CheckpointError, match="truncated or oversized"):
                load(reader)
            assert not reader.closed


def _rex(identifier: str, state: str = "working") -> bytes:
    return f"\x1b]7501;state={state}:id={identifier}\x07".encode()


@pytest.mark.parametrize("overflow", ["held-publication", "held-working", "reply"])
def test_recipient_rejects_saved_statuses_and_reply_octets(
    tmp_path: pathlib.Path, overflow: str
) -> None:
    """Reject an over-budget seed without changing its owner's data or callback."""
    term = vt.Terminal(rows=2, cols=6)
    term.feed(_rex("one"))
    raw = "é界".encode()
    term.enqueue_reply(raw)
    if overflow == "held-publication":
        term.feed(_rex("two") + b"\x1b[?2026h" + _rex("two", "clear"))
    elif overflow == "held-working":
        term.feed(b"\x1b[?2026h" + _rex("two"))
    old = term.frame
    cp = term.checkpoint()
    state, archive = tmp_path / "saved.vtc", tmp_path / "saved.vtr"
    with term.record() as journal:
        journal.mark("start", frame=old)
    cp.save(state)
    journal.save(archive)
    strict = vt.Limits(
        max_status_records=1, max_reply_bytes=len(raw) - int(overflow == "reply")
    )
    label = "reply bytes" if overflow == "reply" else "status records"
    callbacks: list[events.Event] = []
    with pytest.raises(CheckpointError, match=label):
        vt.Terminal.resume(cp, limits=strict, on_event=callbacks.append)
    with pytest.raises(CheckpointError, match=label):
        type(cp).load(state, limits=strict)
    with pytest.raises(CheckpointError, match=label):
        Recording.load(archive, limits=strict)
    exact = vt.Limits(max_status_records=2, max_reply_bytes=len(raw))
    for copy in (
        cp.restore(limits=exact),
        type(cp).load(state, limits=exact).restore(),
        Recording.load(archive, limits=exact).replay(to="start"),
    ):
        assert copy.frame.statuses == old.statuses
        assert copy.working_frame().statuses == term.working_frame().statuses
        assert copy.take_replies() == raw
    assert term.frame is old and callbacks == [] and term.take_replies() == raw


def test_restored_live_input_obeys_both_producer_and_recipient_limits(
    tmp_path: pathlib.Path,
) -> None:
    """At the exact bound, future bytes use the tighter live resource policy."""
    strict = vt.Limits(max_status_records=1, max_reply_bytes=6)
    for producer, recipient in ((vt.Limits(), strict), (strict, vt.Limits())):
        term = vt.Terminal(rows=1, cols=6, config=vt.Config(limits=producer))
        term.feed(
            _rex("one") + b"\x1b[6n\x1b[?2026h" + _rex("one", "clear") + _rex("two")
        )
        cp = term.checkpoint()
        with term.record() as journal:
            pass
        state, archive = tmp_path / "live.vtc", tmp_path / "live.vtr"
        cp.save(state)
        journal.save(archive)
        for restored in (
            vt.Terminal.resume(cp, limits=recipient),
            type(cp).load(state, limits=recipient).restore(),
            Recording.load(archive, limits=recipient).replay(),
        ):
            assert tuple(restored.frame.statuses) == ("one",)
            assert tuple(restored.working_frame().statuses) == ("two",)
            assert restored.take_replies() == b"\x1b[1;1R"
            restored.feed(b"\x1b[?2026l" + _rex("three") + b"\x1b[6n" * 2)
            assert tuple(restored.frame.statuses) == ("three",)
            assert restored.take_replies() == b"\x1b[1;1R"
            saved_again = restored.checkpoint().restore()
            saved_again.feed(_rex("four") + b"\x1b[6n" * 2)
            assert tuple(saved_again.frame.statuses) == ("four",)
            assert saved_again.take_replies() == b"\x1b[1;1R"


@pytest.mark.parametrize("part", [None, 1, 8])
@pytest.mark.parametrize("resource", ["status records", "reply bytes", "host reply"])
def test_replay_refuses_a_later_interval_that_needs_more_than_the_recipient_budget(
    tmp_path: pathlib.Path, resource: str, part: int | None
) -> None:
    """An earlier valid mark survives a later refused or immediately cleared record."""
    strict = vt.Limits(max_status_records=1, max_reply_bytes=6)
    term = vt.Terminal(rows=1, cols=6)
    first = _rex("a") + b"\x1b[6n"
    with term.record() as journal:
        term.feed(first)
        journal.mark("first", frame=term.frame)
        if resource == "status records":
            term.feed(_rex("b") + _rex("b", "clear"))
        elif resource == "reply bytes":
            term.feed(b"\x1b[6n")
            term.take_replies()
        else:
            term.enqueue_reply(b"\0")
            term.take_replies()
    archive = tmp_path / "actions.vtr"
    journal.save(archive)
    loaded = Recording.load(archive, limits=strict)
    message = "status records" if resource == "status records" else "reply bytes"
    with pytest.raises(CheckpointError, match=message):
        loaded.replay(chunk_size=part)
    earlier = loaded.replay(to="first", chunk_size=part)
    assert tuple(earlier.frame.statuses) == ("a",)
    assert earlier.take_replies() == b"\x1b[1;1R"
    assert loaded.marks == ("first",)
    assert journal.replay().frame.statuses == term.frame.statuses


def test_replay_preserves_a_producers_own_drops_and_reuses_the_drained_budget(
    tmp_path: pathlib.Path,
) -> None:
    """Reject only a recipient-induced change to the recorded state."""
    term = vt.Terminal(
        rows=1, cols=4, config=vt.Config(limits=vt.Limits(max_reply_bytes=6))
    )
    with term.record() as journal:
        term.enqueue_reply(b"1234567")
        term.enqueue_reply(b"1234")
        assert term.take_replies() == b"1234"
        term.enqueue_reply(b"ABCD")
    path = tmp_path / "sender.vtr"
    journal.save(path)
    replay = Recording.load(path, limits=vt.Limits(max_reply_bytes=4)).replay()
    assert replay.take_replies() == b"ABCD"


def test_replaying_a_held_update_publishes_the_rest_of_the_read() -> None:
    """A journal with no host handler still owns the last publication."""
    term = vt.Terminal(
        rows=3, cols=8, config=vt.Config(policy=vt.Policy(clipboard_read="ask"))
    )
    term.feed(b"\x1b[?2026h")
    with term.record() as journal:
        term.feed(b"\x1b[?2026l\x1b[Hready")
    assert term.frame.lines == ("ready", "", "")
    for replay in (journal.replay(), journal.replay(chunk_size=1)):
        assert replay.frame.lines == term.frame.lines
        assert replay.checkpoint().restore().frame.lines == term.frame.lines


def test_a_recording_preserves_the_absence_of_a_clipboard_handler(
    tmp_path: pathlib.Path,
) -> None:
    """A replay never invents a pending decision the host did not receive."""
    term = vt.Terminal(config=vt.Config(policy=vt.Policy(clipboard_read="ask")))
    with term.record() as recording:
        term.feed(b"\x1b]52;c;?\x07ok")
    trace = tmp_path / "silent.vtr"
    recording.save(trace)
    for replay in (recording.replay(), Recording.load(trace).replay(chunk_size=1)):
        assert replay.take_replies() == b""
        assert (
            replay.checkpoint().restore().frame.lines
            == term.checkpoint().restore().frame.lines
        )


@pytest.mark.parametrize("note", [None, "Screen text differs"])
def test_earlier_sparse_assertion_presentation_can_be_replayed(
    note: str | None,
) -> None:
    """Keep the recorded assertion from the earlier version-one writer usable."""
    from libvt._failure_replay import AssertionView

    digest = bytes.fromhex(
        "df0b096985a132500445ef5a6b08ee70ad070732f59eceb510e25f9dc43b1517"
    )
    raw = ("published", False, 0, 0, 1, 6, digest)
    saved = AssertionView.read(raw if note is None else (*raw, note))
    term = vt.Terminal(rows=1, cols=6)
    term.feed(b"A\x1b[31m\x1b[4GB\x1b[0m")
    assert saved.output(term) == ("A  B", 0)

    term = vt.Terminal(rows=1, cols=6)
    term.feed(b"A  \x1b[31mB\x1b[0m")
    assert saved.output(term)[1] == 1

    term = vt.Terminal(rows=1, cols=6)
    term.feed(b"A\x1b[32m\x1b[4GB\x1b[0m")
    assert saved.output(term)[1] == 1
