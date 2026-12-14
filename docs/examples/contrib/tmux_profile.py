# /// vt-example
# id = "tmux-profile"
# title = "tmux inner-pane profile"
# category = "Contrib"
# modules = ["libvt.contrib.tmux", "libvt.config"]
# primary_module = "libvt.contrib.tmux"
# api_refs = [
#   "libvt.contrib.tmux.profile",
#   "libvt.contrib.tmux.PROFILE",
#   "libvt.config.Policy",
# ]
# summary = "Configure tmux version quirks including overline SGR and DCS passthrough."
# keywords = ["tmux", "profile", "tmux_profile", "overline", "5:3m", "passthrough"]
# icon = "tmux"
# order = 27
# rows = 2
# cols = 28
# ///
# @step0: tip="No tmux Profile applied", caption="Default Profile without tmux quirks."
import libvt
from libvt.contrib import tmux

# @step: tip="Feed tmux overline SGR & DCS passthrough", caption="Applies tmux.profile('3.5a', sixel=True) so tmux-specific attributes and observer policy apply.", call="tmux.profile('3.5a', sixel=True)", returns="Profile"
prof = tmux.profile("3.5a", sixel=True)
config = libvt.Config(profile=prof, policy=libvt.Policy(emit_replies=False))
term = libvt.Terminal(rows=2, cols=28, config=config)
wire = b"\x1b[5:3;32mtmux pane\x1b[0m ok\r\nready"
term.feed(wire)
# @capture: target=term.frame, trace=wire, result={"profile": prof.identity.name, "emit_replies": config.policy.emit_replies, "lines": list(term.frame.lines)}
