# /// vt-example
# id = "assert-screen-box"
# title = "Inline box assertions (CJK)"
# category = "Testing"
# modules = ["libvt.testing"]
# primary_module = "libvt.testing"
# api_refs = ["libvt.testing.assert_box"]
# summary = "Assert wide CJK column alignment and cursor position inline."
# keywords = ["readme", "testing", "assert_box", "unicode", "wide", "cjk", "double width"]
# icon = "box"
# order = 4
# rows = 2
# cols = 8
# ///
# @step0: tip="No Terminal created", caption="No Terminal buffer allocated yet."
import libvt
from libvt.testing import assert_box

# @step: tip="Allocate 2x8 viewport", caption="Creates a compact 2x8 terminal grid.", call="libvt.Terminal(rows=2, cols=8)", returns="Terminal"
term = libvt.Terminal(rows=2, cols=8)
# @capture: target=term.frame, result={"rows": term.frame.rows, "cols": term.frame.cols}

# @step: tip="Place double-width CJK glyphs", caption="'日' and '本' occupy 2 display columns each under Unicode 17 width.", call='term.feed_text("日本ok\\r\\ndone")', returns="None"
term.feed_text("日本ok\r\ndone")
# @capture: target=term.frame, trace="日本ok\r\ndone", result={"row_0_widths": [[term.frame[0, 0].text, term.frame[0, 0].width], [term.frame[0, 2].text, term.frame[0, 2].width], [term.frame[0, 4].text, term.frame[0, 4].width]]}

# @step: tip="Verify boxed text and cursor", caption="Asserts column-aligned wide-glyph output and cursor (1, 4).", call="assert_box(term, box)", returns="None"
assert_box(
    term,
    """
    ┌────────┐
    │日本ok  │
    │done    │
    └────────┘
    """,
    cursor=(1, 4),
)
# @capture: target=term.frame, result={"passed": True, "cursor": [term.frame.cursor.position.row, term.frame.cursor.position.col]}
