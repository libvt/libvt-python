"""Rewrite LLM Markdown exports from rendered Sphinx HTML.

``sphinx_gp_llms`` copies raw Markdown sources at ``build-finished`` (priority
500), which leaves ``{eval-rst}`` and autodoc directives unexpanded in generated
API pages. This extension runs afterward (priority 700) to convert each rendered
HTML ``<article>`` into clean Markdown for ``.md`` twins and ``llms-full.txt``.
"""

from __future__ import annotations

import fnmatch
import html.parser
import pathlib
import posixpath
import re
import typing as t
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

from sphinx.util.logging import getLogger

if t.TYPE_CHECKING:
    from sphinx.application import Sphinx
    from sphinx.util.typing import ExtensionMetadata


class _LlmBuilder(t.Protocol):
    @property
    def format(self) -> str: ...

    def get_target_uri(self, docname: str, typ: str | None = None) -> str: ...


class _LlmTitleNode(t.Protocol):
    def astext(self) -> str: ...


class _LlmEnv(t.Protocol):
    @property
    def found_docs(self) -> set[str]: ...

    @property
    def titles(self) -> t.Mapping[str, _LlmTitleNode]: ...

    def doc2path(self, docname: str, base: bool = True) -> str | pathlib.Path: ...


class _LlmApp(t.Protocol):
    @property
    def outdir(self) -> str | pathlib.Path: ...

    @property
    def env(self) -> _LlmEnv: ...

    @property
    def builder(self) -> _LlmBuilder: ...

    @property
    def config(self) -> t.Any: ...


logger = getLogger(__name__)

_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_SKIP_TAGS = frozenset(
    {
        "style",
        "noscript",
        "script",
        "button",
        "template",
        "input",
        "select",
        "textarea",
    }
)
_SKIP_CLASSES = frozenset(
    {
        "headerlink",
        "viewcode-link",
        "copybtn",
        "vt-player-controls",
        "vt-player-mount",
        "vt-graph__portrait",
        "gp-sphinx-api-layout--mobile",
        "gp-sphinx-toolbar",
    }
)
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
_LANG_ALIASES = {
    "default": "",
    "none": "",
    "text": "",
    "pycon": "python",
}


def _inline_code(text: str) -> str:
    """Wrap *text* in Markdown inline backticks without breaking nested backticks."""
    longest = max(
        (len(match.group(0)) for match in re.finditer(r"`+", text)), default=0
    )
    fence = "`" * (longest + 1)
    if text.startswith("`") or text.endswith("`"):
        return f"{fence} {text} {fence}"
    return f"{fence}{text}{fence}"


def _code_fence(code: str, lang: str, indent: str = "") -> str:
    """Format *code* as a fenced Markdown block using enough backticks."""
    longest = max(
        (len(match.group(0)) for match in re.finditer(r"`{3,}", code)), default=2
    )
    fence = "`" * (longest + 1)
    lines = [f"{fence}{lang}", *code.rstrip("\n").splitlines(), fence]
    if indent:
        block = "\n".join(f"{indent}{line}" if line else "" for line in lines)
    else:
        block = "\n".join(lines)
    return f"\n\n{block}\n\n"


def _collapse_newlines(text: str) -> str:
    """Collapse blank-line runs outside fenced code blocks."""
    out: list[str] = []
    fence: str | None = None
    blank_run = 0
    for line in text.splitlines():
        stripped = line.strip()
        if fence is None:
            if stripped.startswith("```"):
                fence = stripped[: len(stripped) - len(stripped.lstrip("`"))]
                blank_run = 0
                out.append(line.rstrip())
            elif not stripped:
                blank_run += 1
                if blank_run == 1 and out:
                    out.append("")
            else:
                blank_run = 0
                out.append(line.rstrip())
        else:
            out.append(line)
            if stripped == fence:
                fence = None
    cleaned = "\n".join(out).strip()
    return f"{cleaned}\n" if cleaned else ""


