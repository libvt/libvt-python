"""AST-based example discovery, execution, caching, and static store compiler.

Turns standalone Python examples under ``docs/examples/**/*.py`` (with
``# /// vt-example`` TOML metadata headers and ``# @step:`` / ``# @capture:``
annotations) and pure-data ``*.vt-example.json`` specs into:

1. Compiled :class:`~vt_player_schema.DemoExample` objects for SSR rendering.
2. Schema v1 container JSON files (``schema.v1.json``, ``manifest.json``, and
   content-hashed ``items/<id>[--<variant>].<hash8>.json``).
"""

from __future__ import annotations

import ast
import functools
import hashlib
import json
import os
import pathlib
import re
import sys
import tomllib
import types
import typing as t
from dataclasses import dataclass

from pygments import highlight
from pygments.formatters.html import HtmlFormatter
from pygments.lexers.data import JsonLexer
from pygments.lexers.python import PythonLexer

from docs._ext.vt_player_schema import (
    ICONS,
    SCHEMA_VERSION,
    DemoExample,
    DemoStep,
    DemoVariant,
    GraphicsBox,
    TerminalFrame,
    capture_terminal_frame,
    encode_terminal_view,
    export_json_schema,
    validate_example_payload_dict,
    validate_manifest_dict,
)
from libvt.codec import explain
from libvt.snapshot import Snapshot
from libvt.terminal import Terminal
from libvt.views import RegionView

REPO_ROOT: t.Final[pathlib.Path] = pathlib.Path(__file__).resolve().parents[2]
EXAMPLES_ROOT: t.Final[pathlib.Path] = REPO_ROOT / "docs" / "examples"
SRC_ROOT: t.Final[pathlib.Path] = REPO_ROOT / "src" / "libvt"
CACHE_DIR: t.Final[pathlib.Path] = REPO_ROOT / "docs" / "_build" / ".vt_examples_cache"

_HEADER_START = re.compile(r"^#\s*///\s*vt-example\s*$")
_HEADER_END = re.compile(r"^#\s*///\s*$")
_STEP_DIRECTIVE = re.compile(r"^\s*#\s*@step:\s*(.+)$")
_STEP0_DIRECTIVE = re.compile(r"^\s*#\s*@step0:\s*(.+)$")
_CAPTURE_DIRECTIVE = re.compile(r"^\s*#\s*@capture:\s*(.+)$")
_PARAM_LINE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)\s*(?::[^=]+)?=\s*(.+?)\s+#\s*@param:([A-Za-z_][A-Za-z0-9_]*)\s*$"
)


@dataclass(frozen=True, slots=True)
class ExampleSpec:
    """Discovered authored example metadata and variants."""

    path: pathlib.Path
    kind: t.Literal["py", "json"]
    id: str
    title: str
    category: str
    modules: tuple[str, ...]
    primary_module: str
    api_refs: tuple[str, ...]
    summary: str
    keywords: tuple[str, ...]
    icon_name: str
    rows: int
    cols: int
    order: int
    requires: tuple[str, ...]
    deterministic: bool
    variants: tuple[DemoVariant, ...]
    topic: str = ""
    nav_title: str = ""
    recipe_title: str = ""
    seo_description: str = ""


@dataclass(frozen=True, slots=True)
class CompiledStoreItem:
    """Metadata and JSON payload for one store variant (cacheable on disk)."""

    spec: ExampleSpec
    variant: DemoVariant
    payload: dict[str, object]
    digest8: str
    rel_url: str
    step_hints: tuple[dict[str, dict[str, list[str]]], ...] = ()


@dataclass(frozen=True, slots=True)
class CompiledVariant:
    """Compiled runtime objects and Schema v1 JSON payload for one variant."""

    example: DemoExample
    payload: dict[str, object]
    digest8: str
    rel_url: str
    step_hints: tuple[dict[str, dict[str, list[str]]], ...] = ()


def _parse_kw_directive(expr_text: str, *, origin: str) -> dict[str, ast.expr]:
    """Parse ``key=val, ...`` inside a directive comment via ``ast.parse``."""
    try:
        parsed = ast.parse(f"_vt_dir({expr_text})", mode="eval")
    except SyntaxError as exc:
        msg = f"{origin}: invalid directive syntax {expr_text!r}: {exc}"
        raise ValueError(msg) from exc
    call = parsed.body
    if not isinstance(call, ast.Call) or call.args:
        msg = f"{origin}: directive expects keyword arguments only: {expr_text!r}"
        raise ValueError(msg)
    out: dict[str, ast.expr] = {}
    for kw in call.keywords:
        if kw.arg is None:
            msg = f"{origin}: **kwargs not allowed in directive"
            raise ValueError(msg)
        out[kw.arg] = kw.value
    return out


def _eval_literal_kw(node: ast.expr | None, *, default: object, origin: str) -> object:
    if node is None:
        return default
    try:
        return ast.literal_eval(node)
    except (ValueError, SyntaxError) as exc:
        msg = f"{origin}: literal expected in header directive: {ast.dump(node)}"
        raise ValueError(msg) from exc


def _eval_expr_in_ns(
    node: ast.expr | None,
    ns: dict[str, object],
    *,
    default: object = None,
) -> object:
    if node is None:
        return default
    code = compile(ast.Expression(body=node), "<vt-example-capture>", "eval")
    return eval(code, ns, ns)


def _extract_toml_header(text: str, *, origin: str) -> tuple[dict[str, object], int]:
    """Extract TOML metadata between ``# /// vt-example`` and ``# ///``."""
    lines = text.splitlines()
    start_idx = -1
    end_idx = -1
    for i, line in enumerate(lines):
        if start_idx < 0:
            if _HEADER_START.match(line):
                start_idx = i
        elif _HEADER_END.match(line):
            end_idx = i
            break
    if start_idx < 0 or end_idx < 0:
        msg = f"{origin}: missing '# /// vt-example' ... '# ///' header"
        raise ValueError(msg)

    toml_lines: list[str] = []
    for raw in lines[start_idx + 1 : end_idx]:
        stripped = raw.lstrip()
        if not stripped.startswith("#"):
            msg = f"{origin}: non-comment line inside vt-example header: {raw!r}"
            raise ValueError(msg)
        content = stripped[1:]
        content = content.removeprefix(" ")
        toml_lines.append(content)
    data = tomllib.loads("\n".join(toml_lines))
    return data, end_idx + 1


