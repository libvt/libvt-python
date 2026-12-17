"""Serialize terminal captures and their paths in an Amber collection."""

from __future__ import annotations

import functools
import inspect
import json
import keyword
import math
import sys
import types
import typing as t
from collections import abc

from syrupy.extensions.amber import AmberSnapshotExtension
from syrupy.terminal import received_style, snapshot_style

from .._presentation import MaskSpec, ScrubberSpec, _Rule, compile_masks, compile_rules
from .._visual_diff import _canonical_golden_gaps, format_vt_diff_lines
from ..frame import Region
from ..testing import Golden, VtScreenView, _serialize_view

if t.TYPE_CHECKING:
    from syrupy.types import PropertyFilter, PropertyMatcher, PropertyPath


class _Matcher(t.Protocol):
    def __call__(self, *, data: object, path: PropertyPath) -> object: ...


def _bind_matcher(
    callback: abc.Callable[..., object],
) -> abc.Callable[[object, PropertyPath], object]:
    """Accept a positional Syrupy callback or one using the named data and path."""
    try:
        inspect.signature(callback).bind(data=None, path=())
    except TypeError:
        return callback
    except ValueError:
        # Some extension callables expose no Python signature.
        pass
    return lambda value, location: callback(data=value, path=location)


type _Path = tuple[str, ...]
type _Sections = dict[_Path, str]
_PREFIX = "libvt-amber/1 "
_OPAQUE = "libvt-amber/text\n"


def _key(value: object) -> str | None:
    """Use a reproducible display name for an Amber mapping key."""
    if type(value) is str:
        return repr(value)
    if value is None or type(value) in (bytes, bool, int):
        return repr(value)
    if type(value) is float and math.isfinite(value):
        return repr(value)
    if type(value) in (tuple, frozenset) and isinstance(value, (tuple, frozenset)):
        members = [_key(member) for member in value]
        if any(member is None for member in members):
            return None
        parts = [member for member in members if member is not None]
        if isinstance(value, tuple):
            return "(" + ", ".join(parts) + ("," if len(parts) == 1 else "") + ")"
        return (
            "frozenset({" + ", ".join(sorted(parts)) + "})" if parts else "frozenset()"
        )
    return None


def _path(root: type, path: PropertyPath) -> _Path | None:
    names = []
    for key, child in path:
        if issubclass(root, (list, tuple)) and type(key) is int:
            label = "#" + str(key)
        elif issubclass(root, (dict, types.MappingProxyType)):
            if type(key) is str and key.isidentifier() and not keyword.iskeyword(key):
                label = key
            else:
                label = _key(key)
                if label is None:
                    return None
        else:
            return None
        names.append(label)
        root = child
    return tuple(names)


def _pack(shape: str, frames: _Sections) -> str:
    parts = [shape]
    index: list[tuple[_Path, int]] = []
    for path, value in frames.items():
        index.append((path, value.count("\n") + 1))
        parts.append(value)
    header = json.dumps([shape.count("\n") + 1, index], separators=(",", ":"))
    return _PREFIX + header + "\n" + "\n".join(parts)


def _unpack(value: str) -> tuple[str, _Sections] | None:
    if not value.startswith(_PREFIX):
        return None
    head, sep, rest = value.partition("\n")
    if not sep:
        return None
    try:
        shape_size, index = json.loads(head[len(_PREFIX) :])
    except (TypeError, ValueError, RecursionError):
        return None
    lines = rest.split("\n")
    if (
        type(shape_size) is not int
        or not 1 <= shape_size <= len(lines)
        or not isinstance(index, list)
    ):
        return None
    offset = shape_size
    frames = {}
    for item in index:
        if not isinstance(item, list) or len(item) != 2:
            return None
        path, size = item
        if (
            not isinstance(path, list)
            or not path
            or not all(type(part) is str for part in path)
        ):
            return None
        if (
            type(size) is not int
            or size < 1
            or size > len(lines) - offset
            or tuple(path) in frames
        ):
            return None
        frames[tuple(path)] = "\n".join(lines[offset : offset + size])
        offset += size
    return ("\n".join(lines[:shape_size]), frames) if offset == len(lines) else None


