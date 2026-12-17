"""Tests for ``libghostty-vt`` differential corpus and split-chunk determinism."""

from __future__ import annotations

import pathlib

import pytest

import libvt
from libvt.config import Config, Profile, ScreenBehavior
from tests._ghostty_vt import (
    GhosttyVtSession,
    RecordedTrace,
    TraceStep,
    _normalize_ghostty_wide,
    assert_ghostty_differential_parity,
    assert_prefix_determinism,
    load_corpus_jsonl,
    load_jsonl_trace,
    load_optional_ghostty_vt,
    pack_ghostty_mode,
)

_CORPUS_DIR = pathlib.Path(__file__).resolve().parent / "fixtures" / "ghostty_corpus"
_PERMANENT_TRACE_NAMES = (
    "tmux_popup_lifecycle",
    "nvim_edit_scroll_exit",
    "resize_mid_sync_wide",
)


def _load_all_corpus_traces() -> tuple[RecordedTrace, ...]:
    permanent = tuple(
        load_jsonl_trace(_CORPUS_DIR / f"{name}.jsonl")
        for name in _PERMANENT_TRACE_NAMES
    )
    core = load_corpus_jsonl(_CORPUS_DIR / "core_sessions.jsonl")
    return (*permanent, *core)


def test_ghostty_mode_packing_and_oracle_loading(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """Pack modes per ``modes.h`` and fail loud when a configured library is absent."""
    assert pack_ghostty_mode(2027, ansi=False) == 2027
    assert pack_ghostty_mode(2026, ansi=False) == 2026
    assert pack_ghostty_mode(4, ansi=True) == (4 | (1 << 15))
    assert pack_ghostty_mode(20, ansi=True) == (20 | (1 << 15))

    monkeypatch.delenv("LIBGHOSTTY_VT_PATH", raising=False)
    assert load_optional_ghostty_vt() is None

    monkeypatch.setenv("LIBGHOSTTY_VT_PATH", "   ")
    assert load_optional_ghostty_vt() is None

    missing = tmp_path / "missing-libghostty-vt.so"
    monkeypatch.setenv("LIBGHOSTTY_VT_PATH", str(missing))
    with pytest.raises(FileNotFoundError, match="LIBGHOSTTY_VT_PATH"):
        load_optional_ghostty_vt()


def test_recorded_jsonl_corpus_prefix_determinism() -> None:
    """Every recorded ``.jsonl`` corpus trace is chunk-boundary deterministic."""
    traces = _load_all_corpus_traces()
    names = [trace.name for trace in traces]
    assert len(traces) >= 30
    assert len(names) == len(set(names))
    for required in _PERMANENT_TRACE_NAMES:
        assert required in names

    for trace in traces:
        assert_prefix_determinism(
            trace.steps,
            rows=trace.rows,
            cols=trace.cols,
            scrollback=trace.scrollback,
            profile=trace.profile,
        )

    # Verify exact FIFO scrollback eviction on libvt (Ghostty prunes by whole page).
    evict = next(t for t in traces if t.name == "scrollback_eviction_order")
    term = libvt.Terminal(
        rows=evict.rows, cols=evict.cols, config=Config(scrollback=evict.scrollback)
    )
    for step in evict.steps:
        if step.kind == "write":
            term.feed(step.data)
    frame = term.frame
    assert tuple(row.text for row in frame.history) == ("r2", "r3", "r4")
    assert frame.lines == ("r5", "r6")


def test_jsonl_trace_loader_rejects_malformed_records(tmp_path: pathlib.Path) -> None:
    """Corpus loaders validate header types, geometry bounds, and checkpoints."""
    bad_cases: tuple[tuple[str, str, type[Exception]], ...] = (
        ("not_dict.jsonl", '["not-a-dict"]\n', ValueError),
        (
            "no_checkpoint.jsonl",
            '{"type":"header","name":"x","rows":2,"cols":4}\n',
            ValueError,
        ),
        (
            "bool_rows.jsonl",
            (
                '{"type":"header","name":"x","rows":true,"cols":4}\n'
                '{"type":"checkpoint"}\n'
            ),
            ValueError,
        ),
        (
            "zero_cols.jsonl",
            '{"type":"header","name":"x","rows":2,"cols":0}\n{"type":"checkpoint"}\n',
            ValueError,
        ),
        (
            "neg_scrollback.jsonl",
            (
                '{"type":"header","name":"x","rows":2,"cols":4,"scrollback":-1}\n'
                '{"type":"checkpoint"}\n'
            ),
            ValueError,
        ),
        (
            "both_hex_utf8.jsonl",
            (
                '{"type":"header","name":"x","rows":2,"cols":4}\n'
                '{"type":"write","hex":"41","utf8":"A"}\n'
                '{"type":"checkpoint"}\n'
            ),
            ValueError,
        ),
        (
            "bad_resize.jsonl",
            (
                '{"type":"header","name":"x","rows":2,"cols":4}\n'
                '{"type":"resize","rows":0,"cols":4}\n'
                '{"type":"checkpoint"}\n'
            ),
            ValueError,
        ),
        (
            "empty_name.jsonl",
            '{"type":"header","name":"  ","rows":2,"cols":4}\n{"type":"checkpoint"}\n',
            ValueError,
        ),
        (
            "bad_compare_scrollback.jsonl",
            (
                '{"type":"header","name":"x","rows":2,"cols":4,'
                '"compare_scrollback":"yes"}\n{"type":"checkpoint"}\n'
            ),
            TypeError,
        ),
        (
            "step_not_dict.jsonl",
            '{"type":"header","name":"x","rows":2,"cols":4}\n123\n',
            TypeError,
        ),
    )
    for filename, payload, exc_type in bad_cases:
        p = tmp_path / filename
        p.write_text(payload, encoding="utf-8")
        with pytest.raises(exc_type, match=r".+"):
            load_jsonl_trace(p)

    corpus_bad = tmp_path / "bad_corpus.jsonl"
    corpus_bad.write_text('{"name":"x","rows":2,"cols":4,"steps":[]}\n')
    with pytest.raises(ValueError, match="checkpoint"):
        load_corpus_jsonl(corpus_bad)
    corpus_bad.write_text('["not-a-dict"]\n')
    with pytest.raises(TypeError, match="JSON object"):
        load_corpus_jsonl(corpus_bad)


@pytest.mark.ghostty
def test_differential_corpus_against_libghostty_vt() -> None:
    """Compare ``libvt`` against compiled ``libghostty-vt`` whole and 1-byte split."""
    library = load_optional_ghostty_vt()
    if library is None:
        pytest.skip("LIBGHOSTTY_VT_PATH is not set to a compiled libghostty-vt binary")

    for trace in _load_all_corpus_traces():
        assert_ghostty_differential_parity(library, trace, chunk_sizes=(None, 1))


@pytest.mark.ghostty
def test_ghostty_keeps_written_spaces_separate_from_unused_cells() -> None:
    """A printed space survives text extraction and EL's erased cells stay empty."""
    library = load_optional_ghostty_vt()
    if library is None:
        pytest.skip("LIBGHOSTTY_VT_PATH is not set")
    for chunks in ((b"A  \r\nB\x1b[K",), tuple(bytes((b,)) for b in b"A  \r\nB\x1b[K")):
        with GhosttyVtSession(library, rows=3, cols=8) as session:
            for chunk in chunks:
                session.feed(chunk)
            frame = session.snapshot()
            assert frame.lines == ("A  ", "B", "")
            assert (frame.cursor_row, frame.cursor_col, frame.pending_wrap) == (
                1,
                1,
                False,
            )


@pytest.mark.ghostty
def test_ghostty_alt_screen_cursor_preservation_matches_profile_option() -> None:
    """Profile ``preserve_alternate_cursor`` matches Ghostty ``?1049h``."""
    library = load_optional_ghostty_vt()
    if library is None:
        pytest.skip("LIBGHOSTTY_VT_PATH is not set")

    trace = RecordedTrace(
        name="alt_screen_preserve_cursor",
        rows=3,
        cols=10,
        profile=Profile(screen=ScreenBehavior(preserve_alternate_cursor=True)),
        steps=(
            TraceStep(kind="write", data=b"MAIN1\r\nMAIN2"),
            TraceStep(kind="checkpoint"),
            TraceStep(kind="write", data=b"\x1b[?1049hALT1"),
            TraceStep(kind="checkpoint"),
            TraceStep(kind="write", data=b"\x1b[?1049l"),
            TraceStep(kind="checkpoint"),
        ),
    )
    assert_ghostty_differential_parity(library, trace, chunk_sizes=(None, 1))

    # The default profile intentionally homes the alternate screen cursor on ?1049h.
    default_vt = libvt.Terminal(rows=3, cols=10)
    default_vt.feed(b"MAIN1\r\nMAIN2\x1b[?1049hALT1")
    default_frame = default_vt.frame
    assert default_frame.lines == ("ALT1", "", "")
    assert default_frame.cursor is not None
    assert (default_frame.cursor.row, default_frame.cursor.col) == (0, 4)


def test_ghostty_cell_wide_normalization_and_sync_hold_isolation() -> None:
    """Cell-shape mapping and mid-``?2026`` holds stay chunk-deterministic."""
    assert _normalize_ghostty_wide(
        0, narrow_val=0, wide_val=1, tail_val=2, head_val=3
    ) == (1, "normal")
    assert _normalize_ghostty_wide(
        1, narrow_val=0, wide_val=1, tail_val=2, head_val=3
    ) == (2, "wide")
    assert _normalize_ghostty_wide(
        2, narrow_val=0, wide_val=1, tail_val=2, head_val=3
    ) == (0, "continuation")
    assert _normalize_ghostty_wide(
        3, narrow_val=0, wide_val=1, tail_val=2, head_val=3
    ) == (0, "spacer")
    with pytest.raises(ValueError, match="GhosttyCellWide"):
        _normalize_ghostty_wide(99, narrow_val=0, wide_val=1, tail_val=2, head_val=3)

    steps = (
        TraceStep(
            kind="write",
            data="\x1b[31mAB\x1b[39;42mC界\x1b[0m\r\n\x1b[44m🚀Z\x1b[0m\r\nL3".encode(),
        ),
        TraceStep(kind="checkpoint"),
        TraceStep(kind="write", data=b"\x1b[?2026h\x1b[1;1HHELD"),
        TraceStep(kind="checkpoint"),
        TraceStep(kind="write", data=b"\x1b[?2026l"),
        TraceStep(kind="checkpoint"),
    )
    assert_prefix_determinism(steps, rows=2, cols=4, scrollback=16)

    vt = libvt.Terminal(rows=2, cols=4, config=Config(scrollback=16))
    vt.feed(steps[0].data)
    published = vt.frame
    assert tuple(row.wrapped for row in published.history) == (True, False)
    assert [(c.width, c.role) for c in published.history[0]] == [
        (1, "normal"),
        (1, "normal"),
        (1, "normal"),
        (0, "spacer"),
    ]
    assert [(c.width, c.role) for c in published.history[1]] == [
        (2, "wide"),
        (0, "continuation"),
        (1, "normal"),
        (1, "normal"),
    ]
    assert [(c.width, c.role) for c in published[0]] == [
        (2, "wide"),
        (0, "continuation"),
        (1, "normal"),
        (1, "normal"),
    ]

    vt.feed(steps[2].data)
    assert vt.sync_hold is not None
    assert vt.frame.lines == published.lines
    assert vt.working_frame().lines == ("HELD", "L3")

    vt.feed(steps[4].data)
    assert vt.sync_hold is None
    assert vt.frame.lines == ("HELD", "L3")


@pytest.mark.ghostty
def test_ghostty_wide_spacers_styled_history_and_sync_hold() -> None:
    """Compare wide cell roles, styled scrollback, and ``?2026`` holds."""
    library = load_optional_ghostty_vt()
    if library is None:
        pytest.skip("LIBGHOSTTY_VT_PATH is not set")

    trace = RecordedTrace(
        name="wide_spacers_styled_history_sync_hold",
        rows=2,
        cols=4,
        scrollback=16,
        steps=(
            TraceStep(
                kind="write",
                data="\x1b[31mAB\x1b[39;42mC界\x1b[0m\r\n\x1b[44m🚀Z\x1b[0m\r\nL3".encode(),
            ),
            TraceStep(kind="checkpoint"),
            TraceStep(kind="write", data=b"\x1b[?2026h\x1b[1;1HHELD"),
            TraceStep(kind="checkpoint"),
            TraceStep(kind="write", data=b"\x1b[?2026l"),
            TraceStep(kind="checkpoint"),
        ),
    )
    assert_ghostty_differential_parity(library, trace, chunk_sizes=(None, 1))
