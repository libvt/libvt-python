"""Host notifications and connection-scoped decisions."""

from __future__ import annotations

import enum
import typing as t
from collections import abc
from dataclasses import dataclass, field

from ._clipboard import MimeAnswer, MimeRead
from .config import ColorScheme
from .frame import (
    Position,
    PromptKind,
    PromptZone,
    Rect,
    Size,
)
from .graphics import Placement
from .host import ReportedDirectory
from .status import ProgramStatus

if t.TYPE_CHECKING:
    from .terminal import HoldToken


type Urgency = t.Literal["low", "normal", "high"]
type _NoticeLabel = t.Literal["OSC 9", "OSC 99", "OSC 777"]


class Event:
    """Base for terminal notifications and host decisions."""


@dataclass(frozen=True, slots=True)
class Bell(Event):
    """The guest requested an audible or visual bell."""


@dataclass(frozen=True, slots=True)
class TitleChanged(Event):
    """The guest reported a new icon or window title."""

    title: str
    target: str


@dataclass(frozen=True, slots=True)
class DirectoryChanged(Event):
    """The guest reported a directory spelling and authority."""

    directory: ReportedDirectory


@dataclass(frozen=True, slots=True)
class PromptMark(Event):
    """A shell integration boundary at a display position."""

    kind: str
    position: Position
    exit_code: int | None = None
    abs_row: int | None = field(default=None, kw_only=True, repr=False, compare=False)

    @property
    def zone(self) -> PromptZone:
        """Read this event's boundary at its original absolute row."""
        row = self.position.row if self.abs_row is None else self.abs_row
        return PromptZone(PromptKind(self.kind), row, self.position.col, self.exit_code)


@dataclass(frozen=True, slots=True)
class CommandReported(Event):
    """A shell integration sequence supplied explicit command text."""

    text: str
    nonce: str | None = None


@dataclass(frozen=True, slots=True)
class ShellPropertyChanged(Event):
    """A shell integration property reported by its peer."""

    name: str
    value: str


@dataclass(frozen=True, slots=True)
class StatusChanged(Event):
    """A program's Rex status record changed or was removed."""

    id: str
    status: ProgramStatus | None


class NotificationSource(enum.StrEnum):
    """Wire protocol that delivered a desktop notification."""

    OSC_9 = "osc_9"
    OSC_99 = "osc_99"
    OSC_777 = "osc_777"


class NotificationUrgency(enum.StrEnum):
    """Urgency requested by the guest for its desktop notification."""

    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"


_NOTICE_LABELS: dict[NotificationSource, _NoticeLabel] = {
    NotificationSource.OSC_9: "OSC 9",
    NotificationSource.OSC_99: "OSC 99",
    NotificationSource.OSC_777: "OSC 777",
}


@dataclass(frozen=True, slots=True, init=False)
class Notification(Event):
    """The guest supplied a notification title, body and optional urgency."""

    title: str
    body: str
    urgency: NotificationUrgency | None = None
    source: _NoticeLabel | None = field(default=None, kw_only=True)
    notification_id: str = field(default="", kw_only=True)

    def __init__(
        self,
        title: str = "",
        body: str = "",
        urgency: Urgency | NotificationUrgency | None = None,
        *,
        source: _NoticeLabel | NotificationSource | None = None,
        notification_id: str = "",
    ) -> None:
        if isinstance(source, NotificationSource):
            source = _NOTICE_LABELS[source]
            if urgency is None:
                urgency = NotificationUrgency.NORMAL
        object.__setattr__(self, "title", title)
        object.__setattr__(self, "body", body)
        object.__setattr__(
            self,
            "urgency",
            NotificationUrgency(urgency) if urgency is not None else None,
        )
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "notification_id", notification_id)

    @property
    def protocol(self) -> NotificationSource | None:
        """Return the stable protocol identifier associated with the source label."""
        if self.source is None:
            return None
        return NotificationSource[self.source.replace(" ", "_")]


@dataclass(frozen=True, slots=True)
class ClipboardWrite(Event):
    """The host authorized delivery of guest text to a clipboard selection."""

    selection: str
    text: str


