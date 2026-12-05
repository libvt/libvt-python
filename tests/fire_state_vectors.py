"""First-party FIRE vectors for buffers, publication, and replica recovery."""

from __future__ import annotations

import typing as t

from tests.fire_vectors import FrameCase, Value, cell, frame, step

# DEC/XTerm alternate buffers, Contour's synchronized-output contract, and
# the libvt working/committed snapshot contract. Keep both sides of the gate.
PUBLICATION_CASES = (
    FrameCase(
        "buffer-47-reset-reconciles-1049-mode",
        (
            step(
                "paint-alternate",
                b"\x1b[?1049haux\x1b[?1049$p",
                alt=True,
                rows=("aux", "", "", ""),
                replies=b"\x1b[?1049;1$y",
            ),
            step(
                "reset-via-47",
                b"\x1b[?47l\x1b[?47$p\x1b[?1047$p\x1b[?1049$p",
                alt=False,
                rows=("root", "", "", ""),
                replies=b"\x1b[?47;2$y\x1b[?1047;2$y\x1b[?1049;2$y",
            ),
        ),
        setup=b"root",
    ),
    FrameCase(
        "buffer-1047-exit-clears-alternate",
        (
            step(
                "paint-alternate", b"\x1b[?1047haux", alt=True, rows=("aux", "", "", "")
            ),
            step(
                "return-primary",
                b"\x1b[?1047l",
                alt=False,
                rows=("root", "", "", ""),
                alternate_buffer_rows=("", "", "", ""),
            ),
        ),
        setup=b"root",
    ),
    FrameCase(
        "buffer-1049-restores-primary-cursor-and-pen",
        (
            step(
                "use-alternate",
                b"\x1b[?1049h\x1b[33maux\x1b[3;4H",
                alt=True,
                cursor=(2, 3),
                rows=("aux", "", "", ""),
            ),
            step(
                "return-primary-and-print",
                b"\x1b[?1049lY",
                alt=False,
                cursor=(1, 3),
                rows=("old", "  Y", "", ""),
                cells=(cell(1, 2, fg="ansi:2"),),
            ),
        ),
        setup=b"old\x1b[2;3H\x1b[32m",
    ),
    FrameCase(
        "buffer-alternate-scroll-does-not-mix-history",
        (
            step(
                "scroll-alternate",
                b"\x1b[?1049hred\r\nblue\r\ngreen",
                alt=True,
                rows=("blue", "green"),
                history=("arch",),
                scrolled_viewport=("blue", "green"),
            ),
            step(
                "restore-primary",
                b"\x1b[?1049l",
                alt=False,
                rows=("bay", "cove"),
                history=("arch",),
                scrolled_viewport=("arch", "bay"),
            ),
        ),
        setup=b"arch\r\nbay\r\ncove",
        size=(2, 8),
    ),
    frame(
        "buffer-ed3-on-alternate-keeps-primary-history",
        b"\x1b[?1049haux\x1b[3J\x1b[?1049l",
        size=(2, 8),
        setup=b"arch\r\nbay\r\ncove",
        rows=("bay", "cove"),
        history=("arch",),
        alt=False,
    ),
    FrameCase(
        "buffer-ris-clears-both-viewports-and-keeps-history",
        (
            step(
                "dirty-alternate",
                b"\x1b[?1049haux\x1b[?25l",
                alt=True,
                rows=("aux", ""),
                cursor_visible=False,
            ),
            step(
                "reset",
                b"\x1bc",
                alt=False,
                rows=("", ""),
                alternate_buffer_rows=("", ""),
                history=("arch",),
                cursor=(0, 0),
                cursor_visible=True,
            ),
        ),
        setup=b"arch\r\nbay\r\ncove",
        size=(2, 8),
    ),
    FrameCase(
        "buffer-cursor-visibility-is-shared-between-screens",
        (
            step("enter-alternate", b"\x1b[?1049h", alt=True, cursor_visible=False),
            step(
                "show-and-close",
                b"\x1b[?25h\x1b[?1049l",
                alt=False,
                cursor_visible=True,
            ),
        ),
        setup=b"\x1b[?25l",
    ),
    FrameCase(
        "publication-holds-title-while-working-metadata-changes",
        (
            step(
                "hold-title",
                b"\x1b[?2026h\x1b]2;after\x07",
                title="after",
                committed_title="before",
            ),
            step(
                "release-title", b"\x1b[?2026l", title="after", committed_title="after"
            ),
        ),
        setup=b"\x1b]2;before\x07",
    ),
    FrameCase(
        "publication-holds-cursor-until-release",
        (
            step(
                "hold-cursor",
                b"\x1b[?2026h\x1b[?25l\x1b[3;4H",
                cursor=(2, 3),
                committed_cursor=(0, 0),
                cursor_visible=False,
                committed_cursor_visible=True,
            ),
            step(
                "release-cursor",
                b"\x1b[?2026l",
                committed_cursor=(2, 3),
                committed_cursor_visible=False,
            ),
        ),
    ),
    FrameCase(
        "publication-holds-history-while-working-viewport-scrolls",
        (
            step(
                "hold-scroll",
                b"\x1b[?2026h\r\nridge",
                rows=("pool", "ridge"),
                committed_rows=("bank", "pool"),
                history=("bank",),
                committed_history=(),
            ),
            step(
                "release-scroll",
                b"\x1b[?2026l",
                committed_rows=("pool", "ridge"),
                committed_history=("bank",),
            ),
        ),
        setup=b"bank\r\npool",
        size=(2, 8),
    ),
    FrameCase(
        "publication-holds-reverse-video",
        (
            step(
                "hold-inversion",
                b"\x1b[?2026h\x1b[?5h",
                reverse_video=True,
                committed_reverse_video=False,
            ),
            step("release-inversion", b"\x1b[?2026l", committed_reverse_video=True),
        ),
        setup=b"\x1b[31;44mA",
    ),
    FrameCase(
        "publication-second-hold-freezes-last-published-frame",
        (
            step(
                "first-release",
                b"\x1b[?2026h\rfox\x1b[?2026l",
                committed_rows=("fox", "", "", ""),
            ),
            step(
                "second-hold",
                b"\x1b[?2026h\rowl",
                rows=("owl", "", "", ""),
                committed_rows=("fox", "", "", ""),
            ),
            step("second-release", b"\x1b[?2026l", committed_rows=("owl", "", "", "")),
        ),
        setup=b"yak",
    ),
    FrameCase(
        "publication-holds-default-foreground-color",
        (
            step(
                "hold-color",
                b"\x1b[?2026h\x1b]10;#305070\x07",
                fg_rgb=(48, 80, 112),
                committed_fg_rgb=(229, 229, 229),
            ),
            step("release-color", b"\x1b[?2026l", committed_fg_rgb=(48, 80, 112)),
        ),
    ),
    FrameCase(
        "publication-holds-cursor-shape-and-blink",
        (
            step(
                "hold-shape",
                b"\x1b[?2026h\x1b[6 q",
                cursor_shape="bar",
                cursor_blinking=False,
                committed_cursor_shape="block",
                committed_cursor_blinking=True,
            ),
            step(
                "release-shape",
                b"\x1b[?2026l",
                committed_cursor_shape="bar",
                committed_cursor_blinking=False,
            ),
        ),
    ),
)


