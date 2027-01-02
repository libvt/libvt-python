"""Logical input uses live keyboard, pointer and paste negotiation."""

from __future__ import annotations

import pytest

import libvt as vt
from libvt import profiles
from libvt.errors import UnsafePasteError, UnsupportedFeature
from libvt.frame import CellPixels
from libvt.input import Key, Mouse, Paste, Text


def test_keypad_backarrow_and_repeat() -> None:
    """DEC modes select keypad packets, Backspace and repeat filtering."""
    term = vt.Terminal()
    assert term.encode(Key("kp_5")) == b"5"
    term.feed(b"\x1b=\x1b[?67h\x1b[?8l")
    assert term.encode(Key("kp_5")) == b"\x1bOu"
    assert term.encode(Key("backspace")) == b"\x08"
    assert term.encode(Key.parse("ctrl+backspace")) == b"\x7f"
    assert term.encode(Key("j", action="repeat")) == b""
    term.feed(b"\x1b[>3u")
    assert term.encode(Key("j", action="repeat")) == b"\x1b[106;1:2u"


def test_function_keys_and_reported_text() -> None:
    """Enhanced key fields identify event type, functional keys and composed text."""
    term = vt.Terminal(config=vt.Config(limits=vt.Limits(max_keyboard_depth=2)))
    term.feed(b"\x1b[>1u\x1b[>2u\x1b[>31u")
    assert term.encode(Key("f3", action="release")) == b"\x1b[13;1:3~"
    assert term.encode(Key("f35")) == b"\x1b[57398u"
    assert term.encode(Key("shift_left")) == b"\x1b[57441u"
    assert term.encode(Key("kp_0")) == b"\x1b[57399;;48u"
    assert term.encode(Key("q", text="éλ")) == b"\x1b[113;;233:955u"
    assert term.encode(Key("q", action="release", text="éλ")) == b"\x1b[113;1:3u"
    term.feed(b"\x1b[<2u")
    assert term.input_state.keyboard_flags == 0


def test_modify_other_keys_levels_and_screen_ownership() -> None:
    """Each screen keeps its xterm modification level while inactive."""
    term = vt.Terminal()
    term.feed(b"\x1b[>4;1m")
    assert term.encode(Key.parse("ctrl+x")) == b"\x18"
    assert term.encode(Key.parse("shift+ ")) == b"\x1b[27;2;32~"
    term.feed(b"\x1b[>4;2m\x1b[?1049h")
    assert term.encode(Key.parse("ctrl+x")) == b"\x18"
    term.feed(b"\x1b[?1049l")
    assert term.encode(Key.parse("ctrl+x")) == b"\x1b[27;5;120~"


def test_mouse_pixels_and_alternate_scroll() -> None:
    """Wheel tracking and explicit pixel coordinates use their negotiated modes."""
    term = vt.Terminal(cell_pixels=CellPixels(8, 16))
    wheel = Mouse("press", (0, 0), "wheel_up")
    assert term.encode(wheel) == b""
    term.feed(b"\x1b[?1049h\x1b[?1h")
    assert term.encode(wheel) == b"\x1bOA"
    term.feed(b"\x1b[?1000;1016h")
    assert term.encode(Mouse("press", (1, 3), "left")) == b"\x1b[<0;28;24M"
    unmeasured = vt.Terminal()
    unmeasured.feed(b"\x1b[?1000;1016h")
    with pytest.raises(UnsupportedFeature, match="geometry"):
        unmeasured.encode(Mouse("press", (1, 3), "left"))
    assert (
        unmeasured.encode(Mouse("press", (1, 3), "left", pixels=(28, 24)))
        == b"\x1b[<0;28;24M"
    )

    assert (
        term.encode(Mouse("release", (1, 3), "left", pixels=(2, 0))) == b"\x1b[<0;2;0m"
    )
    pixel_pos = vt.frame.PixelPosition(10, 20)
    assert pixel_pos.x == 10 and pixel_pos.y == 20
    assert (
        unmeasured.encode(Mouse("press", (1, 3), "left", pixels=pixel_pos))
        == unmeasured.encode(Mouse("press", (1, 3), "left", pixels=(10, 20)))
        == b"\x1b[<0;10;20M"
    )
    term.feed(b"\x1b[?1016l")
    assert term.encode(Mouse("release", (2, 250), "left")) == b"\x1b[M#\xff#"


def test_paste_converts_once_or_applies_explicit_newline_protection() -> None:
    """Ordinary line breaks can be preserved, converted, rejected or stripped."""
    term = vt.Terminal()
    text = "A\r\nB\n"
    assert term.encode(Paste(text, allow_unbracketed_newlines=True)) == b"A\r\nB\n"
    assert (
        term.encode(Paste(text, newlines="cr", allow_unbracketed_newlines=True))
        == b"A\rB\r"
    )
    with pytest.raises(UnsafePasteError):
        term.encode(Paste("A\r\nB", allow_unbracketed_newlines=False))
    assert term.encode(Paste("A\r\nB", sanitize=True)) == b"AB"
    term.feed(b"\x1b[?2004h")
    assert (
        term.encode(Paste("A\r\nB", allow_unbracketed_newlines=False))
        == b"\x1b[200~A\r\nB\x1b[201~"
    )


