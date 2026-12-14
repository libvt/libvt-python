"""Build the public module and member pages from the installed Python API."""

from __future__ import annotations

import enum
import functools
import importlib
import inspect
import json
import re
import types
import typing as t
from collections import abc
from pathlib import Path

from docutils import nodes
from sphinx import addnodes
from sphinx.domains.python import PythonDomain
from sphinx.util.inspect import stringify_signature
from sphinx.util.typing import restify, stringify_annotation

from docs._ext.vt_reference_catalog import (
    CLASS_HELP,
    CONSTRUCT,
    FIELD_HELP,
    INHERITED,
    INSTANCE_FIELDS,
    MODULE_GUIDE,
    MODULES,
    PREVIOUS_MODULES,
    SUMMARY,
    TASK_GUIDE,
    TASKS,
)

if t.TYPE_CHECKING:
    from sphinx.application import Sphinx
    from sphinx.environment import BuildEnvironment
    from sphinx.util.typing import ExtensionMetadata


_SNAPSHOT_FIXTURE = "libvt.contrib.syrupy.vt_snapshot"

_MODULE_GROUPS: dict[str, tuple[str, str]] = {
    "frame": ("core", "Core"),
    "terminal": ("core", "Core"),
    "observation": ("core", "Core"),
    "style": ("core", "Core"),
    "graphics": ("core", "Core"),
    "unicode": ("core", "Core"),
    "session": ("processes", "Processes & Streams"),
    "aio": ("processes", "Processes & Streams"),
    "backends": ("processes", "Processes & Streams"),
    "contrib.tmux": ("processes", "Processes & Streams"),
    "parser": ("protocols", "Protocols & Parsing"),
    "codec": ("protocols", "Protocols & Parsing"),
    "events": ("protocols", "Protocols & Parsing"),
    "input": ("protocols", "Protocols & Parsing"),
    "modes": ("protocols", "Protocols & Parsing"),
    "status": ("protocols", "Protocols & Parsing"),
    "host": ("protocols", "Protocols & Parsing"),
    "testing": ("testing-replay", "Testing & Replay"),
    "recording": ("testing-replay", "Testing & Replay"),
    "recorder": ("testing-replay", "Testing & Replay"),
    "contrib.pytest": ("testing-replay", "Testing & Replay"),
    "contrib.syrupy": ("testing-replay", "Testing & Replay"),
    "config": ("configuration", "Configuration & Runtime"),
    "profiles": ("configuration", "Configuration & Runtime"),
    "errors": ("configuration", "Configuration & Runtime"),
    "contrib.accelerator": ("configuration", "Configuration & Runtime"),
}


def _breadcrumb(
    module: str, owner: str, module_title: str, symbol: str | None = None
) -> str:
    group_slug, group_title = _MODULE_GROUPS[module]
    module_doc = "frames" if module == "frame" else f"{owner}/index"
    parts = [
        "{doc}`API Reference </api/index>`",
        f"{{doc}}`{group_title} </api/{group_slug}>`",
        f"{{doc}}`{module_title} </api/{module_doc}>`",
    ]
    if symbol is not None:
        parts.append(f"{{py:class}}`{symbol}`")
    return " / ".join(parts) + "\n\n"


class _PublicPythonDomain(PythonDomain):
    """Export an explicitly importable pytest fixture under both public roles."""

    def get_objects(self) -> abc.Iterator[tuple[str, str, str, str, str, int]]:
        for item in super().get_objects():
            yield item
            name, display, kind, doc, anchor, priority = item
            if name == _SNAPSHOT_FIXTURE and kind == "function":
                yield name, display, "fixture", doc, anchor, priority


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _section(title: str, level: int = 2) -> str:
    return f"{'#' * level} {title}\n\n"


def _sphinx_markup(source: str) -> str:
    """Parse the reStructuredText that Sphinx emits for autodoc and type links."""
    return f"```{{eval-rst}}\n{source.strip()}\n```\n\n"


def _owner(module: str) -> str:
    if module == "frame":
        return "frames"
    if module == "contrib.pytest":
        return "pytest-plugin"
    return module.rsplit(".", 1)[-1].replace("_", "-")


def _summary(value: object, key: str) -> str:
    if key in SUMMARY:
        return SUMMARY[key]
    doc = inspect.getdoc(value)
    return doc.split("\n\n", 1)[0].replace("\n", " ") if doc else ""


