"""Tests for ``libvt.codec`` sequence disassembly and ``python -m libvt`` CLI."""

from __future__ import annotations

import io
import pathlib
import re
import sys

import pytest

from libvt.__main__ import main
from libvt.codec import _C0_NAMES, _CSI_NAMES, _OSC_NAMES, explain, format_explain
from libvt.modes import DEC_PRIVATE_MASK, Mode


def test_explain_disassembles_csi_subparams_osc_dcs_and_hpr_vpr() -> None:
    """``explain`` and ``format_explain`` classify SGR, CSI, OSC, and DCS spans."""
    sample = (
        b"\x1b[?2026h\x1b[1;38:2::10:20:30mHi\x1b[3a\x1b[2e\r\n"
        b"\x1b]7501;state=working\x1b\\\x1bP>|libvt\x1b\\\x1b[?2026l"
    )
    items = explain(sample)
    kinds = {it.kind for it in items}
    mnemonics = [it.mnemonic for it in items]
    assert {"CSI", "PRINT", "C0", "OSC", "DCS"} <= kinds
    assert "SGR" in mnemonics
    assert "DECSET" in mnemonics
    assert "HPR" in mnemonics
    assert "VPR" in mnemonics

    rendered = format_explain(sample)
    assert "SGR" in rendered
    assert "7501" in rendered


