"""Compare saved and live terminals, including older files and partial controls."""

from __future__ import annotations

import concurrent.futures
import io
import json
import pathlib
import random
import typing as t

import pytest

import libvt as vt
from libvt import _checkpoint, profiles, recording
from libvt.config import Identity, Profile, QueryBehavior
from libvt.errors import CheckpointError
from libvt.frame import Cell, CellPixels, Row
from libvt.recording import Checkpoint
from tests import (
    checkpoint_contract as cc,
    contract_streams,
    implementation_contract as ic,
)

HERE = pathlib.Path(__file__).resolve().parent
DATA = HERE / "data"
PAGE = HERE.parent / "docs" / "topics" / "checkpoint-format.md"
CORPUS = contract_streams.corpus()

COMPATIBILITY_STREAMS = (
    "hand/synchronized-update",
    "flavour/ckptmix-901-1",
    "flavour/reflow-901-0",
    "hand/links",
    "hand/alternate-screen",
    "hand/titles-and-prompt-marks",
)


@pytest.mark.slow  # Cross-read each corpus cut in fresh interpreters.
def test_the_whole_corpus_checkpoints_and_restores_the_same_everywhere() -> None:
    """Match bytes across read splits, process histories and engines, then resume."""
    implementations = ("python", "native") if ic.engine_library() else ("python",)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {
            (name, earlier): pool.submit(cc.run_worker, name, earlier=earlier)
            for name in implementations
            for earlier in (0, cc.EARLIER)
        }
        written = {pair: job.result() for pair, job in jobs.items()}
        reference = written["python", 0]
        assert reference["pending"] > 100
        assert reference["held"] > 30
        assert reference["both"] > 15
        assert len(reference["final"]) > 50
        for (writer, earlier), result in written.items():
            assert result["active"] == (writer == "native")
            assert (result["applied"] > 0) == (writer == "native")
            assert result["checkpoints"].keys() == reference["checkpoints"].keys()
            for key, payload_ in result["checkpoints"].items():
                assert payload_ == reference["checkpoints"][key], (writer, earlier, key)
            assert result["final"] == reference["final"]
        restored = {
            (writer, reader): pool.submit(
                cc.run_worker, reader, saved=written[writer, 0]["checkpoints"]
            )
            for writer in implementations
            for reader in implementations
        }
        for (writer, reader), job in restored.items():
            resumed = job.result()
            assert (resumed["applied"] > 0) == (reader == "native")
            assert resumed["final"] == reference["final"], (writer, reader)


PREFIX = (
    b"line one\r\nline two\r\nline three\r\nline four\r\nline five\r\nline six\r\n"
    b"\x1b]0;saved title\x07\x1b[1;31mred\x1b[0m \xe6\xbc\xa2\xe5\xad\x97 wide\r\n"
    b"\x1b]8;id=a;https://example.com/x\x1b\\link text\x1b]8;;\x1b\\ plain\r\n"
    b"\x1b[4mover\x1b[24m\x1b[38;2;10;20;30mrgb\x1b[0m\x1b[3;5H"
    b"\x1b[?2026hheld \xe6\xbc\xa2 text\x1b[1;1Hhead\x1b[3"
)
LIMITS = vt.Limits(max_continuation_bytes=16)


def rich() -> vt.Terminal:
    """Build a terminal inside a held update with a partial sequence and history."""
    term = vt.Terminal(rows=6, cols=20, config=vt.Config(scrollback=20, limits=LIMITS))
    term.feed(PREFIX)
    assert term.sync_hold is not None and not term.at_ground_state
    return term


def file_bytes(checkpoint: Checkpoint, tmp_path: pathlib.Path) -> bytes:
    """Write a checkpoint to a file and read the file back."""
    path = tmp_path / "state.vtc"
    checkpoint.save(path)
    return path.read_bytes()


def legacy(term: vt.Terminal) -> bytes:
    """Write the object-graph payload of format 1, as releases before this one did."""
    term._quiesce_native()
    return recording._encode(recording._state(term))


def payload(term: vt.Terminal) -> bytes:
    """Write the format 2 payload."""
    return term.checkpoint()._data


def restore(raw: bytes, limits: vt.Limits = LIMITS) -> vt.Terminal:
    """Restore a payload under the given recipient limits."""
    return Checkpoint(raw, limits).restore()


def tell(term: vt.Terminal) -> dict[str, object]:
    """Read what a continued terminal shows: screen, history, cursor, title, replies."""
    frame = term.frame
    return {
        "lines": list(frame.lines),
        "history": [row.text for row in frame.history],
        "cursor": list(frame.cursor.position) if frame.cursor else None,
        "title": frame.title,
        "replies": term.take_replies().hex(),
        "vt": frame.to_vt().hex(),
    }


def test_the_file_names_its_format_and_holds_canonical_json(
    tmp_path: pathlib.Path,
) -> None:
    """Format 2 states its number, its schema, and one canonical JSON document."""
    raw = file_bytes(rich().checkpoint(), tmp_path)
    header, _, body = raw.partition(b"\n")
    parts = header.split()
    assert parts[:5] == [b"libvt", b"checkpoint", b"2", b"state/2", b"unicode-17.0"]
    assert int(parts[5]) == len(body)
    document = json.loads(body)
    assert sorted(document) == [
        "buffers", "config", "format", "links", "parser",
        "published", "rows", "terminal", "unicode",
    ]  # fmt: skip
    again = json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    assert again.encode() == body


