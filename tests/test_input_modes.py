"""Keyboard, mouse, focus and paste encoding follow the negotiated terminal modes."""

from __future__ import annotations

import pytest

import libvt as vt
from libvt.errors import UnsafePasteError
from libvt.input import Focus, Key, KeyModifier, Mouse, Paste

CTRL: frozenset[KeyModifier] = frozenset({"ctrl"})
type Step = tuple[bytes, tuple[tuple[Key, bytes], ...]]

# xterm tilde codes for F13 to F35, then the Kitty private-use key numbers.
LEGACY_TILDE = (25, 26, 28, 29, 31, 32, 33, 34, *range(42, 57))
SIDES = ("left", "right")
MODIFIER_KEYS = tuple(
    f"{name}_{side}"
    for side in SIDES
    for name in ("shift", "ctrl", "alt", "super", "hyper", "meta")
)


def push(flags: int) -> bytes:
    """Replace the top keyboard mode with the given Kitty flags."""
    return f"\x1b[<u\x1b[>{flags}u".encode()


def f3_steps() -> tuple[Step, ...]:
    """F3 uses the tilde form, so it cannot be mistaken for a cursor report."""
    steps: list[Step] = [
        (b"", ((Key("f3"), b"\x1bOR"), (Key("f3", CTRL), b"\x1b[1;5R")))
    ]
    for flags in (1, 2, 3, 8, 31):
        typed = bool(flags & 2)
        repeat = Key("f3", CTRL, "repeat")
        release = Key("f3", CTRL, "release")
        steps.append(
            (
                push(flags),
                (
                    (Key("f3"), b"\x1b[13~"),
                    (Key("f3", CTRL), b"\x1b[13;5~"),
                    (repeat, b"\x1b[13;5:2~" if typed else b"\x1b[13;5~"),
                    (release, b"\x1b[13;5:3~" if typed else b""),
                ),
            )
        )
    return tuple(steps)


def extended_steps() -> tuple[Step, ...]:
    """F13 to F35 are tilde keys in legacy mode and private-use keys in Kitty mode."""
    names = [f"f{n}" for n in range(13, 36)]
    legacy = tuple(
        row
        for name, code in zip(names, LEGACY_TILDE, strict=True)
        for row in (
            (Key(name), f"\x1b[{code}~".encode()),
            (Key(name, CTRL), f"\x1b[{code};5~".encode()),
            (Key(name, action="release"), b""),
        )
    )
    kitty = tuple(
        (Key(name), f"\x1b[{57376 + i}u".encode()) for i, name in enumerate(names)
    )
    typed = (
        (Key("f13", action="repeat"), b"\x1b[57376;1:2u"),
        (Key("f13", action="release"), b"\x1b[57376;1:3u"),
    )
    return (
        (b"", legacy),
        (push(1), kitty),
        (push(2), typed),
        (push(8), kitty),
    )


def modifier_steps() -> tuple[Step, ...]:
    """Left and right modifier keys are silent until report-all-keys is on."""
    silent = ((Key("shift_left"), b""), (Key.parse("ctrl+shift_left"), b""))
    codes = tuple(
        (Key(name.upper()), f"\x1b[{57441 + i}u".encode())
        for i, name in enumerate(MODIFIER_KEYS)
    )
    return (
        (b"", (*silent, (Key("shift_left", action="release"), b""))),
        (push(1), silent),
        (push(2), (*silent, (Key("shift_left", action="release"), b""))),
        (
            push(8),
            (
                *codes,
                (Key("shift_left", action="release"), b""),
                (Key("shift_left", frozenset({"shift"})), b"\x1b[57441;2u"),
                (Key.parse("ctrl+shift_left"), b"\x1b[57441;5u"),
            ),
        ),
        (
            push(31),
            (
                (Key("shift_left", text="x"), b"\x1b[57441u"),
                (Key("alt_left", action="repeat"), b"\x1b[57443;1:2u"),
                (
                    Key("ctrl_right", frozenset({"ctrl", "shift"}), "release"),
                    b"\x1b[57448;6:3u",
                ),
                (Key("f13", text="x"), b"\x1b[57376;;120u"),
                (Key("f13", action="release", text="x"), b"\x1b[57376;1:3u"),
                (
                    Key("f13", frozenset({"shift"}), shifted="X", base="x"),
                    b"\x1b[57376;2u",
                ),
            ),
        ),
    )


