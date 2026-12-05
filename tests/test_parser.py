"""Tests for ``libvt.parser`` VT500 state transitions, SGR, and wire encodings."""

from __future__ import annotations

import array
import base64
import typing as t

import pytest

import libvt
from libvt.config import Limits, Policy
from libvt.events import UnhandledSequence
from libvt.parser import (
    Action,
    ApcDispatch,
    CsiDispatch,
    CsiParams,
    DcsDispatch,
    EscDispatch,
    OscDispatch,
    Parser,
    ParserState,
    Print,
    _byte_view,
)
from libvt.style import AnsiColor, IndexedColor, RgbColor, UnderlineStyle
from libvt.terminal import StopOn


def _coalesce_prints(actions: list[Action]) -> list[Action]:
    """Merge adjacent ``Print`` actions so chunk cuts compare equal."""
    merged: list[Action] = []
    for act in actions:
        if isinstance(act, Print) and merged and isinstance(merged[-1], Print):
            merged[-1] = Print(merged[-1].text + act.text)
        else:
            merged.append(act)
    return merged


@pytest.mark.parametrize("step", [1, 3, 13], ids=["step-1", "step-3", "step-13"])
def test_chunk_cut_invariance(step: int) -> None:
    """Arbitrary byte-chunk cuts yield identical actions and terminal state."""
    payload = (
        b"\x1b[?2026h\x1b[1;4:3;38:2::40:180:160;58:5:196m"
        + "Hello 日本 🧑‍🌾 🇯🇵!".encode()
        + b"\x1b]8;id=1;https://example.com\x1b\\link\x1b]8;;\x07"
        + b"\x1b]7501;state=working:progress=42\x1b\\"
        + b"\x1bP1;2+q544e\x1b\\\x1b_Gi=1;AAAA\x1b\\\x1b[?2026l"
    )
    ref_actions = _coalesce_prints(Parser().feed(payload))
    ref_term = libvt.Terminal(rows=6, cols=40)
    ref_term.feed(payload)

    parser = Parser()
    term = libvt.Terminal(rows=6, cols=40)
    chunked_actions: list[Action] = []
    for idx in range(0, len(payload), step):
        chunk = payload[idx : idx + step]
        chunked_actions.extend(parser.feed(chunk))
        term.feed(chunk)
    assert _coalesce_prints(chunked_actions) == ref_actions
    assert term.text == ref_term.text
    assert term.cursor == ref_term.cursor


def test_sgr_colon_subparameters_and_palette_variants() -> None:
    """Colon SGR subparameters, 24-bit RGB, and indexed vs ANSI colors stay distinct."""
    term = libvt.Terminal(rows=4, cols=20)
    term.feed(
        b"\x1b[1;2;4:3;38:2::40:180:160;48;5;1;58:5:196mA\x1b[22;31;24;59mB\x1b[0mC",
    )
    cell_a = term[0, 0]
    assert (cell_a.style.bold, cell_a.style.dim) == (True, True)
    assert cell_a.style.underline == UnderlineStyle.CURLY
    assert cell_a.style.fg == RgbColor(40, 180, 160)
    assert cell_a.style.bg == IndexedColor(1)
    assert cell_a.style.bg != AnsiColor.RED
    assert cell_a.style.underline_color == IndexedColor(196)

    cell_b = term[0, 1]
    assert (cell_b.style.bold, cell_b.style.dim) == (False, False)
    assert cell_b.style.fg == AnsiColor.RED
    assert cell_b.style.underline == UnderlineStyle.NONE
    assert cell_b.style.underline_color is None
    assert term[0, 2].style == libvt.Style()