def test_the_document_holds_no_program_objects_or_run_local_counters() -> None:
    """Keys are field names: no class names, no source or serial counters."""
    text = payload(rich()).decode()
    document = json.loads(text)
    keys: set[str] = set()

    def walk(value: object) -> None:
        if isinstance(value, dict):
            keys.update(value)
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(document)
    assert not {"serial", "source", "scope", "token_serial", "pubs"} & keys
    assert not any(k.startswith("_") for k in keys)
    classes = {"Row", "PackedRow", "Cell", "Style", "Hyperlink", "Terminal", "Grid"}
    assert not {c for c in classes if f'"{c}"' in text or f"libvt.{c}" in text}
    assert "libvt." not in text and "<" not in text and "0x" not in text
    assert document["terminal"]["hold"] == {"epoch": 0}


def test_a_restored_terminal_saves_the_bytes_it_was_restored_from() -> None:
    """Saving a restored terminal writes the bytes it came from, even mid-sequence."""
    term = rich()
    first = payload(term)
    again = payload(restore(first))
    assert again == first
    assert payload(restore(again)) == first


def test_rows_decode_to_the_cells_the_packed_layout_holds() -> None:
    """Every restored row holds the same cells as the row it was written from."""
    term = rich()
    term.feed(b";4HZ\x1b[?2026l\x1b[2J" + "界é🇺🇸‍".encode() * 3)
    term.feed(b"\x1b[7m\x1b[1;5r\n\n\n\n\x1b[?1049h\x1b[31;42mhi\x1b[?1049l")
    term.feed(b'\x1b[1"qguard\x1b[0"q open')
    back = restore(payload(term))

    def read(row: Row) -> tuple[tuple[tuple[Cell, int], ...], bool, int]:
        # Row and cell equality leave out the identities used for tracking changes.
        return tuple((c, c._origin) for c in row.cells), row.wrapped, row.identity

    assert term.frame.grid
    for was, now in (
        (term.frame.grid, back.frame.grid),
        (term.frame.history, back.frame.history),
    ):
        assert [read(r) for r in was] == [read(r) for r in now]
    assert [read(r) for r in term._primary.lines] == [
        read(r) for r in back._primary.lines
    ]
    assert tell(term) == tell(back)


def test_hyperlinks_keep_their_runs_across_a_restore() -> None:
    """A link open at the cut, and two equal links side by side, charge as before."""
    config = vt.Config(scrollback=0, limits=LIMITS)
    streams = [
        b"\x1b]8;;http://a.test/x\x1b\\ab",
        b"\x1b]8;;http://a.test/x\x1b\\ab\x1b]8;;http://a.test/x\x1b\\cd",
    ]
    for head in streams:
        whole = vt.Terminal(rows=2, cols=8, config=config)
        whole.feed(head + b"ef\x1b]8;;\x1b\\g")
        cut = vt.Terminal(rows=2, cols=8, config=config)
        cut.feed(head)
        resumed_ = restore(payload(cut))
        resumed_.feed(b"ef\x1b]8;;\x1b\\g")
        charge = [r._retained_bytes for r in whole.frame.grid]
        assert [r._retained_bytes for r in resumed_.frame.grid] == charge
    one = vt.Terminal(rows=1, cols=8, config=config)
    one.feed(streams[1])
    two = vt.Terminal(rows=1, cols=8, config=config)
    two.feed(streams[0] + b"cd")
    assert one.frame.grid[0]._retained_bytes > two.frame.grid[0]._retained_bytes


def test_the_row_table_holds_each_row_value_once() -> None:
    """Equal rows are one entry, however many holders and objects the state had."""
    for name in COMPATIBILITY_STREAMS:
        stream = CORPUS[name]
        data, _ = cc.plan(stream)
        term = cc.reach(stream, len(data), "whole")
        table = _checkpoint.capture(term)["rows"]
        assert isinstance(table, list)
        values = {json.dumps(row, sort_keys=True) for row in table}
        assert len(values) == len(table), name


@pytest.mark.parametrize(
    "profile",
    [
        profiles.DEFAULT,
        profiles.XTERM,
        profiles.LINUX_CONSOLE,
        profiles.KITTY,
        profiles.GHOSTTY,
        Profile(queries=QueryBehavior(terminfo_name="guest", sixel_registers=4)),
        Profile(identity=Identity(da1=b"x" * 65_537)),
        Profile(
            queries=QueryBehavior(sixel_registers=2**31, maximum_sixel_registers=2**31)
        ),
    ],
    ids=[
        "default",
        "xterm",
        "linux",
        "kitty",
        "ghostty",
        "custom",
        "attributes",
        "registers",
    ],
)
def test_a_recording_resumes_with_the_original_queries(
    profile: Profile, tmp_path: pathlib.Path
) -> None:
    """A named terminfo entry and an absent SIXEL palette can coexist."""
    term = vt.Terminal(
        rows=2,
        cols=8,
        config=vt.Config(profile=profile, limits=vt.Limits(max_reply_bytes=70_000)),
    )
    term.feed(b"demo")
    resumed = Checkpoint.load(
        io.BytesIO(file_bytes(term.checkpoint(), tmp_path)),
        limits=vt.Limits(max_reply_bytes=70_000),
    ).restore(limits=vt.Limits(max_reply_bytes=70_000))
    query = b"\x1bP+q544e\x1b\\\x1b[?1;1;0S\x1b[c"
    with term.record() as journal:
        term.feed(query)
    resumed.feed(query)
    reply = term.take_replies()
    assert resumed.take_replies() == reply
    assert journal.replay(chunk_size=1).take_replies() == reply
    assert resumed._config.profile == profile


