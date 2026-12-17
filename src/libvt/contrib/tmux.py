"""Parse tmux control records, capture panes, or attach to a live server."""

from __future__ import annotations

import importlib
import re
import typing as t
from collections import abc
from dataclasses import dataclass

from .._buffers import wire_bytes
from ..config import _count

if t.TYPE_CHECKING:
    from ._tmux_client import ControlClient, PaneControl, PaneObserver, connect
    from ._tmux_profile import PROFILE, parse_version, profile
    from ._tmux_server import TmuxServer
    from .tmux_capture import PaneCapture, SavedPrimaryCapture, decode_capture
    from .tmux_commands import (
        CaptureCommand,
        WindowCapture,
        capture_pane,
        capture_window,
        list_window,
    )
    from .tmux_window import Layout, PaneBorder, compose, parse_layout

__all__ = [
    "PROFILE",
    "CaptureCommand",
    "ControlClient",
    "ControlEvent",
    "ControlParser",
    "Layout",
    "PaneBorder",
    "PaneCapture",
    "PaneControl",
    "PaneObserver",
    "SavedPrimaryCapture",
    "TmuxServer",
    "WindowCapture",
    "capture_pane",
    "capture_window",
    "compose",
    "connect",
    "decode_capture",
    "list_window",
    "parse_layout",
    "parse_version",
    "profile",
    "unescape_tmux_control_output",
]

_exports = {
    "PROFILE": "_tmux_profile",
    "CaptureCommand": "tmux_commands",
    "ControlClient": "_tmux_client",
    "Layout": "tmux_window",
    "PaneBorder": "tmux_window",
    "PaneCapture": "tmux_capture",
    "PaneControl": "_tmux_client",
    "PaneObserver": "_tmux_client",
    "SavedPrimaryCapture": "tmux_capture",
    "TmuxServer": "_tmux_server",
    "WindowCapture": "tmux_commands",
    "capture_pane": "tmux_commands",
    "capture_window": "tmux_commands",
    "compose": "tmux_window",
    "connect": "_tmux_client",
    "decode_capture": "tmux_capture",
    "list_window": "tmux_commands",
    "parse_layout": "tmux_window",
    "parse_version": "_tmux_profile",
    "profile": "_tmux_profile",
}


def __getattr__(name: str) -> object:
    """Load each optional tmux operation from its owner."""
    if name not in _exports:
        raise AttributeError(name)
    result = getattr(importlib.import_module("." + _exports[name], __package__), name)
    globals()[name] = result
    return result


def __dir__() -> list[str]:
    """List names without importing the native client or the emulator."""
    return sorted(set(globals()) | set(__all__))


@dataclass(frozen=True, slots=True)
class ControlEvent:
    """One tmux control record with its command identity or addressed pane."""

    kind: str
    pane_id: str | None = None
    data: bytes = b""
    timestamp: int | None = None
    command_number: int | None = None
    flags: int | None = None
    truncated: bool = False
    age_ms: int | None = None


_GUARD = re.compile(rb"%(begin|end|error) ([0-9]{1,20}) ([0-9]{1,20}) ([0-9]{1,20})")
_CC = b"\x1bP1000p"


def unescape_tmux_control_output(data: abc.Buffer | str) -> bytes:
    """Decode complete three-digit octal escapes in a single pane payload.

    Text uses UTF-8 with surrogateescape. Incomplete escapes remain literal.
    See :ref:`the bare payload example <tmux-bare-payload>`.
    For fragmented records, use :meth:`ControlParser.feed`.
    """
    raw = (
        data.encode("utf-8", "surrogateescape")
        if isinstance(data, str)
        else wire_bytes(data)
    )
    return re.sub(rb"\\([0-3][0-7]{2})", lambda m: bytes([int(m[1], 8)]), raw)


class ControlParser:
    """Incremental control-mode records with bounded line and reply storage."""

    def __init__(
        self,
        *,
        limit: int = 8_388_608,
        max_line_bytes: int | None = None,
        max_block_bytes: int | None = None,
    ) -> None:
        default = _count(limit, "limit", positive=True)
        self._line_limit = (
            default
            if max_line_bytes is None
            else _count(max_line_bytes, "max_line_bytes", positive=True)
        )
        self._block_limit = (
            default
            if max_block_bytes is None
            else _count(max_block_bytes, "max_block_bytes", positive=True)
        )
        self._partial = bytearray()
        self._cut = False
        self._guard: tuple[int, int, int] | None = None
        self._block = bytearray()
        self._block_cut = False

    @property
    def at_line_boundary(self) -> bool:
        """Whether the next byte begins a fresh control-mode line."""
        return not self._partial and not self._cut

    def feed(self, data: abc.Buffer) -> list[ControlEvent]:
        """Decode entire records; a control line may span any number of calls."""
        raw = wire_bytes(data)
        out = []
        start = 0
        while start < len(raw):
            end = raw.find(b"\n", start)
            stop = len(raw) if end == -1 else end
            keep = min(stop - start, self._line_limit - len(self._partial))
            self._partial.extend(raw[start : start + keep])
            self._cut |= start + keep < stop
            if end < 0:
                if self._guard is None and self._partial == b"\x1b\\":
                    self._partial.clear()
                break
            line = bytes(self._partial).removesuffix(b"\r")
            event = self._record(line, self._cut)
            if event is not None:
                out.append(event)
            self._partial.clear()
            self._cut = False
            start = end + 1
        return out

    def _record(self, line: bytes, truncated: bool) -> ControlEvent | None:
        if self._guard is None:
            line = line.removeprefix(_CC)
        guard = _GUARD.fullmatch(line) if not truncated else None
        identity = (int(guard[2]), int(guard[3]), int(guard[4])) if guard else None
        if self._guard is not None:
            if guard and guard[1] != b"begin" and identity == self._guard:
                stamp, number, flags = self._guard
                event = ControlEvent(
                    "error" if guard[1] == b"error" else "reply",
                    data=bytes(self._block),
                    timestamp=stamp,
                    command_number=number,
                    flags=flags,
                    truncated=self._block_cut,
                )
                self._guard = None
                self._block.clear()
                self._block_cut = False
                return event
            if (
                len(self._block) + len(line) + 1 <= self._block_limit
                and not self._block_cut
            ):
                self._block.extend(line)
                self._block.append(10)
            else:
                self._block_cut = True
            self._block_cut |= truncated
            return None
        if guard and guard[1] == b"begin":
            self._guard = identity
            return None
        if not line.startswith(b"%"):
            return None
        word, _, rest = line.partition(b" ")
        kind = word[1:].decode("ascii", "replace")
        name, _, payload = rest.partition(b" ")
        pane = (
            name.decode("ascii", "replace") if re.fullmatch(rb"%[0-9]+", name) else None
        )
        age = None
        if kind in ("extended-output", "output"):
            if kind == "extended-output":
                tokens, _, payload = payload.partition(b" : ")
                number = tokens.partition(b" ")[0]
                if number.isdigit() and len(number) <= 20:
                    age = int(number)
            if truncated:
                payload = re.sub(rb"\\[0-7]{0,2}$", b"", payload)
            return ControlEvent(
                kind,
                pane,
                unescape_tmux_control_output(payload),
                truncated=truncated,
                age_ms=age,
            )
        if kind == "subscription-changed":
            head = rest.partition(b" : ")[0].split()
            if len(head) >= 5 and re.fullmatch(rb"%[0-9]+", head[4]):
                pane = head[4].decode("ascii")
        return ControlEvent(kind, pane, rest, truncated=truncated)
