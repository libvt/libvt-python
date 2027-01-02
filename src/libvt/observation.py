"""Independent bounded subscriptions and per-view drawing baselines."""

from __future__ import annotations

import collections
import contextlib
import dataclasses
import itertools
import math
import re
import threading
import time
import typing as t
from collections import abc
from dataclasses import dataclass

from .config import _DEFAULT_CONFIG, _count
from .errors import (
    EndOfStream,
    ExpiredBookmark,
    ForeignSourceError,
    ObservationGap,
    WaitTimeout,
)
from .frame import (
    Changes,
    Frame,
    FrameSource,
    Match,
    Position,
    Revision,
    Row,
    Span,
    _SourceScope,
    changes,
)

if t.TYPE_CHECKING:
    from weakref import ReferenceType

    from .terminal import Terminal

_VIEW_IDS = itertools.count(1)

type Condition = str | re.Pattern[str] | abc.Callable[[Frame], bool]
type _WaitStart = t.Literal["current", "next", "appearance"]

_ROW_POINTER = 8


def _duration(value: float | None, name: str = "timeout") -> float | None:
    """Accept finite monotonic seconds or an unlimited wait."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"{name} must be finite nonnegative seconds or None"
        raise ValueError(msg)  # noqa: TRY004 - invalid timeout values share one error
    try:
        length = float(value)
    except OverflowError as exc:
        msg = f"{name} exceeds the monotonic clock range"
        raise ValueError(msg) from exc
    if length < 0 or not math.isfinite(length):
        msg = f"{name} must be finite nonnegative seconds or None"
        raise ValueError(msg)
    return length


def _wait_condition(
    condition: threading.Condition,
    ready: abc.Callable[[], object],
    timeout: float | None,
) -> bool:
    limit = _duration(timeout)
    if limit is None or limit <= threading.TIMEOUT_MAX:
        return bool(condition.wait_for(ready, limit))
    end = time.monotonic() + limit
    while not condition.wait_for(ready, min(limit, threading.TIMEOUT_MAX)):
        limit = end - time.monotonic()
        if limit <= 0:
            return False
    return True


def _deadline(seconds: float | None) -> float | None:
    timeout = _duration(seconds)
    return None if timeout is None else time.monotonic() + timeout


def _validate_condition(condition: Condition) -> None:
    if isinstance(condition, str):
        if not condition:
            msg = "empty search"
            raise ValueError(msg)
    elif isinstance(condition, re.Pattern):
        pattern: object = condition.pattern
        if isinstance(pattern, bytes):
            msg = "regex condition must be a str pattern"
            raise TypeError(msg)


def matches(frame: Frame, condition: Condition) -> bool:
    """Test a viewport using literal text, a regex pattern, or a predicate."""
    if isinstance(condition, str):
        return bool(frame.find(condition))
    if isinstance(condition, re.Pattern):
        pattern: object = condition.pattern
        if isinstance(pattern, bytes):
            msg = "regex condition must be a str pattern"
            raise TypeError(msg)
        return condition.search(frame.logical_text) is not None
    return condition(frame)


def frame_bytes(frame: Frame, history_bytes: int | None = None) -> int:
    """Charge a publication's stored rows and variable-length metadata."""
    if frame._byte_charge >= 0:
        return frame._byte_charge

    def text_bytes(*values: str | None) -> int:
        return sum(len(value.encode()) for value in values if value)

    if history_bytes is None:
        history_bytes = sum(row._retained_bytes for row in frame.history)
    size = 64 + history_bytes
    size += sum(row._retained_bytes for row in frame.grid)
    size += text_bytes(frame.title, frame.icon_title, frame.window_name)
    if frame.cwd:
        size += len(frame.cwd.raw) + text_bytes(
            frame.cwd.family, frame.cwd.spelling, frame.cwd.authority
        )
    size += 32 * len(frame.prompt_zones)
    seen = set()
    for command in (
        *frame.shell.commands,
        frame.shell.current,
        frame.shell.last_finished,
    ):
        if command is not None and id(command) not in seen:
            seen.add(id(command))
            size += 32 + text_bytes(command.text, command.output.text)
    for key, status in frame.statuses.entries:
        size += 32 + text_bytes(
            key, status.title, status.message, status.app, status.effective_app
        )
    for placement in frame.graphics:
        size += 96 + ((placement.visible_mask or 0).bit_length() + 7) // 8
    size += text_bytes(*frame.fidelity.unavailable)
    if frame.appearance.theme.palette != _DEFAULT_CONFIG.theme.palette:
        size += 3 * len(frame.appearance.theme.palette)
    object.__setattr__(frame, "_byte_charge", size)
    return size


