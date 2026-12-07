"""Generate hierarchical SEO recipe pages and index for ``docs/examples/``.

Turns every container file under ``docs/examples/`` (``.py`` with
``# /// vt-example`` TOML headers and ``*.vt-example.json``) into a
Sphinx-indexed documentation hierarchy:

- ``docs/examples/index.md``: searchable Examples & Recipes directory
- ``docs/examples/<topic>/index.md``: topic landing page and toctree
- ``docs/examples/<topic>/<example-id>.md``: self-documenting recipe page
  (``How to ... in Python`` H1, top interactive player, full runnable code,
  step-by-step walkthrough, API cross-references, and related recipes)

Plus, on recipe and index HTML pages:

- Right-sidebar sticky output preview card synchronized with the top player
- Schema.org ``TechArticle`` / ``CollectionPage`` + ``BreadcrumbList`` JSON-LD
- GitHub "View this page" / "Edit this page" links pointing to the authored
  container file rather than generated Markdown
"""

from __future__ import annotations

import contextlib
import dataclasses
import functools
import html
import json
import pathlib
import re
import typing as t
import weakref
from collections.abc import Mapping

from docutils import nodes
from sphinx.util.docutils import SphinxDirective

from docs._ext.vt_player import (
    _compute_doc_prefix_for_doc,
    _enrich_store_for_sphinx,
    _render_sig_runs_html,
    _render_step_view_html,
    _runs_from_json,
)
from docs._ext.vt_player_runner import (
    EXAMPLES_ROOT,
    ExampleSpec,
    compile_variant,
    discover_example_specs,
    variant_requirements_met,
)

if t.TYPE_CHECKING:
    from sphinx.application import Sphinx
    from sphinx.util.typing import ExtensionMetadata

    from docs._ext.vt_player_runner import CompiledStoreItem

_GENERATED_MARKER = "<!-- generated: vt_examples -->"
_RECIPE_DESC_MAX = 200
_API_ROOT = pathlib.Path(__file__).resolve().parents[1] / "api"
_APP_RECIPE_MAPS: weakref.WeakKeyDictionary[
    object, dict[str, tuple[ExampleSpec, RecipeMeta]]
] = weakref.WeakKeyDictionary()


@dataclasses.dataclass(frozen=True, slots=True)
class TopicSpec:
    """One top-level section in the Examples & Recipes sidebar tree."""

    slug: str
    nav_title: str
    seo_title: str
    summary: str
    order: int


@dataclasses.dataclass(frozen=True, slots=True)
class RecipeMeta:
    """Resolved SEO, navigation, and taxonomy metadata for one container."""

    example_id: str
    topic: TopicSpec
    nav_title: str
    recipe_title: str
    seo_description: str
    docname: str
    container_relpath: str


TOPICS: tuple[TopicSpec, ...] = (
    TopicSpec(
        slug="terminal-basics",
        nav_title="Terminal Basics",
        seo_title="Terminal Emulation & Snapshot Recipes in Python",
        summary=(
            "Feed VT byte streams, inspect styled cells and cursors, handle "
            "alternate screens, search scrollback, and track dirty rows."
        ),
        order=1,
    ),
    TopicSpec(
        slug="parsing-styling",
        nav_title="Parsing & Styling",
        seo_title="ANSI & VT500 Parsing, Styling, and Export Recipes in Python",
        summary=(
            "Strip ANSI escapes cleanly, explain VT tokens, parse split byte "
            "chunks, inspect SGR colors, query DEC modes, and export HTML or VT."
        ),
        order=2,
    ),
    TopicSpec(
        slug="testing",
        nav_title="Terminal Testing",
        seo_title="Terminal Testing & Snapshot Assertion Recipes in Python",
        summary=(
            "Assert boxed terminal output inline, diff frames with scrubbers, "
            "record trailing bytes, and integrate pytest or Syrupy snapshots."
        ),
        order=3,
    ),
    TopicSpec(
        slug="subprocesses-async",
        nav_title="Subprocesses & Async",
        seo_title="PTY Subprocess & Asyncio Terminal Recipes in Python",
        summary=(
            "Spawn interactive PTY child processes, wait for prompts, send input "
            "lines atomically, and drive asyncio streams or async POSIX PTYs."
        ),
        order=4,
    ),
    TopicSpec(
        slug="protocols-events",
        nav_title="Protocols & Events",
        seo_title="Terminal Protocol, Input & Event Recipes in Python",
        summary=(
            "Encode mode-aware key and mouse input, inspect OSC 8 links and "
            "title events, track OSC 7501 status, and detect SIXEL/Kitty graphics."
        ),
        order=5,
    ),
    TopicSpec(
        slug="tmux",
        nav_title="tmux Integration",
        seo_title="tmux Pane, Profile & Control Mode Recipes in Python",
        summary=(
            "Composite split tmux windows from capture-pane output, configure "
            "inner-pane profiles, and parse tmux -CC control mode streams."
        ),
        order=6,
    ),
    TopicSpec(
        slug="configuration",
        nav_title="Profiles & Limits",
        seo_title="Host Profile & Security Policy Recipes in Python",
        summary=(
            "Compare xterm, Kitty, and Linux console host profiles, enforce "
            "resource limits, and handle typed policy exceptions."
        ),
        order=7,
    ),
)

_TOPICS_BY_SLUG: dict[str, TopicSpec] = {t_.slug: t_ for t_ in TOPICS}

_CATEGORY_DEFAULT_TOPIC: dict[str, str] = {
    "Core": "terminal-basics",
    "Codec": "parsing-styling",
    "Parser": "parsing-styling",
    "Style": "parsing-styling",
    "Testing": "testing",
    "Contrib": "subprocesses-async",
    "Async": "subprocesses-async",
    "Protocols": "protocols-events",
    "Events & Export": "protocols-events",
    "Config": "configuration",
}

