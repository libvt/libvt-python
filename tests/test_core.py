"""Cross-language wire, cells and cursor."""

from __future__ import annotations

import base64
import json
import pathlib
import runpy
import zlib

import pytest

import libvt as vt
from libvt._properties import PACKED
from scripts import generate_ucd


def test_shared_fixture() -> None:
    """Check the common wire input against every expected presentation field."""
    case = json.loads(
        (pathlib.Path(__file__).parent / "styled-wide-cursor-reply-v1.json").read_text(
            encoding="utf-8"
        )
    )
    term = vt.Terminal(**case["size"])
    for chunk in case["input_hex"]:
        term.feed(bytes.fromhex(chunk))
    expected = case["expect"]
    assert list(term.frame.lines) == expected["lines"]
    assert [c.width for c in term.frame[0]][:3] == expected["widths"]
    assert term.frame.cursor is not None
    assert list(term.frame.cursor.position) == expected["cursor"]
    assert [
        i for i, c in enumerate(term.frame[0]) if c.style.bold and c.width
    ] == expected["bold_columns"]
    assert term.take_replies().hex() == expected["reply_hex"]


def test_unicode_generator_writes_the_installed_property_table(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regenerating the two stages updates the table that the terminal reads."""
    target = tmp_path / "src/libvt"
    target.mkdir(parents=True)
    monkeypatch.setattr(
        generate_ucd, "__file__", str(tmp_path / "scripts/generate_ucd.py")
    )
    raw = zlib.decompress(base64.b85decode(PACKED))
    split = 4 + int.from_bytes(raw[:4], "little")
    monkeypatch.setattr(
        generate_ucd, "build_tables", lambda _: (raw[4:split], raw[split:])
    )
    assert generate_ucd.main([]) == 0
    rebuilt = runpy.run_path(str(target / "_properties.py"))
    assert zlib.decompress(base64.b85decode(rebuilt["PACKED"])) == raw