class Publications:
    """Publish immutable frames to independent, bounded subscribers."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.condition = threading.Condition(self.lock)
        self.listeners: set[Observer] = set()
        self.callback_thread: int | None = None
        self._latest: Frame | None = None
        self.baselines: dict[Revision, Frame] = {}
        self._charges: collections.OrderedDict[Revision, int] = (
            collections.OrderedDict()
        )
        self._recent_bytes = 0
        self._archive: tuple[Revision, int, tuple[int, int], int] | None = None
        self.ended = False
        self.failure: BaseException | None = None

    def guard(self) -> None:
        """Refuse to block the thread that produces the next publication."""
        if self.callback_thread == threading.get_ident():
            msg = "blocking session operation in event callback"
            raise RuntimeError(msg)

    def remember(self, frame: Frame) -> Frame:
        """Keep a reader's comparison frame within the publication window."""
        if frame.revision in self._charges:
            self.baselines[frame.revision] = frame
        return frame

    def _scrolled_in(self, frame: Frame) -> int | None:
        """Count new archive rows, or return None when the archive was replaced."""
        if frame.buffer_kind != "primary":
            return 0
        before = self._archive
        rev = frame.revision
        self._archive = rev, frame.cols, frame._last_clear, frame._scrolled
        if before is None:
            return None
        previous, cols, clear, top = before
        if (
            not rev._same_source(previous)
            or rev.epoch != previous.epoch
            or cols != frame.cols
        ):
            return None
        if clear != frame._last_clear:
            top = frame._last_clear[1]
        since = frame._scrolled - top
        return None if since < 0 else since

    def _offered(
        self, frame: Frame, size: int, history_bytes: int | None = None
    ) -> int:
        """Charge the full viewport, metadata and additions to the archive."""
        scrolled_in = self._scrolled_in(frame)
        if self.ended or not self.listeners:
            return 0
        _, archived = frame._row_counts
        new = archived if scrolled_in is None else min(scrolled_in, archived)
        shared = frame._shared_history_bytes(new, history_bytes)
        return size - shared + (_ROW_POINTER * archived if new else 0)

    def _trim(self) -> None:
        while len(self._charges) > 64 or (
            len(self._charges) > 1 and self._recent_bytes > 16 * 1024 * 1024
        ):
            revision, charge = self._charges.popitem(last=False)
            self._recent_bytes -= charge
            self.baselines.pop(revision, None)

    def catch_up(
        self, entries: abc.Iterable[tuple[Revision, int]], latest: Frame
    ) -> None:
        """Account for publications an optional engine sealed with nobody listening."""
        with self.condition:
            for revision, size in entries:
                self._charges[revision] = size
                self._recent_bytes += size
                self._trim()
            self._scrolled_in(latest)
            self._latest = latest
            self.condition.notify_all()

    def publish(self, frame: Frame, *, history_bytes: int | None = None) -> None:
        """Account for the new revision and deliver it to continuous subscribers."""
        with self.condition:
            size = frame_bytes(frame, history_bytes)
            self._charges[frame.revision] = size
            self._recent_bytes += size
            self._trim()
            self._latest = frame
            added = self._offered(frame, size, history_bytes)
            if not self.ended:
                for watcher in tuple(self.listeners):
                    watcher._offer(frame, added)
            self.condition.notify_all()

    def publish_sealed(self, frame: Frame, size: int) -> None:
        """Publish a frame whose charge is known; the caller holds ``lock``."""
        self._charges[frame.revision] = size
        self._recent_bytes += size
        self._trim()
        self._latest = frame
        added = self._offered(frame, size)
        if not self.ended:
            for watcher in tuple(self.listeners):
                watcher._offer(frame, added)
        self.condition.notify_all()

    def finish(self, error: BaseException | None = None) -> None:
        """Wake readers at the end of the stream or after a source failure."""
        with self.condition:
            self.ended = True
            self.failure = error
            for watcher in self.listeners:
                watcher._notify()
            self.condition.notify_all()

    def gap(self, reason: str, baseline: Frame | None) -> None:
        """End active intervals after an upstream discontinuity."""
        with self.condition:
            for w in tuple(self.listeners):
                w._gap(reason, baseline)
            self.condition.notify_all()

    def observe(
        self,
        source: FrameSource | None = None,
        *,
        capacity: int = 64,
        max_bytes: int = 8_388_608,
        _coalesce: bool = False,
    ) -> Observer:
        """Atomically acquire the current publication and register a reader.

        Raises ``RuntimeError`` when called before an initial frame is
        published.
        """
        capacity = _count(capacity, "capacity", positive=True)
        max_bytes = _count(max_bytes, "max_bytes", positive=True)
        with self.condition:
            initial = self._latest if source is None else source.frame
            if initial is None:
                msg = "publish an initial frame before subscribing"
                raise RuntimeError(msg)
            watcher = Observer(
                self, self.remember(initial), capacity, max_bytes, coalesce=_coalesce
            )
            self.listeners.add(watcher)
            return watcher


