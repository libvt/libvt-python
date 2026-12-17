"""Live tmux state and the owner of the native control connection."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import os
import re
import secrets
import shlex
import typing as t
from collections import abc

from .. import parser
from .._buffers import wire_bytes
from ..aio import AsyncObserver
from ..config import Config
from ..errors import ClosedSession, LimitExceeded, ProtocolError
from ..frame import Changes, Fidelity, Frame, Revision, Row
from ..grid import Grid
from ..modes import DecMode
from ..observation import Condition, View
from ..terminal import _ALTERNATE_MODES, _MOUSE_ENCODING, _MOUSE_TRACKING, Terminal
from ._tmux_profile import parse_version, profile
from .tmux import ControlEvent, ControlParser, unescape_tmux_control_output
from .tmux_capture import (
    _MODE_FLAGS,
    PaneCapture,
    _num,
    _numbers,
)
from .tmux_commands import (
    CaptureCommand,
    _CaptureRaceError,
    capture_pane,
)
from .tmux_window import parse_layout

_MODE_FIELD = {mode: name for name, mode in _MODE_FLAGS}
_MODE_FIELD.update(dict.fromkeys(_ALTERNATE_MODES, "alternate_on"))

_IMPORTED = Fidelity(
    False,
    False,
    False,
    frozenset(
        (
            "utf8_prefix",
            "soft_wraps",
            "keyboard",
            "history",
            "cursor_position",
            "cursor_shape",
            "cursor_blinking",
            "private_modes",
            *_MODE_FIELD.values(),
        )
    ),
)


_CONTROL = "tmux"
_PANE_STATE = "#{pane_pid} #{pane_height} #{pane_width}"
_SESSION_PANES = "list-panes -s -F '#{pane_id}'"


def _confirmed(fidelity: Fidelity, name: str) -> Fidelity:
    if name not in fidelity.unavailable:
        return fidelity
    return dataclasses.replace(fidelity, unavailable=fidelity.unavailable - {name})


class _PaneTerminal(Terminal):
    _primary_fidelity = _IMPORTED
    _alternate_fidelity = _IMPORTED

    @staticmethod
    def _restore_grid(grid: Grid, frame: Frame) -> None:
        grid.lines[:] = frame.grid
        grid.restore_history(frame.history)
        grid.scrolled_total = frame.scrolled_total
        grid.zones = frame.prompt_zones
        retained = (*frame.history, *frame.grid)
        grid.sequence = max(row.identity for row in retained)
        grid.glyph_sequence = max(abs(c._origin) for row in retained for c in row)
        if frame.cursor:
            grid.goto(*frame.cursor.position)
            grid.pending = frame.cursor.pending_wrap

    def _restore_pane(self, capture: PaneCapture) -> None:
        frame = capture.frame
        self._alt = frame.buffer_kind == "alternate"
        self._restore_grid(self._g, frame)
        if self._alt:
            self._alternate_fidelity = frame.fidelity
        else:
            self._primary_fidelity = frame.fidelity
        if capture.primary:
            self._restore_grid(self._primary, capture.primary)
            self._primary_fidelity = capture.primary.fidelity
        self._title, self._cwd = frame.title, frame.cwd
        self._icon_title = frame.icon_title
        self._window_name = frame.window_name
        meta = capture.metadata
        if "modify_other_keys" not in frame.fidelity.unavailable:
            self._g.modify_other_keys = _num(meta.get("modify_other_keys")) or 0
        self._modes.difference_update(
            mode for name, mode in _MODE_FLAGS if name not in frame.fidelity.unavailable
        )
        self._modes.update(frame.modes)
        self._tracking = next(iter(frame.modes & _MOUSE_TRACKING), 0)
        self._mouse_encoding = next(iter(frame.modes & _MOUSE_ENCODING), 0)
        if frame.cursor:
            self._shape = (
                frame.cursor.shape
                if frame.cursor.shape in ("underline", "bar")
                else "block"
            )
            self._blinking = frame.cursor.blinking
            if not frame.cursor.visible:
                self._modes.discard(DecMode.SHOW_CURSOR)
        tabs = meta.get("pane_tabs")
        if tabs is not None:
            self._g.tabs = set(_numbers(tabs))
        top, bottom = (
            _num(meta.get("scroll_region_upper")),
            _num(meta.get("scroll_region_lower")),
        )
        if top is not None and bottom is not None and 0 <= top <= bottom < frame.rows:
            self._g.top, self._g.bottom = top, bottom
        self._publish(True)
        if DecMode.SYNC_OUTPUT in frame.modes:
            self._mode(DecMode.SYNC_OUTPUT, True)

    def _mode(self, n: int, enabled: bool) -> None:
        field = _MODE_FIELD.get(n)
        if field is not None:
            self._primary_fidelity = _confirmed(self._primary_fidelity, field)
            self._alternate_fidelity = _confirmed(self._alternate_fidelity, field)
        if n in _ALTERNATE_MODES and enabled and not self._alt:
            known = {"alternate_on", "soft_wraps", "history"}
            if not self._config.profile.screen.preserve_alternate_cursor:
                known.add("cursor_position")
            self._alternate_fidelity = dataclasses.replace(
                self._primary_fidelity,
                exact_cells=True,
                exact_wraps=True,
                unavailable=self._primary_fidelity.unavailable - known,
            )
        super()._mode(n, enabled)

    def _reset(self, soft: bool, *, archive: Grid | None = None) -> None:
        if not soft:
            self._primary_fidelity = Fidelity()
            self._alternate_fidelity = Fidelity()
        super()._reset(soft, archive=archive)

    def _dispatch(self, a: parser._Token) -> None:
        super()._dispatch(a)
        if (
            isinstance(a, parser.Csi)
            and not a.prefix
            and not a.intermediates
            and a.final in ("H", "f")
            and not any(len(group) > 1 for group in a.params.groups)
        ):
            active = (
                self._primary_fidelity if self._g.primary else self._alternate_fidelity
            )
            if "origin_flag" not in active.unavailable:
                updated = _confirmed(active, "cursor_position")
                if self._g.primary:
                    self._primary_fidelity = updated
                else:
                    self._alternate_fidelity = updated

    def _capture(self, g: Grid, revision: Revision) -> Frame:
        frame = super()._capture(g, revision)
        fidelity = self._primary_fidelity if g.primary else self._alternate_fidelity
        return dataclasses.replace(
            frame,
            fidelity=fidelity,
            modes=frame.modes.difference(
                mode for name, mode in _MODE_FLAGS if name in fidelity.unavailable
            ),
            input_state=None,
            cursor=None if "cursor_position" in fidelity.unavailable else frame.cursor,
        )


class PaneObserver:
    """An addressed pane's captured baseline and incremental output."""

    def __init__(self, server: ControlClient, pane_id: str) -> None:
        self._server = server
        self.pane_id = pane_id
        self._term: _PaneTerminal | None = None
        self._pid: str | None = None
        self._capture_lock = asyncio.Lock()
        self._recovering = False
        self._closed = False
        self.pending: list[tuple[int, bytes]] = []
        self._pending_bytes = 0
        self._lost_through = 0
        self.paused = False

    @property
    def frame(self) -> Frame:
        """Read the current pane publication with its capture fidelity."""
        return self._live().frame

    def _live(self) -> _PaneTerminal:
        if (
            self._closed
            or self._server._closed
            or self._term is None
            or self._server._panes.get(self.pane_id) is not self
        ):
            msg = "tmux pane handle has no live connection"
            raise ClosedSession(msg)
        return self._term

    async def aclose(self) -> None:
        """Stop observing this pane and release any open subscriptions."""
        if self._closed:
            return
        self._closed = True
        if self._server._panes.get(self.pane_id) is self:
            self._server._panes.pop(self.pane_id, None)
        self._invalidate("pane observer closed")

    async def __aenter__(self) -> t.Self:
        """Enter this pane observer context."""
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Release this pane observer on context exit."""
        await self.aclose()

    @property
    def fidelity(self) -> Fidelity:
        """Read the guarantees established for this pane baseline."""
        return self.frame.fidelity

    def changes_since(self, revision: Revision | None = None) -> Changes:
        """Return damage and fidelity for the current pane publication."""
        return self._live().changes_since(revision)

    def open_view(self) -> View:
        """Open an independent scroll position on this pane."""
        self._live()
        return View(self, _buffers=self._published_buffers)

    def _published_buffers(self) -> tuple[Frame, tuple[Row, ...]]:
        return self._live()._published_buffers()

    def observe(
        self, *, capacity: int = 64, max_bytes: int = 8_388_608
    ) -> AsyncObserver:
        """Subscribe to future pane publications with explicit budgets.

        ``capacity`` and ``max_bytes`` bound unread publications as
        :meth:`~libvt.terminal.Terminal.observe` describes.
        """
        return AsyncObserver(
            self._live().observe(capacity=capacity, max_bytes=max_bytes)
        )

    async def wait_for(
        self, condition: Condition, *, timeout: float | None = 2
    ) -> Frame:
        """Await a matching committed pane frame."""
        async with AsyncObserver(self._live()._observe(coalesce=True)) as seen:
            return await seen._wait(condition, timeout, "current")

    async def resync(self) -> Frame:
        """Replace the baseline and report a gap to older subscriptions."""
        self._live()
        await self._capture("pane recapture requested")
        return self.frame

    def _feed(self, n: int, data: bytes) -> None:
        if self._term is None or self.paused:
            if self._pending_bytes + len(data) > 8_388_608:
                self.pending.clear()
                self._pending_bytes = 0
                self._lost_through = n
                self._invalidate("pane capture overrun")
            else:
                self.pending.append((n, data))
                self._pending_bytes += len(data)
        else:
            self._term.feed(data)
            self._term.take_replies()

    def _invalidate(self, why: str) -> None:
        if self._term:
            self._term._pubs.gap(why, None)
        self.paused = True

    async def _capture(self, reason: str | None = None) -> None:
        # A cancelled waiter can leave the native pause or its reply in flight.
        # Finish installing the matching baseline for other readers of this pane.
        task = asyncio.create_task(self._run_capture(reason))
        self._server._tasks.add(task)
        task.add_done_callback(self._server._tasks.discard)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(
                lambda t: t.exception() if not t.cancelled() else None
            )
            raise

    async def _run_capture(self, reason: str | None) -> None:
        async with self._capture_lock:
            if self._term is not None and reason is None:
                return
            for attempt in range(3):
                try:
                    await self._read_capture(reason)
                except _CaptureRaceError as exc:
                    if attempt == 2:
                        raise ProtocolError(_CONTROL, str(exc)) from exc
                    reason = str(exc)
                else:
                    return

    async def _read_capture(self, reason: str | None) -> None:
        self.paused = True
        version = self._server.version
        plan = capture_pane(self.pane_id, tmux_version=version, history_lines=2000)
        capture, prefix, seq = await self._server._capture_watched(plan, self.pane_id)
        if self._lost_through > seq:
            msg = "tmux output exceeded the pending capture budget"
            raise _CaptureRaceError(msg)
        old = self._term
        term = _PaneTerminal(
            rows=capture.frame.rows,
            cols=capture.frame.cols,
            config=Config(profile=profile(version)),
        )
        if old is not None:
            term._source = old._source
            term._scope = old._scope
            term._epoch = old._epoch + 1
            term._serial = old._serial
        term._restore_pane(capture)
        if prefix:
            term.feed(prefix)
            term.take_replies()
        if old is not None:
            old._pubs.gap(reason or "pane stream baseline replaced", term.frame)
        self._term = term
        self.paused = False
        pid = capture.metadata.get("pane_pid")
        self._pid = pid if isinstance(pid, str) else None
        for n, data in self.pending:
            if n > seq:
                self._feed(n, data)
        self.pending.clear()
        self._pending_bytes = 0


class PaneControl:
    """A writer addressed to the current occupant of a numeric pane ID."""

    def __init__(self, server: ControlClient, pane: str) -> None:
        self.server = server
        self.pane_id = pane

    async def send(self, data: abc.Buffer) -> None:
        """Send literal bytes to the addressed pane through tmux."""
        raw = wire_bytes(data)
        for i in range(0, len(raw), 128):
            await self.server._command(
                "send-keys -H -t "
                + self.pane_id
                + " "
                + " ".join(f"{b:02x}" for b in raw[i : i + 128])
            )

    async def send_text(self, text: str) -> None:
        """Send committed UTF-8 text to the addressed pane."""
        await self.send(text.encode())

    async def send_line(self, text: str) -> None:
        """Submit one line and Enter to this pane."""
        if "\n" in text or "\r" in text:
            msg = "single line required"
            raise ValueError(msg)
        await self.send(text.encode() + b"\r")

    async def send_key(self, key: str) -> None:
        """Send a tmux key name to the addressed pane."""
        if not re.fullmatch("[a-zA-Z0-9+-]+", key):
            msg = "invalid tmux key"
            raise ValueError(msg)
        await self.server._command("send-keys -t " + self.pane_id + " " + key)


class ControlClient:
    """An attached tmux control-mode client with ordered command replies."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc
        if proc.stdout is None or proc.stdin is None:
            msg = "a control client requires subprocess pipes"
            raise ValueError(msg)
        self._stdout = proc.stdout
        self._stdin = proc.stdin
        self._parser = ControlParser()
        self._results: asyncio.Queue[tuple[ControlEvent, int]] = asyncio.Queue()
        self._mutex = asyncio.Lock()
        self._panes: dict[str, PaneObserver] = {}
        self._serial = 0
        self._closed = False
        self._awaiting_attach = True
        self._version = ""
        self._tasks: set[asyncio.Task[None]] = set()
        self._scope_task: asyncio.Task[None] | None = None
        self._scope_dirty = False
        self._close_task: asyncio.Task[None] | None = None
        self._reader = asyncio.create_task(self._pump())

    def _recover(self, pane: PaneObserver, reason: str) -> None:
        if pane._recovering:
            return
        pane._recovering = pane.paused = True

        async def recapture() -> None:
            try:
                await pane._capture(reason)
            except (ClosedSession, ProtocolError) as exc:
                pane._invalidate(str(exc))
                if pane._term:
                    pane._term._pubs.finish(exc)
            finally:
                pane._recovering = False

        task = asyncio.create_task(recapture())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _poll_occupants(self) -> None:
        while not self._closed:
            await asyncio.sleep(0.5)
            if not self._panes:
                continue
            try:
                raw, _ = await self._command(
                    "list-panes -a -F " + shlex.quote("#{pane_id} " + _PANE_STATE)
                )
            except (ClosedSession, ProtocolError):
                return
            for line in raw.splitlines():
                pane, _, state = line.partition(b" ")
                self._pane_state(
                    self._panes.get(pane.decode("ascii", "replace")), state
                )

    def _pane_state(self, pane: PaneObserver | None, raw: bytes) -> None:
        values = raw.split()
        if pane is None or not pane._pid or len(values) != 3:
            return
        if not all(v.isdigit() and len(v) <= 16 for v in values):
            return
        pid, height, width = values
        if pid.decode("ascii") != pane._pid:
            self._recover(pane, "tmux pane occupant changed")
        elif pane.frame.size != (int(height), int(width)):
            self._recover(pane, "tmux pane geometry changed")

    def _layout_changed(self, raw: bytes) -> None:
        fields = raw.split(b" ", 3)
        if len(fields) < 2:
            return
        descriptor = fields[2] if len(fields) > 2 and fields[2] != b"*" else fields[1]
        try:
            layout = parse_layout(descriptor.decode("utf-8"))
        except (ValueError, UnicodeError):
            return
        for name, rect in layout.panes:
            pane = self._panes.get(name)
            if pane and pane._term and pane.frame.size != (rect.rows, rect.cols):
                self._recover(pane, "tmux pane geometry changed")

    def _scope_changed(self) -> None:
        self._scope_dirty = True
        if self._scope_task is None or self._scope_task.done():
            self._scope_task = asyncio.create_task(self._refresh_scope())
            self._tasks.add(self._scope_task)
            self._scope_task.add_done_callback(self._tasks.discard)

    async def _refresh_scope(self) -> None:
        while self._scope_dirty and not self._closed:
            self._scope_dirty = False
            try:
                raw, _ = await self._command(_SESSION_PANES)
            except (ClosedSession, ProtocolError):
                return
            members = set(raw.splitlines())
            for name, pane in tuple(self._panes.items()):
                if pane._term is not None and name.encode("ascii") not in members:
                    pane._invalidate("pane left the attached tmux session")
                    self._panes.pop(name)

    async def _pump(self) -> None:
        try:
            while raw := await self._stdout.read(65536):
                for event in self._parser.feed(raw):
                    self._serial += 1
                    if event.kind in ("reply", "error"):
                        # The attach guard can have flags zero. Later hook guards
                        # lack the from-control bit on this client's command replies.
                        if self._awaiting_attach or (event.flags or 0) & 1:
                            self._awaiting_attach = False
                            self._results.put_nowait((event, self._serial))
                    elif self._panes and event.kind in (
                        "layout-change",
                        "window-add",
                        "window-close",
                        "session-changed",
                    ):
                        if event.kind == "layout-change":
                            self._layout_changed(event.data)
                        self._scope_changed()
                    elif event.pane_id is not None and event.pane_id in self._panes:
                        p = self._panes[event.pane_id]
                        if event.kind in ("output", "extended-output"):
                            if event.truncated:
                                self._recover(p, "tmux pane output truncated")
                            else:
                                p._feed(self._serial, event.data)
                        elif event.kind == "subscription-changed":
                            name, _, value = event.data.partition(b" : ")
                            if name.partition(b" ")[0] == b"libvt_occupant":
                                self._pane_state(p, value)
                        elif event.kind in ("pane-died", "pane-exited"):
                            p._invalidate(event.kind)
                            if self._panes.get(event.pane_id) is p:
                                self._panes.pop(event.pane_id, None)
                        elif event.kind == "pause" and not p._capture_lock.locked():
                            p._invalidate(event.kind)
                        elif (
                            event.kind == "continue"
                            and p.paused
                            and not p._capture_lock.locked()
                        ):
                            self._recover(p, "tmux pane stream resumed")
        finally:
            self._closed = True
            for p in self._panes.values():
                p._invalidate("tmux control client detached")
            self._results.put_nowait((ControlEvent("exit"), self._serial))

    @property
    def version(self) -> str:
        """Return the release reported by this tmux server at attachment."""
        return self._version

    async def _commands(
        self, commands: tuple[str, ...], *, limit: int = 8_388_608, atomic: bool = False
    ) -> list[tuple[bytes, int]]:
        await self._mutex.acquire()
        if self._closed:
            self._mutex.release()
            msg = "tmux control client detached"
            raise ClosedSession(msg)

        async def exchange() -> list[tuple[bytes, int]]:
            try:
                marker = "libvt_end_" + secrets.token_hex(16) if atomic else None
                if marker:
                    # A failed command can skip its group. A separately queued
                    # marker tells the next caller when its own guards may start.
                    payload = (
                        " ; ".join(commands) + "\ndisplay-message -p " + marker + "\n"
                    ).encode()
                else:
                    payload = ("\n".join(commands) + "\n").encode()
                self._stdin.write(payload)
                await self._stdin.drain()
                results: list[tuple[bytes, int]] = []
                error: ProtocolError | None = None
                size = 0
                delivered = 0
                while marker or delivered < len(commands):
                    record, serial = await self._results.get()
                    if (
                        marker
                        and record.kind == "reply"
                        and record.data == (marker + "\n").encode()
                    ):
                        break
                    delivered += 1
                    if record.kind == "exit":
                        msg = "tmux control client detached"
                        raise ClosedSession(msg)
                    size += len(record.data)
                    if error is None:
                        if record.truncated or size > limit:
                            error = LimitExceeded(
                                _CONTROL, "control response exceeded its budget"
                            )
                        elif record.kind != "reply":
                            error = ProtocolError(
                                _CONTROL, record.data.decode("utf-8", "replace")
                            )
                        else:
                            results.append((record.data, serial))
                if error is not None:
                    raise error
                if delivered != len(commands):
                    msg = "incomplete native tmux command group"
                    raise ProtocolError(_CONTROL, msg)
                return results
            finally:
                self._mutex.release()

        task = asyncio.create_task(exchange())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # Drain every dispatched guard before another caller enters the channel.
            task.add_done_callback(
                lambda t: t.exception() if not t.cancelled() else None
            )
            raise

    async def _command(self, command: str) -> tuple[bytes, int]:
        return (await self._commands((command,)))[0]

    @staticmethod
    def _decode_replies[T](
        plan: CaptureCommand[T], replies: list[tuple[bytes, int]]
    ) -> T:
        sections = {
            label: raw[:-1].split(b"\n") if raw else []
            for (label, _), (raw, _) in zip(plan._steps, replies, strict=True)
        }
        return plan._decode(sections)

    async def _capture_watched(
        self, plan: CaptureCommand[PaneCapture], pane: str
    ) -> tuple[PaneCapture, bytes, int]:
        # Pause only this client's deliveries. tmux captures the screen and
        # incomplete input, then resumes this pane in the same command group.
        commands = tuple(shlex.join(argv) for _, argv in plan._steps)
        resume = f"refresh-client -A '{pane}:continue'"
        try:
            await self._command(f"refresh-client -A '{pane}:pause'")
            replies = await self._commands(
                (*commands, f"capture-pane -p -P -C -t {pane}", _SESSION_PANES, resume),
                limit=plan._limits.max_checkpoint_bytes,
                atomic=True,
            )
        except BaseException:
            if not self._closed:
                with contextlib.suppress(ClosedSession, ProtocolError):
                    await self._command(resume)
            raise
        if pane.encode("ascii") not in replies[-2][0].splitlines():
            msg = f"pane {pane} is outside this client's tmux session"
            raise ProtocolError(_CONTROL, msg)
        raw, serial = replies[-3]
        capture = self._decode_replies(plan, replies[:-3])
        return capture, unescape_tmux_control_output(raw.removesuffix(b"\n")), serial

    async def execute[T](self, plan: CaptureCommand[T]) -> T:
        """Collect a native capture plan through this connection's ordered replies."""
        commands = tuple(shlex.join(argv) for _, argv in plan._steps)
        replies = await self._commands(
            commands, limit=plan._limits.max_checkpoint_bytes, atomic=True
        )
        return self._decode_replies(plan, replies)

    async def watch_pane(self, pane_id: str) -> PaneObserver:
        """Acquire the current occupant's capture and publication feed."""
        if not re.fullmatch(r"%[0-9]+", pane_id):
            msg = "numeric pane ID required"
            raise ValueError(msg)
        if self._closed:
            msg = "tmux control client detached"
            raise ClosedSession(msg)
        if parse_version(self.version) < (3, 2):
            msg = "live observation requires tmux 3.2. Use capture_pane for one capture"
            raise ProtocolError(_CONTROL, msg)
        p = self._panes.get(pane_id)
        if p is None:
            p = self._panes[pane_id] = PaneObserver(self, pane_id)
        try:
            await p._capture()
        except (ClosedSession, ProtocolError):
            if p._term is None and self._panes.get(pane_id) is p:
                self._panes.pop(pane_id, None)
            raise
        return p

    @contextlib.asynccontextmanager
    async def control_pane(self, pane_id: str) -> abc.AsyncGenerator[PaneControl]:
        """Acquire an input handle for the numeric pane ID."""
        if not re.fullmatch(r"%[0-9]+", pane_id):
            msg = "numeric pane ID required"
            raise ValueError(msg)
        yield PaneControl(self, pane_id)

    async def aclose(self) -> None:
        """Detach this client and reap its private tmux helper."""
        from ..aio import _join_owner

        if self._close_task is None:
            self._close_task = asyncio.create_task(self._finish_close())
        await _join_owner(self._close_task)

    async def _finish_close(self) -> None:
        pump_error: BaseException | None = None
        try:
            if not self._closed:
                with contextlib.suppress(OSError):
                    self._stdin.close()
                    await self._stdin.wait_closed()
        finally:
            try:
                await self._proc.wait()
            finally:
                try:
                    await self._reader
                except Exception as exc:  # noqa: BLE001
                    pump_error = exc
                finally:
                    if self._tasks:
                        await asyncio.gather(*self._tasks, return_exceptions=True)
        if pump_error is not None:
            raise pump_error

    async def __aenter__(self) -> t.Self:
        """Enter this control client context."""
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Detach and close this control client on context exit."""
        await self.aclose()


@contextlib.asynccontextmanager
async def connect(
    *,
    socket: str | os.PathLike[str],
    executable: str = "tmux",
    session: str | None = None,
) -> abc.AsyncGenerator[ControlClient]:
    """Attach a control client to an existing socket and optional tmux session."""
    proc = await asyncio.create_subprocess_exec(
        executable,
        "-S",
        os.fspath(socket),
        "-C",
        "attach-session",
        *(("-t", session) if session is not None else ()),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    client = ControlClient(proc)
    try:
        handshake, _ = await client._results.get()
        if handshake.kind != "reply":
            msg = "tmux attach failed"
            raise ClosedSession(msg)
        raw, _ = await client._command("display-message -p '#{version}'")
        client._version = raw.decode("ascii").strip()
        try:
            await client._command(
                "refresh-client -B " + shlex.quote("libvt_occupant:%*:" + _PANE_STATE)
            )
        except ProtocolError:
            task = asyncio.create_task(client._poll_occupants())
            client._tasks.add(task)
            task.add_done_callback(client._tasks.discard)
        yield client
    finally:
        await client.aclose()
