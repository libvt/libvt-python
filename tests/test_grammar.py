"""Streaming byte grammar and bounded discard."""

from __future__ import annotations

import dataclasses
import pathlib

import pytest

import libvt as vt
from libvt.parser import (
    Action,
    Apc,
    Csi,
    Dcs,
    Esc,
    Execute,
    Osc,
    Params,
    ParseDiagnostic,
    Parser,
    Print,
    WireParams,
)
from libvt.style import AnsiColor, Indexed, Style, sgr


def test_public_rendition_preserves_palette_identity() -> None:
    """Named and indexed colors keep distinct wire spellings through publication."""
    from libvt.style import wire

    pen = Style(bold=True, bg=Indexed(255))
    names = ("BLACK", "RED", "GREEN", "YELLOW", "BLUE", "MAGENTA", "CYAN", "WHITE")
    assert tuple(color.name for color in AnsiColor) == names + tuple(
        f"BRIGHT_{name}" for name in names
    )
    for color in AnsiColor:
        n = int(color)
        code = 30 + n if n < 8 else 90 + n - 8
        named = sgr(pen, ((code,),))
        indexed = sgr(pen, ((38,), (5,), (n,)))
        assert named.fg is color and indexed.fg == Indexed(n)
        assert named != indexed and pen.fg is None
        term = vt.Terminal(rows=1, cols=2)
        term.feed((wire(named) + "N" + wire(indexed) + "I").encode("ascii"))
        assert (term.frame[0, 0].style, term.frame[0, 1].style) == (named, indexed)


def test_rgb_constructor_and_named_underline_values() -> None:
    """Application colors are validated tuples with named, immutable channels."""
    from libvt.style import RGB, IndexedColor, RgbColor, UnderlineStyle

    assert IndexedColor is Indexed and RgbColor is RGB and vt.Style is Style
    color = RGB(r=0, g=180, b=255)
    assert tuple(color) == color == (color.r, color.g, color.b) == (0, 180, 255)
    assert hash(color) == hash((0, 180, 255))
    assert repr(color) == "(0, 180, 255)"
    for channel in ("r", "g", "b"):
        with pytest.raises(AttributeError):
            setattr(color, channel, 19)
    for channels in ((-1, 0, 0), (0, 256, 0), (0, 0, 256)):
        with pytest.raises(ValueError, match=r"0\.\.255"):
            RGB(*channels)
    with pytest.raises(ValueError, match=r"0\.\.255"):
        color._replace(b=256)
    assert [(int(value), value.name) for value in UnderlineStyle] == list(
        enumerate(("NONE", "SINGLE", "DOUBLE", "CURLY", "DOTTED", "DASHED"))
    )
    for kind in UnderlineStyle:
        assert Style(underline=int(kind)).underline is kind
        assert sgr(Style(), ((4, int(kind)),)).underline is kind
    with pytest.raises(ValueError, match="not a valid UnderlineStyle"):
        UnderlineStyle(6)
    assert Style(underline=3, fg=color) == Style(
        underline=UnderlineStyle.CURLY, fg=(0, 180, 255)
    )


def test_retained_cell_color_and_underline_survive_transport_and_reset(
    tmp_path: pathlib.Path,
) -> None:
    """Check stored style values on frames, rows, forks, checkpoints and VT replay."""
    from libvt.recording import Checkpoint
    from libvt.style import RGB, UnderlineStyle

    term = vt.Terminal(rows=2, cols=8)
    term.feed(b"\x1b[1;2;4:3;38:2::40:180:160;48;5;1;58;2;9;8;7mA")
    held = term.frame
    forked = term.fork()
    path = tmp_path / "color.checkpoint"
    term.checkpoint().save(path)
    resumed = Checkpoint.load(path).restore()
    painted = vt.Terminal(rows=2, cols=8)
    painted.feed(held.to_vt())
    term.feed(b"\x1b[0m\rB")
    assert term.frame[0, 0].style == Style()
    for frame in (held, forked.frame, resumed.frame, painted.frame):
        cell = frame[0, 0]
        assert cell.text == "A" and frame[0].runs[0].style == cell.style
        assert cell.style.bold and cell.style.dim
        assert cell.style.underline is UnderlineStyle.CURLY
        assert isinstance(cell.style.fg, RGB)
        assert (cell.style.fg.r, cell.style.fg.g, cell.style.fg.b) == (40, 180, 160)
        assert cell.style.bg == Indexed(1) and cell.style.bg != AnsiColor.RED
        assert isinstance(cell.style.underline_color, RGB)
        assert cell.style.underline_color == (9, 8, 7)
        assert frame.appearance.colors(cell)[0] == (40, 180, 160)
    assert "text-decoration-style:wavy" in held.to_html()
    assert Style().underline is UnderlineStyle.NONE