def test_utf8_c1_isolation_latin1_wire_mode_and_incomplete_utf8() -> None:
    """UTF-8 isolates ``0x80..0x9F``; ``latin-1`` parses ``C1``; C0 flushes UTF-8."""
    title = "Build “日本” Ü 😜"
    assert 0x9C in title.encode("utf-8")

    term = libvt.Terminal(rows=4, cols=30)
    term.feed(f"\x1b]2;{title}\x07ok".encode())
    assert (term.title, term.text) == (title, "ok")

    smuggled = Parser(encoding="utf-8").feed(b"\xc2\x9b31mSAFE")
    assert _coalesce_prints(smuggled) == [Print("31mSAFE")]
    assert libvt.strip(b"\xc2\x9b31mSAFE") == "31mSAFE"

    actions = Parser().feed(
        b"\x1bPq" + title.encode("utf-8") + b"\x1b\\"
        b"\x1b_" + title.encode("utf-8") + b"\x1b\\",
    )
    assert len(actions) == 2
    assert isinstance(actions[0], DcsDispatch)
    assert isinstance(actions[1], ApcDispatch)

    lat_actions = Parser(encoding="latin-1").feed(
        b"\x1b[12\x9b3;4H\x9d2;caf\xe9\x9c\x8d\xe9",
    )
    assert lat_actions == [
        CsiDispatch(0, CsiParams((3, 4), 0, 0), b"", ord("H")),
        OscDispatch(2, b"caf\xe9", b"\x9c"),
        EscDispatch(b"", ord("M")),
        Print("é"),
    ]

    lat_term = libvt.Terminal(rows=2, cols=10, encoding="latin-1")
    step = lat_term.feed_until(
        b"\x9d2;unterminated\x9b?2026hHI\x9b?2026ltrailing",
        stop=StopOn.SYNC_END,
    )
    assert (step.stopped_on, lat_term[0].text) == (StopOn.SYNC_END, "HI")

    with pytest.raises(ValueError, match="unsupported parser encoding"):
        Parser(encoding=t.cast("t.Any", "ebcdic"))

    # Incomplete UTF-8 flushes U+FFFD before an intervening C0 LF executes.
    c0_term = libvt.Terminal(rows=4, cols=10)
    c0_term.feed(b"\xe2\x82\nX")
    assert (c0_term[0].text, c0_term[1].text) == ("\ufffd", " X")


def test_string_esc_abort_dcs_del_bel_and_payload_limits() -> None:
    r"""``STRING_ESC`` aborts non-``\`` escapes, ``DCS`` ignores ``DEL``, limits cap."""
    p = Parser()
    p.feed(b"\x1b]2;pending\x1b")
    assert p.state == ParserState.STRING_ESC
    assert p.feed(b"c") == [EscDispatch(b"", ord("c"))]
    assert p.state == ParserState.GROUND

    # DCS ignores 0x7F (DEL) in header while keeping 0x07 (BEL) inside DCS tmux;.
    pt_term = libvt.Terminal(rows=2, cols=16, policy=Policy(allow_passthrough=True))
    pt_term.feed(b"\x1bPt\x7fmux;\x1b\x1b]2;ok-title\x07\x1b\\")
    assert pt_term.title == "ok-title"

    term = libvt.Terminal(
        rows=4,
        cols=20,
        limits=Limits(max_osc_bytes=16),
        record_events=True,
    )
    term.feed(b"\x1b]2;cut\x1b[32mok")
    assert (term.title, term.text) == ("", "ok")
    assert term[0, 0].style.fg == AnsiColor.GREEN

    opt_term = libvt.Terminal(rows=4, cols=20, policy=Policy(abort_dispatch_osc=True))
    opt_term.feed(b"\x1b]2;committed\x1b[31mR\x1b]2;cancelled\x18X")
    assert (opt_term.title, opt_term.text) == ("committed", "RX")

    term.reset()
    term.feed(b"\x1b]2;short\x1b\x1b\\after")
    assert (term.title, term.text) == ("", "after")

    strict_dcs = Parser(tmux_passthrough=False).feed(b"\x1bPtmux;\x1b\x1b\\hi")
    assert _coalesce_prints([a for a in strict_dcs if isinstance(a, Print)]) == [
        Print("hi"),
    ]
    assert not any(isinstance(a, DcsDispatch) for a in strict_dcs)

    term.reset()
    term.drain_events()
    term.feed(b"\x1b]2;" + (b"x" * 64) + b"\x07clean")
    assert (term.title, term.text) == ("", "clean")
    assert any(isinstance(ev, UnhandledSequence) for ev in term.drain_events())


