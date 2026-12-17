"""Reported Rex tasks, hierarchical application identities and progress."""

from __future__ import annotations

import base64
import enum
import re
import typing as t
from collections import abc
from dataclasses import dataclass


class StatusState(enum.StrEnum):
    """Lifecycle states carried by a Rex report."""

    IDLE = "idle"
    WORKING = "working"
    DONE = "done"
    BLOCKED = "blocked"
    ERROR = "error"
    CLEAR = "clear"


class BlockKind(enum.StrEnum):
    """The user action requested by a blocked task."""

    PERMISSION = "permission"
    QUESTION = "question"
    AUTH = "auth"


type _State = StatusState | t.Literal["idle", "working", "done", "blocked", "error"]
type _Kind = BlockKind | t.Literal["permission", "question", "auth"]
_ORDER = ("idle", "done", "working", "error", "blocked")
_ID = re.compile(r"[a-zA-Z0-9._-]+(?:/[a-zA-Z0-9._-]+){0,7}")


@dataclass(frozen=True, slots=True)
class ProgramStatus:
    """A single reported task, its optional progress and inherited application."""

    id: str
    state: _State
    progress: int | None = None
    title: str | None = None
    message: str | None = None
    app: str | None = None
    kind: _Kind | None = None
    effective_app: str | None = None

    def __post_init__(self) -> None:
        """Validate the public record and resolve its explicit application."""
        state = StatusState(self.state)
        if state is StatusState.CLEAR:
            msg = "clear removes a status record"
            raise ValueError(msg)
        if self.progress is not None and not 0 <= self.progress <= 100:
            msg = "progress must be between 0 and 100"
            raise ValueError(msg)
        object.__setattr__(self, "state", state)
        if self.kind is not None:
            object.__setattr__(
                self,
                "kind",
                BlockKind(self.kind) if state is StatusState.BLOCKED else None,
            )
        if self.app is not None:
            object.__setattr__(self, "effective_app", self.app)

    @property
    def value(self) -> str:
        """Read the state as its wire spelling."""
        return self.state

    @property
    def _priority(self) -> tuple[int, bool]:
        return _ORDER.index(self.state), self.id == ""


def _description(value: str | None, *, multiline: bool) -> str | None:
    if value is None:
        return None
    limit = 2048 if multiline else 192
    if len(value) > 4 * ((limit + 2) // 3):
        msg = "encoded status text is too long"
        raise ValueError(msg)
    data = base64.b64decode(value + "=" * (-len(value) % 4), validate=True)
    if len(data) > limit:
        msg = "decoded status text is too long"
        raise ValueError(msg)
    text = data.decode()
    for c in text:
        n = ord(c)
        if multiline and c in "\t\n":
            continue
        if (
            n < 32
            or 127 <= n <= 159
            or n == 0x061C
            or 0x202A <= n <= 0x202E
            or 0x2066 <= n <= 0x2069
        ):
            msg = "control character in status text"
            raise ValueError(msg)
    return text


def _report(
    data: bytes, known: abc.Mapping[str, ProgramStatus]
) -> tuple[str, ProgramStatus | None] | None:
    if not data.isascii() or not 0 < len(data) <= 4096:
        return None
    attrs: dict[str, str] = {}
    for part in filter(None, data.decode("ascii").split(":")):
        name, eq, value = part.partition("=")
        if not eq or not re.fullmatch(r"[a-z]{1,16}", name):
            return None
        attrs[name] = value
    key = attrs.get("id", "")
    if len(key) > 128 or (key and not _ID.fullmatch(key)):
        return None
    try:
        state = StatusState(
            attrs.get("state", "clear" if attrs.get("action") == "clear" else "")
        )
        if state is StatusState.CLEAR:
            return key, None
        kind = BlockKind(attrs["kind"]) if "kind" in attrs else None
        percent = attrs.get("progress")
        if percent is not None and (
            not percent.isdecimal() or len(percent.lstrip("0")) > 3
        ):
            return None
        progress = int(percent) if percent is not None else None
        app = attrs.get("app")
        if app is not None and not re.fullmatch(r"[A-Za-z0-9+_.-]{1,32}", app):
            return None
        ancestor = key
        inherited = None
        while ancestor and inherited is None:
            ancestor = ancestor.rpartition("/")[0]
            parent = known.get(ancestor)
            inherited = parent.effective_app if parent is not None else None
        record = ProgramStatus(
            key,
            state,
            progress,
            _description(attrs.get("title"), multiline=False),
            _description(attrs.get("msg", attrs.get("message")), multiline=True),
            app,
            kind,
            inherited,
        )
    except ValueError:
        return None
    return key, record


__all__ = ["BlockKind", "ProgramStatus", "StatusState"]