def test_keyboard_negotiation_distinguishes_layout_text_and_keypad() -> None:
    """Flags select event reports, alternate layouts and legacy keypad bytes."""
    term = vt.Terminal()
    assert term.encode(Key.parse("shift+alt+kp_enter")) == b"\x1b\r"
    assert term.encode(Key.parse("ctrl+/")) == b"\x1f"
    assert term.encode(Key.parse("shift+alt+é")) == b"\x1b\xc3\xa9"
    composed = Key("a", frozenset({"shift"}), text="Åβ", shifted="A", base="a")
    assert term.encode(composed) == b"A"
    assert term.encode(Text("Åβ")) == "Åβ".encode()
    term.feed(b"\x1b[>5u")
    assert term.encode(Key("a", frozenset({"ctrl"}), shifted="A")) == b"\x1b[97;5u"
    assert (
        term.encode(Key("\N{CYRILLIC SMALL LETTER ES}", frozenset({"ctrl"}), base="c"))
        == b"\x1b[1089::99;5u"
    )
    term.feed(b"\x1b[<u")
    term.feed(b"\x1b[?66h")
    assert term.encode(Key.parse("ctrl+kp_8")) == b"\x1bO5x"
    term.feed(b"\x1b[?66l\x1b[>2u")
    assert term.encode(Key("kp_0")) == b"0"
    assert term.encode(Key("kp_0", action="repeat")) == b"\x1b[57399;1:2u"
    term.feed(b"\x1b[>31u")
    assert term.encode(composed) == b"\x1b[97:65;2;197:946u"
    assert term.encode(Key("A")) == b"\x1b[97:65;2;65u"
    assert term.encode(Key("f1")) == b"\x1bOP"
    with pytest.raises(ValueError, match="key identifier"):
        term.encode(Key("shift_center"))
    term.feed(b"\x1b[<2u\x1b[>4;1m")
    assert term.encode(Key.parse("shift+alt+tab")) == b"\x1b[27;4;9~"
    assert term.encode(Key.parse("ctrl+backspace")) == b"\x08"


def test_composition_without_a_physical_key_uses_live_text_reporting() -> None:
    """Key number zero carries a complete IME commit when text reports are active."""
    term = vt.Terminal()
    commit = Text("é水🙂")
    term.feed(b"\x1b[>16u")
    assert term.encode(commit) == commit.text.encode()
    term.feed(b"\x1b[?2026h\x1b[>24u")
    assert term.encode(commit) == b"\x1b[0;;233:27700:128578u"
    assert term.encode(Text("")) == b""
    with pytest.raises(ValueError, match="control"):
        term.encode(Text("a\x9bb"))
    term.feed(b"\x1b[<u")
    assert term.encode(commit) == commit.text.encode()


@pytest.mark.parametrize(
    ("profile", "encoding"), [(profiles.XTERM, 1006), (profiles.GHOSTTY, 0)]
)
def test_mouse_tracking_and_coordinate_resets_are_independent(
    profile: vt.Profile, encoding: int
) -> None:
    """Resetting an inactive tracking mode turns off all tracking across profiles."""
    term = vt.Terminal(config=vt.Config(profile=profile))
    click = Mouse("press", (1, 7), "left")
    for _ in range(2):
        term.feed(b"\x1b[?1000h\x1b[?1003h\x1b[?1016h\x1b[?1006h")
        assert term.encode(click) == b"\x1b[<0;8;2M"
        term.feed(b"\x1b[?2026h\x1b[?1000l\x1b[?1016l\x1b[?1003$p")
        assert term.encode(click) == b""
        assert term.input_state.mouse_tracking == 0
        assert term.input_state.mouse_encoding == encoding
        assert term.take_replies() == b"\x1b[?1003;2$y"
        assert (
            term.frame.input_state is not None
            and term.frame.input_state.mouse_tracking == 1003
        )
        term.feed(b"\x1b[?2026l\x1bc")


def test_literal_plus_chords_and_invalid_modifier_boundaries() -> None:
    """A literal plus can follow zero or more modifiers and survives CSI-u reporting."""
    term = vt.Terminal()
    term.feed(b"\x1b[>8u")
    for chord, mods, report in (
        ("+", (), b"\x1b[43u"),
        ("ctrl++", ("ctrl",), b"\x1b[43;5u"),
        ("alt++", ("alt",), b"\x1b[43;3u"),
        ("Ctrl+Alt++", ("ctrl", "alt"), b"\x1b[43;7u"),
    ):
        key = Key.parse(chord)
        assert key == Key("+", frozenset(mods)) and term.encode(key) == report
    for invalid in ("++", "ctrl+++", "ctrl++a", "other++"):
        with pytest.raises(ValueError, match="unknown key modifier"):
            Key.parse(invalid)


