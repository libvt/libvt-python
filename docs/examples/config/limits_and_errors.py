# /// vt-example
# id = "limits-and-errors"
# title = "Policy, Limits & exceptions"
# category = "Config"
# modules = ["libvt.config", "libvt.exc"]
# primary_module = "libvt.exc"
# api_refs = [
#   "libvt.config.Policy",
#   "libvt.config.Limits",
#   "libvt.exc.UnsafePasteError",
#   "libvt.exc.ScreenAssertionError",
# ]
# summary = "Enforce resource Limits, Policy guards, and inspect typed libvt exceptions."
# keywords = ["limits", "policy", "exc", "exceptions", "unsafepasteerror", "screenassertionerror"]
# icon = "shield"
# order = 19
# rows = 2
# cols = 28
# ///
# @step0: tip="No Policy or Limits configured yet", caption="Default Limits and Policy not applied yet."
import libvt
from libvt.config import Limits, Policy
from libvt.exc import ScreenAssertionError, UnsafePasteError
from libvt.input import PasteEvent
from libvt.testing import assert_screen_box

# @step: tip="Reject unsafe paste payload", caption="PasteEvent and encode reject control characters that try to break out of bracketed paste.", call="term.encode(PasteEvent(...))", returns="UnsafePasteError"
term = libvt.Terminal(
    rows=2,
    cols=28,
    policy=Policy(strict=False, emit_replies=False),
    limits=Limits(max_osc_bytes=64, max_rep_count=16),
)
caught: list[dict[str, object]] = []
try:
    term.encode(PasteEvent("bad\x1b[201~rm -rf /"))
except UnsafePasteError as exc:
    caught.append(
        {
            "kind": "UnsafePasteError",
            "badge": "BLOCKED",
            "detail": str(exc),
            "fields": {"limit_osc": term.limits.max_osc_bytes},
        }
    )
# @capture: view="events", title="Safety guards & typed exceptions", items=caught, result={"caught": [c["kind"] for c in caught]}

# @step: tip="Catch ScreenAssertionError on mismatch", caption="assert_screen_box raises ScreenAssertionError with exact cell/cursor coordinates.", call="assert_screen_box(...)", returns="ScreenAssertionError"
try:
    assert_screen_box(term, "┌──┐\n│hi│\n└──┘")
except ScreenAssertionError as exc:
    caught.append(
        {
            "kind": "ScreenAssertionError",
            "badge": "ASSERT",
            "detail": str(exc).splitlines()[0],
            "fields": {"max_rep_count": term.limits.max_rep_count},
        }
    )
# @capture: view="events", title="Safety guards & typed exceptions", items=caught, result={"caught": [c["kind"] for c in caught]}
