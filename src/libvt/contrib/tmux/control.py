r"""``tmux -C`` / ``-CC`` byte-oriented control-mode parser and pane sync."""

from __future__ import annotations

import collections.abc
import dataclasses
import enum
import json
import os
import re
import typing as t
from dataclasses import dataclass

from libvt.exc import ProtocolError
from libvt.parser import _byte_view

if t.TYPE_CHECKING:
    from libvt.config import Limits, Policy, Profile
    from libvt.contrib.tmux.capture import TmuxCaptureCommand, TmuxCaptureResult
    from libvt.terminal import Terminal

_OCTAL_ESCAPE_RE = re.compile(rb"\\([0-3][0-7]{2})")
_PROCESS_IDENTITY_RE = re.compile(r"[0-9]+,[01]\Z")
_PARTIAL_OCTAL_TAIL_RE = re.compile(rb"\\(?:[0-3][0-7]?)?\Z")
_GUARD_LINE_RE = re.compile(rb"^%(begin|end|error) (-?[0-9]+) ([0-9]+) ([0-9]+)\Z")
_DCS_CC_PREFIX = b"\x1bP1000p"
_SAFE_TMUX_ARG_RE = re.compile(r"\A[A-Za-z0-9_./-]+\Z")
_V1_PANE_CELL_RE = re.compile(
    r"(?:^|[,\[{])([0-9]+)x([0-9]+),-?[0-9]+,-?[0-9]+,([0-9]+)(?=[,\]}]|\Z)",
    re.ASCII,
)
_MAX_LAYOUT_DIM = 10_000
_SESSION_PANES = (
    "list-panes -s -F '#{pane_id} #{window_id} #{pane_height} #{pane_width}'"
)

type _BatchStage = t.Literal["locate", "pause", "capture", "scope"]


def _search_v2_layout_node(node: object, pane_id: str) -> tuple[int, int] | None:
    if isinstance(node, dict):
        if node.get("t") == "p" and node.get("I") == pane_id:
            w = node.get("w")
            h = node.get("h")
            if (
                not isinstance(w, bool)
                and not isinstance(h, bool)
                and isinstance(w, int)
                and isinstance(h, int)
                and 1 <= w <= _MAX_LAYOUT_DIM
                and 1 <= h <= _MAX_LAYOUT_DIM
            ):
                return (h, w)
            return None
        children = node.get("c")
        if isinstance(children, list):
            for child in children:
                found = _search_v2_layout_node(child, pane_id)
                if found is not None:
                    return found
        for sub_key in ("L", "F"):
            sub = node.get(sub_key)
            if sub is not None:
                found = _search_v2_layout_node(sub, pane_id)
                if found is not None:
                    return found
    elif isinstance(node, list):
        for item in node:
            found = _search_v2_layout_node(item, pane_id)
            if found is not None:
                return found
    return None


def _parse_layout_pane_size(layout: str, pane_id: str) -> tuple[int, int] | None:
    """Extract ``(rows, cols)`` for *pane_id* from a V1 or V2 ``tmux`` layout."""
    if not layout or not pane_id.startswith("%"):
        return None
    stripped = layout.strip()
    if stripped.startswith("{"):
        try:
            doc = json.loads(stripped)
        except ValueError:
            return None
        return _search_v2_layout_node(doc, pane_id)
    target_num = pane_id[1:]
    for match in _V1_PANE_CELL_RE.finditer(stripped):
        if match.group(3) == target_num:
            cols = int(match.group(1))
            rows = int(match.group(2))
            if 1 <= rows <= _MAX_LAYOUT_DIM and 1 <= cols <= _MAX_LAYOUT_DIM:
                return (rows, cols)
            return None
    return None


def _adopt_terminal_state(dst: Terminal, src: Terminal) -> None:
    """Replace *dst* screen/mode/parser state from *src* in place and advance epoch."""
    dst._screens = src._screens
    dst._screens._on_mutate = dst._on_screen_mutate
    dst._screens.primary._on_mutate = dst._on_screen_mutate
    dst._screens.alternate._on_mutate = dst._on_screen_mutate
    dst._modes._enabled = set(src._modes._enabled)
    dst._parser = src._parser
    dst._docs_utf8_active = src._docs_utf8_active
    dst._saved_docs_charset = src._saved_docs_charset
    dst._passthrough_parser = src._passthrough_parser
    dst._style = src._style
    dst._protected = src._protected
    dst._hyperlink = src._hyperlink
    dst._sync_pen_cache()
    dst._g_sets = list(src._g_sets)
    dst._gl = src._gl
    dst._single_shift = src._single_shift
    dst._saved_primary = src._saved_primary
    dst._saved_alt = src._saved_alt
    dst._saved_decsc = src._saved_decsc
    dst._saved_private_modes = dict(src._saved_private_modes)
    dst._has_alt_saved = src._has_alt_saved
    dst._last_printed = src._last_printed
    dst._last_printed_pos = src._last_printed_pos
    dst._cluster_state = src._cluster_state
    dst._cluster_len = src._cluster_len
    dst._pending_prepend = src._pending_prepend
    dst._title = src._title
    dst._icon_title = src._icon_title
    dst._window_name = src._window_name
    dst._cwd = src._cwd
    dst._cwd_uri = src._cwd_uri
    dst._prompt_zones.clear()
    dst._prompt_zones.extend(src._prompt_zones)
    dst._last_prompt_osc_code = src._last_prompt_osc_code
    dst._last_prompt_zone = src._last_prompt_zone
    dst._sync_hold_pending = src._sync_hold_pending
    dst._held_snapshot = None
    dst._held_sync_token = None
    if src.synchronized:
        dst._sync_generation += 1
    dst._cached_appearance = None
    dst._appearance_revision += 1
    dst._aux_revision += 1
    dst._cached_snapshot = None
    dst._epoch += 1
    dst._generation += 1
    dst._committed_generation += 1