def _rewrite_href(
    href: str,
    *,
    page_uri: str,
    target_dir: str | None,
    base_url: str,
) -> str:
    """Adjust an HTML-relative href for a ``.md`` twin or ``llms-full.txt``."""
    split = urlsplit(href)
    if split.scheme or split.netloc or href.startswith("/"):
        return href
    if href.startswith("#"):
        return urljoin(base_url + page_uri, href) if base_url else href
    if not base_url and target_dir is None:
        return href

    joined = urljoin("https://rel.invalid/" + page_uri.lstrip("/"), href)
    parsed = urlsplit(joined)
    path = parsed.path.lstrip("/")
    suffix = ""
    if parsed.query:
        suffix += f"?{parsed.query}"
    if parsed.fragment:
        suffix += f"#{parsed.fragment}"

    if base_url:
        return f"{base_url}{path}{suffix}"

    assert target_dir is not None
    if not path:
        rel = posixpath.relpath(".", start=target_dir)
        base_rel = "./" if rel == "." else f"{rel}/"
        return f"{base_rel}{suffix}"

    trimmed = path.rstrip("/") or "."
    rel = posixpath.relpath(trimmed, start=target_dir)
    if path.endswith("/") and not rel.endswith("/"):
        rel += "/"
    return f"{rel}{suffix}"


@dataclass
class _TagFrame:
    tag: str
    classes: frozenset[str] = frozenset()
    kind: str = ""
    meta: str = ""
    target_pushed: bool = False
    pushed_lang: bool = False
    skipped: bool = False
    li_indent: str = ""


@dataclass
class _TableState:
    rows: list[list[str]] = field(default_factory=list)
    current_row: list[str] | None = None


