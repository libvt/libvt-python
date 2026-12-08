"""Errors raised at protocol, observation, host and transport boundaries."""

from __future__ import annotations

import typing as t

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
            state["condition"] = None
        return _restore_error, (type(self), self.args), state


class ProtocolError(VtError):
    """A strict protocol violation with category and wire offset."""

    def __init__(self, family: str, detail: str, offset: int | None = None) -> None:
        self.family, self.detail, self.offset = family, detail, offset
        super().__init__(f"{family} at byte {offset}: {detail}")


class LimitExceeded(ProtocolError):  # noqa: N818 - public contract name
    """A configured budget was exhausted."""


class _WaitError(VtError):
    def __init__(
        self, message: str, phase: str, frame: Frame, capture: Capture | None
    ) -> None:
        self.phase, self.frame, self.capture = phase, frame, capture
        self.condition: Condition | None = None
        self.parser_state: str | None = None
        self.recent_bytes = capture.raw_tail[-256:] if capture else b""
        self.eof = bool(capture and capture.eof)
        # The retained frame is complete; an exception headline fits one line.
        rows = (
            "".join(text[:120] for _, _, text in row._glyphs(120)).rstrip()
            for row in frame.grid[:3]
        )
        excerpt = repr("\n".join(rows).rstrip("\n")[:160])
        if len(excerpt) > 240:
            excerpt = excerpt[:239] + "…"
        super().__init__(f"{message} during {phase} ({excerpt})")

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
        state.pop("condition", None)
        for key, value in copy.deepcopy(state, memo).items():
            setattr(result, key, value)
        result.condition = self.condition
        return result


class WaitTimeout(_WaitError, TimeoutError):  # noqa: N818 - public contract name
    """A deadline expired with the most recent frame or capture attached."""

    def __init__(
        self, phase: str, frame: Frame, capture: Capture | None = None
    ) -> None:
        super().__init__("timed out", phase, frame, capture)


class RunTimeout(WaitTimeout):
    """One native command exceeded its deadline and released its owned resources.

    The final capture describes the output channel. The return code is the
    direct child's status after cleanup, when the operating system supplied it.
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
        super().__init__(phase, capture.frame, capture)
        self.command = command
        self.timeout = timeout
        self.returncode = returncode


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