def _tmux_quote(arg: str) -> str:
    """Single-quote *arg* for ``tmux`` ``cmd-parse.y`` (including ``%`` and ``:``)."""
    if _SAFE_TMUX_ARG_RE.match(arg):
        return arg
    return "'" + arg.replace("'", r"'\''") + "'"


def unescape_tmux_control_output(data: collections.abc.Buffer | str) -> bytes:
    r"""Decode ``tmux -CC`` ``%output`` octal escapes into raw PTY bytes.

    ``tmux`` control mode escapes bytes ``< 0x20`` and backslash (``0x5c`` ->
    ``\134``) as three-digit octal sequences ``\ooo`` while passing printable
    ASCII and UTF-8 bytes verbatim (including split multi-byte UTF-8 sequences).

    Parameters
    ----------
    data : collections.abc.Buffer | str
        Escaped payload following ``%output %<pane_id>``.

    Returns
    -------
    bytes
        Unescaped raw VT byte stream ready for
        :meth:`~libvt.terminal.Terminal.feed`.

    References
    ----------
    - `tmux/tmux control.c — %output / %extended-output octal encoding (3.8)
      <https://github.com/tmux/tmux/blob/3.8/control.c#L818-L841>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.control import unescape_tmux_control_output
    >>> unescape_tmux_control_output(r"\033[32mok\033[0m\015\012")
    b'\x1b[32mok\x1b[0m\r\n'
    """
    if isinstance(data, str):
        raw = data.encode("utf-8", errors="surrogateescape")
    else:
        with _byte_view(data) as mv:
            raw = mv.tobytes()
    if b"\\" not in raw:
        return raw
    return _OCTAL_ESCAPE_RE.sub(lambda m: bytes((int(m.group(1), 8),)), raw)


@dataclass(frozen=True, slots=True, kw_only=True)
class TmuxCommandBlock:
    r"""Completed ``%begin`` .. ``%end`` / ``%error`` control-mode reply block.

    Attributes
    ----------
    timestamp : int
        Epoch timestamp field from ``%begin <ts> <num> <flags>``.
    command_number : int
        Monotonic ``tmux`` command queue item number.
    flags : int
        Guard flags (``1`` for commands issued by this control client).
    lines : tuple[bytes, ...]
        Raw output lines emitted inside the guard block (excluding ``\n``).
    is_error : bool
        ``True`` when closed by ``%error`` rather than ``%end``.
    truncated : bool
        ``True`` when ``max_line_bytes`` or ``max_block_bytes`` truncated output.

    References
    ----------
    - `tmux/tmux control.c — control_write_guard (3.8)
      <https://github.com/tmux/tmux/blob/3.8/control.c#L530-L548>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.control import TmuxCommandBlock
    >>> TmuxCommandBlock(timestamp=1, command_number=2, flags=1, lines=(b"ok",)).lines
    (b'ok',)
    """

    timestamp: int
    command_number: int
    flags: int
    lines: tuple[bytes, ...]
    is_error: bool = False
    truncated: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class TmuxOutput:
    r"""Unescaped ``%output %<pane_id> <data>`` byte notification.

    Attributes
    ----------
    pane_id : str
        Pane identifier including leading ``%`` (e.g. ``"%0"``).
    data : bytes
        Octal-unescaped raw pane output bytes (preserving split UTF-8).

    References
    ----------
    - `tmux/tmux control.c — control_append_data (3.8)
      <https://github.com/tmux/tmux/blob/3.8/control.c#L823-L841>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.control import TmuxOutput
    >>> TmuxOutput(pane_id="%0", data=b"hi").pane_id
    '%0'
    """

    pane_id: str
    data: bytes


@dataclass(frozen=True, slots=True, kw_only=True)
class TmuxExtendedOutput:
    r"""Unescaped ``%extended-output %<pane_id> <age> : <data>`` notification.

    Attributes
    ----------
    pane_id : str
        Pane identifier including leading ``%`` (e.g. ``"%0"``).
    age_ms : int
        Milliseconds buffered in ``tmux`` prior to delivery.
    data : bytes
        Octal-unescaped raw pane output bytes following ``" : "``.

    References
    ----------
    - `tmux/tmux control.c — CLIENT_CONTROL_PAUSEAFTER (3.8)
      <https://github.com/tmux/tmux/blob/3.8/control.c#L819-L823>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.control import TmuxExtendedOutput
    >>> TmuxExtendedOutput(pane_id="%1", age_ms=25, data=b"x").age_ms
    25
    """

    pane_id: str
    age_ms: int
    data: bytes


@dataclass(frozen=True, slots=True, kw_only=True)
class TmuxPause:
    """``%pause %<pane_id>`` flow-control notification.

    Attributes
    ----------
    pane_id : str
        Paused pane identifier (e.g. ``"%0"``).

    References
    ----------
    - `tmux/tmux control.c — control_pause_pane (3.8)
      <https://github.com/tmux/tmux/blob/3.8/control.c#L601-L611>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.control import TmuxPause
    >>> TmuxPause(pane_id="%0").pane_id
    '%0'
    """

    pane_id: str