type View = t.Literal["committed", "working"]


class DeltaCase(t.NamedTuple):
    """One independently specified replica update from a real prior snapshot."""

    name: str
    setup: bytes
    update: bytes
    before: dict[str, Value]
    after: dict[str, Value]
    size: tuple[int, int] = (3, 8)
    scrollback: int = 4
    token_view: View = "committed"
    view: View = "committed"


# The libvt ScreenDelta contract supplies the reasons and the update flags.
# Row and history values are worked out from the cursor and scroll operations.
DELTA_CASES = (
    DeltaCase(
        "delta-one-dirty-row-with-restored-cursor",
        b"ink\r\noak\r\npin",
        b"\x1b[2;1HX\x1b[3;4H",
        before={"rows": ("ink", "oak", "pin")},
        after={
            "rows": ("ink", "Xak", "pin"),
            "dirty_rows": (1,),
            "cursor_changed": False,
        },
    ),
    DeltaCase(
        "delta-disjoint-dirty-rows",
        b"ink\r\noak\r\npin",
        b"\x1b[1;2HX\x1b[3;2HY",
        before={"rows": ("ink", "oak", "pin")},
        after={"rows": ("iXk", "oak", "pYn"), "dirty_rows": (0, 2)},
    ),
    DeltaCase(
        "delta-cursor-motion-does-not-dirty-cells",
        b"ink",
        b"\x1b[3;5H",
        before={"rows": ("ink", "", ""), "cursor": (0, 3)},
        after={
            "rows": ("ink", "", ""),
            "cursor": (2, 4),
            "dirty_rows": (),
            "cursor_changed": True,
            "metadata_changed": False,
        },
    ),
    DeltaCase(
        "delta-cursor-visibility-changes-at-same-position",
        b"ink",
        b"\x1b[?25l",
        before={"cursor": (0, 3), "cursor_visible": True},
        after={
            "rows": ("ink", "", ""),
            "cursor": (0, 3),
            "cursor_visible": False,
            "dirty_rows": (),
            "cursor_changed": True,
        },
    ),
    DeltaCase(
        "delta-bracketed-paste-mode-changes-without-edit",
        b"ink",
        b"\x1b[?2004h",
        before={"rows": ("ink", "", "")},
        after={
            "rows": ("ink", "", ""),
            "dirty_rows": (),
            "cursor_changed": False,
            "modes_changed": True,
        },
    ),
    DeltaCase(
        "delta-repeated-mode-set-is-idempotent",
        b"\x1b[?2004hink",
        b"\x1b[?2004h",
        before={"rows": ("ink", "", "")},
        after={"rows": ("ink", "", ""), "has_changes": False, "modes_changed": False},
    ),
    DeltaCase(
        "delta-title-keeps-old-snapshot-and-dirties-metadata-only",
        b"ink\x1b]2;before\x07",
        b"\x1b]2;after\x07",
        before={"rows": ("ink", "", ""), "title": "before"},
        after={
            "rows": ("ink", "", ""),
            "title": "after",
            "dirty_rows": (),
            "metadata_changed": True,
            "appearance_changed": False,
        },
    ),
    DeltaCase(
        "delta-osc7-cwd-decodes-percent-escape",
        b"ink\x1b]7;file:///crate\x07",
        b"\x1b]7;file:///crate%20a\x07",
        before={"cwd": "/crate"},
        after={
            "rows": ("ink", "", ""),
            "cwd": "/crate a",
            "dirty_rows": (),
            "metadata_changed": True,
        },
    ),
    DeltaCase(
        "delta-default-color-changes-appearance-only",
        b"ink",
        b"\x1b]10;#305070\x07",
        before={"rows": ("ink", "", ""), "fg_rgb": (229, 229, 229)},
        after={
            "rows": ("ink", "", ""),
            "fg_rgb": (48, 80, 112),
            "dirty_rows": (),
            "appearance_changed": True,
            "metadata_changed": False,
        },
    ),
    DeltaCase(
        "delta-scroll-reconstructs-viewport-and-history",
        b"bank\r\npool\r\nreed",
        b"\r\nridge",
        before={"rows": ("bank", "pool", "reed"), "history": ()},
        after={
            "rows": ("pool", "reed", "ridge"),
            "history": ("bank",),
            "viewport_scroll_up": 1,
            "new_history": ("bank",),
            "dirty_rows": (2,),
        },
    ),
    DeltaCase(
        "delta-ed3-clears-cached-history",
        b"arch\r\nbay\r\ncove",
        b"\x1b[3J",
        before={"rows": ("bay", "cove"), "history": ("arch",)},
        after={
            "rows": ("bay", "cove"),
            "history": (),
            "history_cleared": True,
            "viewport_scroll_up": 0,
            "dirty_rows": (),
        },
        size=(2, 8),
    ),
    DeltaCase(
        "delta-history-eviction-forces-full-rebuild",
        b"arch\r\nbay",
        b"\r\ncove\r\ndune",
        before={"rows": ("arch", "bay"), "history": ()},
        after={
            "rows": ("cove", "dune"),
            "history": ("bay",),
            "reason": "history_evicted",
            "full_resync": True,
            "dirty_rows": (0, 1),
        },
        size=(2, 8),
        scrollback=1,
    ),
    DeltaCase(
        "delta-single-eviction-removes-old-cached-row",
        b"arch\r\nbay\r\ncove",
        b"\r\ndune",
        before={"rows": ("bay", "cove"), "history": ("arch",)},
        after={
            "rows": ("cove", "dune"),
            "history": ("bay",),
            "history_evicted": 1,
            "viewport_scroll_up": 1,
            "new_history": ("bay",),
            "dirty_rows": (1,),
        },
        size=(2, 8),
        scrollback=1,
    ),
    DeltaCase(
        "delta-token-view-mismatch-rebuilds-working-rows",
        b"ink",
        b"\x1b[?2026h\r\x1b[2Koak",
        before={"rows": ("ink", "", "")},
        after={
            "rows": ("oak", "", ""),
            "reason": "terminal_mismatch",
            "full_resync": True,
        },
        view="working",
    ),
    DeltaCase(
        "delta-ris-invalidates-old-epoch",
        b"ink\r\noak\r\npin",
        b"\x1bc",
        before={"rows": ("ink", "oak", "pin")},
        after={"rows": ("", "", ""), "reason": "epoch_changed", "full_resync": True},
    ),
    DeltaCase(
        "delta-open-update-keeps-committed-token",
        b"ink",
        b"\x1b[?2026h\r\x1b[2Koak",
        before={"rows": ("ink", "", ""), "cursor": (0, 3)},
        after={
            "rows": ("ink", "", ""),
            "cursor": (0, 3),
            "dirty_rows": (),
            "has_changes": False,
        },
    ),
    DeltaCase(
        "delta-open-update-reaches-working-replica",
        b"\x1b[?2026hink",
        b"\r\x1b[2Koak",
        before={"rows": ("ink", "", "")},
        after={"rows": ("oak", "", ""), "dirty_rows": (0,), "has_changes": True},
        token_view="working",
        view="working",
    ),
)
