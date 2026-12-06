# /// vt-example
# id = "aio-stream-transport"
# title = "AsyncTerminalStream (asyncio)"
# category = "Async"
# modules = ["libvt.aio.core", "libvt.aio.stream"]
# primary_module = "libvt.aio.stream"
# api_refs = [
#   "libvt.aio.AsyncTerminalStream",
#   "libvt.aio.AsyncSession",
#   "libvt.aio.ReplyWriter",
# ]
# summary = "Drive AsyncTerminalStream over asyncio StreamReader/ReplyWriter transports."
# keywords = ["aio", "asyncio", "stream", "AsyncTerminalStream", "AsyncSession", "ReplyWriter"]
# icon = "asyncio"
# order = 25
# rows = 2
# cols = 24
# ///
# @step0: tip="No async stream started yet", caption="AsyncTerminalStream has not pumped bytes yet."
import asyncio

from libvt.aio import AsyncTerminalStream


class BufferWriter:
    """In-memory ReplyWriter collecting outbound terminal replies."""

    def __init__(self) -> None:
        self.buf = bytearray()

    def write(self, data: bytes, /) -> None:
        self.buf.extend(data)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        pass

    async def wait_closed(self) -> None:
        await asyncio.sleep(0)


# @step: tip="Pump stream & deliver DSR reply", caption="pumps asyncio.StreamReader chunks into Terminal and flushes CSI 6n replies via ReplyWriter.", call="asyncio.run(pump_demo())", returns="tuple[tuple[str, ...], bytes]"
async def pump_demo() -> tuple[tuple[str, ...], bytes]:
    reader = asyncio.StreamReader()
    writer = BufferWriter()
    stream = AsyncTerminalStream(reader, writer, rows=2, cols=24)
    reader.feed_data(b"\x1b[32mstream ready\x1b[0m\x1b[6n")
    reader.feed_eof()
    await stream.pump_once()
    await stream.drain()
    snap = stream.terminal.snapshot()
    await stream.aclose()
    return (snap.lines, bytes(writer.buf))


lines_out, replies_out = asyncio.run(pump_demo())
assert lines_out[0] == "stream ready" and replies_out == b"\x1b[1;13R"
# @capture: target=None, rows=2, cols=24, view="events", title="AsyncTerminalStream round-trip", items=[{"kind": "ScreenLines", "badge": "STREAM", "detail": lines_out[0], "fields": {"rows": 2, "cols": 24}}, {"kind": "ReplyWriter", "badge": f"{len(replies_out)}B", "detail": repr(replies_out), "fields": {"cursor_report": "row=1, col=13"}}], result={"lines": list(lines_out), "replies": repr(replies_out)}
