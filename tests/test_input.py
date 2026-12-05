"""Tests for ``libvt.input`` mode-aware key, mouse, focus, and paste encoding."""

from __future__ import annotations

import pytest

import libvt
from libvt.config import ClipboardReadPolicy, Policy, Profile, ScreenBehavior
from libvt.exc import UnsafePasteError
from libvt.input import (
    FocusEvent,
    KeyAction,
    KeyEvent,
    KeyMod,
    KittyKeyboardFlags,
    MouseAction,
    MouseButton,
    MouseEvent,
    MouseTracker,
    PasteEvent,
    encode_input,
)
from libvt.modes import Mode, ModeState
from libvt.profiles import GHOSTTY_PROFILE, XTERM_PROFILE


def test_mouse_modes_follow_last_request() -> None:
    """Tracking and encoding change independently with each selection."""
    term = libvt.Terminal()
    click = MouseEvent(
        MouseButton.LEFT, MouseAction.PRESS, 1, 7, pixel_x=60, pixel_y=24
    )
    move = MouseEvent(MouseButton.NONE, MouseAction.MOVE, 1, 7)
    term.feed(b"\x1b[?1003;1016h")
    original = term.committed
    assert term.encode(click) == b"\x1b[<0;60;24M"
    assert term.encode(move) == b"\x1b[<35;60;24M"

    term.feed(b"\x1b[?2026h\x1b[?1000;1006h")
    assert term.encode(click) == b"\x1b[<0;8;2M"
    assert term.encode(move) == b""
    assert term.committed.modes == original.modes
    term.feed(b"\x1b[?1003$p\x1b[?1000$p\x1b[?1016$p\x1b[?1006$p")
    assert (
        term.drain_replies()
        == b"\x1b[?1003;2$y\x1b[?1000;1$y\x1b[?1016;2$y\x1b[?1006;1$y"
    )
    assert (
        Mode.MOUSE_ANY_EVENT in original.modes
        and Mode.MOUSE_SGR_PIXELS in original.modes
    )
    term.feed(b"\x1b[?2026l")
    assert Mode.MOUSE_VT200 in term.committed.modes
    assert Mode.MOUSE_SGR in term.committed.modes

    term.feed(b"\x1b[?1003;1016h")
    assert term.encode(click) == b"\x1b[<0;60;24M"
    assert term.encode(move) == b"\x1b[<35;60;24M"
    term.feed(b"\x1b[?1000l")
    assert term.encode(click) == b""
    term.feed(b"\x1b[?1000h\x1b[?1016l")
    assert term.encode(click) == b'\x1b[M ("'


@pytest.mark.parametrize(
    ("profile", "packet"),
    [(XTERM_PROFILE, b"\x1b[<0;8;2M"), (GHOSTTY_PROFILE, b'\x1b[M ("')],
)
def test_mouse_inactive_encoding_reset_by_profile(
    profile: Profile, packet: bytes
) -> None:
    """Preserve each host's reset behavior through RIS and direct mode changes."""
    term = libvt.Terminal(profile=profile)
    event = MouseEvent(MouseButton.LEFT, MouseAction.PRESS, 1, 7)
    for _ in range(2):
        term.feed(b"\x1b[?1000;1016;1006h")
        term.modes.set_mode(Mode.MOUSE_SGR_PIXELS, enabled=False)
        assert term.encode(event) == packet
        cloned = term.modes.clone()
        assert encode_input(event, modes=cloned) == packet
        term.feed(b"\x1bc")


def test_unsupported_pixel_mode_leaves_cell_encoding() -> None:
    """Keep SGR cells when the profile has no pixel geometry."""
    profile = Profile(
        input=GHOSTTY_PROFILE.input, screen=ScreenBehavior(cell_width_px=0)
    )
    term = libvt.Terminal(profile=profile)
    event = MouseEvent(MouseButton.LEFT, MouseAction.PRESS, 1, 7)
    term.feed(b"\x1b[?1000;1006;1016h\x1b[?1016l")
    assert term.encode(event) == b"\x1b[<0;8;2M"
    term.modes.set_mode(Mode.MOUSE_SGR_PIXELS, enabled=True)
    term.modes.set_mode(Mode.MOUSE_SGR_PIXELS, enabled=False)
    assert term.encode(event) == b"\x1b[<0;8;2M"


def test_standalone_mouse_mode_state_keeps_request_order() -> None:
    """Normalize an unordered state and honor subsequent requests."""
    modes = ModeState(
        {Mode.MOUSE_ANY_EVENT, Mode.MOUSE_VT200, Mode.MOUSE_SGR_PIXELS, Mode.MOUSE_SGR}
    )
    assert modes.enabled_modes() == {Mode.MOUSE_ANY_EVENT, Mode.MOUSE_SGR_PIXELS}
    modes.set_mode(Mode.MOUSE_BUTTON_EVENT, enabled=True)
    modes.set_mode(Mode.MOUSE_SGR, enabled=True)
    assert modes.enabled_modes() == {Mode.MOUSE_BUTTON_EVENT, Mode.MOUSE_SGR}
    event = MouseEvent(MouseButton.LEFT, MouseAction.MOVE, 1, 7)
    assert encode_input(event, modes=modes) == b"\x1b[<32;8;2M"


