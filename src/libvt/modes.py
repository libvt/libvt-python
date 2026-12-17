"""ECMA and DEC mode identifiers."""

from __future__ import annotations

import enum
import typing as t
from collections import abc

__all__ = ["AnsiMode", "DecMode", "ModeSet"]


class DecMode(enum.IntEnum):
    """Recognized private mode numbers used by DECSET, DECRST and DECRQM."""

    APPLICATION_CURSOR = 1
    COLUMN = 3
    REVERSE_SCREEN = 5
    ORIGIN = 6
    AUTOWRAP = 7
    AUTO_REPEAT = 8
    X10_MOUSE = 9
    SHOW_CURSOR = 25
    ALLOW_80_132 = 40
    REVERSE_WRAP = 45
    ALT_SCREEN = 47
    APPLICATION_KEYPAD = 66
    BACKARROW = 67
    LEFT_RIGHT_MARGINS = 69
    SIXEL_DISPLAY = 80
    PRESERVE_ON_COLUMN_CHANGE = 95
    MOUSE_BUTTON = 1000
    BUTTON_MOTION = 1002
    ANY_MOTION = 1003
    FOCUS = 1004
    UTF8_MOUSE = 1005
    SGR_MOUSE = 1006
    ALTERNATE_SCROLL = 1007
    URXVT_MOUSE = 1015
    PIXEL_MOUSE = 1016
    ALT_CLEAR = 1047
    SAVE_CURSOR = 1048
    ALT_SAVE = 1049
    BRACKETED_PASTE = 2004
    SYNC_OUTPUT = 2026
    GRAPHEME_CLUSTERING = 2027
    COLOR_SCHEME_UPDATES = 2031
    RESIZE_UPDATES = 2048


class AnsiMode(enum.IntEnum):
    """Recognized standard modes for insertion and newline handling."""

    INSERT = 4
    NEWLINE = 20


_ANSI_OFFSET = 10_000
_ANSI_INSERT = _ANSI_OFFSET + int(AnsiMode.INSERT)
_ANSI_NEWLINE = _ANSI_OFFSET + int(AnsiMode.NEWLINE)


def _normalize_mode(item: int) -> int:
    if isinstance(item, AnsiMode):
        return _ANSI_OFFSET + int(item)
    return int(item)


def _normalize_item[S](item: S) -> S | int:
    if isinstance(item, AnsiMode):
        return _ANSI_OFFSET + int(item)
    return item


def _normalize_operand[S](other: abc.Set[S]) -> frozenset[S | int]:
    if isinstance(other, ModeSet):
        return t.cast("frozenset[S | int]", other)
    if any(isinstance(item, AnsiMode) for item in other):
        return frozenset(_normalize_item(item) for item in other)
    return other if isinstance(other, frozenset) else frozenset(other)


def _normalize_iterable[S](other: abc.Iterable[S]) -> abc.Iterable[S | int]:
    if isinstance(other, ModeSet):
        return t.cast("abc.Iterable[S | int]", other)
    return (_normalize_item(item) for item in other)