# Curated recipe metadata indexed by container id. Container files can override
# ``topic``, ``nav_title``, ``recipe_title``, and ``seo_description`` in their
# own TOML/JSON header; any newly added container also gets clean defaults.
_CURATED_RECIPES: dict[str, tuple[str, str, str, str]] = {
    "walkthrough": (
        "terminal-basics",
        "Terminal walkthrough",
        "How to emulate a terminal in Python with libvt",
        (
            "Parse ANSI/VT500 escape sequences, render truecolor SGR and curly "
            "underlines, read DSR replies, handle ?2026 sync frames, and capture "
            "a Snapshot in Python."
        ),
    ),
    "snapshots": (
        "terminal-basics",
        "Feed & snapshots",
        "How to feed VT bytes and capture terminal snapshots in Python",
        (
            "Feed UTF-8 ANSI sequences into Terminal, inspect committed vs live "
            "text lines, read cursor coordinates, and check immutable cell styles "
            "in Python."
        ),
    ),
    "alt-screen-tui": (
        "terminal-basics",
        "Alternate screen",
        "How to inspect alternate screen TUIs (?1049) in Python",
        (
            "Track DECSET ?1049h / ?1049l transitions between primary shell "
            "scrollback and full-screen alternate TUI buffers in Python with "
            "ScreenSet."
        ),
    ),
    "scrollback-reflow": (
        "terminal-basics",
        "Scrollback & reflow",
        "How to search terminal scrollback and resize reflow in Python",
        (
            "Page through bounded RLE terminal scrollback with viewport(), match "
            "cells with find_cells(), and control wrap-on-resize reflow in Python."
        ),
    ),
    "incremental-deltas": (
        "terminal-basics",
        "Incremental deltas",
        "How to track dirty terminal rows with sync tokens in Python",
        (
            "Acquire a SyncToken baseline and compute minimal ScreenDelta dirty "
            "row updates across terminal feeds using changes_since() in Python."
        ),
    ),
    "views-slicing": (
        "terminal-basics",
        "Region slicing",
        "How to slice terminal regions and read styled rows in Python",
        (
            "Slice bounded rectangular RegionView panels, extract styled RowRun "
            "segments, and inspect RowView cells from a headless terminal in Python."
        ),
    ),
    "render-strip-explain": (
        "parsing-styling",
        "Strip & explain",
        "How to strip ANSI codes and explain VT sequences in Python",
        (
            "Compare emulated render(), regex-free strip(), and human-readable "
            "codec.explain() token traces on raw terminal byte streams in Python."
        ),
    ),
    "parser-chunking": (
        "parsing-styling",
        "VT500 parser",
        "How to parse split VT500 escape streams in Python",
        (
            "Use the sans-I/O Parser state machine in Python to decode Print, "
            "CSI, and OSC actions across arbitrary UTF-8 and escape boundaries."
        ),
    ),
    "style-sgr-palette": (
        "parsing-styling",
        "SGR & truecolor",
        "How to parse 256-color, truecolor RGB, and underline SGR styles in Python",
        (
            "Render and inspect ANSI-16, 256-color indexed, 24-bit RGB, bold, "
            "italic, strikethrough, and curly or double SGR underline attributes in "
            "Python."
        ),
    ),
    "modes-dec-ansi": (
        "parsing-styling",
        "Terminal modes",
        "How to query and toggle DEC private terminal modes in Python",
        (
            "Inspect ModeState flags (?25 cursor, ?2026 sync output, ?2004 bracketed "
            "paste) and answer DECRPM mode queries cleanly in Python."
        ),
    ),
    "formatter-exports": (
        "parsing-styling",
        "Export HTML & VT",
        "How to export terminal screens to HTML, VT, and plain text in Python",
        (
            "Convert immutable terminal Snapshot buffers into plain text, ANSI VT "
            "sequences, or semantic HTML markup with Formatter in Python."
        ),
    ),
    "assert-screen-box": (
        "testing",
        "Box assertions",
        "How to assert terminal screen boxes and CJK alignment in Python",
        (
            "Assert rendered terminal output, wide double-width CJK graphemes, "
            "and exact cursor coordinates using assert_screen_box() in Python tests."
        ),
    ),
    "testing-diffs": (
        "testing",
        "Visual diffs",
        "How to scrub dynamic output and diff terminal frames in Python",
        (
            "Normalize dynamic paths and timestamps with vt_screen() scrubbers and "
            "render boxed line and style diffs with format_vt_diff_lines() in Python."
        ),
    ),
    "recorder-replay": (
        "testing",
        "Flight recorder",
        "How to capture trailing VT bytes with FlightRecorder in Python",
        (
            "Attach a zero-overhead FlightRecorder ring buffer or CompositeRecorder "
            "to retain raw VT output bursts and inspect failure traces in Python."
        ),
    ),
    "pytest-fixtures": (
        "testing",
        "Pytest fixtures",
        "How to test terminal apps with libvt pytest fixtures in Python",
        (
            "Inject vt_terminal, vt_factory, and vt_recorder fixtures from "
            "libvt[pytest] for isolated geometry and flight-recorded pytest assertions."
        ),
    ),
    "syrupy-snapshots": (
        "testing",
        "Syrupy snapshots",
        "How to snapshot terminal frames with Syrupy .ambr files in Python",
        (
            "Serialize scrubbed boxed terminal grids and active cell styles into "
            "deterministic .ambr snapshot files with VtSnapshotExtension in Python."
        ),
    ),
    "subprocess-pty": (
        "subprocesses-async",
        "Drive a PTY",
        "How to drive an interactive PTY subprocess in Python",
        (
            "Launch an interactive child command inside a real PTY, wait for prompt "
            "output with wait_for(), send input lines atomically, and assert exit "
            "status in Python."
        ),
    ),
    "aio-stream-transport": (
        "subprocesses-async",
        "Async streams",
        "How to drive a headless terminal over asyncio streams in Python",
        (
            "Connect AsyncTerminalStream to asyncio StreamReader and ReplyWriter "
            "transports to process live byte output without blocking in Python."
        ),
    ),
    "aio-pty-session": (
        "subprocesses-async",
        "Async POSIX PTY",
        "How to run an interactive command on an async POSIX PTY in Python",
        (
            "Spawn a POSIX pseudo-terminal command with open_pty(), consume typed "
            "async events, reply interactively, and close PtySession cleanly in Python."
        ),
    ),
    "input-protocols": (
        "protocols-events",
        "Key & mouse input",
        "How to encode keyboard, mouse, and paste input for terminals in Python",
        (
            "Encode KeyEvent, MouseEvent, and PasteEvent honoring Kitty keyboard, "
            "SGR mouse, and ?2004 bracketed paste via Terminal.encode() in Python."
        ),
    ),
    "osc-events-export": (
        "protocols-events",
        "OSC 8 & events",
        "How to read terminal events and OSC 8 hyperlinks in Python",
        (
            "Drain typed TitleChanged and Bell events, inspect per-cell OSC 8 "
            "hyperlinks, and export styled HTML snapshots from libvt in Python."
        ),
    ),
    "status-osc-7501": (
        "protocols-events",
        "OSC 7501 status",
        "How to track OSC 7501 and OSC 9;4 progress events in Python",
        (
            "Consume Rex OSC 7501 agent status updates and OSC 9;4 taskbar progress "
            "through ProgramStatusStore and ProgramStatusChanged events in Python."
        ),
    ),
    "graphics-placements": (
        "protocols-events",
        "SIXEL & Kitty",
        "How to track SIXEL and Kitty APC G image placements in Python",
        (
            "Inspect SIXEL and Kitty APC G inline graphic placements, grid bounds, "
            "and identifiers alongside terminal text using GraphicsTracker in Python."
        ),
    ),
    "tmux-composite": (
        "tmux",
        "Composite panes",
        "How to composite split tmux pane captures into one screen in Python",
        (
            "Decode tmux capture-pane -e output and composite multi-pane window "
            "layouts with box dividers into a unified Snapshot in Python."
        ),
    ),
    "tmux-profile": (
        "tmux",
        "tmux profile",
        "How to configure inner-pane tmux terminal profiles in Python",
        (
            "Build version-aware tmux host profiles controlling overline SGR, DCS "
            "passthrough, and observer Policy settings in Python."
        ),
    ),
    "tmux-control": (
        "tmux",
        "Control mode",
        "How to parse tmux -CC control mode output streams in Python",
        (
            "Stream tmux -CC stdout frames (%output, %layout-change) through "
            "TmuxControlParser and synchronize TmuxPaneSync state in Python."
        ),
    ),
    "profiles-comparison": (
        "configuration",
        "Host profiles",
        "How to emulate xterm, Kitty, and Linux console profiles in Python",
        (
            "Compare XTERM_PROFILE, KITTY_PROFILE, and LINUX_CONSOLE_PROFILE DA1 "
            "and XTVERSION query replies and capability flags in Python."
        ),
    ),
    "limits-and-errors": (
        "configuration",
        "Policy & limits",
        "How to enforce parser limits and unsafe-paste policies in Python",
        (
            "Bound scrollback, OSC payloads, and C0 control handling with Policy "
            "and Limits, catching typed UnsafePasteError exceptions in Python."
        ),
    ),
}