@pytest.mark.parametrize(
    ("chord", "modifiers", "wire"),
    [
        ("+", KeyMod.NONE, b"\x1b[43u"),
        ("ctrl++", KeyMod.CTRL, b"\x1b[43;5u"),
        ("alt++", KeyMod.ALT, b"\x1b[43;3u"),
        ("Ctrl+alt++", KeyMod.CTRL | KeyMod.ALT, b"\x1b[43;7u"),
    ],
)
def test_parse_literal_plus(chord: str, modifiers: KeyMod, wire: bytes) -> None:
    """A trailing plus is the key after any named modifiers."""
    term = libvt.Terminal()
    term.feed(b"\x1b[>8u")
    event = KeyEvent.parse(chord)
    assert event == KeyEvent("+", modifiers)
    assert term.encode(event) == wire


@pytest.mark.parametrize("chord", ["++", "ctrl+++", "ctrl++a", "other++"])
def test_parse_rejects_ambiguous_plus_chords(chord: str) -> None:
    """Extra separators and unknown modifier names still raise."""
    with pytest.raises(ValueError, match="unknown key modifier"):
        KeyEvent.parse(chord)


@pytest.mark.parametrize("flags", [1, 2, 3, 8, 31])
def test_kitty_f3_avoids_cursor_report(flags: int) -> None:
    """Use the Kitty F3 tilde form for presses, repeats and releases."""
    term = libvt.Terminal(rows=10, cols=40)
    assert term.encode(KeyEvent("f3")) == b"\x1bOR"
    assert term.encode(KeyEvent("f3", KeyMod.CTRL)) == b"\x1b[1;5R"
    term.feed(b"\x1b[1;5H\x1b[6n")
    assert term.drain_replies() == b"\x1b[1;5R"
    term.feed(f"\x1b[>{flags}u".encode("ascii"))
    assert term.encode(KeyEvent("f3")) == b"\x1b[13~"
    assert term.encode(KeyEvent("f3", KeyMod.CTRL)) == b"\x1b[13;5~"
    repeat = b"\x1b[13;5:2~" if flags & 2 else b"\x1b[13;5~"
    release = b"\x1b[13;5:3~" if flags & 2 else b""
    assert term.encode(KeyEvent("f3", KeyMod.CTRL, KeyAction.REPEAT)) == repeat
    assert term.encode(KeyEvent("f3", KeyMod.CTRL, KeyAction.RELEASE)) == release


@pytest.mark.parametrize(
    ("key", "code"), [("enter", 13), ("tab", 9), ("backspace", 127)]
)
def test_kitty_special_key_release_requires_report_all(key: str, code: int) -> None:
    """Enter, Tab and Backspace releases require report-all with any modifier."""
    term = libvt.Terminal()
    term.feed(b"\x1b[>3u")
    assert term.encode(KeyEvent(key, action=KeyAction.RELEASE)) == b""
    release = KeyEvent(key, KeyMod.CTRL, KeyAction.RELEASE)
    assert term.encode(release) == b""
    assert term.encode(KeyEvent(key, KeyMod.CTRL)) == f"\x1b[{code};5u".encode("ascii")
    assert term.encode(KeyEvent("escape", action=KeyAction.RELEASE)) == b"\x1b[27;1:3u"
    term.feed(b"\x1b[>31u")
    assert term.encode(release) == f"\x1b[{code};5:3u".encode("ascii")
    term.feed(b"\x1b[<u")
    assert term.encode(release) == b""


def test_classic_and_sgr_mouse_modifiers_by_tracking_mode() -> None:
    """Classic release reports retain modifiers and X10 reports button presses."""
    term = libvt.Terminal()
    press = MouseEvent(MouseButton.LEFT, MouseAction.PRESS, 1, 2, KeyMod.ALT)
    release = MouseEvent(MouseButton.LEFT, MouseAction.RELEASE, 1, 2, KeyMod.ALT)
    term.feed(b"\x1b[?1000h")
    assert term.encode(release) == b'\x1b[M+#"'
    term.feed(b"\x1b[?1006h")
    assert term.encode(release) == b"\x1b[<8;3;2m"
    term.feed(b"\x1b[?1006l\x1b[?9h")
    assert term.encode(press) == b'\x1b[M #"'
    assert term.encode(release) == b""


@pytest.mark.parametrize(
    ("encoding", "packets"),
    [
        (b"", (b'\x1b[M #"', b'\x1b[M!#"', b'\x1b[M"#"')),
        (b"\x1b[?1006h", (b"\x1b[<0;3;2M", b"\x1b[<1;3;2M", b"\x1b[<2;3;2M")),
    ],
)
def test_x10_reports_primary_button_presses_only(
    encoding: bytes, packets: tuple[bytes, ...]
) -> None:
    """X10 selects events before choosing the coordinate format."""
    term = libvt.Terminal()
    term.feed(b"\x1b[?9h" + encoding)
    for modifiers in (KeyMod.NONE, KeyMod.ALT):
        for button in (MouseButton.WHEEL_UP, MouseButton.WHEEL_DOWN, MouseButton.NONE):
            assert (
                term.encode(MouseEvent(button, MouseAction.PRESS, 1, 2, modifiers))
                == b""
            )
        for button, packet in zip(
            (MouseButton.LEFT, MouseButton.MIDDLE, MouseButton.RIGHT),
            packets,
            strict=True,
        ):
            assert (
                term.encode(MouseEvent(button, MouseAction.PRESS, 1, 2, modifiers))
                == packet
            )
            assert (
                term.encode(MouseEvent(button, MouseAction.RELEASE, 1, 2, modifiers))
                == b""
            )
            assert (
                term.encode(MouseEvent(button, MouseAction.MOVE, 1, 2, modifiers))
                == b""
            )

    term.feed(b"\x1b[?1000;1006h")
    assert (
        term.encode(MouseEvent(MouseButton.WHEEL_UP, MouseAction.PRESS, 1, 2))
        == b"\x1b[<64;3;2M"
    )
    assert (
        term.encode(
            MouseEvent(MouseButton.WHEEL_DOWN, MouseAction.PRESS, 1, 2, KeyMod.ALT)
        )
        == b"\x1b[<73;3;2M"
    )


