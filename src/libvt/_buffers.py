"""Copy a caller's exported buffer into independently owned wire bytes."""

from __future__ import annotations

from collections import abc


def wire_bytes(data: abc.Buffer, /) -> bytes:
    """Release writable and strided exports before handing bytes to a consumer."""
    if isinstance(data, str):
        msg = (
            "wire_bytes expects bytes-like Buffer, not str; "
            "use feed_text(), send_text(), or send_line()"
        )
        raise TypeError(msg)
    if type(data) is bytes:
        return data
    with memoryview(data) as view:
        return view.tobytes()


def accepted_prefix(count: int | None, offered: int) -> int:
    """Normalize buffered and counted byte-writer results."""
    if count is None:
        return offered
    if type(count) is not int or not 0 <= count <= offered:
        msg = "byte writer returned an invalid accepted prefix length"
        raise ValueError(msg)
    return count