def _parse_variants(
    raw_meta: dict[str, object], *, origin: str
) -> tuple[DemoVariant, ...]:
    raw_variants = raw_meta.get("variants")
    if not raw_variants:
        return (DemoVariant(id="default", label="Default", params={}, default=True),)
    if not isinstance(raw_variants, list):
        msg = f"{origin}: variants must be a list of tables"
        raise TypeError(msg)
    out: list[DemoVariant] = []
    seen_default = False
    for entry in raw_variants:
        if not isinstance(entry, dict):
            msg = f"{origin}: variant entry must be an object"
            raise TypeError(msg)
        vid = str(entry["id"])
        label = str(entry.get("label", vid))
        params = dict(entry.get("params", {}))
        is_def = bool(entry.get("default", False))
        if is_def:
            seen_default = True
        out.append(DemoVariant(id=vid, label=label, params=params, default=is_def))
    if not seen_default:
        first = out[0]
        out[0] = DemoVariant(
            id=first.id, label=first.label, params=first.params, default=True
        )
    # Keep default variant first so index 0 is always the canonical default
    out.sort(key=lambda v: 0 if v.default else 1)
    return tuple(out)


def _spec_from_meta(
    path: pathlib.Path,
    kind: t.Literal["py", "json"],
    meta: dict[str, object],
) -> ExampleSpec:
    origin = str(path)
    ex_id = str(meta["id"])
    modules = tuple(str(m) for m in t.cast("list[object]", meta["modules"]))
    if not modules:
        msg = f"{origin}: modules must be non-empty"
        raise ValueError(msg)
    primary_module = str(meta.get("primary_module", modules[0]))
    keywords_raw = meta.get("keywords", [])
    if isinstance(keywords_raw, str):
        keywords = tuple(keywords_raw.split())
    else:
        keywords = tuple(str(k) for k in t.cast("list[object]", keywords_raw))
    icon_name = str(meta.get("icon", "terminal"))
    if icon_name not in ICONS:
        msg = f"{origin}: unknown icon {icon_name!r}"
        raise ValueError(msg)
    return ExampleSpec(
        path=path,
        kind=kind,
        id=ex_id,
        title=str(meta["title"]),
        category=str(meta["category"]),
        modules=modules,
        primary_module=primary_module,
        api_refs=tuple(
            str(r) for r in t.cast("list[object]", meta.get("api_refs", []))
        ),
        summary=str(meta["summary"]),
        keywords=keywords,
        icon_name=icon_name,
        rows=int(t.cast("int", meta.get("rows", 6))),
        cols=int(t.cast("int", meta.get("cols", 34))),
        order=int(t.cast("int", meta.get("order", 100))),
        requires=tuple(
            str(r) for r in t.cast("list[object]", meta.get("requires", []))
        ),
        deterministic=bool(meta.get("deterministic", True)),
        variants=_parse_variants(meta, origin=origin),
        topic=str(meta.get("topic", "")),
        nav_title=str(meta.get("nav_title", "")),
        recipe_title=str(meta.get("recipe_title", "")),
        seo_description=str(meta.get("seo_description", "")),
    )


def discover_example_specs(
    examples_root: pathlib.Path = EXAMPLES_ROOT,
) -> tuple[ExampleSpec, ...]:
    """Discover all ``.py`` and ``.vt-example.json`` specs under *examples_root*."""
    specs: list[ExampleSpec] = []
    if not examples_root.is_dir():
        return ()
    for path in sorted(examples_root.rglob("*")):
        if path.name.startswith("_") or "__pycache__" in path.parts:
            continue
        if path.suffix == ".py":
            meta, _ = _extract_toml_header(
                path.read_text(encoding="utf-8"), origin=str(path)
            )
            specs.append(_spec_from_meta(path, "py", meta))
        elif path.name.endswith(".vt-example.json"):
            meta = json.loads(path.read_text(encoding="utf-8"))
            specs.append(_spec_from_meta(path, "json", meta))
    specs.sort(key=lambda s: (s.order, s.id))
    seen: set[str] = set()
    for s in specs:
        if s.id in seen:
            msg = f"Duplicate example id {s.id!r} in {s.path}"
            raise ValueError(msg)
        seen.add(s.id)
    return tuple(specs)


def variant_requirements_met(
    spec: ExampleSpec, *, skip_optional_extras: bool = False
) -> tuple[bool, str]:
    """Return ``(ok, reason)`` for environment markers in ``spec.requires``."""
    for req in spec.requires:
        if req == "posix" and os.name != "posix":
            return (False, "requires POSIX PTY support")
        if req == "syrupy":
            if skip_optional_extras:
                return (False, "optional syrupy check")
            try:
                import syrupy  # noqa: F401
            except ImportError:
                return (False, "requires syrupy extra")
        if req == "pytest":
            try:
                import pytest  # noqa: F401
            except ImportError:
                return (False, "requires pytest extra")
    return (True, "")


_PY_LEXER = PythonLexer()
_JSON_LEXER = JsonLexer()
_HTML_FORMATTER = HtmlFormatter(nowrap=True)


def _format_compact_json(
    value: object,
    *,
    indent: int = 0,
    max_inline: int = 52,
) -> str:
    """Format JSON compactly, keeping short flat lists and scalars on one line."""
    compact = json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        if len(compact) <= max_inline and all(
            not isinstance(item, (dict, list)) for item in value
        ):
            return compact
        if not value:
            return "[]"
        pad = " " * (indent + 2)
        items = ",\n".join(
            f"{pad}{_format_compact_json(item, indent=indent + 2, max_inline=max_inline)}"  # noqa: E501
            for item in value
        )
        return f"[\n{items}\n{' ' * indent}]"
    if isinstance(value, dict):
        if not value:
            return "{}"
        if len(compact) <= max_inline and all(
            not isinstance(v, (dict, list)) for v in value.values()
        ):
            return compact
        pad = " " * (indent + 2)
        items = ",\n".join(
            f"{pad}{json.dumps(k, ensure_ascii=False)}: "
            f"{_format_compact_json(v, indent=indent + 2, max_inline=max_inline)}"
            for k, v in value.items()
        )
        return f"{{\n{items}\n{' ' * indent}}}"
    return compact


