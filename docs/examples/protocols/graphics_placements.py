# /// vt-example
# id = "graphics-placements"
# title = "SIXEL & Kitty APC G graphics"
# category = "Protocols"
# modules = ["libvt.graphics", "libvt.terminal"]
# primary_module = "libvt.graphics"
# api_refs = [
#   "libvt.frame.Frame.graphics",
#   "libvt.graphics.Placement",
#   "libvt.graphics.scan_sixel_geometry",
# ]
# summary = "Track Kitty APC G and SIXEL image placement bounds alongside terminal text."
# keywords = ["graphics", "sixel", "kitty", "apc", "image", "placement", "graphicstracker"]
# icon = "graphics"
# order = 21
# rows = 5
# cols = 24
# ///
# @step0: tip="No images uploaded yet", caption="The initial frame has no placements."
import base64

import libvt
from libvt.frame import CellPixels

# @step: tip="Draw banner text above plot area", caption="Places a title on row 0 and moves the cursor to row 1, col 2 for graphics placement.", call="term.feed(...)", returns="None"
term = libvt.Terminal(rows=5, cols=24, cell_pixels=CellPixels(8, 16))
term.feed(b"\x1b[1;36mlibvt plot\x1b[0m\r\n\x1b[2;3H")
# @capture: target=term.frame, result={"cursor": [term.frame.cursor.position.row, term.frame.cursor.position.col]}

# @step: tip="Transmit & display 2x4 Kitty image", caption="Parses Kitty APC G raw RGB payload (i=7,p=1) and places a 2-row x 4-col box.", call="term.frame.graphics", returns="tuple[Placement, ...]"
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
reply = term.take_replies()
placements = term.frame.graphics
# @capture: target=term.frame, graphics=placements, result={"placements": [{"id": p.placement_id, "row": p.rect.row, "col": p.rect.col, "rows": p.rect.rows, "cols": p.rect.cols} for p in placements], "reply": repr(reply)}

# @step: tip="Also place a SIXEL bitmap band", caption="SIXEL DCS geometry (16x16px = 1 row x 2 cols) coexists cleanly in the placement list.", call="term.frame.graphics", returns="tuple[Placement, ...]"
sixel = (
    b'\x1b[2;10H\x1bPq"1;1;16;16'
    b"#0;2;6;78;59#1;2;13;80;6#2;2;96;48;4"
    b"#0!6~#1!4~#2!6~-#2!6~#0!4~#1!6~\x1b\\"
)
term.feed(sixel)
snap = term.frame
# @capture: target=snap, graphics=snap.graphics, result={"count": len(snap.graphics), "protocols": [p.protocol for p in snap.graphics]}

# @step: tip="Overwrite one SIXEL cell", caption="Writing X punches a transparent cell into the SIXEL image. The retained earlier placement still covers that cell.", call="placement.occupies(1, 9)", returns="bool"
term.feed(b"\x1b[2;10HX")
placement = term.frame.graphics[-1]
previous = snap.graphics[-1]
assert previous.occupies(1, 9) and not placement.occupies(1, 9)
assert placement.occupies(1, 10)
# @capture: target=term.frame, graphics=term.frame.graphics, result={"covered_before": previous.occupies(1, 9), "covered_after": placement.occupies(1, 9)}