def _toc(children: list[str]) -> str:
    pages = "\n".join(f"/api/{p}" for p in children)
    return f"\n```{{toctree}}\n:hidden:\n\n{pages}\n```\n"


def _link(path: str, label: str, summary: str = "") -> str:
    tail = f" — {summary}" if summary else ""
    return f"- {{doc}}`{label} </api/{path}>`{tail}\n"


def _cards(items: list[tuple[str, str, str]]) -> str:
    """Render navigable Sphinx Design cards with one destination per card."""
    body = "::::{grid} 1 1 2 2\n:gutter: 2 2 3 3\n\n"
    for route, label, summary in items:
        body += (
            f":::{{grid-item-card}} {label}\n:link: /api/{route}\n:link-type: doc\n\n"
        )
        if summary:
            body += f"{summary}\n"
        body += ":::\n\n"
    return body + "::::\n\n"


def _write(root: Path, route: str, content: str) -> None:
    dest = root / (route + ".md")
    dest.parent.mkdir(parents=True, exist_ok=True)
    source = "% Generated by docs._ext.vt_reference.\n\n" + content.rstrip() + "\n"
    if not dest.exists() or dest.read_text(encoding="utf-8") != source:
        dest.write_text(source, encoding="utf-8")


@functools.cache
def _public_aliases() -> dict[t.TypeAliasType, str]:
    aliases = {}
    for module, definition in MODULES.items():
        owner = importlib.import_module("libvt." + module)
        for names in definition.sections.values():
            for name in names.split():
                value = getattr(owner, name)
                if isinstance(value, t.TypeAliasType):
                    aliases.setdefault(value, f"{owner.__name__}.{name}")
    return aliases


def _field_expression(value: object) -> str:
    if isinstance(value, t.TypeAliasType):
        public = _public_aliases().get(value)
        return (
            "~" + public
            if public
            else stringify_annotation(value.__value__, mode="smart")
        )
    if t.get_origin(value) in (types.UnionType, t.Union):
        return " | ".join(_field_expression(arg) for arg in t.get_args(value))
    return stringify_annotation(value, mode="smart")


def _field_types(cls: type) -> dict[str, str]:
    """Give Sphinx the field type expression, including nested public objects."""
    annotations = inspect.get_annotations(cls)
    if not any(isinstance(value, t.ForwardRef) for value in annotations.values()):
        return {key: str(value) for key, value in annotations.items()}
    try:
        resolved = t.get_type_hints(cls, include_extras=True)
    except NameError:
        # An annotation can refer to a type imported only for static checking.
        resolved = {}
    result = {}
    for key, value in annotations.items():
        if key in resolved:
            result[key] = _field_expression(resolved[key])
        elif isinstance(value, t.ForwardRef):
            result[key] = value.__forward_arg__
        else:
            result[key] = str(value)
    return result


def _generic_method_signature(obj: object) -> str:
    """Keep type parameters in the declaration of a generic method."""
    if isinstance(obj, (staticmethod, classmethod)):
        obj = obj.__func__
    if not inspect.isfunction(obj) or not getattr(obj, "__type_params__", ()):
        return ""
    declared = inspect.signature(obj)
    params = tuple(declared.parameters.values())
    if params and params[0].name in {"self", "cls"}:
        declared = declared.replace(parameters=params[1:])
    return stringify_signature(declared, unqualified_typehints=True)


def _members(cls: type) -> dict[str, tuple[str, str]]:
    result = {
        name: ("attribute", annotation)
        for name, annotation in INSTANCE_FIELDS.get(cls.__name__, {}).items()
    }
    public_bases = [
        b
        for b in cls.__mro__[1:]
        if b.__module__.startswith("libvt.") and not b.__name__.startswith("_")
    ]
    inherited = {b for public in public_bases for b in public.__mro__}
    for base in reversed(cls.__mro__):
        if base is not cls and (
            not base.__module__.startswith("libvt.")
            or not base.__name__.startswith("_")
            or base in inherited
        ):
            continue
        result.update(
            {
                key: ("attribute", annotation)
                for key, annotation in _field_types(base).items()
                if not key.startswith("_")
            }
        )
        for key, obj in vars(base).items():
            if key.startswith("_"):
                continue
            if isinstance(obj, property):
                result[key] = ("property", "")
            elif inspect.isfunction(obj) or isinstance(
                obj, (classmethod, staticmethod)
            ):
                result[key] = ("method", _generic_method_signature(obj))
    indexed = {
        "Region": "__getitem__",
        "Row": "__getitem__",
        "TerminalFactory": "__call__",
        "ProcessFactory": "__call__",
        "AsyncProcessFactory": "__call__",
        "PtyFactory": "__call__",
    }
    special = indexed.get(cls.__name__)
    if special:
        result[special] = ("method", "")
    return result