def _short_nav_fallback(title: str) -> str:
    """Derive a concise 2-3 word navigation title from *title*."""
    cleaned = re.sub(r"\([^)]*\)", "", title).replace("&", " ")
    words = [w for w in re.split(r"\s+", cleaned.strip()) if w]
    return " ".join(words[:3]) or title


def _fallback_seo_title(title: str) -> str:
    """Turn *title* into a natural 'How to ... in Python' heading."""
    base = re.sub(r"\([^)]*\)", "", title).strip()
    if base.lower().startswith("how to "):
        return base if "python" in base.lower() else f"{base} in Python"
    return f"How to use {base} in Python"


def resolve_recipe_meta(
    spec: ExampleSpec,
    *,
    examples_root: pathlib.Path = EXAMPLES_ROOT,
) -> RecipeMeta:
    """Resolve canonical topic, navigation label, and SEO fields for *spec*."""
    curated = _CURATED_RECIPES.get(spec.id)
    default_topic = (
        curated[0]
        if curated is not None
        else _CATEGORY_DEFAULT_TOPIC.get(spec.category, "terminal-basics")
    )
    topic_slug = spec.topic.strip() or default_topic
    topic = _TOPICS_BY_SLUG.get(topic_slug, _TOPICS_BY_SLUG["terminal-basics"])

    nav_title = (
        spec.nav_title.strip()
        or (curated[1] if curated is not None else "")
        or _short_nav_fallback(spec.title)
    )
    recipe_title = (
        spec.recipe_title.strip()
        or (curated[2] if curated is not None else "")
        or _fallback_seo_title(spec.title)
    )
    seo_description = (
        spec.seo_description.strip()
        or (curated[3] if curated is not None else "")
        or f"{spec.summary} Interactive Python recipe using {spec.primary_module}."
    )
    if len(seo_description) > _RECIPE_DESC_MAX:
        seo_description = seo_description[: _RECIPE_DESC_MAX - 3].rstrip() + "..."

    repo_root = EXAMPLES_ROOT.parent.parent
    if spec.path.is_relative_to(repo_root):
        container_relpath = spec.path.relative_to(repo_root).as_posix()
    elif spec.path.is_relative_to(examples_root):
        container_relpath = (
            f"docs/examples/{spec.path.relative_to(examples_root).as_posix()}"
        )
    else:
        container_relpath = spec.path.name
    return RecipeMeta(
        example_id=spec.id,
        topic=topic,
        nav_title=nav_title,
        recipe_title=recipe_title,
        seo_description=seo_description,
        docname=f"examples/{topic.slug}/{spec.id}",
        container_relpath=container_relpath,
    )


@functools.lru_cache(maxsize=1)
def _documented_py_modules() -> frozenset[str]:
    """Scan ``docs/api/`` for modules that define a ``py:module`` domain entry."""
    mods: set[str] = set()
    if not _API_ROOT.is_dir():
        return frozenset()
    for md_path in _API_ROOT.rglob("*.md"):
        text = md_path.read_text(encoding="utf-8")
        mods.update(re.findall(r"(?:automodule|py:module)::\s*(\S+)", text))
    return frozenset(mods)


def _format_module_ref(mod: str) -> str:
    """Format a safe Sphinx cross-reference to module *mod*."""
    if mod in _documented_py_modules():
        return f"{{py:mod}}`{mod}`"
    if mod.startswith("libvt."):
        rel = mod.removeprefix("libvt.").replace(".", "/")
        if (_API_ROOT / f"{rel}.md").is_file():
            return f"{{doc}}`{mod} </api/{rel}>`"
    return f"``{mod}``"


def _format_api_ref(ref: str) -> str:
    """Format a safe Sphinx cross-reference to symbol or fixture *ref*."""
    if ref.startswith("libvt.pytest_plugin.vt_"):
        short = ref.rsplit(".", 1)[-1]
        return f"{{fixture}}`{short}`"
    return f"{{py:obj}}`{ref}`"


def _format_frontmatter(
    *,
    description: str,
    keywords: str,
    og_type: str = "website",
) -> str:
    """Render MyST YAML frontmatter for meta description, keywords, and OGP."""
    return (
        "---\n"
        "meta:\n"
        f"  description: {json.dumps(description)}\n"
        f"  keywords: {json.dumps(keywords)}\n"
        f"og:type: {json.dumps(og_type)}\n"
        "---\n"
    )


def _render_requirement_items(spec: ExampleSpec) -> list[str]:
    """Return human-readable requirement labels for non-core dependencies."""
    items: list[str] = []
    for req in spec.requires:
        if req == "posix":
            items.append("POSIX PTY")
        elif req == "pytest":
            items.append("libvt[pytest]")
        elif req == "syrupy":
            items.append("libvt[syrupy]")
        else:
            items.append(html.escape(req))
    return items