def test_the_recording_header_identifies_a_format_two_initial_state(
    tmp_path: pathlib.Path,
) -> None:
    """Older readers can stop before decoding an unsupported journal."""
    path = tmp_path / "trace.vtr"
    term = vt.Terminal(rows=2, cols=8)
    with term.record() as journal:
        term.feed(b"resume")
    journal.save(path)
    raw = path.read_bytes()
    assert raw.startswith(b"libvt recording 2 journal/2 unicode-17.0 ")
    assert recording.Recording.load(path).replay().frame == term.frame
    old = raw.replace(b"2 journal/2", b"1 published-frame/1", 1)
    with pytest.raises(CheckpointError, match="initial state"):
        recording.Recording.load(io.BytesIO(old))


@pytest.mark.parametrize("cols", [8, 128])
def test_an_erased_image_keeps_all_its_visibility_bits(cols: int) -> None:
    """An erased cell can leave a mask larger than a machine word."""
    from libvt.frame import CellPixels

    term = vt.Terminal(rows=cols, cols=cols, cell_pixels=CellPixels(8, 16))
    term.feed(f'\x1bPq"1;1;{cols * 8};{cols * 16}#1!24~-!24~\x1b\\\x1b[2;2HX'.encode())
    mask = term.frame.graphics[0].visible_mask
    assert mask is not None and mask.bit_length() == cols**2
    resumed = restore(payload(term), vt.Limits())
    assert resumed.frame.graphics == term.frame.graphics
    assert payload(resumed) == payload(term)


def test_restoring_saved_modes_applies_them_in_save_order() -> None:
    """Restoring origin mode before switching screens moves the saved cursor."""
    term = vt.Terminal(rows=2, cols=8)
    term.feed(b"\x1b[?1049h\x1b[?1049s\x1b[?6h\x1b[?6s\x1b[?6l\x1b[?1049lhello")
    resumed = restore(payload(term))
    tail = b"\x1b[?r\x1b[?1049lX"
    with term.record() as journal:
        term.feed(tail)
    resumed.feed(tail)
    assert term.frame.lines == ("helloX", "")
    assert resumed.frame == journal.replay(chunk_size=1).frame == term.frame


def test_an_unnamed_chunk_finishes_the_latest_upload() -> None:
    """Upload identifiers need not increase with time."""
    term = vt.Terminal(rows=2, cols=6)
    term.feed(
        b"\x1b_Ga=T,i=42,f=24,s=2,v=1,m=1,C=1;YWJj\x1b\\"
        b"\x1b_Ga=T,i=7,f=24,s=2,v=1,m=1,C=1;MTIz\x1b\\"
    )
    resumed = restore(payload(term))
    tail = b"\x1b_Gm=0;NDU2\x1b\\"
    with term.record() as journal:
        term.feed(tail)
    resumed.feed(tail)
    for result in (term, resumed, journal.replay()):
        assert result.take_replies() == b"\x1b_Gi=7;OK\x1b\\"
        assert result.frame.graphics[0].image_id == 7


@pytest.mark.parametrize("marks", [0, 1, 100])
def test_finished_command_costs_one_record_after_restoring(marks: int) -> None:
    """An observer that can hold the live frame also holds the restored one."""
    from libvt.observation import frame_bytes

    config = vt.Config(limits=vt.Limits(max_shell_marks=marks))
    term = vt.Terminal(rows=1, cols=4, config=config)
    term.feed(b"\x1b]133;C\x07A\x1b]133;D;0\x07")
    resumed = term.checkpoint().restore()
    term.feed(b"B")
    with resumed.observe(max_bytes=frame_bytes(term.frame)) as watcher:
        resumed.feed(b"B")
        seen = watcher.wait_for("AB", timeout=0)
    assert seen.shell == term.frame.shell
    assert frame_bytes(seen) == frame_bytes(term.frame)


def test_shell_and_graphics_keep_their_protocol_integer_ranges() -> None:
    """OSC 133 can report a Windows exit status. An image can use the lowest z index."""
    term = vt.Terminal(rows=3, cols=8)
    term.feed(
        b"\x1b]133;C\aOK\x1b]133;D;3221225477\a"
        b"\x1b_Ga=T,i=4,z=-2147483648,f=24,s=1,v=1,C=1;YWJj\x1b\\"
    )
    command = term.frame.shell.last_finished
    assert command is not None and command.exit_code == 3221225477
    assert term.frame.graphics[0].z_index == -(1 << 31)
    assert restore(payload(term)).frame == term.frame


def test_an_approved_title_fits_the_checkpoint() -> None:
    """An OSC limit above one mebibyte also permits saving the title."""
    title = "x" * (2**20 + 1)
    config = vt.Config(limits=vt.Limits(max_osc_bytes=len(title) + 2))
    term = vt.Terminal(rows=1, cols=2, config=config)
    term.feed(b"\x1b]2;" + title.encode() + b"\x07")
    assert term.frame.title == title
    resumed = term.checkpoint().restore(limits=config.limits)
    assert resumed.frame.title == title


def test_cell_pixels_are_independent_of_the_grid_size() -> None:
    """Cell dimensions are counts, even above the signed 32-bit range."""
    pixels = CellPixels(2**31, 20)
    term = vt.Terminal(rows=1, cols=2, cell_pixels=pixels)
    assert term.checkpoint().restore().frame.cell_pixels == pixels


def test_a_placement_keeps_its_layer_and_offset() -> None:
    """The graphics protocol accepts signed ten-digit values."""
    term = vt.Terminal(rows=2, cols=4)
    term.feed(b"\x1b_Ga=T,i=4,V=-2147483648,z=2147483648,f=24,s=1,v=1,C=1;YWJj\x1b\\")
    (placement,) = term.frame.graphics
    assert placement.z_index == 2**31
    assert placement.offset.row == -(2**31)
    assert term.checkpoint().restore().frame.graphics == (placement,)