_EXAMPLES = Path(__file__).with_name("reference_examples")


def _page_examples() -> dict[str, str]:
    """Read the MyST examples for each API page from the source distribution."""
    examples: dict[str, str] = {}
    for path in sorted(_EXAMPLES.glob("*.md")):
        for section in path.read_text(encoding="utf-8").split("% example-for: ")[1:]:
            route, source = section.split("\n", 1)
            if route in examples or not source.strip():
                msg = f"{path}: duplicate or empty API example for {route!r}"
                raise ValueError(msg)
            examples[route] = source.strip() + "\n\n"
    return examples


@functools.cache
def _example_members() -> frozenset[str]:
    text = (_EXAMPLES / "members.md").read_text(encoding="utf-8")
    return frozenset(re.findall(r"^## `([\w.]+)`$", text, re.MULTILINE))


def _member_example(key: str, *, autodoc: bool) -> str:
    """Include the same Markdown under a MyST field or an autodoc signature."""
    if key not in _example_members():
        return ""
    source = "/_ext/reference_examples/members.md"
    if autodoc:
        # Sphinx parses added method content together with the docstring.
        return (
            f"\n\n   .. include:: {source}\n"
            "      :parser: myst_parser.sphinx_\n"
            f"      :start-after: ## `{key}`\n"
            "      :end-before: % end"
        )
    return (
        f"\n\n```{{include}} {source}\n"
        f':start-after: "## `{key}`"\n'
        ':end-before: "% end"\n```'
    )


def _emit_members(
    symbol: str, names: list[str], members: dict[str, tuple[str, str]]
) -> str:
    sections = []
    for name in names:
        kind, annotation = members[name]
        key = f"{symbol}.{name}"
        if kind == "attribute":
            body = f":::{{py:attribute}} {key}\n:type: {annotation}"
            if doc := FIELD_HELP.get(key):
                body += f"\n\n{doc}"
            body += _member_example(key, autodoc=False)
            sections.append(body + "\n:::\n\n")
        else:
            directive = f".. auto{kind}:: {key}{annotation}"
            directive += _member_example(key, autodoc=True)
            sections.append(_sphinx_markup(directive))
    return "".join(sections)