class _ArticleMarkdownParser(html.parser.HTMLParser):
    """Convert rendered Sphinx ``<article>`` HTML into Markdown."""

    def __init__(
        self,
        *,
        page_uri: str = "",
        target_dir: str | None = None,
        base_url: str = "",
    ) -> None:
        super().__init__(convert_charrefs=True)
        self._page_uri = page_uri
        self._target_dir = target_dir
        self._base_url = base_url
        self._article_depth = 0
        self._skip_depth = 0
        self._pre_depth = 0
        self._sig_depth = 0
        self._heading_depth = 0
        self._table_cell_depth = 0
        self._inline_code_depth = 0
        self._graph_depth = 0
        self._stack: list[_TagFrame] = []
        self._lang_stack: list[str] = []
        self._list_stack: list[tuple[str, int]] = []
        self._li_indents: list[str] = []
        self._tables: list[_TableState] = []
        self._targets: list[list[str]] = [[]]

    @property
    def markdown(self) -> str:
        """Return rendered Markdown text from all parsed ``<article>`` nodes."""
        return _collapse_newlines("".join(self._targets[0]))

    def close(self) -> None:
        super().close()
        self._unwind_stack()

    def _emit(self, text: str) -> None:
        if text:
            self._targets[-1].append(text)

    def _list_indent(self) -> str:
        return "".join(self._li_indents)

    def _emit_block_start(self) -> None:
        buf = self._targets[-1]
        if not buf:
            return
        tail = "".join(buf[-4:])
        if re.search(r"(?:^|\n)[ ]*(?:- |\d+\. )$", tail):
            return
        indent = self._list_indent()
        if indent and tail.endswith("\n\n" + indent):
            return
        if not indent and tail.endswith("\n\n"):
            return
        self._emit("\n\n" + indent)

    def _unwind_stack(self) -> None:
        while self._stack:
            frame = self._stack.pop()
            if frame.skipped:
                self._skip_depth = max(0, self._skip_depth - 1)
            elif self._skip_depth == 0:
                self._close_frame(frame)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        classes = frozenset(attr_map.get("class", "").split())
        is_void = tag in _VOID_TAGS

        if self._article_depth == 0:
            if tag == "article" and not is_void:
                self._article_depth = 1
            return

        if not is_void and tag == "article":
            self._article_depth += 1

        if self._skip_depth > 0:
            if not is_void:
                self._skip_depth += 1
                self._stack.append(_TagFrame(tag=tag, classes=classes, skipped=True))
            return

        is_object_graph = tag == "svg" and "vt-graph__desktop" in classes
        if (
            (tag == "svg" and not is_object_graph)
            or tag in _SKIP_TAGS
            or (classes & _SKIP_CLASSES)
        ):
            if not is_void:
                self._skip_depth = 1
                self._stack.append(_TagFrame(tag=tag, classes=classes, skipped=True))
            return

        if self._graph_depth > 0:
            if is_void:
                return
            frame = _TagFrame(tag=tag, classes=classes)
            parent_tag = self._stack[-1].tag if self._stack else ""
            if tag == "svg":
                self._graph_depth += 1
            elif tag == "title" and parent_tag in {"svg", "g"}:
                frame.kind = "graph_title"
                frame.meta = parent_tag
                frame.target_pushed = True
                self._targets.append([])
            self._stack.append(frame)
            return

        if is_object_graph:
            if not is_void:
                self._emit_block_start()
                self._graph_depth = 1
                self._stack.append(_TagFrame(tag=tag, classes=classes, kind="graph"))
            return

        if tag == "br":
            if self._pre_depth > 0:
                self._emit("\n")
            elif self._sig_depth or self._heading_depth or self._table_cell_depth:
                self._emit(" ")
            else:
                self._emit("\n" + self._list_indent())
            return

        if tag == "hr":
            if self._pre_depth == 0 and self._table_cell_depth == 0:
                self._emit("\n\n" + self._list_indent() + "---\n\n")
            return

        if is_void:
            if tag == "img" and self._pre_depth == 0:
                alt = " ".join(attr_map.get("alt", "").split())
                if alt:
                    self._emit(alt)
            return

        frame = _TagFrame(tag=tag, classes=classes)

        highlight_lang = next(
            (
                cls.removeprefix("highlight-")
                for cls in sorted(classes)
                if cls.startswith("highlight-")
            ),
            "",
        )
        code_lang = next(
            (
                cls.removeprefix("language-")
                for cls in sorted(classes)
                if cls.startswith("language-")
            ),
            "",
        )
        if highlight_lang:
            self._lang_stack.append(_LANG_ALIASES.get(highlight_lang, highlight_lang))
            frame.pushed_lang = True
        elif tag == "code" and code_lang:
            resolved_lang = _LANG_ALIASES.get(code_lang, code_lang)
            if self._pre_depth > 0:
                for outer in reversed(self._stack):
                    if outer.kind == "pre":
                        if not outer.meta:
                            outer.meta = resolved_lang
                        break
            else:
                self._lang_stack.append(resolved_lang)
                frame.pushed_lang = True

        if tag == "pre":
            self._pre_depth += 1
            frame.kind = "pre"
            frame.meta = self._lang_stack[-1] if self._lang_stack else ""
            frame.target_pushed = True
            self._targets.append([])
        elif tag in _HEADING_TAGS and self._pre_depth == 0:
            self._heading_depth += 1
            frame.kind = "heading"
            frame.meta = tag[1]
            frame.target_pushed = True
            self._targets.append([])
        elif tag == "dt" and self._pre_depth == 0:
            is_sig = "sig" in classes
            if is_sig:
                self._sig_depth += 1
            frame.kind = "sig" if is_sig else "dt"
            frame.target_pushed = True
            self._targets.append([])
        elif tag == "table" and self._pre_depth == 0:
            self._tables.append(_TableState())
            frame.kind = "table"
        elif tag == "tr" and self._pre_depth == 0 and self._tables:
            self._tables[-1].current_row = []
            frame.kind = "tr"
        elif tag in {"th", "td"} and self._pre_depth == 0 and self._tables:
            self._table_cell_depth += 1
            frame.kind = "cell"
            frame.target_pushed = True
            self._targets.append([])
        elif self._pre_depth == 0 and (
            tag == "blockquote" or (tag == "div" and "admonition" in classes)
        ):
            frame.kind = "blockquote"
            frame.target_pushed = True
            self._targets.append([])
        elif tag == "div" and self._pre_depth == 0 and "sd-card-title" in classes:
            self._emit_block_start()
            frame.kind = "sd_card_title"
            frame.target_pushed = True
            self._targets.append([])
        elif tag in {"ul", "ol"} and self._pre_depth == 0:
            if not self._list_stack:
                self._emit_block_start()
            self._list_stack.append((tag, 0))
            frame.kind = "list"
        elif tag == "li" and self._pre_depth == 0 and self._list_stack:
            list_kind, count = self._list_stack[-1]
            count += 1
            self._list_stack[-1] = (list_kind, count)
            marker = f"{count}. " if list_kind == "ol" else "- "
            indent = self._list_indent()
            buf = self._targets[-1]
            tail = "".join(buf[-3:])
            if indent and tail.endswith("\n" + indent):
                self._emit(marker)
            else:
                if buf and not tail.endswith("\n"):
                    self._emit("\n")
                self._emit(f"{indent}{marker}")
            li_pad = " " * len(marker)
            self._li_indents.append(li_pad)
            frame.li_indent = li_pad
            frame.kind = "li"
        elif tag == "p" and self._pre_depth == 0:
            if "admonition-title" in classes:
                frame.kind = "admonition_title"
                frame.target_pushed = True
                self._targets.append([])
            elif self._table_cell_depth > 0:
                if self._targets[-1] and not self._targets[-1][-1].endswith(" "):
                    self._emit(" ")
            elif not self._sig_depth and not self._heading_depth:
                self._emit_block_start()
        elif (
            tag == "code"
            and self._pre_depth == 0
            and self._sig_depth == 0
            and self._heading_depth == 0
        ):
            self._inline_code_depth += 1
            frame.kind = "inline_code"
            frame.target_pushed = True
            self._targets.append([])
        elif (
            tag in {"strong", "b"}
            and self._pre_depth == 0
            and self._sig_depth == 0
            and self._heading_depth == 0
            and self._inline_code_depth == 0
        ):
            frame.kind = "strong"
            frame.target_pushed = True
            self._targets.append([])
        elif (
            tag in {"em", "i"}
            and self._pre_depth == 0
            and self._sig_depth == 0
            and self._heading_depth == 0
            and self._inline_code_depth == 0
        ):
            frame.kind = "em"
            frame.target_pushed = True
            self._targets.append([])
        elif (
            tag == "a"
            and self._pre_depth == 0
            and self._sig_depth == 0
            and self._heading_depth == 0
            and self._inline_code_depth == 0
            and (href := attr_map.get("href", ""))
            and not href.startswith("javascript:")
            and (href != "#" or self._base_url)
        ):
            frame.kind = "link"
            frame.meta = _rewrite_href(
                href,
                page_uri=self._page_uri,
                target_dir=self._target_dir,
                base_url=self._base_url,
            )
            frame.target_pushed = True
            self._targets.append([])

        self._stack.append(frame)

    def handle_endtag(self, tag: str) -> None:
        if self._article_depth == 0 or tag in _VOID_TAGS:
            return
        if tag == "article":
            self._article_depth -= 1
            if self._article_depth == 0:
                self._unwind_stack()
                return

        match_idx = next(
            (
                i
                for i in range(len(self._stack) - 1, -1, -1)
                if self._stack[i].tag == tag
            ),
            None,
        )
        if match_idx is None:
            return

        while len(self._stack) > match_idx:
            frame = self._stack.pop()
            if frame.skipped:
                self._skip_depth = max(0, self._skip_depth - 1)
                continue
            if self._skip_depth == 0:
                self._close_frame(frame)

    def _close_frame(self, frame: _TagFrame) -> None:
        content = "".join(self._targets.pop()) if frame.target_pushed else ""
        try:
            if frame.kind == "graph":
                self._graph_depth = max(0, self._graph_depth - 1)
                self._emit("\n\n")
                return

            if frame.kind == "graph_title":
                title = " ".join(content.split())
                if title:
                    indent = self._list_indent()
                    if frame.meta == "svg":
                        self._emit(f"\n\n{indent}**Diagram: {title}**\n\n")
                    else:
                        self._emit(f"{indent}- {title}\n")
                return

            if self._graph_depth > 0:
                if frame.tag == "svg":
                    self._graph_depth = max(0, self._graph_depth - 1)
                return

            if frame.tag == "pre":
                self._pre_depth -= 1
                if self._table_cell_depth > 0:
                    compact = " ".join(content.split())
                    if compact:
                        self._emit(_inline_code(compact))
                elif content.strip():
                    self._emit(_code_fence(content, frame.meta, self._list_indent()))
                return

            if frame.kind == "heading":
                self._heading_depth -= 1
                text = " ".join(content.split())
                if text:
                    self._emit(f"\n\n{'#' * int(frame.meta)} {text}\n\n")
                return

            if frame.kind == "sig":
                self._sig_depth -= 1
                sig = " ".join(content.split()).rstrip("¶").strip()
                sig = re.sub(r"\s*\[source\]\s*$", "", sig).strip()
                if sig:
                    self._emit(f"\n\n#### {_inline_code(sig)}\n\n")
                return

            if frame.kind == "dt":
                text = " ".join(content.split()).rstrip("¶").strip()
                if text:
                    self._emit(f"\n\n**{text}**\n\n")
                return

            if frame.kind == "admonition_title":
                text = " ".join(content.split())
                if text:
                    self._emit(f"\n\n**{text}**\n\n")
                return

            if frame.kind == "sd_card_title":
                text = " ".join(content.split())
                if text:
                    self._emit(f"**{text}**\n\n")
                return

            if frame.kind == "cell" and self._tables:
                self._table_cell_depth -= 1
                row = self._tables[-1].current_row
                if row is not None:
                    cell = " ".join(content.split()).replace("|", r"\|")
                    row.append(cell)
                return

            if frame.kind == "tr" and self._tables:
                table = self._tables[-1]
                if table.current_row is not None and any(
                    cell for cell in table.current_row
                ):
                    table.rows.append(table.current_row)
                table.current_row = None
                return

            if frame.kind == "table" and self._tables:
                table = self._tables.pop()
                if table.rows:
                    width = max(len(r) for r in table.rows)
                    if width > 0:
                        padded = [r + [""] * (width - len(r)) for r in table.rows]
                        lines = [
                            "| " + " | ".join(padded[0]) + " |",
                            "| " + " | ".join("---" for _ in range(width)) + " |",
                            *("| " + " | ".join(row) + " |" for row in padded[1:]),
                        ]
                        self._emit("\n\n" + "\n".join(lines) + "\n\n")
                return

            if frame.kind == "blockquote":
                body = _collapse_newlines(content).rstrip("\n")
                if body:
                    indent = self._list_indent()
                    quoted = "\n".join(
                        f"{indent}> {line}" if line else f"{indent}>"
                        for line in body.splitlines()
                    )
                    self._emit(f"\n\n{quoted}\n\n")
                return

            if frame.kind == "list" and self._list_stack:
                self._list_stack.pop()
                if not self._list_stack:
                    self._emit("\n\n")
                return

            if frame.kind == "li":
                if frame.li_indent and self._li_indents:
                    self._li_indents.pop()
                if self._targets[-1] and not self._targets[-1][-1].endswith("\n"):
                    self._emit("\n")
                return

            if frame.tag == "p" and self._pre_depth == 0:
                if (
                    self._table_cell_depth == 0
                    and not self._sig_depth
                    and not self._heading_depth
                ):
                    self._emit("\n\n")
                return

            if frame.kind == "inline_code":
                self._inline_code_depth -= 1
                if content:
                    self._emit(_inline_code(content))
                return

            if frame.kind in {"strong", "em"}:
                marker = "**" if frame.kind == "strong" else "*"
                inner = content.strip()
                if inner:
                    lead = " " if content[:1].isspace() else ""
                    trail = " " if content[-1:].isspace() else ""
                    self._emit(f"{lead}{marker}{inner}{marker}{trail}")
                return

            if frame.kind == "link":
                label = content.strip()
                if label:
                    lead = " " if content[:1].isspace() else ""
                    trail = " " if content[-1:].isspace() else ""
                    self._emit(f"{lead}[{label}]({frame.meta}){trail}")
                return

            if frame.tag == "dd" and self._pre_depth == 0:
                self._emit("\n\n")
                return

            if frame.tag == "div" and "sd-card" in frame.classes:
                self._emit("\n\n")
        finally:
            if frame.pushed_lang and self._lang_stack:
                self._lang_stack.pop()

    def handle_data(self, data: str) -> None:
        if self._article_depth == 0 or self._skip_depth > 0:
            return
        if self._graph_depth > 0:
            # Inside SVG diagrams, capture text only inside diagram/edge <title> nodes.
            if self._stack and self._stack[-1].kind == "graph_title":
                self._emit(data)
            return
        if self._pre_depth > 0:
            self._emit(data)
            return
        # Collapse arbitrary HTML source line wraps in prose without joining words.
        text = re.sub(r"\s+", " ", data)
        if (
            self._targets[-1]
            and text.startswith(" ")
            and (
                self._targets[-1][-1].endswith("\n")
                or re.search(
                    r"(?:^|\n)[ ]*(?:- |\d+\. )$", "".join(self._targets[-1][-4:])
                )
            )
        ):
            text = text.lstrip(" ")
        if text == " " and not self._targets[-1]:
            return
        if text:
            self._emit(text)