def test_a_padded_image_id_survives_an_upload_in_progress() -> None:
    """A long decimal spelling in an APC still names the same image."""
    term = vt.Terminal(rows=2, cols=4)
    term.feed(b"\x1b_Ga=T,i=" + b"0" * 65_536 + b"4,f=24,s=2,v=1,m=1;YWJj\x1b\\")
    resumed = term.checkpoint().restore()
    for child in (term, resumed):
        child.feed(b"\x1b_Gm=0;NDU2\x1b\\")
        assert child.frame.graphics[0].image_id == 4
    assert resumed.frame == term.frame


def test_a_link_fits_the_same_osc_limit_after_saving() -> None:
    """A long URL within the default OSC budget stays attached to its cell."""
    term = vt.Terminal(rows=1, cols=6)
    uri = b"https://example.org/".ljust(65537, b"a")
    term.feed(b"\x1b]8;;" + uri + b"\ax\x1b]8;;\a")
    link = restore(payload(term)).frame[0, 0].hyperlink
    assert link is not None and link.uri == uri.decode()


def test_resizing_during_a_hold_retains_both_published_buffers() -> None:
    """The prior inactive viewport is part of the saved state even without history."""
    config = vt.Config(scrollback=0, limits=vt.Limits(max_scrollback_bytes=0))
    term = vt.Terminal(rows=100, cols=640, config=config)
    term.feed(b"\x1b[44m\x1b[2J\x1b[?2026h")
    term.resize(rows=2, cols=8, reflow=False)
    resumed = term.checkpoint().restore()
    assert resumed.frame == term.frame
    assert resumed.working_frame() == term.working_frame()
    for endpoint in (term, resumed):
        endpoint.feed(b"\x1b[?2026l")
    assert resumed.frame == term.frame


def test_a_line_deletion_saves_the_same_rows_across_reads() -> None:
    """Changing the read boundary cannot change the saved row identities."""
    whole = vt.Terminal(rows=2, cols=4)
    split = vt.Terminal(rows=2, cols=4)
    whole.feed(b"A\x1b[M")
    split.feed(b"A")
    split.feed(b"\x1b[M")
    assert payload(whole) == payload(split)


def test_a_pending_dcs_keeps_its_intermediate_bytes() -> None:
    """A DCS header may use the parser's full parameter budget."""
    limits = vt.Limits(max_continuation_bytes=1024)
    term = vt.Terminal(rows=1, cols=5, config=vt.Config(limits=limits))
    term.feed(b"\x1bP" + b" " * 17 + b"q")
    saved = term.checkpoint()
    resumed = saved.restore(limits=limits)
    assert payload(resumed) == payload(term)
    for child in term, resumed:
        child.feed(b"\x1b\\text")
        assert child.frame.lines == ("text",)


def test_a_full_keyboard_stack_can_seed_a_recording() -> None:
    """The base flags do not count against the push limit."""
    limits = vt.Limits(max_keyboard_depth=4096)
    term = vt.Terminal(rows=1, cols=3, config=vt.Config(limits=limits))
    term.feed(b"\x1b[>3u" * limits.max_keyboard_depth)
    with term.record() as journal:
        term.feed(b"\x1b[<1u\x1b[?u")
    assert journal.complete
    assert journal.replay().take_replies() == term.take_replies() == b"\x1b[?3u"


def test_history_can_be_wider_than_the_new_viewport_budget() -> None:
    """A recipient can keep the old line when narrowing without reflow."""
    term = vt.Terminal(rows=1, cols=12)
    term.feed(b"full-width\r\nnext")
    term.resize(rows=1, cols=4, reflow=False)
    saved = term.checkpoint()
    small = saved.restore(limits=vt.Limits(max_cells=4))
    assert small.frame == term.frame
    assert len(small.frame.history[0]) == 12
    assert small.frame.history[0].text == "full-width"
    assert small.checkpoint().restore().frame == term.frame
    with pytest.raises(CheckpointError, match="scrollback"):
        saved.restore(limits=vt.Limits(max_cells=4, max_scrollback_bytes=1))


def test_a_narrowed_terminal_keeps_tab_stops_past_its_edge() -> None:
    """A stop the terminal no longer shows comes back when it widens again."""
    term = vt.Terminal(rows=2, cols=144)
    term.resize(rows=2, cols=7, reflow=True)
    assert max(term._primary.tabs) > 7
    small = restore(payload(term), limits=vt.Limits(max_cells=14))
    assert small.frame == term.frame and small._primary.tabs == term._primary.tabs
    assert small.checkpoint().restore()._primary.tabs == term._primary.tabs
    back = restore(payload(term))
    assert back._primary.tabs == term._primary.tabs
    term.resize(rows=2, cols=60, reflow=True)
    back.resize(rows=2, cols=60, reflow=True)
    assert back._primary.tabs == term._primary.tabs


def test_a_saved_cursor_keeps_the_link_that_was_open_when_it_was_saved() -> None:
    """DECRC after a restore brings back the link object the cells already hold.

    The cells ``ab`` and the saved cursor hold one link object. After DECRC the next
    cells take it again and join the run, so the run is charged once, as it was before
    the save and restore.
    """
    config = vt.Config(scrollback=0, limits=LIMITS)
    head = b"\x1b]8;;http://a.test/x\x1b\\ab\x1b7\x1b]8;;\x1b\\xy"
    whole = vt.Terminal(rows=2, cols=8, config=config)
    whole.feed(head + b"\x1b8ef")
    cut = vt.Terminal(rows=2, cols=8, config=config)
    cut.feed(head)
    back = restore(payload(cut))
    back.feed(b"\x1b8ef")
    assert tell(back) == tell(whole)
    assert [r._retained_bytes for r in back.frame.grid] == [
        r._retained_bytes for r in whole.frame.grid
    ]