def _class_page(
    root: Path,
    module: str,
    symbol: str,
    value: type,
    page: str,
    header: str,
    examples: dict[str, str],
    crumb: str,
) -> str:
    if issubclass(value, BaseException):
        signature = symbol
        if symbol == "ScreenMismatch":
            signature += "(*args: object, actual: Region | None = None)"
        body = _sphinx_markup(f".. autoexception:: {signature}")
        bases = [base for base in value.__bases__ if not base.__name__.startswith("_")]
        if bases:
            parents = [
                f"{{py:exc}}`~{base.__module__}.{base.__name__}`" for base in bases
            ]
            body += "Inherits from " + " and ".join(parents) + ".\n\n"
    elif symbol in CONSTRUCT:
        body = _sphinx_markup(f".. autoclass:: {symbol}")
    else:
        summary = _summary(value, module + "." + symbol)
        body = f":::{{py:class}} {symbol}\n\n{summary}\n:::\n\n"
    if guide := CLASS_HELP.get(module + "." + symbol):
        body = guide + "\n\n" + body
    if symbol in INHERITED:
        body += (
            f"See {{py:class}}`{INHERITED[symbol]}` for the inherited operations.\n\n"
        )
    if symbol == "Frame":
        body += (
            "Use {py:attr}`Region.lines` for physical rows and {py:meth}`Region.find` "
            "for logical text. A single index returns a {py:class}`Row`. Two integer "
            "indices return a {py:class}`Cell`.\n\n"
        )
    body += examples.get(page, "")
    if issubclass(value, enum.Enum):
        groups: dict[str, list[str]] = {}
        for name, member in value.__members__.items():
            title = "Values"
            if symbol == "DecMode":
                if member.value < 1000:
                    title = "Screen and cursor modes"
                elif member.value < 1047:
                    title = "Mouse and focus modes"
                else:
                    title = "Alternate screens, input and synchronization"
            groups.setdefault(title, []).append(name)
        routes = []
        for title, names in groups.items():
            definitions = ""
            for name in names:
                wire_value = value.__members__[name].value
                definitions += (
                    f":::{{py:attribute}} {symbol}.{name}\n"
                    f":value: {json.dumps(repr(wire_value))}\n:::\n\n"
                )
            if len(groups) == 1:
                body += _section(title) + definitions
            else:
                route = page + "/" + _slug(title)
                routes.append(route)
                body += _link(route, title)
                _write(
                    root,
                    route,
                    _section(title, 1)
                    + crumb
                    + header
                    + examples.get(route, "")
                    + definitions,
                )
        if routes:
            body += _toc(routes)
        return body

    members = _members(value)
    groups = TASKS.get(symbol, {})
    more = dict(members)
    routes = []
    if groups:
        body += _section("Operations")
        operations = []
        for title, selected in groups.items():
            names = [n for n in selected.split() if n in members]
            if not names:
                continue
            for n in names:
                more.pop(n, None)
            route = page + "/" + _slug(title)
            routes.append(route)
            operations.append((route, title, ", ".join(f"`{n}`" for n in names)))
            _write(
                root,
                route,
                _section(title, 1)
                + crumb
                + header
                + (TASK_GUIDE[route] + "\n\n" if route in TASK_GUIDE else "")
                + examples.get(route, "")
                + _emit_members(symbol, names, members),
            )
        body += _cards(operations)
    if more:
        body += _section("Members") + _emit_members(symbol, list(more), more)
    if routes:
        body += _toc(routes)
    return body


def _generate(app: Sphinx) -> None:
    examples = _page_examples()
    root = Path(app.srcdir) / "api"
    for module, info in MODULES.items():
        api = importlib.import_module("libvt." + module)
        owner = _owner(module)
        header = f":::{{currentmodule}} libvt.{module}\n:::\n\n"
        overview = _section(info.title, 1) + f":::{{py:module}} libvt.{module}\n:::\n\n"
        overview += MODULE_GUIDE[module] + "\n\n"
        children = []
        for group, names in info.sections.items():
            overview += _section(group)
            cards = []
            for symbol in names.split():
                value = getattr(api, symbol)
                slugs = {
                    "frame.changes": "compare-frames",
                    "testing.Golden": "golden-record",
                    "contrib.tmux.PROFILE": "default-profile",
                }
                route = owner + "/" + slugs.get(module + "." + symbol, _slug(symbol))
                summary = _summary(value, module + "." + symbol)
                cards.append((route, symbol, summary))
                children.append(route)
                owner_crumb = _breadcrumb(module, owner, info.title)
                symbol_crumb = _breadcrumb(module, owner, info.title, symbol)
                if inspect.isclass(value):
                    body = _class_page(
                        root,
                        module,
                        symbol,
                        value,
                        route,
                        header,
                        examples,
                        symbol_crumb,
                    )
                elif module == "contrib.syrupy" and symbol == "vt_snapshot":
                    body = _sphinx_markup(".. autofunction:: vt_snapshot")
                    body += (
                        "Request this function-scoped fixture from pytest when the "
                        "Syrupy plugin is installed.\n\n"
                    )
                elif symbol.startswith("vt_") and module == "contrib.pytest":
                    body = _sphinx_markup(f".. autofixture:: libvt.{module}.{symbol}")
                elif inspect.isroutine(value):
                    body = _sphinx_markup(f".. autofunction:: {symbol}")
                elif isinstance(value, t.TypeAliasType):
                    body = f":::{{py:type}} {symbol}\n\n{summary}\n:::\n\n"
                    body += _sphinx_markup(restify(value.__value__, mode="smart"))
                else:
                    body = (
                        f":::{{py:data}} {symbol}\n"
                        f":type: {type(value).__name__}\n\n{summary}\n:::\n\n"
                    )
                if guide := TASK_GUIDE.get(route):
                    body = guide + "\n\n" + body
                if not inspect.isclass(value):
                    body += examples.get(route, "")
                _write(root, route, _section(symbol, 1) + owner_crumb + header + body)
            overview += _cards(cards)
        if module == "frame":
            inventory = "frames/symbols"
            # The hand-written landing page supplies the recipe and task cards.
            overview = overview.replace(
                _section(info.title, 1), _section("Frame symbols", 1), 1
            )
        else:
            inventory = owner + "/index"
        _write(root, inventory, overview + _toc(children))


