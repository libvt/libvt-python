"""Function-scoped terminal fixtures and opt-in raw failure recordings."""

from __future__ import annotations

import contextlib
import hashlib
import re
import typing as t
from collections import abc

import pytest

from ._plugin_names import PluginEntryPoint

_entry_point = PluginEntryPoint(__name__)

__all__ = [
    "ProcessFactory",
    "PtyFactory",
    "TerminalFactory",
    "pytest_addoption",
    "pytest_configure",
    "pytest_runtest_makereport",
    "vt_factory",
    "vt_parser",
    "vt_pty",
    "vt_recorder",
    "vt_spawn",
    "vt_terminal",
]

if t.TYPE_CHECKING:
    from pluggy import Result
    from syrupy.assertion import SnapshotAssertion

    from ..aio import PtyOptions, PtySession
    from ..config import Config
    from ..events import Event
    from ..frame import CellPixels
    from ..parser import Parser
    from ..recorder import FlightRecorder, TerminalRecorder
    from ..recording import Recording
    from ..session import Argv, Process, SpawnOptions
    from ..terminal import Terminal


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
        from ._snapshot_fixture import _explicit_assertion

        for item in items:
            if not isinstance(item, pytest.Function):
                continue
            for name in item.fixturenames:
                definitions = item._fixtureinfo.name2fixturedefs.get(name, ())
                if definitions and definitions[-1].func is _explicit_assertion:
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
    from ..errors import ScreenMismatch

    def assertions(error: BaseException) -> abc.Iterator[ScreenMismatch]:
        if isinstance(error, ScreenMismatch) and error.actual is not None:
            yield error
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
    if not selected:
        selected.extend((owner, rec, None) for owner, rec in records)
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