def test_bounded_ascii_ints_and_utf8_event_byte_cost() -> None:
    """Bounded ASCII int parsers never raise on >4300 digits or malformed URIs."""
    vt = libvt.Terminal(
        rows=3,
        cols=12,
        limits=Limits(max_osc_bytes=16_384, max_event_bytes=512, max_events=4096),
        record_events=True,
    )
    vt.feed(b"\x1b]" + b"9" * 4_500 + b";x\x07")
    assert Parser().feed(b"\x1b]65536;x\x07") == [OscDispatch(-1, b"x", b"\x07")]
    vt.feed(
        "\x1b]9;4;²;²\x07\x1b]133;D;--5\x07\x1b]133;D;²\x07".encode()
        + b"\x1b]7501;state=working:progress=+50\x07"
        + b"\x1b]7501;state=working:progress=101\x07"
        + b"\x1b]7;file://[\x07\x1b]7;file://[bad]/tmp\x07"
        + "\x1b]7;file://\uff03/tmp\x07".encode()
        + b"\x1b]9;9;file://[\x07"
        + b"\x1b]10;#-f-f-f\x07\x1b]10;rgb:-fff/-fff/-fff\x07\x1b]10;?\x07"
        + b"\x1b]133;D;-42\x07"
    )
    assert [z.exit_code for z in vt.prompt_zones] == [None, None, -42]
    assert vt.program_status is None
    assert b"-" not in vt.drain_replies()

    raw_px = base64.b64encode(b"\xff" * (8 * 16 * 3))
    vt.feed(b"\x1b_Ga=t,f=24,s=8,v=16,i=4294967295;" + raw_px + b"\x1b\\")
    assert 4_294_967_295 in vt.images
    vt.drain_replies()
    vt.feed(
        b"\x1b_Ga=t,f=24,s=8,v=16,i=4294967296;"
        + raw_px
        + b"\x1b\\"
        + b"\x1b_Ga=p,i="
        + b"9" * 5_000
        + b"\x1b\\"
    )
    assert 4_294_967_296 not in vt.images
    vt.drain_replies()

    raw_2x2 = base64.b64encode(b"\xff" * 12)
    vt.feed(b"\x1b_Ga=t,f=24,s=2,v=2,i=5,q=2,m=1;" + raw_2x2[:8] + b"\x1b\\")
    vt.feed(b"\x1b_Gq=999999999999999,m=0;" + raw_2x2[8:] + b"\x1b\\")
    assert vt.drain_replies() == b""

    vt.feed(b"\x1b_Ga=t,f=24,s=2,v=2,i=6,m=1;" + raw_2x2[:8] + b"\x1b\\")
    vt.feed(b"\x1b_GI=7,m=0;" + raw_2x2[8:] + b"\x1b\\")
    assert 6 not in vt.images
    assert b"EINVAL:cannot specify both i and I" in vt.drain_replies()

    vt.feed(b"\x1b_Ga=T,f=24,s=2,v=2,i=8,m=1;" + raw_2x2[:8] + b"\x1b\\")
    vt.feed(b"\x1b_Gp=4294967296,m=0;" + raw_2x2[8:] + b"\x1b\\")
    assert vt.drain_replies() == b"\x1b_Gi=8;EINVAL:invalid uint32 p\x1b\\"

    vt.feed("\x1b_Gi=9,t=é;\x1b\\".encode())
    assert b"EINVAL:unsupported transmission medium" in vt.drain_replies()

    vt.drain_events()
    vt.feed(b"\x07\x07\x07")
    vt.feed(b"\x1b]2;" + (b"x" * 600) + b"\x07")
    assert len(vt.drain_events()) == 3

    for i in range(20):
        vt.feed_str(f"\x1b]2;{'🔥' * 30}-{i}\x07")
    evs = vt.drain_events()
    assert 1 <= len(evs) <= 3


def test_parse_sgr_ignores_colon_5_3_outside_tmux_capture() -> None:
    """Global ``parse_sgr`` and live ``Terminal`` ignore ``CSI 5:3 m``."""
    vt = libvt.Terminal(rows=2, cols=8)
    vt.feed(b"\x1b[5:3mA\x1b[53mB\x1b[55;5mC")
    assert (vt[0, 0].style.overline, vt[0, 0].style.blink) == (False, False)
    assert (vt[0, 1].style.overline, vt[0, 1].style.blink) == (True, False)
    assert (vt[0, 2].style.overline, vt[0, 2].style.blink) == (False, True)