def setup(app: Sphinx) -> ExtensionMetadata:
    """Generate normal Sphinx domain pages before document discovery."""
    app.add_domain(_PublicPythonDomain, override=True)
    app.connect("builder-inited", _generate)
    app.connect("doctree-read", _abbreviate_defaults)
    app.connect("doctree-read", _name_card_links)
    app.connect("doctree-read", _use_registered_roles)
    app.connect("doctree-resolved", _previous_member_anchors)
    app.connect("env-updated", _note_public_aliases)
    app.connect("html-page-context", _redirects)
    app.connect("html-page-context", _limit_navigation_depth, priority=600)
    return {"parallel_read_safe": True, "parallel_write_safe": True}


def _use_registered_roles(_app: Sphinx, tree: nodes.document) -> None:
    """Resolve annotations and the importable fixture through their canonical roles."""
    aliases = _public_aliases()
    names = set(aliases.values())
    # Sphinx can shorten config.RGB to RGB in a signature. In prose the
    # same spelling can refer to the class in libvt.style.
    annotations = {name.removeprefix("libvt."): name for name in names}
    annotations.update({alias.__name__: name for alias, name in aliases.items()})
    for signature in tree.findall(addnodes.desc_signature):
        for ref in signature.findall(addnodes.pending_xref):
            if ref.get("refdomain") == "py" and ref.get("reftype") == "class":
                target = ref["reftarget"]
                ref["reftarget"] = annotations.get(target, target)

    for ref in tree.findall(addnodes.pending_xref):
        if (
            ref.get("refdomain") == "py"
            and ref.get("reftype") == "class"
            and ref.get("reftarget") in names
        ):
            ref["reftype"] = "type"
        elif (
            ref.get("refdomain") == "py"
            and ref.get("reftype") == "fixture"
            and ref.get("reftarget") == _SNAPSHOT_FIXTURE
        ):
            ref["reftype"] = "func"


def _name_card_links(_app: Sphinx, tree: nodes.document) -> None:
    """Give the stretched link the card title that a reader sees."""
    for card in tree.findall(nodes.container):
        if "sd-card" not in card["classes"]:
            continue
        title = next(
            (
                n
                for n in card.findall(nodes.container)
                if "sd-card-title" in n["classes"]
            ),
            None,
        )
        if title is None:
            continue
        for link in card.findall(nodes.Element):
            if "sd-stretched-link" not in link["classes"]:
                continue
            label = title.astext().strip()
            if isinstance(link, addnodes.pending_xref):
                link["refexplicit"] = True
            link[:] = [nodes.inline("", label)]
            break


def _redirects(
    app: Sphinx,
    pagename: str,
    _template: str,
    context: dict[str, object],
    _tree: object,
) -> None:
    # Previous editions kept public signatures on these four long pages.
    if pagename not in {
        "api/frames",
        "api/modules",
        "topics/testing",
        "topics/hosting",
    }:
        return
    links = {}
    for (
        name,
        _,
        kind,
        docname,
        anchor,
        _,
    ) in app.env.domains.python_domain.get_objects():
        if kind == "module":
            old_anchor = "module-" + name
        elif name.startswith("libvt."):
            old_anchor = name
        else:
            continue
        if pagename != docname:
            links[old_anchor] = (
                app.builder.get_relative_uri(pagename, docname) + "#" + anchor
            )
    context["vt_reference_redirects"] = links