def test_indexed_palette_entries_are_frozen_values() -> None:
    """All 256 indices can be used as keys independently of the named colors."""
    entries = {Indexed(n): n for n in range(256)}
    assert all(entries[Indexed(n)] == Indexed(n).index == n for n in range(256))
    assert all(color not in entries for color in AnsiColor)
    for field in dataclasses.fields(Indexed):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(Indexed(42), field.name, 43)


@pytest.mark.parametrize("index", [-1, 256])
def test_indexed_color_requires_a_palette_entry(index: int) -> None:
    """Invalid indices have no corresponding entry in a terminal's palette."""
    with pytest.raises(ValueError, match=r"0\.\.255"):
        Indexed(index)


@pytest.mark.parametrize(
    ("parameters", "expected"),
    [
        ("38;2;1;;3", Style(fg=(1, 0, 3))),
        ("48;5;", Style(bg=Indexed(0))),
        ("58:5:8:9", Style(underline_color=Indexed(8))),
        ("38:2:0:1:2:3:4", Style(fg=(1, 2, 3))),
        ("31;38:2::1::3", Style(fg=AnsiColor.RED)),
        ("38;2;1;2", Style(bold=True, dim=True)),
        ("4:6", Style(underline=1)),
    ],
)
def test_grouped_rendition_preserves_parameter_boundaries(
    parameters: str, expected: Style
) -> None:
    """An omitted color channel and the next independent attribute stay distinct."""
    term = vt.Terminal(rows=1, cols=2)
    wire = f"\x1b[{parameters}mX".encode("ascii")
    for byte in wire:
        term.feed(bytes([byte]))
    assert term.frame[0, 0].style == expected


def test_grammar_and_offsets() -> None:
    """All split positions preserve CSI groups and control-string boundaries."""
    data = b"\x1b[?1;:2$m\x1b]2;\xc2\x9c\x07\x1bP1$q\x1b\\\x1b_Gx\x1b\\"
    first = Parser().feed(data)
    for n in range(len(data) + 1):
        p = Parser()
        assert p.feed(data[:n]) + p.feed(data[n:]) + p.finish() == first
    assert isinstance(first[0], Csi) and first[0].params.groups == ((1,), (None, 2))
    assert isinstance(first[1], Osc) and first[1].data == b"\xc2\x9c"
    assert isinstance(first[2], Dcs) and isinstance(first[3], Apc)
    term = vt.Terminal()
    term.feed(b"A\xe7\x1b[31mB")
    assert term.frame.text == "A\ufffdB"
    term.finish()
    with pytest.raises(ValueError, match="hard reset"):
        term.feed(b"x")
    term.reset()
    term.feed(b"x")
    assert term.frame.text == "x"


def test_oversize_control_discards_through_st() -> None:
    """An oversized OSC hides its entire payload through its terminator."""
    limits = dataclasses.replace(vt.Limits(), max_osc_bytes=3)
    captured = []
    t = vt.Terminal(config=vt.Config(limits=limits), on_event=captured.append)
    t.feed(b"\x1b]2;TOOLONG\x1b[31mhidden\x1b\\OK")
    assert t.frame.text == "OK" and not t.frame[0, 0].style.fg
    assert [e.kind for e in captured] == ["limit"]


def test_strided_multibyte_parameters_and_latin_wire() -> None:
    """Strided input works and a Latin-1 text error keeps the previous frame."""
    t = vt.Terminal(config=vt.Config(encoding="latin-1"))
    t.feed(memoryview(b"AABBCD")[::2])
    assert t.frame.text == "ABC"
    before = t.frame
    with pytest.raises(UnicodeEncodeError):
        t.feed_text("x海")
    assert t.frame is before
    t.feed(b"\x9b6n")
    assert t.take_replies() == b"\x1b[1;4R"


def test_csi_subparameters_only_apply_to_their_grammar() -> None:
    """Malformed groups leave existing cursor, visibility and attributes intact."""
    term = vt.Terminal(rows=3, cols=8)
    term.feed(b"\x1b[2;3HX\x1b[1:1H\x1b[2:2J\x1b[?25:0l\x1b[4:3;32m")
    term.feed(b"\x1b[1:2;31:5;4:;4:3:9;58:2:7:12:mY")
    assert term.frame.lines == ("", "  XY", "")
    assert term.frame.cursor is not None and term.frame.cursor.visible
    style = term.frame[1, 3].style
    assert (style.bold, style.underline, style.fg, style.underline_color) == (
        False,
        3,
        AnsiColor.GREEN,
        None,
    )