def test_del_flushes_incomplete_utf8_and_colon_subparams_restricted() -> None:
    """``0x7F`` flushes pending UTF-8; non-``m`` and non-``4/38/48/58`` colons drop."""
    for byte_wise in (False, True):
        vt = libvt.Terminal(rows=3, cols=8)
        payload = b"\xe2\x7f\x82\xac"
        if byte_wise:
            for idx in range(len(payload)):
                vt.feed(payload[idx : idx + 1])
        else:
            vt.feed(payload)
        assert vt.lines[0] == "\ufffd\ufffd\ufffd"

    step_vt = libvt.Terminal(rows=2, cols=8)
    res1 = step_vt.feed_until(b"\xe2", stop=StopOn.GROUND)
    assert res1.stopped_on == StopOn.EOF
    res2 = step_vt.feed_until(b"\x7f", stop=StopOn.GROUND)
    assert res2.stopped_on == StopOn.GROUND
    assert step_vt.lines[0] == "\ufffd"

    csi_vt = libvt.Terminal(rows=4, cols=8)
    csi_vt.feed(b"\x1b[2;3HX\x1b[1:1H\x1b[2:2J\x1b[?25:0l\x1b[1:2;31:5;4:3;32mY")
    assert (csi_vt.cursor.row, csi_vt.cursor.col, csi_vt.cursor.visible) == (1, 4, True)
    assert csi_vt[1, 2].text == "X"
    cell_y = csi_vt[1, 3]
    assert cell_y.text == "Y"
    assert cell_y.style.bold is False
    assert cell_y.style.fg == AnsiColor.GREEN
    assert cell_y.style.underline == UnderlineStyle.CURLY

    # Omitted colon subparams (4:m, 38:5:m, 38:2:10:20:m) and >2 underline
    # subparams (4:3:9m) are ignored; >= max_csi_params colons still drop/truncate.
    omitted_vt = libvt.Terminal(rows=2, cols=8)
    omitted_vt.feed(
        b"\x1b[4:3;31m\x1b[4:m\x1b[38:5:mA\x1b[0m\x1b[4:3:9mB\x1b[38:2:10:20:mC"
    )
    assert omitted_vt[0, 0].style.underline == UnderlineStyle.CURLY
    assert omitted_vt[0, 0].style.fg == AnsiColor.RED
    assert omitted_vt[0, 1].style.underline == UnderlineStyle.NONE
    assert omitted_vt[0, 2].style.fg is None

    assert hasattr(Parser(), "_csi_overflow_idx")
    for slow_pad in (b"1;" * 31, b"00000001;" * 35):
        over_vt = libvt.Terminal(rows=4, cols=8)
        over_vt.feed(b"\x1b[3;4H\x1b[" + slow_pad + b"1:2H")
        assert (over_vt.cursor.row, over_vt.cursor.col) == (2, 3)
        over_vt.feed(b"\x1b[" + (b"0;" * 31) + b"1:2mZ")
        assert over_vt[2, 3].style.bold is False


