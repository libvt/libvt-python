# /// vt-example
# id = "status-osc-7501"
# title = "Rex OSC 7501 status store"
# category = "Protocols"
# modules = ["libvt.status", "libvt.events"]
# primary_module = "libvt.status"
# api_refs = [
#   "libvt.status.ProgramStatusStore",
#   "libvt.status.StatusState",
#   "libvt.status.BlockKind",
#   "libvt.events.ProgramStatusChanged",
# ]
# summary = "Track hierarchical worker states and urgency via OSC 7501 and OSC 9;4."
# keywords = ["status", "osc", "7501", "rex", "9;4", "progress", "blocked", "events"]
# icon = "events"
# order = 20
# rows = 3
# cols = 30
# ///
# @step0: tip="No program statuses recorded", caption="ProgramStatusStore starts empty."
import base64

import libvt
from libvt.status import StatusState

# @step: tip="Report hierarchical working & blocked tasks", caption="Parses Rex OSC 7501 task tree ('build' + 'build/sign') and resolves highest urgency.", call="term.program_statuses", returns="Mapping[str, ProgramStatus]"
term = libvt.Terminal(rows=3, cols=30, record_events=True)
b64_title = base64.b64encode(b"Compiling crate").decode("ascii")
wire = (
    f"\x1b]7501;state=working:id=build:app=cargo:progress=50:title={b64_title}\x1b\\"
    "\x1b]7501;state=blocked:id=build/sign:kind=auth\x1b\\"
).encode("ascii")
term.feed(wire)
events = term.drain_events()
urgent = term.program_status
assert urgent is not None and urgent.state == StatusState.BLOCKED
items = [
    {
        "kind": rec.id,
        "badge": rec.state.name,
        "detail": f"app={rec.effective_app or '-'} title={rec.title or '-'}",
        "fields": {
            "progress": rec.progress,
            "block_kind": rec.kind.name if rec.kind else None,
        },
    }
    for rec in term.program_statuses.values()
]
# @capture: view="events", title="OSC 7501 hierarchical status store", trace=wire, items=items, result={"most_urgent": urgent.id, "events": [type(e).__name__ for e in events]}
