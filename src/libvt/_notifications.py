"""Desktop notices decoded from OSC 9, OSC 99 and OSC 777."""

from __future__ import annotations

import base64
import binascii
import codecs
import re
from collections import abc
from dataclasses import dataclass, field

from .config import Limits, Policy, _ReplayLimits
from .events import Notification, Urgency


@dataclass(slots=True)
class PendingNotice:
    """Bounded title and body bytes retained across OSC 99 records."""

    title: bytearray = field(default_factory=bytearray)
    body: bytearray = field(default_factory=bytearray)
    urgency: Urgency = "normal"


def _printable_parts(data: bytes | bytearray, limit: int) -> abc.Iterator[str]:
    decoder = codecs.getincrementaldecoder("utf-8")("ignore")
    stop = min(len(data), limit)
    for start in range(0, stop, 1024):
        for ch in decoder.decode(data[start : min(start + 1024, stop)]):
            cp = ord(ch)
            if cp < 32 or 127 <= cp < 160:
                yield f"\\x{cp:02x}"
            elif 0x202A <= cp <= 0x202E or 0x2066 <= cp <= 0x2069:
                yield f"\\u{cp:04x}"
            else:
                yield ch


def _bounded_text(
    data: bytes | bytearray, limits: Limits, previous: int = 0
) -> tuple[str, int]:
    budget = limits.max_notification_bytes - previous
    parts = []
    used = 0
    for ch in _printable_parts(data, budget):
        size = len(ch.encode())
        if used + size > budget:
            break
        used += size
        parts.append(ch)
    if (
        isinstance(limits, _ReplayLimits)
        and budget < limits.sender.max_notification_bytes - previous
    ):
        # Compare the sender's rendered prefix without keeping its longer text.
        sender_budget = limits.sender.max_notification_bytes - previous
        count = 0
        for ch in _printable_parts(data, sender_budget):
            count += len(ch.encode())
            if count > sender_budget:
                break
            if count > used:
                limits._refuse("max_notification_bytes")
    return "".join(parts), used


def consume(
    code: int,
    data: bytes,
    terminator: bytes,
    pending: dict[str, PendingNotice],
    policy: Policy,
    limits: Limits,
) -> Notification | bytes | None:
    """Return a completed event or a permitted capability reply."""
    if not policy.allow_notifications:
        return None
    if code == 9:
        command, sep, value = data.partition(b";")
        if (
            (not sep and command in (b"5", b"10", b"12"))
            or (command == b"10" and value in (b"0", b"1", b"2", b"3"))
            or (sep and command in (b"1", b"2", b"3", b"6", b"7", b"8", b"11"))
        ):
            return None
        body, _ = _bounded_text(data, limits)
        return Notification("", body, "normal", source="OSC 9") if body else None
    if code == 777:
        if not data.startswith(b"notify;"):
            return None
        title, marker, message = data[7:].partition(b";")
        if not marker:
            return None
        head, used = _bounded_text(title, limits)
        body, _ = _bounded_text(message, limits, used)
        return (
            Notification(head, body, "normal", source="OSC 777")
            if head or body
            else None
        )

    meta, marker, payload = data.partition(b";")
    if not marker or not meta.isascii():
        return None
    options = dict(
        item.split("=", 1) for item in meta.decode("ascii").split(":") if "=" in item
    )
    ident = options.get("i", "")
    ident = ident[:128] if re.fullmatch(r"[a-zA-Z0-9+_.-]+", ident) else ""
    part = options.get("p", "title")
    if part == "?":
        if policy.allow_notification_queries:
            return (
                f"\x1b]99;i={ident or '0'}:p=?;p=title,body:a=focus:u=0,1,2".encode(
                    "ascii"
                )
                + terminator
            )
        return None
    if part in ("alive", "close"):
        pending.pop(ident, None)
        return None
    notice = pending.get(ident) or PendingNotice()
    if part in ("title", "body"):
        if options.get("e") == "1":
            encoded = payload.strip()
            try:
                payload = base64.b64decode(
                    encoded + b"=" * (-len(encoded) % 4), validate=True
                )
            except binascii.Error:
                return None
        used = len(notice.title) + len(notice.body)
        available = limits._clamp("max_notification_bytes", used + len(payload)) - used
        target = notice.title if part == "title" else notice.body
        target.extend(payload[:available])
    urgency: dict[str, Urgency] = {"0": "low", "1": "normal", "2": "high"}
    notice.urgency = urgency.get(options.get("u", ""), notice.urgency)
    if options.get("d") == "0":
        if ident not in pending:
            limits._clamp("max_pending_notifications", len(pending) + 1)
        if limits.max_pending_notifications:
            if (
                ident not in pending
                and len(pending) >= limits.max_pending_notifications
            ):
                del pending[next(iter(pending))]
            pending[ident] = notice
        return None
    pending.pop(ident, None)
    head, used = _bounded_text(notice.title, limits)
    body, _ = _bounded_text(notice.body, limits, used)
    return (
        Notification(head, body, notice.urgency, source="OSC 99", notification_id=ident)
        if head or body
        else None
    )
