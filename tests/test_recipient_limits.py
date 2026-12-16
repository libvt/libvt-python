"""A saved state and its next input obey the same recipient capacities."""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path

import pytest

import libvt as vt
from libvt.errors import CheckpointError
from libvt.recording import Checkpoint, Recording


def _kitty(fields: str, data: bytes = b"") -> bytes:
    return b"\x1b_G" + fields.encode() + b";" + data + b"\x1b\\"


def _image(ident: int, *, more: bool = False) -> bytes:
    return _kitty(f"a=t,i={ident},f=24,s={1 + more},v=1,m={int(more)}", b"YWJj")


def _placement(ident: int, pid: int) -> bytes:
    return _kitty(f"a=p,i={ident},p={pid},C=1")


_ALT = b"\x1b[?1049h"
_HOLD = b"\x1b[?2026h"
_DELETE = _kitty("a=d,d=i,i=1,p=2")
_IMAGES = _image(1) + _image(2)
_PLACEMENTS = _image(1) + _placement(1, 1) + _placement(1, 2)


@pytest.mark.parametrize(
    ("wire", "field"),
    [
        (_IMAGES, "max_images"),
        (_image(1, more=True) + _image(2, more=True), "max_images"),
        (_PLACEMENTS + _HOLD + _DELETE, "max_placements"),
        (_image(1) + _placement(1, 1) + _HOLD + _placement(1, 2), "max_placements"),
        (_PLACEMENTS + _ALT, "max_placements"),
    ],
)
def test_receipt_checks_retained_graphics_owners(
    tmp_path: Path, wire: bytes, field: str
) -> None:
    """An uploaded image, partial upload, hidden buffer or held frame costs capacity."""
    term = vt.Terminal(rows=2, cols=4)
    term.feed(wire)
    published = term.frame
    working = term.working_frame().graphics
    cp = term.checkpoint()
    state, trace = tmp_path / "saved.vtc", tmp_path / "saved.vtr"
    cp.save(state)
    with term.record() as journal:
        pass
    journal.save(trace)
    too_small = dataclasses.replace(vt.Limits(), **{field: 1})
    with pytest.raises(CheckpointError):
        vt.Terminal.resume(cp, limits=too_small)
    with pytest.raises(CheckpointError):
        Checkpoint.load(state, limits=too_small)
    with pytest.raises(CheckpointError):
        Recording.load(trace, limits=too_small)
    exact = dataclasses.replace(too_small, **{field: 2})
    for copy in (
        cp.restore(limits=exact),
        Checkpoint.load(state, limits=exact).restore(),
        Recording.load(trace, limits=exact).replay(),
    ):
        assert copy.frame.graphics == published.graphics
        assert copy.working_frame().graphics == working
    assert term.frame is published


def test_graphics_capacities_keep_their_native_owners_after_restore() -> None:
    """A slot in each separate owner fits and a replacement can reuse its slot."""
    term = vt.Terminal(rows=2, cols=4)
    term.feed(
        _image(1) + _image(2, more=True) + _placement(1, 1) + _ALT + _placement(1, 2)
    )
    term.take_replies()
    restored = term.checkpoint().restore(
        limits=vt.Limits(max_images=1, max_placements=1)
    )
    restored.feed(_kitty("i=2,m=0", b"ZGVm"))
    assert b"ENOSPC" in restored.take_replies()
    restored.feed(_placement(1, 2))
    assert b"OK" in restored.take_replies()
    restored.feed(_placement(1, 3))
    assert b"ENOSPC" in restored.take_replies()
    restored.feed(b"\x1b[?1049l")
    assert [p.placement_id for p in restored.frame.graphics] == [1]
    restored.feed(_image(1))
    assert b"OK" in restored.take_replies()


