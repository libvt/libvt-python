"""Optional ``syrupy`` ``.ambr`` extension and conditional ``pytest`` fixture.

Adapts :mod:`libvt.testing`'s :func:`~libvt.testing.serialize_vt_snapshot` and
:func:`~libvt.testing.format_vt_diff_lines` into an ``AmberSnapshotExtension``
subclass (:class:`VtSnapshotExtension`) and registers the ``vt_snapshot``
fixture only when ``syrupy`` is active in ``pytest``.
"""

from __future__ import annotations

import collections.abc
import contextlib
import functools
import importlib
import importlib.util
import keyword
import math
import sys
import types
import typing as t

if t.TYPE_CHECKING:
    import pytest
    from syrupy.assertion import SnapshotAssertion
    from syrupy.extensions.amber import AmberSnapshotExtension
    from syrupy.types import PropertyPath

    from libvt.testing import ScrubberSpec, _CompiledScrubbers

    class VtSnapshotExtension(AmberSnapshotExtension):
        """``syrupy`` ``.ambr`` extension for boxed VT and ``SGR`` snapshots."""

        _scrubbers: t.ClassVar[_CompiledScrubbers]
        _include_cursor_shape: t.ClassVar[bool]
        _include_styles: t.ClassVar[bool]

        @classmethod
        def configure(
            cls,
            *,
            scrubbers: collections.abc.Sequence[ScrubberSpec] | None = None,
            include_cursor_shape: bool | None = None,
            include_styles: bool | None = None,
        ) -> type[VtSnapshotExtension]:
            """Return a memoized :class:`VtSnapshotExtension` subclass."""

        def serialize(
            self,
            data: t.Any,
            **kwargs: t.Any,
        ) -> str:
            """Serialize terminal targets or nested containers into ``.ambr`` text."""

        def diff_snapshots(
            self,
            serialized_data: str | bytes,
            snapshot_data: str | bytes,
        ) -> str:
            """Return compact line-level delta text for ``diff=`` step snapshots."""

        def diff_lines(
            self,
            serialized_data: str | bytes,
            snapshot_data: str | bytes,
        ) -> collections.abc.Iterator[str]:
            """Yield VT row diagnostics or a standard Syrupy line diff."""


type _SectionPart = (
    tuple[t.Literal["key", "index", "literal", "float", "bytes"], str]
    | tuple[t.Literal["tuple", "frozenset"], tuple[_SectionPart, ...]]
)
type _SectionPath = tuple[_SectionPart, ...]
type _Sections = dict[_SectionPath, str]
_SECTIONS_HEADER = "libvt snapshot sections 1"


def _section_key(key: object) -> _SectionPart | None:
    if type(key) is str:
        return ("key", key)
    if type(key) in (int, bool) or key is None:
        return ("literal", repr(key))
    if type(key) is float and math.isfinite(key):
        return ("float", repr(key))
    if type(key) is bytes:
        return ("bytes", key.hex())
    if type(key) is tuple or type(key) is frozenset:
        items: list[_SectionPart] = []
        for item in key:
            encoded = _section_key(item)
            if encoded is None:
                return None
            items.append(encoded)
        if type(key) is tuple:
            return ("tuple", tuple(items))
        return ("frozenset", tuple(sorted(items)))
    return None


def _section_path(container: type[object], path: PropertyPath) -> _SectionPath | None:
    parts: list[_SectionPart] = []
    for key, child in path:
        if issubclass(container, (list, tuple)) and type(key) is int:
            part = ("index", str(key))
        else:
            part = _section_key(key)
            if part is None:
                return None
        parts.append(part)
        container = child
    return tuple(parts)


