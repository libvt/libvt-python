# /// vt-example
# id = "testing-diffs"
# title = "Visual diffs & scrubbers"
# category = "Testing"
# modules = ["libvt.testing"]
# primary_module = "libvt.testing"
# api_refs = ["libvt.testing.vt_screen", "libvt.testing.serialize_vt_snapshot", "libvt.testing.format_vt_diff_lines"]
# summary = "Boxed transition diffs with style deltas and regex/Path scrubbers."
# keywords = ["readme", "pytest", "syrupy", "vt_screen", "serialize_vt_snapshot", "diff", "scrubbers"]
# icon = "diff"
# order = 5
# rows = 2
# cols = 30
# ///
# @step0: tip="No Terminal created", caption="No Terminal created yet."
import libvt
from libvt.testing import format_vt_diff_lines, serialize_vt_snapshot, vt_screen

# @step: tip="Capture baseline before redraw", caption="Captures the pre-update Frame for transition diffing.", call="term.frame", returns="Frame"
term = libvt.Terminal(rows=2, cols=30)
raw_before = "[ ] build  /tmp/run-42\r\nwaiting"
term.feed_text(raw_before)
before = term.frame
# @capture: target=before, trace=raw_before, result={"before_lines": list(before.lines)}

# @step: tip="Home cursor and draw completion", caption="Homing cursor marks '[x]' and updates row 1 to bold green 'done'.", call="term.feed_text(...)", returns="None"
raw_after = "\x1b[H[x] build\r\n\x1b[1;32mdone\x1b[0m   "
term.feed_text(raw_after)
# @capture: target=term.frame, trace=raw_after, result={"after_lines": list(term.frame.lines)}

# @step: tip="Render scrubbed diff + styles", caption="Produces deterministic diff boxes with ephemeral run IDs scrubbed.", call="serialize_vt_snapshot(view)", returns="str"
scrub = [(r"/tmp/run-\d+", "<TMP>")]
view = vt_screen(term, diff=before, scrubbers=scrub)
diff = serialize_vt_snapshot(view)
diff_lines = format_vt_diff_lines(
    serialize_vt_snapshot(vt_screen(term, scrubbers=scrub)),
    serialize_vt_snapshot(vt_screen(before, scrubbers=scrub)),
)
assert "<TMP>" in diff
# @capture: view="diff", before=before, after=term.frame, before_label="Before redraw", after_label="After redraw", diff_lines=diff_lines, result={"diff_lines": diff.splitlines()[:6]}