class _Scan:
    """The two newest publications one wait has read."""

    __slots__ = ("before", "newest")

    def __init__(self, before: Frame) -> None:
        self.before = before
        self.newest: Frame | None = None


class Observer:
    """An ordered cursor over one continuous publication interval."""

    def __init__(
        self,
        hub: Publications,
        initial: Frame,
        capacity: int,
        budget: int,
        *,
        coalesce: bool = False,
    ) -> None:
        self.initial = self.last = initial
        self._hub = hub
        self._source: ReferenceType[Terminal] | None = None
        self._capacity = capacity
        self._budget = budget
        self._coalesce = coalesce
        self._current_unread = True
        self._bytes = 0
        self._queue: collections.deque[tuple[Frame, int]] = collections.deque()
        self._held: Frame | None = None
        self._lost: ObservationGap | None = None
        self._closed = False
        self._wakes: list[abc.Callable[[], None]] = []
        self._acknowledge: abc.Callable[[], None] | None = None
        # Weak like _source: an observer does not own the session it reads.
        self._child_state: (
            abc.Callable[[], abc.Callable[[], str | None] | None] | None
        ) = None
        self._evaluating = False

    def _notify(self) -> None:
        wakes, self._wakes = self._wakes, []
        for wake in wakes:
            wake()

    def _gap(self, reason: str, baseline: Frame | None) -> None:
        if baseline is not None:
            self._hub.remember(baseline)
        self._lost = ObservationGap(reason, self.last.revision, baseline)
        self._queue.clear()
        self._held = None
        self._bytes = 0
        self._hub.listeners.discard(self)
        self._notify()

    def _offer(self, frame: Frame, size: int) -> None:
        # A session pauses the producer for its active waits. Give each wait
        # its turn at the current frame even when reflow rebuilt a large archive.
        if self._acknowledge is not None and not self._queue:
            size = 0
        if self._coalesce:
            while self._queue and (
                len(self._queue) >= self._capacity or self._bytes + size > self._budget
            ):
                _, evicted = self._queue.popleft()
                self._bytes -= evicted
            if size > self._budget and not self._queue:
                size = self._budget
            self._queue.append((frame, size))
            self._bytes += size
            self._notify()
            return
        if len(self._queue) >= self._capacity or self._bytes + size > self._budget:
            self._gap("observer publication budget exceeded", frame)
        else:
            self._queue.append((frame, size))
            self._bytes += size
            self._notify()

    def close(self) -> None:
        """Release queued frames and wake a blocked reader."""
        with self._hub.condition:
            self._queue.clear()
            self._held = None
            self._finish()

    def _finish(self) -> None:
        """End this subscription after any already-published frames are read."""
        with self._hub.condition:
            self._hub.listeners.discard(self)
            self._closed = True
            self._notify()
            self._hub.condition.notify_all()

    def __enter__(self) -> t.Self:
        """Acquire this observation interval as a context manager."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close the subscription at context exit."""
        self.close()

    def __iter__(self) -> Observer:
        """Iterate publications after the initial frame."""
        return self

    def __next__(self) -> Frame:
        """Wait for the next continuous publication or the end of the stream."""
        try:
            return self._next(None)
        except EndOfStream:
            raise StopIteration from None

    def _next(self, timeout: float | None, scan: _Scan | None = None) -> Frame:
        self._hub.guard()
        timed_out: WaitTimeout | None = None
        with self._hub.condition:
            if not _wait_condition(
                self._hub.condition,
                lambda: (
                    self._lost
                    or self._closed
                    or self._held is not None
                    or self._queue
                    or self._hub.ended
                ),
                timeout,
            ):
                timed_out = self._wait_error(WaitTimeout, describe=False)
            else:
                ready = self._poll(scan=scan)
                assert ready is not None
                return ready
        self._attach_child_state(timed_out)
        raise timed_out

    def _poll(
        self, wake: abc.Callable[[], None] | None = None, scan: _Scan | None = None
    ) -> Frame | None:
        with self._hub.condition:
            if self._lost:
                raise self._lost
            frame, self._held = self._held, None
            if frame is None and self._queue:
                frame, size = self._queue.popleft()
                self._bytes -= size
            if frame is not None:
                if scan is not None:
                    scan.before, scan.newest = self.last, frame
                self.last = frame
                self._current_unread = False
                self._evaluating = self._acknowledge is not None
                return self._hub.remember(frame)
            if self._hub.failure:
                raise self._hub.failure
            if self._closed or self._hub.ended:
                self._current_unread = False
                raise self._wait_error(EndOfStream)
            if wake is not None and wake not in self._wakes:
                self._wakes.append(wake)
            return None

    def _attach_child_state(self, error: WaitTimeout) -> None:
        if self._child_state is None:
            return
        describe = self._child_state()
        if describe is not None:
            error._set_child_state(describe())

    def _wait_error[E: WaitTimeout | EndOfStream](
        self, kind: type[E], *, describe: bool = True
    ) -> E:
        error = kind("observation", self.last)
        source = self._source() if self._source is not None else None
        if source is not None and source._pubs is self._hub:
            error.parser_state = source.parser_state
        if describe and isinstance(error, WaitTimeout):
            self._attach_child_state(error)
        return error

    def _unlisten(self, wake: abc.Callable[[], None]) -> None:
        with self._hub.condition:
            if wake in self._wakes:
                self._wakes.remove(wake)

    def _matches(self, frame: Frame, condition: Condition) -> bool:
        try:
            return matches(frame, condition)
        finally:
            if self._acknowledge is not None:
                with self._hub.condition:
                    self._evaluating = False
                    caught_up = not self._queue and self._held is None
                if caught_up:
                    self._acknowledge()

    def _initial_match(self, condition: Condition, start: _WaitStart) -> bool:
        self._hub.guard()
        if self._lost:
            raise self._lost
        _validate_condition(condition)
        return start != "next" and matches(self.last, condition)

    @contextlib.contextmanager
    def _scanning(self, *, preserve: bool) -> abc.Generator[_Scan | None, None, None]:
        """Track what a wait reads, and give back the newest publication if it raises.

        A current-state session wait keeps nothing: its observer closes after.
        """
        scan = _Scan(self.last) if preserve else None
        try:
            yield scan
        except BaseException:
            if scan is not None:
                self._give_back(scan)
            raise

    def _give_back(self, scan: _Scan) -> None:
        """Offer the newest publication a failed wait read to the next read first.

        It counts against neither ``capacity`` nor ``max_bytes``, so a retry loop
        cannot end its own observer. The older publications the wait read stay
        consumed. Nothing is given back after another reader took a later one.
        """
        newest = scan.newest
        if newest is None:
            return
        with self._hub.condition:
            if (
                self._lost
                or self._closed
                or self._held is not None
                or self.last is not newest
            ):
                return
            self._held = newest
            self.last = scan.before
            self._notify()
            self._hub.condition.notify_all()

    def _wait(
        self,
        condition: Condition,
        timeout: float | None,
        start: _WaitStart,
        *,
        preserve: bool = False,
    ) -> Frame:
        deadline = _deadline(timeout)
        previous = self._initial_match(condition, start)
        if previous and start == "current":
            self._current_unread = False
            return self.last
        if start == "next":
            self._current_unread = False
        with self._scanning(preserve=preserve) as scan:
            while True:
                try:
                    frame = self._next(
                        None
                        if deadline is None
                        else max(0.0, deadline - time.monotonic()),
                        scan,
                    )
                except (WaitTimeout, EndOfStream) as error:
                    error._awaiting(
                        condition,
                        timeout,
                        appearance=start == "appearance",
                        next_only=start == "next",
                    )
                    raise
                hit = self._matches(frame, condition)
                if hit and (start != "appearance" or not previous):
                    return frame
                previous = hit

    def wait_for(self, condition: Condition, *, timeout: float | None = 2) -> Frame:
        """Consume through the first matching frame, including an unread initial frame.

        A wait that raises, whether by timeout, end of stream, an error in the
        predicate or cancellation, gives back the newest publication it read. The
        next read starts from that frame, the one on screen now, and the older
        publications the wait read stay consumed. A closed or gapped observer
        gives nothing back.
        """
        start: _WaitStart = "current" if self._current_unread else "next"
        return self._wait(condition, timeout, start, preserve=True)

    def wait_for_next(
        self, condition: Condition, *, timeout: float | None = 2
    ) -> Frame:
        """Consume subsequent publications through the first matching frame.

        Unlike :meth:`wait_for`, this ignores an unread initial frame and waits
        strictly for subsequent publications. A wait that raises gives back its
        newest subsequently read publication as :meth:`wait_for` does.
        """
        return self._wait(condition, timeout, "next", preserve=True)

    def wait_for_appearance(
        self, condition: Condition, *, timeout: float | None = 2
    ) -> Frame:
        """Consume through a false-to-true transition for the predicate.

        A wait that raises gives back its newest publication as :meth:`wait_for`
        does. The next wait compares that frame with the one before it, so a change
        at that frame still counts as an appearance.
        """
        return self._wait(condition, timeout, "appearance", preserve=True)