def _decode_section_part(raw: object) -> _SectionPart | None:
    if not isinstance(raw, list) or len(raw) != 2:
        return None
    kind, value = raw
    if kind == "tuple" or kind == "frozenset":
        items = _decode_section_path(value)
        if items is None or any(item[0] == "index" for item in items):
            return None
        if kind == "tuple":
            return ("tuple", items)
        return ("frozenset", tuple(sorted(items)))
    if not isinstance(value, str):
        return None
    if kind == "key":
        return ("key", value)
    if kind == "index" and value.isdecimal():
        return ("index", value)
    if kind == "literal" and (
        value in ("True", "False", "None") or value.lstrip("-").isdecimal()
    ):
        return ("literal", value)
    if kind == "float":
        numeric = float(value)
        if math.isfinite(numeric) and repr(numeric) == value:
            return ("float", value)
    if kind == "bytes" and bytes.fromhex(value).hex() == value:
        return ("bytes", value)
    return None


def _decode_section_path(raw: object) -> _SectionPath | None:
    if not isinstance(raw, list):
        return None
    path: list[_SectionPart] = []
    for item in raw:
        part = _decode_section_part(item)
        if part is None:
            return None
        path.append(part)
    return tuple(path)


def _encode_sections(body: str, sections: _Sections) -> str:
    import json

    lines = [_SECTIONS_HEADER, str(body.count("\n") + 1), body]
    for path, frame in sections.items():
        lines.extend((json.dumps((path, frame.count("\n") + 1)), frame))
    return "\n".join(lines)


def _decode_sections(value: str) -> tuple[str, _Sections] | None:
    if not value.startswith(f"{_SECTIONS_HEADER}\n"):
        return None

    import json

    lines = value.split("\n")
    try:
        body_stop = 2 + int(lines[1])
        if not 2 < body_stop <= len(lines):
            return None
        sections: _Sections = {}
        offset = body_stop
        while offset < len(lines):
            entry: object = json.loads(lines[offset])
            if not isinstance(entry, list) or len(entry) != 2:
                return None
            raw_path, height = entry
            path = _decode_section_path(raw_path)
            if (
                not path
                or type(height) is not int
                or not 0 < height < len(lines) - offset
            ):
                return None
            if path in sections:
                return None
            end = offset + 1 + height
            sections[path] = "\n".join(lines[offset + 1 : end])
            offset = end
    except (ValueError, RecursionError):
        return None
    return "\n".join(lines[2:body_stop]), sections


def _format_section_part(part: _SectionPart, *, nested: bool = False) -> str:
    kind, value = part
    if isinstance(value, tuple):
        items = ", ".join(_format_section_part(item, nested=True) for item in value)
        if kind == "tuple":
            suffix = "," if len(value) == 1 else ""
            return f"({items}{suffix})"
        return "frozenset({" + items + "})" if items else "frozenset()"
    if kind == "index":
        return f"#{value}"
    if kind == "key" and (
        nested or not value.isidentifier() or keyword.iskeyword(value)
    ):
        return repr(value)
    if kind == "bytes":
        return repr(bytes.fromhex(value))
    return value


def _format_section_path(path: _SectionPath) -> str:
    return "".join(f"[{_format_section_part(part)}]" for part in path)


def _sections_text(body: str, sections: _Sections) -> str:
    return "\n".join(
        (body, *(f"{_format_section_path(k)}\n{v}" for k, v in sections.items()))
    )


