# /// vt-example
# id = "render-strip-explain"
# title = "Render, strip & explain"
# category = "Codec"
# modules = ["libvt.codec", "libvt"]
# primary_module = "libvt.codec"
# api_refs = ["libvt.render", "libvt.strip", "libvt.codec.explain"]
# summary = "Compare emulated render(), regex-free strip(), and explain() tokens."
# keywords = ["readme", "render", "strip", "explain", "codec", "disassembler", "cli"]
# icon = "explain"
# order = 6
# rows = 1
# cols = 20
# ///
# @step0: tip="No bytes processed yet", caption="Raw byte stream awaiting render(), strip(), or explain()."
import libvt
from libvt.codec import explain

# @step: tip="Inspect raw VT byte stream", caption="Shows printable text plus CR, CSI 2K (EL), and SGR color tokens.", call="explain(raw)", returns="tuple[ExplainedSpan, ...]"
raw = b"Loading 10%\r\x1b[2K\x1b[32mDone\x1b[0m"
spans = explain(raw)
assert spans and isinstance(spans, tuple)
preview_term = libvt.Terminal(rows=1, cols=20)
preview_term.feed(b"Loading 10%")
# @capture: view="bytes", title="Input bytes -> explain() tokens", trace=raw, chunks=[{"label": "raw stream", "bytes": raw}], result={"raw": repr(raw)}

# @step: tip="Emulate overwrites cleanly", caption="render() replays CR and CSI 2K so only 'Done' remains.", call="libvt.render(raw, rows=1, cols=20)", returns="str"
rendered = libvt.render(raw, rows=1, cols=20)
assert rendered == "Done"
emulated = libvt.Terminal(rows=1, cols=20)
emulated.feed(raw)
# @capture: target=emulated.frame, trace=raw, result={"rendered": rendered}

# @step: tip="Strip escapes vs disassemble VT", caption="strip() concatenates printable text. Compare it with the control mnemonics from explain().", call="libvt.strip(raw)", returns="str"
stripped = libvt.strip(raw)
tokens = [s.mnemonic for s in explain(raw)]
assert stripped == "Loading 10%Done"
# @capture: target=emulated.frame, trace=raw, result={"stripped": stripped, "tokens": tokens}
