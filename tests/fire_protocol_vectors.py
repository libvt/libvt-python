"""First-party FIRE vectors for rendition and terminal reports."""

from __future__ import annotations

from tests.fire_vectors import FrameCase, cell, frame, step

# ECMA-48 §8.3.117, ITU T.416 color/underline forms, and XTerm SGR extensions.
# Cell checks use authored colors with their encoding family preserved.
RENDITION_CASES = (
    frame(
        "rendition-normal-intensity-keeps-italic",
        b"\x1b[1;2;3mA\x1b[22mB",
        cells=(
            cell(0, 0, bold=True, dim=True, italic=True),
            cell(0, 1, bold=False, dim=False, italic=True),
        ),
    ),
    frame(
        "rendition-italic-reset-keeps-bold",
        b"\x1b[1;3mA\x1b[23mB",
        cells=(cell(0, 0, bold=True, italic=True), cell(0, 1, bold=True, italic=False)),
    ),
    frame(
        "rendition-underline-subparameter-and-reset",
        b"\x1b[4:3mA\x1b[24mB",
        cells=(cell(0, 0, underline=3), cell(0, 1, underline=0)),
    ),
    frame(
        "rendition-double-underline-after-single",
        b"\x1b[4mA\x1b[21mB",
        cells=(cell(0, 0, underline=1), cell(0, 1, underline=2)),
    ),
    frame(
        "rendition-underline-color-reset-keeps-foreground",
        b"\x1b[31;4;58;5;113mA\x1b[59mB",
        cells=(
            cell(0, 0, fg="ansi:1", underline=1, underline_color="index:113"),
            cell(0, 1, fg="ansi:1", underline=1, underline_color="default"),
        ),
    ),
    frame(
        "rendition-low-index-is-distinct-from-ansi-color",
        b"\x1b[31mA\x1b[38;5;1mB",
        cells=(cell(0, 0, fg="ansi:1"), cell(0, 1, fg="index:1")),
    ),
    frame(
        "rendition-semicolon-rgb-keeps-indexed-background",
        b"\x1b[48;5;114;38;2;18;52;86mA",
        cells=(cell(0, 0, fg="rgb:123456", bg="index:114"),),
    ),
    frame(
        "rendition-colon-rgb-uses-rgb-after-empty-colorspace",
        b"\x1b[48:2::1:2:3;32mA",
        cells=(cell(0, 0, fg="ansi:2", bg="rgb:010203"),),
    ),
    frame(
        "rendition-foreground-reset-keeps-background",
        b"\x1b[36;44mA\x1b[39mB",
        cells=(
            cell(0, 0, fg="ansi:6", bg="ansi:4"),
            cell(0, 1, fg="default", bg="ansi:4"),
        ),
    ),
    frame(
        "rendition-background-reset-keeps-foreground",
        b"\x1b[35;42mA\x1b[49mB",
        cells=(
            cell(0, 0, fg="ansi:5", bg="ansi:2"),
            cell(0, 1, fg="ansi:5", bg="default"),
        ),
    ),
    frame(
        "rendition-full-reset-affects-only-future-cells",
        b"\x1b[1;4;31;46mA\x1b[mB",
        cells=(
            cell(0, 0, bold=True, underline=1, fg="ansi:1", bg="ansi:6"),
            cell(0, 1, bold=False, underline=0, fg="default", bg="default"),
        ),
    ),
    frame(
        "rendition-screen-inverse-keeps-stored-cell-colors",
        b"\x1b[?5h",
        setup=b"\x1b[31;44mA",
        reverse_video=True,
        cells=(cell(0, 0, fg="ansi:1", bg="ansi:4", reverse=False),),
    ),
    frame(
        "rendition-strike-reset-keeps-overline",
        b"\x1b[9;53mA\x1b[29mB\x1b[55mC",
        cells=(
            cell(0, 0, strikethrough=True, overline=True),
            cell(0, 1, strikethrough=False, overline=True),
            cell(0, 2, strikethrough=False, overline=False),
        ),
    ),
    frame(
        "rendition-unconceal-and-blink-reset-keep-reverse",
        b"\x1b[5;7;8mA\x1b[25;28mB",
        cells=(
            cell(0, 0, blink=True, reverse=True, hidden=True),
            cell(0, 1, blink=False, reverse=True, hidden=False),
        ),
    ),
    frame(
        "rendition-decrc-restores-saved-pen",
        b"\x1b[31mA\x1b7\x1b[32mB\x1b8C",
        rows=("AC", "", "", ""),
        cells=(cell(0, 0, fg="ansi:1"), cell(0, 1, fg="ansi:1", text="C")),
    ),
    frame(
        "rendition-osc8-sgr-reset-keeps-link-until-osc8-close",
        b"\x1b]8;id=rack;https://example.test/r\x1b\\\x1b[1mA\x1b[0mB\x1b]8;;\x1b\\C",
        cells=(
            cell(
                0,
                0,
                link_id="rack",
                link_uri="https://example.test/r",
                has_hyperlink=True,
                bold=True,
            ),
            cell(0, 1, link_id="rack", link_uri="https://example.test/r", bold=False),
            cell(0, 2, has_hyperlink=False),
        ),
    ),
    frame(
        "rendition-osc8-replaces-link-for-new-cells",
        b"\x1b]8;id=a;https://example.test/a\x07A"
        b"\x1b]8;id=b;https://example.test/b\x07B",
        cells=(
            cell(0, 0, link_id="a", link_uri="https://example.test/a"),
            cell(0, 1, link_id="b", link_uri="https://example.test/b"),
        ),
    ),
    frame(
        "rendition-bright-colors-are-independent-of-bold",
        b"\x1b[1;93;105mA\x1b[22mB",
        cells=(
            cell(0, 0, fg="ansi:11", bg="ansi:13", bold=True),
            cell(0, 1, fg="ansi:11", bg="ansi:13", bold=False),
        ),
    ),
    frame(
        "rendition-erasure-uses-current-background",
        b"\x1b[44mABC\x1b[42m\r\x1b[1X",
        rows=(" BC", "", "", ""),
        cells=(cell(0, 0, text=" ", bg="ansi:2"), cell(0, 1, text="B", bg="ansi:4")),
    ),
    frame(
        "rendition-delete-moves-color-with-surviving-cell",
        b"\x1b[31mA\x1b[32mB\x1b[34mC\x1b[0m\x1b[2G\x1b[P",
        rows=("AC", "", "", ""),
        cells=(cell(0, 1, text="C", fg="ansi:4"), cell(0, 2, text=" ", fg="default")),
    ),
    frame(
        "rendition-decstr-resets-pen-and-keeps-old-cells",
        b"\x1b[31;1mA\x1b[!p\x1b[2GB",
        rows=("AB", "", "", ""),
        cells=(
            cell(0, 0, fg="ansi:1", bold=True),
            cell(0, 1, fg="default", bold=False),
        ),
    ),
)

