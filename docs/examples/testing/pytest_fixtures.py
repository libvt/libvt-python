# /// vt-example
# id = "pytest-fixtures"
# title = "Pytest plugin vt_* fixtures"
# category = "Testing"
# modules = ["libvt.contrib.pytest", "libvt.testing"]
# primary_module = "libvt.contrib.pytest"
# api_refs = [
#   "libvt.contrib.pytest.TerminalFactory",
#   "libvt.contrib.pytest.vt_factory",
#   "libvt.contrib.pytest.vt_terminal",
#   "libvt.contrib.pytest.vt_recorder",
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
from libvt.contrib.pytest import TerminalFactory
from libvt.testing import assert_box


# @step: tip="Check a status screen", caption="Use vt_factory to draw two rows and check their text and cursor.", call="checked_status(vt_factory)", returns="Terminal"
def checked_status(vt_factory: TerminalFactory) -> libvt.Terminal:
    term = vt_factory(rows=2, cols=20)
    term.feed(b"\x1b[1;32mOK\x1b[0m  0 warnings\r\nready")
    assert_box(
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


def test_inline_status(vt_factory: TerminalFactory) -> None:
    checked_status(vt_factory)


demo_term = checked_status(libvt.Terminal)
# @capture: target=demo_term.frame, result={"passed": True, "lines": list(demo_term.frame.lines)}