@pytest.mark.parametrize("part", [None, 1])
@pytest.mark.parametrize(
    ("field", "first", "second"),
    [
        ("max_images", _image(1), _image(2)),
        ("max_placements", _image(1) + _placement(1, 1), _placement(1, 2)),
        ("max_images", _image(1, more=True), _image(2, more=True)),
    ],
)
def test_graphics_replay_preserves_admission_before_later_deletion(
    tmp_path: Path, field: str, first: bytes, second: bytes, part: int | None
) -> None:
    """Refuse an interval whose accepted resource was dropped before its final frame."""
    source = vt.Terminal(rows=2, cols=4)
    with source.record() as saved:
        source.feed(first + b"A")
        saved.mark("fits", frame=source.frame)
        source.feed(second + _kitty("a=d,d=A") + b"B")
    path = tmp_path / "interval.vtr"
    saved.save(path)
    journal = Recording.load(
        path, limits=dataclasses.replace(vt.Limits(), **{field: 1})
    )
    assert journal.replay(to="fits", chunk_size=part).frame.text == "A"
    with pytest.raises(CheckpointError):
        journal.replay(chunk_size=part)
    assert saved.replay().frame.text == source.frame.text == "AB"


@pytest.mark.parametrize(
    ("field", "wire", "amount"),
    [
        ("max_grapheme_codepoints", "e\u0301\u0302".encode(), 3),
        ("max_grapheme_codepoints", "e\u0301\u0302".encode() + _HOLD + b"\r\x1b[K", 3),
        ("max_keyboard_depth", b"\x1b[>1u\x1b[>2u" + _ALT, 2),
        ("max_params", b"\x1b[1:2;3", 3),
        ("max_params", b"\x1bP1:2;3qX", 3),
        ("max_osc_bytes", b"\x1b]0;abc", 5),
        ("max_dcs_bytes", b"\x1bPqabc", 3),
        ("max_apc_bytes", b"\x1b_Gabc", 4),
        ("max_image_dimension", _kitty("a=t,f=24,i=1,s=2,v=1", b"YWJjZGVm"), 2),
        ("max_image_dimension", b"\x1bPq~\x1b\\" + _HOLD + b"\x1b[2J", 6),
        ("max_transfer_bytes", _image(1, more=True), 3),
        ("max_active_transfer_bytes", _image(1, more=True) + _image(2, more=True), 6),
        ("max_shell_marks", _ALT + b"\x1b]133;C\aX\x1b]133;D\a" * 2, 2),
    ],
)
def test_recipient_validates_retained_units_at_ingress(
    tmp_path: Path, field: str, wire: bytes, amount: int
) -> None:
    """Both sides of the limit use the live parser, graphics, grid or shell unit."""
    source = vt.Terminal(
        rows=2, cols=4, config=vt.Config(limits=vt.Limits(max_continuation_bytes=100))
    )
    source.feed(wire)
    exact = dataclasses.replace(
        vt.Limits(max_continuation_bytes=100), **{field: amount}
    )
    narrow = dataclasses.replace(exact, **{field: amount - 1})
    seed = source.checkpoint()
    state, trace = tmp_path / "state", tmp_path / "journal"
    seed.save(state)
    with source.record() as recorded:
        pass
    recorded.save(trace)
    for accepted, limit in ((True, exact), (False, narrow)):
        if accepted:
            assert seed.restore(limits=limit).frame == source.frame
            assert Checkpoint.load(state, limits=limit).restore().frame == source.frame
            assert Recording.load(trace, limits=limit).replay().frame == source.frame
        else:
            with pytest.raises(CheckpointError):
                seed.restore(limits=limit)
            with pytest.raises(CheckpointError):
                Checkpoint.load(state, limits=limit)
            with pytest.raises(CheckpointError):
                Recording.load(trace, limits=limit)


def test_held_pre_resize_frame_still_costs_its_original_cells() -> None:
    """A smaller working grid leaves the previous publication intact during a hold."""
    term = vt.Terminal(rows=3, cols=3)
    term.feed(b"old" + _HOLD)
    term.resize(rows=1, cols=2)
    assert term.frame.size == (3, 3) and term.working_frame().size == (1, 2)
    cp = term.checkpoint()
    assert cp.restore(limits=vt.Limits(max_cells=9)).frame.text == "old"
    with pytest.raises(CheckpointError):
        cp.restore(limits=vt.Limits(max_cells=8))