def test_a_restored_terminal_skips_a_publication_the_original_skips() -> None:
    """The rows kept for the inactive buffer stay the buffer's own across a restore.

    A terminal publishes again, even when nothing changed, if those rows are not
    the same objects as the inactive buffer's rows. The history rows are the ones
    that compress, so a restore that rebuilt them as new objects published again.
    """
    config = vt.Config(scrollback=20, limits=LIMITS)
    term = vt.Terminal(rows=3, cols=40, config=config)
    term.feed(b"one\r\ntwo\r\nthree\r\nfour\r\nfive\r\n\x1b[?1049hx")
    assert term._primary.history and term._alt
    assert document_of(term)["terminal"]["inactive_current"] is True
    back = restore(payload(term))
    for each in (term, back):
        before = each.frame.revision.serial
        each.feed(b"\x1b[0m")
        assert each.frame.revision.serial == before
    kept = [*back._primary.history, *back._primary.lines]
    assert all(a is b for a, b in zip(back._inactive_rows, kept, strict=True))


def test_restoring_a_replaced_inactive_buffer_keeps_the_pending_change() -> None:
    """Clearing a blank alternate buffer replaces its rows during a held update."""
    term = vt.Terminal(rows=2, cols=6)
    term.feed(b"\x1b[?2026h\x1b[?1049h\x1b[?1049l")
    assert document_of(term)["terminal"]["inactive_current"] is False
    back = restore(legacy(term), vt.Limits())
    assert payload(back) == payload(term)
    with back.observe(capacity=1) as updates:
        back.feed(b"\x1b[?2026l")
        assert next(updates) is back.frame


def test_a_terminal_with_an_unanswered_host_request_is_not_saved() -> None:
    """A request the host has yet to answer blocks a save, and the message says so."""
    from libvt.config import Policy

    asked: list[object] = []
    term = vt.Terminal(
        rows=3,
        cols=20,
        config=vt.Config(policy=Policy(clipboard_read="ask")),
        on_event=asked.append,
    )
    term.feed(b"\x1b]52;c;?\x07")
    assert asked
    with pytest.raises(CheckpointError, match="resolve pending host requests"):
        term.checkpoint()


def test_the_object_graph_is_far_larger_than_the_columns() -> None:
    """A screenful of build output is a few kilobytes in format 2, tens in format 1."""
    stream = CORPUS["hand/build-log"]
    term = cc.make(stream)
    data, _ = cc.plan(stream)
    cc.advance(term, stream, 0, len(data), "whole")
    new, old = len(payload(term)), len(legacy(term))
    assert new * 4 < old, (new, old)


@pytest.mark.parametrize("source", ["legacy", "current", "recording"])
def test_checkpoint_in_eof_callback_resumes_before_the_final_publication(
    tmp_path: pathlib.Path, source: str
) -> None:
    """An ended decoder can still owe observers the last synchronized frame."""
    from libvt import events

    path = tmp_path / "during-eof"

    def save(event: events.Event) -> None:
        if isinstance(event, events.HoldChanged) and event.reason == "eof":
            if source == "legacy":
                Checkpoint(legacy(term), vt.Limits()).save(path)
            elif source == "current":
                term.checkpoint().save(path)
            else:
                with term.record() as journal:
                    pass
                journal.save(path)

    term = vt.Terminal(rows=1, cols=8, on_event=save)
    term.feed(b"base\x1b[?2026h\rheld")
    term.finish()
    assert term.frame.text == "held"
    resumed = (
        recording.Recording.load(path).replay()
        if source == "recording"
        else Checkpoint.load(path).restore()
    )
    assert resumed.frame.text == "base"
    assert resumed.working_frame().text == "held"
    with pytest.raises(ValueError, match="finished"):
        resumed.feed(b"x")
    with pytest.raises(ValueError, match="finished"):
        resumed.feed_until(b"y")
    fresh = tmp_path / "saved-again.vtc"
    resumed.checkpoint().save(fresh)
    for restored in (resumed, Checkpoint.load(fresh).restore()):
        restored.finish()
        assert restored.frame.text == "held"
        final = restored.frame
        restored.finish()
        assert restored.frame is final


def test_a_stored_format_one_checkpoint_resumes_and_finishes_the_stream() -> None:
    """Resume a saved update from the earlier writer and complete its control."""
    expected = json.loads((DATA / "checkpoint-v1-held-partial.json").read_text())
    limits = vt.Limits(max_continuation_bytes=expected["max_continuation_bytes"])
    stored = Checkpoint.load(DATA / "checkpoint-v1-held-partial.vtc", limits=limits)
    assert stored._data[:1] == b"["  # the object-graph payload of format 1
    term = vt.Terminal.resume(stored, limits=limits)
    assert term.sync_hold is not None and not term.at_ground_state
    term.feed(bytes.fromhex(expected["suffix_hex"]))
    seen = tell(term)
    assert seen["lines"] == expected["lines"]
    assert seen["history"] == expected["history"]
    assert seen["cursor"] == expected["cursor"]
    assert seen["title"] == expected["title"]
    assert seen["replies"] == expected["replies_hex"]
    assert seen["vt"] == expected["vt_hex"]
    assert payload(term)[:1] == b"{"  # saving it again writes format 2


def test_a_format_one_checkpoint_is_saved_again_as_it_was(
    tmp_path: pathlib.Path,
) -> None:
    """Loading and saving a format 1 file does not change it."""
    source = DATA / "checkpoint-v1-held-partial.vtc"
    limits = vt.Limits(max_continuation_bytes=16)
    Checkpoint.load(source, limits=limits).save(tmp_path / "again.vtc")
    assert (tmp_path / "again.vtc").read_bytes() == source.read_bytes()
    assert source.read_bytes().startswith(b"libvt checkpoint 1 published-frame/1 ")


