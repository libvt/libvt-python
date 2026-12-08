"""Waiting for text on a frame that an observer receives."""

from __future__ import annotations

import pytest

from libvt import Terminal
from libvt.errors import WaitTimeout

SOFT = b"prompt: terminal prompts disabled"
HARD = b"alpha\r\nbeta"


@pytest.mark.parametrize(
    ("cols", "output", "wrapped", "needle", "found"),
    [
        pytest.param(24, SOFT, True, "prompts disabled", True, id="soft"),
        pytest.param(24, SOFT, True, "prompts\n disabled", False, id="soft-newline"),
        pytest.param(20, HARD, False, "alpha\nbeta", True, id="hard"),
        pytest.param(20, HARD, False, "alphabeta", False, id="hard-joined"),
    ],
)
def test_string_wait_follows_soft_wraps(
    cols: int, output: bytes, wrapped: bool, needle: str, found: bool
) -> None:
    """A soft wrap joins its rows for a string wait, and a hard break does not."""
    term = Terminal(rows=3, cols=cols)
    with term.observe() as seen:
        term.feed(output)
        assert term.frame[0].wrapped is wrapped
        if found:
            assert seen.wait_for(needle, timeout=0) is term.frame
        else:
            with pytest.raises(WaitTimeout):
                seen.wait_for(needle, timeout=0)
