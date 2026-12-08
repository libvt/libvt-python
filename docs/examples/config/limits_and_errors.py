# /// vt-example
# id = "limits-and-errors"
# title = "Policy, Limits & exceptions"
# category = "Config"
# modules = ["libvt.config", "libvt.errors"]
# primary_module = "libvt.errors"
# api_refs = [
#   "libvt.config.Policy",
#   "libvt.config.Limits",
#   "libvt.errors.UnsafePasteError",
#   "libvt.errors.ScreenMismatch",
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
from libvt.errors import ScreenMismatch, UnsafePasteError
from libvt.input import Paste
from libvt.testing import assert_box

# @step: tip="Reject unsafe paste payload", caption="An unsafe bracketed-paste terminator raises UnsafePasteError before the encoder can return bytes.", call="term.encode(Paste(...))", returns="bytes"
limits = Limits(max_osc_bytes=64, max_repeat=16)
config = libvt.Config(policy=Policy(emit_replies=False), limits=limits)
term = libvt.Terminal(rows=2, cols=28, config=config)
caught: list[dict[str, object]] = []
try:
    term.encode(Paste("bad\x1b[201~rm -rf /"))
except UnsafePasteError as exc:
    caught.append(
        {
            "kind": "UnsafePasteError",
            "badge": "BLOCKED",
            "detail": str(exc),
            "fields": {"limit_osc": limits.max_osc_bytes},
        }
    )
# @capture: view="events", title="Safety guards & typed exceptions", items=caught, result={"caught": [c["kind"] for c in caught]}

# @step: tip="Catch ScreenMismatch on mismatch", caption="assert_box raises ScreenMismatch with exact cell/cursor coordinates.", call="assert_box(...)", returns="None"
try:
    assert_box(term, "┌──┐\n│hi│\n└──┘")
except ScreenMismatch as exc:
    caught.append(
        {
            "kind": "ScreenMismatch",
            "badge": "ASSERT",
            "detail": str(exc).splitlines()[0],
            "fields": {"max_repeat": limits.max_repeat},
        }
    )
# @capture: view="events", title="Safety guards & typed exceptions", items=caught, result={"caught": [c["kind"] for c in caught]}
