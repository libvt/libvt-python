# /// vt-example
# id = "aio-stream-transport"
# title = "AsyncWriteSession (asyncio)"
# category = "Async"
# modules = ["libvt.aio"]
# primary_module = "libvt.aio"
# api_refs = [
#   "libvt.aio.attach",
#   "libvt.aio.AsyncWriteSession",
#   "libvt.aio.Writer",
# ]
# summary = "Attach an asyncio StreamReader and a reply writer to one session."
# keywords = ["aio", "asyncio", "stream", "AsyncWriteSession", "AsyncSession", "ReplyWriter"]
# icon = "asyncio"
# order = 25
# rows = 2
# cols = 24
# ///
# @step0: tip="No async stream started yet", caption="AsyncWriteSession has not pumped bytes yet."
import asyncio

from libvt.aio import attach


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
    async with attach(reader, writer, rows=2, cols=24) as stream:
        reader.feed_data(b"\x1b[32mstream ready\x1b[0m\x1b[6n")
        reader.feed_eof()
        await stream.wait_eof(timeout=5)
        await stream.drain(timeout=5)
        return stream.frame.lines, bytes(writer.buf)


lines_out, replies_out = asyncio.run(pump_demo())
assert lines_out[0] == "stream ready" and replies_out == b"\x1b[1;13R"
# @capture: target=None, rows=2, cols=24, view="events", title="AsyncWriteSession round-trip", items=[{"kind": "ScreenLines", "badge": "STREAM", "detail": lines_out[0], "fields": {"rows": 2, "cols": 24}}, {"kind": "ReplyWriter", "badge": f"{len(replies_out)}B", "detail": repr(replies_out), "fields": {"cursor_report": "row=1, col=13"}}], result={"lines": list(lines_out), "replies": repr(replies_out)}
