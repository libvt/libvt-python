"""Authored vectors for semantic input and native resize."""

from __future__ import annotations

import typing as t

from libvt.input import Focus, InputEvent, Key, KeyModifier, Mouse, Paste
from tests.fire_vectors import CellCheck, Value, cell

SHIFT: frozenset[KeyModifier] = frozenset({"shift"})
ALT: frozenset[KeyModifier] = frozenset({"alt"})
CTRL: frozenset[KeyModifier] = frozenset({"ctrl"})


class InputStep(t.NamedTuple):
    """An input event under the modes established by preceding feed bytes."""

    name: str
    event: InputEvent
    expected: bytes | t.Literal["UnsafePasteError"]
    setup: bytes = b""


class InputCase(t.NamedTuple):
    """An independent application-facing encoding contract."""

    name: str
    steps: tuple[InputStep, ...]
    keyboard_stack: int = 8


def input_case(
    name: str,
    event: InputEvent,
    expected: bytes | t.Literal["UnsafePasteError"],
    setup: bytes = b"",
) -> InputCase:
    """Declare one input event and its expected application bytes."""
    return InputCase(name, (InputStep("encode", event, expected, setup),))


# xterm 413 ctlseqs: PC-style function keys, DECCKM, DECNKM, DECBKM,
# modifyOtherKeys, focus, bracketed paste, and mouse tracking.
# TDN's keyboard protocol documentation and Ghostty 1.4.0: event types,
# alternate keys, associated text, functional key codes, and stack operations.
# Paste policy and pixel coordinates: libvt ADR 0008 and ScreenBehavior.
INPUT_CASES = (
    InputCase(
        "input-cursor-mode-set-and-reset",
        (
            InputStep("normal", Key("right"), b"\x1b[C"),
            InputStep("application", Key("right"), b"\x1bOC", b"\x1b[?1h"),
            InputStep("restored", Key("right"), b"\x1b[C", b"\x1b[?1l"),
        ),
    ),
    input_case(
        "input-modifiers-keep-cursor-key-in-csi",
        Key("left", SHIFT | CTRL),
        b"\x1b[1;6D",
        b"\x1b[?1h",
    ),
    input_case(
        "input-end-in-application-cursor-mode", Key("end"), b"\x1bOF", b"\x1b[?1h"
    ),
    input_case("input-f2-alt-uses-csi", Key("f2", ALT), b"\x1b[1;3Q"),
    input_case("input-page-up-uses-tilde", Key("page_up"), b"\x1b[5~"),
    InputCase(
        "input-keypad-mode-set-and-reset",
        (
            InputStep("numeric", Key("kp_4"), b"4"),
            InputStep("application", Key("kp_4"), b"\x1bOt", b"\x1b[?66h"),
            InputStep("restored", Key("kp_4"), b"4", b"\x1b[?66l"),
        ),
    ),
    InputCase(
        "input-escape-keypad-selectors-alias-mode",
        (
            InputStep("deckpam", Key("kp_enter"), b"\x1bOM", b"\x1b="),
            InputStep("reset-via-mode", Key("kp_enter"), b"\r", b"\x1b[?66l"),
            InputStep("enable-via-mode", Key("kp_enter"), b"\x1bOM", b"\x1b[?66h"),
            InputStep("deckpnm", Key("kp_enter"), b"\r", b"\x1b>"),
        ),
    ),
    InputCase(
        "input-backarrow-switches-del-and-bs",
        (
            InputStep("default", Key("backspace"), b"\x7f"),
            InputStep("bs", Key("backspace"), b"\x08", b"\x1b[?67h"),
            InputStep("control-bs", Key("backspace", CTRL), b"\x7f"),
        ),
    ),
    input_case("input-shift-tab-backtab", Key("tab", SHIFT), b"\x1b[Z"),
    InputCase(
        "input-auto-repeat-gates-repeat-only",
        (
            InputStep(
                "repeat-disabled",
                Key("d", action="repeat"),
                b"",
                b"\x1b[?8l",
            ),
            InputStep("press-enabled", Key("d"), b"d"),
            InputStep(
                "repeat-enabled",
                Key("d", action="repeat"),
                b"d",
                b"\x1b[?8h",
            ),
        ),
    ),
    input_case(
        "input-legacy-key-release-suppressed",
        Key("q", action="release"),
        b"",
    ),
    input_case(
        "input-alt-control-keeps-escape-and-c0",
        Key("g", ALT | CTRL),
        b"\x1b\x07",
    ),
    input_case("input-alt-char-keeps-utf8", Key("è", ALT), b"\x1b\xc3\xa8"),
    InputCase(
        "input-modify-other-keys-level-one-preserves-control",
        (
            InputStep("legacy-control", Key("x", CTRL), b"\x18", b"\x1b[>4;1m"),
            InputStep("modified-space", Key(" ", SHIFT), b"\x1b[27;2;32~"),
        ),
    ),
    InputCase(
        "input-modify-other-keys-level-two-encodes-control",
        (
            InputStep("extended", Key("x", CTRL), b"\x1b[27;5;120~", b"\x1b[>4;2m"),
            InputStep("reset", Key("x", CTRL), b"\x18", b"\x1b[>4;0m"),
        ),
    ),
    InputCase(
        "input-kitty-disambiguates-escape-and-keeps-text",
        (
            InputStep("escape", Key("escape"), b"\x1b[27u", b"\x1b[>1u"),
            InputStep("text", Key("q"), b"q"),
        ),
    ),
    input_case(
        "input-kitty-report-all-plain-letter", Key("q"), b"\x1b[113u", b"\x1b[>8u"
    ),
    InputCase(
        "input-kitty-key-lifecycle-suffixes",
        (
            InputStep("press", Key("j", CTRL), b"\x1b[106;5u", b"\x1b[>3u"),
            InputStep("repeat", Key("j", CTRL, "repeat"), b"\x1b[106;5:2u"),
            InputStep(
                "release",
                Key("j", CTRL, "release"),
                b"\x1b[106;5:3u",
            ),
        ),
    ),
    input_case(
        "input-kitty-alternate-and-base-layout-key",
        Key("é", SHIFT, shifted="É", base="2"),
        b"\x1b[233:201:50;2u",
        b"\x1b[>12u",
    ),
    input_case(
        "input-kitty-base-layout-without-shifted-key",
        Key("é", base="2"),
        b"\x1b[233::50u",
        b"\x1b[>12u",
    ),
    InputCase(
        "input-kitty-associated-text-omitted-on-release",
        (
            InputStep("press", Key("a", text="åλ"), b"\x1b[97;;229:955u", b"\x1b[>26u"),
            InputStep(
                "release",
                Key("a", action="release", text="åλ"),
                b"\x1b[97;1:3u",
            ),
        ),
    ),
    input_case(
        "input-kitty-keypad-has-distinct-code",
        Key("kp_0"),
        b"\x1b[57399u",
        b"\x1b[>1u",
    ),
    InputCase(
        "input-kitty-takes-precedence-over-modify-other-keys",
        (
            InputStep(
                "kitty",
                Key("x", CTRL),
                b"\x1b[120;5u",
                b"\x1b[>4;2m\x1b[>1u",
            ),
            InputStep("xterm", Key("x", CTRL), b"\x1b[27;5;120~", b"\x1b[<u"),
        ),
    ),
    InputCase(
        "input-kitty-stack-discards-oldest-at-limit",
        (
            InputStep("pushed", Key("q"), b"\x1b[113u", b"\x1b[>2u\x1b[>1u\x1b[>8u"),
            InputStep("previous", Key("escape"), b"\x1b[27u", b"\x1b[<u"),
            InputStep(
                "oldest-evicted",
                Key("j", action="release"),
                b"",
                b"\x1b[<u",
            ),
        ),
        keyboard_stack=2,
    ),
    InputCase(
        "input-kitty-stack-keeps-per-screen-flags",
        (
            InputStep("primary", Key("escape"), b"\x1b[27u", b"\x1b[>1u"),
            InputStep("alternate-start", Key("escape"), b"\x1b", b"\x1b[?1049h"),
            InputStep("alternate-own-flags", Key("q"), b"\x1b[113u", b"\x1b[>8u"),
            InputStep("return-primary", Key("escape"), b"\x1b[27u", b"\x1b[?1049l"),
            InputStep("primary-text", Key("q"), b"q"),
        ),
    ),
    InputCase(
        "input-kitty-bitwise-update-and-clear",
        (
            InputStep(
                "or",
                Key("j", action="release"),
                b"\x1b[106;1:3u",
                b"\x1b[=1;1u\x1b[=2;2u",
            ),
            InputStep("or-kept-escape", Key("escape"), b"\x1b[27u"),
            InputStep("cleared-escape", Key("escape"), b"\x1b", b"\x1b[=1;3u"),
            InputStep("kept-events", Key("j", action="release"), b"\x1b[106;1:3u"),
        ),
    ),
    InputCase(
        "input-focus-negotiation",
        (
            InputStep("disabled", Focus(True), b""),
            InputStep("focus-gain", Focus(True), b"\x1b[I", b"\x1b[?1004h"),
            InputStep("focus-loss", Focus(False), b"\x1b[O"),
            InputStep("reset", Focus(False), b"", b"\x1b[?1004l"),
        ),
    ),
    InputCase(
        "input-paste-bracketing-negotiation",
        (
            InputStep(
                "bracketed",
                Paste("a\r\nb"),
                b"\x1b[200~a\r\nb\x1b[201~",
                b"\x1b[?2004h",
            ),
            InputStep(
                "after-reset",
                Paste("a\r\nb"),
                "UnsafePasteError",
                b"\x1b[?2004l",
            ),
        ),
    ),
    input_case("input-paste-retains-tabs-and-utf8", Paste("a\tλ"), b"a\t\xce\xbb"),
    input_case(
        "input-paste-sanitize-keeps-explicitly-allowed-newlines",
        Paste("a\x00\r\nb\x7f", sanitize=True, allow_unbracketed_newlines=True),
        b"a\r\nb",
    ),
    input_case(
        "input-paste-rejects-bell-while-bracketed",
        Paste("a\x07b"),
        "UnsafePasteError",
        b"\x1b[?2004h",
    ),
    input_case(
        "input-paste-sanitize-keeps-wrappers-and-tabs",
        Paste("a\x00\x7f\tλ", sanitize=True),
        b"\x1b[200~a\t\xce\xbb\x1b[201~",
        b"\x1b[?2004h",
    ),
    input_case(
        "input-paste-sanitize-strips-unbracketed-newline",
        Paste("a\nb\r", sanitize=True, allow_unbracketed_newlines=False),
        b"ab",
    ),
    InputCase(
        "input-mouse-x10-only-reports-press",
        (
            InputStep(
                "press",
                Mouse("press", (1, 3), "left"),
                b'\x1b[M $"',
                b"\x1b[?9h",
            ),
            InputStep("release", Mouse("release", (1, 3), "left"), b""),
        ),
    ),
    input_case(
        "input-mouse-vt200-release-and-coordinate-cap",
        Mouse("release", (2, 250), "left"),
        b"\x1b[M#\xff#",
        b"\x1b[?1000h",
    ),
    InputCase(
        "input-mouse-sgr-preserves-button-on-release",
        (
            InputStep(
                "press",
                Mouse("press", (2, 4), "right", SHIFT | CTRL),
                b"\x1b[<22;5;3M",
                b"\x1b[?1000h\x1b[?1006h",
            ),
            InputStep(
                "release",
                Mouse("release", (2, 4), "right"),
                b"\x1b[<2;5;3m",
            ),
        ),
    ),
    InputCase(
        "input-mouse-button-tracking-distinguishes-drag-from-hover",
        (
            InputStep(
                "drag",
                Mouse("move", (1, 3), "middle"),
                b"\x1b[<33;4;2M",
                b"\x1b[?1002h\x1b[?1006h",
            ),
            InputStep("hover", Mouse("move", (1, 3)), b""),
        ),
    ),
    input_case(
        "input-mouse-any-event-reports-hover",
        Mouse("move", (1, 3)),
        b"\x1b[<35;4;2M",
        b"\x1b[?1003h\x1b[?1006h",
    ),
    InputCase(
        "input-mouse-pixel-centers-and-explicit-coordinates",
        (
            InputStep(
                "cell-center",
                Mouse("press", (1, 3), "left"),
                b"\x1b[<0;28;24M",
                b"\x1b[?1000h\x1b[?1016h",
            ),
            InputStep(
                "explicit-pixel",
                Mouse("release", (1, 3), "left", pixels=(71, 42)),
                b"\x1b[<0;71;42m",
            ),
        ),
    ),
    InputCase(
        "input-mouse-wheel-alternate-scroll-follows-cursor-mode",
        (
            InputStep(
                "primary",
                Mouse("press", (0, 0), "wheel_up"),
                b"",
                b"\x1b[?1007h",
            ),
            InputStep(
                "alternate-cursor",
                Mouse("press", (0, 0), "wheel_up"),
                b"\x1bOA",
                b"\x1b[?1049h\x1b[?1h",
            ),
            InputStep(
                "normal-cursor",
                Mouse("press", (0, 0), "wheel_down"),
                b"\x1b[B",
                b"\x1b[?1l",
            ),
        ),
    ),
    input_case(
        "input-mouse-tracking-takes-precedence-over-alternate-scroll",
        Mouse("press", (1, 2), "wheel_down"),
        b"\x1b[<65;3;2M",
        b"\x1b[?1049h\x1b[?1007h\x1b[?1000h\x1b[?1006h",
    ),
)


