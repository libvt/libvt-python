"""Waiting for text on a frame that an observer receives."""

from __future__ import annotations

import pickle
import re
import typing as t

import pytest

from libvt import Terminal
from libvt.errors import WaitTimeout
from libvt.observation import matches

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


def test_regex_condition_matches_and_pickles_error() -> None:
    """Compiled str regexes match logical text and survive WaitTimeout pickling."""
    term = Terminal(rows=3, cols=20)
    with term.observe() as seen:
        term.feed(b"prompt: terminal prompts disabled")
        hit = seen.wait_for(re.compile(r"terminal\s+prompts\s+disabled"), timeout=0)
        assert hit is term.frame
        assert matches(hit, re.compile(r"prompts disabled"))
        bad_pattern = t.cast("t.Any", re.compile(b"prompts"))
        with pytest.raises(TypeError, match="str pattern"):
            matches(hit, bad_pattern)
        with pytest.raises(TypeError, match="str pattern"):
            seen.wait_for(bad_pattern, timeout=0)
        with pytest.raises(WaitTimeout, match="waiting for pattern 'absent'") as missed:
            seen.wait_for(re.compile("absent"), timeout=0)
    restored = pickle.loads(pickle.dumps(missed.value))
    assert isinstance(restored.condition, re.Pattern)
    assert restored.condition.pattern == "absent"


def test_failed_initial_miss_preserves_subsequent_read_frame() -> None:
    """Missing on an unread initial frame still returns the newest read on retry."""
    term = Terminal(rows=1, cols=8)
    term.feed(b"base")
    with term.observe() as seen:
        with pytest.raises(ValueError, match="empty search"):
            seen.wait_for_next("", timeout=0)
        assert seen.wait_for("base", timeout=0) is term.frame
        term.feed(b"\r\x1b[Kmid")
        with pytest.raises(WaitTimeout):
            seen.wait_for("never", timeout=0)
        assert seen.wait_for("mid", timeout=0).text == "mid"


def test_coalescing_observer_evicts_by_byte_budget() -> None:
    """Coalescing observers drop oldest frames on byte-budget overflow without a gap."""
    term = Terminal(rows=4, cols=80)
    with term._observe(capacity=64, max_bytes=1, coalesce=True) as seen:
        term.feed(b"one\r\n")
        term.feed(b"two")
        matched = seen.wait_for_next(re.compile(r""), timeout=0)
        assert matched is term.frame and "two" in matched.text
    with term._observe(capacity=64, max_bytes=1, coalesce=True) as seen2:
        term.feed(b"alpha\r\n")
        term.feed(b"omega")
        assert "omega" in seen2.wait_for("omega", timeout=0).text
