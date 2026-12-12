"""Function-scoped terminal fixtures and opt-in raw failure recordings."""

from __future__ import annotations

import contextlib
import hashlib
import math
import os
import re
import sys
import typing as t
from collections import abc

import pytest

from ._plugin_names import PluginEntryPoint

_entry_point = PluginEntryPoint(__name__)

__all__ = [
    "AsyncProcessFactory",
    "ProcessFactory",
    "PtyFactory",
    "TerminalFactory",
    "TmuxServer",
    "pytest_addoption",
    "pytest_assertrepr_compare",
    "pytest_configure",
    "pytest_runtest_makereport",
    "vt_async_spawn",
    "vt_factory",
    "vt_parser",
    "vt_pty",
    "vt_recorder",
    "vt_spawn",
    "vt_terminal",
    "vt_timeout",
    "vt_tmux",
]

if t.TYPE_CHECKING:
    from pluggy import Result
    from syrupy.assertion import SnapshotAssertion

    from ..aio import AsyncProcess, PtyOptions, PtySession
    from ..config import Config
    from ..events import Event
    from ..frame import CellPixels
    from ..parser import Parser
    from ..recorder import FlightRecorder, TerminalRecorder
    from ..recording import Recording
    from ..session import Argv, Process, SpawnOptions
    from ..terminal import Terminal
    from ._tmux_server import TmuxServer


def __getattr__(name: str) -> object:
    """Load the tmux helper class when a test annotates with it."""
    if name == "TmuxServer":
        from ._tmux_server import TmuxServer

        globals()[name] = TmuxServer
        return TmuxServer
    raise AttributeError(name)


class _TerminalOptions(t.TypedDict, total=False):
    rows: int
    cols: int
    cell_pixels: CellPixels | None
    config: Config
    on_event: abc.Callable[[Event], None] | None
    recorder: TerminalRecorder | None


class TerminalFactory(t.Protocol):
    """Construct an isolated terminal tracked by the current test."""

    def __call__(
        self,
        *,
        rows: int = 24,
        cols: int = 80,
        cell_pixels: CellPixels | None = None,
        config: Config = ...,
        on_event: abc.Callable[[Event], None] | None = None,
        recorder: TerminalRecorder | None = None,
    ) -> Terminal:
        """Create a terminal using the requested geometry and policy."""
        ...


class ProcessFactory(t.Protocol):
    """Open a native child owned by the current pytest function."""

    def __call__(self, argv: Argv, /, **options: t.Unpack[SpawnOptions]) -> Process:
        """Launch an owned process with the native session options."""
        ...


class AsyncProcessFactory(t.Protocol):
    """Open an asynchronous native child owned by the current pytest function."""

    def __call__(
        self, argv: Argv, /, **options: t.Unpack[SpawnOptions]
    ) -> contextlib.AbstractAsyncContextManager[AsyncProcess]:
        """Launch on context entry and reap the child at exit."""
        ...


