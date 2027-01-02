"""Errors raised at protocol, observation, host and transport boundaries."""

from __future__ import annotations

import functools
import re
import types
import typing as t
from collections import abc

from ._short_repr import excerpt, quoted

if t.TYPE_CHECKING:
    from .frame import Frame, Region, Revision
    from .observation import Condition
    from .session import Capture, Completed


def _restore_error[E: VtError](kind: type[E], args: tuple[object, ...]) -> E:
    error = kind.__new__(kind)
    BaseException.__init__(error, *args)
    return error


class VtError(Exception):
    """Base class for package failures."""

    def _error_state(self) -> dict[str, object]:
        # The exception arguments contain a rendered message. Constructors
        # take the frame, capture or protocol fields used to produce it.
        state = vars(self).copy()
        stored = object.__getstate__(self)
        if isinstance(stored, tuple):
            state.update(stored[1])
        if hasattr(self, "__notes__"):
            state["__notes__"] = self.__notes__.copy()
        return state

    def __reduce__(self) -> tuple[object, ...]:
        """Keep structured fields when sending a failure to another process."""
        state = self._error_state()
        if isinstance(self, _WaitError) and callable(self.condition):
            # Predicates can close over a live session or local test state.
            state["_condition"] = None
        return _restore_error, (type(self), self.args), state


class ProtocolError(VtError):
    """A strict protocol violation with category and wire offset."""

    _replay_frame: Frame | None = None

    def __init__(self, family: str, detail: str, offset: int | None = None) -> None:
        self.family, self.detail, self.offset = family, detail, offset
        super().__init__(f"{family} at byte {offset}: {detail}")


class LimitExceeded(ProtocolError):  # noqa: N818 - public contract name
    """A configured budget was exhausted."""


def _predicate_name(condition: abc.Callable[[Frame], bool]) -> str:
    """Describe functions and methods without evaluating a callable's properties."""
    # A mock can advertise the function's __class__ without a usable code object.
    target = condition.func if type(condition) is functools.partial else condition
    if type(target) is types.MethodType:
        target = target.__func__
    if type(target) is not types.FunctionType:
        if type(type(target)) is not type:
            return "a predicate"
        return "predicate " + quoted(type(target).__name__, 56)[1:-1]
    code = target.__code__
    base = code.co_filename.replace("\\", "/").rpartition("/")[2]
    place = f"{quoted(base, 44)[1:-1]}:{code.co_firstlineno}"
    label = (
        "a lambda"
        if code.co_name == "<lambda>"
        else f"predicate {quoted(code.co_name, 40)[1:-1]}"
    )
    return f"{label} ({place})"


class _WaitError(VtError):
    def __init__(
        self,
        message: str,
        phase: str,
        frame: Frame,
        capture: Capture | None,
        timeout: float | None = None,
    ) -> None:
        self.phase, self.frame, self.capture = phase, frame, capture
        self._headline = message
        self._condition: Condition | None = None
        self._appearance = False
        self._next_only = False
        self._seconds = timeout
        self._child_state: str | None = None
        self.parser_state: str | None = None
        self.recent_bytes = capture.raw_tail[-256:] if capture else b""
        self.eof = bool(capture and capture.eof)
        self._screen = excerpt(frame)
        super().__init__(self._text())

    def _after(self) -> str:
        return ""

    def _text(self) -> str:
        """Say what ended, what was awaited, in which phase and what was on screen."""
        condition = self._condition
        if condition is None:
            awaited = ""
        elif isinstance(condition, str):
            clipped = quoted(condition, 72)
            suffix = (
                " to appear"
                if self._appearance
                else " in next publication"
                if self._next_only
                else ""
            )
            awaited = f" waiting for text {clipped}{suffix}"
        elif isinstance(condition, re.Pattern):
            clipped = quoted(condition.pattern, 72)
            suffix = (
                " to appear"
                if self._appearance
                else " in next publication"
                if self._next_only
                else ""
            )
            awaited = f" waiting for pattern {clipped}{suffix}"
        else:
            suffix = (
                " to become true"
                if self._appearance
                else " in next publication"
                if self._next_only
                else ""
            )
            awaited = f" waiting for {_predicate_name(condition)}{suffix}"
        child = "" if self._child_state is None else f"; child {self._child_state}"
        return (
            f"{self._headline}{self._after()}{awaited} during {self.phase}; "
            f"last screen {self._screen}{child}"
        )

    def _awaiting(
        self,
        condition: Condition,
        timeout: float | None,
        *,
        appearance: bool = False,
        next_only: bool = False,
    ) -> None:
        """Name the awaited condition, deadline and kind of wait in the message."""
        self._condition, self._appearance = condition, appearance
        self._next_only = next_only
        self._seconds = timeout
        self.args = (self._text(),)

    @property
    def condition(self) -> Condition | None:
        """The text, regex pattern or predicate awaited, or ``None`` for phase waits."""
        return self._condition

    @condition.setter
    def condition(self, value: Condition | None) -> None:
        self._condition = value
        self.args = (self._text(),)

    def __copy__(self) -> t.Self:
        """Preserve the local wait condition when copying an exception."""
        result = _restore_error(type(self), self.args)
        for key, value in self._error_state().items():
            setattr(result, key, value)
        return result

    def __deepcopy__(self, memo: dict[int, object]) -> t.Self:
        """Copy captured data while keeping a reference to the local predicate."""
        import copy

        result = _restore_error(type(self), self.args)
        memo[id(self)] = result
        state = self._error_state()
        state.pop("_condition", None)
        for key, value in copy.deepcopy(state, memo).items():
            setattr(result, key, value)
        result._condition = self.condition
        return result


