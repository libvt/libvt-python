# Compatibility

Use Python 3.12 or newer. The base package has no runtime dependencies.
The [test matrix](https://github.com/libvt/libvt-python/tree/master/.github/workflows)
covers CPython and PyPy.

{func}`~libvt.session.spawn` runs children through a POSIX PTY or Windows
ConPTY. {func}`~libvt.aio.open_pty` requires POSIX. The
{doc}`native process guide </topics/native-child>` describes stream ordering,
platform limits and closing a child on macOS when the host ignores `SIGCHLD`.

Use {func}`~libvt.aio.attach` with an existing reader and optional writer.
A {class}`~libvt.terminal.Terminal` can also consume a saved byte stream
without a process or transport.

## Unicode tables and upgrade contract

{mod}`libvt.unicode` ships SHA-256-pinned
[Unicode `17.0.0`](https://www.unicode.org/Public/17.0.0/ucd/) property and width
tables compiled into `src/libvt/_properties.py` by `scripts/generate_ucd.py`,
so Python 3.12 through 3.15 compute identical grapheme breaks and cell widths
without relying on interpreter `unicodedata` revisions. The optional native
engine receives these tables from `libvt.unicode` at runtime. See
{doc}`adr/0005-utf8-c1-isolation-and-unicode-17-grapheme-width`.

Unicode `17.0.0` stays pinned across the `0.0.1a*` series. Upgrading to Unicode
`18.0` or later preserves separate verification of two independent contracts:

- **[UAX #29](https://www.unicode.org/reports/tr29/tr29-47.html) grapheme segmentation** ({func}`~libvt.unicode.joins`,
  {func}`~libvt.unicode.graphemes`): checked against the upstream UCD
  `GraphemeBreakTest.txt` suite.
- **Terminal display width** ({func}`~libvt.unicode.width`, mode `?2027`):
  checked against `EastAsianWidth.txt` and `emoji-variation-sequences.txt`,
  keeping the shared `u16` property-word bit layout synchronized with the
  native engine and publishing a compatibility note covering any changed scalar
  or cluster widths.