@pytest.mark.parametrize(
    ("method", "wire"),
    [
        ("on_osc", b"\x1b]2;title\x07"),
        ("on_osc", b"\x1b]2;title\x1b\\"),
        ("on_osc", b"\x9d2;title\x9c"),
        ("on_dcs", b"\x1bPqdata\x1b\\"),
        ("on_apc", b"\x1b_data\x1b\\"),
        ("on_window_rename", b"\x1bkname\x1b\\"),
        ("on_esc", b"\x1b7"),
        ("on_esc", b"\x1b(B"),
        ("on_csi", b"\x1b[31m"),
        ("on_csi", b"\x1b[2 q"),
    ],
)
@pytest.mark.parametrize("split", [False, True])
def test_completed_dispatch_survives_raised_sink(
    method: str, wire: bytes, split: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A completed control leaves ground before the external action can raise."""
    from libvt.parser import _ListSink

    parser = Parser(encoding="latin-1", tmux_window_rename=True)
    sink = _ListSink()

    def reject(*args: object) -> None:
        msg = "sink refused completed action"
        raise LookupError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(_ListSink, method, reject, raising=False)
        if split:
            for byte in wire[:-1]:
                parser.feed_to(bytes((byte,)), sink)
            wire = wire[-1:]
        with pytest.raises(LookupError, match="sink refused"):
            parser.feed_to(wire, sink)
    assert parser.state == ParserState.GROUND
    assert parser.feed(b"NEXT") == [Print("NEXT")]


def test_raised_title_callback_allows_the_next_feed() -> None:
    """Preserve the accepted title and let a later styled CJK packet render."""
    from libvt.events import Event

    def reject(_: Event) -> None:
        msg = "title observer stopped"
        raise RuntimeError(msg)

    term = libvt.Terminal(rows=2, cols=4, on_event=reject)
    before = term.committed
    with pytest.raises(RuntimeError, match="title observer"):
        term.feed(b"\x1b]2;receipt\x07")
    term.feed(b"\x1b[32m" + "界Z".encode())
    assert (term.title, term.parser_state) == ("receipt", ParserState.GROUND)
    assert term.lines == ("界Z", "")
    assert (term.cursor.row, term.cursor.col, term[0].wrapped) == (0, 3, False)
    assert [term[0, i].style.fg for i in range(3)] == [2, 2, 2]
    assert before.lines == ("", "")


def test_sink_failure_inside_csi_preserves_partial_sequence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An embedded C0 action leaves the still-open CSI intact."""
    from libvt.parser import _ListSink

    parser = Parser()

    def reject(*args: object) -> None:
        msg = "embedded bell"
        raise LookupError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(_ListSink, "on_execute", reject)
        with pytest.raises(LookupError, match="embedded bell"):
            parser.feed_to(b"\x1b[3\x07", _ListSink())
    assert parser.state == ParserState.CSI_PARAM
    assert parser.feed(b"1mX") == Parser().feed(b"\x1b[31mX")


@pytest.mark.parametrize("split", [False, True])
def test_implicit_osc_callback_failure_recovers_before_next_escape(split: bool) -> None:
    """Commit the title before the next escape starts under abort dispatch."""
    from libvt.config import Policy
    from libvt.events import Event

    def reject(_: Event) -> None:
        msg = "title observer stopped"
        raise LookupError(msg)

    policy = Policy(abort_dispatch_osc=True)
    term = libvt.Terminal(rows=2, cols=8, policy=policy, on_event=reject)
    term.feed(b"ab")
    original = term.committed
    wire = b"\x1b]2;receipt\x1bc"
    if split:
        for byte in wire[:-1]:
            term.feed(bytes((byte,)))
    with pytest.raises(LookupError, match="title observer"):
        term.feed(wire[-1:] if split else wire)
    assert (term.parser_state, term.title) == (ParserState.GROUND, "receipt")
    term.feed(b"NEXT")
    assert (term.lines, term.cursor.col, original.lines) == (
        ("abNEXT", ""),
        6,
        ("ab", ""),
    )

    accepting = libvt.Terminal(rows=2, cols=8, policy=policy)
    accepting.feed(b"ab" + wire + b"Z")
    assert (accepting.lines, accepting.cursor.col) == (("Z", ""), 1)


def test_byte_view_and_parser_handle_strided_and_empty_multidim_views() -> None:
    """``_byte_view`` and ``Parser`` accept strided, empty multi-D, and typed views."""
    payload = b"\x1b[32mhi\x1b[0m"
    backing = bytearray(len(payload) * 2)
    backing[::2] = payload
    strided = memoryview(backing)[::2]
    rev_backing = bytearray(len(payload) * 2)
    rev_backing[::2] = payload[::-1]
    reversed_view = memoryview(rev_backing)[::2][::-1]

    expected = Parser().feed(payload)
    assert Parser().feed(strided) == expected
    assert Parser().feed(reversed_view) == expected

    empty_2d = memoryview(b"abcd").cast("B", shape=(2, 2))[:0]
    empty_2d_u16 = memoryview(b"12345678").cast("H", shape=(2, 2))[:0]
    empty_strided = memoryview(b"a_b_")[::2][:0]
    for empty_view in (empty_2d, empty_2d_u16, empty_strided):
        assert Parser().feed(empty_view) == []
        # Each empty call returns a fresh view so releasing it never breaks reuse.
        with _byte_view(empty_view) as first:
            assert (len(first), first.tobytes()) == (0, b"")
        with _byte_view(empty_view) as second:
            assert (len(second), second.tobytes()) == (0, b"")

    # Intermediate views release deterministically so backing buffers can resize.
    ba_2d = bytearray(b"abcd")
    with (
        memoryview(ba_2d) as raw_2d,
        raw_2d.cast("B", shape=(2, 2)) as view_2d,
        _byte_view(view_2d) as flat_2d,
    ):
        assert flat_2d.tobytes() == b"abcd"
    ba_2d.append(0x21)
    assert ba_2d == bytearray(b"abcd!")

    ba_empty = bytearray(b"abcd")
    with (
        memoryview(ba_empty) as raw_empty,
        raw_empty.cast("B", shape=(2, 2)) as cast_empty,
        cast_empty[:0] as view_empty,
        _byte_view(view_empty) as flat_empty,
    ):
        assert flat_empty.tobytes() == b""
    ba_empty.append(0x21)
    assert ba_empty == bytearray(b"abcd!")

    ba_strided = bytearray(b"a_b_c_d_")
    with (
        memoryview(ba_strided) as raw_strided,
        raw_strided[::2] as view_strided,
        _byte_view(view_strided) as flat_strided,
    ):
        assert flat_strided.tobytes() == b"abcd"
    ba_strided.append(0x21)
    assert ba_strided == bytearray(b"a_b_c_d_!")

    arr = array.array("H", [0x4142, 0x4344])
    expected_arr_bytes = bytes(arr)
    with _byte_view(arr) as flat_arr:
        assert flat_arr.tobytes() == expected_arr_bytes
    arr.append(0)
    assert len(arr) == 3

    strided.release()
    reversed_view.release()
    empty_2d.release()
    empty_2d_u16.release()
    empty_strided.release()
