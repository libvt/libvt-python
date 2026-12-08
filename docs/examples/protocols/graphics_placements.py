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
bars = (9, 18, 27, 21)
palette = ((56, 189, 248), (96, 165, 250), (34, 197, 94), (245, 158, 11))
px = bytearray(b"\x0f\x17\x2a" * (32 * 32))
for y in range(32):
    for x in range(32):
        if 1 <= x % 8 <= 6 and (30 - y) < bars[x // 8]:
            px[(y * 32 + x) * 3 : (y * 32 + x) * 3 + 3] = palette[x // 8]
raw_px = base64.b64encode(px)
apc = b"\x1b_Ga=T,f=24,s=32,v=32,i=7,p=1;" + raw_px + b"\x1b\\"
term.feed(apc)
reply = term.drain_replies()
placements = term.placements
# @capture: target=term, graphics=placements, result={"placements": [{"id": p.placement_id, "row": p.abs_row, "col": p.col, "rows": p.rows, "cols": p.cols} for p in placements], "reply": repr(reply)}

# @step: tip="Also place a SIXEL bitmap band", caption="SIXEL DCS geometry (16x16px = 1 row x 2 cols) coexists cleanly in the placement list.", call="term.snapshot().placements", returns="tuple[ImagePlacement, ...]"
sixel = (
    b'\x1b[2;10H\x1bPq"1;1;16;16'
    b"#0;2;6;78;59#1;2;13;80;6#2;2;96;48;4"
    b"#0!6~#1!4~#2!6~-#2!6~#0!4~#1!6~\x1b\\"
)
term.feed(sixel)
snap = term.snapshot()
# @capture: target=snap, graphics=snap.placements, result={"count": len(snap.placements), "protocols": [p.protocol.name for p in snap.placements]}