def _json_safe(value: object) -> object:
    """Convert live Python values into compact JSON-serializable structures."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bytes):
        return repr(value)
    if isinstance(value, (tuple, list)):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    return repr(value)


def highlight_python_inline(source: str) -> str:
    """Return Pygments-highlighted HTML for an inline snippet using shared formatter."""
    return highlight(source, _PY_LEXER, _HTML_FORMATTER)


def highlight_json_inline(source: str) -> str:
    """Return Pygments-highlighted HTML for JSON output using ``JsonLexer``."""
    return highlight(source, _JSON_LEXER, _HTML_FORMATTER)


def highlight_python_lines(source: str) -> list[str]:
    """Return one Pygments-highlighted HTML fragment per line of *source*."""
    rendered = highlight_python_inline(source)
    lines = rendered.splitlines()
    source_lines = source.splitlines()
    while len(lines) < len(source_lines):
        lines.append("")
    return lines[: len(source_lines)]


def _normalize_inspect_coords(raw: object) -> tuple[tuple[int, int], ...]:
    if raw is None:
        return ()
    if not isinstance(raw, (list, tuple)):
        msg = f"inspect must be sequence of (row, col), got {raw!r}"
        raise TypeError(msg)
    out: list[tuple[int, int]] = []
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            out.append((int(item[0]), int(item[1])))
        elif isinstance(item, (list, tuple)) and len(item) == 3:
            # Allow [row, start_col, end_col] span tuples directly
            row, s_col, e_col = int(item[0]), int(item[1]), int(item[2])
            out.extend((row, c) for c in range(s_col, e_col))
        else:
            msg = f"invalid inspect coordinate {item!r}"
            raise ValueError(msg)
    return tuple(out)


def _normalize_graphics(raw: object) -> tuple[GraphicsBox, ...]:
    if not raw:
        return ()
    out: list[GraphicsBox] = []
    for idx, item in enumerate(t.cast("t.Iterable[object]", raw), start=1):
        if isinstance(item, GraphicsBox):
            out.append(item)
        elif isinstance(item, dict):
            proto = str(item.get("protocol", "kitty"))
            lit_proto: t.Literal["sixel", "kitty"] = (
                "sixel" if proto == "sixel" else "kitty"
            )
            out.append(
                GraphicsBox(
                    placement_id=int(item.get("id", idx)),
                    protocol=lit_proto,
                    row=int(item.get("row", 0)),
                    col=int(item.get("col", 0)),
                    rows=int(item.get("rows", 1)),
                    cols=int(item.get("cols", 1)),
                    label=str(item.get("label", "")),
                )
            )
        else:
            # Duck-type libvt.graphics.ImagePlacement (placement_id, abs_row, col, ...)
            proto_attr = getattr(getattr(item, "protocol", None), "value", None)
            if proto_attr is None:
                proto_attr = str(getattr(item, "protocol", "kitty")).lower()
            lit_proto = "sixel" if "sixel" in str(proto_attr) else "kitty"
            out.append(
                GraphicsBox(
                    placement_id=int(getattr(item, "placement_id", idx)),
                    protocol=lit_proto,
                    row=int(getattr(item, "abs_row", getattr(item, "origin_row", 0))),
                    col=int(getattr(item, "col", getattr(item, "origin_col", 0))),
                    rows=int(getattr(item, "rows", 1)),
                    cols=int(getattr(item, "cols", 1)),
                    label=f"#{getattr(item, 'image_id', idx)} {lit_proto.upper()}",
                )
            )
    return tuple(out)


def _synthesize_json_spec_python(
    raw_spec: dict[str, object], params: dict[str, object]
) -> str:
    """Turn a ``*.vt-example.json`` spec into clean executable Python + directives."""
    rows = int(t.cast("int", params.get("rows", raw_spec.get("rows", 6))))
    cols = int(t.cast("int", params.get("cols", raw_spec.get("cols", 34))))
    title = str(raw_spec.get("title", "Example"))
    out_lines: list[str] = [
        f'"""{title}."""',
        "",
        "import libvt",
        "",
    ]
    steps = t.cast("list[dict[str, object]]", raw_spec.get("steps", []))
    for idx, step in enumerate(steps, start=1):
        tip = str(step.get("tip", f"Step {idx}"))
        caption = str(step.get("caption", tip))
        action = str(step.get("action", "feed"))
        if action == "init":
            init_call = f"libvt.Terminal(rows={rows}, cols={cols})"
            out_lines.append(
                f"# @step: tip={tip!r}, caption={caption!r}, "
                f"call={init_call!r}, returns='Terminal'"
            )
            out_lines.append(f"term = libvt.Terminal(rows={rows}, cols={cols})")
            out_lines.append(
                "# @capture: target=term, result={'rows': term.rows, 'cols': term.cols}"
            )
            out_lines.append("")
        elif action == "feed":
            raw_feed = str(step["feed"]).format(**params)
            feed_bytes = (
                raw_feed.encode("utf-8").decode("unicode_escape").encode("latin-1")
            )
            out_lines.append(
                f"# @step: tip={tip!r}, caption={caption!r}, "
                f"call='term.feed(...)', returns='None'"
            )
            var_name = f"chunk_{idx}"
            out_lines.append(f"{var_name} = {feed_bytes!r}")
            out_lines.append(f"term.feed({var_name})")
            inspect_raw = step.get("inspect")
            cap_parts = ["target=term", f"trace={var_name}"]
            if inspect_raw is not None:
                if "style_cell" in step:
                    r_c = t.cast("list[int]", step["style_cell"])
                    out_lines.append(f"cell_{idx} = term[{r_c[0]}, {r_c[1]}]")
                    cap_parts.append(f"inspect={inspect_raw!r}")
                    cap_parts.append(
                        f"result={{'text': cell_{idx}.text, "
                        f"'fg': repr(cell_{idx}.style.fg), "
                        f"'underline': cell_{idx}.style.underline.name}}"
                    )
                else:
                    cap_parts.append(f"inspect={inspect_raw!r}")
                    cap_parts.append("result={'lines': [l for l in term.lines if l]}")
            else:
                cap_parts.append("result={'lines': [l for l in term.lines if l]}")
            out_lines.append(f"# @capture: {', '.join(cap_parts)}")
            out_lines.append("")
    return "\n".join(out_lines).rstrip() + "\n"


@dataclass(slots=True)
class _ParsedStepBlock:
    step_kw: dict[str, ast.expr]
    capture_kw: dict[str, ast.expr]
    code_lines: list[str]
    start_line: int = 0
    end_line: int = 0


def _split_clean_source_and_blocks(
    body_text: str,
    *,
    params: dict[str, object],
    origin: str,
) -> tuple[str, dict[str, ast.expr] | None, list[str], list[_ParsedStepBlock]]:
    """Strip directives, substitute ``@param:``, and return clean code + step spans."""
    preamble: list[str] = []
    blocks: list[_ParsedStepBlock] = []
    step0_kw: dict[str, ast.expr] | None = None
    current_block: _ParsedStepBlock | None = None

    raw_lines = body_text.splitlines()
    # Skip leading empty lines right after '# ///'
    idx = 0
    while idx < len(raw_lines) and not raw_lines[idx].strip():
        idx += 1

    for raw in raw_lines[idx:]:
        m_step0 = _STEP0_DIRECTIVE.match(raw)
        if m_step0:
            step0_kw = _parse_kw_directive(m_step0.group(1), origin=origin)
            continue

        m_step = _STEP_DIRECTIVE.match(raw)
        if m_step:
            kw = _parse_kw_directive(m_step.group(1), origin=origin)
            current_block = _ParsedStepBlock(step_kw=kw, capture_kw={}, code_lines=[])
            blocks.append(current_block)
            continue

        m_cap = _CAPTURE_DIRECTIVE.match(raw)
        if m_cap:
            if current_block is None:
                msg = f"{origin}: # @capture: appeared before first # @step:"
                raise ValueError(msg)
            current_block.capture_kw = _parse_kw_directive(
                m_cap.group(1), origin=origin
            )
            continue

        line_out = raw
        m_param = _PARAM_LINE.match(raw)
        if m_param:
            var_name = m_param.group(1)
            param_key = m_param.group(3)
            val_src = (
                repr(params[param_key]) if param_key in params else m_param.group(2)
            )
            line_out = f"{var_name} = {val_src}"

        if current_block is None:
            preamble.append(line_out)
        else:
            current_block.code_lines.append(line_out)

    # Assemble clean display/executable Python and assign exact 1-based line spans
    display_lines: list[str] = []

    def _trim_outer_blanks(chunk: list[str]) -> list[str]:
        s = 0
        e = len(chunk)
        while s < e and not chunk[s].strip():
            s += 1
        while e > s and not chunk[e - 1].strip():
            e -= 1
        return chunk[s:e]

    clean_preamble = _trim_outer_blanks(preamble)
    if clean_preamble:
        display_lines.extend(clean_preamble)

    for block in blocks:
        inner = _trim_outer_blanks(block.code_lines)
        if not inner:
            msg = f"{origin}: empty code block in # @step"
            raise ValueError(msg)
        if display_lines:
            display_lines.append("")
        block.start_line = len(display_lines) + 1
        display_lines.extend(inner)
        block.end_line = len(display_lines)

    return ("\n".join(display_lines), step0_kw, clean_preamble, blocks)


def _build_diff_view(
    cap: dict[str, ast.expr],
    ns: dict[str, object],
    *,
    step_idx: int,
    target_obj: object,
    encode_view: t.Callable[[TerminalFrame], dict[str, object]],
) -> dict[str, object]:
    before_tgt = _eval_expr_in_ns(cap.get("before"), ns, default=None)
    after_tgt = _eval_expr_in_ns(cap.get("after"), ns, default=target_obj)
    before_label = str(
        _eval_expr_in_ns(cap.get("before_label"), ns, default="Expected / Before")
    )
    after_label = str(
        _eval_expr_in_ns(cap.get("after_label"), ns, default="Actual / After")
    )
    raw_diff_lines = _eval_expr_in_ns(cap.get("diff_lines"), ns, default=[])
    diff_lines: list[dict[str, str]] = []
    for dl in t.cast("t.Iterable[object]", raw_diff_lines):
        if isinstance(dl, dict):
            diff_lines.append(
                {
                    "kind": str(dl.get("kind", "ctx")),
                    "text": str(dl.get("text", "")),
                }
            )
            continue
        line_s = str(dl)
        if line_s.startswith(("---", "+++", "@@")):
            lk = "hdr"
        elif line_s.startswith("+"):
            lk = "add"
        elif line_s.startswith("-"):
            lk = "del"
        else:
            lk = "ctx"
        diff_lines.append({"kind": lk, "text": line_s})
    before_view = (
        encode_view(
            capture_terminal_frame(
                before_tgt,
                step=step_idx,
                rows=before_tgt.rows,
                cols=before_tgt.cols,
            )
        )
        if isinstance(before_tgt, (Terminal, Snapshot, RegionView))
        else None
    )
    after_view = (
        encode_view(
            capture_terminal_frame(
                after_tgt,
                step=step_idx,
                rows=after_tgt.rows,
                cols=after_tgt.cols,
            )
        )
        if isinstance(after_tgt, (Terminal, Snapshot, RegionView))
        else None
    )
    return {
        "kind": "diff",
        "beforeLabel": before_label,
        "afterLabel": after_label,
        "before": before_view,
        "after": after_view,
        "lines": diff_lines,
    }


def _build_bytes_view(
    cap: dict[str, ast.expr],
    ns: dict[str, object],
    *,
    tip: str,
    vt_trace: tuple[tuple[str, str, str], ...],
) -> dict[str, object]:
    raw_chunks = _eval_expr_in_ns(cap.get("chunks"), ns, default=[])
    chunks_out: list[dict[str, object]] = []
    for item in t.cast("t.Iterable[object]", raw_chunks):
        if isinstance(item, dict):
            b_raw = item.get("bytes", b"")
            b_bytes = (
                bytes(b_raw)
                if isinstance(b_raw, (bytes, bytearray, memoryview))
                else str(b_raw).encode("utf-8")
            )
            chunks_out.append(
                {
                    "label": str(item.get("label", "chunk")),
                    "hex": " ".join(f"{b:02x}" for b in b_bytes[:48])
                    + (" ..." if len(b_bytes) > 48 else ""),
                    "repr": repr(b_bytes),
                    "size": len(b_bytes),
                }
            )
    raw_tokens = _eval_expr_in_ns(cap.get("tokens"), ns, default=None)
    tokens_out: list[list[str]] = (
        [
            [str(a), str(b), str(c)]
            for a, b, c in t.cast(
                "t.Iterable[tuple[object, object, object]]", raw_tokens
            )
        ]
        if raw_tokens is not None
        else [[k, m, s] for k, m, s in vt_trace]
    )
    return {
        "kind": "bytes",
        "title": str(_eval_expr_in_ns(cap.get("title"), ns, default=tip)),
        "chunks": chunks_out,
        "tokens": tokens_out,
    }


def _build_events_view(
    cap: dict[str, ast.expr],
    ns: dict[str, object],
    *,
    tip: str,
) -> dict[str, object]:
    raw_items = _eval_expr_in_ns(cap.get("items"), ns, default=[])
    items_out: list[dict[str, object]] = []
    for it in t.cast("t.Iterable[object]", raw_items):
        if isinstance(it, dict):
            fields = _json_safe(it.get("fields", {}))
            items_out.append(
                {
                    "kind": str(it.get("kind", "Event")),
                    "badge": str(it.get("badge", "EVENT")),
                    "detail": str(it.get("detail", "")),
                    "fields": fields if isinstance(fields, dict) else {},
                }
            )
    return {
        "kind": "events",
        "title": str(_eval_expr_in_ns(cap.get("title"), ns, default=tip)),
        "items": items_out,
    }


def _mro_qualnames(cls: type[t.Any]) -> list[str]:
    """Return qualified names along *cls*'s MRO excluding ``builtins.object``."""
    out: list[str] = []
    for base in cls.__mro__:
        if base is object:
            continue
        mod = getattr(base, "__module__", "")
        qn = getattr(base, "__qualname__", "") or getattr(base, "__name__", "")
        if mod and qn and "<locals>" not in qn:
            out.append(f"{mod}.{qn}")
    return out