# ECMA-48 CPR/DA/DSR, XTerm request and report formats, and libvt's
# configured capabilities and default colors under DEFAULT_PROFILE.
REPLY_CASES = (
    FrameCase(
        "reply-ordered-dsr-cpr-and-drain",
        (
            step(
                "query",
                b"\x1b[2;5H\x1b[5n\x1b[6n\x1b[5n",
                cursor=(1, 4),
                replies=b"\x1b[0n\x1b[2;5R\x1b[0n",
            ),
            step("drain-again", b"", replies=b""),
        ),
    ),
    frame("reply-private-cpr", b"\x1b[3;6H\x1b[?6n", replies=b"\x1b[?3;6R"),
    frame(
        "reply-cpr-uses-origin-relative-row",
        b"\x1b[2;3r\x1b[?6h\x1b[2;4H\x1b[6n",
        cursor=(2, 3),
        replies=b"\x1b[2;4R",
    ),
    frame(
        "reply-da-primary-and-secondary-identity",
        b"\x1b[c\x1b[>c",
        replies=b"\x1b[?62;22c\x1b[>1;10;0c",
    ),
    FrameCase(
        "reply-decrqm-distinguishes-set-reset-and-unknown",
        (
            step("set", b"\x1b[?2004h\x1b[?2004$p", replies=b"\x1b[?2004;1$y"),
            step("reset", b"\x1b[?2004l\x1b[?2004$p", replies=b"\x1b[?2004;2$y"),
            step("unknown", b"\x1b[?9999$p", replies=b"\x1b[?9999;0$y"),
        ),
    ),
    frame(
        "reply-decrqm-standard-insert-mode", b"\x1b[4h\x1b[4$p", replies=b"\x1b[4;1$y"
    ),
    frame(
        "reply-decrqss-scroll-margins",
        b"\x1b[2;3r\x1bP$qr\x1b\\",
        replies=b"\x1bP1$r2;3r\x1b\\",
    ),
    frame(
        "reply-decrqss-current-sgr",
        b"\x1b[32m\x1bP$qm\x1b\\",
        replies=b"\x1bP1$r0;32m\x1b\\",
    ),
    frame(
        "reply-decrqss-unrecognized-request",
        b"\x1bP$qz\x1b\\",
        replies=b"\x1bP0$r\x1b\\",
    ),
    frame(
        "reply-osc-default-foreground-and-background",
        b"\x1b]10;?\x1b\\\x1b]11;?\x1b\\",
        replies=b"\x1b]10;rgb:e5e5/e5e5/e5e5\x1b\\\x1b]11;rgb:1e1e/1e1e/1e1e\x1b\\",
    ),
    frame(
        "reply-osc-palette-set-then-query",
        b"\x1b]4;35;#a1b2c3\x1b\\\x1b]4;35;?\x1b\\",
        replies=b"\x1b]4;35;rgb:a1a1/b2b2/c3c3\x1b\\",
    ),
    frame(
        "reply-osc-foreground-query-after-set-and-reset",
        b"\x1b]10;#102030\x07\x1b]10;?\x1b\\\x1b]110\x07\x1b]10;?\x1b\\",
        replies=b"\x1b]10;rgb:1010/2020/3030\x1b\\\x1b]10;rgb:e5e5/e5e5/e5e5\x1b\\",
        fg_rgb=(229, 229, 229),
    ),
    frame("reply-color-scheme-default-dark", b"\x1b[?996n", replies=b"\x1b[?997;1n"),
    frame(
        "reply-text-area-and-cell-pixel-size",
        b"\x1b[18t\x1b[16t",
        size=(5, 9),
        replies=b"\x1b[8;5;9t\x1b[6;16;8t",
    ),
    frame(
        "reply-text-area-pixel-size",
        b"\x1b[14t",
        size=(3, 11),
        replies=b"\x1b[4;48;88t",
    ),
)