def test_kitty_keyboard_stack_mouse_sgr_and_focus_encoding() -> None:
    """``KittyKeyboardStack`` isolates ``CSI u`` from ``SCORC`` and encodes input."""
    term = libvt.Terminal(rows=4, cols=20)
    term.feed(b"\x1b[2;4H\x1b[s\x1b[>1u\x1b[1;1H\x1b[u\x1b[?u")
    assert (term.cursor.row, term.cursor.col) == (1, 3)
    assert term.kitty_keyboard_flags == KittyKeyboardFlags.DISAMBIGUATE
    assert term.drain_replies() == b"\x1b[?1u"

    assert term.encode(KeyEvent.parse("escape")) == b"\x1b[27u"
    assert term.encode(KeyEvent.parse("ctrl+a")) == b"\x1b[97;5u"

    term.feed(b"\x1b[<1u\x1b[?1h")
    assert term.encode(KeyEvent.parse("up")) == b"\x1bOA"

    term.feed(b"\x1b[?1000;1006;1004h")
    click = MouseEvent(
        row=2,
        col=4,
        button=MouseButton.LEFT,
        action=MouseAction.PRESS,
        modifiers=KeyMod.SHIFT,
    )
    assert term.encode(click) == b"\x1b[<4;5;3M"
    assert term.encode(FocusEvent(focused=True)) == b"\x1b[I"


def test_paste_event_fail_closed_and_sanitizer() -> None:
    r"""``PasteEvent`` blocks nested ``\x1b[201~`` bypasses and unbracketed newlines."""
    term = libvt.Terminal(rows=4, cols=20)
    with pytest.raises(UnsafePasteError):
        term.encode(PasteEvent("ls\nrm -rf /"))
    assert (
        term.encode(PasteEvent("line1\nline2", allow_unbracketed_newlines=True))
        == b"line1\nline2"
    )

    term.feed(b"\x1b[?2004h")
    assert term.encode(PasteEvent("hello\nworld")) == b"\x1b[200~hello\nworld\x1b[201~"

    with pytest.raises(UnsafePasteError):
        term.encode(PasteEvent("safe\x1b[20\x1b[201~1~;evil\n"))

    sanitized = term.encode(PasteEvent("hi\x1b[20\x1b[201~1~", sanitize=True))
    assert sanitized == b"\x1b[200~hi[20[201~1~\x1b[201~"
    assert Policy().clipboard_read == ClipboardReadPolicy.IGNORE
    assert not hasattr(Policy(), "allow_checksum_report")
    assert Policy().allow_passthrough is False