def test_saved_character_sets_and_single_shift_survive_checkpoint() -> None:
    """DECRC restores the designated sets and the next single shift in each buffer."""
    term = vt.Terminal(rows=3, cols=6)
    term.feed(b"\x1b*0\x1bN\x1b7\x1b[2;2Hll\x1b*B")
    resumed = vt.Terminal.resume(term.checkpoint())
    resumed.feed(b"\x1b8ll")
    assert resumed.frame.lines == ("┌l", " ┌l", "")
    resumed.feed(b"\x1bN\x1b[?1049hl")
    assert resumed.frame.text == "l"
    resumed.feed(b"\x1b[?1049ll")
    assert resumed.frame[0].text == "┌l┌"
    resumed.feed(b"\x1b[5 q\x1b[?69h\x1b[2;4s\x1b[!p\x1b8")
    assert resumed.frame.cursor is not None
    assert resumed.frame.cursor.position == (0, 0)
    assert resumed.frame.cursor.shape == "block" and resumed.frame.cursor.blinking


def test_rep_interruption_depends_on_the_profile() -> None:
    """Ghostty retains the last spacing graphic across cursor and style controls."""
    for profile, expected in ((vt.profiles.XTERM, ""), (vt.profiles.GHOSTTY, " aa")):
        term = vt.Terminal(rows=2, cols=8, config=vt.Config(profile=profile))
        term.feed_text("a\u0301\x1b[31m\x1b[2;2H\x1b[2b")
        assert term.frame.lines == ("a\u0301", expected)


def test_eight_bit_wire_isolation_and_parser_reset() -> None:
    """Eight-bit controls share ESC actions and UTF-8 control scalars stay inert."""
    from libvt.parser import Esc, Print

    p = Parser(encoding="latin-1")
    assert p.feed(b"\x9d2;cut\x9b4;2H\x8d") == [
        Csi("", Params(((4,), (2,))), "", "H"),
        Esc("", "M"),
    ]
    assert p.feed(b"\x9d65536;x\x9c") == [Osc(-1, b"x", b"\x9c")]
    p.feed(b"\x9d2;old")
    p.reset()
    assert p.ground and p.offset == 0 and p.feed(b"n") == [Print("n")]
    assert Parser().feed("\u009bA".encode()) == [Print("A")]
    with pytest.raises(ValueError, match="encoding"):
        Parser(encoding="utf-16")


@pytest.mark.parametrize("encoding", ["utf-8", "latin-1"])
def test_cancel_controls_and_silently_discarded_strings(encoding: str) -> None:
    """Ground CAN and SUB dispatch. Control strings cancel without a dispatch."""
    from libvt.parser import Execute, Print

    for cancel in (b"\x18", b"\x1a"):
        for intro in (
            b"",
            b"\x1b",
            b"\x1b[2",
            b"\x1b]2;",
            b"\x1bPq",
            b"\x1b_x",
            b"\x1bXt",
            b"\x1b^p",
        ):
            p = Parser(encoding=encoding)
            expected = [
                Print("A"),
                *([] if intro else [Execute(cancel[0])]),
                Print("B"),
            ]
            wire = b"A" + intro + cancel + b"B"
            for n in range(len(wire) + 1):
                p.reset()
                assert p.feed(wire[:n]) + p.feed(wire[n:]) == expected
                assert p.ground

    for intro in (
        (b"\x1bX", b"\x1b^", b"\x98", b"\x9e")
        if encoding == "latin-1"
        else (b"\x1bX", b"\x1b^")
    ):
        p = Parser(
            encoding=encoding, limits=dataclasses.replace(vt.Limits(), max_apc_bytes=1)
        )
        assert p.feed(intro + b"discard\x00" * 256) == []
        assert p.feed(b"\x1b\\OK") == [Print("OK")]
        assert p.ground and p.finish() == []
        p.reset()
        assert p.feed(intro + b"drop\x1b[2C") == [Csi("", Params(((2,),)), "", "C")]


def test_a_prior_ignored_string_checkpoint_keeps_its_control_semantics() -> None:
    """Recover an older ignored SOS before a fresh ESC introduces an SGR."""
    from pathlib import Path

    from libvt.recording import Checkpoint

    limits = dataclasses.replace(vt.Limits(), max_continuation_bytes=12)
    checkpoint = Checkpoint.load(
        Path(__file__).parent / "data" / "ignored-sos-583166aa.vtc", limits=limits
    )
    terminal = vt.Terminal.resume(checkpoint, limits=limits)
    terminal.feed(b"\x1b[32mOK")
    assert terminal.frame.text == "OK"
    assert terminal.frame[0, 0].style.fg == AnsiColor.GREEN


