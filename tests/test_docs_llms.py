"""Fast unit and freshness checks for documentation generators and LLM exports."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


def test_stale_generated_api_pages_are_pruned(tmp_path: Path) -> None:
    """Old generated API markdown files are pruned while hand-written pages stay."""
    from docs._ext.vt_reference import _prune_stale_generated, _write

    api_root = tmp_path / "api"
    written: set[Path] = set()
    kept_generated = _write(api_root, "frames/frame", "# Frame\n", written)
    stale_nested = _write(api_root, "removed/legacy", "# Legacy\n")
    handwritten = api_root / "custom.md"
    handwritten.write_text("# Hand-written overview\n", encoding="utf-8")

    removed = _prune_stale_generated(api_root, written)
    assert removed == [stale_nested]
    assert kept_generated.is_file()
    assert not stale_nested.exists()
    assert not (api_root / "removed").exists()
    assert handwritten.is_file()


def test_html_to_markdown_renders_signatures_tables_and_strips_chrome() -> None:
    """Converter preserves signatures, tables, graphs, and strips chrome."""
    from docs._ext.vt_llms import html_to_markdown

    sample = """
    <html><body><nav>Site nav</nav><article role="main">
      <h1>Terminal<a class="headerlink" href="#t">¶</a></h1>
      <dl class="py method">
        <dt class="sig sig-object py">
          <div class="gp-sphinx-api-layout gp-sphinx-api-layout--desktop">
            <div class="gp-sphinx-api-signature">
              <span class="sig-name">feed</span>(<span class="sig-param">data:
              <a href="#buf">Buffer</a></span>) → <span>None</span>
            </div>
            <a class="headerlink" href="#feed">¶</a>
            <div class="gp-sphinx-toolbar">
              method <span class="viewcode-link">[source]</span>
            </div>
          </div>
          <div class="gp-sphinx-api-layout gp-sphinx-api-layout--mobile">
            feed(data: Buffer) → None
          </div>
        </dt>
        <dd>
          <p>Feed <code>bytes</code> and <code>`tick`</code>.</p>
          <p>Call <code><a href="../session/#run">libvt.run</a>()</code> now.</p>
          <div class="highlight-python"><pre>term.feed(b"hi")</pre></div>
        </dd>
      </dl>
      <div class="admonition note">
        <p class="admonition-title">Note</p>
        <p>Preserves published frames.</p>
      </div>
      <table><thead><tr><th>Flag</th><th>Code</th></tr></thead>
      <tbody><tr>
        <td><code>-F</code></td><td><pre>a | b</pre></td>
      </tr></tbody></table>
      <ol>
        <li>First<p>Second paragraph.</p><ul><li>Sub</li></ul></li>
      </ol>
      <svg class="vt-graph__desktop"><title>Ownership</title>
        <g><title>Terminal publishes Frame</title></g>
        <a href="../f/"><title>Frame</title><text>Frame</text></a>
      </svg>
      <svg class="vt-graph__portrait"><title>Duplicate</title></svg>
      <script>window.evil = 1;</script>
      <button class="copybtn">Copy</button>
    </article></body></html>
    """
    md = html_to_markdown(sample)
    assert "Site nav" not in md
    assert "¶" not in md
    assert "[source]" not in md
    assert "window.evil" not in md
    assert "Copy" not in md
    assert "Duplicate" not in md
    assert md.count("feed(data: Buffer) → None") == 1
    assert "#### `feed(data: Buffer) → None`" in md
    assert "Feed `bytes` and `` `tick` ``." in md
    assert "`libvt.run()`" in md
    assert '```python\nterm.feed(b"hi")\n```' in md
    assert "> **Note**\n>\n> Preserves published frames." in md
    assert "| Flag | Code |\n| --- | --- |\n| `-F` | `a \\| b` |" in md
    assert "1. First\n\n   Second paragraph.\n\n   - Sub" in md
    assert "**Diagram: Ownership**\n\n- Terminal publishes Frame" in md


def test_html_to_markdown_handles_code_langs_unclosed_tags_and_dirhtml_links() -> None:
    """Converter keeps fence languages, unwinds unclosed tags, and adjusts links."""
    from docs._ext.vt_llms import _strip_matching_h1, html_to_markdown

    sample = """
    <article>
      <ol><li><a href="../">Docs</a></li></ol>
      <h1>Guide<a class="headerlink" href="#guide">¶</a></h1>
      <p>See <a href="../../api/session/#run">session</a> or
      <a href="#local">local</a> or
      <a href="https://example.com/">ext</a>.</p>
      <pre><code class="language-python">x = 1</code></pre>
      <pre class="highlight-console">$ echo ok</pre>
      <pre>plain output</pre>
      <blockquote>Quoted unclosed before article end
    </article>
    <article><p>Second article survives</p></article>
    """
    twin_md = html_to_markdown(sample, page_uri="guides/intro/", target_dir="guides")
    assert "[session](../api/session/#run)" in twin_md
    assert "[local](#local)" in twin_md
    assert "[ext](https://example.com/)" in twin_md
    assert "```python\nx = 1\n```" in twin_md
    assert "```console\n$ echo ok\n```" in twin_md
    assert "```\nplain output\n```" in twin_md
    assert "> Quoted unclosed before article end" in twin_md
    assert "Second article survives" in twin_md

    full_md = html_to_markdown(
        sample,
        page_uri="guides/intro/",
        base_url="https://libvt.git-pull.com/",
    )
    assert "[session](https://libvt.git-pull.com/api/session/#run)" in full_md
    assert "[local](https://libvt.git-pull.com/guides/intro/#local)" in full_md
    stripped = _strip_matching_h1(full_md, "Guide")
    assert "1. [Docs](https://libvt.git-pull.com/guides/)" in stripped
    assert "# Guide" not in stripped

    eof_unclosed = html_to_markdown("<article><p><b>bold at eof")
    assert "**bold at eof**" in eof_unclosed


def test_rewrite_llm_outputs_respects_config_and_excludes(tmp_path: Path) -> None:
    """Post-build hook skips non-HTML builders, obeys excludes, and creates parents."""
    from docs._ext.vt_llms import _rewrite_llm_outputs

    src_dir = tmp_path / "src"
    out_dir = tmp_path / "out"
    src_dir.mkdir()
    out_dir.mkdir()
    (out_dir / "index.html").write_text(
        "<article><h1>Home</h1><p>Read <a href='guide/'>guide</a>.</p></article>",
        encoding="utf-8",
    )
    (out_dir / "guide").mkdir()
    (out_dir / "guide" / "index.html").write_text(
        "<article><h1>Guide</h1><p>Back <a href='../'>home</a>.</p></article>",
        encoding="utf-8",
    )
    (out_dir / "secret.html").write_text("<article>Secret</article>", encoding="utf-8")
    (out_dir / "index.md").write_text("raw", encoding="utf-8")
    (out_dir / "guide.md").write_text("raw", encoding="utf-8")

    @dataclass
    class _TitleNode:
        value: str

        def astext(self) -> str:
            return self.value

    @dataclass
    class _Config:
        site_url: str
        llms_generate_md_twins: bool
        llms_generate_full: bool
        llms_full_filename: str
        llms_excludes: list[str]

    @dataclass
    class _Env:
        found_docs: set[str]
        titles: dict[str, _TitleNode]

        def doc2path(self, docname: str, base: bool = True) -> str:
            del base
            return str(src_dir / f"{docname}.md")

    @dataclass
    class _Builder:
        format: str

        def get_target_uri(self, docname: str, typ: str | None = None) -> str:
            del typ
            return "" if docname == "index" else f"{docname}/"

        def get_outfilename(self, docname: str) -> str:
            if docname == "index":
                return str(out_dir / "index.html")
            return str(out_dir / docname / "index.html")

    @dataclass
    class _App:
        outdir: Path
        env: _Env
        builder: _Builder
        config: _Config

    config = _Config(
        site_url="https://example.test",
        llms_generate_md_twins=True,
        llms_generate_full=True,
        llms_full_filename="nested/llms-full.txt",
        llms_excludes=["secret*"],
    )
    env = _Env(
        found_docs={"index", "guide", "secret"},
        titles={
            "index": _TitleNode("Home"),
            "guide": _TitleNode("Guide"),
            "secret": _TitleNode("Secret"),
        },
    )
    app = _App(
        outdir=out_dir,
        env=env,
        builder=_Builder(format="html"),
        config=config,
    )
    doctest_app = _App(
        outdir=out_dir,
        env=env,
        builder=_Builder(format="text"),
        config=config,
    )
    _rewrite_llm_outputs(doctest_app, None)
    assert (out_dir / "guide.md").read_text(encoding="utf-8") == "raw"

    _rewrite_llm_outputs(app, None)
    assert "[home](./)" in (out_dir / "guide.md").read_text(encoding="utf-8")
    full = (out_dir / "nested" / "llms-full.txt").read_text(encoding="utf-8")
    assert "Secret" not in full
    assert "https://example.test/guide/" in full


def test_docs_freshness_guards() -> None:
    """Catch regressions to checkout installs, unlinked UAX codes, and stale counts."""
    from tests import contract_streams

    root = Path(__file__).resolve().parents[1]
    install_bad_re = re.compile(r"""pip\s+install\s+(?:-e\s+)?["']?\.(?:$|[\s\[\]])""")
    for rel in (
        "README.md",
        "docs/index.md",
        "docs/quickstart.md",
        "docs/topics/integrations.md",
    ):
        text = (root / rel).read_text(encoding="utf-8")
        assert not install_bad_re.search(text), rel

    for rel in (
        "docs/project/compatibility.md",
        "docs/project/provenance.md",
        "docs/project/adr/0001-clean-room-provenance-and-license-firewall.md",
        "docs/project/adr/0005-utf8-c1-isolation-and-unicode-17-grapheme-width.md",
    ):
        text = (root / rel).read_text(encoding="utf-8")
        without_links = re.sub(r"\[[^\]]+\]\(https://[^)]+\)", "", text)
        assert not re.search(r"\bUAX #\d+\b", without_links), rel

    corpus = contract_streams.corpus()
    total_bytes = sum(
        len(step)
        for stream in corpus.values()
        for step in stream.steps
        if isinstance(step, (bytes, bytearray))
    )
    native_doc = (root / "docs/topics/native-engine.md").read_text(encoding="utf-8")
    assert f"{len(corpus)} streams, {total_bytes:,} bytes" in native_doc
