"""Parser edge cases: DEL inside UTF-8, colon limits and refused controls."""

from __future__ import annotations

import pytest

import libvt as vt
from libvt.errors import ProtocolError
from libvt.events import Diagnostic, Event
from libvt.parser import Csi, Params, Parser, ParserState, Print
from libvt.terminal import Boundary


class _RefusingSink:
    """A typed sink that ignores every action except C0 controls, which it refuses."""

    def on_print(self, text: str) -> None:
        """Ignore printable text."""

    def on_execute(self, byte: int) -> None:
        """Refuse a C0 control with an error."""
        msg = "embedded bell"
        raise LookupError(msg)

    def on_esc(self, intermediates: str, final: str) -> None:
        """Ignore an escape sequence."""

    def on_csi(
        self, prefix: str, params: Params, intermediates: str, final: str
    ) -> None:
        """Ignore a control sequence."""

    def on_osc(self, code: int, data: bytes, terminator: bytes) -> None:
        """Ignore an operating-system command."""

    def on_dcs(
        self, prefix: str, params: Params, intermediates: str, final: str, data: bytes
    ) -> None:
        """Ignore a device control string."""

    def on_apc(self, data: bytes) -> None:
        """Ignore an application command."""

    def on_diagnostic(self, kind: str, offset: int, detail: str) -> None:
        """Ignore a parse diagnostic."""


def test_del_flushes_incomplete_utf8() -> None:
    """DEL ends a pending UTF-8 sequence, whole or one byte at a time."""
    payload = b"\xe2\x7f\x82\xac"
    for bytewise in (False, True):
        term = vt.Terminal(rows=3, cols=8)
        if bytewise:
            for n in range(len(payload)):
                term.feed(payload[n : n + 1])
        else:
            term.feed(payload)
        assert term.frame.lines[0] == "\ufffd\ufffd\ufffd"

    stepped = vt.Terminal(rows=2, cols=8)
    first = stepped.feed_until(b"\xe2", stop=Boundary.GROUND)
    assert first.at_end and not first.matched
    second = stepped.feed_until(b"\x7f", stop=Boundary.GROUND)
    assert second.matched == Boundary.GROUND
    assert stepped.frame.lines[0] == "\ufffd"


@pytest.mark.parametrize("padding", [b"1;" * 31, b"00000001;" * 35])
def test_colon_subparameter_at_the_parameter_limit_drops_the_command(
    padding: bytes,
) -> None:
    """A colon in the last or an excess parameter cancels CUP and SGR."""
    term = vt.Terminal(rows=4, cols=8)
    term.feed(b"\x1b[3;4H\x1b[" + padding + b"1:2H")
    assert term.frame.cursor is not None
    assert term.frame.cursor.position == (2, 3)
    term.feed(b"\x1b[" + (b"0;" * 31) + b"1:2mZ")
    assert term.frame[2, 3].text == "Z"
    assert term.frame[2, 3].style.bold is False


def test_c0_refused_by_the_sink_keeps_the_open_csi() -> None:
    """A C0 control the sink refuses leaves the open CSI to finish on the next read."""
    parser = Parser()
    with pytest.raises(LookupError, match="embedded bell"):
        parser.feed_to(b"\x1b[3\x07", _RefusingSink())
    assert parser.phase == ParserState.CSI_PARAM

    actions = parser.feed(b"1mX")
    assert actions == Parser().feed(b"\x1b[31mX")
    assert isinstance(actions[0], Csi)
    assert (actions[0].final, actions[0].params.get(0)) == ("m", 31)
    assert actions[1:] == [Print("X")]


@pytest.mark.parametrize(
    ("sequence", "detail"),
    [
        (b"\x1b[999z", "CSI z"),
        (b"\x1b[?999z", "CSI ?z"),
        (b"\x1b[18;1;18;3;7$t", "CSI $t"),
        (b"\x1b[?18t", "CSI ?t"),
        (b"\x1bQ", "ESC Q"),
        (b"\x1b]9999;private\x07", "OSC 9999"),
        (b"\x1bPzprivate\x1b\\", "DCS z"),
        (b"\x1b_private\x1b\\", "APC"),
    ],
)
def test_unknown_sequences_report_the_introducer_without_the_payload(
    sequence: bytes,
    detail: str,
) -> None:
    """Report the same stream offset with or without chunk boundaries."""
    wire = b"abc" + sequence
    for size in (1, len(wire)):
        chunks = [wire[i : i + size] for i in range(0, len(wire), size)]
        seen: list[Event] = []
        reader = vt.Terminal(on_event=seen.append)
        for chunk in chunks:
            reader.feed(chunk)
        assert seen == [Diagnostic("unhandled", 3, detail)]
        assert reader.take_replies() == b""
        reader.feed(b"!")
        assert reader.frame.text == "abc!"

        strict = vt.Terminal(config=vt.Config(policy=vt.Policy(strict=True)))
        for chunk in chunks[:-1]:
            strict.feed(chunk)
        with pytest.raises(ProtocolError) as error:
            strict.feed(chunks[-1])
        exc = error.value
        assert (exc.family, exc.offset, exc.detail) == ("unhandled", 3, detail)


def test_denied_actions_are_recognized_in_strict_mode() -> None:
    """A host may refuse a known query without rejecting the protocol."""
    events: list[Event] = []
    term = vt.Terminal(
        config=vt.Config(policy=vt.Policy(strict=True)), on_event=events.append
    )
    term.feed(b"\x1b]52;c;?\x07\x1b[21t\x1bPtmux;DATA\x1b\\\x1b[b\x1b[1;1;1;1;2;2*y")
    assert events == []
    assert term.take_replies() == b""