def test_pointer_filter_and_paste_preflight() -> None:
    """Two frontends can track separate drag histories on the same input state."""
    from libvt.input import MouseTracker, is_safe_paste

    term = vt.Terminal()
    left, right = MouseTracker(), MouseTracker()
    press = Mouse("press", (1, 2), "left")
    move = Mouse("move", (1, 2), 0)
    term.feed(b"\x1b[?1002;1006h")
    assert left.filter_event(press, state=term.input_state) is press
    assert left.filter_event(move, state=term.input_state) is None
    assert right.filter_event(move, state=term.input_state) is move
    assert term.encode(move) == term.encode(move) == b"\x1b[<32;3;2M"
    left.reset()
    assert left.filter_event(move, state=term.input_state) is move
    term.feed(b"\x1b[?1003h")
    assert left.filter_event(move, state=term.input_state) is move
    assert left.filter_event(move, state=term.input_state) is move
    assert is_safe_paste("A\t界") and is_safe_paste("A\t界", bracketed=False)
    assert is_safe_paste("A\r\nB") and not is_safe_paste("A\r\nB", bracketed=False)
    for code in (*range(9), 11, 12, *range(14, 32), *range(127, 160)):
        assert not is_safe_paste("a" + chr(code) + "b")


def test_logical_click_uses_live_mouse_modes() -> None:
    """One click encodes the reports allowed by the same live mouse mode."""
    term = vt.Terminal()
    click = Mouse("click", (2, 10), "left")
    assert term.encode(click) == b""
    with pytest.raises(ValueError, match="button"):
        Mouse("click", (2, 10))
    term.feed(b"\x1b[?9h")
    assert term.encode(click) == b"\x1b[M +#"
    term.feed(b"\x1b[?1000h")
    assert term.encode(click) == b"\x1b[M +#\x1b[M#+#"
    term.feed(b"\x1b[?1006h")
    assert term.encode(click) == b"\x1b[<0;11;3M\x1b[<0;11;3m"
    published = term.frame
    term.feed(b"\x1b[?2026h\x1b[?1000l")
    assert term.frame is published
    assert term.encode(click) == b""
    term.feed(b"\x1b[?1002;1016h")
    with pytest.raises(UnsupportedFeature, match="geometry"):
        term.encode(click)
    pixel = Mouse("click", (2, 10), "right", frozenset({"ctrl"}), (84, 40))
    assert term.encode(pixel) == b"\x1b[<18;84;40M\x1b[<18;84;40m"
    with pytest.raises(ValueError, match="button"):
        Mouse("click", (2, 10), "wheel_up")


def test_invalid_click_preserves_drag_history() -> None:
    """An invalid click cannot end an accepted drag on a standalone tracker."""
    from libvt.input import InputState, MouseTracker

    tracker = MouseTracker()
    state = InputState(mouse_tracking=1002)
    drag = Mouse("drag", (1, 2), "left")
    assert tracker.filter_event(drag, state=state) is drag
    for button in (None, True, False, -1, 3, 64, 65, "wheel_down"):
        with pytest.raises(ValueError, match="button"):
            tracker.filter_event(Mouse("click", (1, 2), button), state=state)
        assert tracker.filter_event(drag, state=state) is None
    click = Mouse("click", (1, 2), 0)
    assert tracker.filter_event(click, state=state) is click
    assert tracker.filter_event(drag, state=state) is drag


@pytest.mark.parametrize("tracking", [0, 9, 1000, 1002, 1003])
@pytest.mark.parametrize("encoding", [0, 1005, 1006, 1015, 1016])
def test_click_matches_independent_edges(tracking: int, encoding: int) -> None:
    """All coordinate encodings share button numbers, clipping and modifiers."""
    from libvt.input import InputState, KeyModifier, MouseButton, encode

    state = InputState(mouse_tracking=tracking, mouse_encoding=encoding)
    pixels = CellPixels(7, 13)
    position = (-1, 2015)
    mods: frozenset[KeyModifier] = frozenset({"shift", "ctrl", "alt"})
    buttons: tuple[MouseButton, ...] = ("left", "middle", "right")
    for number, button in enumerate(buttons):
        click = Mouse("click", position, number, mods)
        press = Mouse("press", position, button, mods)
        release = Mouse("release", position, button, mods)
        assert encode(click, state, cell_pixels=pixels) == encode(
            press, state, cell_pixels=pixels
        ) + encode(release, state, cell_pixels=pixels)