class ClipboardRead(Event):
    """A single-use decision on one connection's clipboard selection."""

    def __init__(
        self, selection: str, answer: abc.Callable[[ClipboardRead, str | None], None]
    ) -> None:
        self._selection = selection
        self._answer = answer
        self._mime: MimeRead | None = None
        self._reply_mime: abc.Callable[[ClipboardRead, MimeAnswer], None] | None = None

    @property
    def protocol(self) -> t.Literal[52, 5522]:
        """The OSC selector that owns the response envelope."""
        return 5522 if self._mime is not None else 52

    @property
    def mime_types(self) -> tuple[str, ...]:
        """The requested formats, in guest order."""
        return self._mime.mime_types if self._mime is not None else ("text/plain",)

    @property
    def request_id(self) -> str | None:
        """The optional MIME request identifier echoed on each reply packet."""
        return self._mime.request_id if self._mime is not None else None

    @property
    def selection(self) -> str:
        """The selection requested by the guest on this connection."""
        return self._selection

    def reply(self, text: str | bytes, *, mime: str = "text/plain") -> None:
        """Approve one requested MIME type; OSC 52 accepts plain text only."""
        if self._reply_mime is not None:
            self._reply_mime(self, MimeAnswer(mime, text))
        elif isinstance(text, str) and mime == "text/plain":
            self._answer(self, text)
        else:
            msg = "OSC 52 accepts text/plain text"
            raise TypeError(msg)

    def decline(self) -> None:
        """Resolve the request without disclosing clipboard text."""
        self._answer(self, None)


@dataclass(frozen=True, slots=True)
class GraphicChanged(Event):
    """A graphics control changed a placement in display coordinates."""

    placement: Placement


class EraseCause(enum.StrEnum):
    """Guest operation that erased cells or exposed a scroll band."""

    ED = "ed"
    EL = "el"
    ECH = "ech"
    DECSED = "decsed"
    DECSEL = "decsel"
    SCROLL = "scroll"
    RESET = "reset"


@dataclass(frozen=True, slots=True)
class Erased(Event):
    """A screen erase affected the specified display rectangle."""

    rect: Rect
    cause: EraseCause | None = field(default=None, kw_only=True, compare=False)
    active_is_alt: bool | None = field(default=None, kw_only=True, compare=False)


@dataclass(frozen=True, slots=True)
class WindowResizeRequested(Event):
    """The guest requested a change to the host window dimensions."""

    size: Size


@dataclass(frozen=True, slots=True)
class Resized(Event):
    """The emulator accepted new viewport dimensions."""

    rows: int
    cols: int


@dataclass(frozen=True, slots=True)
class ColorSchemeQueried(Event):
    """A permitted private DSR query requested the host color scheme."""

    scheme: ColorScheme


@dataclass(frozen=True, slots=True)
class InBandResize(Event):
    """A resize occurred while the guest subscribed to in-band size reports."""

    rows: int
    cols: int


@dataclass(frozen=True, slots=True)
class HoldChanged(Event):
    """A synchronized update started or ended for the given token."""

    active: bool
    token: HoldToken
    reason: str


@dataclass(frozen=True, slots=True)
class Passthrough(Event):
    """One permitted envelope for the host to route to a chosen endpoint."""

    data: bytes


@dataclass(frozen=True, slots=True)
class Diagnostic(Event):
    """A recoverable protocol or resource issue at a wire offset."""

    kind: str
    offset: int
    detail: str


type KnownEvent = (
    Bell
    | TitleChanged
    | DirectoryChanged
    | PromptMark
    | CommandReported
    | ShellPropertyChanged
    | StatusChanged
    | Notification
    | ClipboardWrite
    | ClipboardRead
    | GraphicChanged
    | Erased
    | WindowResizeRequested
    | Resized
    | ColorSchemeQueried
    | InBandResize
    | HoldChanged
    | Passthrough
    | Diagnostic
)

__all__ = [
    "Bell",
    "ClipboardRead",
    "ClipboardWrite",
    "ColorSchemeQueried",
    "CommandReported",
    "Diagnostic",
    "DirectoryChanged",
    "EraseCause",
    "Erased",
    "Event",
    "GraphicChanged",
    "HoldChanged",
    "InBandResize",
    "KnownEvent",
    "Notification",
    "NotificationSource",
    "NotificationUrgency",
    "Passthrough",
    "PromptMark",
    "Resized",
    "ShellPropertyChanged",
    "StatusChanged",
    "TitleChanged",
    "Urgency",
    "WindowResizeRequested",
]
