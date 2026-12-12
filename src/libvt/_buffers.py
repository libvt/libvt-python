"""Copy a caller's exported buffer into independently owned wire bytes."""

from __future__ import annotations

from collections import abc


def wire_bytes(data: abc.Buffer, /) -> bytes:
    """Release writable and strided exports before handing bytes to a consumer."""
    if type(data) is bytes:
        return data
    with memoryview(data) as view:
        return view.tobytes()