def test_xtmodkeys_alternate_scroll_1007_and_sgr_pixel_1016() -> None:
    """``XTMODKEYS``, ``?1007`` wheel-to-arrow, and ``?1016`` pixel clamping."""
    term = libvt.Terminal(rows=4, cols=20)
    term.feed(b"\x1b[?4m\x1b[>4;2m\x1b[?4m")
    assert term.modify_other_keys == 2
    assert term.drain_replies() == b"\x1b[>4;0m\x1b[>4;2m"

    assert term.encode(KeyEvent.parse("a")) == b"a"
    assert term.encode(KeyEvent.parse("A")) == b"A"
    assert term.encode(KeyEvent.parse("shift+a")) == b"\x1b[27;2;65~"
    assert term.encode(KeyEvent.parse("alt+a")) == b"\x1b[27;3;97~"
    assert term.encode(KeyEvent.parse("alt+shift+a")) == b"\x1b[27;4;65~"
    assert term.encode(KeyEvent.parse("ctrl+a")) == b"\x1b[27;5;97~"
    assert term.encode(KeyEvent.parse("ctrl+shift+a")) == b"\x1b[27;6;65~"
    assert term.encode(KeyEvent.parse("ctrl+;")) == b"\x1b[27;5;59~"
    assert term.encode(KeyEvent.parse("shift+ ")) == b"\x1b[27;2;32~"
    assert term.encode(KeyEvent.parse("shift+tab")) == b"\x1b[27;2;9~"
    assert term.encode(KeyEvent.parse("shift+enter")) == b"\x1b[27;2;13~"
    assert term.encode(KeyEvent.parse("ctrl+enter")) == b"\x1b[27;5;13~"
    assert term.encode(KeyEvent.parse("ctrl+é")) == b"\x1b[27;5;233~"
    assert term.encode(KeyEvent.parse("alt+é")) == b"\x1b[27;3;233~"
    assert term.encode(KeyEvent.parse("ctrl+\u0130")) == b"\x1b[27;5;304~"
    assert term.encode(KeyEvent.parse("ctrl+\u212a")) == b"\x1b[27;5;8490~"

    # Kitty keyboard protocol takes precedence over modifyOtherKeys while active.
    term.feed(b"\x1b[>1u")
    assert term.encode(KeyEvent.parse("ctrl+a")) == b"\x1b[97;5u"
    assert term.encode(KeyEvent.parse("shift+a")) == b"A"
    term.feed(b"\x1b[<1u")

    # Level 1 keeps C0/ESC for Ctrl+a / Alt+a / Shift+Tab while encoding ambiguous keys.
    term.feed(b"\x1b[>4;1m")
    assert term.modify_other_keys == 1
    assert term.encode(KeyEvent.parse("shift+a")) == b"A"
    assert term.encode(KeyEvent.parse("alt+a")) == b"\x1ba"
    assert term.encode(KeyEvent.parse("alt+shift+a")) == b"\x1bA"
    assert term.encode(KeyEvent.parse("ctrl+a")) == b"\x01"
    assert term.encode(KeyEvent.parse("shift+tab")) == b"\x1b[Z"
    assert term.encode(KeyEvent.parse("ctrl+;")) == b"\x1b[27;5;59~"
    assert term.encode(KeyEvent.parse("shift+enter")) == b"\x1b[27;2;13~"
    assert term.encode(KeyEvent.parse("ctrl+é")) == b"\x1b[27;5;233~"
    assert term.encode(KeyEvent.parse("alt+é")) == b"\x1b" + "é".encode()
    assert term.encode(KeyEvent.parse("ctrl+\u0130")) == b"\x1b[27;5;304~"
    assert term.encode(KeyEvent.parse("ctrl+\u212a")) == b"\x1b[27;5;8490~"

    # CSI > 4 m, CSI > m, CSI > 4 n, DECSTR, and RIS reset modify_other_keys to 0.
    term.feed(b"\x1b[>4m")
    assert term.modify_other_keys == 0
    assert term.encode(KeyEvent.parse("shift+a")) == b"A"
    assert term.encode(KeyEvent.parse("alt+shift+a")) == b"\x1bA"
    assert term.encode(KeyEvent.parse("ctrl+\u0130")) == "\u0130".encode()
    assert term.encode(KeyEvent.parse("ctrl+\u212a")) == "\u212a".encode()
    term.feed(b"\x1b[>4;2m\x1b[>m")
    assert term.modify_other_keys == 0
    term.feed(b"\x1b[>4;2m\x1bc")
    assert term.modify_other_keys == 0
    term.feed(b"\x1b[>4;2m\x1b[>4n\x1b[?4m\x1b[>4;2m\x1b[!p\x1b[?4m")
    assert term.modify_other_keys == 0
    assert term.drain_replies() == b"\x1b[>4;0m\x1b[>4;0m"

    # ?1007 alternate scroll: default enabled on alt screen when mouse tracking is off.
    wheel_up = MouseEvent(
        button=MouseButton.WHEEL_UP,
        action=MouseAction.PRESS,
        row=1,
        col=2,
    )
    wheel_dn = MouseEvent(
        button=MouseButton.WHEEL_DOWN,
        action=MouseAction.PRESS,
        row=1,
        col=2,
    )
    assert term.encode(wheel_up) == b""
    term.feed(b"\x1b[?1007$p\x1b[?1049h")
    assert term.drain_replies() == b"\x1b[?1007;1$y"
    assert term.encode(wheel_up) == b"\x1b[A"
    assert term.encode(wheel_dn) == b"\x1b[B"
    term.feed(b"\x1b[?1h")
    assert term.encode(wheel_up) == b"\x1bOA"
    term.feed(b"\x1b[?1007l")
    assert term.encode(wheel_up) == b""
    term.feed(b"\x1b[?1007h\x1b[?1l\x1b[?1049l")

    # ?1016 SGR-Pixel mouse: derives default cell-center pixels & clamps negatives.
    term.feed(b"\x1b[?1000;1016h")
    auto_px = MouseEvent(
        button=MouseButton.LEFT,
        action=MouseAction.PRESS,
        row=2,
        col=3,
    )
    assert term.encode(auto_px) == b"\x1b[<0;28;40M"
    neg_px = MouseEvent(
        button=MouseButton.LEFT,
        action=MouseAction.PRESS,
        row=0,
        col=0,
        pixel_x=-5,
        pixel_y=-12,
    )
    assert term.encode(neg_px) == b"\x1b[<0;0;0M"
    exp_rel = MouseEvent(
        button=MouseButton.RIGHT,
        action=MouseAction.RELEASE,
        row=0,
        col=0,
        pixel_x=10,
        pixel_y=20,
    )
    assert term.encode(exp_rel) == b"\x1b[<2;10;20m"
    partial_x = MouseEvent(
        button=MouseButton.LEFT,
        action=MouseAction.PRESS,
        row=2,
        col=3,
        pixel_x=10,
    )
    partial_y = MouseEvent(
        button=MouseButton.LEFT,
        action=MouseAction.PRESS,
        row=2,
        col=3,
        pixel_y=20,
    )
    assert term.encode(partial_x) == b"\x1b[<0;10;40M"
    assert term.encode(partial_y) == b"\x1b[<0;28;20M"

    # Standalone encode_input(..., active_is_alt=None) infers ?1049 from ModeState.
    alt_modes = ModeState()
    alt_modes.set_mode(Mode.ALT_SCREEN, enabled=True)
    assert encode_input(wheel_up, modes=alt_modes) == b"\x1b[A"

    # Per-screen XTMODKEYS isolation across ?1049h and zero-pixel ?1016 gating.
    strict_t = libvt.Terminal(
        rows=4,
        cols=10,
        profile=libvt.Profile(
            screen=ScreenBehavior(cell_width_px=0, cell_height_px=0),
        ),
        policy=Policy(strict=True),
    )
    strict_t.feed(b"\x1b[>1;2m\x1b[>4;2m\x1b[?1049h")
    assert strict_t.modify_other_keys == 0
    strict_t.feed(b"\x1b[>2n\x1b[?1049l")
    assert strict_t.modify_other_keys == 2
    strict_t.feed(b"\x1b[?1016$p\x1b[?1000;1006;1016h")
    assert strict_t.drain_replies() == b"\x1b[?1016;0$y"
    assert strict_t.encode(auto_px) == b"\x1b[<0;4;3M"