@pytest.mark.parametrize("name", COMPATIBILITY_STREAMS)
def test_both_formats_restore_the_same_terminal(name: str) -> None:
    """A format 1 payload and a format 2 payload of one state restore to one state."""
    stream = CORPUS[name]
    data, _ = cc.plan(stream)
    for cut in sorted({len(data) // 4, len(data) // 2, len(data)}):
        term = cc.reach(stream, cut, "whole")
        new, old = payload(term), legacy(term)
        limits = term._config.limits
        from_old, from_new = restore(old, limits), restore(new, limits)
        assert payload(from_new) == new
        assert payload(from_old) == new
        for resumed_ in (from_old, from_new):
            cc.finish(resumed_, stream, cut)
        cc.finish(term, stream, cut)
        assert tell(from_old) == tell(from_new) == tell(term)


def load(raw: bytes, limits: vt.Limits = LIMITS) -> Checkpoint:
    """Load a whole file image."""
    return Checkpoint.load(io.BytesIO(raw), limits=limits)


def envelope(body: bytes, *, number: int = 2, schema: str = "state/2") -> bytes:
    """Wrap a payload in a header line."""
    head = f"libvt checkpoint {number} {schema} unicode-17.0 {len(body)}\n".encode()
    return head + body


V1 = "published-frame/1"


def unreadable(body: bytes) -> bytes:
    """Give the file a format number that is not a number."""
    return envelope(body).replace(b" 2 ", b" x ", 1)


def format_one_header(body: bytes) -> bytes:
    """Put a format 1 header on a format 2 payload."""
    return envelope(body, number=1, schema=V1)


def format_one_payload(_: bytes) -> bytes:
    """Put a format 2 header on a format 1 payload."""
    return envelope(legacy(rich()))


HEADERS = [
    ("a newer format", lambda b: envelope(b, number=3), "newer libvt"),
    ("a far newer format", lambda b: envelope(b, number=99), "newer libvt"),
    ("format zero", lambda b: envelope(b, number=0), "not one of 1, 2"),
    ("the wrong schema", lambda b: envelope(b, schema="state/3"), "is not state/2"),
    ("a recording", lambda b: b"libvt recording 1 x unicode-17.0 1\nx", "not a libvt"),
    ("another file", lambda b: b"PK\x03\x04 not a checkpoint\n" + b, "not a libvt"),
    ("an unreadable number", unreadable, "unreadable"),
    ("a short payload", lambda b: envelope(b)[:-1], "truncated or oversized"),
    ("trailing bytes", lambda b: envelope(b) + b"\n", "truncated or oversized"),
    ("format 1 header, format 2 payload", format_one_header, "does not match"),
    ("format 2 header, format 1 payload", format_one_payload, "does not match"),
]


@pytest.mark.parametrize(
    ("label", "build", "message"), HEADERS, ids=[h[0] for h in HEADERS]
)
def test_a_wrong_header_is_refused_with_a_message(
    label: str, build: t.Callable[[bytes], bytes], message: str
) -> None:
    """Every header problem raises CheckpointError and says what is wrong."""
    body = payload(rich())
    with pytest.raises(CheckpointError, match=message):
        load(build(body))


def test_a_declared_length_above_the_ceiling_is_refused_unread() -> None:
    """A recipient does not read a file that declares more than its ceiling."""
    body = payload(rich())
    with pytest.raises(CheckpointError, match="declared file exceeds byte ceiling"):
        load(envelope(body), vt.Limits(max_checkpoint_bytes=len(body) - 1))


def document_of(term: vt.Terminal) -> dict[str, t.Any]:
    """Read a terminal's checkpoint as a document."""
    # Individual tests inspect and replace arbitrary nested JSON fields by name.
    document = json.loads(payload(term))
    assert isinstance(document, dict)
    return document


def dump(document: dict[str, object]) -> bytes:
    """Write a document as the canonical payload."""
    return _checkpoint.dumps(document)


def refuses(raw: bytes, message: str | None = None, limits: vt.Limits = LIMITS) -> None:
    """Require CheckpointError, at load and at restore."""
    with pytest.raises(CheckpointError, match=message):
        restore(raw, limits)
    with pytest.raises(CheckpointError, match=message):
        load(envelope(raw), limits)


def hostile(path: str, value: object) -> dict[str, t.Any]:
    """Return the document with one value replaced, named by a dotted path."""
    document = document_of(rich())
    here: object = document
    *steps, last = path.split(".")
    for step in steps:
        assert isinstance(here, (list, dict))
        here = here[int(step)] if isinstance(here, list) else here[step]
    if isinstance(here, list):
        here[int(last)] = value
    else:
        assert isinstance(here, dict)
        here[last] = value
    return document


def blank_row(cols: int, identity: int = 1) -> dict[str, object]:
    """Make a blank row record."""
    return {"cols": cols, "identity": identity, "wrapped": False}


def test_a_document_that_breaks_a_rule_is_refused() -> None:
    """Each named rule has a hostile document that fails with CheckpointError."""
    document = document_of(rich())
    first_text_row = next(i for i, r in enumerate(document["rows"]) if "text" in r)
    rows = f"rows.{first_text_row}"
    primary = "buffers.primary"
    cases_: list[tuple[str, object]] = [
        (f"{rows}.cols", 1 << 40),
        (f"{rows}.cols", 0),
        (f"{rows}.kind", [4, 10**9]),
        (f"{rows}.kind", [4, 0]),
        (f"{rows}.kind", [4]),
        (f"{rows}.style", [9, 1]),
        (f"{rows}.link", [9, 1]),
        (f"{rows}.text", 5),
        (f"{rows}.origin", [1 << 70, 1]),
        (f"{rows}.zzz", 1),
        (f"{primary}.lines", [0]),
        (f"{primary}.lines", [10**6] * 6),
        (f"{primary}.y", 99),
        (f"{primary}.x", -1),
        (f"{primary}.top", 6),
        (f"{primary}.bottom", -1),
        (f"{primary}.left", 20),
        (f"{primary}.tabs", [-3]),
        (f"{primary}.tabs", ["x"]),
        (f"{primary}.size", [0, 0]),
        (f"{primary}.size", [10**6, 10**6]),
        (f"{primary}.history", [0] * 5000),
        (f"{primary}.keys", [0] * 10**6),
        (f"{primary}.last", "x" * 10**5),
        (f"{primary}.saved.link", 99),
        ("terminal.link", 99),
        ("terminal.modes", [-1]),
        ("terminal.replies", "!!"),
        ("terminal.hold", {"epoch": "x"}),
        ("terminal.title", 5),
        ("parser.state", "nowhere"),
        ("parser.payload", 5),
        ("parser.decoder.pending", "not base64!"),
        ("published.grid", [10**6]),
        ("published.history", [0] * 5000),
        ("published.cols", 3),
        ("links", [{"id": None, "uri": 5}]),
        ("links", [None]),
        ("links", [{"uri": "x"}]),
        ("format", "2"),
        ("format", 3),
        ("unicode", "16.0"),
        ("config", None),
        ("config.policy.emit_replies", None),
        ("config.profile.queries.terminfo_name", 42),
        ("parser.ended", True),
        ("terminal.finished", True),
        ("config.limits.max_cells", -1),
    ]
    for path, value in cases_:
        with pytest.raises(CheckpointError):
            restore(dump(hostile(path, value)))


def test_many_blank_rows_cannot_outgrow_the_decoding_budget() -> None:
    """A table of wide blank rows is refused before it allocates a gigabyte."""
    document = document_of(rich())
    document["rows"] = [blank_row(1 << 20, n) for n in range(4000)]
    document["buffers"]["primary"]["lines"] = [0] * 6
    refuses(dump(document), "exceed the recipient byte ceiling|row")


def test_a_table_of_links_cannot_outgrow_the_decoding_budget() -> None:
    """More links than the rows could hold are refused before they are built."""
    document = document_of(rich())
    document["links"] = [{"id": None, "uri": "x"}] * 100_000
    small = vt.Limits(max_continuation_bytes=16, max_scrollback_bytes=1000)
    refuses(dump(document), "links", small)


def test_the_rows_kept_for_the_inactive_buffer_are_bounded() -> None:
    """A list of kept rows longer than a buffer could hold is refused unbuilt."""
    document = document_of(rich())
    document["terminal"]["inactive"] = [0] * 5_000
    document["terminal"]["inactive_current"] = False
    small = vt.Limits(max_continuation_bytes=16, max_cells=1000)
    refuses(dump(document), "inactive", small)


def test_missing_configuration_cannot_silently_restore_a_default() -> None:
    """Dropping a resource limit would change the next REP command."""
    config = vt.Config(limits=vt.Limits(max_repeat=1))
    term = vt.Terminal(rows=1, cols=8, config=config)
    term.feed(b"xy")
    saved = document_of(term)
    term.feed(b"\x1b[4b")
    assert term.frame.lines == ("xyy",)
    del saved["config"]["limits"]["max_repeat"]
    refuses(dump(saved), "limits")


def test_json_that_is_not_canonical_is_refused() -> None:
    """Duplicate keys, NaN and deep nesting raise CheckpointError and nothing else."""
    good = payload(rich()).decode()
    refuses(json.dumps(json.loads(good), indent=2).encode(), "canonical")
    refuses(
        good.replace('"format":2', '"format":2,"format":2').encode(),
        "invalid|duplicate",
    )
    refuses(good.replace('"format":2', '"format":NaN').encode())
    refuses(b'{"format":2,"x":' + b"[" * 100_000 + b"]" * 100_000 + b"}")
    refuses(b"[" * 100_000)
    refuses(good.encode()[: len(good) // 2])
    refuses(b"")
    refuses(b"{}")
    refuses(b"\xff\xfe{")
    refuses(b'{"format":2,' + good.encode()[1:] + b"x")


def test_the_recipient_bounds_apply_to_format_two() -> None:
    """Recipient limits cut a saved terminal down: cells, replies, scrollback."""
    term = rich()
    term.feed(b"\x1b[?2026l")
    term.feed(b"\x1b[6n\x1b[6n")
    raw = payload(term)
    refuses(raw, limits=vt.Limits(max_continuation_bytes=16, max_cells=10))
    refuses(raw, limits=vt.Limits(max_continuation_bytes=16, max_reply_bytes=3))
    refuses(raw, limits=vt.Limits(max_continuation_bytes=16, max_scrollback_bytes=8))
    big = vt.Terminal(rows=2, cols=4, config=vt.Config(scrollback=40))
    big.feed(b"abcdefgh" * 40)
    cramped = vt.Limits(max_scrollback_bytes=80)
    assert len(big.frame.history) > 5
    with pytest.raises(CheckpointError):
        Checkpoint(payload(big), vt.Limits()).restore(limits=cramped)


def mutants(raw: bytes, count: int, seed: int) -> t.Iterator[tuple[str, bytes]]:
    """Yield damaged copies of a payload: byte edits, cuts, and field swaps."""
    rng = random.Random(seed)
    document = json.loads(raw)
    paths: list[list[object]] = []

    def collect(value: object, path: list[object]) -> None:
        paths.append(path)
        if isinstance(value, dict):
            for key, item in value.items():
                collect(item, [*path, key])
        elif isinstance(value, list):
            for index in range(min(len(value), 6)):
                collect(value[index], [*path, index])

    collect(document, [])
    swaps: list[object] = [
        None,
        -1,
        0,
        1,
        255,
        1 << 31,
        1 << 64,
        "",
        "x",
        [],
        {},
        [1],
        [0, 0],
        True,
        1.5,
    ]
    for n in range(count):
        kind = n % 3
        if kind == 0:
            damaged = bytearray(raw)
            for _ in range(rng.randint(1, 3)):
                damaged[rng.randrange(len(damaged))] = rng.randrange(256)
            yield f"bytes {n}", bytes(damaged)
        elif kind == 1:
            yield f"cut {n}", raw[: rng.randrange(len(raw))]
        else:
            fresh = json.loads(raw)
            path = rng.choice(paths[1:])
            here = fresh
            for step in path[:-1]:
                here = here[step]
            here[path[-1]] = rng.choice(swaps)
            yield f"swap {path} {n}", dump(fresh)


def test_damaged_files_fail_with_checkpoint_error_or_still_run() -> None:
    """Truncated, flipped and swapped payloads never raise anything else.

    A damaged payload that still parses and installs must run: it takes input and
    saves again without an exception.
    """
    raw = payload(rich())
    refused = accepted = 0
    for label, damaged in mutants(raw, 600, seed=7):
        try:
            term = restore(damaged)
        except CheckpointError:
            refused += 1
            continue
        except Exception as error:  # noqa: BLE001
            pytest.fail(f"{label}: {type(error).__name__}: {error}")
        accepted += 1
        term.feed(b"\x1b[?2026l\r\nmore\x1b[2J\x1b[3;4Hx" + "界".encode() * 9)
        term.take_replies()
        payload(term)
    assert refused > 300 and accepted > 5, (refused, accepted)


def test_a_restored_terminal_has_every_attribute_a_live_one_has() -> None:
    """The format covers everything the terminal, its grids and its parser hold.

    A new attribute that is neither saved nor rebuilt shows up here by name.
    """
    live = rich()
    live.feed(b"\x1b[?2026l\x1b[?1049h\x1b[?1049l")
    back = restore(payload(live))
    engine = {"_eng", "_native_engines"}  # an attached engine is session-local
    assert set(vars(back)) <= set(vars(live))
    assert set(vars(live)) - set(vars(back)) <= engine
    for name in ("_primary", "_alternate", "_parser"):
        left, right = getattr(live, name), getattr(back, name)
        assert set(vars(left)) <= set(vars(right)), name
        # A grid sets some fields only when an operation first changes them; a
        # restored grid sets them all, to the values the class holds as defaults.
        assert all(hasattr(type(left), n) for n in set(vars(right)) - set(vars(left)))


def keys_of(value: object, out: set[str]) -> None:
    """Collect every object key in a document."""
    if isinstance(value, dict):
        out.update(value)
        for item in value.values():
            keys_of(item, out)
    elif isinstance(value, list):
        for item in value:
            keys_of(item, out)


def open_command() -> vt.Terminal:
    """Build the history clear and OSC 133 example from the format guide."""
    # The committed v2 fixture pins "libvt 0.1" so __version__ bumps do not churn it.
    config = vt.Config(profile=Profile(identity=Identity(version_reply="libvt 0.1")))
    command = vt.Terminal(rows=2, cols=8, config=config)
    command.feed("\r\n".join("1234567890x").encode())
    command.feed(b"\x1b[3J\x1b]133;C\x07")
    return command


def test_an_open_command_matches_the_format_two_file(tmp_path: pathlib.Path) -> None:
    """Check the published fixture in both directions, through the next write."""
    path = DATA / "checkpoint-v2-open-command.vtc"
    term = open_command()
    assert file_bytes(term.checkpoint(), tmp_path) == path.read_bytes()
    restored = Checkpoint.load(path).restore()
    for child in term, restored:
        child.feed(b"\r\nY\x1b]133;D;0\x07")
        assert child.frame[1].identity == 12
        assert child.frame[1, 0]._origin == 12
    assert payload(term) == payload(restored)


def test_every_field_the_writer_emits_is_on_the_format_page() -> None:
    """The page names each key of the document, so it cannot drift from the writer."""
    if not PAGE.exists():
        pytest.skip("the docs are not part of this distribution")
    page = PAGE.read_text()
    seen: set[str] = set()
    for name in (
        *COMPATIBILITY_STREAMS,
        "hand/unique-rgb",
        "hand/protected-cells",
        "hand/wide-glyphs",
        "hand/device-replies",
        "hand/control-strings-and-utf8",
        "flavour/regionhist-901-1",
    ):
        stream = CORPUS[name]
        data, _ = cc.plan(stream)
        term = cc.reach(stream, len(data) // 2, "whole")
        document = _checkpoint.capture(term)
        document.pop("config")
        keys_of(document, seen)
    keys_of(document_of(rich())["terminal"], seen)
    record = document_of(open_command())
    keys_of(record["terminal"], seen)
    assert record["terminal"]["runs"]
    assert record["published"]["last_clear"] == [1, 9]
    narrow = vt.Terminal(rows=2, cols=1)
    narrow.feed("界".encode())
    narrow.resize(rows=2, cols=1, reflow=True)
    document = _checkpoint.capture(narrow)
    document.pop("config")
    keys_of(document, seen)
    missing = sorted(k for k in seen if f"`{k}`" not in page)
    assert not missing, missing
