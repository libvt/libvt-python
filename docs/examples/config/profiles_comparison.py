# /// vt-example
# id = "profiles-comparison"
# title = "Host profiles & config"
# category = "Config"
# modules = ["libvt.profiles", "libvt.config"]
# primary_module = "libvt.profiles"
# api_refs = [
#   "libvt.profiles.XTERM",
#   "libvt.profiles.KITTY",
#   "libvt.profiles.LINUX_CONSOLE",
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
# label = "XTERM"
# default = true
# params = { preset = "XTERM" }
#
# [[variants]]
# id = "kitty"
# label = "KITTY"
# params = { preset = "KITTY" }
#
# [[variants]]
# id = "linux"
# label = "LINUX_CONSOLE"
# params = { preset = "LINUX_CONSOLE" }
# ///
# @step0: tip="No Profile selected yet", caption="No Terminal initialized with a host Profile yet."
import libvt
from libvt import profiles

preset = "XTERM"  # @param:preset

# @step: tip="Query XTVERSION & DA1 on host profile", caption="Emulates host-specific capability queries using the chosen Profile preset.", call="term.take_replies()", returns="bytes"
profile = getattr(profiles, preset)
term = libvt.Terminal(rows=3, cols=30, config=libvt.Config(profile=profile))
query = b"\x1b[>0q\x1b[c"
term.feed(query)
replies = term.take_replies()
# @capture: view="events", title="Profile capability responses", trace=query, items=[{"kind": "Profile", "badge": profile.identity.name, "detail": f"DA1={profile.identity.da1!r}", "fields": {"xtversion": profile.identity.version_reply, "kitty_keyboard": profile.input.kitty_keyboard}}, {"kind": "ReplyBytes", "badge": f"{len(replies)}B", "detail": repr(replies), "fields": {"color_queries": profile.queries.color_queries}}], result={"profile": profile.identity.name, "replies": repr(replies), "kitty_kb": profile.input.kitty_keyboard}
