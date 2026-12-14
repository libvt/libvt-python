# /// vt-example
# id = "recorder-replay"
# title = "FlightRecorder & byte capture"
# category = "Testing"
# modules = ["libvt.recorder", "libvt.recording", "libvt.terminal"]
# primary_module = "libvt.recorder"
# api_refs = [
#   "libvt.recorder.FlightRecorder",
#   "libvt.recorder.CompositeRecorder",
#   "libvt.recorder.TerminalRecorder",
#   "libvt.recording.Recording.replay",
# ]
# summary = "Attach a bounded FlightRecorder ring buffer to capture trailing VT input."
# keywords = ["recorder", "flightrecorder", "compositerecorder", "diagnostics", "replay", "tail"]
# icon = "explain"
# order = 22
# rows = 2
# cols = 24
# ///
# @step0: tip="Recorder empty", caption="No bytes recorded in FlightRecorder yet."
from libvt.recorder import CompositeRecorder, FlightRecorder
from libvt.terminal import Terminal

# @step: tip="Attach FlightRecorder ring buffer", caption="CompositeRecorder fans feed spans out to a 64-byte FlightRecorder.", call="Terminal(..., recorder=...)", returns="Terminal"
ring = FlightRecorder(max_bytes=64)
mux = CompositeRecorder(ring)
term = Terminal(rows=2, cols=24, recorder=mux)
first = b"init ok\r\n"
second = b"\x1b[1;32mREADY\x1b[0m"
with term.record() as recording:
    term.feed(first)
    term.feed(second)
tail = ring.tail()
# @capture: view="bytes", title="FlightRecorder bounded tail()", trace=first + second, chunks=[{"label": "tail(max_bytes=64)", "bytes": tail}], result={"total_bytes": ring.total_bytes, "tail": repr(tail)}


# @step: tip="Replay through one-byte deliveries", caption="Replay the exact journal and verify the captured rendition.", call="recording.replay(chunk_size=1)", returns="Terminal"
replayed = recording.replay(chunk_size=1).frame
assert replayed.grid == term.frame.grid
# @capture: target=replayed, result={"text": replayed.lines[1], "bold": replayed[1, 0].style.bold}