def test_zero_cluster_limit_keeps_one_scalar_and_zero_key_depth_keeps_base() -> None:
    """Zero disables joining or pushing without suppressing base state."""
    t = vt.Terminal(rows=2, cols=4)
    t.feed(b"z\x1b[=3u")
    z = t.checkpoint().restore(
        limits=vt.Limits(max_grapheme_codepoints=0, max_keyboard_depth=0)
    )
    z.feed("\u0301".encode() + b"\x1b[>4u\x1b[?u")
    assert z.frame[0, 0].text == "z" and z.take_replies() == b"\x1b[?3u"


@pytest.mark.parametrize(
    ("field", "value", "wire"),
    [
        ("max_params", 1, b"\x1b[1;3H"),
        ("max_osc_bytes", 4, b"\x1b]0;abc\a"),
        ("max_dcs_bytes", 2, b"\x1bPq???\x1b\\"),
        ("max_apc_bytes", 2, _image(1)),
        ("max_grapheme_codepoints", 1, "e\u0301".encode()),
        ("max_repeat", 1, b"x\x1b[2b"),
        ("max_keyboard_depth", 0, b"\x1b[>1u\x1b[<u"),
        ("max_shell_marks", 0, b"\x1b]133;A\a"),
        ("max_pending_requests", 0, b"\x1b]52;q;?\a"),
        ("max_pending_notifications", 1, b"\x1b]99;i=a:d=0;X\a\x1b]99;i=b:d=0;Y\a"),
        ("max_notification_bytes", 2, b"\x1b]99;i=a:d=0;xyz\a"),
        ("max_transfer_bytes", 2, _image(1)),
        ("max_active_transfer_bytes", 5, _image(1, more=True) + _image(2, more=True)),
        ("max_image_dimension", 1, _kitty("a=t,f=24,i=1,s=2,v=1", b"YWJjZGVm")),
        ("max_scrollback_bytes", 0, b"1\r\n2\r\n3"),
    ],
)
def test_exact_interval_checks_before_a_later_reset(
    tmp_path: Path, field: str, value: int, wire: bytes
) -> None:
    """A later reset cannot conceal a recipient-induced admission or truncation."""
    seen = []
    source = vt.Terminal(
        rows=2,
        cols=4,
        config=vt.Config(
            policy=vt.Policy(clipboard_read="ask", allow_notifications=True)
        ),
        on_event=seen.append,
    )
    with source.record() as journal:
        source.feed(b"A")
        journal.mark("safe", frame=source.frame)
        source.feed(wire + b"\x1bc")
        source.feed(b"Z")
    trace = tmp_path / "recording"
    journal.save(trace)
    limited = Recording.load(
        trace, limits=dataclasses.replace(vt.Limits(), **{field: value})
    )
    for part in (None, 1):
        assert limited.replay(to="safe", chunk_size=part).frame.text.startswith("A")
        with pytest.raises(CheckpointError):
            limited.replay(chunk_size=part)
    assert journal.replay().frame.text.startswith("Z") and source.frame.text.startswith(
        "Z"
    )


def test_suspended_compressed_objects_reserve_expanded_bytes_and_release_them(
    tmp_path: Path,
) -> None:
    """Charge each decoded prefix, including other unfinished images, until deletion."""
    import base64
    import zlib

    body = base64.b64encode(zlib.compress(b"a" * 30))
    one = _kitty("a=t,o=z,f=24,s=10,v=1,i=1,m=1", body)
    two = _kitty("a=t,o=z,f=24,s=10,v=1,i=2,m=1", body)
    source = vt.Terminal(rows=2, cols=4)
    source.feed(one + two)
    cp = source.checkpoint()
    trace = tmp_path / "compressed"
    with source.record() as journal:
        pass
    journal.save(trace)
    for too_small in (
        vt.Limits(max_transfer_bytes=29),
        vt.Limits(max_active_transfer_bytes=59),
    ):
        with pytest.raises(CheckpointError):
            cp.restore(limits=too_small)
        with pytest.raises(CheckpointError):
            Recording.load(trace, limits=too_small)
    restored = cp.restore(
        limits=vt.Limits(max_transfer_bytes=30, max_active_transfer_bytes=60)
    )
    restored.feed(_kitty("a=t,o=z,f=24,s=10,v=1,i=3,m=1", body))
    assert b"ENOSPC" in restored.take_replies()
    restored.feed(_kitty("a=d,d=I,i=1") + _kitty("i=2,m=0"))
    assert b"OK" in restored.take_replies()
    restored.feed(one + two + _kitty("a=d,d=A") + two + _kitty("i=2,m=0"))
    assert restored.take_replies().count(b"OK") == 1


