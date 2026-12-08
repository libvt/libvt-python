"""Check the portable case, an unseen case and rejected expectations in both engines."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import typing as t

import libvt


class _Size(t.TypedDict):
    rows: int
    cols: int


class _Expected(t.TypedDict):
    lines: list[str]
    widths: list[int]
    cursor: list[int]
    bold_columns: list[int]
    reply_hex: str


class _Case(t.TypedDict):
    id: str
    size: _Size
    input_hex: list[str]
    expect: _Expected


def python_case(case: _Case) -> None:
    """Check one portable wire case with the installed Python implementation."""
    t = libvt.Terminal(**case["size"])
    for chunk in case["input_hex"]:
        t.feed(bytes.fromhex(chunk))
    expect = case["expect"]
    assert t.frame.cursor is not None
    output = {
        "lines": list(t.frame.lines),
        "widths": [x.width for x in t.frame[0]][: len(expect["widths"])],
        "cursor": list(t.frame.cursor.position),
        "bold_columns": [
            i for i, c in enumerate(t.frame[0]) if c.width and c.style.bold
        ],
        "reply_hex": t.take_replies().hex(),
    }
    assert output == expect, (output, expect)


class _Claim(t.TypedDict):
    id: str
    fixtures: list[str]


class _Manifest(t.TypedDict):
    schema: str
    language: str
    module: str
    profile: str
    claims: list[_Claim]


def main() -> None:
    """Run each declared feature's fixtures under three input schedules."""
    root = pathlib.Path(__file__).resolve().parents[1]
    manifest: _Manifest = json.loads(
        (root / "companions/capabilities.json").read_text(encoding="utf-8")
    )
    assert manifest["schema"] == "libvt-capabilities/1"
    assert manifest["language"] == "JavaScript"
    assert manifest["profile"] == "published-frame/portable-v1"
    claims = manifest["claims"]
    assert claims and len({claim["id"] for claim in claims}) == len(claims)
    assert all(claim["id"] and claim["fixtures"] for claim in claims)
    module = root / manifest["module"]
    fixture_paths = sorted({path for claim in claims for path in claim["fixtures"]})
    cases: dict[str, _Case] = {}
    with tempfile.TemporaryDirectory() as folder:
        file = pathlib.Path(folder) / "case.json"
        for path in fixture_paths:
            source = root / path
            case: _Case = json.loads(source.read_text(encoding="utf-8"))
            assert case["id"] not in cases
            cases[case["id"]] = case
            wire = bytes.fromhex("".join(case["input_hex"]))
            for index, chunks in enumerate(
                (case["input_hex"], [wire.hex()], [f"{b:02x}" for b in wire])
            ):
                scheduled: _Case = {**case, "input_hex": chunks}
                python_case(scheduled)
                direct = source
                if index:
                    file.write_text(json.dumps(scheduled), encoding="utf-8")
                    direct = file
                subprocess.run(
                    ["node", module, direct], check=True, stdout=subprocess.DEVNULL
                )

        cursor = cases["position-and-wide/v1"]
        cursor["expect"]["cursor"] = [1, 6]
        style = cases["half-wide-pen/v1"]
        style["expect"]["bold_columns"] = [2]
        for incorrect in (cursor, style):
            file.write_text(json.dumps(incorrect), encoding="utf-8")
            try:
                python_case(incorrect)
            except AssertionError:
                pass
            else:
                msg = "Python accepted an incorrect terminal observation"
                raise AssertionError(msg)
            result = subprocess.run(
                ["node", module, file], capture_output=True, check=False
            )
            assert result.returncode and b"AssertionError" in result.stderr

    sys.stdout.write(
        f"{manifest['profile']}: both runtimes passed {len(cases)} fixtures across "
        f"three schedules for {len(claims)} claims and rejected "
        "both wrong expectations.\n"
    )


if __name__ == "__main__":
    main()