# SnapshotSession batches .ambr writes by (extension.__class__, snapshot_location);
# memoize configured subclasses so repeated configure() calls share class identity.
@functools.lru_cache(maxsize=64)
def _build_extension_class(
    scrubbers: _CompiledScrubbers = (),
    *,
    include_cursor_shape: bool = False,
    include_styles: bool = True,
) -> type[t.Any]:
    from libvt.testing import (
        VtScreenView,
        _compile_scrubbers,
        _extract_target,
        _format_diff_body,
        _format_vt_frame_diff,
        _line_diff,
        _read_boxed_frame,
        _serialize_extracted,
        _serialize_view,
        _snapshot_lines,
    )

    amber_mod = importlib.import_module("syrupy.extensions.amber")
    term_mod = importlib.import_module("syrupy.terminal")
    base_cls: t.Any = amber_mod.AmberSnapshotExtension
    reset_fn: collections.abc.Callable[[str], str] = term_mod.reset
    snap_style_fn: collections.abc.Callable[[str], str] = term_mod.snapshot_style
    recv_style_fn: collections.abc.Callable[[str], str] = term_mod.received_style
    disable_color: collections.abc.Callable[
        [], contextlib.AbstractContextManager[None]
    ] = term_mod.disable_color

    class _VtSnapshotExtension(base_cls):
        r"""``syrupy`` ``.ambr`` extension for boxed VT and ``SGR`` snapshots.

        Delegates serialization and diffing to :mod:`libvt.testing` while
        integrating with ``syrupy``'s ``.ambr`` persistence and TTY styling.

        Examples
        --------
        >>> from libvt import Terminal
        >>> from libvt.contrib.syrupy import VtSnapshotExtension
        >>> ext = VtSnapshotExtension()
        >>> term = Terminal(rows=1, cols=10)
        >>> term.feed(b"\x1b[1;32mREADY\x1b[0m")
        >>> print(ext.serialize(term))
        size=10x1 cursor=(0,5,vis=True) alt=False modes=[]
        ┌──────────┐
        │READY     │
        └──────────┘
        styles:
          r0[0..5]: bold fg=green
        """

        _scrubbers = scrubbers
        _include_cursor_shape = include_cursor_shape
        _include_styles = include_styles

        @classmethod
        def configure(
            cls,
            *,
            scrubbers: collections.abc.Sequence[ScrubberSpec] | None = None,
            include_cursor_shape: bool | None = None,
            include_styles: bool | None = None,
        ) -> type[t.Any]:
            r"""Return a memoized :class:`VtSnapshotExtension` subclass with options.

            Parameters
            ----------
            scrubbers : Sequence[ScrubberSpec] | None, optional
                Regex or literal path pairs as defined by
                :type:`~libvt.testing.ScrubberSpec`. ``None`` inherits *cls*.
            include_cursor_shape : bool | None, optional
                Whether to include cursor shape metadata; ``None`` inherits *cls*.
            include_styles : bool | None, optional
                Whether to include the ``styles:`` footer; ``None`` inherits *cls*.

            Returns
            -------
            type[VtSnapshotExtension]
                Cached ``AmberSnapshotExtension`` subclass.

            Raises
            ------
            TypeError
                If a scrubber pattern has an invalid type.
            ValueError
                If an :class:`os.PathLike` scrubber resolves to an empty path.

            Examples
            --------
            >>> from libvt import Terminal
            >>> from libvt.contrib.syrupy import VtSnapshotExtension
            >>> PidSnapshot = VtSnapshotExtension.configure(
            ...     scrubbers=[(r"pid=\d+", "pid=<PID>")],
            ... )
            >>> term = Terminal(rows=1, cols=14)
            >>> term.feed(b"pid=73910 OK")
            >>> "│pid=<PID> OK  │" in PidSnapshot().serialize(term)
            True
            """
            return _build_extension_class(
                cls._scrubbers if scrubbers is None else _compile_scrubbers(scrubbers),
                include_cursor_shape=(
                    cls._include_cursor_shape
                    if include_cursor_shape is None
                    else include_cursor_shape
                ),
                include_styles=(
                    cls._include_styles if include_styles is None else include_styles
                ),
            )

        # AmberSnapshotExtension.serialize accepts arbitrary user test values
        # (containers, primitives, or VT targets) before narrowing via _extract_target.
        def serialize(
            self,
            data: t.Any,
            **kwargs: t.Any,
        ) -> str:
            """Serialize terminal targets or nested containers into ``.ambr`` text.

            Examples
            --------
            >>> from libvt import Terminal
            >>> from libvt.contrib.syrupy import VtSnapshotExtension
            >>> left = Terminal(rows=1, cols=6)
            >>> right = Terminal(rows=1, cols=6)
            >>> left.feed(b"API")
            >>> right.feed(b"WORK")
            >>> out = VtSnapshotExtension().serialize({"left": left, "right": right})
            >>> "│API   │" in out and "│WORK  │" in out
            True
            """
            matcher = kwargs.pop("matcher", None)
            resolved = matcher(data=data, path=()) if callable(matcher) else data
            rendered = self._serialize_target(resolved)
            if rendered is not None:
                if callable(matcher):
                    rendered = "\n".join(
                        str(matcher(data=ln, path=("lines", i)))
                        for i, ln in enumerate(_snapshot_lines(rendered))
                    )
                return rendered
            boxed: dict[int, str] = {}
            converted = self._convert_nested(data, boxed)
            sections: _Sections = {}

            def collect(data: object, path: PropertyPath) -> object:
                matched = matcher(data=data, path=path) if callable(matcher) else data
                frame = boxed.get(id(data))
                if frame is not None and isinstance(matched, str) and matched == frame:
                    name = _section_path(type(converted), path)
                    if name and name not in sections:
                        sections[name] = frame
                        return "<VT screen>"
                return matched

            body = str(
                super().serialize(
                    converted, matcher=collect if boxed else matcher, **kwargs
                )
            )
            if (
                sections
                or body.startswith(f"{_SECTIONS_HEADER}\n")
                or _read_boxed_frame(_snapshot_lines(body)) is not None
            ):
                return _encode_sections(body, sections)
            return body

        def _serialize_target(self, value: object) -> str | None:
            if isinstance(value, VtScreenView):
                return _serialize_view(
                    value,
                    scrubbers=self._scrubbers,
                    include_cursor_shape=self._include_cursor_shape,
                    include_styles=self._include_styles,
                )
            extracted = _extract_target(value)
            if extracted is None:
                return None
            return _serialize_extracted(
                extracted,
                scrubbers=self._scrubbers,
                include_cursor_shape=self._include_cursor_shape,
                include_styles=self._include_styles,
            )

        def _convert_nested(self, value: object, boxed: dict[int, str]) -> object:
            rendered = self._serialize_target(value)
            if rendered is not None:
                if _read_boxed_frame(_snapshot_lines(rendered)) is not None:
                    boxed[id(rendered)] = rendered
                return rendered
            if isinstance(value, dict):
                return {
                    key: self._convert_nested(item, boxed)
                    for key, item in value.items()
                }
            if isinstance(value, tuple):
                return tuple(self._convert_nested(item, boxed) for item in value)
            if isinstance(value, list):
                return [self._convert_nested(item, boxed) for item in value]
            return value

        def diff_snapshots(
            self,
            serialized_data: str | bytes,
            snapshot_data: str | bytes,
        ) -> str:
            """Return compact line-level delta text for ``diff=`` step snapshots."""
            return "\n".join(
                self._diff_report(
                    str(snapshot_data),
                    str(serialized_data),
                    context_lines=0,
                    color=False,
                )
            )

        def _diff_report(
            self, expected: str, received: str, *, context_lines: int, color: bool
        ) -> list[str]:
            old_sections = _decode_sections(expected)
            new_sections = _decode_sections(received)
            if old_sections is not None and new_sections is not None:
                before, old_frames = old_sections
                after, new_frames = new_sections
                summaries: dict[str, list[str]] = {
                    "header: ": [],
                    "row ": [],
                    "styles: ": [],
                }
                budgets = {"header: ": 2, "row ": 4, "styles: ": 2}
                boxes: list[str] = []
                for name in dict.fromkeys((*old_frames, *new_frames)):
                    old, new = old_frames.get(name, ""), new_frames.get(name, "")
                    if old == new:
                        continue
                    label = _format_section_path(name)
                    lines = self._diff_frame_or_text(
                        old,
                        new,
                        context_lines=context_lines,
                        color=color,
                        indent="  " * (len(name) + 1),
                    )
                    boxes.append(label)
                    for line in lines:
                        for prefix, group in summaries.items():
                            if line.startswith(prefix):
                                if len(group) < budgets[prefix]:
                                    group.append(f"{label} {line}")
                                break
                        else:
                            boxes.append(line)
                result = [line for group in summaries.values() for line in group]
                result.extend(boxes)
                if before != after:
                    result.extend(
                        self._diff_text(
                            before, after, context_lines=context_lines, color=color
                        )
                    )
                return result
            if old_sections is not None or new_sections is not None:
                before = (
                    _sections_text(*old_sections)
                    if old_sections is not None
                    else expected
                )
                after = (
                    _sections_text(*new_sections)
                    if new_sections is not None
                    else received
                )
                return self._diff_text(
                    before, after, context_lines=context_lines, color=color
                )

            return self._diff_frame_or_text(
                expected, received, context_lines=context_lines, color=color
            )

        def _diff_frame_or_text(
            self,
            expected: str,
            received: str,
            *,
            context_lines: int,
            color: bool,
            indent: str = "",
        ) -> list[str]:
            old, new = _snapshot_lines(expected), _snapshot_lines(received)
            snapshot_style = snap_style_fn if color else None
            received_style = recv_style_fn if color else None
            frame = _format_vt_frame_diff(
                old,
                new,
                context_lines=context_lines,
                snapshot_style_fn=snapshot_style,
                received_style_fn=received_style,
                indent=indent,
            )
            if frame is not None:
                return frame
            if indent:
                return _format_diff_body(
                    _line_diff(old, new),
                    context_lines=context_lines,
                    snapshot_style_fn=snapshot_style,
                    received_style_fn=received_style,
                    indent=indent,
                )
            return self._diff_text(
                expected, received, context_lines=context_lines, color=color
            )

        def _diff_text(
            self, expected: str, received: str, *, context_lines: int, color: bool
        ) -> list[str]:
            if context_lines == 0:
                return _format_diff_body(
                    _line_diff(_snapshot_lines(expected), _snapshot_lines(received)),
                    context_lines=0,
                    snapshot_style_fn=None,
                    received_style_fn=None,
                )
            with contextlib.nullcontext() if color else disable_color():
                return list(super().diff_lines(received, expected))

        def diff_lines(
            self,
            serialized_data: str | bytes,
            snapshot_data: str | bytes,
        ) -> collections.abc.Iterator[str]:
            """Yield VT row diagnostics or a standard Syrupy line diff.

            Examples
            --------
            >>> from libvt import Terminal
            >>> from libvt.contrib.syrupy import VtSnapshotExtension
            >>> from libvt.testing import serialize_vt_snapshot
            >>> t1, t2 = Terminal(rows=1, cols=8), Terminal(rows=1, cols=8)
            >>> t1.feed(b"PASS")
            >>> t2.feed(b"FAIL")
            >>> lines = list(
            ...     VtSnapshotExtension().diff_lines(
            ...         serialize_vt_snapshot(t2),
            ...         serialize_vt_snapshot(t1),
            ...     )
            ... )
            >>> any("row 0 cols 0..4: 'PASS' -> 'FAIL'" in ln for ln in lines)
            True
            """
            color_on = bool(reset_fn("")) and sys.stdout.isatty()
            lines = self._diff_report(
                str(snapshot_data),
                str(serialized_data),
                context_lines=2,
                color=color_on,
            )
            yield from lines

    _VtSnapshotExtension.__module__ = __name__
    _VtSnapshotExtension.__name__ = "VtSnapshotExtension"
    _VtSnapshotExtension.__qualname__ = "VtSnapshotExtension"
    return _VtSnapshotExtension


