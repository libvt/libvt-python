# /// vt-example
# id = "pytest-fixtures"
# title = "Pytest plugin vt_* fixtures"
# category = "Testing"
# modules = ["libvt.pytest_plugin", "libvt.testing"]
# primary_module = "libvt.pytest_plugin"
# api_refs = [
#   "libvt.pytest_plugin.TerminalFactory",
#   "libvt.pytest_plugin.vt_factory",
#   "libvt.pytest_plugin.vt_terminal",
#   "libvt.pytest_plugin.vt_recorder",
# ]
# summary = "Use TerminalFactory and vt_* fixtures to isolate and verify terminal tests."
# keywords = ["pytest", "fixture", "vt_factory", "vt_terminal", "vt_recorder", "testing"]
# icon = "box"
# order = 23
# requires = ["pytest"]
# rows = 2
# cols = 20
# ///
# @step0: tip="No test terminal constructed yet", caption="Awaiting vt_factory call inside test function."
import libvt
from libvt.pytest_plugin import TerminalFactory
from libvt.recorder import FlightRecorder
from libvt.testing import assert_screen_box

# @step: tip="Create scoped terminal via factory", caption="Tests request vt_factory(rows, cols) for clean pre-configured terminals.", call="test_inline_status(vt_factory)", returns="Terminal"
recorder = FlightRecorder(max_bytes=256)


def test_inline_status(vt_factory: TerminalFactory) -> libvt.Terminal:
    term = vt_factory(rows=2, cols=20, recorder=recorder)
    term.feed(b"\x1b[1;32mOK\x1b[0m  0 warnings\r\nready")
    assert_screen_box(
        term,
        """
        ┌────────────────────┐
        │OK  0 warnings      │
        │ready               │
        └────────────────────┘
        """,
        cursor=(1, 5),
    )
    return term


demo_term = test_inline_status(libvt.Terminal)
# @capture: target=demo_term, result={"passed": True, "recorded_bytes": recorder.total_bytes}