def _collect_call_subexprs(node: ast.AST, out: list[ast.expr]) -> None:
    """Collect attribute and subscript receiver expressions inside *node*."""
    out.extend(
        child.value
        for child in ast.walk(node)
        if isinstance(child, (ast.Attribute, ast.Subscript))
        and not isinstance(child.value, ast.Name)
    )


def _resolve_call_expr_return_mro(
    call_node: ast.Call,
    ns: dict[str, object],
) -> list[str]:
    """Infer MRO qualnames returned by a zero/simple method call expression."""
    if not isinstance(call_node.func, ast.Attribute):
        return []
    receiver_expr = call_node.func.value
    if any(isinstance(n, ast.Call) for n in ast.walk(receiver_expr)):
        return []
    eval_errors = (
        NameError,
        AttributeError,
        TypeError,
        KeyError,
        IndexError,
        ValueError,
        SyntaxError,
    )
    try:
        receiver_val = eval(
            compile(ast.Expression(body=receiver_expr), "<vt-hint>", "eval"),
            ns,
            ns,
        )
    except eval_errors:
        return []
    attr_name = call_node.func.attr
    cls = receiver_val if isinstance(receiver_val, type) else type(receiver_val)
    member = None
    for base in cls.__mro__:
        if attr_name in base.__dict__:
            member = base.__dict__[attr_name]
            break
    if member is None:
        return []
    fn = getattr(member, "__func__", member)
    mod_name = getattr(fn, "__module__", "")
    mod_ns = vars(sys.modules[mod_name]) if mod_name in sys.modules else {}
    try:
        hints = t.get_type_hints(fn, globalns=mod_ns)
        ret = hints.get("return")
    except (NameError, TypeError, AttributeError, ValueError):
        ann = getattr(fn, "__annotations__", {})
        ret_raw = ann.get("return") if isinstance(ann, dict) else None
        if isinstance(ret_raw, str):
            ret = mod_ns.get(ret_raw) or ns.get(ret_raw)
        elif isinstance(ret_raw, type):
            ret = ret_raw
        else:
            ret = None
    if isinstance(ret, type):
        return _mro_qualnames(ret)
    if isinstance(ret, str) and "." not in ret:
        return [ret]
    return []