def render_recipe_markdown(
    spec: ExampleSpec,
    meta: RecipeMeta,
    *,
    siblings: t.Sequence[tuple[ExampleSpec, RecipeMeta]],
    github_url: str = "https://github.com/libvt/libvt-python",
    source_branch: str = "master",
) -> str:
    """Render complete, SEO-structured MyST Markdown for one container recipe."""
    variants_compiled = [(var, compile_variant(spec, var)) for var in spec.variants]
    _default_var, default_cv = variants_compiled[0]
    source_lines = default_cv.example.source.splitlines()

    kw_tokens = list(
        dict.fromkeys([*spec.keywords, "python", "libvt", "terminal", "vt100", "ansi"])
    )
    frontmatter = _format_frontmatter(
        description=meta.seo_description,
        keywords=", ".join(kw_tokens),
        og_type="article",
    )

    container_href = (
        f"{github_url.rstrip('/')}/blob/{source_branch}/{meta.container_relpath}"
    )
    src_href = html.escape(container_href, quote=True)
    mod_html = html.escape(spec.primary_module)
    req_items = [
        f'<span class="vt-recipe-meta__item vt-recipe-meta__req">Requires {req}</span>'
        for req in _render_requirement_items(spec)
    ]
    meta_items = [
        f'<span class="vt-recipe-meta__item"><code>{mod_html}</code></span>',
        *req_items,
        (
            '<span class="vt-recipe-meta__item">'
            f'<a class="vt-recipe-meta__link" href="{src_href}"'
            ' target="_blank" rel="noopener noreferrer">'
            f"Source: {html.escape(spec.path.name)}</a></span>"
        ),
    ]
    meta_strip = (
        '<div class="vt-recipe-meta">\n  ' + "\n  ".join(meta_items) + "\n</div>"
    )

    parts: list[str] = [
        frontmatter.rstrip(),
        _GENERATED_MARKER,
        f"({spec.id}-recipe)=",
        "",
        f"# {meta.recipe_title}",
        "",
        meta.seo_description,
        "",
        meta_strip,
        "",
        f":::{{vt-player}} {spec.id}",
        ":recipe:",
        ":compact:",
        ":::",
        "",
        "## Complete runnable code",
        "",
    ]

    if len(variants_compiled) == 1:
        parts.extend(
            [
                "```python",
                default_cv.example.source.rstrip(),
                "```",
                "",
            ]
        )
    else:
        for var, cv in variants_compiled:
            parts.extend(
                [
                    f":::{{tab}} {var.label}",
                    "```python",
                    cv.example.source.rstrip(),
                    "```",
                    ":::",
                    "",
                ]
            )

    parts.extend(["## Step-by-step walkthrough", ""])
    for step in default_cv.example.steps[1:]:
        s_line, e_line = step.lines
        snippet = "\n".join(source_lines[max(0, s_line - 1) : e_line])
        parts.extend(
            [
                f"### {step.index}. {step.short_tip}",
                "",
                step.caption,
                "",
                f":::{{vt-step-meta}} {spec.id} {step.index}",
                f"`{step.call}` -> `{step.return_type}`",
                ":::",
                "",
            ]
        )
        if snippet.strip():
            parts.extend(["```python", snippet, "```", ""])
        if step.result_json and step.result_json != "null":
            parts.extend(
                [
                    '<details class="vt-recipe-step-output">',
                    "<summary>Observed return value</summary>",
                    "",
                    "```json",
                    step.result_json,
                    "```",
                    "",
                    "</details>",
                    "",
                ]
            )
        if step.vt_trace:
            token_word = "VT token" if len(step.vt_trace) == 1 else "VT tokens"
            parts.append(
                f"Decoded **{len(step.vt_trace)} {token_word}** via "
                "{py:func}`libvt.codec.explain`."
            )
            parts.append("")

    parts.extend(["## API reference", ""])
    parts.append(
        "- **Modules:** " + ", ".join(_format_module_ref(mod) for mod in spec.modules)
    )
    if spec.api_refs:
        parts.append(
            "- **Symbols:** " + ", ".join(_format_api_ref(ref) for ref in spec.api_refs)
        )
    parts.append("")

    if siblings:
        parts.extend(["## Related recipes", ""])
        parts.append("::::{grid} 1 1 2 2")
        parts.append(":gutter: 2")
        parts.append("")
        for sib_spec, sib_meta in siblings[:4]:
            parts.extend(
                [
                    f":::{{grid-item-card}} {sib_meta.nav_title}",
                    f":link: {sib_spec.id}",
                    ":link-type: doc",
                    sib_spec.summary,
                    ":::",
                    "",
                ]
            )
        parts.append("::::")
        parts.append("")
        parts.append(f"Browse all recipes in {{doc}}`{meta.topic.nav_title} <index>`.")
        parts.append("")

    return "\n".join(parts)


def render_topic_index_markdown(
    topic: TopicSpec,
    recipes: t.Sequence[tuple[ExampleSpec, RecipeMeta]],
) -> str:
    """Render MyST Markdown for ``docs/examples/<topic>/index.md``."""
    kw_set: list[str] = ["python", "libvt", "terminal", "examples", "recipes"]
    for spec, _meta in recipes:
        for kw in spec.keywords[:4]:
            if kw not in kw_set:
                kw_set.append(kw)
    frontmatter = _format_frontmatter(
        description=topic.summary,
        keywords=", ".join(kw_set),
    )

    parts: list[str] = [
        frontmatter.rstrip(),
        _GENERATED_MARKER,
        f"(examples-{topic.slug})=",
        "",
        f"# {topic.seo_title}",
        "",
        topic.summary,
        "",
        "::::{grid} 1 1 2 2",
        ":gutter: 2 2 3 3",
        "",
    ]

    for spec, meta in recipes:
        variant_note = (
            f" · {len(spec.variants)} variants" if len(spec.variants) > 1 else ""
        )
        parts.extend(
            [
                f":::{{grid-item-card}} {meta.recipe_title}",
                f":link: {spec.id}",
                ":link-type: doc",
                spec.summary,
                "",
                f"`{spec.primary_module}`{variant_note}",
                ":::",
                "",
            ]
        )

    parts.extend(
        [
            "::::",
            "",
            "```{toctree}",
            ":hidden:",
            ":maxdepth: 1",
            "",
            *[f"{meta.nav_title} <{spec.id}>" for spec, meta in recipes],
            "```",
            "",
        ]
    )
    return "\n".join(parts)


def render_examples_index_markdown(
    grouped: t.Sequence[tuple[TopicSpec, list[tuple[ExampleSpec, RecipeMeta]]]],
) -> str:
    """Render MyST Markdown for the top-level ``docs/examples/index.md``."""
    total_recipes = sum(len(items) for _t, items in grouped)
    desc = (
        "Runnable Python recipes for terminal emulation, ANSI/VT500 parsing, "
        "PTY subprocess automation, pytest terminal testing, tmux compositing, "
        "and asyncio streams using libvt."
    )
    frontmatter = _format_frontmatter(
        description=desc,
        keywords=(
            "python terminal recipes, libvt examples, vt100 python, ansi parser "
            "python, pty subprocess python, pytest terminal testing, tmux python"
        ),
    )

    filter_bar = (
        '<div class="vt-dir-filter">\n'
        '  <input type="search" class="vt-dir-filter__input" '
        "data-vt-recipe-filter "
        'placeholder="Filter recipes (e.g. ansi, pty, tmux, sgr)" '
        'aria-label="Filter Python terminal recipes" '
        'autocomplete="off" spellcheck="false">\n'
        '  <span class="vt-dir-filter__count" data-vt-recipe-filter-count>'
        f"{total_recipes} recipes</span>\n"
        "</div>\n"
        '<p class="vt-dir-filter__empty" data-vt-recipe-filter-empty hidden>'
        "No recipes match that filter.</p>"
    )

    parts: list[str] = [
        frontmatter.rstrip(),
        _GENERATED_MARKER,
        "(examples)=",
        "",
        "# Examples & Recipes",
        "",
        desc,
        "",
        filter_bar,
        "",
    ]

    for topic, recipes in grouped:
        parts.extend(
            [
                f"## {topic.nav_title}",
                "",
                topic.summary,
                "",
                "::::{grid} 1 1 2 2",
                ":gutter: 2 2 3 3",
                "",
            ]
        )
        for spec, meta in recipes:
            search_blob = html.escape(
                " ".join(
                    [
                        meta.nav_title,
                        meta.recipe_title,
                        topic.nav_title,
                        spec.primary_module,
                        *spec.modules,
                        spec.summary,
                        *spec.keywords,
                    ]
                ).lower(),
                quote=True,
            )
            req_badge = f" · `{spec.requires[0]}`" if spec.requires else ""
            parts.extend(
                [
                    f":::{{grid-item-card}} {meta.recipe_title}",
                    f":link: {topic.slug}/{spec.id}",
                    ":link-type: doc",
                    ":class-card: vt-dir-card",
                    "",
                    (
                        '<span class="vt-dir-card__search" '
                        f'data-vt-recipe-search="{search_blob}" hidden></span>'
                    ),
                    "",
                    spec.summary,
                    "",
                    f"`{spec.primary_module}`{req_badge}",
                    ":::",
                    "",
                ]
            )
        parts.extend(["::::", ""])

    parts.extend(
        [
            "```{toctree}",
            ":hidden:",
            ":maxdepth: 2",
            "",
            *[f"{topic.nav_title} <{topic.slug}/index>" for topic, _ in grouped],
            "```",
            "",
        ]
    )
    return "\n".join(parts)