def _region(data: object) -> Region | None:
    if isinstance(data, Region):
        return data
    frame = getattr(data, "frame", None)
    if isinstance(frame, Region):
        return frame
    target = getattr(data, "__vt_target__", None)
    if callable(target):
        value = target()
        if (
            isinstance(value, tuple)
            and len(value) == 2
            and isinstance(value[0], Region)
        ):
            return value[0]
    capture = getattr(data, "capture_vt", None)
    if callable(capture):
        result = capture()
        frame = result if isinstance(result, Region) else getattr(result, "frame", None)
        if isinstance(frame, Region):
            return frame
    return None


class VtSnapshotExtension(AmberSnapshotExtension):
    """Compare terminal publications, frames and nested captures in display columns.

    :class:`~libvt.terminal.Terminal`, :class:`~libvt.frame.Frame`,
    :class:`~libvt.frame.Region` and :class:`~libvt.testing.VtScreenView` all
    use the same versioned format as
    :func:`~libvt.testing.serialize_vt_snapshot` and
    :func:`~libvt.testing.golden`.

    >>> from libvt import Terminal
    >>> from libvt.contrib.syrupy import VtSnapshotExtension
    >>> from libvt.testing import golden, serialize_vt_snapshot
    >>> term = Terminal(rows=1, cols=4)
    >>> term.feed(b"OK")
    >>> ext = VtSnapshotExtension()
    >>> ext.serialize(term) == serialize_vt_snapshot(term) == golden(term).serialize()
    True
    >>> ext.serialize(term.frame) == serialize_vt_snapshot(term)
    True
    """

    _scrubbers: t.ClassVar[tuple[_Rule, ...]] = ()
    _mask: t.ClassVar[tuple[_Rule, ...]] = ()
    _include_styles: t.ClassVar[bool | None] = None
    _include_cursor_shape: t.ClassVar[bool | None] = None

    @classmethod
    def configure(
        cls,
        *,
        mask: abc.Iterable[MaskSpec] | None = None,
        scrubbers: abc.Sequence[ScrubberSpec] | None = None,
        include_styles: bool | None = None,
        include_cursor_shape: bool | None = None,
    ) -> type[VtSnapshotExtension]:
        """Set default masks, scrubbers, styles and cursor shape for a test module.

        Omit an option to inherit it. Options on :func:`~libvt.testing.vt_screen`
        take precedence for that frame.

        >>> from pathlib import PureWindowsPath
        >>> from libvt.contrib.syrupy import VtSnapshotExtension
        >>> rules = [(PureWindowsPath("C:/work"), "<dir>")]
        >>> extension = VtSnapshotExtension.configure(
        ...     scrubbers=rules, include_styles=False
        ... )
        >>> extension.configure() is extension
        True
        """
        rules = cls._scrubbers if scrubbers is None else compile_rules(scrubbers)
        masks = cls._mask if mask is None else compile_masks(mask)
        styles = cls._include_styles if include_styles is None else include_styles
        shape = (
            cls._include_cursor_shape
            if include_cursor_shape is None
            else include_cursor_shape
        )
        if (rules, masks, styles, shape) == (
            cls._scrubbers,
            cls._mask,
            cls._include_styles,
            cls._include_cursor_shape,
        ):
            return cls
        return _configured(cls, rules, masks, styles, shape)

    def _picture(self, value: object) -> str | None:
        if isinstance(value, Golden):
            return value.serialize()
        source: Region | VtScreenView | None = (
            value if isinstance(value, VtScreenView) else _region(value)
        )
        if source is None:
            return None
        return _serialize_view(
            source,
            self._scrubbers,
            include_cursor_shape=self._include_cursor_shape is not False,
            include_styles=self._include_styles is not False,
            mask_rules=self._mask,
        )

    def serialize(
        self,
        data: object,
        *,
        exclude: PropertyFilter | None = None,
        include: PropertyFilter | None = None,
        matcher: PropertyMatcher | _Matcher | None = None,
        **options: t.Any,
    ) -> str:
        """Keep each nested capture associated with the key that selected it.

        >>> from libvt import Terminal
        >>> from libvt.contrib.syrupy import VtSnapshotExtension
        >>> from libvt.testing import vt_screen
        >>> term = Terminal(rows=1, cols=3)
        >>> term.feed(b"UP")
        >>> "│UP │" in VtSnapshotExtension().serialize({"worker": [vt_screen(term)]})
        True
        """
        frames: _Sections = {}
        root = data
        root_type = type(data)
        single = None
        apply = _bind_matcher(matcher) if matcher is not None else None

        def match(data: object, path: PropertyPath) -> object:
            nonlocal single
            value = apply(data, path) if apply is not None else data
            if not path and data is not root:
                return value
            picture = self._picture(value)
            if picture is None:
                return value
            if not path:
                single = picture
                return "<terminal frame>"
            key = _path(root_type, path)
            if key is None:
                return picture
            frames[key] = picture
            return "<terminal frame>"

        # Amber forwards extension-defined options to its serializer.
        shape = super().serialize(
            data, exclude=exclude, include=include, matcher=match, **options
        )
        if single is not None:
            return single
        if frames:
            return _pack(shape, frames)
        if shape.startswith((_PREFIX, _OPAQUE, "size=", "libvt-frame ", "┌")):
            return _OPAQUE + shape
        return shape

    def matches(self, *, serialized_data: object, snapshot_data: object) -> bool:
        """Compare the cells recorded in versioned goldens."""
        if super().matches(
            serialized_data=serialized_data, snapshot_data=snapshot_data
        ):
            return True
        if not isinstance(serialized_data, str) or not isinstance(snapshot_data, str):
            return False
        after, before = _unpack(serialized_data), _unpack(snapshot_data)
        if after is None and before is None:
            return _canonical_golden_gaps(serialized_data) == _canonical_golden_gaps(
                snapshot_data
            )
        if after is None or before is None:
            return False
        new_shape, new = after
        old_shape, old = before
        return (
            new_shape == old_shape
            and new.keys() == old.keys()
            and all(
                _canonical_golden_gaps(new[path]) == _canonical_golden_gaps(old[path])
                for path in new
            )
        )

    def diff_lines(
        self, serialized_data: str | bytes, snapshot_data: str | bytes
    ) -> abc.Iterator[str]:
        """Name the nested screen and the physical columns that have changed.

        >>> from libvt import Terminal
        >>> from libvt.contrib.syrupy import VtSnapshotExtension
        >>> term = Terminal(rows=1, cols=3)
        >>> report = VtSnapshotExtension()
        >>> before = report.serialize({"left": term})
        >>> term.feed(b"A")
        >>> after = report.serialize({"left": term})
        >>> next(report.diff_lines(after, before)).startswith("[left]")
        True
        """
        if not isinstance(serialized_data, str) or not isinstance(snapshot_data, str):
            yield from super().diff_lines(serialized_data, snapshot_data)
            return
        old, new = _unpack(snapshot_data), _unpack(serialized_data)
        color = sys.stdout.isatty() and snapshot_style("x") != "x"

        def differences(after: str, before: str) -> list[str]:
            return format_vt_diff_lines(
                after,
                before,
                color=color,
                snapshot_style_fn=snapshot_style,
                received_style_fn=received_style,
            )

        if old is None or new is None:
            if (
                old is None
                and new is None
                and all(
                    x.startswith(("size=", "libvt-frame "))
                    for x in (serialized_data, snapshot_data)
                )
            ):
                yield from differences(serialized_data, snapshot_data)
            else:
                yield from super().diff_lines(
                    serialized_data.removeprefix(_OPAQUE),
                    snapshot_data.removeprefix(_OPAQUE),
                )
            return
        old_shape, before = old
        new_shape, after = new
        for path in dict.fromkeys((*after, *before)):
            prefix = "".join(f"[{key}]" for key in path)
            indent = "  " * (len(path) + 1)
            for line in differences(after.get(path, ""), before.get(path, "")):
                if line.startswith(("row ", "styles:", "header:", "cursor:")):
                    yield prefix + " " + line
                elif line.startswith(("- ", "+ ", "  ")):
                    yield line[:2] + indent + line[2:]
                else:
                    yield line
        if new_shape != old_shape:
            yield from super().diff_lines(new_shape, old_shape)


@functools.lru_cache(maxsize=64)
def _configured(
    cls: type[VtSnapshotExtension],
    rules: tuple[_Rule, ...],
    masks: tuple[_Rule, ...],
    styles: bool | None,
    shape: bool | None,
) -> type[VtSnapshotExtension]:
    return type(
        cls.__name__,
        (cls,),
        {
            "_scrubbers": rules,
            "_mask": masks,
            "_include_styles": styles,
            "_include_cursor_shape": shape,
        },
    )
