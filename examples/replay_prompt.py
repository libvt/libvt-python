"""A deliberately failing screen assertion for the pytest replay guide."""

from __future__ import annotations

from libvt.contrib.pytest import TerminalFactory
from libvt.testing import assert_screen


def test_prompt(vt_factory: TerminalFactory) -> None:
    """Draw while the terminal is narrow and leave a written space after X."""
    term = vt_factory(rows=2, cols=8)
    term.resize(rows=2, cols=4, reflow=False)
    term.feed(b"\x1b[1;7")
    term.feed(b"HX")
    term.resize(rows=2, cols=8, reflow=False)
    term.feed(b"\x1b[1;5H ")
    assert_screen(term, ["   X"])
