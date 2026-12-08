"""Program status reports: malformed numbers, titles and stop offsets."""

from __future__ import annotations

import base64

import pytest

import libvt as vt
from libvt import events
from libvt.config import QueryBehavior
from libvt.terminal import Boundary


def test_malformed_osc_integers_are_ignored() -> None:
    """Oversized or non-ASCII numbers raise nothing, set no status and send no reply."""
    seen: list[events.Event] = []
    term = vt.Terminal(rows=3, cols=12, on_event=seen.append)
    term.feed(b"\x1b]" + b"9" * 4_500 + b";x\x07")
    term.feed(
        "\x1b]9;4;²;²\x07\x1b]133;D;--5\x07\x1b]133;D;²\x07".encode()
        + b"\x1b]7501;state=working:progress=+50\x07"
        + b"\x1b]7501;state=working:progress=101\x07"
        + b"\x1b]7;file://[\x07\x1b]7;file://[bad]/tmp\x07"
        + "\x1b]7;file://\uff03/tmp\x07".encode()
        + b"\x1b]9;9;file://[\x07"
        + b"\x1b]10;#-f-f-f\x07\x1b]10;rgb:-fff/-fff/-fff\x07\x1b]10;?\x07"
        + b"\x1b]133;D;-42\x07"
    )
    frame = term.frame
    assert [zone.exit_code for zone in frame.prompt_zones] == [None, None, -42]
    assert not frame.statuses
    assert not [e for e in seen if isinstance(e, events.StatusChanged)]
    assert b"-" not in term.take_replies()


def test_status_titles_are_base64_and_reject_bidi_spoofing() -> None:
    """A title decodes from base64; a bidi override or bad base64 is refused."""
    term = vt.Terminal(rows=6, cols=40)
    title = base64.b64encode("Compiling 日本".encode()).decode("ascii")
    term.feed(
        f"\x1b]7501;state=working:id=build:progress=50:title={title}\x1b\\".encode()
    )
    assert term.frame.statuses["build"].title == "Compiling 日本"

    spoofed = base64.b64encode("ok\u202eevil".encode()).decode("ascii")
    for name, value in (("spoof", spoofed), ("garbled", "!!!notbase64")):
        term.feed(f"\x1b]7501;state=error:id={name}:title={value}\x1b\\".encode())
    assert list(term.frame.statuses) == ["build"]


@pytest.mark.parametrize("terminator", [b"\x07", b"\x1b\\"])
def test_status_stop_offset_follows_each_osc_terminator(terminator: bytes) -> None:
    """Stopping on a status change returns the offset after BEL or ST and can resume."""
    term = vt.Terminal(rows=2, cols=8)
    before = term.frame
    status = b"\x1b]7501;state=working:id=job" + terminator
    wire = "界".encode() + status + b"NEXT"
    step = term.feed_until(wire, stop=Boundary.STATUS)
    assert (step.offset, step.matched, step.at_end) == (
        len("界".encode() + status),
        Boundary.STATUS,
        False,
    )
    frame = term.frame
    assert frame.cursor is not None
    selected = frame.statuses.most_urgent
    assert selected is not None and selected.id == "job"
    assert (frame.lines, frame.cursor.col, before.lines) == (("界", ""), 2, ("", ""))

    rest = term.feed_until(wire, offset=step.offset)
    assert rest.at_end and not rest.matched
    assert term.frame.lines == ("界NEXT", "")


def test_empty_rex_capabilities_suppress_only_the_status_reply() -> None:
    """An empty capability list declines both forms of the status query."""
    profile = vt.Profile(queries=QueryBehavior(rex_capabilities=""))
    term = vt.Terminal(config=vt.Config(profile=profile))
    for byte in b"\x1b]7501;?\x07\x1b]7501;?\x1b\\\x1b[6n":
        term.feed(bytes([byte]))
    assert term.take_replies() == b"\x1b[1;1R"