def special_steps() -> tuple[Step, ...]:
    """Enter, Tab and Backspace releases need report-all-keys, with any modifier."""
    rows: list[Step] = []
    for name, code in (("enter", 13), ("tab", 9), ("backspace", 127)):
        quiet = (
            (Key(name, action="release"), b""),
            (Key(name, CTRL, "release"), b""),
            (Key(name, CTRL), f"\x1b[{code};5u".encode()),
            (Key("escape", action="release"), b"\x1b[27;1:3u"),
        )
        reported = ((Key(name, CTRL, "release"), f"\x1b[{code};5:3u".encode()),)
        rows += [(push(3), quiet), (b"\x1b[>31u", reported), (b"\x1b[<u", quiet[:2])]
    return tuple(rows)


STEPS = {
    "f3": f3_steps(),
    "f13-f35": extended_steps(),
    "modifier-only": modifier_steps(),
    "special-release": special_steps(),
    "shift-tab": (
        (b"", ((Key.parse("shift+tab"), b"\x1b[Z"),)),
        (b"\x1b[>4;1m", ((Key.parse("shift+tab"), b"\x1b[Z"),)),
    ),
}


@pytest.mark.parametrize("steps", STEPS.values(), ids=STEPS.keys())
def test_kitty_function_keys_and_modifier_only_keys(steps: tuple[Step, ...]) -> None:
    """Function, modifier-only and release keys follow the Kitty flags in force."""
    term = vt.Terminal()
    for setup, rows in steps:
        term.feed(setup)
        for key, expected in rows:
            assert term.encode(key) == expected, (term.input_state, key)


def test_kitty_flags_leave_scorc_alone_and_focus_needs_mode_1004() -> None:
    """Pushing Kitty flags keeps the saved cursor, and focus needs mode 1004."""
    term = vt.Terminal(rows=4, cols=20)
    term.feed(b"\x1b[2;4H\x1b[s\x1b[>1u\x1b[1;1H\x1b[u\x1b[?u")
    cursor = term.frame.cursor
    assert cursor is not None and cursor.position == (1, 3)
    assert term.input_state.keyboard_flags == 1
    assert term.take_replies() == b"\x1b[?1u"
    assert term.encode(Focus(focused=True)) == b""
    term.feed(b"\x1b[?1004h")
    assert term.encode(Focus(focused=True)) == b"\x1b[I"
    assert term.encode(Focus(focused=False)) == b"\x1b[O"
    term.feed(b"\x1b[?1004l")
    assert term.encode(Focus(focused=True)) == b""


@pytest.mark.parametrize("flags", [5, 31])
def test_kitty_alternate_keys_and_cursor_editing_modifiers(flags: int) -> None:
    """Cursor and editing keys carry modifiers and event types as CSI parameters."""
    term = vt.Terminal()
    term.feed(f"\x1b[>{flags}u".encode())
    typed = bool(flags & 2)
    shift_alt: frozenset[KeyModifier] = frozenset({"shift", "alt"})
    for name, bare, lead, final in (
        ("up", "\x1b[A", "\x1b[1", "A"),
        ("left", "\x1b[D", "\x1b[1", "D"),
        ("end", "\x1b[F", "\x1b[1", "F"),
        ("delete", "\x1b[3~", "\x1b[3", "~"),
        ("pageup", "\x1b[5~", "\x1b[5", "~"),
    ):
        assert term.encode(Key(name)) == bare.encode()
        assert term.encode(Key(name, CTRL)) == f"{lead};5{final}".encode()
        repeat = f"{lead};4{':2' if typed else ''}{final}"
        assert term.encode(Key(name, shift_alt, "repeat")) == repeat.encode()
        release = f"{lead};1:3{final}".encode() if typed else b""
        assert term.encode(Key(name, action="release")) == release
    with pytest.raises(ValueError, match="key action"):
        Key("a", action="hold")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="single character"):
        Key("a", shifted="ab")