def test_explicit_decoder_switch_keeps_or_discards_the_pending_prefix() -> None:
    """A program can inspect a partial scalar and switch inside a CSI or OSC."""
    from libvt.parser import Print

    p = Parser()
    assert p.feed(b"\xe7\x95") == []
    assert p.utf8_pending and not p.at_ground_state
    p.set_encoding("utf-8")
    assert p.feed(b"\x8c") == [Print("界")]
    p.feed(b"\xe7\x95")
    with pytest.raises(ValueError, match="encoding"):
        p.set_encoding("ascii")
    assert p.utf8_pending
    p.set_encoding("latin-1")
    assert p.at_ground_state and not p.utf8_pending
    assert p.feed(b"\xe9") == [Print("é")]
    p.feed(b"\x1b]2;")
    p.set_encoding("utf-8")
    assert not p.at_ground_state
    p.set_encoding("latin-1")
    assert p.feed(b"\xe9\x9c") == [Osc(2, b"\xe9", b"\x9c")]
    p.reset()
    assert p.encoding == "utf-8" and p.at_ground_state


def test_parser_phase_predicts_what_follows_an_invalid_header() -> None:
    """A malformed header is discarded through its own grammar boundary."""
    from libvt.parser import Esc, ParserState, Print

    for wire, phases, rest, result in (
        (
            b"\x1b[1 2",
            ["ESCAPE", "CSI_ENTRY", "CSI_PARAM", "CSI_INTERMEDIATE", "CSI_IGNORE"],
            b"mOK",
            [Print("OK")],
        ),
        (
            b"\x1bP1+2",
            ["ESCAPE", "DCS_ENTRY", "DCS_PARAM", "DCS_INTERMEDIATE", "DCS_IGNORE"],
            b"qbody\x07\x1b\\OK",
            [Esc("", "\\"), Print("OK")],
        ),
    ):
        p = Parser()
        for byte, phase in zip(wire, phases, strict=True):
            assert p.feed(bytes([byte])) == []
            assert p.phase is ParserState[phase]
        assert p.feed(rest) == result
        assert p.phase is ParserState.GROUND and p.at_ground_state
    p = Parser()
    p.feed(b"\x1b]2;payload\x1b")
    assert p.phase is ParserState.STRING_ESC and p.state == "osc"
    p.feed(b"\\")
    assert p.at_ground_state


def test_invalid_header_remains_ignored_in_live_and_prior_checkpoint(
    tmp_path: pathlib.Path,
) -> None:
    """Receiving the final byte cannot turn a malformed saved SGR into a color."""
    from libvt.recording import Checkpoint

    limits = dataclasses.replace(vt.Limits(), max_continuation_bytes=16)
    term = vt.Terminal(rows=1, cols=4, config=vt.Config(limits=limits))
    term.feed(b"\x1b[31 2")
    current = tmp_path / "current.vtc"
    term.checkpoint().save(current)
    previous = pathlib.Path(__file__).parent / "data" / "malformed-csi-1fdca773.vtc"
    for path in (previous, current):
        restored = vt.Terminal.resume(
            Checkpoint.load(path, limits=limits), limits=limits
        )
        restored.feed(b"mX")
        assert restored.frame.text == "X" and restored.frame[0, 0].style.fg is None


def test_profile_gates_docs_and_keeps_the_designated_legacy_character_sets() -> None:
    """Switch encodings inside one read and preserve G-sets across a checkpoint."""
    from libvt.contrib import tmux
    from libvt.parser import Esc, Print

    wire = b"\x1b%@caf\xc3\xa9"
    for profile in (
        vt.profiles.DEFAULT,
        vt.profiles.XTERM,
        vt.profiles.GHOSTTY,
        vt.profiles.KITTY,
        tmux.PROFILE,
    ):
        locked = vt.Terminal(rows=1, cols=8, config=vt.Config(profile=profile))
        locked.feed(wire)
        assert locked.frame.text == "café"
        assert locked.encoding == "utf-8"
    assert Parser().feed(wire) == [Esc("%", "@"), Print("café")]
    assert Parser(allow_encoding_switch=True).feed(wire) == [
        Esc("%", "@"),
        Print("cafÃ©"),
    ]

    config = vt.Config(profile=vt.profiles.LINUX_CONSOLE)
    for step in (1, 2, 5, 80):
        live = vt.Terminal(rows=2, cols=20, config=config)
        body = b"\xc3\x1b%@\xa9\x1b(U\xda\x1b%G" + "café".encode()
        for n in range(0, len(body), step):
            live.feed(body[n : n + step])
        assert live.encoding == "utf-8" and live.frame.text == "�©┌café"
        restored = vt.Terminal.resume(live.checkpoint())
        for term in (live, restored):
            term.feed(b"\x1b%@\xbf")
            assert term.frame.text == "�©┌café┐"
            assert term.encoding == "latin-1"
            term.feed(b"\x1b[!p")
            assert term.encoding == "latin-1"
            term.feed(b"\x1bc")
            assert term.encoding == "utf-8"
    from libvt.recording import Checkpoint

    old_limits = dataclasses.replace(vt.Limits(), max_continuation_bytes=16)
    old_path = pathlib.Path(__file__).parent / "data" / "malformed-csi-1fdca773.vtc"
    old = vt.Terminal.resume(
        Checkpoint.load(old_path, limits=old_limits), limits=old_limits
    )
    old.reset()
    old.feed(b"\x1b%@caf\xe9")
    assert old.frame.text == "café" and old.encoding == "latin-1"
    legacy = vt.Terminal(rows=2, cols=12, config=vt.Config(encoding="latin-1"))
    legacy.feed(b"\x1b)0\x1b*A\x1b+U\x0elq\x1b7\x1bn#\x1bO\xfb\x0f#\x1b8\x1b[6Gk\x0f")
    assert legacy.frame.text == "┌─£√#┐"
    legacy.feed(b"\r\n\x1b(0lqk\x1b(Vlqk#")
    assert legacy.frame.lines[1] == "┌─┐lqk#"


