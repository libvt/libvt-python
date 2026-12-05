"""Import-light ``pytest11`` plugin providing ``vt_*`` fixtures."""

from __future__ import annotations

import sys
import typing as t

import pytest

if t.TYPE_CHECKING:
    import collections.abc
    import contextlib
    import os
    import pathlib
    import weakref

    from libvt._replay import _ReplayArtifact, _ReplayCapture
    from libvt.aio import PtySession, TtyMode
    from libvt.config import Limits, Policy, Profile
    from libvt.events import Event
    from libvt.exc import ScreenAssertionError
    from libvt.parser import Parser, ParserEncoding
    from libvt.recorder import FlightRecorder, TerminalRecorder
    from libvt.snapshot import Snapshot
    from libvt.terminal import Terminal


_replay_terminals = pytest.StashKey[dict["Terminal", "_ReplayCapture"]]()
_replay_assertions = pytest.StashKey[
    "weakref.WeakKeyDictionary[ScreenAssertionError, _ReplayArtifact]"
]()


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register the opt-in terminal failure artifact directory."""
    parser.addoption(
        "--vt-replay-dir",
        metavar="DIR",
        help="Write libvt terminal replay artifacts for failing tests to DIR",
    )


def _enable_replay(
    request: pytest.FixtureRequest,
    term: Terminal,
    scrollback: int,
    *,
    supported: bool = True,
) -> Terminal:
    if request.config.getoption("--vt-replay-dir", default=None):
        from libvt._replay import _ReplayCapture

        capture = _ReplayCapture(
            term.rows,
            term.cols,
            scrollback,
            encoding=term.encoding,
            supported=supported,
        )
        if capture.incomplete is None:
            term._attach_recorder(capture)
        request.node.stash.setdefault(_replay_terminals, {})[term] = capture
    return term


def _pop_stash[T](stash: pytest.Stash, key: pytest.StashKey[T]) -> T | None:
    value = stash.get(key, None)
    if key in stash:
        del stash[key]
    return value


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(
    item: pytest.Item,
) -> collections.abc.Generator[None, None, None]:
    """Observe screen assertions during an opted-in test call."""
    if not item.config.getoption("--vt-replay-dir", default=None):
        yield
        return

    import threading
    import weakref

    from libvt.terminal import Terminal
    from libvt.testing import _observe_mismatches

    terminals = item.stash.setdefault(_replay_terminals, {})
    assertions: weakref.WeakKeyDictionary[ScreenAssertionError, _ReplayArtifact] = (
        weakref.WeakKeyDictionary()
    )
    assertions_lock = threading.Lock()
    item.stash[_replay_assertions] = assertions

    def observe(
        error: ScreenAssertionError,
        target: Terminal | Snapshot,
        snap: Snapshot,
        expected: list[str] | None,
        difference: str | None,
    ) -> None:
        if (
            isinstance(target, Terminal)
            and (capture := terminals.get(target)) is not None
        ):
            artifact = capture.artifact(snap, expected, difference)
            with assertions_lock:
                assertions[error] = artifact

    with _observe_mismatches(observe):
        yield


def _write_replay(directory: pathlib.Path, artifact: _ReplayArtifact) -> pathlib.Path:
    import json
    import pathlib
    import tempfile

    pending: pathlib.Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="libvt-",
            suffix=".part",
            dir=directory,
            delete=False,
        ) as stream:
            pending = pathlib.Path(stream.name)
            json.dump(artifact, stream)
        return pending.replace(pending.with_suffix(".json"))
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> collections.abc.Generator[None, pytest.TestReport, pytest.TestReport]:
    """Write terminal traces after a failed test call."""
    report = yield
    if call.when == "teardown":
        _pop_stash(item.stash, _replay_terminals)
        _pop_stash(item.stash, _replay_assertions)
        return report
    if call.when != "call":
        return report

    terminals = _pop_stash(item.stash, _replay_terminals)
    assertions = _pop_stash(item.stash, _replay_assertions)
    directory: str | None = item.config.getoption("--vt-replay-dir", default=None)
    if not (directory and terminals and report.failed):
        return report

    from libvt._replay import _verify_capture
    from libvt.exc import ScreenAssertionError

    error = call.excinfo.value if call.excinfo is not None else None
    artifact = (
        assertions.get(error)
        if assertions is not None and isinstance(error, ScreenAssertionError)
        else None
    )
    artifacts = (
        [artifact]
        if artifact is not None
        else [capture.artifact(term.snapshot()) for term, capture in terminals.items()]
    )
    paths: list[str] = []
    try:
        out = (item.config.invocation_params.dir / directory).resolve()
        out.mkdir(parents=True, exist_ok=True)
        for item_artifact in artifacts:
            _verify_capture(item_artifact)
            paths.append(str(_write_replay(out, item_artifact)))
    except OSError as exc:
        paths.append(f"Could not write replay: {exc}")
    report.sections.append(("libvt replay", "\n".join(paths)))
    return report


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


@pytest.fixture
def vt_recorder() -> FlightRecorder:
    r"""Return a fresh 4 KiB :class:`~libvt.recorder.FlightRecorder`.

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
def vt_terminal(
    vt_recorder: FlightRecorder, request: pytest.FixtureRequest
) -> Terminal:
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

    return _enable_replay(
        request, Terminal(rows=24, cols=80, recorder=vt_recorder), 2_000
    )


@pytest.fixture
def vt_factory(request: pytest.FixtureRequest) -> TerminalFactory:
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
        term = Terminal(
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
        return _enable_replay(
            request,
            term,
            scrollback,
            supported=(
                profile == DEFAULT_PROFILE
                and policy == DEFAULT_POLICY
                and limits == DEFAULT_LIMITS
                and on_event is None
            ),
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
def vt_pty(request: pytest.FixtureRequest) -> PtyFactory:
    """Return a POSIX :func:`~libvt.aio.open_pty` factory (skips on Windows).

    Returns
    -------
    PtyFactory
        Async context-manager factory spawning subprocesses attached to a
        POSIX pseudo-terminal. Calls ``pytest.skip`` on ``win32``.
    """
    if sys.platform == "win32":
        pytest.skip("vt_pty requires POSIX pty.openpty()")

    import contextlib

    from libvt.aio import open_pty
    from libvt.config import DEFAULT_LIMITS, DEFAULT_POLICY, DEFAULT_PROFILE

    @contextlib.asynccontextmanager
    async def _spawn(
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
    ) -> collections.abc.AsyncGenerator[PtySession]:
        async with open_pty(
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
        ) as session:
            # The reader is registered; its first callback runs at the next yield.
            _enable_replay(
                request,
                session.terminal,
                scrollback,
                supported=(
                    profile == DEFAULT_PROFILE
                    and policy == DEFAULT_POLICY
                    and limits == DEFAULT_LIMITS
                ),
            )
            yield session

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