def test_modified_cursor_and_function_keys_in_the_default_mode() -> None:
    """Control selects the parameterized form before any negotiation."""
    term = vt.Terminal()
    assert term.encode(Key("up", CTRL)) == b"\x1b[1;5A"
    for index, final in enumerate(b"PQRS", 1):
        assert term.encode(Key(f"f{index}", CTRL)) == b"\x1b[1;5" + bytes([final])


def test_paste_fails_closed_on_controls_and_sanitizes_on_request() -> None:
    """A control inside a paste is refused unless the caller asks to strip it."""
    term = vt.Terminal(rows=4, cols=20)
    with pytest.raises(UnsafePasteError, match="newline"):
        term.encode(Paste("one\ntwo"))
    assert (
        term.encode(Paste("one\ntwo", allow_unbracketed_newlines=True)) == b"one\ntwo"
    )
    term.feed(b"\x1b[?2004h")
    assert term.encode(Paste("hello\nworld")) == b"\x1b[200~hello\nworld\x1b[201~"
    nested = "hi\x1b[20\x1b[201~1~"
    with pytest.raises(UnsafePasteError):
        term.encode(Paste("safe" + nested + ";evil\n"))
    assert term.encode(Paste("a\x1bb", sanitize=True)) == b"\x1b[200~ab\x1b[201~"


def test_sanitizing_paste_preserves_printable_parts_of_nested_controls() -> None:
    """Only the encoder can close the paste, even with nested terminators."""
    term = vt.Terminal()
    term.feed(b"\x1b[?2004h")
    wire = term.encode(Paste("hi\x1b[20\x1b[201~1~\x9b201~", sanitize=True))
    assert wire == b"\x1b[200~hi[20[201~1~201~\x1b[201~"


@pytest.mark.parametrize(
    ("encoding", "packets", "release"),
    [
        (b"", (b'\x1b[M #"', b'\x1b[M!#"', b'\x1b[M"#"'), b'\x1b[M+#"'),
        (b"\x1b[?1006h", (b"\x1b[<0;3;2M", b"\x1b[<1;3;2M", b"\x1b[<2;3;2M"), None),
    ],
    ids=["classic", "sgr"],
)
def test_x10_and_classic_mouse_reports_by_tracking_mode(
    encoding: bytes, packets: tuple[bytes, ...], release: bytes | None
) -> None:
    """X10 reports primary button presses only; later modes add releases and motion."""
    term = vt.Terminal()
    term.feed(b"\x1b[?9h" + encoding)
    for modifiers in (frozenset[KeyModifier](), frozenset[KeyModifier]({"alt"})):
        for button in ("wheel_up", "wheel_down", None):
            assert term.encode(Mouse("press", (1, 2), button, modifiers)) == b""
        for button, packet in zip(("left", "middle", "right"), packets, strict=True):
            assert term.encode(Mouse("press", (1, 2), button, modifiers)) == packet
            assert term.encode(Mouse("release", (1, 2), button, modifiers)) == b""
            assert term.encode(Mouse("move", (1, 2), button, modifiers)) == b""

    term.feed(b"\x1b[?9l\x1b[?1000h")
    alt_release = Mouse("release", (1, 2), "left", frozenset({"alt"}))
    assert term.encode(alt_release) == (release or b"\x1b[<8;3;2m")
    term.feed(b"\x1b[?1006h")
    assert term.encode(alt_release) == b"\x1b[<8;3;2m"
    assert term.encode(Mouse("press", (1, 2), "wheel_up")) == b"\x1b[<64;3;2M"
    alt_wheel = Mouse("press", (1, 2), "wheel_down", frozenset({"alt"}))
    assert term.encode(alt_wheel) == b"\x1b[<73;3;2M"
    assert term.encode(Mouse("move", (1, 2))) == b""
    term.feed(b"\x1b[?1000l\x1b[?1002h")
    assert term.encode(Mouse("move", (1, 2), "left")) == b"\x1b[<32;3;2M"
    assert term.encode(Mouse("move", (1, 2))) == b""