class PtyFactory(t.Protocol):
    """Open a deferred POSIX async context for a test-owned child."""

    def __call__(
        self, argv: Argv, /, **options: t.Unpack[PtyOptions]
    ) -> contextlib.AbstractAsyncContextManager[PtySession]:
        """Launch on context entry and reap the child at exit."""
        ...


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register the opt-in directory for failure replay artifacts."""
    parser.addoption(
        "--vt-replay-dir",
        metavar="DIR",
        help="Save tracked terminal recordings for failed tests.",
    )


@pytest.hookimpl(tryfirst=True)
def pytest_assertrepr_compare(
    config: pytest.Config, op: str, left: object, right: object
) -> list[str] | None:
    """Explain a failed ``==`` between two frames, regions or goldens by their cells.

    The default explanation prints the dataclass fields. This one names the rows
    and cells that differ, with styles, then a boxed difference. It answers only
    when both operands are libvt pictures, so a comparison with a Syrupy
    snapshot, or in a session that never loaded a frame, is left alone.
    """
    if op != "==":
        return None
    # An operand can only be a picture once its module is loaded: import nothing here.
    region = getattr(sys.modules.get("libvt.frame"), "Region", None)
    golden = getattr(sys.modules.get("libvt.testing"), "Golden", None)
    if not any(
        kind is not None
        and issubclass(type(left), kind)
        and issubclass(type(right), kind)
        for kind in (region, golden)
    ):
        return None
    try:
        from ..testing import _explain_difference

        return _explain_difference(left, right)
    except Exception:  # noqa: BLE001 - a failed explanation must not hide the assertion
        return None


def pytest_configure(config: pytest.Config) -> None:
    """Enable the optional snapshot fixture when Syrupy is present."""
    if config.pluginmanager.hasplugin("syrupy") and not config.pluginmanager.hasplugin(
        "libvt-terminal-snapshots"
    ):
        config.pluginmanager.register(_Snapshots(), "libvt-terminal-snapshots")


class _Snapshots:
    @pytest.hookimpl(tryfirst=True)
    def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
        """Mark a test that imports the optional fixture under a local alias."""
        # A test module can only name the fixture after importing it.
        module = sys.modules.get("libvt.contrib._snapshot_fixture")
        if module is None:
            return
        explicit = module._explicit_assertion
        for item in items:
            if not isinstance(item, pytest.Function):
                continue
            for name in item.fixturenames:
                definitions = item._fixtureinfo.name2fixturedefs.get(name, ())
                if definitions and definitions[-1].func is explicit:
                    item.add_marker("syrupy_snapshot")
                    break

    @pytest.fixture
    def vt_snapshot(self, snapshot: SnapshotAssertion) -> SnapshotAssertion:
        """Return a Syrupy assertion using the terminal Amber extension."""
        from .syrupy import VtSnapshotExtension

        return snapshot.with_defaults(extension_class=VtSnapshotExtension)


# Type annotations here are deferred so base pytest users do not import the emulator.
_recordings: pytest.StashKey[list[tuple[Terminal | Process, Recording]]] = (
    pytest.StashKey()
)


_raw_diagnostics: pytest.StashKey[list[Terminal]] = pytest.StashKey()


def _track(request: pytest.FixtureRequest, owner: Terminal) -> None:
    if owner.recorder is not None:
        request.node.stash.setdefault(_raw_diagnostics, []).append(owner)
    if request.config.getoption("--vt-replay-dir"):
        rec = owner.record()
        rec._track_assertions = True
        rec.__enter__()
        request.node.stash.setdefault(_recordings, []).append((owner, rec))
        request.addfinalizer(lambda: rec.__exit__(None, None, None))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> abc.Generator[None, Result[pytest.TestReport], None]:
    """Attach each tracked replay path to a failing test report."""
    outcome = yield
    report = outcome.get_result()
    records = item.stash.get(_recordings, [])
    diagnostics = item.stash.get(_raw_diagnostics, [])
    if report.when == "teardown":
        for key in (_recordings, _raw_diagnostics):
            if key in item.stash:
                del item.stash[key]
    if not report.failed:
        return
    for term in diagnostics:
        from ..recorder import format_flight_recorder

        report.sections.append(("libvt terminal", format_flight_recorder(term)))
    folder = item.config.getoption("--vt-replay-dir")
    if not folder or not records:
        return
    from ..errors import EndOfStream, ProtocolError, ScreenMismatch, WaitTimeout

    def diagnostic(error: BaseException) -> str:
        name = type(error).__name__
        try:
            message = str(error)
        except Exception:  # noqa: BLE001 - a broken __str__ cannot abort pytest
            return name
        return f"{name}: {message}" if message else name

    def assertions(error: BaseException) -> abc.Iterator[ScreenMismatch]:
        if isinstance(error, ScreenMismatch) and error.actual is not None:
            yield error
        elif isinstance(error, (WaitTimeout, EndOfStream)):
            yield ScreenMismatch(diagnostic(error), actual=error.frame)
        elif isinstance(error, BaseExceptionGroup):
            for inner in error.exceptions:
                yield from assertions(inner)

    selected: list[tuple[Terminal | Process, Recording, ScreenMismatch | None]] = []
    if call.excinfo is not None:
        for failed in assertions(call.excinfo.value):
            assert failed.actual is not None
            selected.extend(
                (owner, rec, failed)
                for owner, rec in records
                if owner.frame.revision._same_source(failed.actual.revision)
            )
    reason = None
    if not selected:
        selected.extend((owner, rec, None) for owner, rec in records)
        if call.excinfo is not None:
            reason = diagnostic(call.excinfo.value)
    destination = item.config.invocation_params.dir / folder
    worker = getattr(item.config, "workerinput", {}).get("workerid", "local")
    identity = hashlib.sha256(item.nodeid.encode()).hexdigest()[:12]
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", item.name)[:70]
    stage = "" if report.when == "call" else f"-{report.when}"
    try:
        destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        report.sections.append(("libvt replay", f"Could not write replay: {exc}"))
        return
    for index, (owner, rec, failed) in enumerate(selected):
        path = destination / f"{worker}-{name}-{identity}{stage}-{index}.vtr"
        try:
            with getattr(owner, "_cv", contextlib.nullcontext()):
                if failed is None and reason is not None:
                    if call.excinfo and isinstance(call.excinfo.value, ProtocolError):
                        # Stop at the publication before the rejected input.
                        failed = ScreenMismatch(reason, actual=owner.frame)
                    else:
                        frame, ends = owner._assertion_point()
                        failed = ScreenMismatch(
                            reason, actual=frame, _journal_ends=ends
                        )
                if failed is not None:
                    rec._save_assertion(path, failed)
                elif rec.complete:
                    rec.save(path)
                else:
                    rec._save_unavailable(path, owner.frame, None, known_prefix=True)
        except OSError as exc:
            report.sections.append(
                ("libvt replay", f"Could not write replay: {path}: {exc}")
            )
        else:
            report.sections.append(("libvt replay", str(path)))


@pytest.fixture
def vt_factory(request: pytest.FixtureRequest) -> TerminalFactory:
    """Create independently configured terminals for this test."""
    from ..terminal import Terminal

    def make(**opts: t.Unpack[_TerminalOptions]) -> Terminal:
        term = Terminal(**opts)
        _track(request, term)
        return term

    return make


@pytest.fixture
def vt_terminal(vt_factory: TerminalFactory, vt_recorder: FlightRecorder) -> Terminal:
    """Provide one default terminal with the function-scoped raw byte tail."""
    return vt_factory(recorder=vt_recorder)


@pytest.fixture
def vt_parser() -> Parser:
    """Provide a fresh streaming VT parser."""
    from ..parser import Parser

    return Parser()


@pytest.fixture
def vt_recorder() -> FlightRecorder:
    """Keep at most four KiB of raw output from the default test terminal."""
    from ..recorder import FlightRecorder

    return FlightRecorder()


def _track_process(
    request: pytest.FixtureRequest, stack: contextlib.ExitStack, process: Process
) -> None:
    if request.config.getoption("--vt-replay-dir"):
        rec = process._term.record()
        rec.source = process._source.kind
        rec._track_assertions = True
        rec.__enter__()
        request.node.stash.setdefault(_recordings, []).append((process, rec))
        stack.callback(rec.__exit__, None, None, None)


@pytest.fixture
def vt_spawn(request: pytest.FixtureRequest) -> abc.Iterator[ProcessFactory]:
    """Provide a function-scoped factory for native child processes.

    Teardown
    --------
    Close each child session and finish its optional failure recording.
    """
    from ..session import _spawn

    with contextlib.ExitStack() as stack:

        def start(argv: Argv, **opts: t.Unpack[SpawnOptions]) -> Process:
            def track(process: Process) -> None:
                _track_process(request, stack, process)

            return stack.enter_context(_spawn(argv, _before_start=track, **opts))

        yield start


@pytest.fixture
def vt_async_spawn(request: pytest.FixtureRequest) -> abc.Iterator[AsyncProcessFactory]:
    """Provide a function-scoped factory for asynchronous native child processes.

    The asynchronous twin of :func:`vt_spawn`. The factory returns an asynchronous
    context manager that yields an :class:`~libvt.aio.AsyncProcess`; the child
    launches on entry and is reaped on exit. The fixture itself is synchronous,
    so it needs no asynchronous pytest plugin; run the test with whichever one
    your suite uses, or with :func:`asyncio.run`.

    Teardown
    --------
    Close each child that is still open, for example after a failed entry or a
    cancelled test, and finish its optional failure recording.
    """
    from ..aio import AsyncProcess, _entered_process
    from ..session import _spawn

    with contextlib.ExitStack() as stack:

        def track(process: Process) -> None:
            _track_process(request, stack, process)
            stack.callback(process.close)

        @contextlib.asynccontextmanager
        async def launch(
            argv: Argv, /, **options: t.Unpack[SpawnOptions]
        ) -> abc.AsyncGenerator[AsyncProcess]:
            async with _entered_process(
                _spawn(argv, _before_start=track, **options)
            ) as child:
                yield AsyncProcess(child)

        yield launch


@pytest.fixture
def vt_pty(request: pytest.FixtureRequest) -> abc.Iterator[PtyFactory]:
    """Open a POSIX async child with an optional first-byte recording.

    Teardown
    --------
    Reap each acquired child and close any remaining failure recording.
    """
    import os

    if os.name != "posix":
        pytest.skip("vt_pty requires a native POSIX terminal")
    from .._pty_session import _open_pty

    with contextlib.ExitStack() as stack:

        def track(process: Process) -> None:
            _track_process(request, stack, process)
            stack.callback(process.close)

        def launch(
            argv: Argv, /, **options: t.Unpack[PtyOptions]
        ) -> contextlib.AbstractAsyncContextManager[PtySession]:
            return _open_pty(argv, track, **options)

        yield launch


@pytest.fixture
def vt_tmux() -> abc.Iterator[TmuxServer]:
    """Provide a tmux server on a private socket, stopped after the test.

    The server reads no configuration and shares nothing with the tmux server
    of the person running the tests. The test is skipped when ``tmux`` is not
    installed.

    Teardown
    --------
    Stop the server and delete the socket directory, even when the test failed.
    """
    from ._tmux_server import servers

    yield from servers()


@pytest.fixture
def vt_timeout() -> abc.Callable[[float], float]:
    """Provide a function that scales a wait deadline for a slow machine.

    .. rubric:: Example

    ``vt_timeout(5)`` returns five seconds times ``LIBVT_TIMEOUT_SCALE``, which
    defaults to 1. Set the variable, for example to ``3`` on a busy CI runner, to
    give every wait written as ``timeout=vt_timeout(5)`` three times as long. A
    wait returns as soon as its condition holds, so a longer deadline costs
    nothing when the test passes. The scale applies to the deadlines you pass
    through this function; ``sync_timeout`` and a wait's default are unchanged.

    The variable is read at each call. A value that is not a positive, finite
    number raises :exc:`ValueError`.
    """

    def scale(seconds: float) -> float:
        if isinstance(seconds, bool) or not 0 <= seconds < math.inf:
            msg = "seconds must be finite and not negative"
            raise ValueError(msg)
        raw = os.environ.get("LIBVT_TIMEOUT_SCALE", "").strip()
        if not raw:
            return float(seconds)
        try:
            factor = float(raw)
        except ValueError:
            factor = math.nan
        if not 0 < factor < math.inf:
            msg = f"LIBVT_TIMEOUT_SCALE must be a positive, finite number, not {raw!r}"
            raise ValueError(msg)
        return seconds * factor

    return scale
