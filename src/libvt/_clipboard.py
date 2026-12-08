"""Decode guest clipboard reads and size host replies before encoding them."""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass

from .config import Limits

_MIME = re.compile(rb"(?:[!#$%&'*+.^_`|~0-9A-Za-z-]+/[!#$%&'*+.^_`|~0-9A-Za-z-]+)")
_PREFIX = b"\x1b]5522;type=read"
_STATUS = b":status="
_END = b"\x1b\\"
_CHUNK = 4096


@dataclass(frozen=True, slots=True)
class MimeRead:
    """The validated fields of one private wire request."""

    selection: str
    request_id: str | None
    mime_types: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MimeAnswer:
    """One host-selected format and its unencoded data."""

    name: str
    value: str | bytes


type Decision = str | MimeAnswer | None


def mime_read(data: bytes) -> MimeRead | None:
    """Parse one MIME read without interpreting host names or clipboard data."""
    meta, sep, payload = data.partition(b";")
    if not sep:
        return None
    fields: dict[bytes, bytes] = {}
    for part in meta.split(b":"):
        key, eq, value = part.partition(b"=")
        if not eq or not key or key in fields or not value.isascii():
            return None
        fields[key] = value
    if fields.get(b"type") != b"read" or b"status" in fields:
        return None
    loc = fields.get(b"loc", b"clipboard")
    if loc not in (b"primary", b"clipboard"):
        return None
    ident = fields.get(b"id")
    if ident is not None and any(byte < 33 or byte > 126 for byte in ident):
        return None
    try:
        decoded = base64.b64decode(payload, validate=True)
    except (ValueError, binascii.Error):
        return None
    names = decoded.split(b" ")
    if names != [b"."] and not all(_MIME.fullmatch(name) for name in names):
        return None
    return MimeRead(
        "p" if loc == b"primary" else "c",
        ident.decode("ascii") if ident is not None else None,
        tuple(name.decode("ascii") for name in names),
    )


class ReplyLimitError(Exception):
    """An entire wire response cannot fit in the recipient's configured budget."""


def _bytes64(size: int) -> int:
    return (size + 2) // 3 * 4


def _utf8_size(text: str) -> int:
    if text.isascii():
        return len(text)
    return sum(1 + (n >= 128) + (n >= 2048) + (n >= 65536) for n in map(ord, text))


def _admit(limits: Limits, name: str, size: int, detail: str) -> None:
    if not limits._within(name, size):
        raise ReplyLimitError(detail)


def _wire_budget(limits: Limits, size: int) -> None:
    _admit(limits, "max_reply_bytes", size, "reply byte budget")


def _prefix_size(ident: str | None) -> int:
    return len(_PREFIX) + (4 + len(ident) if ident is not None else 0)


def _prefix(ident: str | None) -> bytes:
    return _PREFIX + (b":id=" + ident.encode("ascii") if ident is not None else b"")


def refusal(ident: str | None, status: bytes, limits: Limits, queued: int) -> bytes:
    """Encode one MIME error following the same reply budget as approvals."""
    _wire_budget(limits, queued + _prefix_size(ident) + len(_STATUS + status + _END))
    return _prefix(ident) + _STATUS + status + _END


def answer(
    selection: str,
    mime: MimeRead | None,
    decision: Decision,
    limits: Limits,
    queued: int,
) -> bytes:
    """Size the complete reply before encoding any host clipboard data."""
    if mime is None:
        if decision is None:
            return b""
        if not isinstance(decision, str):
            msg = "OSC 52 accepts text/plain text"
            raise TypeError(msg)
        size = _utf8_size(decision)
        _admit(limits, "max_transfer_bytes", size, "clipboard transfer")
        head = b"\x1b]52;" + selection.encode("ascii") + b";"
        _wire_budget(limits, queued + len(head) + _bytes64(size) + len(_END))
        return head + base64.b64encode(decision.encode("utf-8")) + _END
    ident = mime.request_id
    if decision is None:
        return refusal(ident, b"EPERM", limits, queued)
    if not isinstance(decision, MimeAnswer):
        decision = MimeAnswer("text/plain", decision)
    if mime.mime_types == (".",):
        mime_name = b"."
        supplied = decision.value if decision.name == "." else decision.name
    elif decision.name in mime.mime_types:
        mime_name, supplied = decision.name.encode("ascii"), decision.value
    else:
        mime_name, supplied = b"", ""
    size = _utf8_size(supplied) if isinstance(supplied, str) else len(supplied)
    _admit(limits, "max_transfer_bytes", size, "clipboard transfer")
    prefix = _prefix_size(ident) + len(_STATUS)
    total = queued + 2 * prefix + len(b"OKDONE") + 2 * len(_END)
    full, tail = divmod(size, _CHUNK)
    if mime_name:
        count = full + int(bool(tail) or not size)
        total += (
            count
            * (prefix + len(b"DATA:mime=;") + _bytes64(len(mime_name)) + len(_END))
            + full * _bytes64(_CHUNK)
            + _bytes64(tail)
        )
    _wire_budget(limits, total)
    packet = _prefix(ident) + _STATUS
    pieces = [packet + b"OK" + _END]
    if mime_name:
        header = packet + b"DATA:mime=" + base64.b64encode(mime_name) + b";"
        data = supplied.encode("utf-8") if isinstance(supplied, str) else supplied
        pieces.extend(
            header + base64.b64encode(data[i : i + _CHUNK]) + _END
            for i in range(0, max(1, len(data)), _CHUNK)
        )
    pieces.append(packet + b"DONE" + _END)
    return b"".join(pieces)