class WaitTimeout(_WaitError, TimeoutError):  # noqa: N818 - public contract name
    """A deadline expired with the most recent frame or capture attached.

    The message names what was awaited, the deadline and a few lines of the last
    screen, for example ``timed out after 2 s waiting for text 'ready' during
    observation; last screen {0: 'booting'}``.

    A wait on a child this process started also says what the child was doing.
    On Linux the message ends with ``; child running``, ``sleeping``,
    ``stopped`` or another state the kernel reports. Once the exit status is
    collected it ends with ``; child exited with status 0`` on every platform.
    """

    def __init__(
        self,
        phase: str,
        frame: Frame,
        capture: Capture | None = None,
        *,
        timeout: float | None = None,
    ) -> None:
        super().__init__("timed out", phase, frame, capture, timeout)

    def _after(self) -> str:
        if self._seconds is None:
            return ""
        seconds = str(float(self._seconds)).removesuffix(".0")
        return f" after {seconds} s"

    @property
    def timeout(self) -> float | None:
        """The deadline in seconds the wait was given, or ``None`` when unknown."""
        return self._seconds

    def _set_timeout(self, value: float | None) -> None:
        self._seconds = value
        self.args = (self._text(),)

    def _set_child_state(self, value: str | None) -> None:
        self._child_state = value
        self.args = (self._text(),)


class RunTimeout(WaitTimeout):
    """One native command exceeded its deadline and released its owned resources.

    The final capture describes the output channel. The return code is the
    direct child's status after cleanup, when the operating system supplied it.
    The message suffix reflects the child's state when the wait expired, before
    cleanup.
    """

    capture: Capture

    def __init__(
        self,
        phase: str,
        capture: Capture,
        command: tuple[str, ...],
        timeout: float,
        returncode: int | None,
    ) -> None:
        super().__init__(phase, capture.frame, capture, timeout=timeout)
        self.command = command
        self.returncode = returncode

    @property
    def timeout(self) -> float:
        """The command deadline in seconds, always known for a timed run."""
        assert self._seconds is not None
        return self._seconds

    @timeout.setter
    def timeout(self, value: float) -> None:
        self._set_timeout(value)


class EndOfStream(_WaitError):  # noqa: N818 - public contract name
    """Output ended before the requested observation became available."""

    def __init__(
        self, phase: str, frame: Frame, capture: Capture | None = None
    ) -> None:
        super().__init__("output ended", phase, frame, capture)


class ObservationGap(VtError):  # noqa: N818 - public contract name
    """A reader lost continuity, with its last revision and recovery baseline."""

    def __init__(
        self, reason: str, last_revision: Revision, baseline: Frame | None
    ) -> None:
        self.reason, self.last_revision, self.baseline = reason, last_revision, baseline
        super().__init__(reason)


class BackendError(VtError):
    """The native backend failed during an operation on an owned session."""

    def __init__(self, backend: str, operation: str, capture: Capture) -> None:
        self.backend, self.operation, self.capture = backend, operation, capture
        super().__init__(f"{backend} {operation} failed")


class ProcessFailed(VtError):  # noqa: N818 - public contract name
    """A checked process returned a nonzero status and its completed result."""

    def __init__(self, result: Completed) -> None:
        self.result = result
        super().__init__(f"child exited with status {result.returncode}")

    @property
    def returncode(self) -> int:
        """The direct child's native exit status."""
        return self.result.returncode


class UnsupportedFeature(VtError):  # noqa: N818 - public contract name
    """The requested protocol feature or host capability is unavailable."""


class UnsafePasteError(VtError, ValueError):
    """A paste or single-line submission contains forbidden input."""


class ClosedSession(VtError):  # noqa: N818 - public contract name
    """The requested operation needs an active transport."""


class RequestExpired(VtError):  # noqa: N818 - public contract name
    """A host decision was already resolved or belongs to an earlier epoch."""


class ForeignSourceError(VtError):
    """A revision or bookmark belongs to an unrelated source."""


class ExpiredBookmark(VtError):  # noqa: N818 - public contract name
    """The originating content can no longer be identified."""


class CheckpointError(VtError):
    """A saved state is invalid, incompatible or exceeds recipient limits."""


class IncompleteRecording(VtError):  # noqa: N818 - public contract name
    """A requested replay position lies outside the retained journal."""


class ScreenMismatch(VtError, AssertionError):  # noqa: N818 - public contract name
    """The observed viewport differs from the asserted presentation."""

    def __init__(
        self,
        *args: object,
        actual: Region | None = None,
        _journal_ends: dict[int, int | None] | None = None,
    ) -> None:
        super().__init__(*args)
        self.actual = actual
        self._journal_ends = _journal_ends or {}


__all__ = [
    "BackendError",
    "CheckpointError",
    "ClosedSession",
    "EndOfStream",
    "ExpiredBookmark",
    "ForeignSourceError",
    "IncompleteRecording",
    "LimitExceeded",
    "ObservationGap",
    "ProcessFailed",
    "ProtocolError",
    "RequestExpired",
    "RunTimeout",
    "ScreenMismatch",
    "UnsafePasteError",
    "UnsupportedFeature",
    "VtError",
    "WaitTimeout",
]
