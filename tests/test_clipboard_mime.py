"""Bounded clipboard consent is independent of transport and ordinary replies."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import pytest

from libvt import Config, Limits, Policy, Terminal, aio
from libvt.errors import CheckpointError, RequestExpired
from libvt.events import ClipboardRead, Event
from libvt.recording import Recording

_QUERY = (
    b"\x1b]5522;id=paper:type=read:loc=primary;"
    + base64.b64encode(b"text/html text/plain")
    + b"\x1b\\"
)
_PLAIN = b"\x1b]52;p;?\x1b\\"


def _messages(wire: bytes) -> list[tuple[dict[bytes, bytes], bytes]]:
    records = []
    for packet in wire.split(b"\x1b\\"):
        if not packet:
            continue
        assert packet.startswith(b"\x1b]5522;")
        meta, _, data = packet.removeprefix(b"\x1b]5522;").partition(b";")
        fields = dict(item.split(b"=", 1) for item in meta.split(b":"))
        records.append((fields, base64.b64decode(data, validate=True)))
    return records


def test_event_budget_charges_mime_names_and_the_request_id() -> None:
    """A discarded MIME read gets a refusal and releases the next decision."""
    from libvt._pty_session import _Events

    # Envelope, selection, identifier and both requested MIME types.
    charge = 64 + len("p") + len("paper") + len("text/html") + len("text/plain")
    limits = Limits(max_event_bytes=charge - 1, max_pending_requests=1)
    queue = _Events(limits)
    term = Terminal(
        config=Config(policy=Policy(clipboard_read="ask"), limits=limits),
        on_event=queue.record,
    )
    term.feed(_QUERY + _QUERY.replace(b"paper", b"note"))
    assert _messages(term.take_replies()) == [
        ({b"type": b"read", b"id": b"paper", b"status": b"EPERM"}, b"")
    ]
    (read,) = queue.drain()
    assert isinstance(read, ClipboardRead)
    assert read.request_id == "note" and read.mime_types == ("text/html", "text/plain")
    read.decline()


def test_denial_empty_approval_and_unavailable_mime_are_distinct() -> None:
    """Default permission, an approved empty text and decline have separate replies."""
    got: list[Event] = []
    term = Terminal(on_event=got.append)
    term.feed(_QUERY + _PLAIN + b"\x1b[5n")
    wire = term.take_replies()
    assert wire.endswith(b"\x1b[0n")
    meta, data = _messages(wire.removesuffix(b"\x1b[0n"))[0]
    assert (meta[b"id"], meta[b"status"], data) == (b"paper", b"EPERM", b"")
    assert not any(isinstance(e, ClipboardRead) for e in got)

    term = Terminal(
        config=Config(policy=Policy(clipboard_read="ask")), on_event=got.append
    )
    term.feed(_QUERY)
    ask = next(e for e in reversed(got) if isinstance(e, ClipboardRead))
    assert (ask.protocol, ask.selection, ask.request_id) == (5522, "p", "paper")
    assert ask.mime_types == ("text/html", "text/plain")
    ask.reply("")
    statuses = _messages(term.take_replies())
    assert [m[b"status"] for m, _ in statuses] == [b"OK", b"DATA", b"DONE"]
    assert statuses[1][1] == b""
    with pytest.raises(RequestExpired):
        ask.decline()
    term.feed(_QUERY.replace(b"dGV4dC9odG1sIHRleHQvcGxhaW4=", b"aW1hZ2UvcG5n"))
    ask = next(e for e in reversed(got) if isinstance(e, ClipboardRead))
    ask.reply("secret")
    assert [m[b"status"] for m, _ in _messages(term.take_replies())] == [b"OK", b"DONE"]
    term.feed(_QUERY)
    ask = next(e for e in reversed(got) if isinstance(e, ClipboardRead))
    ask.decline()
    assert _messages(term.take_replies())[0][0][b"status"] == b"EPERM"


def test_mime_reset_expires_an_identical_request_on_replay(tmp_path: Path) -> None:
    """Reusing a request id after a guest reset answers only the live read."""
    got: list[Event] = []
    term = Terminal(
        config=Config(policy=Policy(clipboard_read="ask")), on_event=got.append
    )
    with term.record() as journal:
        term.feed(_QUERY + b"\x1bc" + _QUERY)
        expired, live = [e for e in got if isinstance(e, ClipboardRead)]
        with pytest.raises(RequestExpired):
            expired.reply("old")
        live.reply("go")
    path = tmp_path / "reset.vtr"
    journal.save(path)
    wire = term.take_replies()
    assert [data for _, data in _messages(wire) if data] == [b"go"]
    assert journal.replay().take_replies() == wire
    assert Recording.load(path).replay(chunk_size=1).take_replies() == wire


def test_multiple_endpoints_replay_in_approval_order(tmp_path: Path) -> None:
    """Keep the wire request identity over delayed decisions and file replay."""
    got: list[Event] = []
    term = Terminal(
        config=Config(policy=Policy(clipboard_read="ask")), on_event=got.append
    )
    with term.record() as rec:
        term.feed(_QUERY + _PLAIN + _QUERY.replace(b"paper", b"green"))
        a, b, c = [e for e in got if isinstance(e, ClipboardRead)]
        c.reply("界" * 2100)
        b.reply("middle")
        a.decline()
        term.feed(b"!")
        rec.mark("answers", frame=term.frame)
    path = tmp_path / "clip.vtr"
    rec.save(path)
    wire = term.take_replies()
    head, ended = wire.split(b"\x1b]52;p;bWlkZGxl\x1b\\")
    replies = _messages(head)
    assert [m[b"status"] for m, _ in replies] == [b"OK", b"DATA", b"DATA", b"DONE"]
    assert all(m[b"id"] == b"green" for m, _ in replies)
    data = [d for m, d in replies if m[b"status"] == b"DATA"]
    assert all(len(d) <= 4096 for d in data)
    assert b"".join(data) == ("界" * 2100).encode()
    assert all(
        base64.b64decode(m[b"mime"]) == b"text/plain"
        for m, _ in replies
        if b"mime" in m
    )
    assert _messages(ended)[0][0][b"id"] == b"paper"
    stored = Recording.load(path)
    assert stored.replay(to="answers", chunk_size=1).take_replies() == wire


def test_pending_and_reply_quotas_precede_allocating_host_text() -> None:
    """Both protocols refuse a large host answer before encoding it."""
    got: list[Event] = []
    term = Terminal(
        config=Config(
            policy=Policy(clipboard_read="ask"),
            limits=Limits(max_pending_requests=1, max_reply_bytes=128),
        ),
        on_event=got.append,
    )
    term.feed(_PLAIN + _QUERY)
    (initial_request,) = [e for e in got if isinstance(e, ClipboardRead)]
    assert _messages(term.take_replies())[0][0][b"status"] == b"EBUSY"
    initial_request.decline()

    class Unencodable(str):
        def encode(self, encoding: str = "utf-8", errors: str = "strict") -> bytes:
            pytest.fail("the oversized payload was encoded before admission")

    large = Unencodable("z" * 2_000_000)
    for query in (_PLAIN, _QUERY):
        term.feed(query)
        ask = next(e for e in reversed(got) if isinstance(e, ClipboardRead))
        ask.reply(large)
        assert term.take_replies() == b""
        with pytest.raises(RequestExpired):
            ask.reply("again")
    term.feed(_QUERY)
    ask = next(e for e in reversed(got) if isinstance(e, ClipboardRead))
    term.reset()
    with pytest.raises(RequestExpired):
        ask.reply("late")


def test_binary_mime_approval_reaches_the_attached_writer() -> None:
    """A delayed approval crosses the owning event loop and retains binary data."""

    async def exercise() -> None:
        reader = asyncio.StreamReader()
        output = bytearray()
        sent = asyncio.Event()

        class Writer:
            def write(self, data: bytes) -> None:
                output.extend(data)

            async def drain(self) -> None:
                sent.set()

            def close(self) -> None:
                pass

            async def wait_closed(self) -> None:
                pass

        pending: list[Event] = []
        config = Config(policy=Policy(clipboard_read="ask"))
        async with aio.attach(
            reader, Writer(), config=config, on_event=pending.append
        ) as stream:
            reader.feed_data(b"\x1b]5522;type=read;aW1hZ2UvcG5n\x1b\\READY")
            await stream.wait_for("READY", timeout=2)
            request = next(e for e in pending if isinstance(e, ClipboardRead))
            await asyncio.to_thread(request.reply, b"\x00\xff", mime="image/png")
            await asyncio.wait_for(sent.wait(), 2)
            reader.feed_eof()
            await stream.wait_closed(timeout=2)
            with pytest.raises(RequestExpired):
                request.decline()
        replies = _messages(bytes(output))
        assert [m[b"status"] for m, _ in replies] == [b"OK", b"DATA", b"DONE"]
        assert (base64.b64decode(replies[1][0][b"mime"]), replies[1][1]) == (
            b"image/png",
            b"\x00\xff",
        )

    asyncio.run(exercise())


def test_unhandled_queries_and_receiver_byte_boundaries(tmp_path: Path) -> None:
    """A missing handler refuses immediately, and replay respects a narrower quota."""
    policy = Policy(clipboard_read="ask")
    inert = Terminal(
        config=Config(policy=policy, limits=Limits(max_pending_requests=0))
    )
    with inert.record() as rec:
        inert.feed(_PLAIN + _QUERY + b"\x1b[5n")
    unchanged = inert.take_replies()
    assert unchanged.endswith(b"\x1b[0n")
    assert _messages(unchanged[:-4])[0][0][b"status"] == b"EPERM"
    assert rec.replay().take_replies() == unchanged

    def approve(event: Event) -> None:
        if isinstance(event, ClipboardRead):
            event.reply("界" * 1400)

    source = Terminal(config=Config(policy=policy), on_event=approve)
    with source.record() as saved:
        source.feed(b"\x1b[5n" + _QUERY)
    wire = source.take_replies()
    file = tmp_path / "amount.vtr"
    saved.save(file)
    for extent in (len(wire) - 1, len(wire)):
        limits = Limits(max_reply_bytes=extent)
        receiver = Terminal(
            config=Config(policy=policy, limits=limits), on_event=approve
        )
        receiver.feed(b"\x1b[5n" + _QUERY)
        observed = receiver.take_replies()
        opened = Recording.load(file, limits=limits)
        if extent == len(wire):
            assert observed == opened.replay().take_replies() == wire
        else:
            assert observed == b"\x1b[0n"
            with pytest.raises(CheckpointError, match="reply bytes"):
                opened.replay()