@pytest.mark.parametrize("accepted_by_sender", [False, True])
def test_replay_distinguishes_decoded_sender_and_recipient_refusals(
    tmp_path: Path, accepted_by_sender: bool
) -> None:
    """A sender's own refusal remains replayable under a tighter receiving budget."""
    import base64
    import zlib

    limit = 30 if accepted_by_sender else 29
    t = vt.Terminal(
        rows=2, cols=4, config=vt.Config(limits=vt.Limits(max_transfer_bytes=limit))
    )
    with t.record() as journal:
        t.feed(
            _kitty(
                "a=t,o=z,f=24,s=10,v=1,i=1", base64.b64encode(zlib.compress(b"a" * 30))
            )
        )
    trace = tmp_path / "deflate"
    journal.save(trace)
    limited = Recording.load(trace, limits=vt.Limits(max_transfer_bytes=20))
    if accepted_by_sender:
        with pytest.raises(CheckpointError):
            limited.replay()
        assert b"OK" in t.take_replies()
    else:
        raw = t.take_replies()
        assert b"ENOSPC" in raw and limited.replay().take_replies() == raw


def test_single_notification_replay_counts_the_presented_text(tmp_path: Path) -> None:
    """Escaped controls and incomplete UTF-8 have the sender's rendered byte cost."""
    t = vt.Terminal(
        rows=2, cols=4, config=vt.Config(policy=vt.Policy(allow_notifications=True))
    )
    with t.record() as journal:
        t.feed(b"\x1b]9;x\xc3\aA")
        journal.mark("fits", frame=t.frame)
        t.feed(b"\x1b]777;notify;x;\x01\aB")
    trace = tmp_path / "notices"
    journal.save(trace)
    narrow = Recording.load(trace, limits=vt.Limits(max_notification_bytes=1))
    assert narrow.replay(to="fits").frame.text == "A"
    with pytest.raises(CheckpointError):
        narrow.replay()


def test_checkpoint_load_limit_remains_in_effect_at_a_later_resume(
    tmp_path: Path,
) -> None:
    """A further restore may narrow the stored reader's limits after a valid load."""
    t = vt.Terminal(rows=2, cols=4)
    file = tmp_path / "state"
    t.checkpoint().save(file)
    loaded = Checkpoint.load(file, limits=vt.Limits(max_placements=0))
    restored = loaded.restore(limits=vt.Limits())
    restored.feed(_image(1) + _placement(1, 1))
    assert b"ENOSPC" in restored.take_replies() and restored.frame.graphics == ()


def test_a_saved_inactive_history_is_still_charged_during_a_hold() -> None:
    """The held alternate frame retains the primary viewport and its archive."""
    t = vt.Terminal(rows=2, cols=3)
    t.feed(b"A\r\nB\r\nC" + _ALT)
    retained = t.frame
    t.feed(_HOLD + b"\x1b[?1049l\x1b[3J")
    assert retained is t.frame and retained.buffer_kind == "alternate"
    assert (
        t.working_frame().buffer_kind == "primary" and t.working_frame().history == ()
    )
    with pytest.raises(CheckpointError):
        t.checkpoint().restore(limits=vt.Limits(max_scrollback_bytes=0))
    assert t.checkpoint().restore().frame == retained