def _limit_navigation_depth(
    _app: Sphinx,
    _pagename: str,
    _templatename: str,
    context: dict[str, object],
    _tree: object,
) -> None:
    """Cap the left sidebar tree at depth 3 while keeping active highlights."""
    toctree = context.get("toctree")
    if not callable(toctree):
        return
    from gp_furo_theme.navigation import get_navigation_tree

    toctree_html = toctree(
        collapse=False,
        titles_only=True,
        maxdepth=3,
        includehidden=True,
    )
    if isinstance(toctree_html, str):
        context["furo_navigation_tree"] = get_navigation_tree(toctree_html)


@functools.cache
def _public_defaults() -> dict[str, str]:
    from libvt import config

    constructors = (
        config.Config,
        config.Profile,
        config.Identity,
        config.Policy,
        config.Limits,
        config.ScreenBehavior,
        config.InputBehavior,
        config.UnicodeBehavior,
        config.QueryBehavior,
        config.Theme,
    )
    result = {repr(cls()): f"{cls.__name__}()" for cls in constructors}
    result[repr(config.Theme().palette)] = "Theme().palette"
    result["_DEFAULT_CONFIG"] = "Config()"
    result["_DEFAULT_CONFIG.limits"] = "Limits()"
    return result


def _abbreviate_defaults(_app: Sphinx, tree: nodes.document) -> None:
    # Dataclass-generated signatures expand a stored palette to 256 RGB triples.
    # Use the equal public Python expression in the normal Sphinx signature node.
    defaults = _public_defaults()
    for param in tree.findall(addnodes.desc_parameter):
        if not param.children:
            continue
        default = param.children[-1]
        if type(default) is nodes.inline:
            spelling = defaults.get(default.astext())
            if spelling:
                default.children[:] = [nodes.Text(spelling)]


def _previous_member(name: str, owner: str, previous: str) -> bool:
    """Keep an old member link only where the shim offers the same import."""
    if not name.startswith(owner + "."):
        return False
    member = name[len(owner) + 1 :].split(".", 1)[0]
    return member in importlib.import_module(previous).__all__


def _previous_member_anchors(_app: Sphinx, tree: nodes.document, docname: str) -> None:
    """Keep bookmarks to the same member after its module moves under contrib."""
    if not docname.startswith(("api/pytest-plugin/", "api/accelerator/")):
        return
    for element in tree.findall(nodes.Element):
        anchors = element.get("ids", [])
        for anchor in tuple(anchors):
            for owner, previous in PREVIOUS_MODULES.items():
                if anchor == "module-" + owner or _previous_member(
                    anchor, owner, previous
                ):
                    anchors.append(anchor.replace(owner, previous, 1))


def _note_public_aliases(_app: Sphinx, env: BuildEnvironment) -> None:
    import libvt

    objects = env.domains.python_domain.objects
    for previous, current in (("RgbColor", "RGB"), ("IndexedColor", "Indexed")):
        if entry := objects.get(f"libvt.style.{current}"):
            objects[f"libvt.style.{previous}"] = entry._replace(aliased=True)
    originals = tuple(objects.items())
    modules = env.domains.python_domain.modules
    for owner, previous in PREVIOUS_MODULES.items():
        if owner in modules:
            modules[previous] = modules[owner]
        for name, entry in originals:
            if name == owner or _previous_member(name, owner, previous):
                objects.setdefault(
                    previous + name[len(owner) :], entry._replace(aliased=True)
                )
    for package_name in libvt.__all__:
        value = getattr(libvt, package_name)
        if (owner := getattr(value, "__module__", None)) is not None:
            prefix = f"{owner}.{package_name}"
            for name, entry in originals:
                if name == prefix or name.startswith(prefix + "."):
                    objects.setdefault(
                        "libvt." + name[len(owner) + 1 :], entry._replace(aliased=True)
                    )
    from libvt.contrib import tmux

    for export in tmux.__all__:
        obj = getattr(tmux, export)
        owner = getattr(obj, "__module__", None)
        if owner and owner.startswith("libvt.contrib.tmux_"):
            alias = f"{owner}.{export}"
            if entry := objects.get(f"libvt.contrib.tmux.{export}"):
                objects.setdefault(alias, entry._replace(aliased=True))
    for cls, base in INHERITED.items():
        for name, entry in originals:
            parts = name.rsplit(".", 2)
            if len(parts) == 3 and parts[-2] == base:
                alias = f"{parts[0]}.{cls}.{parts[-1]}"
                objects.setdefault(alias, entry._replace(aliased=True))