def test_cli_subcommands_file_and_stdin(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``python -m libvt`` subcommands process file paths and ``stdin`` streams."""
    sample_file = tmp_path / "sample.vt"
    sample_file.write_bytes(b"\x1b[1;32mhello\x1b[0m\r\nworld")

    assert main(["strip", str(sample_file)]) == 0
    assert capsys.readouterr().out == "hello\nworld\n"

    assert main(["render", "--rows", "2", "--cols", "8", str(sample_file)]) == 0
    assert capsys.readouterr().out == "hello\nworld\n"

    assert main(["explain", str(sample_file)]) == 0
    assert "SGR" in capsys.readouterr().out

    monkeypatch.setattr(
        sys,
        "stdin",
        io.TextIOWrapper(io.BytesIO(b"\x1b[1;34mpiped\x1b[0m\n")),
    )
    assert main(["strip"]) == 0
    assert capsys.readouterr().out == "piped\n"


def test_codec_conformance_tables_cover_all_modes_and_documented_osc() -> None:
    """Every ``Mode`` enum member and documented ``OSC`` code disassembles cleanly."""
    for mode in Mode:
        raw = int(mode)
        if raw & DEC_PRIVATE_MASK:
            num = raw & ~DEC_PRIVATE_MASK
            seq = f"\x1b[?{num}h\x1b[?{num}$p".encode("ascii")
        else:
            num = raw
            seq = f"\x1b[{num}h\x1b[{num}$p".encode("ascii")
        spans = explain(seq)
        assert len(spans) == 2
        assert mode.name in spans[0].summary or not (raw & DEC_PRIVATE_MASK)
        assert mode.name in spans[1].summary

    for osc_code, expected_label in _OSC_NAMES.items():
        spans = explain(f"\x1b]{osc_code};probe\x1b\\".encode("ascii"))
        assert len(spans) == 1
        assert spans[0].kind == "OSC"
        assert spans[0].mnemonic == expected_label

    assert len(_C0_NAMES) >= 9
    assert {"CUP", "SGR", "DECSTBM", "XTWINOPS", "REP"} <= set(_CSI_NAMES.values())


@pytest.mark.parametrize("command", ["render", "strip", "explain", "replay"])
def test_cli_reports_missing_input(
    command: str, tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Show the failing path on stderr and retain a nonzero process exit."""
    path = tmp_path / r"missing\session.vt"
    with pytest.raises(SystemExit) as exit_info:
        main([command, str(path)])
    assert exit_info.value.code == 2
    out, err = capsys.readouterr()
    assert not out
    assert str(path) in err and "Traceback" not in err


@pytest.mark.parametrize(
    ("command", "flag", "value"),
    [
        ("render", "--rows", "0"),
        ("render", "--cols", "-1"),
        ("render", "--cols", "bad-width"),
        ("replay", "--chunk-size", "0"),
        ("replay", "--chunk-size", "-1"),
    ],
)
def test_cli_rejects_geometry_before_opening_input(
    command: str,
    flag: str,
    value: str,
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Point to the invalid dimension even when the input path is missing."""
    missing = tmp_path / "missing.vt"
    with pytest.raises(SystemExit) as exit_info:
        main([command, flag, value, str(missing)])
    assert exit_info.value.code == 2
    out, err = capsys.readouterr()
    assert not out
    assert flag in err and "positive integer" in err and repr(value) in err
    assert str(missing) not in err


@pytest.mark.parametrize("reverse", [False, True])
def test_strided_input_uses_logical_bytes_at_every_entry_point(reverse: bool) -> None:
    """Disassembly, recording, parsing and step offsets see the same bytes."""
    from libvt import Terminal, render, strip
    from libvt.parser import Parser
    from libvt.terminal import FlightRecorder, StopOn

    payload = b"\x1b[?2026h\x1b[32m" + "界Z".encode() + b"\x1b[?2026lEND"
    backing = bytearray(len(payload) * 2)
    backing[::2] = payload[::-1] if reverse else payload
    view = memoryview(backing)[::2]
    if reverse:
        view = view[::-1]

    assert Parser().feed(view) == Parser().feed(payload)
    assert explain(view) == explain(payload)
    assert strip(view) == strip(payload)
    assert render(view, rows=2, cols=8) == render(payload, rows=2, cols=8)
    recorder = FlightRecorder()
    terminal = Terminal(rows=2, cols=8, recorder=recorder)
    before = terminal.committed
    prefix = terminal.feed_until(view, stop=StopOn.SYNC_END)
    assert prefix.stopped_on == StopOn.SYNC_END
    assert prefix.offset == len(payload) - 3
    snap = terminal.committed
    assert snap.lines == ("界Z", "")
    assert (snap.cursor.row, snap.cursor.col, snap[0].wrapped) == (0, 3, False)
    assert [snap[0, i].style.fg for i in range(4)] == [2, 2, 2, None]
    terminal.feed(view[prefix.offset :])
    assert recorder.tail() == payload
    recorder.clear()
    recorder.record(view)
    assert recorder.tail() == payload
    assert (before.lines, snap.lines, terminal.lines) == (
        ("", ""),
        ("界Z", ""),
        ("界ZEND", ""),
    )


def test_buffer_shapes_keep_byte_offsets() -> None:
    """Flatten a multidimensional buffer and read a scalar as one byte."""
    from libvt import Terminal
    from libvt.terminal import FlightRecorder

    recorder = FlightRecorder()
    terminal = Terminal(rows=1, cols=8, recorder=recorder)
    terminal.feed(memoryview(b"X").cast("B", ()))
    step = terminal.feed_until(memoryview(b"1234").cast("B", (2, 2)), offset=1)
    assert (step.offset, recorder.tail(), terminal.lines) == (4, b"X234", ("X234",))


def test_event_callback_can_release_its_input_view() -> None:
    """Retain the buffer export while a synchronous callback releases its view."""
    from libvt import Terminal
    from libvt.events import Bell, Event

    view = memoryview(b"\x07READY")
    seen: list[type[Event]] = []

    def release(event: Event) -> None:
        seen.append(type(event))
        view.release()

    terminal = Terminal(rows=1, cols=8, on_event=release)
    terminal.feed(view)
    assert seen == [Bell]
    assert (terminal.lines, terminal.cursor.col) == (("READY",), 5)


def test_conformance_doc_covers_codec_and_modes() -> None:
    """Fail if ``codec.py`` or ``modes.py`` drifts from ``conformance.md`` tables."""
    repo_root = pathlib.Path(__file__).resolve().parents[1]
    doc = (repo_root / "docs" / "project" / "conformance.md").read_text(
        encoding="utf-8"
    )
    valid_statuses = {"Supported", "Partial", "Ignored", "Divergent"}

    sections: dict[str, list[list[str]]] = {}
    current_section: str | None = None
    for raw_line in doc.splitlines():
        line = raw_line.strip()
        if line.startswith("## "):
            current_section = line.removeprefix("## ").strip()
            sections[current_section] = []
            continue
        if current_section is None or not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip("|"))]
        # Skip Markdown header and separator rows.
        if (len(cells) >= 3 and cells[2] == "Status") or all(
            set(cell) <= {"-", ":"} for cell in cells
        ):
            continue
        assert len(cells) == 4, (
            f"{current_section}: expected 4 table columns, got {len(cells)}: {line!r}"
        )
        sections[current_section].append(cells)

    def _extract_keys(section_name: str, key_col: int) -> set[str]:
        rows = sections.get(section_name, [])
        assert rows, f"missing table rows in section {section_name!r}"
        keys: set[str] = set()
        for row in rows:
            raw_key = row[key_col].strip("`")
            status = row[2]
            notes = row[3]
            assert status in valid_statuses, (
                f"{section_name} {raw_key!r}: invalid status {status!r}"
            )
            test_refs = re.findall(r"`(tests/test_[a-zA-Z0-9_]+\.py)`", notes)
            assert test_refs, (
                f"{section_name} {raw_key!r}: missing test module citation in notes"
            )
            for test_ref in test_refs:
                assert (repo_root / test_ref).is_file(), (
                    f"{section_name} {raw_key!r}: cited test {test_ref} does not exist"
                )
            assert raw_key not in keys, f"{section_name}: duplicate row {raw_key!r}"
            keys.add(raw_key)
        return keys

    assert _extract_keys("C0 Controls", 0) == {
        mnemonic for mnemonic, _desc in _C0_NAMES.values()
    }
    assert _extract_keys("ESC, DCS, and APC Sequences", 1) == {
        "SCS",
        "DOCS",
        "SIXEL",
        "DECRQSS",
        "XTGETTCAP",
        "KITTY_GFX",
    }
    assert _extract_keys("CSI Control Functions", 1) == set(_CSI_NAMES.values()) | {
        "DECSET",
        "DECRST",
        "DECRQM",
        "XTVERSION",
        "DECSCA",
        "DECSED",
        "DECSEL",
        "XTSAVE",
        "XTRESTORE",
        "XTSMGRAPHICS",
    }
    assert _extract_keys("OSC Sequences", 1) == set(_OSC_NAMES.values())
    assert _extract_keys("ANSI and DEC Modes", 0) == {mode.name for mode in Mode}
