"""Import-light ``pytest11`` plugin providing ``vt_*`` fixtures."""

from __future__ import annotations

import sys
import typing as t

import pytest

if t.TYPE_CHECKING:
    import collections.abc
    import os

    from libvt.aio import PtySession, TtyMode
    from libvt.config import Limits, Policy, Profile
    from libvt.events import Event
    from libvt.parser import Parser, ParserEncoding
    from libvt.recorder import FlightRecorder, TerminalRecorder
    from libvt.terminal import Terminal


class TerminalFactory(t.Protocol):
    """Typed callable protocol returned by the :func:`vt_factory` fixture."""

    def __call__(
        self,
        *,
        rows: int = 24,
        cols: int = 80,
        scrollback: int = 2_000,
        profile: Profile = ...,
        policy: Policy = ...,
        limits: Limits = ...,
        on_event: collections.abc.Callable[[Event], None] | None = None,
        encoding: ParserEncoding = "utf-8",
        record_events: bool = False,
        recorder: TerminalRecorder | None = None,
    ) -> Terminal:
        """Create a configured :class:`~libvt.terminal.Terminal` instance."""


class PtyFactory(t.Protocol):
    """Typed async context-manager factory returned by :func:`vt_pty`."""

    def __call__(
        self,
        argv: collections.abc.Sequence[str],
        *,
        rows: int = 24,
        cols: int = 80,
        scrollback: int = 2_000,
        env: collections.abc.Mapping[str, str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
        tty_mode: TtyMode = "cooked",
        python_executable: str | os.PathLike[str] | None = None,
        profile: Profile = ...,
        policy: Policy = ...,
        limits: Limits = ...,
        encoding: ParserEncoding = "utf-8",
        record_events: bool = False,
        sync_timeout: float = 1.0,
        write_high_water: int | None = None,
        max_write_buffer: int = 16_777_216,
    ) -> contextlib.AbstractAsyncContextManager[PtySession]:
        """Open a POSIX PTY subprocess session."""


if t.TYPE_CHECKING:
    import contextlib


@pytest.fixture
def vt_recorder() -> FlightRecorder:
    r"""Return a fresh 4 KiB :class:`~libvt.terminal.FlightRecorder`.

    Returns
    -------
    FlightRecorder
        Per-test ring buffer capturing up to 4096 input bytes for
        :exc:`~libvt.exc.ScreenAssertionError` failure traces.

    Examples
    --------
    >>> from libvt import Terminal
    >>> term = Terminal(rows=1, cols=10, recorder=vt_recorder)
    >>> term.feed(b"\x1b[31merr\x1b[0m")
    >>> vt_recorder.tail()
    b'\x1b[31merr\x1b[0m'
    """
    from libvt.terminal import FlightRecorder

    return FlightRecorder()


@pytest.fixture
def vt_terminal(vt_recorder: FlightRecorder) -> Terminal:
    r"""Return a fresh ``24x80`` :class:`~libvt.terminal.Terminal` with recorder.

    Returns
    -------
    Terminal
        Function-scoped ``24x80`` terminal pre-wired to :func:`vt_recorder` so
        failed :func:`~libvt.testing.assert_screen` checks include disassembled
        VT traces.

    Examples
    --------
    >>> vt_terminal.feed(b"\x1b[1;32mready\x1b[0m\r\ndone")
    >>> vt_terminal.lines[:2]
    ('ready', 'done')
    """
    from libvt.terminal import Terminal

    return Terminal(rows=24, cols=80, recorder=vt_recorder)


@pytest.fixture
def vt_factory() -> TerminalFactory:
    r"""Return a typed factory creating :class:`~libvt.terminal.Terminal` instances.

    Returns
    -------
    TerminalFactory
        Keyword-configurable constructor accepting ``rows``, ``cols``,
        ``scrollback``, ``profile``, ``policy``, ``limits``, ``on_event``,
        ``encoding``, ``record_events``, and ``recorder``.

    Examples
    --------
    >>> term = vt_factory(rows=2, cols=12)
    >>> term.feed(b"step 1\r\nstep 2")
    >>> term.lines
    ('step 1', 'step 2')
    """
    from libvt.config import DEFAULT_LIMITS, DEFAULT_POLICY, DEFAULT_PROFILE
    from libvt.terminal import Terminal

    def _make(
        *,
        rows: int = 24,
        cols: int = 80,
        scrollback: int = 2_000,
        profile: Profile = DEFAULT_PROFILE,
        policy: Policy = DEFAULT_POLICY,
        limits: Limits = DEFAULT_LIMITS,
        on_event: collections.abc.Callable[[Event], None] | None = None,
        encoding: ParserEncoding = "utf-8",
        record_events: bool = False,
        recorder: TerminalRecorder | None = None,
    ) -> Terminal:
        return Terminal(
            rows=rows,
            cols=cols,
            scrollback=scrollback,
            profile=profile,
            policy=policy,
            limits=limits,
            on_event=on_event,
            encoding=encoding,
            record_events=record_events,
            recorder=recorder,
        )

    return _make


@pytest.fixture
def vt_parser() -> Parser:
    r"""Return a fresh streaming :class:`~libvt.parser.Parser`.

    Returns
    -------
    Parser
        Function-scoped VT500 byte parser in ``GROUND`` state.

    Examples
    --------
    >>> actions = vt_parser.feed(b"\x1b[31mok")
    >>> [type(a).__name__ for a in actions]
    ['CsiDispatch', 'Print']
    """
    from libvt.parser import Parser

    return Parser()


@pytest.fixture
def vt_pty() -> PtyFactory:
    """Return a POSIX :func:`~libvt.aio.open_pty` factory (skips on Windows).

    Returns
    -------
    PtyFactory
        Async context-manager factory spawning subprocesses attached to a
        POSIX pseudo-terminal. Calls ``pytest.skip`` on ``win32``.
    """
    if sys.platform == "win32":
        pytest.skip("vt_pty requires POSIX pty.openpty()")

    from libvt.aio import open_pty
    from libvt.config import DEFAULT_LIMITS, DEFAULT_POLICY, DEFAULT_PROFILE

    def _spawn(
        argv: collections.abc.Sequence[str],
        *,
        rows: int = 24,
        cols: int = 80,
        scrollback: int = 2_000,
        env: collections.abc.Mapping[str, str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
        tty_mode: TtyMode = "cooked",
        python_executable: str | os.PathLike[str] | None = None,
        profile: Profile = DEFAULT_PROFILE,
        policy: Policy = DEFAULT_POLICY,
        limits: Limits = DEFAULT_LIMITS,
        encoding: ParserEncoding = "utf-8",
        record_events: bool = False,
        sync_timeout: float = 1.0,
        write_high_water: int | None = None,
        max_write_buffer: int = 16_777_216,
    ) -> contextlib.AbstractAsyncContextManager[PtySession]:
        return open_pty(
            argv,
            rows=rows,
            cols=cols,
            scrollback=scrollback,
            env=env,
            cwd=cwd,
            tty_mode=tty_mode,
            python_executable=python_executable,
            profile=profile,
            policy=policy,
            limits=limits,
            encoding=encoding,
            record_events=record_events,
            sync_timeout=sync_timeout,
            write_high_water=write_high_water,
            max_write_buffer=max_write_buffer,
        )

    return _spawn


__all__ = [
    "PtyFactory",
    "TerminalFactory",
    "vt_factory",
    "vt_parser",
    "vt_pty",
    "vt_recorder",
    "vt_terminal",
]