def test_xtsave_xtrestore_decarm_8_decnkm_66_decbkm_67_and_mouse_tracker() -> None:
    """``XTSAVE``/``XTRESTORE``, ``?8``/``?66``/``?67``, and ``MouseTracker``."""
    term = libvt.Terminal(rows=4, cols=16, policy=Policy(strict=True))

    # ?8 (AUTO_REPEAT) default-enabled; ?8l drops repeats unless Kitty event types on.
    rep_a = KeyEvent(key="a", action=KeyAction.REPEAT)
    assert term.modes.is_set(Mode.AUTO_REPEAT) is True
    assert term.encode(rep_a) == b"a"
    term.feed(b"\x1b[?8l")
    assert term.encode(rep_a) == b""
    term.feed(b"\x1b[>3u")
    assert term.encode(rep_a) == b"\x1b[97;1:2u"
    term.feed(b"\x1b[<1u\x1b[?8h")
    assert term.encode(rep_a) == b"a"

    # ?66 (APPLICATION_KEYPAD) via ESC = / ESC > and ?66h / ?66l.
    assert term.encode(KeyEvent(key="kp_5")) == b"5"
    assert term.encode(KeyEvent(key="kp_enter")) == b"\r"
    term.feed(b"\x1b=")
    assert term.modes.is_set(Mode.APPLICATION_KEYPAD) is True
    assert term.encode(KeyEvent(key="kp_5")) == b"\x1bOu"
    assert term.encode(KeyEvent(key="kp_enter")) == b"\x1bOM"
    term.feed(b"\x1b>")
    assert term.modes.is_set(Mode.APPLICATION_KEYPAD) is False
    assert term.encode(KeyEvent(key="kp_5")) == b"5"

    # Under >2u (REPORT_EVENT_TYPES alone), keypad & char RELEASE emit CSI u,
    # while unmodified Enter/Tab/Backspace suppress RELEASE unless >8u is set.
    term.feed(b"\x1b[>2u")
    assert (
        term.encode(KeyEvent(key="kp_5", action=KeyAction.RELEASE))
        == b"\x1b[57404;1:3u"
    )
    assert term.encode(KeyEvent(key="a", action=KeyAction.RELEASE)) == b"\x1b[97;1:3u"
    assert term.encode(KeyEvent(key="enter", action=KeyAction.RELEASE)) == b""
    assert (
        term.encode(KeyEvent(key="escape", action=KeyAction.RELEASE)) == b"\x1b[27;1:3u"
    )
    term.feed(b"\x1b[<1u")

    # ?67 (BACKARROW_IS_BS): ?67l -> 0x7f (Ctrl -> 0x08), ?67h -> 0x08 (Ctrl -> 0x7f).
    assert term.encode(KeyEvent.parse("backspace")) == b"\x7f"
    assert term.encode(KeyEvent.parse("ctrl+backspace")) == b"\x08"
    term.feed(b"\x1b[?67h")
    assert term.encode(KeyEvent.parse("backspace")) == b"\x08"
    assert term.encode(KeyEvent.parse("ctrl+backspace")) == b"\x7f"
    assert term.encode(KeyEvent.parse("alt+backspace")) == b"\x1b\x08"
    term.feed(b"\x1b[>8u")
    assert term.encode(KeyEvent.parse("backspace")) == b"\x1b[127u"
    term.feed(b"\x1b[<1u")

    # XTSAVE (CSI ? Pm s) & XTRESTORE (CSI ? Pm r) across ?25, ?66, ?67, ?2004, ?1049.
    term.feed(b"PRIM\x1b[?25;66;67;2004;1049s")
    term.feed(b"\x1b[?25l\x1b[?66h\x1b[?67l\x1b[?2004h\x1b[?1049hALT")
    assert term.screens.active_is_alt is True
    assert term.cursor.visible is False
    assert term.modes.is_set(Mode.APPLICATION_KEYPAD) is True
    assert term.modes.is_set(Mode.BACKARROW_IS_BS) is False
    term.feed(b"\x1b[?25;66;67;2004;1049r")
    assert term.screens.active_is_alt is False
    assert term.text == "PRIM"
    assert term.cursor.visible is True
    assert term.modes.is_set(Mode.APPLICATION_KEYPAD) is False
    assert term.modes.is_set(Mode.BACKARROW_IS_BS) is True
    assert term.modes.is_set(Mode.BRACKETED_PASTE) is False

    # Empty-param CSI ? s / CSI ? r preserves cursor (no spurious DECOM home),
    # keeps active ?47/?1049 alt screen intact, ignores transient ?2026, and
    # survives DECSTR (CSI ! p) while clearing on RIS (ESC c).
    term.feed(b"\x1b[2;5H\x1b[?s\x1b[?8l\x1b[?2004h\x1b[!p\x1b[?r")
    assert (term.cursor.row, term.cursor.col) == (1, 4)
    assert term.modes.is_set(Mode.AUTO_REPEAT) is True
    assert term.modes.is_set(Mode.BRACKETED_PASTE) is False

    alt_t = libvt.Terminal(rows=3, cols=12, policy=Policy(strict=True))
    alt_t.feed(b"\x1b[?1049h\x1b[2;3HTUI\x1b[?2026h\x1b[?s\x1b[?2026l\x1b[?r")
    assert alt_t.screens.active_is_alt is True
    assert alt_t.synchronized is False
    assert alt_t[1].text == "  TUI"
    assert (alt_t.cursor.row, alt_t.cursor.col) == (1, 5)
    # Cross-code alt save (?47s while in ?1049h) records active_is_alt=True:
    alt_t.feed(b"\x1b[?47s\x1b[?1049l\x1b[?47r")
    assert alt_t.screens.active_is_alt is True
    # RIS clears saved private modes:
    alt_t.feed(b"\x1bc\x1b[?47r")
    assert alt_t.screens.active_is_alt is False

    # MouseTracker deduplicates same-cell ?1002 drags while Terminal.encode stays pure.
    term.feed(b"\x1b[?1002;1006h")
    tracker = MouseTracker()
    press = MouseEvent(button=MouseButton.LEFT, action=MouseAction.PRESS, row=1, col=2)
    drag_same = MouseEvent(
        button=MouseButton.LEFT,
        action=MouseAction.MOVE,
        row=1,
        col=2,
    )
    drag_next = MouseEvent(
        button=MouseButton.LEFT,
        action=MouseAction.MOVE,
        row=1,
        col=3,
    )
    release = MouseEvent(
        button=MouseButton.LEFT,
        action=MouseAction.RELEASE,
        row=1,
        col=3,
    )
    # Pure Terminal.encode never mutates drag state on repeated calls:
    assert term.encode(drag_same) == b"\x1b[<32;3;2M"
    assert term.encode(drag_same) == b"\x1b[<32;3;2M"

    assert tracker.filter_event(press, modes=term.modes) == press
    assert tracker.filter_event(drag_same, modes=term.modes) is None
    # Modifier or button changes within the same cell under ?1002 pass through:
    drag_shift = MouseEvent(
        button=MouseButton.LEFT,
        action=MouseAction.MOVE,
        row=1,
        col=2,
        modifiers=KeyMod.SHIFT,
    )
    assert tracker.filter_event(drag_shift, modes=term.modes) == drag_shift
    assert tracker.filter_event(drag_shift, modes=term.modes) is None
    assert tracker.filter_event(drag_next, modes=term.modes) == drag_next
    assert tracker.filter_event(drag_next, modes=term.modes) is None
    assert tracker.filter_event(release, modes=term.modes) == release
    # PRESS while mouse tracking is disabled does not poison subsequent ?1002 drags:
    off_modes = ModeState()
    assert tracker.filter_event(press, modes=off_modes) == press
    assert tracker.filter_event(drag_same, modes=term.modes) == drag_same
    # Under ?1003 any-event tracking, same-cell motion is not suppressed:
    term.feed(b"\x1b[?1003h")
    assert tracker.filter_event(drag_next, modes=term.modes) == drag_next
    assert tracker.filter_event(drag_next, modes=term.modes) == drag_next