@dataclass(frozen=True, slots=True, kw_only=True)
class TmuxContinue:
    """``%continue %<pane_id>`` flow-control notification.

    Attributes
    ----------
    pane_id : str
        Resumed pane identifier (e.g. ``"%0"``).

    References
    ----------
    - `tmux/tmux control.c — control_continue_pane (3.8)
      <https://github.com/tmux/tmux/blob/3.8/control.c#L380-L393>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.control import TmuxContinue
    >>> TmuxContinue(pane_id="%0").pane_id
    '%0'
    """

    pane_id: str


@dataclass(frozen=True, slots=True, kw_only=True)
class TmuxLayoutChange:
    """``%layout-change @<win> <layout> <visible_layout> <flags>`` notification.

    Attributes
    ----------
    window_id : str
        Window identifier (e.g. ``"@1"``).
    layout : str
        Full window layout descriptor.
    visible_layout : str
        Visible window layout descriptor.
    raw_flags : str
        Raw window flag string (``""`` on older ``tmux`` formats).

    References
    ----------
    - `tmux/tmux control-notify.c — control_notify_window_layout_changed (3.8)
      <https://github.com/tmux/tmux/blob/3.8/control-notify.c#L62-L79>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.control import TmuxLayoutChange
    >>> TmuxLayoutChange(window_id="@0", layout="a", visible_layout="a").window_id
    '@0'
    """

    window_id: str
    layout: str
    visible_layout: str
    raw_flags: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class TmuxSubscriptionChanged:
    """``%subscription-changed <name> $<sess> <win> <idx> <pane> : <value>``.

    Attributes
    ----------
    name : str
        Subscription identifier registered via ``refresh-client -B``.
    session_id : str
        Session identifier (e.g. ``"$0"``).
    window_id : str
        Window identifier (e.g. ``"@1"`` or ``"-"``).
    window_index : str
        Window index string (or ``"-"``).
    pane_id : str
        Pane identifier (e.g. ``"%0"`` or ``"-"``).
    value : str
        Evaluated format string after ``" : "``.

    References
    ----------
    - `tmux/tmux control.c — control_Initialized / subscriptions (3.8)
      <https://github.com/tmux/tmux/blob/3.8/control.c#L261-L320>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.control import TmuxSubscriptionChanged
    >>> TmuxSubscriptionChanged(
    ...     name="s", session_id="$0", window_id="-", window_index="-",
    ...     pane_id="-", value="1",
    ... ).value
    '1'
    """

    name: str
    session_id: str
    window_id: str
    window_index: str
    pane_id: str
    value: str


@dataclass(frozen=True, slots=True, kw_only=True)
class TmuxExit:
    """``%exit [reason]`` control client termination notification.

    Attributes
    ----------
    reason : str
        Optional server exit or detach reason (``""`` when clean).

    References
    ----------
    - `tmux/tmux client.c — %exit notification (3.8)
      <https://github.com/tmux/tmux/blob/3.8/client.c#L418-L428>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.control import TmuxExit
    >>> TmuxExit(reason="detached").reason
    'detached'
    """

    reason: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class TmuxNotification:
    """Fallback ``%<name> ...`` control-mode notification record.

    Attributes
    ----------
    name : str
        Notification tag without leading ``%`` (e.g. ``"sessions-changed"``).
    args : bytes
        Raw trailing bytes on the notification line.

    References
    ----------
    - `tmux/tmux control-notify.c (3.8)
      <https://github.com/tmux/tmux/blob/3.8/control-notify.c#L1-L220>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.control import TmuxNotification
    >>> TmuxNotification(name="sessions-changed", args=b"").name
    'sessions-changed'
    """

    name: str
    args: bytes = b""


#: Union of typed events emitted by :meth:`TmuxControlParser.feed`.
type TmuxControlEvent = (
    TmuxCommandBlock
    | TmuxOutput
    | TmuxExtendedOutput
    | TmuxPause
    | TmuxContinue
    | TmuxLayoutChange
    | TmuxSubscriptionChanged
    | TmuxExit
    | TmuxNotification
)