def get_vt_snapshot_extension() -> type[VtSnapshotExtension]:
    """Return the lazily constructed :class:`VtSnapshotExtension` class.

    Returns
    -------
    type[VtSnapshotExtension]
        ``AmberSnapshotExtension`` subclass imported from ``syrupy`` on first call.

    Examples
    --------
    >>> from libvt.contrib.syrupy import get_vt_snapshot_extension
    >>> ext_cls = get_vt_snapshot_extension()
    >>> ext_cls.__name__
    'VtSnapshotExtension'
    """
    return _build_extension_class()


def _vt_snapshot(request: pytest.FixtureRequest) -> SnapshotAssertion:
    r"""Return a ``syrupy`` assertion bound to :class:`VtSnapshotExtension`.

    Registered automatically by ``libvt_syrupy`` when ``syrupy`` is active
    in ``pytest`` (and omitted from ``pytest --fixtures`` when ``syrupy``
    is uninstalled or disabled via ``-p no:syrupy``).

    Returns
    -------
    SnapshotAssertion
        ``syrupy`` assertion serializing terminals, snapshots, screens,
        region slices, ``tmux`` captures, and nested dicts/tuples as boxed
        ``.ambr`` text with ``styles:`` spans.

    Examples
    --------
    >>> from libvt import Terminal
    >>> from libvt.testing import vt_screen
    >>> term = Terminal(rows=1, cols=16)
    >>> term.feed(b"\x1b[1;32mOK\x1b[0m  pid=48210")
    >>> view = vt_screen(term, scrubbers=[(r"pid=\d+", "pid=<PID>")])
    >>> print(vt_snapshot.extension.serialize(view))
    size=16x1 cursor=(0,13,vis=True) alt=False modes=[]
    ┌────────────────┐
    │OK  pid=<PID>   │
    └────────────────┘
    styles:
      r0[0..2]: bold fg=green
    """
    import pytest

    if importlib.util.find_spec("syrupy") is None:
        pytest.skip("vt_snapshot requires the optional 'syrupy' pytest plugin")
    try:
        base_snapshot = request.getfixturevalue("snapshot")
    except pytest.FixtureLookupError:
        pytest.skip("vt_snapshot requires an active 'syrupy' pytest plugin")
    return base_snapshot.use_extension(get_vt_snapshot_extension())