class _ActionCollector:
    """A typed embedding that records the values delivered by each callback."""

    def __init__(self) -> None:
        self.actions: list[Action] = []

    def on_print(self, text: str) -> None:
        self.actions.append(Print(text))

    def on_execute(self, byte: int) -> None:
        self.actions.append(Execute(byte))

    def on_esc(self, intermediates: str, final: str) -> None:
        self.actions.append(Esc(intermediates, final))

    def on_csi(
        self, prefix: str, params: Params, intermediates: str, final: str
    ) -> None:
        self.actions.append(Csi(prefix, params, intermediates, final))

    def on_osc(self, code: int, data: bytes, terminator: bytes) -> None:
        self.actions.append(Osc(code, data, terminator))

    def on_dcs(
        self, prefix: str, params: Params, intermediates: str, final: str, data: bytes
    ) -> None:
        self.actions.append(Dcs(prefix, params, intermediates, final, data))

    def on_apc(self, data: bytes) -> None:
        self.actions.append(Apc(data))

    def on_diagnostic(self, kind: str, offset: int, detail: str) -> None:
        self.actions.append(ParseDiagnostic(kind, offset, detail))


def test_sink_and_list_entry_points_keep_the_same_typed_action_values() -> None:
    """A collector receives all action values and the limit diagnostic."""
    wire = (
        b"Hi\x18\x1b(B\x1b[?3;:2$p\x1b]2;name\x07"
        b"\x1bP1;2+qx\x1b\\\x1b_a\x1b\\\x1b]2;too long here\x07"
    )
    limits = dataclasses.replace(vt.Limits(), max_osc_bytes=8)
    for step in (1, 3, len(wire)):
        callbacks, values = Parser(limits=limits), Parser(limits=limits)
        sink = _ActionCollector()
        expected = []
        for n in range(0, len(wire), step):
            chunk = wire[n : n + step]
            callbacks.feed_to(chunk, sink)
            expected.extend(values.feed(chunk))
        assert sink.actions == expected
        assert {type(action) for action in expected} == {
            Print,
            Execute,
            Esc,
            Csi,
            Osc,
            Dcs,
            Apc,
            ParseDiagnostic,
        }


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
def test_completed_control_leaves_ground_before_the_sink_can_raise(
    method: str, wire: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused completed action permits subsequent standalone parser input."""
    sink = _ActionCollector()

    def refuse(*args: object) -> None:
        raise LookupError(repr(args))

    monkeypatch.setattr(sink, method, refuse, raising=False)
    for offset in (0, len(wire) - 1):
        parser = Parser(encoding="latin-1", tmux_window_rename=True)
        for byte in wire[:offset]:
            parser.feed_to(bytes([byte]), sink)
        with pytest.raises(LookupError):
            parser.feed_to(wire[offset:], sink)
        assert parser.at_ground_state and parser.feed(b"NEXT") == [Print("NEXT")]


def test_opted_in_osc_abort_dispatches_before_the_next_escape() -> None:
    """A restarted OSC commits only under policy and leaves ground on sink failure."""
    from libvt import events

    data = b"\x1b]2;kept\x1b[31mR\x1b]2;drop\x18X"
    for step in (1, 2, len(data)):
        for allowed in (False, True):
            observed = []
            term = vt.Terminal(
                rows=1,
                cols=8,
                config=vt.Config(policy=vt.Policy(abort_dispatch_osc=allowed)),
                on_event=observed.append,
            )
            for n in range(0, len(data), step):
                term.feed(data[n : n + step])
            assert (
                term.frame.text == "RX" and term.frame[0, 0].style.fg == AnsiColor.RED
            )
            assert term.frame.title == ("kept" if allowed else "")
            assert [
                e.title for e in observed if isinstance(e, events.TitleChanged)
            ] == (["kept"] if allowed else [])
    p = Parser(abort_dispatch_osc=True)

    class Refuse(_ActionCollector):
        def on_osc(self, code: int, data: bytes, terminator: bytes) -> None:
            raise LookupError(repr((code, data, terminator)))

    with pytest.raises(LookupError, match="kept"):
        p.feed_to(b"\x1b]2;kept\x1bc", Refuse())
    assert p.at_ground_state and p.feed(b"NEXT") == [Print("NEXT")]
    p.reset()
    assert p.feed(b"\x1b]2;kept\x1bc") == [Osc(2, b"kept", b"\x1b\\"), Esc("", "c")]
    p.reset()
    assert p.feed(b"\x1b]2;drop\x1b\x1aNEXT") == [Print("NEXT")]


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("ending", [b"\x07", b"\x1bc"])
def test_terminal_callback_failure_on_osc_requires_hard_reset(
    ending: bytes, *, split: bool
) -> None:
    """The failed writer preserves its last publication and requires a new stream."""
    from libvt import events

    def refuse(event: events.Event) -> None:
        if not isinstance(event, events.TitleChanged):
            return
        msg = "host rejected title"
        raise LookupError(msg)

    config = vt.Config(policy=vt.Policy(abort_dispatch_osc=True))
    term = vt.Terminal(rows=2, cols=8, config=config, on_event=refuse)
    term.feed(b"ab")
    before = term.frame
    wire = b"\x1b]2;receipt" + ending
    if split:
        for byte in wire[:-1]:
            term.feed(bytes([byte]))
        wire = wire[-1:]
    with pytest.raises(LookupError, match="host rejected title"):
        term.feed(wire)
    assert term.working_frame().title == "receipt"
    assert before.text == "ab" and term.frame.title == ""
    with pytest.raises(ValueError, match="hard reset"):
        term.feed(b"NEXT")
    term.reset()
    term.feed(b"NEXT")
    assert term.frame.text == "NEXT" and before.text == "ab"


def test_implicit_osc_saves_an_immediate_host_answer_before_the_following_csi() -> None:
    """Rechunking preserves the recorded authorization and its reply order."""
    from libvt import events

    def grant(event: events.Event) -> None:
        if isinstance(event, events.ClipboardRead):
            event.reply("ok")

    config = vt.Config(policy=vt.Policy(clipboard_read="ask", abort_dispatch_osc=True))
    term = vt.Terminal(rows=1, cols=4, config=config, on_event=grant)
    with term.record() as journal:
        term.feed(b"\x1b]52;c;?\x1b[6n")
    wire = term.take_replies()
    assert wire == b"\x1b]52;c;b2s=\x1b\\\x1b[1;1R"
    for size in (1, 16):
        assert journal.replay(chunk_size=size).take_replies() == wire


def test_tmux_rename_has_a_separate_name_sink_and_published_metadata() -> None:
    """A tmux rename can be held, checkpointed, budgeted and observed separately."""
    from libvt import events
    from libvt.contrib import tmux
    from libvt.errors import ObservationGap

    name = "build-界".encode()
    wire = b"\x1bk" + name + b"\x1b\\"

    class Renames(_ActionCollector):
        def __init__(self) -> None:
            super().__init__()
            self.names: list[bytes] = []

        def on_window_rename(self, data: bytes) -> None:
            self.names.append(data)

    class RefuseRename(_ActionCollector):
        def on_window_rename(self, data: bytes) -> None:
            raise LookupError(repr(data))

    for step in (1, len(wire)):
        sink = Renames()
        p = Parser(tmux_window_rename=True)
        chunks = [wire[n : n + step] for n in range(0, len(wire), step)]
        for chunk in chunks:
            p.feed_to(chunk, sink)
        assert sink.names == [name] and p.at_ground_state
        assert p.feed(wire + b"OK") == [Print("OK")]
        refuse = RefuseRename()
        for chunk in chunks[:-1]:
            p.feed_to(chunk, refuse)
        with pytest.raises(LookupError, match="build-"):
            p.feed_to(chunks[-1], refuse)
        assert p.at_ground_state and p.feed(b"NEXT") == [Print("NEXT")]
    assert Parser().feed(b"\x1bkA\x1b\\") == [Esc("", "k"), Print("A"), Esc("", "\\")]
    p = Parser(
        tmux_window_rename=True,
        limits=dataclasses.replace(vt.Limits(), max_osc_bytes=2),
    )
    assert isinstance(p.feed(wire)[0], ParseDiagnostic)
    collected = []
    c = vt.Config(
        profile=tmux.PROFILE,
        limits=dataclasses.replace(vt.Limits(), max_continuation_bytes=16),
    )
    term = vt.Terminal(rows=1, cols=8, config=c, on_event=collected.append)
    term.feed(b"\x1b]2;pane\x07\x1b[?2026h\x1bkbuild-")
    saved = term.frame
    clone = vt.Terminal.resume(term.checkpoint())
    for source in (term, clone):
        source.feed("界".encode() + b"\x1b\\")
        assert source.working_frame().window_name == "build-界"
        assert source.frame.window_name == "" and source.frame.title == "pane"
        source.feed(b"\x1b[?2026l")
        assert source.frame.window_name == "build-界" and source.frame.text == ""
        source.feed(b"\x1bk\xff\x1b\\")
        assert source.frame.window_name == "build-界"
    assert term.changes_since(saved.revision).metadata_changed
    assert events.TitleChanged("build-界", "tmux_window_name") in collected
    with term.observe(max_bytes=1024) as old:
        term.feed(b"\x1bk" + b"A" * 2048 + b"\x1b\\")
        with pytest.raises(ObservationGap):
            old.wait_for("", timeout=0)


def test_tmux_passthrough_quoting_is_applied_once_per_envelope() -> None:
    """A sink receives a decoded DCS and the host receives one inert envelope."""
    from libvt import events
    from libvt.parser import Print

    inner = b"inner\x1b\x1bEND"
    payload = b"\x1bPtmux;" + inner.replace(b"\x1b", b"\x1b\x1b") + b"\x1b\\"
    (a,) = Parser().feed(payload)
    assert isinstance(a, Dcs) and a.data == b"mux;" + inner
    strict = Parser(tmux_passthrough=False)
    actions = strict.feed(b"\x1bPtmux;\x1b\x1b\\hi")
    assert not any(isinstance(v, Dcs) for v in actions) and actions[-1] == Print("hi")
    got = []
    term = vt.Terminal(
        config=vt.Config(policy=vt.Policy(allow_passthrough=True)), on_event=got.append
    )
    term.feed(payload)
    assert got == [events.Passthrough(inner)] and term.frame.text == ""


def test_old_quoted_passthrough_prefix_resumes_as_one_envelope() -> None:
    """The previous checkpoint writer stored the still-doubled escape bytes."""
    from libvt import events
    from libvt.recording import Checkpoint

    limits = dataclasses.replace(vt.Limits(), max_continuation_bytes=64)
    path = pathlib.Path(__file__).parent / "data" / "tmux-quoted-dcs-aa708ff9.vtc"
    received = []
    term = vt.Terminal.resume(
        Checkpoint.load(path, limits=limits), limits=limits, on_event=received.append
    )
    term.feed(b"end\x1b\\")
    assert received == [events.Passthrough(b"in\x1b\x1bend")]
    assert term.frame.text == ""


def test_complete_dec_special_graphics_set_in_both_wire_encodings() -> None:
    """The VT line-drawing set maps its 32 graphic positions in either decoder."""
    graphics = " ◆▒␉␌␍␊°±␤␋┘┐┌└┼⎺⎻─⎼⎽├┤┴┬│≤≥π≠£·"
    for encoding in ("utf-8", "latin-1"):
        wire = b"\x1b(0" + bytes(range(0x5F, 0x7F)) + b"0\x1b(B_\x1b[6n"
        for step in (1, len(wire)):
            term = vt.Terminal(rows=1, cols=40, config=vt.Config(encoding=encoding))
            for n in range(0, len(wire), step):
                term.feed(wire[n : n + step])
            assert term.frame.text == graphics + "0_"
            assert term.frame[0, 0].written
            assert term.frame.cursor is not None and term.frame.cursor.position == (
                0,
                34,
            )
            assert term.take_replies() == b"\x1b[1;35R"


class _WireSink:
    def __init__(self) -> None:
        self.controls: list[tuple[int, WireParams, bytes, int, bytes | None]] = []
        self.escapes: list[tuple[bytes, int]] = []
        self.basic: list[object] = []

    def on_print(self, text: str) -> None:
        self.basic.append(text)

    def on_execute(self, byte: int) -> None:
        self.basic.append(byte)

    def on_esc(self, intermediates: bytes, final: int) -> None:
        self.escapes.append((intermediates, final))

    def on_csi(
        self, prefix: int, params: WireParams, intermediates: bytes, final: int
    ) -> None:
        self.controls.append((prefix, params, intermediates, final, None))

    def on_dcs(
        self,
        prefix: int,
        params: WireParams,
        intermediates: bytes,
        final: int,
        data: bytes,
    ) -> None:
        self.controls.append((prefix, params, intermediates, final, data))

    def on_osc(self, code: int, data: bytes, terminator: bytes) -> None:
        self.basic.append((code, data, terminator))

    def on_apc(self, data: bytes) -> None:
        self.basic.append(data)


def test_wire_sink_reads_flat_parameters_without_losing_explicit_zero() -> None:
    """Wire selectors and flattened omission bits retain the original command fields."""
    keep = vt.Limits(max_params=3)
    wire = (
        b"abc\x07\x1b(B\x1b[?0;:65536:2:3$m\x1bP>0;:3+qBODY\x1b\\"
        b"\x1b]2;t\x07\x1b_Gx\x1b\\"
    )
    for step in (1, 3, len(wire)):
        parser, sink = Parser(limits=keep), _WireSink()
        for n in range(0, len(wire), step):
            parser.feed_wire_to(wire[n : n + step], sink)
        assert sink.escapes == [(b"(", ord("B"))]
        assert sink.basic[-3:] == [7, (2, b"t", b"\x07"), b"Gx"]
        assert len(sink.controls) == 2
        prefix, params, mids, final, data = sink.controls[0]
        assert (prefix, mids, final, data) == (ord("?"), b"$", ord("m"), None)
        assert params.values == (0, 0, 65535)
        assert params.omitted_mask == 2 and params.colon_mask == 28
        assert params.groups() == [(0,), (0, 65535)]
        assert [params.get(i, 73) for i in range(4)] == [73, 73, 65535, 73]
        assert [params.raw_or_default(i, 91) for i in range(4)] == [0, 91, 65535, 91]
        assert [params.is_subparam(i) for i in range(5)] == [
            False,
            False,
            True,
            True,
            True,
        ]
        assert sink.controls[1] == (
            ord(">"),
            WireParams((0, 0, 3), 4, 2),
            b"+",
            ord("q"),
            b"BODY",
        )
        assert parser.at_ground_state
    action = Parser(limits=keep).feed(b"\x1b[0;:4:5m")[0]
    assert isinstance(action, ParseDiagnostic) and action.kind == "limit"

    # The completing entry point chooses how to present the same bounded header.
    prefix = b"\x1bP1:2:3:4:5$qpayload"
    parser, sink = Parser(limits=keep), _WireSink()
    assert parser.feed(prefix) == []
    parser.feed_wire_to(b"\x1b\\", sink)
    assert sink.controls == [
        (0, WireParams((1, 2, 3), 30, 0), b"$", ord("q"), b"payload")
    ]
    parser.feed_wire_to(prefix, sink)
    (dropped,) = parser.feed(b"\x1b\\")
    assert isinstance(dropped, ParseDiagnostic) and dropped.kind == "limit"
    parser.feed_wire_to(b"\x1b[" + b"0" * 4000 + b"9m", sink)
    assert sink.controls[-1][1].values == (9,)


def test_malformed_escape_final_does_not_dispatch_a_control() -> None:
    """ESC accepts a wire final only from the ASCII control grammar."""
    for final in (b"\x9b", b"\x9c", b"\xff"):
        for lead in (b"\x1b", b"\x1b(", b"\x1b]2;name\x1b"):
            for one in (False, True):
                p, sink = Parser(), _WireSink()
                wire = lead + final + b"A"
                if one:
                    for byte in wire:
                        p.feed_wire_to(bytes((byte,)), sink)
                else:
                    p.feed_wire_to(wire, sink)
                assert sink.basic == ["A"] and not sink.controls and not sink.escapes
                assert p.at_ground_state
                assert Parser().feed(wire) == [Print("A")]


@pytest.mark.parametrize("prefix", [b"\x1bPq", b"\x1b]", b"\x1b_", b"\x1bk"])
def test_primitive_sink_gets_one_overflow_even_with_a_typed_diagnostic_hook(
    prefix: bytes,
) -> None:
    """The sink chooses wire receipts or typed diagnostics at the public entry point."""

    class Both(_WireSink):
        def on_overflow(self, kind: str, limit: int) -> None:
            self.basic.append(("overflow", kind, limit))

        def on_diagnostic(self, kind: str, offset: int, detail: str) -> None:
            self.basic.append(("diagnostic", kind, offset, detail))

    limits = vt.Limits(max_dcs_bytes=2, max_osc_bytes=2, max_apc_bytes=2)
    kind = {b"\x1bPq": "dcs", b"\x1b]": "osc", b"\x1b_": "apc", b"\x1bk": "esc"}[prefix]
    sink = Both()
    parser = Parser(limits=limits, tmux_window_rename=True)
    for data in (prefix + b"AB", b"C", b"D", b"\x1b\\", b"Z"):
        parser.feed_wire_to(data, sink)
    assert sink.basic == [("overflow", kind, 2), "Z"]
    assert parser.at_ground_state
    typed = Parser(limits=limits, tmux_window_rename=True)
    actions = typed.feed(prefix + b"ABCD\x1b\\Z")
    assert len(actions) == 2 and isinstance(actions[0], ParseDiagnostic)
    assert actions[0].kind == "limit" and actions[1] == Print("Z")
    typed.reset()
    receiver = _ActionCollector()
    typed.feed_to(prefix + b"ABCD\x1b\\Z", receiver)
    assert receiver.actions == actions