def _write_if_changed(path: pathlib.Path, content: str) -> bool:
    """Write *path* only when bytes differ so incremental builds preserve mtimes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        existing = path.read_text(encoding="utf-8")
        if existing == content:
            return False
    path.write_text(content, encoding="utf-8")
    return True


def _prune_stale_generated_md(
    examples_root: pathlib.Path,
    expected: set[pathlib.Path],
) -> None:
    """Remove previously generated ``vt_examples`` Markdown files not in *expected*."""
    if not examples_root.is_dir():
        return
    for md_path in sorted(examples_root.rglob("*.md")):
        resolved = md_path.resolve()
        if resolved in expected:
            continue
        try:
            head = md_path.read_text(encoding="utf-8")[:512]
        except OSError:
            continue
        if _GENERATED_MARKER in head:
            md_path.unlink()
            parent = md_path.parent
            if (
                parent != examples_root
                and parent.is_dir()
                and not any(parent.iterdir())
            ):
                parent.rmdir()


def _collect_grouped_recipes(
    examples_root: pathlib.Path = EXAMPLES_ROOT,
) -> list[tuple[TopicSpec, list[tuple[ExampleSpec, RecipeMeta]]]]:
    """Collect runnable containers grouped and ordered by topic."""
    by_topic: dict[str, list[tuple[ExampleSpec, RecipeMeta]]] = {
        t_.slug: [] for t_ in TOPICS
    }
    for spec in discover_example_specs(examples_root):
        ok, _reason = variant_requirements_met(spec)
        if not ok:
            continue
        meta = resolve_recipe_meta(spec, examples_root=examples_root)
        by_topic.setdefault(meta.topic.slug, []).append((spec, meta))

    grouped: list[tuple[TopicSpec, list[tuple[ExampleSpec, RecipeMeta]]]] = []
    for topic in sorted(TOPICS, key=lambda t_: t_.order):
        items = by_topic.get(topic.slug, [])
        if items:
            grouped.append((topic, items))
    return grouped


def generate_examples_docs(
    examples_root: pathlib.Path = EXAMPLES_ROOT,
    *,
    github_url: str = "https://github.com/libvt/libvt-python",
    source_branch: str = "master",
) -> dict[str, tuple[ExampleSpec, RecipeMeta]]:
    """Generate MyST Markdown directory, topic indexes, and recipe pages.

    Returns a mapping from Sphinx ``docname`` to ``(ExampleSpec, RecipeMeta)``.
    """
    grouped = _collect_grouped_recipes(examples_root)
    expected: set[pathlib.Path] = set()
    recipe_map: dict[str, tuple[ExampleSpec, RecipeMeta]] = {}

    index_path = (examples_root / "index.md").resolve()
    expected.add(index_path)
    _write_if_changed(index_path, render_examples_index_markdown(grouped))

    for topic, items in grouped:
        topic_dir = examples_root / topic.slug
        topic_index = (topic_dir / "index.md").resolve()
        expected.add(topic_index)
        _write_if_changed(topic_index, render_topic_index_markdown(topic, items))

        for spec, meta in items:
            siblings = [(s, m) for s, m in items if s.id != spec.id]
            recipe_path = (topic_dir / f"{spec.id}.md").resolve()
            expected.add(recipe_path)
            _write_if_changed(
                recipe_path,
                render_recipe_markdown(
                    spec,
                    meta,
                    siblings=siblings,
                    github_url=github_url,
                    source_branch=source_branch,
                ),
            )
            recipe_map[meta.docname] = (spec, meta)

    _prune_stale_generated_md(examples_root, expected)
    return recipe_map


def _render_recipe_aside_html(spec: ExampleSpec, meta: RecipeMeta) -> str:
    """Build the sticky right-sidebar live Output Preview card for a recipe."""
    compiled = compile_variant(spec, spec.variants[0])
    total = max(1, len(compiled.example.steps) - 1)
    opening_idx = len(compiled.example.steps) - 1
    opening_step = compiled.example.steps[opening_idx]
    opening_frame = opening_step.frame
    view_kind = str((opening_step.view_dict or {}).get("kind", "terminal"))
    if view_kind == "terminal":
        size_label = f"{opening_frame.rows}x{opening_frame.cols}"
    else:
        size_label = view_kind.upper()
    frame_html = _render_step_view_html(opening_step, opening=opening_idx)
    cursor_text = (
        f"cur ({opening_frame.cursor_row}, {opening_frame.cursor_col})"
        if view_kind == "terminal"
        else ""
    )
    sync_hidden = "" if opening_frame.sync_active else " hidden"
    tip_text = opening_step.short_tip or "Before first call"
    return (
        '<section class="vt-recipe-aside" data-vt-recipe-aside'
        ' aria-label="Live output preview">\n'
        '  <div class="vt-recipe-aside__head">\n'
        '    <span class="vt-recipe-aside__title">Output preview</span>\n'
        '    <div class="vt-recipe-aside__nav">\n'
        '      <button type="button" class="vt-recipe-aside__btn"'
        ' data-vt-recipe-aside-prev aria-label="Previous preview step">'
        "&lsaquo;</button>\n"
        '      <span class="vt-recipe-aside__step" data-vt-recipe-aside-step>'
        f"Step {opening_idx}/{total}</span>\n"
        '      <button type="button" class="vt-recipe-aside__btn"'
        ' data-vt-recipe-aside-next aria-label="Next preview step" disabled>'
        "&rsaquo;</button>\n"
        "    </div>\n"
        "  </div>\n"
        '  <div class="vt-recipe-aside__meta">\n'
        f'    <span class="vt-recipe-aside__badge" data-vt-recipe-aside-size>'
        f"{html.escape(size_label)}</span>\n"
        f'    <span class="vt-recipe-aside__badge" data-vt-recipe-aside-cursor'
        f"{' hidden' if not cursor_text else ''}>"
        f"{html.escape(cursor_text)}</span>\n"
        '    <span class="vt-recipe-aside__badge vt-recipe-aside__badge--sync"'
        f" data-vt-recipe-aside-sync{sync_hidden}>"
        "SYNC ?2026</span>\n"
        "  </div>\n"
        f'  <div class="vt-recipe-aside__stage" data-vt-recipe-aside-frame>'
        f"{frame_html}</div>\n"
        f'  <p class="vt-recipe-aside__tip" data-vt-recipe-aside-tip>'
        f"{html.escape(tip_text)}</p>\n"
        "</section>"
    )


def _jsonld_script(data: Mapping[str, object]) -> str:
    encoded = json.dumps(data, separators=(",", ":"), ensure_ascii=False).replace(
        "</", "<\\/"
    )
    return f'<script type="application/ld+json">{encoded}</script>'


def _on_builder_inited(app: Sphinx) -> None:
    """Generate/refresh ``docs/examples/**/*.md`` before Sphinx reads sources."""
    examples_root = pathlib.Path(app.srcdir) / "examples"
    theme_opts = getattr(app.config, "html_theme_options", {}) or {}
    github_url = str(
        theme_opts.get("source_repository") or "https://github.com/libvt/libvt-python"
    ).rstrip("/")
    source_branch = str(theme_opts.get("source_branch") or "master")
    _APP_RECIPE_MAPS[app] = generate_examples_docs(
        examples_root,
        github_url=github_url,
        source_branch=source_branch,
    )


def _get_recipe_map(
    app: Sphinx,
    pagename: str,
) -> dict[str, tuple[ExampleSpec, RecipeMeta]]:
    """Return cached or lazily discovered recipe metadata map for *app*."""
    recipe_map: dict[str, tuple[ExampleSpec, RecipeMeta]]
    try:
        recipe_map = _APP_RECIPE_MAPS.get(app) or getattr(app, "_vt_recipe_map", {})
    except TypeError:
        recipe_map = getattr(app, "_vt_recipe_map", {})
    if (
        not recipe_map
        and pagename.startswith("examples/")
        and pagename != "examples/index"
        and not pagename.endswith("/index")
        and getattr(app, "srcdir", None) is not None
    ):
        ex_root = pathlib.Path(str(app.srcdir)) / "examples"
        recipe_map = {
            meta.docname: (spec, meta)
            for spec in discover_example_specs(ex_root)
            if variant_requirements_met(spec)[0]
            for meta in (resolve_recipe_meta(spec, examples_root=ex_root),)
        }
        with contextlib.suppress(TypeError):
            _APP_RECIPE_MAPS[app] = recipe_map
    return recipe_map


def _on_html_page_context(
    app: Sphinx,
    pagename: str,
    templatename: str,
    context: dict[str, t.Any],
    doctree: object,
) -> None:
    """Inject right-sidebar preview, breadcrumbs, JSON-LD, and source links."""
    del templatename, doctree
    builder = getattr(app, "builder", None)
    if builder is None or getattr(builder, "format", "") != "html":
        return

    site_url = (
        getattr(app.config, "ogp_site_url", "")
        or getattr(app.config, "site_url", "")
        or "https://libvt.git-pull.com/"
    )
    if not site_url.endswith("/"):
        site_url = site_url + "/"

    recipe_map = _get_recipe_map(app, pagename)
    theme_opts = getattr(app.config, "html_theme_options", {}) or {}
    github_url = str(
        theme_opts.get("source_repository") or "https://github.com/libvt/libvt-python"
    ).rstrip("/")
    source_branch = str(theme_opts.get("source_branch") or "master")

    def _abs_url(doc: str) -> str:
        if hasattr(builder, "get_target_uri"):
            return site_url + str(builder.get_target_uri(doc))
        return site_url + doc + "/"

    def _rel_url(doc: str) -> str:
        if hasattr(builder, "get_relative_uri"):
            return str(builder.get_relative_uri(pagename, doc))
        return doc

    if pagename in recipe_map:
        spec, meta = recipe_map[pagename]
        context["vt_recipe_aside_html"] = _render_recipe_aside_html(spec, meta)
        ex_href = html.escape(_rel_url("examples/index"), quote=True)
        top_href = html.escape(
            _rel_url(f"examples/{meta.topic.slug}/index"), quote=True
        )
        context["vt_recipe_crumbs_html"] = (
            '<nav class="vt-recipe-crumbs" aria-label="Breadcrumb">'
            f'<a href="{ex_href}">Examples</a>'
            '<span aria-hidden="true">/</span>'
            f'<a href="{top_href}">{html.escape(meta.topic.nav_title)}</a>'
            '<span aria-hidden="true">/</span>'
            f'<span aria-current="page">{html.escape(meta.nav_title)}</span>'
            "</nav>"
        )
        context["theme_source_view_link"] = (
            f"{github_url}/blob/{source_branch}/{meta.container_relpath}?plain=true"
        )
        context["theme_source_edit_link"] = (
            f"{github_url}/edit/{source_branch}/{meta.container_relpath}"
        )
        jsonld = {
            "@context": "https://schema.org",
            "@graph": [
                {
                    "@type": "TechArticle",
                    "headline": meta.recipe_title,
                    "name": meta.nav_title,
                    "description": meta.seo_description,
                    "url": _abs_url(pagename),
                    "programmingLanguage": "Python",
                    "keywords": ", ".join([*spec.keywords, spec.primary_module]),
                    "about": {"@type": "SoftwareApplication", "name": "libvt"},
                },
                {
                    "@type": "BreadcrumbList",
                    "itemListElement": [
                        {
                            "@type": "ListItem",
                            "position": 1,
                            "name": "Home",
                            "item": _abs_url("index"),
                        },
                        {
                            "@type": "ListItem",
                            "position": 2,
                            "name": "Examples",
                            "item": _abs_url("examples/index"),
                        },
                        {
                            "@type": "ListItem",
                            "position": 3,
                            "name": meta.topic.nav_title,
                            "item": _abs_url(f"examples/{meta.topic.slug}/index"),
                        },
                        {
                            "@type": "ListItem",
                            "position": 4,
                            "name": meta.nav_title,
                            "item": _abs_url(pagename),
                        },
                    ],
                },
            ],
        }
        context["metatags"] = context.get("metatags", "") + _jsonld_script(jsonld)
        return

    if pagename == "examples/index":
        context["page_source_suffix"] = ""
        jsonld = {
            "@context": "https://schema.org",
            "@type": "CollectionPage",
            "name": "libvt Python Examples & Recipes",
            "description": (
                "Searchable directory of runnable Python terminal recipes using libvt."
            ),
            "url": _abs_url(pagename),
        }
        context["metatags"] = context.get("metatags", "") + _jsonld_script(jsonld)
        return

    if pagename.startswith("examples/") and pagename.endswith("/index"):
        slug = pagename.removeprefix("examples/").removesuffix("/index")
        topic = _TOPICS_BY_SLUG.get(slug)
        if topic is not None:
            context["page_source_suffix"] = ""
            ex_href = html.escape(_rel_url("examples/index"), quote=True)
            context["vt_recipe_crumbs_html"] = (
                '<nav class="vt-recipe-crumbs" aria-label="Breadcrumb">'
                f'<a href="{ex_href}">Examples</a>'
                '<span aria-hidden="true">/</span>'
                f'<span aria-current="page">{html.escape(topic.nav_title)}</span>'
                "</nav>"
            )
            jsonld = {
                "@context": "https://schema.org",
                "@graph": [
                    {
                        "@type": "CollectionPage",
                        "name": topic.seo_title,
                        "description": topic.summary,
                        "url": _abs_url(pagename),
                    },
                    {
                        "@type": "BreadcrumbList",
                        "itemListElement": [
                            {
                                "@type": "ListItem",
                                "position": 1,
                                "name": "Home",
                                "item": _abs_url("index"),
                            },
                            {
                                "@type": "ListItem",
                                "position": 2,
                                "name": "Examples",
                                "item": _abs_url("examples/index"),
                            },
                            {
                                "@type": "ListItem",
                                "position": 3,
                                "name": topic.nav_title,
                                "item": _abs_url(pagename),
                            },
                        ],
                    },
                ],
            }
            context["metatags"] = context.get("metatags", "") + _jsonld_script(jsonld)


class VtStepMetaDirective(SphinxDirective):
    """Deferred directive rendering a recipe step call/return signature."""

    required_arguments = 2
    final_argument_whitespace = False
    has_content = True

    def run(self) -> list[nodes.Node]:
        """Emit a deferred container resolved after autodoc indexes populate."""
        mount = nodes.container(classes=["vt-step-meta-mount"])
        mount["vt_example_id"] = self.arguments[0].strip()
        try:
            mount["vt_step_index"] = int(self.arguments[1].strip())
        except ValueError:
            mount["vt_step_index"] = 0
        mount["vt_fallback"] = " ".join(self.content).strip()
        return [mount]


def _resolve_step_meta_nodes(
    app: Sphinx,
    doctree: nodes.document,
    docname: str,
) -> None:
    """Resolve ``vt-step-meta-mount`` nodes with autodoc & intersphinx links."""
    mounts = [
        node
        for node in doctree.findall(nodes.container)
        if "vt-step-meta-mount" in node.get("classes", [])
    ]
    if not mounts:
        return

    builder = getattr(app, "builder", None)
    _manifest, items = _enrich_store_for_sphinx(app)
    default_items: dict[str, CompiledStoreItem] = {}
    for item in items:
        if item.variant.default or item.spec.id not in default_items:
            default_items[item.spec.id] = item

    is_html = builder is not None and getattr(builder, "format", "") == "html"
    doc_prefix = _compute_doc_prefix_for_doc(builder, docname) if is_html else ""

    for mount in mounts:
        ex_id = str(mount.get("vt_example_id", "")).strip()
        step_index = int(mount.get("vt_step_index", 0))
        fallback = str(mount.get("vt_fallback", "")).strip()

        call_sig = ""
        return_type = ""
        call_refs = ()
        ret_refs = ()
        matched_item = default_items.get(ex_id)
        if matched_item is not None:
            raw_steps = matched_item.payload.get("steps")
            if isinstance(raw_steps, list):
                step_dict: object = (
                    raw_steps[step_index] if 0 <= step_index < len(raw_steps) else None
                )
                if not isinstance(step_dict, Mapping) or (
                    step_dict.get("index") != step_index
                ):
                    step_dict = next(
                        (
                            s
                            for s in raw_steps
                            if isinstance(s, Mapping) and s.get("index") == step_index
                        ),
                        None,
                    )
                if isinstance(step_dict, Mapping):
                    call_sig = str(step_dict.get("call", ""))
                    return_type = str(step_dict.get("returnType", ""))
                    call_refs = _runs_from_json(step_dict.get("callRefs"))
                    ret_refs = _runs_from_json(step_dict.get("returnTypeRefs"))

        if not is_html:
            if call_sig and return_type:
                para = nodes.paragraph(
                    "",
                    "",
                    nodes.literal("", call_sig),
                    nodes.Text(" -> "),
                    nodes.literal("", return_type),
                )
            else:
                para = nodes.paragraph("", fallback)
            mount.replace_self([para])
            continue

        if call_sig and return_type:
            call_html = _render_sig_runs_html(
                call_refs, call_sig, doc_prefix=doc_prefix
            )
            ret_html = _render_sig_runs_html(
                ret_refs, return_type, doc_prefix=doc_prefix
            )
            inner_html = (
                f"<code>{call_html}</code>"
                '<span class="vt-recipe-step-meta__arrow" aria-hidden="true">'
                " -&gt; </span>"
                f"<code>{ret_html}</code>"
            )
        elif fallback and " -> " in fallback:
            f_call, f_ret = fallback.split(" -> ", 1)
            inner_html = (
                f"<code>{html.escape(f_call.strip('` '))}</code>"
                '<span class="vt-recipe-step-meta__arrow" aria-hidden="true">'
                " -&gt; </span>"
                f"<code>{html.escape(f_ret.strip('` '))}</code>"
            )
        else:
            inner_html = f"<code>{html.escape(fallback)}</code>"

        markup = (
            '<div class="vt-recipe-step-meta" '
            f'data-vt-walkthrough-step="{step_index}">'
            f"{inner_html}</div>"
        )
        mount.replace_self([nodes.raw("", markup, format="html")])


_PROSE_SYMBOL_RE = re.compile(
    r"(?<![\w./-])("
    r"(?:[A-Za-z_][A-Za-z0-9_]*\.)+[A-Za-z_][A-Za-z0-9_]*(?:\(\))?"
    r"|[a-z_][a-z0-9_]*\(\)"
    r"|vt_[a-z0-9_]+"
    r"|[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+"
    r"|(?:[A-Z][a-z0-9]+){2,}(?:\(\))?"
    r"|[A-Z][a-z]{2,}"
    r")(?![\w-]|\.\w)"
)

_OBJTYPE_ROLE_CLASSES: dict[str, str] = {
    "method": "py-meth",
    "function": "py-func",
    "class": "py-class",
    "exception": "py-exc",
    "attribute": "py-attr",
    "property": "py-attr",
    "data": "py-data",
    "type": "py-data",
    "fixture": "py-fixture",
}

_PLAIN_CAPITALIZED_GLOBALS: frozenset[str] = frozenset({"Terminal", "Snapshot"})


def _resolve_prose_symbol(
    token: str,
    spec: ExampleSpec,
    *,
    py_objects: Mapping[str, t.Any],
    fixtures_by_name: Mapping[str, t.Any],
) -> tuple[str, str, str, str] | None:
    """Resolve a recipe prose token to ``(docname, node_id, fqname, objtype)``."""
    is_call = token.endswith("()")
    stem = token[:-2] if is_call else token

    if not is_call and "." not in stem and stem in fixtures_by_name:
        meta = fixtures_by_name[stem]
        f_doc = getattr(meta, "docname", "")
        f_canon = getattr(meta, "canonical_name", "") or f"libvt.{stem}"
        if f_doc:
            return (str(f_doc), str(f_canon), str(f_canon), "fixture")

    # Guard plain capitalized English words (Page, Parse, Stream, etc.) unless
    # they name a key symbol for this recipe or core Terminal/Snapshot classes.
    if not is_call and "." not in stem and re.fullmatch(r"[A-Z][a-z]{2,}", stem):
        api_tails = {ref.rsplit(".", 1)[-1] for ref in spec.api_refs}
        if stem not in api_tails and stem not in _PLAIN_CAPITALIZED_GLOBALS:
            return None

    def _entry_tuple(fqname: str, entry: t.Any) -> tuple[str, str, str, str] | None:
        doc = getattr(entry, "docname", "")
        nid = getattr(entry, "node_id", "") or fqname
        objtype = getattr(entry, "objtype", "obj") or "obj"
        if not doc or not fqname.startswith("libvt"):
            return None
        return (str(doc), str(nid), fqname, str(objtype))

    def _matches_suffix(fqname: str, needle: str) -> bool:
        return fqname == needle or fqname.endswith(f".{needle}")

    # 1. Exact or suffix match in spec.api_refs
    for ref in spec.api_refs:
        if _matches_suffix(ref, stem) and ref in py_objects:
            found = _entry_tuple(ref, py_objects[ref])
            if found is not None:
                return found

    preferred_order = (
        ("function", "method", "class", "property", "attribute", "exception", "data")
        if is_call
        else (
            "class",
            "exception",
            "data",
            "type",
            "attribute",
            "property",
            "function",
            "method",
        )
    )

    def _pick_best(
        candidates: list[tuple[str, t.Any]],
    ) -> tuple[str, str, str, str] | None:
        best: list[tuple[int, str, str, str, str]] = []
        for fqname, entry in candidates:
            tup = _entry_tuple(fqname, entry)
            if tup is None:
                continue
            ot = tup[3]
            if ot == "method" and fqname.endswith(".__init__"):
                continue
            rank = preferred_order.index(ot) if ot in preferred_order else 99
            best.append((rank, *tup))
        if not best:
            return None
        best.sort(key=lambda item: (item[0], len(item[3]), item[3]))
        return (best[0][1], best[0][2], best[0][3], best[0][4])

    # 2. Match within the recipe's own documented modules
    mod_candidates: list[tuple[str, t.Any]] = []
    for fqname, entry in py_objects.items():
        if not _matches_suffix(fqname, stem):
            continue
        if any(fqname == mod or fqname.startswith(f"{mod}.") for mod in spec.modules):
            mod_candidates.append((fqname, entry))
    resolved = _pick_best(mod_candidates)
    if resolved is not None:
        return resolved

    # 3. Unique fallback across all documented libvt symbols (or dotted lookup)
    libvt_candidates = [
        (fqname, entry)
        for fqname, entry in py_objects.items()
        if fqname.startswith("libvt.") and _matches_suffix(fqname, stem)
    ]
    if "." in stem or len(libvt_candidates) == 1:
        return _pick_best(libvt_candidates)
    return None


def _ancestor_skips_prose_linking(node: nodes.Node) -> bool:
    """Return ``True`` when *node* sits inside code, links, headings, or cards."""
    cur = node.parent
    while cur is not None:
        if isinstance(
            cur,
            (
                nodes.literal,
                nodes.literal_block,
                nodes.raw,
                nodes.reference,
                nodes.title,
                nodes.rubric,
                nodes.field_list,
            ),
        ):
            return True
        if isinstance(cur, nodes.section):
            sec_ids = set(cur.get("ids", ()))
            if sec_ids & {"api-reference", "related-recipes"}:
                return True
        if isinstance(cur, nodes.Element) and "sd-card" in cur.get("classes", ()):
            return True
        cur = cur.parent
    return False


def _link_recipe_prose_nodes(
    app: Sphinx,
    doctree: nodes.document,
    docname: str,
) -> None:
    """Auto-link documented ``libvt`` symbols inside recipe descriptions & captions."""
    builder = getattr(app, "builder", None)
    if builder is None or getattr(builder, "format", "") != "html":
        return

    recipe_map = _get_recipe_map(app, docname)
    if docname not in recipe_map:
        return
    spec, _meta = recipe_map[docname]

    env = getattr(app, "env", None)
    if env is None:
        return
    py_domain = env.domains.get("py") if hasattr(env, "domains") else None
    py_objects = getattr(py_domain, "objects", None)
    if not isinstance(py_objects, Mapping):
        py_objects = {}
    domaindata = getattr(env, "domaindata", {}) or {}
    fixture_store = domaindata.get("sphinx_autodoc_pytest_fixtures", {})
    raw_fixtures = (
        fixture_store.get("fixtures", {}) if isinstance(fixture_store, Mapping) else {}
    )
    fixtures_by_name: dict[str, t.Any] = {}
    if isinstance(raw_fixtures, Mapping):
        for fq_fix, fix_meta in raw_fixtures.items():
            pub = getattr(fix_meta, "public_name", "") or fq_fix.rsplit(".", 1)[-1]
            if pub and not pub.startswith("_"):
                fixtures_by_name[str(pub)] = fix_meta

    if not py_objects and not fixtures_by_name:
        return

    doc_prefix = _compute_doc_prefix_for_doc(builder, docname)
    replacements: list[tuple[nodes.Text, list[nodes.Node]]] = []

    for para in doctree.findall(nodes.paragraph):
        if _ancestor_skips_prose_linking(para):
            continue
        for text_node in list(para.findall(nodes.Text)):
            if _ancestor_skips_prose_linking(text_node):
                continue
            raw_text = str(text_node)
            if not _PROSE_SYMBOL_RE.search(raw_text):
                continue

            built: list[nodes.Node] = []
            cursor = 0
            changed = False
            for match in _PROSE_SYMBOL_RE.finditer(raw_text):
                token = match.group(1)
                resolved = _resolve_prose_symbol(
                    token,
                    spec,
                    py_objects=py_objects,
                    fixtures_by_name=fixtures_by_name,
                )
                if resolved is None:
                    continue
                target_doc, node_id, fqname, objtype = resolved
                if match.start() > cursor:
                    built.append(nodes.Text(raw_text[cursor : match.start()]))
                target_uri = (
                    str(builder.get_target_uri(target_doc))
                    if hasattr(builder, "get_target_uri")
                    else f"{target_doc}/"
                )
                refnode = nodes.reference(
                    "",
                    "",
                    internal=True,
                    refuri=f"{doc_prefix}{target_uri}#{node_id}",
                    reftitle=fqname,
                )
                refnode["classes"].extend(["reference", "internal"])
                role_cls = _OBJTYPE_ROLE_CLASSES.get(objtype, "py-obj")
                lit = nodes.literal("", token)
                lit["classes"].extend(["xref", "py", role_cls])
                refnode += lit
                built.append(refnode)
                cursor = match.end()
                changed = True

            if changed:
                if cursor < len(raw_text):
                    built.append(nodes.Text(raw_text[cursor:]))
                replacements.append((text_node, built))

    for text_node, new_nodes in replacements:
        parent = text_node.parent
        if parent is not None:
            parent.replace(text_node, new_nodes)


def setup(app: Sphinx) -> ExtensionMetadata:
    """Register recipe generation, directives, and HTML context hooks."""
    app.add_directive("vt-step-meta", VtStepMetaDirective)
    app.connect("builder-inited", _on_builder_inited)
    app.connect("doctree-resolved", _resolve_step_meta_nodes)
    app.connect("doctree-resolved", _link_recipe_prose_nodes)
    app.connect("html-page-context", _on_html_page_context)
    return {
        "version": "0.1.0",
        "parallel_read_safe": True,
        "parallel_write_safe": True,
    }


__all__ = [
    "TOPICS",
    "RecipeMeta",
    "TopicSpec",
    "VtStepMetaDirective",
    "generate_examples_docs",
    "render_examples_index_markdown",
    "render_recipe_markdown",
    "render_topic_index_markdown",
    "resolve_recipe_meta",
    "setup",
]