class ResizeCase(t.NamedTuple):
    """Before and after projections for one explicit native resize."""

    name: str
    setup: bytes
    size: tuple[int, int]
    size_after: tuple[int, int]
    before: dict[str, Value]
    after: dict[str, Value]
    reflow: bool | None = None
    finish: bytes = b""
    final: dict[str, Value] | None = None
    cells: tuple[CellCheck, ...] = ()
    scrollback: int = 4
    profile_reflow: bool = True
    replica_after: dict[str, Value] | None = None


# libvt ADR 0004 defines primary reflow, alternate clipping and cursor
# mapping. Xterm ctlseqs defines text-area and cell-size reports.
# TDN's window operations documents in-band resize order (rows, cols, height,
# width). DEFAULT_PROFILE supplies 8 px by 16 px cells.
RESIZE_CASES = (
    ResizeCase(
        "resize-widen-joins-soft-wrapped-rows",
        b"canopy",
        (2, 4),
        (2, 8),
        before={"rows": ("cano", "py"), "wrapped": (0,)},
        after={"rows": ("canopy", "")},
        replica_after={
            "before_rows": ("cano", "py"),
            "before_widths": (4, 4),
            "full_resync": True,
            "reason": "epoch_changed",
            "rows": ("canopy", ""),
            "widths": (8, 8),
        },
    ),
    ResizeCase(
        "resize-widen-preserves-hard-break",
        b"cane\r\npy",
        (2, 4),
        (2, 8),
        before={"rows": ("cane", "py"), "wrapped": ()},
        after={"rows": ("cane", "py"), "wrapped": (), "cursor": (1, 2)},
    ),
    ResizeCase(
        "resize-narrow-wraps-text-and-maps-caret",
        b"cedar",
        (3, 8),
        (3, 3),
        before={"rows": ("cedar", "", ""), "cursor": (0, 5)},
        after={"rows": ("ced", "ar", ""), "cursor": (1, 2), "wrapped": (0,)},
    ),
    ResizeCase(
        "resize-explicitly-disable-reflow-crops-right",
        b"cedar",
        (3, 8),
        (3, 3),
        before={"rows": ("cedar", "", "")},
        after={"rows": ("ced", "", ""), "cursor": (0, 2)},
        reflow=False,
    ),
    ResizeCase(
        "resize-profile-in-place-widen-preserves-physical-rows",
        b"canopy",
        (2, 4),
        (2, 8),
        before={"rows": ("cano", "py")},
        after={"rows": ("cano", "py"), "cursor": (1, 2)},
        profile_reflow=False,
    ),
    ResizeCase(
        "resize-explicit-reflow-overrides-profile",
        b"orchid",
        (2, 4),
        (2, 8),
        before={"rows": ("orch", "id")},
        after={"rows": ("orchid", ""), "cursor": (0, 6)},
        reflow=True,
        profile_reflow=False,
    ),
    ResizeCase(
        "resize-grow-height-without-history-appends-blank-rows",
        b"arch\r\nbay",
        (2, 8),
        (4, 8),
        before={"rows": ("arch", "bay"), "history": ()},
        after={"rows": ("arch", "bay", "", ""), "cursor": (1, 3), "history": ()},
    ),
    ResizeCase(
        "resize-shrink-height-at-bottom-moves-top-to-history",
        b"arch\r\nbay\r\ncove\r\ndune",
        (4, 8),
        (2, 8),
        before={"rows": ("arch", "bay", "cove", "dune"), "history": ()},
        after={"rows": ("cove", "dune"), "cursor": (1, 4), "history": ("arch", "bay")},
    ),
    ResizeCase(
        "resize-reflow-restores-newest-hard-line-from-history",
        b"arch\r\nbay\r\ncove\r\ndune",
        (2, 8),
        (3, 9),
        before={"rows": ("cove", "dune"), "history": ("arch", "bay")},
        after={"rows": ("bay", "cove", "dune"), "cursor": (2, 4), "history": ("arch",)},
    ),
    ResizeCase(
        "resize-cut-wide-pair-clears-orphan",
        "ab界".encode(),
        (2, 6),
        (2, 3),
        before={"rows": ("ab界", "")},
        after={"rows": ("ab", "")},
        reflow=False,
        cells=(cell(0, 2, text=" ", width=1),),
    ),
    ResizeCase(
        "resize-reflow-discards-wide-wrap-padding",
        "abc界Q".encode(),
        (2, 4),
        (2, 8),
        before={"rows": ("abc", "界Q"), "wrapped": (0,)},
        after={"rows": ("abc界Q", ""), "cursor": (0, 6), "wrapped": ()},
        cells=(
            cell(0, 3, text="界", width=2),
            cell(0, 4, width=0),
            cell(0, 5, text="Q"),
        ),
    ),
    ResizeCase(
        "resize-reflow-remaps-cursor-on-continuation",
        b"canopy\x1b[2;1H",
        (2, 4),
        (2, 8),
        before={"cursor": (1, 0)},
        after={"cursor": (0, 4)},
        finish=b"X",
        final={"rows": ("canoXy", "")},
    ),
    ResizeCase(
        "resize-alternate-preserves-wrapped-physical-rows",
        b"\x1b[?1049hharbor",
        (2, 4),
        (2, 8),
        before={"rows": ("harb", "or"), "alt": True},
        after={"rows": ("harb", "or"), "alt": True, "cursor": (1, 2), "history": ()},
    ),
    ResizeCase(
        "resize-primary-caret-reflows-behind-alternate",
        b"canopy\x1b[?1049haux",
        (2, 4),
        (2, 8),
        before={"rows": ("aux", ""), "alt": True},
        after={"rows": ("aux", ""), "alt": True},
        finish=b"\x1b[?1049l",
        final={"rows": ("canopy", ""), "cursor": (0, 6), "alt": False},
    ),
    ResizeCase(
        "resize-reflow-keeps-style-on-moved-cells",
        b"\x1b[31mABCD\x1b[34mE",
        (2, 4),
        (2, 8),
        before={"rows": ("ABCD", "E")},
        after={"rows": ("ABCDE", "")},
        cells=(cell(0, 3, text="D", fg="ansi:1"), cell(0, 4, text="E", fg="ansi:4")),
    ),
    ResizeCase(
        "resize-queues-enabled-in-band-geometry",
        b"\x1b[?2048hhome",
        (2, 8),
        (3, 10),
        before={"rows": ("home", "")},
        after={"rows": ("home", "", ""), "replies": b"\x1b[48;3;10;48;80t"},
    ),
    ResizeCase(
        "resize-stops-in-band-replies-after-mode-reset",
        b"\x1b[?2048h\x1b[?2048ldune",
        (2, 8),
        (3, 10),
        before={"rows": ("dune", "")},
        after={"replies": b""},
    ),
    ResizeCase(
        "resize-updates-text-area-geometry-query",
        b"home",
        (2, 6),
        (3, 10),
        before={"rows": ("home", "")},
        after={"replies": b""},
        finish=b"\x1b[18t\x1b[14t\x1b[16t",
        final={"replies": b"\x1b[8;3;10t\x1b[4;48;80t\x1b[6;16;8t"},
    ),
    ResizeCase(
        "resize-rejoins-logical-line-from-scrollback",
        b"abcdefghij",
        (2, 4),
        (2, 12),
        before={"rows": ("efgh", "ij"), "history": ("abcd",), "wrapped": (0,)},
        after={"rows": ("abcdefghij", ""), "history": (), "cursor": (0, 10)},
    ),
    ResizeCase(
        "resize-shrink-respects-scrollback-limit",
        b"arch\r\nbay\r\ncove\r\ndune",
        (4, 8),
        (2, 8),
        before={"rows": ("arch", "bay", "cove", "dune"), "history": ()},
        after={"rows": ("cove", "dune"), "history": ("bay",)},
        scrollback=1,
    ),
    ResizeCase(
        "resize-committed-geometry-waits-for-sync-release",
        b"home\x1b[?2026h",
        (2, 8),
        (3, 10),
        before={"rows": ("home", "")},
        after={"rows": ("home", "", ""), "committed_geometry": (2, 8)},
        finish=b"\x1b[?2026l",
        final={"committed_geometry": (3, 10)},
    ),
)
