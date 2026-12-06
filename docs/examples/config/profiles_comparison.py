# /// vt-example
# id = "profiles-comparison"
# title = "Host profiles & config"
# category = "Config"
# modules = ["libvt.profiles", "libvt.config"]
# primary_module = "libvt.profiles"
# api_refs = [
#   "libvt.profiles.XTERM_PROFILE",
#   "libvt.profiles.KITTY_PROFILE",
#   "libvt.profiles.LINUX_CONSOLE_PROFILE",
#   "libvt.config.Profile",
# ]
# summary = "Compare XTERM, KITTY, and LINUX_CONSOLE compatibility profiles and DA1/XTVERSION replies."
# keywords = ["profile", "profiles", "xterm", "kitty", "linux", "config", "xtversion", "da1"]
# icon = "plug"
# order = 18
# rows = 3
# cols = 30
#
# [[variants]]
# id = "xterm"
# label = "XTERM_PROFILE"
# default = true
# params = { preset = "XTERM_PROFILE" }
#
# [[variants]]
# id = "kitty"
# label = "KITTY_PROFILE"
# params = { preset = "KITTY_PROFILE" }
#
# [[variants]]
# id = "linux"
# label = "LINUX_CONSOLE_PROFILE"
# params = { preset = "LINUX_CONSOLE_PROFILE" }
# ///
# @step0: tip="No Profile selected yet", caption="No Terminal initialized with a host Profile yet."
import libvt
from libvt import profiles

preset = "XTERM_PROFILE"  # @param:preset

# @step: tip="Query XTVERSION & DA1 on host profile", caption="Emulates host-specific capability queries using the chosen Profile preset.", call="term.drain_replies()", returns="bytes"
profile = getattr(profiles, preset)
term = libvt.Terminal(rows=3, cols=30, profile=profile)
query = b"\x1b[>0q\x1b[c"
term.feed(query)
replies = term.drain_replies()
# @capture: view="events", title="Profile capability responses", trace=query, items=[{"kind": "Profile", "badge": profile.identity.name, "detail": f"DA1={profile.identity.da1!r}", "fields": {"xtversion": profile.identity.xtversion, "kitty_keyboard": profile.input.kitty_keyboard_enabled}}, {"kind": "ReplyBytes", "badge": f"{len(replies)}B", "detail": repr(replies), "fields": {"color_scheme": profile.queries.color_scheme.name}}], result={"profile": profile.identity.name, "replies": repr(replies), "kitty_kb": profile.input.kitty_keyboard_enabled}
