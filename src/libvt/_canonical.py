"""Track the incomplete input line on a POSIX terminal master."""

from __future__ import annotations

import collections
import os
import re
import sys

if sys.platform == "win32":
    msg = "a POSIX line discipline is required"
    raise ImportError(msg)

import fcntl
import struct
import termios

_STRIP = bytes(i & 0x7F for i in range(256))
_WORD = frozenset(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
if sys.platform == "linux":
    # N_TTY classifies the leading byte as a Latin-1 letter, even with IUTF8.
    _WORD |= frozenset(range(0xC0, 0x100)) - {0xD7, 0xF7}

# Linux publishes IUTF8 as 0040000 even when Python omits the termios name.
_IUTF8_FALLBACK = 0o40000 if sys.platform == "linux" else 0


class CanonicalInput:
    """Account for queued master bytes while the slave uses canonical mode."""

    def __init__(self, master: int, *, packets: bool) -> None:
        self._master = master
        self._pending = bytearray()
        self._literal = False
        self._signal = False
        # Share the writer's bounded payloads. Only the head may be partly sent.
        self._writes: collections.deque[tuple[bytes, bool]] | None = (
            collections.deque() if packets else None
        )
        self._sent = 0
        self._limit = self._disabled = -1
        try:
            self._disabled = os.fpathconf(master, "PC_VDISABLE")
            self._limit = (
                4096
                if sys.platform == "linux"
                else os.fpathconf(master, "PC_MAX_CANON")
            )
        except (ValueError, OSError):
            pass

    def admit(self, data: bytes, line: bool) -> None:
        """Reject a lossy line before queuing any of its encoded bytes."""
        literal = self._literal
        self._account(data, line)
        if self._writes is not None and data:
            self._writes.append((data, literal))

    def written(self, count: int) -> None:
        """Advance by the prefix accepted by the master."""
        if self._writes:
            self._sent += count
            if self._sent == len(self._writes[0][0]):
                self._writes.popleft()
                self._sent = 0

    def flushed(self, *, output: bool) -> None:
        """Drop the child's line and reapply only bytes waiting in the writer."""
        # A signal also flushes output. We already counted its suffix separately.
        signal = self._signal and output
        self._signal = False
        if signal:
            return

        # Linux keeps literal-next across an input flush. Recover it at the
        # write boundary before applying any queued erase or quote characters.
        if sys.platform == "linux" and self._writes:
            first, self._literal = self._writes[0]
            if self._sent:
                self._account(first[: self._sent], False)
        else:
            self._literal = False
        self._pending.clear()
        self._signal = False
        if self._writes:
            self._account(
                b"".join(data for data, _ in self._writes)[self._sent :], False
            )

    def _account(self, data: bytes, line: bool) -> None:
        try:
            attrs = termios.tcgetattr(self._master)
            flags, local, cc = attrs[0], attrs[3], attrs[6]
            if (
                self._limit <= 0
                or not local & termios.ICANON
                or local & getattr(termios, "EXTPROC", 0)
            ):
                self._pending.clear()
                self._literal = self._signal = False
                return
            if sys.platform == "linux":
                # Only the standard N_TTY discipline has the 4096-byte line buffer.
                discipline = fcntl.ioctl(self._master, termios.TIOCGETD, bytes(4))
                if struct.unpack("i", discipline)[0] != 0:
                    self._pending.clear()
                    self._literal = self._signal = False
                    return
        except (termios.error, OSError):
            # A PTY can hang up between admission and the writer's native call.
            return

        actions: dict[int, str] = {10: "keep" if flags & termios.INLCR else "end"}
        if flags & termios.IGNCR:
            actions[13] = "drop"
        elif flags & termios.ICRNL:
            actions[13] = "end"

        def control(index: int, action: str) -> None:
            value = cc[index]
            code = value if isinstance(value, int) else ord(value)
            if code != self._disabled:
                actions[code] = action

        control(termios.VEOF, "end")
        control(termios.VEOL, "end")
        control(termios.VERASE, "erase")
        control(termios.VKILL, "end")
        if local & termios.ISIG:
            for index in (termios.VINTR, termios.VQUIT, termios.VSUSP):
                control(index, "drop" if local & termios.NOFLSH else "signal")
        if flags & termios.IXON:
            control(termios.VSTART, "drop")
            control(termios.VSTOP, "drop")
        if local & termios.IEXTEN:
            control(termios.VWERASE, "word")
            control(termios.VLNEXT, "quote")
            control(termios.VREPRINT, "drop")
            if hasattr(termios, "VEOL2"):
                control(termios.VEOL2, "end")
        if flags & termios.ISTRIP:
            data = data.translate(_STRIP)
        elif flags & termios.PARMRK:
            actions[255] = "mark"

        pending = self._pending.copy() if line else self._pending
        literal = self._literal
        signal = self._signal
        capacity = self._limit - 1
        utf8 = flags & getattr(termios, "IUTF8", _IUTF8_FALLBACK)

        def append(source: bytes, start: int, end: int) -> None:
            room = capacity - len(pending)
            if line and end - start > room:
                msg = f"canonical line exceeds {self._limit} bytes including Enter"
                raise ValueError(msg)
            pending.extend(source[start : min(end, start + room)])

        def last_start() -> int:
            start = len(pending) - 1
            if utf8:
                while start > 0 and pending[start] & 0xC0 == 0x80:
                    start -= 1
            return max(0, start)

        end = 0
        for match in re.finditer(b"[" + re.escape(bytes(actions)) + b"]", data):
            i = match.start()
            if end < i:
                append(data, end, i)
                literal = False
            code = data[i]
            action = actions[code]
            if literal or action == "keep":
                append(data, i, i + 1)
                literal = False
            elif action == "signal":
                signal = True
                pending.clear()
            elif action == "end":
                pending.clear()
            elif action == "erase":
                del pending[last_start() :]
            elif action == "word":
                in_word = False
                while pending:
                    start = last_start()
                    if pending[start] in _WORD:
                        in_word = True
                    elif in_word:
                        break
                    del pending[start:]
            elif action == "quote":
                literal = True
            elif action == "mark":
                append(b"\xff\xff", 0, 2)
            end = i + 1
        if end < len(data):
            append(data, end, len(data))
            literal = False
        self._pending, self._literal, self._signal = pending, literal, signal