class ModeSet(frozenset[int]):
    """Immutable set of active DEC and ANSI terminal modes.

    ANSI standard modes are stored with the ``10000`` wire offset so they never
    collide with DEC private mode numbers (for example ``AnsiMode.INSERT`` and
    DEC mode 4). Membership checks and set operations normalize ``AnsiMode``
    members automatically.
    """

    __slots__ = ()

    def __new__(cls, iterable: abc.Iterable[int] = ()) -> t.Self:
        """Normalize ``AnsiMode`` entries while keeping O(1) pass-through."""
        if type(iterable) is ModeSet and cls is ModeSet:
            return t.cast("t.Self", iterable)
        return super().__new__(cls, (_normalize_mode(item) for item in iterable))

    def copy(self) -> t.Self:
        """Return this immutable :class:`ModeSet` instance."""
        return self

    def __contains__(self, item: object) -> bool:
        """Return whether a DEC mode, wire code or ``AnsiMode`` is active."""
        if isinstance(item, AnsiMode):
            return super().__contains__(_ANSI_OFFSET + int(item))
        return super().__contains__(item)

    def issubset(self, other: abc.Iterable[object]) -> bool:
        """Return whether every mode in this set is present in ``other``."""
        return super().issubset(_normalize_iterable(other))

    def issuperset(self, other: abc.Iterable[object]) -> bool:
        """Return whether this set contains every mode in ``other``."""
        return super().issuperset(_normalize_iterable(other))

    def isdisjoint(self, other: abc.Iterable[object]) -> bool:
        """Return whether this set shares no modes with ``other``."""
        return super().isdisjoint(_normalize_iterable(other))

    @t.overload
    def union(self, *others: abc.Iterable[int]) -> ModeSet: ...

    @t.overload
    def union[S](self, *others: abc.Iterable[S]) -> frozenset[int | S]: ...

    def union[S](self, *others: abc.Iterable[S]) -> ModeSet | frozenset[int | S]:
        """Return a new mode set combining this set with ``others``."""
        raw = frozenset(self).union(*(_normalize_iterable(o) for o in others))
        if all(isinstance(item, int) for item in raw):
            return ModeSet(item for item in raw if isinstance(item, int))
        return raw

    def intersection(self, *others: abc.Iterable[object]) -> ModeSet:
        """Return a new :class:`ModeSet` of modes common to all sets."""
        raw = super().intersection(*(_normalize_iterable(other) for other in others))
        return ModeSet(item for item in raw if isinstance(item, int))

    def difference(self, *others: abc.Iterable[object]) -> ModeSet:
        """Return a new :class:`ModeSet` with modes in ``others`` removed."""
        return ModeSet(
            super().difference(*(_normalize_iterable(other) for other in others))
        )

    @t.overload
    def symmetric_difference(self, other: abc.Iterable[int]) -> ModeSet: ...

    @t.overload
    def symmetric_difference[S](self, other: abc.Iterable[S]) -> frozenset[int | S]: ...

    def symmetric_difference[S](
        self, other: abc.Iterable[S]
    ) -> ModeSet | frozenset[int | S]:
        """Return a new mode set of modes in exactly one set."""
        raw = frozenset(self).symmetric_difference(_normalize_iterable(other))
        if all(isinstance(item, int) for item in raw):
            return ModeSet(item for item in raw if isinstance(item, int))
        return raw

    @t.overload
    def __or__(self, value: abc.Set[int], /) -> ModeSet: ...

    @t.overload
    def __or__[S](self, value: abc.Set[S], /) -> frozenset[int | S]: ...

    def __or__[S](self, value: abc.Set[S], /) -> ModeSet | frozenset[int | S]:
        """Return the union of this mode set and ``value``."""
        if not isinstance(value, abc.Set):
            return NotImplemented
        raw = frozenset(self).union(_normalize_operand(value))
        if all(isinstance(item, int) for item in raw):
            return ModeSet(item for item in raw if isinstance(item, int))
        return raw

    @t.overload
    def __ror__[S](self, value: set[S], /) -> set[int | S]: ...

    @t.overload
    def __ror__(self, value: frozenset[int], /) -> ModeSet: ...

    @t.overload
    def __ror__[S](self, value: frozenset[S], /) -> frozenset[int | S]: ...

    def __ror__[S](
        self, value: set[S] | frozenset[S], /
    ) -> set[int | S] | frozenset[int | S]:
        """Return the union when a ``frozenset`` appears on the left."""
        if not isinstance(value, abc.Set):
            return NotImplemented
        raw = self.__or__(value)
        if isinstance(value, set):
            return set(raw)
        return raw

    def __and__(self, value: abc.Set[object], /) -> ModeSet:
        """Return modes active in both this set and ``value``."""
        if not isinstance(value, abc.Set):
            return NotImplemented
        raw = frozenset(self).intersection(_normalize_operand(value))
        return ModeSet(item for item in raw if isinstance(item, int))

    @t.overload
    def __rand__[S](self, value: set[S], /) -> set[S]: ...

    @t.overload
    def __rand__(self, value: frozenset[int], /) -> ModeSet: ...

    @t.overload
    def __rand__[S](self, value: frozenset[S], /) -> frozenset[S]: ...

    def __rand__[S](self, value: set[S] | frozenset[S], /) -> set[S] | frozenset[S]:
        """Return the intersection when a ``frozenset`` appears on the left."""
        if not isinstance(value, abc.Set):
            return NotImplemented
        raw = self.__and__(value)
        if isinstance(value, set):
            return t.cast("set[S]", set(raw))
        return t.cast("frozenset[S]", raw)

    def __sub__(self, value: abc.Set[object], /) -> ModeSet:
        """Return modes in this set excluding ``value``."""
        if not isinstance(value, abc.Set):
            return NotImplemented
        return ModeSet(frozenset(self).difference(_normalize_operand(value)))

    @t.overload
    def __rsub__[S](self, value: set[S], /) -> set[S]: ...

    @t.overload
    def __rsub__(self, value: frozenset[int], /) -> ModeSet: ...

    @t.overload
    def __rsub__[S](self, value: frozenset[S], /) -> frozenset[S]: ...

    def __rsub__[S](self, value: set[S] | frozenset[S], /) -> set[S] | frozenset[S]:
        """Return ``value`` with modes in this set removed."""
        if not isinstance(value, abc.Set):
            return NotImplemented
        if isinstance(value, set):
            return t.cast("set[S]", set(_normalize_operand(value) - frozenset(self)))
        diff = _normalize_operand(value) - frozenset(self)
        if all(isinstance(item, int) for item in diff):
            return t.cast(
                "frozenset[S]",
                ModeSet(item for item in diff if isinstance(item, int)),
            )
        return t.cast("frozenset[S]", diff)

    @t.overload
    def __xor__(self, value: abc.Set[int], /) -> ModeSet: ...

    @t.overload
    def __xor__[S](self, value: abc.Set[S], /) -> frozenset[int | S]: ...

    def __xor__[S](self, value: abc.Set[S], /) -> ModeSet | frozenset[int | S]:
        """Return modes present in either this set or ``value``, not both."""
        if not isinstance(value, abc.Set):
            return NotImplemented
        raw = frozenset(self).symmetric_difference(_normalize_operand(value))
        if all(isinstance(item, int) for item in raw):
            return ModeSet(item for item in raw if isinstance(item, int))
        return raw

    @t.overload
    def __rxor__[S](self, value: set[S], /) -> set[int | S]: ...

    @t.overload
    def __rxor__(self, value: frozenset[int], /) -> ModeSet: ...

    @t.overload
    def __rxor__[S](self, value: frozenset[S], /) -> frozenset[int | S]: ...

    def __rxor__[S](
        self, value: set[S] | frozenset[S], /
    ) -> set[int | S] | frozenset[int | S]:
        """Return the symmetric difference when a ``frozenset`` is on the left."""
        if not isinstance(value, abc.Set):
            return NotImplemented
        raw = self.__xor__(value)
        if isinstance(value, set):
            return set(raw)
        return raw

    def __le__(self, value: abc.Set[object], /) -> bool:
        """Return whether every mode in this set is present in ``value``."""
        if not isinstance(value, abc.Set):
            return NotImplemented
        return self.issubset(value)

    def __ge__(self, value: abc.Set[object], /) -> bool:
        """Return whether this set contains every mode in ``value``."""
        if not isinstance(value, abc.Set):
            return NotImplemented
        return self.issuperset(value)

    def __lt__(self, value: abc.Set[object], /) -> bool:
        """Return whether this set is a proper subset of ``value``."""
        if not isinstance(value, abc.Set):
            return NotImplemented
        normalized = _normalize_operand(value)
        return self.issubset(normalized) and len(self) < len(normalized)

    def __gt__(self, value: abc.Set[object], /) -> bool:
        """Return whether this set is a proper superset of ``value``."""
        if not isinstance(value, abc.Set):
            return NotImplemented
        normalized = _normalize_operand(value)
        return self.issuperset(normalized) and len(self) > len(normalized)


# Frame.modes and checkpoints use 10000 + the standard mode number.
_WIRE_MODES = {
    "": {int(mode): _ANSI_OFFSET + mode for mode in AnsiMode},
    "?": {int(mode): int(mode) for mode in DecMode},
}