class TmuxControlParser:
    r"""Streaming sans-I/O byte parser for ``tmux -C`` / ``-CC`` stdout.

    Operates strictly on raw ``bytes`` so multi-byte UTF-8 sequences split
    across consecutive ``%output`` or ``%extended-output`` lines reassemble
    cleanly inside :class:`~libvt.terminal.Terminal` without ``U+FFFD`` loss,
    and strips optional ``tmux -CC`` ``DCS 1000p`` (``ESC P 1000p`` .. ``ST``)
    framing automatically.

    Parameters
    ----------
    max_line_bytes : int, default 4_194_304
        Maximum bytes buffered for a single unterminated wire line.
    max_block_bytes : int, default 33_554_432
        Maximum cumulative bytes retained inside an open ``%begin`` block.

    Raises
    ------
    ValueError
        If *max_line_bytes* or *max_block_bytes* is less than ``64``.

    References
    ----------
    - `tmux/tmux control.c (3.8)
      <https://github.com/tmux/tmux/blob/3.8/control.c#L530-L858>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.control import TmuxControlParser
    >>> p = TmuxControlParser()
    >>> p.feed(b"%output %0 hi\\012\n")
    [TmuxOutput(pane_id='%0', data=b'hi\n')]
    """

    __slots__ = (
        "_block_bytes",
        "_block_truncated",
        "_line_buf",
        "_line_overflow",
        "_max_block_bytes",
        "_max_line_bytes",
        "_open_block",
    )

    def __init__(
        self,
        *,
        max_line_bytes: int = 4_194_304,
        max_block_bytes: int = 33_554_432,
    ) -> None:
        if max_line_bytes < 64 or max_block_bytes < 64:
            msg = "max_line_bytes and max_block_bytes must be >= 64"
            raise ValueError(msg)
        self._max_line_bytes = max_line_bytes
        self._max_block_bytes = max_block_bytes
        self._line_buf = bytearray()
        self._line_overflow = False
        self._open_block: tuple[int, int, int, list[bytes]] | None = None
        self._block_bytes = 0
        self._block_truncated = False

    @property
    def at_line_boundary(self) -> bool:
        """Return ``True`` when no partial wire line or open block is buffered.

        Examples
        --------
        >>> from libvt.contrib.tmux.control import TmuxControlParser
        >>> TmuxControlParser().at_line_boundary
        True
        """
        return not self._line_buf and self._open_block is None

    def feed(self, data: collections.abc.Buffer) -> list[TmuxControlEvent]:
        r"""Feed raw ``tmux -C`` / ``-CC`` wire bytes and return parsed events.

        Parameters
        ----------
        data : collections.abc.Buffer
            Arbitrary byte chunk read from ``tmux`` stdout.

        Returns
        -------
        list[TmuxControlEvent]
            Completed command blocks and notifications parsed from *data*.

        Examples
        --------
        >>> from libvt.contrib.tmux.control import TmuxControlParser
        >>> p = TmuxControlParser()
        >>> p.feed(b"%exit\n")
        [TmuxExit(reason='')]
        """
        buf: bytes | bytearray
        if isinstance(data, (bytes, bytearray)):
            buf = data
        else:
            with _byte_view(data) as mv:
                buf = mv.tobytes()
        events: list[TmuxControlEvent] = []
        pos = 0
        n = len(buf)
        while pos < n:
            nl = buf.find(b"\n", pos)
            if nl == -1:
                rem_len = n - pos
                if not self._line_overflow:
                    if len(self._line_buf) + rem_len <= self._max_line_bytes:
                        self._line_buf.extend(buf[pos:])
                    else:
                        take = max(0, self._max_line_bytes - len(self._line_buf))
                        if take > 0:
                            self._line_buf.extend(buf[pos : pos + take])
                        self._line_overflow = True
                if (
                    self._open_block is None
                    and not self._line_overflow
                    and self._line_buf == b"\x1b\\"
                ):
                    self._line_buf.clear()
                break

            if self._line_buf or self._line_overflow:
                was_truncated = self._line_overflow
                if not self._line_overflow:
                    seg_len = nl - pos
                    if len(self._line_buf) + seg_len <= self._max_line_bytes:
                        self._line_buf.extend(buf[pos:nl])
                    else:
                        take = max(0, self._max_line_bytes - len(self._line_buf))
                        if take > 0:
                            self._line_buf.extend(buf[pos : pos + take])
                        was_truncated = True
                raw_line = bytes(self._line_buf)
                self._line_buf.clear()
                self._line_overflow = False
            else:
                seg_len = nl - pos
                if seg_len <= self._max_line_bytes:
                    raw_line = bytes(buf[pos:nl])
                    was_truncated = False
                else:
                    raw_line = bytes(buf[pos : pos + self._max_line_bytes])
                    was_truncated = True
            pos = nl + 1

            if not was_truncated and raw_line.endswith(b"\r"):
                raw_line = raw_line[:-1]
            ev = self._process_line(raw_line, was_truncated=was_truncated)
            if ev is not None:
                events.append(ev)
        return events

    @staticmethod
    def _unescape_payload(payload: bytes, *, was_truncated: bool) -> bytes:
        if was_truncated:
            payload = _PARTIAL_OCTAL_TAIL_RE.sub(b"", payload)
        return unescape_tmux_control_output(payload)

    def _process_line(
        self,
        line: bytes,
        *,
        was_truncated: bool,
    ) -> TmuxControlEvent | None:
        if self._open_block is None:
            line = line.removeprefix(_DCS_CC_PREFIX)
            if line == b"\x1b\\" or not line:
                return None
            if not was_truncated:
                m = _GUARD_LINE_RE.match(line)
                if m is not None and m.group(1) == b"begin":
                    ts = int(m.group(2))
                    num = int(m.group(3))
                    fl = int(m.group(4))
                    self._open_block = (ts, num, fl, [])
                    self._block_bytes = 0
                    self._block_truncated = False
                    return None
        else:
            open_ts, open_num, open_fl, body_lines = self._open_block
            if not was_truncated:
                m = _GUARD_LINE_RE.match(line)
                if m is not None and m.group(1) in (b"end", b"error"):
                    ts = int(m.group(2))
                    num = int(m.group(3))
                    fl = int(m.group(4))
                    if (ts, num, fl) == (open_ts, open_num, open_fl):
                        trunc = self._block_truncated
                        self._open_block = None
                        self._block_bytes = 0
                        self._block_truncated = False
                        return TmuxCommandBlock(
                            timestamp=open_ts,
                            command_number=open_num,
                            flags=open_fl,
                            lines=tuple(body_lines),
                            is_error=(m.group(1) == b"error"),
                            truncated=trunc,
                        )
            if was_truncated:
                self._block_truncated = True
            if self._block_bytes + len(line) <= self._max_block_bytes:
                body_lines.append(line)
                self._block_bytes += len(line)
            else:
                self._block_truncated = True
            return None

        if not line.startswith(b"%"):
            return None

        if line.startswith(b"%output "):
            rest = line[8:]
            sp = rest.find(b" ")
            if sp == -1:
                return TmuxOutput(
                    pane_id=rest.decode("ascii", errors="replace"),
                    data=b"",
                )
            pane_id = rest[:sp].decode("ascii", errors="replace")
            return TmuxOutput(
                pane_id=pane_id,
                data=self._unescape_payload(
                    rest[sp + 1 :],
                    was_truncated=was_truncated,
                ),
            )

        if line.startswith(b"%extended-output "):
            rest = line[17:]
            sep = rest.find(b" : ")
            if sep != -1:
                hdr = rest[:sep].split(b" ")
                if len(hdr) >= 2:
                    pane_id = hdr[0].decode("ascii", errors="replace")
                    try:
                        age = int(hdr[1])
                    except ValueError:
                        age = 0
                    return TmuxExtendedOutput(
                        pane_id=pane_id,
                        age_ms=age,
                        data=self._unescape_payload(
                            rest[sep + 3 :],
                            was_truncated=was_truncated,
                        ),
                    )

        if line.startswith(b"%pause "):
            return TmuxPause(pane_id=line[7:].strip().decode("ascii", errors="replace"))

        if line.startswith(b"%continue "):
            return TmuxContinue(
                pane_id=line[10:].strip().decode("ascii", errors="replace"),
            )

        if line.startswith(b"%layout-change "):
            parts = line[15:].decode("utf-8", errors="replace").split(" ", 3)
            if len(parts) >= 3:
                return TmuxLayoutChange(
                    window_id=parts[0],
                    layout=parts[1],
                    visible_layout=parts[2],
                    raw_flags=parts[3] if len(parts) == 4 else "",
                )

        if line.startswith(b"%subscription-changed "):
            rest = line[22:]
            sep = rest.find(b" : ")
            if sep != -1:
                hdr_s = rest[:sep].decode("utf-8", errors="replace").split(" ")
                if len(hdr_s) >= 5:
                    return TmuxSubscriptionChanged(
                        name=hdr_s[0],
                        session_id=hdr_s[1],
                        window_id=hdr_s[2],
                        window_index=hdr_s[3],
                        pane_id=hdr_s[4],
                        value=rest[sep + 3 :].decode("utf-8", errors="replace"),
                    )

        if line == b"%exit" or line.startswith(b"%exit "):
            reason = (
                line[6:].rstrip(b"\x1b\\").decode("utf-8", errors="replace")
                if len(line) > 5
                else ""
            )
            return TmuxExit(reason=reason)

        sp = line.find(b" ")
        if sp == -1:
            return TmuxNotification(name=line[1:].decode("ascii", errors="replace"))
        return TmuxNotification(
            name=line[1:sp].decode("ascii", errors="replace"),
            args=line[sp + 1 :],
        )