def _extract_step_symbol_hints(
    ns: dict[str, object],
    call_sig: str,
) -> dict[str, dict[str, list[str]]]:
    """Capture symbol, variable-type, and subexpression type hints from *ns*."""
    symbols: dict[str, list[str]] = {}
    var_types: dict[str, list[str]] = {}
    expr_types: dict[str, list[str]] = {}

    for name, val in ns.items():
        if name.startswith("__") and name.endswith("__"):
            continue
        if isinstance(val, types.ModuleType):
            symbols[name] = [val.__name__]
        elif isinstance(val, type):
            mro = _mro_qualnames(val)
            if mro:
                symbols[name] = mro
        elif callable(val):
            mod = getattr(val, "__module__", None)
            qn = getattr(val, "__qualname__", None) or getattr(val, "__name__", None)
            if (
                isinstance(mod, str)
                and isinstance(qn, str)
                and mod
                and "<locals>" not in qn
            ):
                bound_self = getattr(val, "__self__", None)
                if mod == "builtins" and bound_self is not None:
                    self_cls = type(bound_self)
                    if self_cls.__module__ != "builtins":
                        symbols[name] = [f"{self_cls.__module__}.{qn}"]
                    else:
                        symbols[name] = [qn]
                else:
                    symbols[name] = [f"{mod}.{qn}"]
        else:
            val_cls = type(val)
            if val_cls.__module__ != "builtins":
                mro = _mro_qualnames(val_cls)
                if mro:
                    var_types[name] = mro

    expr_src = call_sig.strip()
    parsed: ast.Expression | None = None
    try:
        parsed = ast.parse(expr_src, mode="eval")
    except SyntaxError:
        if " (" in expr_src:
            try:
                parsed = ast.parse(expr_src.split(" (", 1)[0], mode="eval")
            except SyntaxError:
                parsed = None
    if parsed is not None:
        subexprs: list[ast.expr] = []
        _collect_call_subexprs(parsed.body, subexprs)
        eval_errors = (
            NameError,
            AttributeError,
            TypeError,
            KeyError,
            IndexError,
            ValueError,
            SyntaxError,
        )
        for sub in subexprs:
            key = ast.unparse(sub)
            if key in expr_types:
                continue
            if any(isinstance(n, ast.Call) for n in ast.walk(sub)):
                if isinstance(sub, ast.Call):
                    mro = _resolve_call_expr_return_mro(sub, ns)
                    if mro:
                        expr_types[key] = mro
            else:
                try:
                    sub_val = eval(
                        compile(ast.Expression(body=sub), "<vt-hint>", "eval"),
                        ns,
                        ns,
                    )
                except eval_errors:
                    sub_val = None
                if sub_val is None:
                    continue
                if isinstance(sub_val, type):
                    mro = _mro_qualnames(sub_val)
                elif isinstance(sub_val, types.ModuleType):
                    mro = [sub_val.__name__]
                else:
                    sub_cls = type(sub_val)
                    mro = (
                        _mro_qualnames(sub_cls)
                        if sub_cls.__module__ != "builtins"
                        else []
                    )
                if mro:
                    expr_types[key] = mro

    return {
        "symbols": symbols,
        "var_types": var_types,
        "expr_types": expr_types,
    }


