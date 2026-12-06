# /// vt-example
# id = "tmux-profile"
# title = "tmux inner-pane profile"
# category = "Contrib"
# modules = ["libvt.contrib.tmux.profile", "libvt.config"]
# primary_module = "libvt.contrib.tmux.profile"
# api_refs = [
#   "libvt.contrib.tmux.profile.tmux_profile",
#   "libvt.contrib.tmux.profile.TMUX_PROFILE",
#   "libvt.contrib.tmux.profile.TMUX_OBSERVER_POLICY",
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
from libvt.contrib.tmux.profile import TMUX_OBSERVER_POLICY, tmux_profile

# @step: tip="Feed tmux overline SGR & DCS passthrough", caption="Applies tmux_profile('3.5a', sixel=True) so tmux-specific attributes and observer policy apply.", call="tmux_profile('3.5a', sixel=True)", returns="Profile"
prof = tmux_profile("3.5a", sixel=True)
term = libvt.Terminal(rows=2, cols=28, profile=prof, policy=TMUX_OBSERVER_POLICY)
wire = b"\x1b[5:3;32mtmux pane\x1b[0m ok\r\nready"
term.feed(wire)
# @capture: target=term, trace=wire, result={"profile": prof.identity.name, "emit_replies": term.policy.emit_replies, "lines": list(term.lines)}