class TmuxAttachPhase(enum.StrEnum):
    """Lifecycle phase of sans-I/O two-phase :class:`TmuxPaneSync`.

    References
    ----------
    - `tmux/tmux cmd-refresh-client.c — -A pause / continue (3.8)
      <https://github.com/tmux/tmux/blob/3.8/cmd-refresh-client.c#L103-L138>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.control import TmuxAttachPhase
    >>> TmuxAttachPhase.LIVE.value
    'live'
    """

    UNATTACHED = "unattached"
    PAUSING = "pausing"
    CAPTURING = "capturing"
    LIVE = "live"
    PAUSED = "paused"
    CHECKING_SCOPE = "checking-scope"
    OUT_OF_SCOPE = "out-of-scope"
    FAILED = "failed"


class TmuxPaneSync:
    r"""Sans-I/O two-phase ``tmux -C`` / ``-CC`` pane-attachment coordinator.

    Checks membership in the control client's session, then implements a
    pause barrier and a single atomic
    ``capture-pane`` + ``capture-pane -P -p -C`` + ``refresh-client -A
    '%N:continue'`` command batch so ``tmux`` executes capture and resume in one
    ``cmdq_next`` turn without dropping live PTY bytes.

    On a shared control client, feed each event to every pane sync. Send each
    returned string in one write followed by a newline. The two lines identify
    the reply owner and submit its command batch.

    A topology change can put a live pane into
    :attr:`TmuxAttachPhase.CHECKING_SCOPE` while the session query runs.
    If the pane leaves the client's session, :attr:`phase` becomes
    :attr:`TmuxAttachPhase.OUT_OF_SCOPE` and ``terminal`` retains its last view.
    Call :meth:`resync` from a control client whose session contains the pane.

    Parameters
    ----------
    pane_id : str
        Target ``tmux`` pane identifier (e.g. ``"%0"``).
    tmux_version : tuple[int, int] | str, default "3.8a"
        Target ``tmux`` version string or ``(major, minor)`` tuple.
    scrollback : int, default 2_000
        Scrollback capacity for the reconstructed :class:`~libvt.terminal.Terminal`.
    history_lines : int | None, default None
        Maximum scrollback lines requested on each capture/resync (``None`` for
        full history, ``0`` for viewport-only, or ``N`` for ``-S -N``).
    profile : Profile | None, default None
        Optional inner-pane profile (defaults to ``tmux_profile(tmux_version)``).
    policy : Policy | None, default None
        Optional security/reply policy (defaults to ``TMUX_OBSERVER_POLICY``).
    limits : Limits | None, default None
        Optional terminal resource limits.

    Attributes
    ----------
    pane_id : str
        Target pane identifier (``"%<digits>"``).
    tmux_version : tuple[int, int] | str
        Configured ``tmux`` version.
    scrollback : int
        Configured scrollback capacity in lines.
    history_lines : int | None
        Configured scrollback line bound for capture commands.
    capture_result : TmuxCaptureResult | None
        Completed baseline capture result once :attr:`phase` reaches ``LIVE``.
    terminal : Terminal | None
        Live synchronized :class:`~libvt.terminal.Terminal` once ``LIVE``.

    Raises
    ------
    ValueError
        If *pane_id* is not ``"%<ascii_digits>"`` or *tmux_version* is invalid.

    References
    ----------
    - `tmux/tmux cmd-refresh-client.c — -A pause / continue (3.8)
      <https://github.com/tmux/tmux/blob/3.8/cmd-refresh-client.c#L103-L138>`__
    - `tmux/tmux cmd-capture-pane.c — -P pending escape bytes (3.8)
      <https://github.com/tmux/tmux/blob/3.8/cmd-capture-pane.c#L186-L207>`__

    Examples
    --------
    >>> from libvt.contrib.tmux.control import TmuxAttachPhase, TmuxPaneSync
    >>> sync = TmuxPaneSync("%0")
    >>> "list-panes -s" in sync.begin_attach()
    True
    >>> sync.phase == TmuxAttachPhase.PAUSING
    True
    """

    __slots__ = (
        "_batch_marker",
        "_batch_stage",
        "_capture_cmd",
        "_capture_process_changed",
        "_collected_blocks",
        "_expected_blocks",
        "_limits",
        "_phase",
        "_policy",
        "_process_identity",
        "_process_subscription",
        "_profile",
        "_window_id",
        "capture_result",
        "history_lines",
        "pane_id",
        "scrollback",
        "terminal",
        "tmux_version",
    )

    def __init__(
        self,
        pane_id: str,
        *,
        tmux_version: tuple[int, int] | str = "3.8a",
        scrollback: int = 2_000,
        history_lines: int | None = None,
        profile: Profile | None = None,
        policy: Policy | None = None,
        limits: Limits | None = None,
    ) -> None:
        if (
            not pane_id.startswith("%")
            or not pane_id[1:].isascii()
            or not pane_id[1:].isdigit()
        ):
            msg = f"pane_id must be '%<ascii_digits>', got {pane_id!r}"
            raise ValueError(msg)
        if history_lines is not None:
            if isinstance(history_lines, bool) or not isinstance(history_lines, int):
                msg = (
                    "history_lines must be int or None, got "
                    f"{type(history_lines).__name__}"
                )
                raise TypeError(msg)
            if history_lines < 0:
                msg = f"history_lines must be >= 0, got {history_lines}"
                raise ValueError(msg)
        from libvt.contrib.tmux.profile import parse_tmux_version

        parse_tmux_version(tmux_version)
        self.pane_id = pane_id
        self.tmux_version = tmux_version
        self.scrollback = scrollback
        self.history_lines = history_lines
        self._profile = profile
        self._policy = policy
        self._limits = limits
        self._phase = TmuxAttachPhase.UNATTACHED
        self._batch_marker: bytes | None = None
        self._batch_stage: _BatchStage | None = None
        self._window_id: str | None = None
        self._expected_blocks = 0
        self._collected_blocks: list[TmuxCommandBlock] = []
        self._capture_cmd: TmuxCaptureCommand | None = None
        self._capture_process_changed = False
        self._process_identity: str | None = None
        self._process_subscription: str | None = None
        self.capture_result: TmuxCaptureResult | None = None
        self.terminal: Terminal | None = None

    @property
    def phase(self) -> TmuxAttachPhase:
        """Return current :class:`TmuxAttachPhase` including scope checks.

        Examples
        --------
        >>> from libvt.contrib.tmux.control import TmuxPaneSync
        >>> TmuxPaneSync("%0").phase.value
        'unattached'
        """
        if self._batch_stage == "scope":
            return TmuxAttachPhase.CHECKING_SCOPE
        return self._phase

    def begin_attach(self) -> str:
        r"""Check session membership before pausing and capturing the pane.

        Returns
        -------
        str
            Reply marker and membership query. Append ``\n`` and write both lines
            together to the control client's stdin.

        Raises
        ------
        libvt.exc.ProtocolError
            If the selected server version predates the tmux 3.2 pause barrier.

        Examples
        --------
        >>> from libvt.contrib.tmux.control import TmuxPaneSync
        >>> "list-panes -s" in TmuxPaneSync("%2").begin_attach()
        True
        """
        from libvt.contrib.tmux.profile import parse_tmux_version

        if parse_tmux_version(self.tmux_version) < (3, 2):
            msg = (
                "Pause-based attach requires tmux 3.2 or newer. "
                "Use build_tmux_capture_command for a one-shot capture on a server "
                "with capture-pane -N, or capture-pane -p for plain text."
            )
            raise ProtocolError(msg)
        self._capture_cmd = None
        self._capture_process_changed = False
        self._phase = TmuxAttachPhase.PAUSING
        return self._start_batch("locate", _SESSION_PANES, self._pane_id_query())

    def resync(self) -> str:
        r"""Trigger an explicit two-phase resynchronization in place.

        Re-runs the atomic pause barrier + ``capture-pane`` + ``-P -p -C`` +
        ``continue`` sequence and updates any existing
        :attr:`~libvt.contrib.tmux.control.TmuxPaneSync.terminal` in place
        (incrementing its epoch so existing :class:`~libvt.terminal.SyncToken`
        consumers receive :attr:`~libvt.terminal.ResyncReason.EPOCH_CHANGED`).

        Returns
        -------
        str
            Reply marker and membership query, as in :meth:`begin_attach`.
        """
        return self.begin_attach()

    def watch_process(self) -> str:
        """Return a command to subscribe to the pane's process on this client.

        Write the command to the same control client as :meth:`begin_attach`
        and pass its events to :meth:`handle_event`. While live, the first
        notice or a change to the reported PID or dead state triggers a
        fresh capture. Some ``tmux`` versions omit notices for dead panes.
        Output may arrive before its process change is reported.

        Returns
        -------
        str
            A ``refresh-client -B`` command line for ``tmux`` stdin.

        Raises
        ------
        libvt.exc.ProtocolError
            If the configured ``tmux`` version is earlier than 3.2.
        """
        from libvt.contrib.tmux.profile import parse_tmux_version

        if parse_tmux_version(self.tmux_version) < (3, 2):
            msg = "pane process monitoring requires tmux 3.2 or later"
            raise ProtocolError(msg)
        if self._process_subscription is None:
            self._process_subscription = f"libvt-process-{os.urandom(16).hex()}"
        spec = (
            f"{self._process_subscription}:{self.pane_id}:#{{pane_pid}},#{{pane_dead}}"
        )
        return f"refresh-client -B {_tmux_quote(spec)}"

    def unwatch_process(self) -> str | None:
        """Stop handling process notices and return the removal command.

        Returns
        -------
        str | None
            A ``refresh-client -B`` command to send on the same client, or
            ``None`` if no subscription is configured.
        """
        name = self._process_subscription
        self._process_subscription = None
        self._process_identity = None
        return None if name is None else f"refresh-client -B {_tmux_quote(name)}"

    def _handle_process_notice(self, event: TmuxSubscriptionChanged) -> str | None:
        if (
            event.name != self._process_subscription
            or event.pane_id != self.pane_id
            or event.value == self._process_identity
            or not _PROCESS_IDENTITY_RE.fullmatch(event.value)
        ):
            return None

        self._process_identity = event.value
        if self._phase == TmuxAttachPhase.LIVE:
            return self.resync()
        if self._phase == TmuxAttachPhase.CAPTURING:
            self._capture_process_changed = True
        return None

    def _pane_id_query(self) -> str:
        return f"display-message -p -t '{self.pane_id}' '#{{pane_id}}'"

    def _start_batch(self, stage: _BatchStage, *commands: str) -> str:
        marker = f"__LIBVT_BATCH_{os.urandom(16).hex()}__"
        self._batch_marker = marker.encode("ascii")
        self._batch_stage = stage
        self._expected_blocks = len(commands)
        self._collected_blocks.clear()
        # tmux parses the entire command line before executing its first command.
        # A separate guard owns even a parse error for the next line.
        return f"display-message -p {marker}\n" + " ; ".join(commands)

    def _clear_batch(self) -> None:
        self._batch_marker = None
        self._batch_stage = None
        self._expected_blocks = 0
        self._collected_blocks.clear()
        self._capture_cmd = None

    def _batch_error(self, detail: str) -> ProtocolError:
        stage = "pause" if self._batch_stage == "locate" else self._batch_stage
        self._phase = TmuxAttachPhase.FAILED
        self._clear_batch()
        return ProtocolError(f"tmux {stage} failed for {self.pane_id}: {detail}")

    def _session_pane(self, block: TmuxCommandBlock) -> tuple[int, int] | None:
        pane_id = self.pane_id.encode("ascii")
        for line in block.lines:
            fields = line.split()
            if not fields or fields[0] != pane_id:
                continue
            if len(fields) == 4:
                _, window, rows, cols = fields
                if (
                    window.startswith(b"@")
                    and window[1:].isdigit()
                    and len(rows) <= 5
                    and len(cols) <= 5
                    and rows.isdigit()
                    and cols.isdigit()
                    and 1 <= (height := int(rows)) <= _MAX_LAYOUT_DIM
                    and 1 <= (width := int(cols)) <= _MAX_LAYOUT_DIM
                ):
                    self._window_id = window.decode("ascii")
                    return height, width
            detail = "invalid pane geometry in session reply"
            raise self._batch_error(detail)
        self._window_id = None
        self._phase = TmuxAttachPhase.OUT_OF_SCOPE
        self._clear_batch()
        return None

    def _check_scope(self) -> str | None:
        if self._batch_stage is None and self._phase in (
            TmuxAttachPhase.LIVE,
            TmuxAttachPhase.PAUSED,
        ):
            return self._start_batch("scope", _SESSION_PANES)
        return None

    def _resize_live(self, rows: int, cols: int) -> str | None:
        terminal = self.terminal
        if (
            self._phase == TmuxAttachPhase.LIVE
            and terminal is not None
            and (rows, cols) != (terminal.rows, terminal.cols)
        ):
            return self.resync()
        return None

    def _build_capture_batch(self) -> str:
        from libvt.contrib.tmux.capture import build_tmux_capture_command

        cap_cmd = build_tmux_capture_command(
            self.pane_id,
            tmux_version=self.tmux_version,
            history_lines=self.history_lines,
        )
        self._capture_cmd = cap_cmd
        subcmds: list[list[str]] = [[]]
        for tok in cap_cmd.argv:
            if tok == ";":
                subcmds.append([])
            else:
                subcmds[-1].append(tok)
        subcmds = [s for s in subcmds if s]
        subcmds.append(["capture-pane", "-P", "-p", "-C", "-t", self.pane_id])
        subcmds.append(["refresh-client", "-A", f"{self.pane_id}:continue"])
        self._phase = TmuxAttachPhase.CAPTURING
        return self._start_batch(
            "capture",
            *(" ".join(_tmux_quote(arg) for arg in sub) for sub in subcmds),
            _SESSION_PANES,
        )

    def _finish_capture(self) -> None:
        from libvt.config import DEFAULT_LIMITS
        from libvt.contrib.tmux.profile import TMUX_OBSERVER_POLICY

        cap_cmd = self._capture_cmd
        assert cap_cmd is not None
        cap_blocks = self._collected_blocks[:-3]
        pend_block = self._collected_blocks[-3]
        combined_lines = [
            line.decode("utf-8", errors="surrogateescape")
            for block in cap_blocks
            for line in block.lines
        ]
        policy = TMUX_OBSERVER_POLICY if self._policy is None else self._policy
        limits = DEFAULT_LIMITS if self._limits is None else self._limits
        try:
            result = cap_cmd.parse(
                combined_lines,
                scrollback=self.scrollback,
                profile=self._profile,
                policy=policy,
                limits=limits,
            )
        except ValueError as exc:
            raise self._batch_error(str(exc)) from exc
        if pend_block.lines:
            pending = unescape_tmux_control_output(b"".join(pend_block.lines))
            if pending:
                result.terminal.feed(pending)
        if self.terminal is not None:
            _adopt_terminal_state(self.terminal, result.terminal)
            result = dataclasses.replace(
                result,
                terminal=self.terminal,
                snapshot=self.terminal.snapshot(),
            )
        else:
            self.terminal = result.terminal
        self.capture_result = result
        self._clear_batch()
        self._phase = TmuxAttachPhase.LIVE

    def handle_event(self, event: TmuxControlEvent) -> str | None:
        """Advance attachment state on *event*; return next command or ``None``.

        A layout notification that changes this pane's dimensions requests a
        fresh native capture. The existing terminal holds its previous frame
        until the capture finishes.

        Parameters
        ----------
        event : TmuxControlEvent
            Parsed event from :meth:`TmuxControlParser.feed`.

        Returns
        -------
        str | None
            Next reply marker and command batch to send as one write, or
            ``None``.

        Raises
        ------
        libvt.exc.ProtocolError
            If this pane's batch fails or gives an incomplete reply, setting
            :attr:`phase` to ``TmuxAttachPhase.FAILED``.

        Examples
        --------
        >>> from libvt.contrib.tmux.control import TmuxCommandBlock, TmuxPaneSync
        >>> sync = TmuxPaneSync("%0")
        >>> commands = sync.begin_attach()
        >>> "list-panes -s" in commands and "#{pane_id}" in commands
        True
        """
        if isinstance(event, (TmuxOutput, TmuxExtendedOutput)):
            if (
                event.pane_id == self.pane_id
                and self._phase == TmuxAttachPhase.LIVE
                and self.terminal is not None
            ):
                self.terminal.feed(event.data)
            return None

        if isinstance(event, TmuxSubscriptionChanged):
            return self._handle_process_notice(event)

        if isinstance(event, TmuxPause):
            if event.pane_id == self.pane_id and self._phase == TmuxAttachPhase.LIVE:
                self._phase = TmuxAttachPhase.PAUSED
            return None

        if isinstance(event, TmuxContinue):
            if event.pane_id == self.pane_id and self._phase == TmuxAttachPhase.PAUSED:
                return self.resync()
            return None

        if isinstance(event, TmuxLayoutChange):
            if self._phase in (TmuxAttachPhase.LIVE, TmuxAttachPhase.PAUSED):
                size = _parse_layout_pane_size(event.visible_layout, self.pane_id)
                if size is None:
                    size = _parse_layout_pane_size(event.layout, self.pane_id)
                if size is not None:
                    self._window_id = event.window_id
                    return self._resize_live(*size)
                if self._window_id == event.window_id:
                    return self._check_scope()
            return None

        if isinstance(event, TmuxNotification):
            if event.name == "session-changed":
                return self._check_scope()
            if (
                event.name in ("window-close", "unlinked-window-close")
                and self._window_id is not None
                and event.args.split(maxsplit=1)[:1]
                == [self._window_id.encode("ascii")]
            ):
                return self._check_scope()
            return None

        if (
            not isinstance(event, TmuxCommandBlock)
            or event.flags != 1
            or not self._expected_blocks
        ):
            return None

        if self._batch_marker is not None:
            if (
                not event.is_error
                and not event.truncated
                and event.lines == (self._batch_marker,)
            ):
                self._batch_marker = None
            return None

        if event.is_error:
            detail = b"\n".join(event.lines).decode("utf-8", errors="replace")
            raise self._batch_error(detail)
        if event.truncated:
            detail = "truncated command reply"
            raise self._batch_error(detail)
        self._collected_blocks.append(event)
        if len(self._collected_blocks) < self._expected_blocks:
            return None

        if self._batch_stage in ("locate", "pause"):
            if event.lines != (self.pane_id.encode("ascii"),):
                detail = "target pane is unavailable"
                raise self._batch_error(detail)
            if self._batch_stage == "locate":
                if self._session_pane(self._collected_blocks[0]) is None:
                    return None
                return self._start_batch(
                    "pause",
                    f"refresh-client -A '{self.pane_id}:pause'",
                    self._pane_id_query(),
                )
            return self._build_capture_batch()
        if self._batch_stage == "capture":
            if self._session_pane(self._collected_blocks[-1]) is None:
                return None
            if self._capture_process_changed:
                return self.resync()
            self._finish_capture()
        else:
            size = self._session_pane(event)
            if size is not None:
                self._clear_batch()
                return self._resize_live(*size)
        return None


__all__ = [
    "TmuxAttachPhase",
    "TmuxCommandBlock",
    "TmuxContinue",
    "TmuxControlEvent",
    "TmuxControlParser",
    "TmuxExit",
    "TmuxExtendedOutput",
    "TmuxLayoutChange",
    "TmuxNotification",
    "TmuxOutput",
    "TmuxPaneSync",
    "TmuxPause",
    "TmuxSubscriptionChanged",
    "unescape_tmux_control_output",
]