def test_kitty_report_alternate_keys_and_associated_text() -> None:
    """``REPORT_ALTERNATE_KEYS`` (``4``) and ``REPORT_ASSOCIATED_TEXT`` (``16``)."""
    assert (
        int(KittyKeyboardFlags.DISAMBIGUATE),
        int(KittyKeyboardFlags.REPORT_EVENT_TYPES),
        int(KittyKeyboardFlags.REPORT_ALTERNATE_KEYS),
        int(KittyKeyboardFlags.REPORT_ALL_KEYS),
        int(KittyKeyboardFlags.REPORT_ASSOCIATED_TEXT),
    ) == (1, 2, 4, 8, 16)

    term = libvt.Terminal(rows=4, cols=20)
    # Standalone >4u or >16u never promotes legacy keys to CSI u without 1 or 8:
    for standalone_flag in (b"\x1b[>4u", b"\x1b[>16u"):
        term.feed(standalone_flag)
        assert term.encode(KeyEvent.parse("ctrl+a")) == b"\x01"
        assert term.encode(KeyEvent.parse("a")) == b"a"
        assert term.encode(KeyEvent.parse("shift+1")) == b"!"
        term.feed(b"\x1b[<1u")

    # DISAMBIGUATE | REPORT_ALTERNATE_KEYS (1 | 4 = 5):
    term.feed(b"\x1b[>5u")
    assert term.encode(KeyEvent.parse("ctrl+shift+a")) == b"\x1b[97:65;6u"
    assert term.encode(KeyEvent.parse("ctrl+shift+1")) == b"\x1b[49:33;6u"
    assert term.encode(KeyEvent.parse("shift+1")) == b"!"
    assert (
        term.encode(KeyEvent("a", modifiers=KeyMod.CTRL, shifted_key="A"))
        == b"\x1b[97;5u"
    )
    # Non-Latin layout key with base_key only (::base) and shifted+base (:shifted:base):
    cyr_ctrl = KeyEvent(key="\u0441", modifiers=KeyMod.CTRL, base_key="c")
    assert term.encode(cyr_ctrl) == b"\x1b[1089::99;5u"
    cyr_cs = KeyEvent(
        key="\u0441",
        modifiers=KeyMod.CTRL | KeyMod.SHIFT,
        shifted_key="\u0421",
        base_key="c",
    )
    assert term.encode(cyr_cs) == b"\x1b[1089:1057:99;6u"
    term.feed(b"\x1b[<1u")

    # All 5 flags (31): associated text on PRESS/REPEAT, omitted on RELEASE & controls.
    term.feed(b"\x1b[>31u")
    assert term.encode(KeyEvent.parse("a")) == b"\x1b[97;;97u"
    assert term.encode(KeyEvent.parse("shift+j")) == b"\x1b[106:74;2;74u"
    assert term.encode(KeyEvent.parse("shift+1")) == b"\x1b[49:33;2;33u"
    assert (
        term.encode(KeyEvent.parse("shift+j", action=KeyAction.RELEASE))
        == b"\x1b[106:74;2:3u"
    )
    assert (
        term.encode(KeyEvent.parse("a", action=KeyAction.REPEAT)) == b"\x1b[97;1:2;97u"
    )
    assert term.encode(KeyEvent(key="kp_1")) == b"\x1b[57400;;49u"
    assert term.encode(KeyEvent.parse("enter")) == b"\x1b[13u"
    assert term.encode(KeyEvent.parse("up")) == b"\x1b[A"
    assert term.encode(KeyEvent.parse("up", action=KeyAction.RELEASE)) == b"\x1b[1;1:3A"
    assert term.encode(KeyEvent.parse("delete")) == b"\x1b[3~"
    assert term.encode(KeyEvent.parse("ctrl+a")) == b"\x1b[97;5u"
    # Multi-codepoint IME/composed text strips C0, DEL, C1, and lone surrogates:
    composed = KeyEvent(
        key="e",
        modifiers=KeyMod.ALT,
        text="é\x07\x7f\x9b\ud800!",
        shifted_key="\ud800",
    )
    assert term.encode(composed) == b"\x1b[101;3;233:33u"

    with pytest.raises(ValueError, match="single character"):
        KeyEvent(key="a", shifted_key="ab")