def test_saved_file_counts_body_bytes_and_continuation_is_a_save_limit(
    tmp_path: Path,
) -> None:
    """The envelope and the decoder prefix have independent byte ceilings."""
    source = vt.Terminal(
        rows=2, cols=4, config=vt.Config(limits=vt.Limits(max_continuation_bytes=5))
    )
    cp = source.checkpoint()
    file = tmp_path / "state"
    cp.save(file)
    count = len(file.read_bytes().partition(b"\n")[2])
    loaded = Checkpoint.load(file, limits=vt.Limits(max_checkpoint_bytes=count))
    with pytest.raises(CheckpointError):
        Checkpoint.load(file, limits=vt.Limits(max_checkpoint_bytes=count - 1))
    received = loaded.restore()
    received.feed(b"\x1b[0000")
    with pytest.raises(CheckpointError, match=r"Limits\.max_continuation_bytes"):
        received.checkpoint()
    received.feed(b"6n")
    assert received.take_replies() == b"\x1b[1;1R"
    with source.record() as journal:
        source.feed(b"\x1b[")
    trace = tmp_path / "record"
    journal.save(trace)
    pending = Recording.load(trace, limits=vt.Limits(max_continuation_bytes=0)).replay()
    assert not pending.at_ground_state
    pending.feed(b"6n")
    assert pending.take_replies() == b"\x1b[1;1R"


def test_default_limits_checkpoint_split_utf8_and_partial_controls() -> None:
    """Default Limits allow typical partial sequences while small caps explain why."""
    assert vt.Limits().max_continuation_bytes == 4096

    for prefix, suffix, expected in (
        (b"\xe6\xbc", b"\xa2", "漢"),
        (b"\x1b[3", b"1mX", "X"),
        (b"\x1b]0;tit", b"le\x07OK", "OK"),
    ):
        term = vt.Terminal(rows=1, cols=6)
        term.feed(prefix)
        resumed = term.checkpoint().restore()
        resumed.feed(suffix)
        assert resumed.frame.text == expected

    tiny = vt.Terminal(
        rows=1, cols=6, config=vt.Config(limits=vt.Limits(max_continuation_bytes=0))
    )
    tiny.feed(b"\x1b[")
    with pytest.raises(
        CheckpointError,
        match=r"continuation \(2 bytes\) exceeds Limits\.max_continuation_bytes \(0\)",
    ):
        tiny.checkpoint()


def test_host_decisions_and_event_queues_belong_to_their_live_sources() -> None:
    """Live clipboard decisions block a seed and prior callback events are excluded."""
    from libvt.events import Bell, ClipboardRead, Event

    seen: list[Event] = []
    source = vt.Terminal(
        rows=2,
        cols=4,
        config=vt.Config(policy=vt.Policy(clipboard_read="ask")),
        on_event=seen.append,
    )
    source.feed(b"\a\x1b]52;q;?\a")
    assert isinstance(seen[0], Bell) and isinstance(seen[1], ClipboardRead)
    with pytest.raises(CheckpointError):
        source.checkpoint()
    seen[1].decline()
    seen.clear()
    restored = source.checkpoint().restore(
        limits=vt.Limits(max_pending_requests=0, max_events=0, max_event_bytes=0),
        on_event=seen.append,
    )
    assert not seen
    restored.feed(b"\a\a\x1b]52;q;?\a")
    assert len([event for event in seen if isinstance(event, Bell)]) == 2
    assert not any(isinstance(event, ClipboardRead) for event in seen)


@pytest.mark.skipif(os.name != "posix", reason="POSIX PTY event queue")
@pytest.mark.parametrize(
    ("count", "budget", "kept"),
    [(0, 128, 0), (2, 63, 0), (2, 64, 1), (1, 128, 1), (2, 128, 2)],
)
def test_existing_posix_adapter_applies_its_own_event_limits(
    count: int, budget: int, kept: int
) -> None:
    """The host event log counts its entries and bytes independently of checkpoints."""
    import asyncio
    import sys

    from libvt.aio import open_pty
    from libvt.events import Bell

    async def run() -> None:
        async with open_pty(
            [sys.executable, "-c", r"import os; os.write(1,b'\x07\x07DONE')"],
            rows=2,
            cols=5,
            tty_mode="raw",
            record_events=True,
            limits=vt.Limits(max_events=count, max_event_bytes=budget),
        ) as child:
            frame = await child.wait_for(lambda _: child.eof, timeout=15)
            assert frame.text == "DONE"
            assert child.terminal.drain_events() == (Bell(),) * kept

    asyncio.run(run())