def _execute_and_compile(
    spec: ExampleSpec,
    variant: DemoVariant,
) -> CompiledVariant:
    """Execute one ``(ExampleSpec, DemoVariant)`` live and build Schema v1 payload."""
    origin = f"{spec.path}:{variant.id}"
    if spec.kind == "py":
        raw_text = spec.path.read_text(encoding="utf-8")
        _, body_start = _extract_toml_header(raw_text, origin=origin)
        body_text = "\n".join(raw_text.splitlines()[body_start:])
    else:
        raw_spec = json.loads(spec.path.read_text(encoding="utf-8"))
        body_text = _synthesize_json_spec_python(raw_spec, variant.params)

    source, step0_kw, preamble_lines, blocks = _split_clean_source_and_blocks(
        body_text, params=variant.params, origin=origin
    )
    if not blocks:
        msg = f"{origin}: at least one # @step: is required"
        raise ValueError(msg)

    rows = int(t.cast("int", variant.params.get("rows", spec.rows)))
    cols = int(t.cast("int", variant.params.get("cols", spec.cols)))

    ns: dict[str, object] = {
        "__name__": f"vt_example_{spec.id}",
        "__file__": str(spec.path),
    }
    if preamble_lines:
        pre_src = "\n".join(preamble_lines)
        exec(compile(pre_src, origin, "exec"), ns, ns)  # noqa: S102

    styles: list[dict[str, str]] = [{"css": "", "cls": ""}]
    style_index: dict[tuple[str, str], int] = {("", ""): 0}
    links: list[str] = []
    link_index: dict[str, int] = {}

    def _build_terminal_step_view(
        frame: TerminalFrame,
    ) -> dict[str, object]:
        return encode_terminal_view(
            frame,
            styles=styles,
            style_index=style_index,
            links=links,
            link_index=link_index,
        )

    # Build Step 0 (idle resting baseline before first step)
    s0_tip = str(
        _eval_literal_kw(
            step0_kw.get("tip") if step0_kw else None,
            default="Before first call",
            origin=origin,
        )
    )
    s0_caption = str(
        _eval_literal_kw(
            step0_kw.get("caption") if step0_kw else None,
            default="No call has run yet.",
            origin=origin,
        )
    )
    s0_call = str(
        _eval_literal_kw(
            step0_kw.get("call") if step0_kw else None,
            default="Before first call",
            origin=origin,
        )
    )
    s0_frame = capture_terminal_frame(None, step=0, rows=rows, cols=cols)
    s0_result_obj: object = {}
    s0_view = _build_terminal_step_view(s0_frame)

    steps_list: list[DemoStep] = [
        DemoStep(
            index=0,
            lines=(0, 0),
            call=s0_call,
            return_type="None",
            short_tip=s0_tip,
            caption=s0_caption,
            result_json=_format_compact_json(s0_result_obj),
            vt_trace=(),
            frame=s0_frame,
            view_dict=s0_view,
            result_value=s0_result_obj,
        )
    ]
    step_hints_list: list[dict[str, dict[str, list[str]]]] = [
        {"symbols": {}, "var_types": {}, "expr_types": {}}
    ]

    for step_idx, block in enumerate(blocks, start=1):
        step_src = "\n".join(source.splitlines()[block.start_line - 1 : block.end_line])
        # Shift AST line numbers cleanly just in case tracebacks occur
        tree = ast.parse(step_src, filename=origin, mode="exec")
        ast.increment_lineno(tree, block.start_line - 1)
        exec(compile(tree, origin, "exec"), ns, ns)  # noqa: S102

        tip = str(
            _eval_literal_kw(
                block.step_kw.get("tip"), default=f"Step {step_idx}", origin=origin
            )
        )
        caption = str(
            _eval_literal_kw(block.step_kw.get("caption"), default=tip, origin=origin)
        )
        call_sig = str(
            _eval_literal_kw(
                block.step_kw.get("call"),
                default=step_src.splitlines()[-1].strip(),
                origin=origin,
            )
        )
        ret_type = str(
            _eval_literal_kw(
                block.step_kw.get("returns"), default="None", origin=origin
            )
        )
        step_hints_list.append(_extract_step_symbol_hints(ns, call_sig))

        cap = block.capture_kw
        trace_raw = _eval_expr_in_ns(cap.get("trace"), ns, default=None)
        vt_trace: tuple[tuple[str, str, str], ...] = ()
        if isinstance(trace_raw, (bytes, bytearray, memoryview)):
            vt_trace = tuple(
                (tok.kind, tok.mnemonic, tok.summary)
                for tok in explain(bytes(trace_raw))
            )
        elif isinstance(trace_raw, str):
            vt_trace = tuple(
                (tok.kind, tok.mnemonic, tok.summary)
                for tok in explain(trace_raw.encode("utf-8"))
            )

        target_obj = _eval_expr_in_ns(cap.get("target"), ns, default=None)
        step_rows = int(
            t.cast("int", _eval_expr_in_ns(cap.get("rows"), ns, default=rows))
        )
        step_cols = int(
            t.cast("int", _eval_expr_in_ns(cap.get("cols"), ns, default=cols))
        )
        if isinstance(target_obj, (Terminal, Snapshot, RegionView)):
            step_rows, step_cols = target_obj.rows, target_obj.cols

        inspect_cells = _normalize_inspect_coords(
            _eval_expr_in_ns(cap.get("inspect"), ns, default=None)
        )
        graphics_boxes = _normalize_graphics(
            _eval_expr_in_ns(cap.get("graphics"), ns, default=None)
        )

        frame = capture_terminal_frame(
            t.cast("Terminal | Snapshot | RegionView | None", target_obj),
            step=step_idx,
            rows=step_rows,
            cols=step_cols,
            inspect_cells=inspect_cells,
            graphics=graphics_boxes,
        )

        view_kind = str(_eval_expr_in_ns(cap.get("view"), ns, default="terminal"))
        if view_kind == "diff":
            view_dict = _build_diff_view(
                cap,
                ns,
                step_idx=step_idx,
                target_obj=target_obj,
                encode_view=_build_terminal_step_view,
            )
        elif view_kind == "bytes":
            view_dict = _build_bytes_view(cap, ns, tip=tip, vt_trace=vt_trace)
        elif view_kind == "events":
            view_dict = _build_events_view(cap, ns, tip=tip)
        else:
            view_dict = _build_terminal_step_view(frame)

        result_val = _json_safe(
            _eval_expr_in_ns(cap.get("result"), ns, default={"ok": True})
        )
        result_json_str = _format_compact_json(result_val)
        steps_list.append(
            DemoStep(
                index=step_idx,
                lines=(block.start_line, block.end_line),
                call=call_sig,
                return_type=ret_type,
                short_tip=tip,
                caption=caption,
                result_json=result_json_str,
                vt_trace=vt_trace,
                frame=frame,
                view_dict=view_dict,
                result_value=result_val,
            )
        )

    code_lines = highlight_python_lines(source)
    steps_payload: list[dict[str, object]] = []
    for step in steps_list:
        res_html = highlight_json_inline(step.result_json)
        steps_payload.append(
            {
                "index": step.index,
                "lines": list(step.lines),
                "call": step.call,
                "returnType": step.return_type,
                "tip": step.short_tip,
                "caption": step.caption,
                "result": step.result_value,
                "resultHtml": res_html,
                "trace": [list(item) for item in step.vt_trace],
                "view": step.view_dict,
            }
        )

    keywords_str = " ".join(spec.keywords)
    example = DemoExample(
        id=spec.id,
        title=spec.title,
        category=spec.category,
        summary=spec.summary,
        keywords=keywords_str,
        icon=ICONS[spec.icon_name],
        icon_name=spec.icon_name,
        source=source,
        rows=rows,
        cols=cols,
        steps=tuple(steps_list),
        modules=spec.modules,
        primary_module=spec.primary_module,
        api_refs=spec.api_refs,
        variant=variant.id,
        variant_label=variant.label,
        params=variant.params,
        variants=spec.variants,
        requires=spec.requires,
        deterministic=spec.deterministic,
        order=spec.order,
    )

    body_for_digest: dict[str, object] = {
        "$schema": "../schema.v1.json#/$defs/ExamplePayload",
        "schemaVersion": SCHEMA_VERSION,
        "id": spec.id,
        "variant": variant.id,
        "variantLabel": variant.label,
        "params": _json_safe(variant.params),
        "title": spec.title,
        "category": spec.category,
        "modules": list(spec.modules),
        "primaryModule": spec.primary_module,
        "apiRefs": list(spec.api_refs),
        "summary": spec.summary,
        "icon": spec.icon_name,
        "source": source,
        "codeLines": code_lines,
        "styles": styles,
        "links": links,
        "steps": steps_payload,
    }
    digest_hex = hashlib.sha256(
        json.dumps(body_for_digest, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    digest8 = digest_hex[:8]
    payload: dict[str, object] = {
        **body_for_digest,
        "digest": f"sha256:{digest_hex[:16]}",
    }
    validate_example_payload_dict(payload)
    item_stem = spec.id if variant.id == "default" else f"{spec.id}--{variant.id}"
    rel_url = f"items/{item_stem}.{digest8}.json"
    return CompiledVariant(
        example=example,
        payload=payload,
        digest8=digest8,
        rel_url=rel_url,
        step_hints=tuple(step_hints_list),
    )


@functools.lru_cache(maxsize=1)
def _inputs_fingerprint() -> str:
    """Compute a fast fingerprint over compiler scripts and ``src/libvt``."""
    h = hashlib.sha256()
    for path in (
        REPO_ROOT / "docs" / "_ext" / "vt_player_schema.py",
        REPO_ROOT / "docs" / "_ext" / "vt_player_runner.py",
    ):
        if path.is_file():
            h.update(path.read_bytes())
    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        st = py_file.stat()
        h.update(
            f"{py_file.relative_to(REPO_ROOT)}:{st.st_mtime_ns}:{st.st_size}".encode()
        )
    return h.hexdigest()[:16]


def _cache_path(spec: ExampleSpec, variant: DemoVariant) -> pathlib.Path:
    h = hashlib.sha256()
    h.update(_inputs_fingerprint().encode("ascii"))
    h.update(spec.path.read_bytes())
    h.update(variant.id.encode("utf-8"))
    h.update(json.dumps(variant.params, sort_keys=True).encode("utf-8"))
    cache_key = h.hexdigest()[:20]
    return CACHE_DIR / f"{spec.id}--{variant.id}.{cache_key}.json"


def compile_store_item(
    spec: ExampleSpec,
    variant: DemoVariant,
    *,
    use_cache: bool = True,
) -> CompiledStoreItem:
    """Compile or load from cache the Schema v1 payload for *(spec, variant)*."""
    cache_file = (
        _cache_path(spec, variant) if (use_cache and spec.deterministic) else None
    )
    if cache_file is not None and cache_file.is_file():
        cached = json.loads(cache_file.read_text(encoding="utf-8"))
        payload = t.cast("dict[str, object]", cached["payload"])
        validate_example_payload_dict(payload)
        raw_hints = cached.get("stepHints")
        step_hints = tuple(raw_hints) if isinstance(raw_hints, list) else ()
        return CompiledStoreItem(
            spec=spec,
            variant=variant,
            payload=payload,
            digest8=str(cached["digest8"]),
            rel_url=str(cached["rel_url"]),
            step_hints=step_hints,
        )

    compiled = _execute_and_compile(spec, variant)
    if cache_file is not None:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(
            json.dumps(
                {
                    "digest8": compiled.digest8,
                    "rel_url": compiled.rel_url,
                    "payload": compiled.payload,
                    "stepHints": list(compiled.step_hints),
                },
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
    return CompiledStoreItem(
        spec=spec,
        variant=variant,
        payload=compiled.payload,
        digest8=compiled.digest8,
        rel_url=compiled.rel_url,
        step_hints=compiled.step_hints,
    )


def compile_variant(
    spec: ExampleSpec,
    variant: DemoVariant,
    *,
    use_cache: bool = True,
) -> CompiledVariant:
    """Compile *(spec, variant)* live for runtime inspection and SSR rendering."""
    compiled = _execute_and_compile(spec, variant)
    if use_cache and spec.deterministic:
        cache_file = _cache_path(spec, variant)
        if not cache_file.is_file():
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(
                json.dumps(
                    {
                        "digest8": compiled.digest8,
                        "rel_url": compiled.rel_url,
                        "payload": compiled.payload,
                        "stepHints": list(compiled.step_hints),
                    },
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )
    return compiled


@functools.lru_cache(maxsize=4)
def _compile_all_cached(
    examples_root: pathlib.Path,
    skip_optional_extras: bool,
) -> tuple[dict[str, object], tuple[CompiledStoreItem, ...]]:
    """Memoize cached store compilation within one build or test process."""
    return _compile_all_impl(
        examples_root, use_cache=True, skip_optional_extras=skip_optional_extras
    )


def compile_all(
    examples_root: pathlib.Path = EXAMPLES_ROOT,
    *,
    use_cache: bool = True,
    skip_optional_extras: bool = False,
) -> tuple[dict[str, object], tuple[CompiledStoreItem, ...]]:
    """Compile every runnable example + variant and build ``manifest.json``."""
    if use_cache:
        return _compile_all_cached(examples_root, skip_optional_extras)
    return _compile_all_impl(
        examples_root, use_cache=False, skip_optional_extras=skip_optional_extras
    )


def _compile_all_impl(
    examples_root: pathlib.Path,
    *,
    use_cache: bool,
    skip_optional_extras: bool,
) -> tuple[dict[str, object], tuple[CompiledStoreItem, ...]]:
    """Discover, execute, and assemble manifest + payloads for *examples_root*."""
    specs = discover_example_specs(examples_root)
    compiled_all: list[CompiledStoreItem] = []
    manifest_examples: list[dict[str, object]] = []
    used_icons: dict[str, str] = {}

    for spec in specs:
        ok, _reason = variant_requirements_met(
            spec, skip_optional_extras=skip_optional_extras
        )
        if not ok:
            continue
        variant_entries: list[dict[str, object]] = []
        default_variant_id = spec.variants[0].id
        for variant in spec.variants:
            cv = compile_store_item(spec, variant, use_cache=use_cache)
            compiled_all.append(cv)
            if variant.default:
                default_variant_id = variant.id
            variant_entries.append(
                {
                    "id": variant.id,
                    "label": variant.label,
                    "url": cv.rel_url,
                    "digest": str(cv.payload["digest"]),
                    "default": variant.default,
                }
            )
        used_icons[spec.icon_name] = ICONS[spec.icon_name]
        manifest_examples.append(
            {
                "id": spec.id,
                "title": spec.title,
                "category": spec.category,
                "modules": list(spec.modules),
                "primaryModule": spec.primary_module,
                "apiRefs": list(spec.api_refs),
                "summary": spec.summary,
                "keywords": list(spec.keywords),
                "icon": spec.icon_name,
                "defaultVariant": default_variant_id,
                "variants": variant_entries,
            }
        )

    default_id = (
        "walkthrough"
        if any(e["id"] == "walkthrough" for e in manifest_examples)
        else str(manifest_examples[0]["id"])
    )
    manifest: dict[str, object] = {
        "$schema": "./schema.v1.json#/$defs/Manifest",
        "schemaVersion": SCHEMA_VERSION,
        "defaultId": default_id,
        "icons": used_icons,
        "examples": manifest_examples,
    }
    validate_manifest_dict(manifest)
    return (manifest, tuple(compiled_all))


def write_static_store(
    out_dir: pathlib.Path,
    *,
    examples_root: pathlib.Path = EXAMPLES_ROOT,
    use_cache: bool = True,
    precompiled: tuple[dict[str, object], tuple[CompiledStoreItem, ...]] | None = None,
) -> tuple[dict[str, object], tuple[CompiledStoreItem, ...]]:
    """Emit ``schema.v1.json``, ``manifest.json``, and ``items/*.json`` in *out_dir*."""
    if precompiled is not None:
        manifest, compiled = precompiled
    else:
        manifest, compiled = compile_all(examples_root, use_cache=use_cache)
    items_dir = out_dir / "items"
    items_dir.mkdir(parents=True, exist_ok=True)
    expected_names: set[str] = set()
    for cv in compiled:
        rel = pathlib.PurePosixPath(cv.rel_url)
        dest = out_dir / rel
        expected_names.add(dest.name)
        encoded = json.dumps(cv.payload, separators=(",", ":"))
        if not dest.exists() or dest.read_text(encoding="utf-8") != encoded:
            dest.write_text(encoded, encoding="utf-8")
    # Remove stale hashed item files when editing examples locally
    for existing in items_dir.glob("*.json"):
        if existing.name not in expected_names:
            existing.unlink()

    schema_path = out_dir / "schema.v1.json"
    schema_text = json.dumps(export_json_schema(), indent=2) + "\n"
    if (
        not schema_path.exists()
        or schema_path.read_text(encoding="utf-8") != schema_text
    ):
        schema_path.write_text(schema_text, encoding="utf-8")

    manifest_path = out_dir / "manifest.json"
    manifest_text = json.dumps(manifest, separators=(",", ":"))
    if (
        not manifest_path.exists()
        or manifest_path.read_text(encoding="utf-8") != manifest_text
    ):
        manifest_path.write_text(manifest_text, encoding="utf-8")
    return (manifest, compiled)


def _main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="vt_player_runner")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    p_run = sub.add_parser("run")
    p_run.add_argument("id")
    p_run.add_argument("--variant", default=None)
    p_build = sub.add_parser("build")
    p_build.add_argument("out_dir", type=pathlib.Path)
    sub.add_parser("validate")

    args = parser.parse_args(argv)
    if args.cmd == "list":
        for spec in discover_example_specs():
            variants = ", ".join(v.id for v in spec.variants)
            sys.stdout.write(f"{spec.id:24s} [{spec.primary_module}] ({variants})\n")
        return 0
    if args.cmd == "run":
        for spec in discover_example_specs():
            if spec.id == args.id:
                var = (
                    next((v for v in spec.variants if v.id == args.variant), None)
                    if args.variant
                    else spec.variants[0]
                )
                if var is None:
                    sys.stderr.write(f"Unknown variant {args.variant!r}\n")
                    return 2
                cv = compile_variant(spec, var, use_cache=False)
                sys.stdout.write(json.dumps(cv.payload, indent=2) + "\n")
                return 0
        sys.stderr.write(f"Unknown example {args.id!r}\n")
        return 2
    if args.cmd == "build":
        manifest, compiled = write_static_store(args.out_dir)
        sys.stdout.write(
            f"Built {len(t.cast('list[object]', manifest['examples']))} examples "
            f"({len(compiled)} variants) -> {args.out_dir}\n"
        )
        return 0
    if args.cmd == "validate":
        from docs._ext.vt_player_schema import validate_with_pydantic

        manifest, compiled = compile_all(use_cache=False)
        validate_with_pydantic(manifest, (cv.payload for cv in compiled))
        sys.stdout.write(f"Validated {len(compiled)} variants.\n")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(_main())