@dataclass(frozen=True, slots=True)
class Bookmark:
    """A retained content location scoped to its source, epoch and buffer."""

    source: int
    epoch: int
    line: int
    col: int
    buffer: str
    _scope: _SourceScope | None = dataclasses.field(
        default=None, repr=False, kw_only=True
    )
    _origin: int = dataclasses.field(default=0, repr=False, kw_only=True)

    def _find(self, rows: tuple[Row, ...]) -> Position | None:
        for i, row in enumerate(rows):
            if self._origin:
                for col, cell in enumerate(row):
                    if cell.width and cell._origin == self._origin:
                        return Position(i, col)
            elif self.line == row.identity and self.col < len(row):
                return Position(i, self.col)
        return None


@dataclass(frozen=True, slots=True)
class Visible:
    """A bookmark inside this view's viewport."""

    position: Position


@dataclass(frozen=True, slots=True)
class Offscreen:
    """The source retains the bookmark outside this view's viewport."""


@dataclass(frozen=True, slots=True)
class Expired:
    """The source can no longer locate the bookmarked content."""


class View:
    """A reader's scroll position, selection and adjacent rows for painting."""

    def __init__(
        self,
        source: FrameSource,
        *,
        overscan: int = 0,
        _buffers: abc.Callable[[], tuple[Frame, tuple[Row, ...]]] | None = None,
    ) -> None:
        self.source = source
        self._view_id = next(_VIEW_IDS)
        self._buffers = _buffers
        self._anchor: Bookmark | None = None
        self.overscan = overscan
        self._ends: tuple[Bookmark, bool, Bookmark, bool] | None = None
        self._revision = 0
        self._cache: collections.OrderedDict[
            Revision, tuple[Frame, tuple[Span, ...]]
        ] = collections.OrderedDict()
        self._previous = None

    @property
    def frame(self) -> Frame:
        """Capture the viewport at this view's current scroll position."""
        return self._project(self.source.frame)

    def _project(self, current: Frame) -> Frame:
        key = (current.revision, self._anchor, self._ends)
        if self._previous == key:
            return next(reversed(self._cache.values()))[0]
        rows = current.history + current.grid
        start = len(current.history)
        mark = self._anchor
        if (
            mark
            and mark._scope is current.revision._scope
            and mark.source == current.revision.source
            and mark.epoch == current.revision.epoch
            and mark.buffer == current.buffer_kind
        ):
            location = mark._find(rows)
            start = min(start, location.row if location else 0)
        viewport = current.viewport(len(current.history) - start)
        self._revision += 1
        rev = dataclasses.replace(
            current.revision, serial=self._revision, view=self._view_id
        )
        result = dataclasses.replace(
            current,
            grid=viewport.grid,
            history=rows[:start],
            cursor=viewport.cursor,
            _source_grid=viewport._source_grid,
            _source_at=viewport._source_at,
            _history_start=viewport._history_start,
            _source_revision=current._source_revision or current.revision,
            revision=rev,
            _scrolled=current.evicted_total + start,
        )
        spans: tuple[Span, ...] = ()
        bounds = self._selection_bounds(current, rows)
        if bounds is not None:
            first, last = bounds
            spans = tuple(
                Span(
                    y - start,
                    first.col if y == first.row else 0,
                    last.col if y == last.row else current.cols,
                )
                for y in range(
                    max(first.row, start), min(last.row + 1, start + current.rows)
                )
                if (first.col if y == first.row else 0)
                < (last.col if y == last.row else current.cols)
            )
        self._cache[rev] = result, spans
        if len(self._cache) > 64:
            self._cache.popitem(last=False)
        self._previous = key
        return result

    def scroll(self, rows: int) -> None:
        """Scroll the view vertically across retained output.

        Positive ``rows`` move up into older scrollback history; negative
        ``rows`` move down toward the live viewport.
        """
        f = self.source.frame
        retained = f.history + f.grid
        first = self._project(f).grid[0].identity
        idx = next(
            (i for i, r in enumerate(retained) if r.identity == first), len(f.history)
        )
        start = max(0, min(len(f.history), idx - rows))
        self._anchor = None
        if start < len(f.history):
            row = retained[start]
            col = next((i for i, c in enumerate(row) if c._origin and c.width), 0)
            self._anchor = Bookmark(
                f.revision.source,
                f.revision.epoch,
                row.identity,
                col,
                f.buffer_kind,
                _origin=row[col]._origin,
                _scope=f.revision._scope,
            )

    def scroll_up(self, rows: int) -> None:
        """Move ``rows`` older lines into view."""
        self.scroll(_count(rows, "rows"))

    def scroll_down(self, rows: int) -> None:
        """Move ``rows`` newer lines toward the live viewport."""
        self.scroll(-_count(rows, "rows"))

    def follow(self) -> None:
        """Return the viewport to the live publication."""
        self._anchor = None

    @property
    def overscan(self) -> int:
        """Maximum rows to sample above and below this view."""
        return self._overscan

    @overscan.setter
    def overscan(self, count: int) -> None:
        self._overscan = _count(count, "overscan")

    @property
    def overscan_rows(self) -> tuple[tuple[Row, ...], tuple[Row, ...]]:
        """Return the available rows immediately before and after the viewport."""
        if not self._overscan:
            return (), ()
        current = self.source.frame
        start = len(self._project(current).history)
        stop = start + current.rows
        rows = current.history + current.grid
        return (
            tuple(
                r._at_width(current.cols)
                for r in rows[max(0, start - self._overscan) : start]
            ),
            tuple(
                r._at_width(current.cols) for r in rows[stop : stop + self._overscan]
            ),
        )

    def select(self, start: Position, end: Position) -> None:
        """Select a half-open viewport range, expanding intersected wide glyphs."""
        frame = self.frame
        for y, x in (start, end):
            if not (0 <= y < frame.rows and 0 <= x <= frame.cols):
                raise IndexError((y, x))
        if start == end:
            self.clear_selection()
            return
        first, last = sorted((start, end))

        def endpoint(point: Position, after: bool) -> Bookmark:
            y, x = point
            row = frame[y]
            x -= int(after)
            # A wrap spacer can also be the second column of a wide glyph.
            if x and row[x - 1].width == 2:
                x -= 1
            return Bookmark(
                frame.revision.source,
                frame.revision.epoch,
                row.identity,
                x,
                frame.buffer_kind,
                _scope=frame.revision._scope,
                _origin=row[x]._origin,
            )

        after_first, after_last = first.col == frame.cols, last.col > 0
        self._ends = (
            endpoint(first, after_first),
            after_first,
            endpoint(last, after_last),
            after_last,
        )

    def clear_selection(self) -> None:
        """Remove the highlighted range from this view."""
        self._ends = None

    def _selection_bounds(
        self, current: Frame, rows: tuple[Row, ...]
    ) -> tuple[Position, Position] | None:
        if self._ends is None:
            return None
        left, after_left, right, after_right = self._ends
        if (
            left._scope is not current.revision._scope
            or left.epoch != current.revision.epoch
            or left.buffer != current.buffer_kind
        ):
            return None
        a, b = left._find(rows), right._find(rows)
        if a is None or b is None:
            return None

        def boundary(p: Position, after: bool) -> Position:
            col = p.col + (max(1, rows[p.row][p.col].width) if after else 0)
            return Position(p.row, min(current.cols, col))

        lo, hi = sorted((boundary(a, after_left), boundary(b, after_right)))
        return lo, hi

    @property
    def selection(self) -> tuple[Span, ...]:
        """Return the visible highlight as half-open physical column spans."""
        return self._cache[self.frame.revision][1]

    @property
    def selected_text(self) -> str:
        """Copy retained selection text across soft wraps and physical line breaks."""
        current = self.source.frame
        rows = current.history + current.grid
        bounds = self._selection_bounds(current, rows)
        if bounds is None:
            return ""
        first, last = bounds
        parts: list[str] = []
        for y in range(first.row, last.row + 1):
            row = rows[y]
            lo = first.col if y == first.row else 0
            if y == last.row:
                hi = last.col
            else:
                # Gaps before a soft wrap are internal to the logical line.
                hi = min(current.cols, len(row) if row.wrapped else row.text_used)
            parts.append("".join(c.text for c in row.cells[lo:hi] if c.width))
            if y < last.row and not row.wrapped:
                parts.append("\n")
        return "".join(parts)

    def changes_since(self, revision: Revision | None = None) -> Changes:
        """Compare this view with the renderer's previous view revision."""
        f = self.frame
        previous = self._cache.get(revision) if revision else None
        damage = changes(previous[0] if previous else None, f, revision)
        highlighted = self._cache[f.revision][1]
        if previous is None or damage.full_repaint or previous[1] == highlighted:
            return damage
        old = {s.row: s for s in previous[1]}
        new = {s.row: s for s in highlighted}
        dirty = list(damage.spans)
        for y in old.keys() | new.keys():
            a, b = old.get(y), new.get(y)
            if a is None or b is None:
                dirty.extend(s for s in (a, b) if s is not None)
            elif a != b:
                edges = sorted({a.start, a.stop, b.start, b.stop})
                for lo, hi in itertools.pairwise(edges):
                    if (a.start <= lo < a.stop) != (b.start <= lo < b.stop):
                        dirty.append(Span(y, lo, hi))
        merged: list[Span] = []
        for item in sorted(dirty):
            if merged and merged[-1].row == item.row and merged[-1].stop >= item.start:
                last = merged[-1]
                merged[-1] = Span(last.row, last.start, max(last.stop, item.stop))
            else:
                merged.append(item)
        return dataclasses.replace(damage, spans=tuple(merged))

    def bookmark(self, match: Match) -> Bookmark:
        """Identify the beginning of a still-retained match."""
        current, inactive = self._read_buffers()
        if not match.revision._same_source(current.revision):
            msg = "unrelated source"
            raise ForeignSourceError(msg)
        if match.revision.epoch != current.revision.epoch or not match.spans:
            msg = "match is unavailable"
            raise ExpiredBookmark(msg)
        first = match.spans[0]
        if match._origin:
            b = Bookmark(
                match.revision.source,
                match.revision.epoch,
                0,
                match._anchor[1] if match._anchor else first.start,
                "primary" if match._origin > 0 else "alternate",
                _origin=match._origin,
                _scope=match.revision._scope,
            )
        else:
            previous = self._cache.get(match.revision)
            f = previous[0] if previous else None
            if f is None and current.revision == match.revision:
                f = current
            if f is None:
                msg = "match is unavailable"
                raise ExpiredBookmark(msg)
            b = Bookmark(
                f.revision.source,
                f.revision.epoch,
                *(match._anchor or (f.grid[first.row].identity, first.start)),
                f.buffer_kind,
                _scope=f.revision._scope,
            )
        if isinstance(self._locate(b, current, inactive), Expired):
            msg = "row was evicted"
            raise ExpiredBookmark(msg)
        return b

    def _read_buffers(self) -> tuple[Frame, tuple[Row, ...]]:
        return self._buffers() if self._buffers else (self.source.frame, ())

    def locate(self, bookmark: Bookmark) -> Visible | Offscreen | Expired:
        """Resolve a bookmark to a visible position, offscreen row or expiration."""
        return self._locate(bookmark, *self._read_buffers())

    def _locate(
        self, bookmark: Bookmark, current: Frame, inactive: tuple[Row, ...]
    ) -> Visible | Offscreen | Expired:
        f = self._project(current)
        if (
            bookmark._scope is not f.revision._scope
            or bookmark.source != f.revision.source
        ):
            msg = "unrelated source"
            raise ForeignSourceError(msg)
        if bookmark.epoch != f.revision.epoch:
            return Expired()
        if bookmark.buffer != f.buffer_kind:
            return Offscreen() if bookmark._find(inactive) is not None else Expired()
        pos = bookmark._find(f.grid)
        if pos is not None:
            return Visible(pos)
        if bookmark._find(current.retained.grid) is not None:
            return Offscreen()
        return Expired()


__all__ = [
    "Bookmark",
    "Condition",
    "Expired",
    "Observer",
    "Offscreen",
    "Publications",
    "View",
    "Visible",
    "frame_bytes",
    "matches",
]
