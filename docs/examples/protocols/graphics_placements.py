# /// vt-example
# id = "graphics-placements"
# title = "SIXEL & Kitty APC G graphics"
# category = "Protocols"
# modules = ["libvt.graphics", "libvt.terminal"]
# primary_module = "libvt.graphics"
# api_refs = [
#   "libvt.graphics.GraphicsTracker",
#   "libvt.graphics.ImagePlacement",
#   "libvt.graphics.GraphicsProtocol",
# ]
# summary = "Track Kitty APC G and SIXEL image placement bounds alongside terminal text."
# keywords = ["graphics", "sixel", "kitty", "apc", "image", "placement", "graphicstracker"]
# icon = "graphics"
# order = 21
# rows = 5
# cols = 24
# ///
# @step0: tip="No images uploaded yet", caption="GraphicsTracker has no active placements."
import base64

import libvt

# @step: tip="Draw banner text above plot area", caption="Places a title on row 0 and moves the cursor to row 1, col 2 for graphics placement.", call="term.feed(...)", returns="None"
term = libvt.Terminal(rows=5, cols=24)
term.feed(b"\x1b[1;36mlibvt plot\x1b[0m\r\n\x1b[2;3H")
# @capture: target=term, result={"cursor": [term.cursor.row, term.cursor.col]}

# @step: tip="Transmit & display 2x4 Kitty image", caption="Parses Kitty APC G raw RGB payload (i=7,p=1) and places a 2-row x 4-col box.", call="term.placements", returns="tuple[ImagePlacement, ...]"
raw_px = base64.b64encode(b"\x60\xa5\xfa" * (32 * 32))
apc = b"\x1b_Ga=T,f=24,s=32,v=32,i=7,p=1;" + raw_px + b"\x1b\\"
term.feed(apc)
reply = term.drain_replies()
placements = term.placements
# @capture: target=term, graphics=placements, result={"placements": [{"id": p.placement_id, "row": p.abs_row, "col": p.col, "rows": p.rows, "cols": p.cols} for p in placements], "reply": repr(reply)}

# @step: tip="Also place a SIXEL bitmap band", caption="SIXEL DCS geometry (16x16px = 1 row x 2 cols) coexists cleanly in the placement list.", call="term.snapshot().placements", returns="tuple[ImagePlacement, ...]"
sixel = b'\x1b[2;10H\x1bPq"1;1;16;16#0~-\x1b\\'
term.feed(sixel)
snap = term.snapshot()
# @capture: target=snap, graphics=snap.placements, result={"count": len(snap.placements), "protocols": [p.protocol.name for p in snap.placements]}