def html_to_markdown(
    html: str,
    *,
    page_uri: str = "",
    target_dir: str | None = None,
    base_url: str = "",
) -> str:
    """Extract readable Markdown from a rendered Sphinx HTML page's ``<article>``."""
    parser = _ArticleMarkdownParser(
        page_uri=page_uri,
        target_dir=target_dir,
        base_url=base_url,
    )
    parser.feed(html)
    parser.close()
    return parser.markdown


def _strip_matching_h1(markdown: str, title: str) -> str:
    """Drop the page's leading ``# <title>`` heading so ``llms-full.txt`` keeps one."""
    lines = markdown.splitlines()
    idx = 0
    while idx < len(lines):
        stripped = lines[idx].strip()
        if not stripped or re.match(r"^\d+\.\s+", stripped):
            idx += 1
            continue
        break
    if idx < len(lines) and lines[idx].strip() == f"# {title.strip()}":
        del lines[idx]
        if idx < len(lines) and not lines[idx].strip():
            del lines[idx]
        elif idx > 0 and idx == len(lines) and not lines[idx - 1].strip():
            del lines[idx - 1]
    body = "\n".join(lines).strip("\n")
    return f"{body}\n" if body else ""


def _is_excluded(uri: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(uri, pattern) for pattern in patterns)