def test_extended_function_keys_and_modifier_only_keys() -> None:
    """Encode ``f13``-``f35`` and left/right modifier keys in Kitty and legacy modes."""
    term = libvt.Terminal(rows=4, cols=20)

    expected_legacy = {
        "f13": 25,
        "f14": 26,
        "f15": 28,
        "f16": 29,
        "f17": 31,
        "f18": 32,
        "f19": 33,
        "f20": 34,
        **{f"f{n}": 42 + (n - 21) for n in range(21, 36)},
    }
    expected_kitty_fkeys = {f"f{n}": 57376 + (n - 13) for n in range(13, 36)}
    expected_modifiers = {
        "shift_left": 57441,
        "ctrl_left": 57442,
        "alt_left": 57443,
        "super_left": 57444,
        "hyper_left": 57445,
        "meta_left": 57446,
        "shift_right": 57447,
        "ctrl_right": 57448,
        "alt_right": 57449,
        "super_right": 57450,
        "hyper_right": 57451,
        "meta_right": 57452,
    }

    # Legacy mode: F13-F35 emit xterm tilde CSI; modifiers emit b"".
    for name, tilde in expected_legacy.items():
        assert term.encode(KeyEvent(name)) == f"\x1b[{tilde}~".encode("ascii")
        assert term.encode(KeyEvent.parse(f"ctrl+{name}")) == f"\x1b[{tilde};5~".encode(
            "ascii"
        )
        assert term.encode(KeyEvent(name, action=KeyAction.RELEASE)) == b""

    for name in expected_modifiers:
        assert term.encode(KeyEvent(name)) == b""
        assert term.encode(KeyEvent.parse(f"ctrl+{name}")) == b""
        assert term.encode(KeyEvent(name, action=KeyAction.RELEASE)) == b""

    # XTMODKEYS level 2 leaves legacy F13-F35 and silent modifier keys untouched.
    term.feed(b"\x1b[>4;2m")
    assert term.modify_other_keys == 2
    assert term.encode(KeyEvent("f13")) == b"\x1b[25~"
    assert term.encode(KeyEvent.parse("ctrl+f13")) == b"\x1b[25;5~"
    assert term.encode(KeyEvent.parse("ctrl+f21")) == b"\x1b[42;5~"
    assert term.encode(KeyEvent("shift_left")) == b""
    assert term.encode(KeyEvent.parse("ctrl+shift_left")) == b""
    term.feed(b"\x1b[>4m")

    # Standalone flags 4/16 keep legacy F13-F35 (no assoc text) and silent modifiers.
    for standalone in (b"\x1b[>4u", b"\x1b[>16u"):
        term.feed(standalone)
        assert term.encode(KeyEvent("f13")) == b"\x1b[25~"
        assert term.encode(KeyEvent("f13", text="x")) == b"\x1b[25~"
        assert term.encode(KeyEvent("shift_left")) == b""
        term.feed(b"\x1b[<1u")

    # DISAMBIGUATE (1) and REPORT_EVENT_TYPES (2) encode F13-F35 as Kitty CSI u
    # while keeping modifier-only keys silent until REPORT_ALL_KEYS (8) is active.
    term.feed(b"\x1b[>1u")
    assert term.encode(KeyEvent("f13")) == b"\x1b[57376u"
    assert term.encode(KeyEvent("F35")) == b"\x1b[57398u"
    assert term.encode(KeyEvent.parse("ctrl+f13")) == b"\x1b[57376;5u"
    assert term.encode(KeyEvent("shift_left")) == b""
    term.feed(b"\x1b[<1u")

    term.feed(b"\x1b[>2u")
    assert term.encode(KeyEvent("f13")) == b"\x1b[57376u"
    assert term.encode(KeyEvent("f13", action=KeyAction.REPEAT)) == b"\x1b[57376;1:2u"
    assert term.encode(KeyEvent("f13", action=KeyAction.RELEASE)) == b"\x1b[57376;1:3u"
    assert term.encode(KeyEvent("shift_left", action=KeyAction.RELEASE)) == b""
    term.feed(b"\x1b[<1u")

    # REPORT_ALL_KEYS (8): all 12 left/right modifiers and F13-F35 emit Kitty CSI u.
    term.feed(b"\x1b[>8u")
    for name, cp in expected_kitty_fkeys.items():
        assert term.encode(KeyEvent(name)) == f"\x1b[{cp}u".encode("ascii")
    for name, cp in expected_modifiers.items():
        assert term.encode(KeyEvent(name)) == f"\x1b[{cp}u".encode("ascii")
        assert term.encode(KeyEvent(name.upper())) == f"\x1b[{cp}u".encode("ascii")
        assert term.encode(KeyEvent(name, action=KeyAction.RELEASE)) == b""
    assert (
        term.encode(KeyEvent("shift_left", modifiers=KeyMod.SHIFT)) == b"\x1b[57441;2u"
    )
    assert term.encode(KeyEvent.parse("ctrl+shift_left")) == b"\x1b[57441;5u"
    # AUTO_REPEAT off suppresses modifier/F13 repeat when REPORT_EVENT_TYPES is off.
    term.feed(b"\x1b[?8l")
    assert term.encode(KeyEvent("shift_left", action=KeyAction.REPEAT)) == b""
    assert term.encode(KeyEvent("f13", action=KeyAction.REPEAT)) == b""
    term.feed(b"\x1b[?8h\x1b[<1u")

    # All flags (31): event types on modifiers/F13; no associated text on modifiers.
    term.feed(b"\x1b[>31u")
    assert (
        term.encode(KeyEvent("shift_left", action=KeyAction.PRESS, text="x"))
        == b"\x1b[57441u"
    )
    assert (
        term.encode(
            KeyEvent(
                "ctrl_right",
                modifiers=KeyMod.CTRL | KeyMod.SHIFT,
                action=KeyAction.RELEASE,
            )
        )
        == b"\x1b[57448;6:3u"
    )
    assert (
        term.encode(KeyEvent("alt_left", action=KeyAction.REPEAT)) == b"\x1b[57443;1:2u"
    )
    assert (
        term.encode(KeyEvent("f13", action=KeyAction.PRESS, text="x"))
        == b"\x1b[57376;;120u"
    )
    assert (
        term.encode(KeyEvent("f13", action=KeyAction.RELEASE, text="x"))
        == b"\x1b[57376;1:3u"
    )
    # Functional and modifier keys omit alternate-key subparameters under flag 4.
    assert (
        term.encode(
            KeyEvent("f13", modifiers=KeyMod.SHIFT, shifted_key="X", base_key="x")
        )
        == b"\x1b[57376;2u"
    )
    assert (
        term.encode(
            KeyEvent(
                "shift_left", modifiers=KeyMod.SHIFT, shifted_key="X", base_key="x"
            )
        )
        == b"\x1b[57441;2u"
    )

    # Direct encode_input() matches Terminal.encode().
    assert (
        encode_input(
            KeyEvent("meta_right"),
            modes=term.modes,
            kitty_flags=KittyKeyboardFlags.REPORT_ALL_KEYS,
        )
        == b"\x1b[57452u"
    )

    # Out-of-range function keys and non-canonical modifiers raise ValueError.
    for invalid in ("f0", "f36", "shift", "ctrl", "left_shift", "shift_center"):
        with pytest.raises(ValueError, match="unsupported key identifier"):
            term.encode(KeyEvent(invalid))


def test_is_safe_paste_controls_and_newlines() -> None:
    """``is_safe_paste`` enforces C0/C1/ESC/DEL/NUL and bracketed newline rules."""
    from libvt.input import is_safe_paste

    assert is_safe_paste("hello\tworld 界", bracketed=False) is True
    assert is_safe_paste("hello\tworld 界", bracketed=True) is True
    assert is_safe_paste("line1\nline2\r", bracketed=True) is True
    assert is_safe_paste("line1\nline2", bracketed=False) is False
    assert is_safe_paste("line1\rline2", bracketed=False) is False
    for unsafe in ("\x00", "\x03", "\x1b", "\x7f", "\x80", "\x9b", "\x9f"):
        assert is_safe_paste(f"a{unsafe}b", bracketed=True) is False
        assert is_safe_paste(f"a{unsafe}b", bracketed=False) is False
