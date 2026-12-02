"""Optional ``syrupy`` ``.ambr`` extension and conditional ``pytest`` fixture.

Adapts :mod:`libvt.testing`'s :func:`~libvt.testing.serialize_vt_snapshot` and
:func:`~libvt.testing.format_vt_diff_lines` into an ``AmberSnapshotExtension``
subclass (:class:`VtSnapshotExtension`) and registers the ``vt_snapshot``
fixture only when ``syrupy`` is active in ``pytest``.
"""

from __future__ import annotations

import collections.abc
import functools
import importlib
import importlib.util
import sys
import types
import typing as t

if t.TYPE_CHECKING:
    import pytest
    from syrupy.assertion import SnapshotAssertion
    from syrupy.extensions.amber import AmberSnapshotExtension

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
            """Yield summary lines followed by TTY-colored or ASCII-caret diffs."""


# SnapshotSession batches .ambr writes by (extension.__class__, snapshot_location);
# memoize configured subclasses so repeated configure() calls share class identity.
@functools.lru_cache(maxsize=64)
def _build_extension_class(
    scrubbers: _CompiledScrubbers = (),
    *,
    include_cursor_shape: bool = False,
    include_styles: bool = True,
) -> type[t.Any]:
    import difflib
    import re

    from libvt.testing import (
        VtScreenView,
        _compile_scrubbers,
        _convert_nested,
        _extract_target,
        _raw_box_interior,
        _row_col_caret_and_summary,
        _serialize_extracted,
        _serialize_view,
        format_vt_diff_lines,
    )

    amber_open_re = re.compile(r"^(?P<indent>\s*)(?:(?P<key>.+?):\s*)?'''$")

    def _unquote_key(raw_key: str) -> str:
        k = raw_key.strip()
        return k[1:-1] if len(k) >= 2 and k[0] == k[-1] and k[0] in ("'", '"') else k

    def _parse_amber_vt(
        lines: list[str],
    ) -> tuple[dict[str, str], set[str], dict[int, int | None]]:
        size_blocks: dict[str, str] = {}
        vt_keys: set[str] = set()
        line_cols: dict[int, int | None] = {}
        anon_idx, i, n = 0, 0, len(lines)
        while i < n:
            m = amber_open_re.match(lines[i])
            if m is None:
                if "'(unchanged)'" in lines[i] and ":" in lines[i]:
                    vt_keys.add(_unquote_key(lines[i].split(":", 1)[0]))
                i += 1
                continue
            indent, raw_key = m.group("indent"), m.group("key")
            j = i + 1
            while j < n and not (
                lines[j].startswith(f"{indent}'''")
                and lines[j].strip() in ("'''", "''',")
            ):
                j += 1
            if j >= n:
                break
            pad = f"{indent}  "
            dedented = [ln.removeprefix(pad) for ln in lines[i + 1 : j]]
            if raw_key is None:
                key = f"#{anon_idx}"
                anon_idx += 1
            else:
                key = _unquote_key(raw_key)
            if dedented and dedented[0].startswith("size="):
                size_blocks[key] = "\n".join(dedented)
                vt_keys.add(key)
                b_cols = next(
                    (
                        len(ln) - 2
                        for ln in dedented
                        if ln.startswith("┌") and ln.endswith("┐")
                    ),
                    None,
                )
                for lno in range(i + 1, j):
                    line_cols[lno] = b_cols
            elif any(ln.startswith(("- │", "+ │", "  ┌")) for ln in dedented):
                vt_keys.add(key)
            i = j + 1
        return size_blocks, vt_keys, line_cols

    def _indented_box(line: str) -> tuple[int, str] | None:
        rest = line[2:]
        stripped = rest.lstrip(" ")
        body = _raw_box_interior(stripped)
        if body is None:
            return None
        return 2 + len(rest) - len(stripped), body

    def _diff_amber_vt_containers(
        actual_str: str,
        expected_str: str,
        *,
        color: bool,
        context_lines: int = 2,
    ) -> list[str] | None:
        exp_lines = expected_str.splitlines()
        act_lines = actual_str.splitlines()
        exp_blocks, exp_keys, exp_lcols = _parse_amber_vt(exp_lines)
        act_blocks, act_keys, act_lcols = _parse_amber_vt(act_lines)
        all_keys = exp_keys | act_keys
        if not all_keys:
            return None
        multi = len(all_keys) > 1
        hdr_out: list[str] = []
        body_summs: list[str] = []
        for key, act_b in act_blocks.items():
            exp_b = exp_blocks.get(key)
            if exp_b is None or exp_b == act_b:
                continue
            prefix = f"[{key}] " if multi else ""
            for s_ln in format_vt_diff_lines(
                act_b, exp_b, color=False, context_lines=2
            ):
                if s_ln.startswith(("  ", "- ", "+ ")):
                    break
                if s_ln.startswith("header: "):
                    if len(hdr_out) < 2:
                        hdr_out.append(f"{prefix}{s_ln}")
                else:
                    body_summs.append(f"{prefix}{s_ln}")
        summaries = [*hdr_out, *body_summs]

        def _style_ln(ln: str) -> str:
            if color and ln.startswith("- "):
                return snap_style_fn(ln)
            if color and ln.startswith("+ "):
                return recv_style_fn(ln)
            return ln

        tagged: list[tuple[str, int | None, int | None]] = []
        ei, ai = 0, 0
        for ln in difflib.ndiff(exp_lines, act_lines):
            if ln.startswith("? "):
                continue
            if ln.startswith("  "):
                tagged.append((ln, ei, ai))
                ei += 1
                ai += 1
            elif ln.startswith("- "):
                tagged.append((ln, ei, None))
                ei += 1
            else:
                tagged.append((ln, None, ai))
                ai += 1

        body_out: list[str] = []
        idx = 0
        while idx < len(tagged):
            ln, e_no, _ = tagged[idx]
            if ln.startswith("  "):
                start = idx
                while idx < len(tagged) and tagged[idx][0].startswith("  "):
                    idx += 1
                blk = [t_ln for t_ln, _, _ in tagged[start:idx]]
                if context_lines > 0:
                    body_out.extend(
                        blk
                        if len(blk) <= context_lines * 2
                        else [*blk[:context_lines], "  ...", *blk[-context_lines:]]
                    )
                continue
            if e_no is not None and e_no in exp_lcols and _indented_box(ln) is not None:
                m_end = idx
                while (
                    m_end < len(tagged)
                    and (me := tagged[m_end][1]) is not None
                    and me in exp_lcols
                    and _indented_box(tagged[m_end][0]) is not None
                ):
                    m_end += 1
                p_end = m_end
                while (
                    p_end < len(tagged)
                    and (pa := tagged[p_end][2]) is not None
                    and pa in act_lcols
                    and _indented_box(tagged[p_end][0]) is not None
                ):
                    p_end += 1
                if p_end > m_end:
                    m_run = tagged[idx:m_end]
                    p_run = tagged[m_end:p_end]
                    paired_n = min(len(m_run), len(p_run))
                    for k in range(paired_n):
                        lo_s, _, _ = m_run[k]
                        ln_s, _, a_k = p_run[k]
                        body_out.extend([_style_ln(lo_s), _style_ln(ln_s)])
                        if not color:
                            ob = _indented_box(lo_s)
                            nb = _indented_box(ln_s)
                            if ob is not None and nb is not None and a_k is not None:
                                c_ln, _ = _row_col_caret_and_summary(
                                    ob[1],
                                    nb[1],
                                    k,
                                    box_cols=act_lcols.get(a_k),
                                )
                                if c_ln:
                                    body_out.append(f"{' ' * nb[0]}{c_ln[2:]}")
                    body_out.extend(
                        _style_ln(r_ln)
                        for r_ln, _, _ in (*m_run[paired_n:], *p_run[paired_n:])
                    )
                    idx = p_end
                    continue
            body_out.append(_style_ln(ln))
            idx += 1
        return [*summaries, *body_out] if summaries and context_lines > 0 else body_out

    amber_mod = importlib.import_module("syrupy.extensions.amber")
    term_mod = importlib.import_module("syrupy.terminal")
    base_cls: t.Any = amber_mod.AmberSnapshotExtension
    reset_fn: collections.abc.Callable[[str], str] = term_mod.reset
    snap_style_fn: collections.abc.Callable[[str], str] = term_mod.snapshot_style
    recv_style_fn: collections.abc.Callable[[str], str] = term_mod.received_style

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
            matcher = kwargs.get("matcher")
            resolved = matcher(data=data, path=()) if callable(matcher) else data
            rendered: str | None = None
            if isinstance(resolved, VtScreenView):
                rendered = _serialize_view(
                    resolved,
                    scrubbers=self._scrubbers,
                    include_cursor_shape=self._include_cursor_shape,
                    include_styles=self._include_styles,
                )
            else:
                extracted = _extract_target(resolved)
                if extracted is not None:
                    rendered = _serialize_extracted(
                        extracted,
                        scrubbers=self._scrubbers,
                        include_cursor_shape=self._include_cursor_shape,
                        include_styles=self._include_styles,
                    )
            if rendered is not None:
                if callable(matcher):
                    rendered = "\n".join(
                        str(matcher(data=ln, path=("lines", i)))
                        for i, ln in enumerate(rendered.splitlines())
                    )
                return rendered
            return str(
                super().serialize(
                    _convert_nested(
                        data,
                        scrubbers=self._scrubbers,
                        include_cursor_shape=self._include_cursor_shape,
                        include_styles=self._include_styles,
                    ),
                    **kwargs,
                )
            )

        def diff_snapshots(
            self,
            serialized_data: str | bytes,
            snapshot_data: str | bytes,
        ) -> str:
            """Return compact line-level delta text for ``diff=`` step snapshots."""
            return "\n".join(
                format_vt_diff_lines(
                    str(serialized_data),
                    str(snapshot_data),
                    color=False,
                    context_lines=0,
                )
            )

        def diff_lines(
            self,
            serialized_data: str | bytes,
            snapshot_data: str | bytes,
        ) -> collections.abc.Iterator[str]:
            """Yield summary lines followed by TTY-colored or ASCII-caret box diffs.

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
            act_str = str(serialized_data)
            exp_str = str(snapshot_data)
            color_on = bool(reset_fn("")) and sys.stdout.isatty()
            diff_out = _diff_amber_vt_containers(
                act_str,
                exp_str,
                color=color_on,
                context_lines=2,
            )
            if diff_out is None:
                diff_out = format_vt_diff_lines(
                    act_str,
                    exp_str,
                    color=color_on,
                    context_lines=2,
                    snapshot_style_fn=snap_style_fn,
                    received_style_fn=recv_style_fn,
                )
            for ln in diff_out:
                yield reset_fn(ln) if color_on else ln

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