def _rewrite_llm_outputs(app: _LlmApp, exception: BaseException | None) -> None:
    """Overwrite ``.md`` twins and ``llms-full.txt`` with resolved Sphinx HTML text."""
    if exception is not None:
        return
    if app.builder.format != "html":
        return
    get_outfilename = getattr(app.builder, "get_outfilename", None)
    if not callable(get_outfilename) or not hasattr(app.builder, "get_target_uri"):
        return

    site_url = getattr(app.config, "site_url", None) or getattr(
        app.config, "html_baseurl", None
    )
    if not site_url:
        return
    base_url = site_url if site_url.endswith("/") else site_url + "/"

    generate_twins = bool(getattr(app.config, "llms_generate_md_twins", True))
    generate_full = bool(getattr(app.config, "llms_generate_full", True))
    if not generate_twins and not generate_full:
        return

    outdir = pathlib.Path(app.outdir)
    excludes = list(getattr(app.config, "llms_excludes", []))
    full_filename = str(getattr(app.config, "llms_full_filename", "llms-full.txt"))
    rewritten_twins = 0
    full_parts: list[str] = []

    for docname in sorted(app.env.found_docs):
        uri = app.builder.get_target_uri(docname)
        if _is_excluded(uri, excludes):
            continue

        raw_out = get_outfilename(docname)
        html_path = pathlib.Path(str(raw_out)) if raw_out else None
        raw_html = (
            html_path.read_text(encoding="utf-8", errors="replace")
            if html_path is not None and html_path.is_file()
            else None
        )

        twin_path = outdir / (docname + ".md")
        if generate_twins and raw_html is not None and twin_path.exists():
            twin_dir = posixpath.dirname(docname) or "."
            twin_md = html_to_markdown(raw_html, page_uri=uri, target_dir=twin_dir)
            if twin_md:
                twin_path.write_text(twin_md, encoding="utf-8")
                rewritten_twins += 1

        if generate_full:
            title_node = app.env.titles.get(docname)
            title = title_node.astext() if title_node is not None else docname
            if raw_html is not None:
                full_md = html_to_markdown(raw_html, page_uri=uri, base_url=base_url)
                body = _strip_matching_h1(full_md, title).rstrip()
            else:
                try:
                    source_path = pathlib.Path(app.env.doc2path(docname))
                    body = source_path.read_text(encoding="utf-8").rstrip()
                except (OSError, UnicodeDecodeError):
                    body = f"(content not available for {docname})"
            full_parts.extend(
                [f"# {title}", f"Source: {base_url}{uri}", "", body, "", "---", ""]
            )

    if generate_full:
        full_out = outdir / full_filename
        full_out.parent.mkdir(parents=True, exist_ok=True)
        full_out.write_text("\n".join(full_parts), encoding="utf-8")

    logger.info(
        "vt_llms: rewrote %d resolved .md twins%s",
        rewritten_twins,
        f" and {full_filename}" if generate_full else "",
        type="llms",
        subtype="information",
    )


def setup(app: Sphinx) -> ExtensionMetadata:
    """Register post-build hook rewriting LLM exports from rendered HTML."""
    app.connect("build-finished", _rewrite_llm_outputs, priority=700)
    return {"parallel_read_safe": True, "parallel_write_safe": True}
