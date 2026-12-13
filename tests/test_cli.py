"""Installed command-line actions operate on wire data and saved marks."""

from __future__ import annotations

import gzip
import json
import os
import pathlib
import subprocess
import sys

import pytest

import libvt as vt


@pytest.mark.parametrize("operation", ["render", "strip", "explain", "replay"])
def test_missing_file_escapes_controls_in_the_diagnostic(
    operation: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file name cannot add lines or terminal controls to a CLI error."""
    from libvt.__main__ import main

    with pytest.raises(SystemExit) as error:
        main([operation, "missing\nfile\x1b[2J"])
    assert error.value.code == 2
    diagnostic = capsys.readouterr().err
    assert r"missing\x0afile\x1b[2J" in diagnostic.splitlines()[-1]
    assert "\x1b[2J" not in diagnostic


def test_cli_commands(tmp_path: pathlib.Path) -> None:
    """Render, strip, explain and recover a recording mark."""

    def cli(*args: str, data: bytes = b"") -> bytes:
        return subprocess.run(
            [sys.executable, "-m", "libvt", *args],
            input=data,
            capture_output=True,
            check=True,
        ).stdout.rstrip(b"\r\n")

    assert b"soft-wrapped" in cli("render", "--help")
    help_text = cli("replay", "--help")
    assert b"standard input" in help_text and b"recording mark" in help_text
    assert cli("render", data=b"1\r22") == b"22"
    assert cli("strip", data=b"1\r22") == b"122"
    assert b"SGR" in cli("explain", data=b"\x1b[31m")
    t = vt.Terminal(rows=1, cols=10)
    with t.record() as r:
        t.feed(b"one")
        r.mark("one", frame=t.frame)
        t.feed(b"\rTWO")
    path = tmp_path / "wire.vtr"
    r.save(path)
    assert cli("replay", os.fspath(path), "--to", "one", "--chunk-size", "1") == b"one"


def test_replay_historical_failures_against_the_original_cli(
    tmp_path: pathlib.Path, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    """Recreate real saved failure output at event boundaries and byte by byte."""
    from libvt.__main__ import main

    fixture = (
        pathlib.Path(__file__).parent / "data/historical-failure-replays-v1.json.gz"
    )
    cases = json.loads(gzip.decompress(fixture.read_bytes()))["cases"]
    path = tmp_path / "saved.json"
    for name, sample in cases.items():
        path.write_text(json.dumps(sample["artifact"]), encoding="utf-8")
        for args in ([], ["--chunk-size", "1"]):
            assert main(["replay", *args, str(path)]) == 0, name
            read = capsysbinary.readouterr()
            assert read.out.decode("utf-8") == sample["original_stdout"], name
            assert not read.err


def test_replay_historical_failure_distinguishes_metadata_and_missing_input(
    tmp_path: pathlib.Path,
    capsysbinary: pytest.CaptureFixture[bytes],
) -> None:
    """A saved painted frame and pending wrap are independent of the text lines."""
    from libvt.__main__ import main

    fixture = (
        pathlib.Path(__file__).parent / "data/historical-failure-replays-v1.json.gz"
    )
    cases = json.loads(gzip.decompress(fixture.read_bytes()))["cases"]

    def replay_subprocess(
        artifact: dict, *args: str
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-I", "-m", "libvt", "replay", "-", *args],
            input=json.dumps(artifact, ensure_ascii=False).encode(),
            capture_output=True,
            cwd=tmp_path,
            env={**os.environ, "PYTHONIOENCODING": "cp1252"},
            check=False,
        )

    case_path = tmp_path / "case.json"

    def replay_local(artifact: dict, *args: str) -> tuple[int, bytes, bytes]:
        case_path.write_text(json.dumps(artifact, ensure_ascii=False), encoding="utf-8")
        capsysbinary.readouterr()
        try:
            code = main(["replay", str(case_path), *args])
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else -1
        captured = capsysbinary.readouterr()
        return code, captured.out, captured.err

    colored = cases["colored"]["artifact"]
    result = replay_subprocess(colored, "--chunk-size", "1")
    assert result.returncode == 0
    assert result.stdout.decode("utf-8") == cases["colored"]["original_stdout"]
    missing = {**colored, "incomplete": "capture stopped\x1b[31m"}
    result = replay_subprocess(missing)
    assert result.returncode == 1 and b"Replay unavailable" in result.stdout
    assert b"\x1b" not in result.stdout and "界".encode() in result.stdout
    for changed in (
        {**colored, "events": [["feed", "1b5b313b33326de7958c3e20"]]},
        {**cases["wrap"]["artifact"], "pending_wrap": False},
    ):
        code, out, err = replay_local(changed)
        assert code == 1 and not err
        assert b"Replayed frame differs from the artifact" in out
    for bad in (
        {**colored, "version": True},
        {**colored, "rows": 100001},
        {**colored, "cursor": [True, 0]},
        {**colored, "events": [["feed", "41 42"]]},
        {**colored, "events": [["resize", 500, 500, False]]},
        {**colored, "encoding": "utf-16"},
    ):
        code, out, err = replay_local(bad)
        assert code == 2 and err and not out
        assert b"Traceback" not in err
    code, _, _ = replay_local(colored, "--to", "unknown")
    assert code == 2


def test_cli_stdin_empty_and_invalid_geometry(tmp_path: pathlib.Path) -> None:
    """Command errors identify their argument before opening an input path."""

    def call(*args: str, data: bytes = b"") -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-I", "-m", "libvt", *args],
            input=data,
            capture_output=True,
            check=False,
        )

    assert call("strip", "-").stdout == b""
    assert call("strip", "-", data=b"A\r\n").stdout.splitlines() == [b"A"]
    missing = os.fspath(tmp_path / "absent.vtr")
    result = call("replay", "--chunk-size", "0", missing)
    assert result.returncode == 2 and b"positive integer" in result.stderr
    assert os.fsencode(missing) not in result.stderr
    result = call("render", missing)
    assert result.returncode == 2 and os.fsencode(missing) in result.stderr
    assert not result.stdout and b"Traceback" not in result.stderr


def test_explain_preserves_wire_offsets_and_terminal_mnemonics() -> None:
    """A pending UTF-8 prefix ends before the following control's first byte."""
    from libvt.codec import explain

    raw = b"ab\xe2\x82\r\x1b[3a\x1b[?2026h\x1b]7;\x07\x1b[2"
    spans = explain(memoryview(raw))
    assert [(s.start, s.stop, s.mnemonic) for s in spans] == [
        (0, 4, "PRINT"),
        (4, 5, "CR"),
        (5, 9, "HPR"),
        (9, 17, "DECSET"),
        (17, 22, "OSC 7 (cwd)"),
        (22, 25, "incomplete"),
    ]
    assert "SYNC_OUTPUT" in spans[3].description
    assert all("\x1b" not in item.description for item in spans)


def test_piped_replay_writes_canonical_unicode(tmp_path: pathlib.Path) -> None:
    """Replay binary stdin through stdout configured for a legacy locale."""
    term = vt.Terminal(rows=2, cols=6)
    with term.record() as recording:
        term.feed_text("\x1b[31m界│")
    path = tmp_path / "trace.vtr"
    recording.save(path)
    for source in ("-", os.fspath(path)):
        process = subprocess.run(
            [sys.executable, "-m", "libvt", "replay", source, "--chunk-size", "1"],
            env={**os.environ, "PYTHONIOENCODING": "cp1252"},
            input=path.read_bytes() if source == "-" else b"",
            capture_output=True,
            check=False,
        )
        assert (process.returncode, process.stdout, process.stderr) == (
            0,
            "界│\n".encode(),
            b"",
        )


def test_marker_and_control_explanations_use_their_full_selectors() -> None:
    """The same final byte selects different protocols and retains grouped operands."""
    from libvt.codec import explain, format_explain

    source = (
        b'\x1b[>q\x1b[1"q\x1b[?1004s\x1b[?1004r\x1b[<u\x1b[?u\x1b[?2J'
        b"\x1b[38:2::10:20:30m\x1b]633;A\x07\x1b(0\x1b%G"
        b"\x1b_Gi=3,a=q;\x1b\\\x1b_unknown\x1b\\"
    )
    spans = explain(source)
    assert [span.mnemonic for span in spans] == [
        "XTVERSION",
        "DECSCA",
        "XTSAVE",
        "XTRESTORE",
        "KITTY_KBD",
        "KITTY_KBD",
        "DECSED",
        "SGR",
        "OSC 633 (shell integration)",
        "SCS",
        "DOCS",
        "KITTY_GFX",
        "APC",
    ]
    assert "FOCUS_EVENT" in spans[2].description and "FOCUS" in spans[2].description
    assert "IRM" in explain(b"\x1b[4$p")[0].description
    assert "38:2::10:20:30m" in spans[7].description
    assert spans[8].description == "A"
    assert "G0" in spans[9].description and "UTF-8" in spans[10].description
    assert all(span.mnemonic in format_explain(source) for span in spans)


def test_explain_strings_escape_unsafe_text_and_bound_binary_previews() -> None:
    """A pasted byte explanation cannot change the reader's cursor or text order."""
    from libvt.codec import explain, format_explain

    raw = "\x1b]2;a\r\t\u202eb\x1b\\".encode()
    output = format_explain(raw)
    assert "OSC 2 (title)" in output
    assert r"\x0d\x09\u202e" in output
    assert all(c not in output for c in "\r\t\u202e\x1b")
    payload = b"\x1bP$q" + b"x" * 850 + b"\x1b\\"
    (span,) = explain(payload)
    assert span.stop == len(payload)
    assert span.mnemonic == "DECRQSS" and "850" in span.description
    assert len(span.description) < 100


def test_original_mode_and_osc_registry_explanations() -> None:
    """The original enum and OSC registry keep their protocol names in a listing."""
    import csv

    from libvt.codec import explain

    path = pathlib.Path(__file__).with_name("data") / "original-explain-registry.tsv"
    with path.open(encoding="utf-8", newline="") as source:
        for item in csv.DictReader(source, delimiter="\t"):
            wire = bytes.fromhex(item["wire"])
            (span,) = explain(wire)
            assert (span.start, span.stop) == (0, len(wire))
            assert (span.family, span.mnemonic) == (item["family"], item["name"])
            assert item["meaning"] in span.description


def test_historical_json_codecs_keep_the_same_valid_failure(
    tmp_path: pathlib.Path, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    """Replay accepts the Unicode JSON encodings used by saved version-one files."""
    from libvt.__main__ import main

    fixture = (
        pathlib.Path(__file__).parent / "data/historical-failure-replays-v1.json.gz"
    )
    case = json.loads(gzip.decompress(fixture.read_bytes()))["cases"]["colored"]
    path = tmp_path / "old.json"
    source = json.dumps(case["artifact"], ensure_ascii=False)
    for encoding in (
        "utf-8",
        "utf-8-sig",
        "utf-16",
        "utf-16-le",
        "utf-16-be",
        "utf-32",
        "utf-32-le",
        "utf-32-be",
    ):
        path.write_bytes(source.encode(encoding))
        assert main(["replay", "--chunk-size", "1", str(path)]) == 0, encoding
        output = capsysbinary.readouterr()
        assert output.out == case["original_stdout"].encode() and not output.err


def test_historical_schema_rejects_invalid_fields_and_budget_overruns(
    tmp_path: pathlib.Path, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    """Validate every saved diagnostic and event, including incomplete captures."""
    from libvt.__main__ import main

    fixture = (
        pathlib.Path(__file__).parent / "data/historical-failure-replays-v1.json.gz"
    )
    record = json.loads(gzip.decompress(fixture.read_bytes()))["cases"]["colored"][
        "artifact"
    ]
    path = tmp_path / "prior.json"
    partial = {"incomplete": "partial"}
    data = [
        {"version": 2},
        {"version": True},
        {"expected": "string"},
        {"expected": [1]},
        {"actual": [1]},
        {"difference": 1},
        {"incomplete": 1},
        {**partial, "rows": True},
        {**partial, "cols": False},
        {**partial, "scrollback": True},
        {**partial, "rows": 0},
        {**partial, "cols": -1},
        {**partial, "scrollback": -1},
        {**partial, "viewport": [0, 6], "actual": []},
        {**partial, "viewport": [1, -5]},
        {**partial, "cursor": [-1, 0]},
        {**partial, "cursor": [0, 8]},
        {**partial, "cursor": [True, 0]},
        {**partial, "events": [["feed", "zz"]]},
        {**partial, "events": [["feed", "4"]]},
        {**partial, "events": [["feed", "41 42"]]},
        {"events": [["feed", "41 42"]]},
        {"events": [["resize", 0, 4, True]]},
        {"events": [["unknown", "41"]]},
        {"events": [["feed", "00"]] * 10001},
        {"events": [["feed", "00" * 1048577]]},
        {"rows": 500, "cols": 500},
        {"scrollback": 100001},
    ]
    diagnostic = [
        *([b"Invalid libvt replay artifact"] * 2),
        *([b"Invalid expected rows"] * 2),
        *([b"Invalid rows, cursor, viewport"] * 14),
        *([b"Invalid replay event"] * 6),
        b"event count",
        b"byte limit",
        b"capture limits",
        b"capture limits",
    ]
    for patch, reason in zip(data, diagnostic, strict=True):
        path.write_text(json.dumps({**record, **patch}), encoding="utf-8")
        with pytest.raises(SystemExit) as exc:
            main(["replay", str(path)])
        assert exc.value.code == 2
        out = capsysbinary.readouterr()
        assert not out.out and reason in out.err and b"Traceback" not in out.err
    for raw in (b"{bad json", b"\x80\x81"):
        path.write_bytes(raw)
        with pytest.raises(SystemExit) as exc:
            main(["replay", str(path)])
        assert exc.value.code == 2 and not capsysbinary.readouterr().out
    for allowed in (
        {**partial, "events": [["feed", ""]] * 10000},
        {**partial, "events": [["feed", "00" * 1048576]]},
        {**partial, "rows": 500, "cols": 500, "scrollback": 100001},
    ):
        path.write_text(json.dumps({**record, **allowed}), encoding="utf-8")
        assert main(["replay", str(path)]) == 1
        out = capsysbinary.readouterr()
        assert b"Replay unavailable: partial" in out.out and not out.err