@functools.lru_cache(maxsize=1)
def _build_vt_snapshot_fixture() -> object:
    import pytest

    return pytest.fixture(_vt_snapshot)


class _SyrupyPytestPlugin:
    """Conditional ``pytest11`` hook registering ``vt_snapshot`` for ``syrupy``."""

    def pytest_configure(self, config: pytest.Config) -> None:
        """Register ``vt_snapshot`` only when the ``syrupy`` plugin is loaded."""
        if importlib.util.find_spec(
            "syrupy"
        ) is None or not config.pluginmanager.hasplugin("syrupy"):
            return
        if config.pluginmanager.hasplugin("libvt_syrupy_fixtures"):
            return

        import pytest

        def pytest_itemcollected(item: pytest.Item) -> None:
            if not isinstance(item, pytest.Function):
                return
            # A fixture can be imported under an alias or override its outer fixture.
            for name, definitions in item._fixtureinfo.name2fixturedefs.items():
                for definition in reversed(definitions):
                    if definition.func is _vt_snapshot:
                        item.add_marker("syrupy_snapshot")
                        return
                    if name not in definition.argnames:
                        break

        holder = types.ModuleType(f"{__name__}._fixtures")
        holder.__dict__["vt_snapshot"] = _build_vt_snapshot_fixture()
        holder.__dict__["pytest_itemcollected"] = pytest_itemcollected
        config.pluginmanager.register(holder, name="libvt_syrupy_fixtures")


_pytest_plugin = _SyrupyPytestPlugin()


def pytest_configure(config: pytest.Config) -> None:
    """Support explicit ``pytest_plugins = ["libvt.contrib.syrupy"]`` registration."""
    _pytest_plugin.pytest_configure(config)


if t.TYPE_CHECKING:

    def vt_snapshot(request: pytest.FixtureRequest) -> SnapshotAssertion:
        """Return a ``syrupy`` assertion bound to :class:`VtSnapshotExtension`."""
        ...


def __getattr__(name: str) -> object:
    if name == "VtSnapshotExtension":
        return get_vt_snapshot_extension()
    if name == "vt_snapshot":
        return _build_vt_snapshot_fixture()
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    names = ["get_vt_snapshot_extension", "pytest_configure"]
    if importlib.util.find_spec("syrupy") is not None:
        names.append("VtSnapshotExtension")
    return sorted(names)


__all__ = [
    "VtSnapshotExtension",
    "get_vt_snapshot_extension",
    "vt_snapshot",
]
