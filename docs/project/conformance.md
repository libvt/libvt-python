(project-conformance)=

# Control-function conformance

A {class}`~libvt.config.Profile` selects the guest-visible terminal.
{class}`~libvt.config.Policy` controls the host's replies and side effects.
For example, a cursor report can describe the emulated position while
clipboard access stays disabled. See {doc}`/topics/hosting`.

## Locate the behavior

| Wire input | Contract | Executable examples |
| --- | --- | --- |
| `C0`, `ESC`, `CSI`, `DCS`, `OSC`, `APC` | {doc}`Stream decoding and dispatch </topics/parsing>` | `tests/test_parser.py` |
| `ICH`, `DCH`, `ED`, `EL`, `DECCOLM`, `CBT` | {doc}`Guest-specific wrap and erase behavior </topics/guest-profiles>` | `tests/test_terminal.py` |
| `SGR` and `OSC 8` | {doc}`Styled cells and display columns </topics/coordinates>` | `tests/test_frame.py` |
| `?2026` | {doc}`Synchronized publications </topics/publications>` | `tests/test_publication.py` |
| `?2004` and keyboard protocols | {doc}`Paste and mode-aware input </topics/input>` | `tests/test_input_modes.py` |
| `OSC 52` | {doc}`Clipboard decisions </topics/callbacks>` | `tests/test_protocol.py` |
| `OSC 5522` | {doc}`MIME clipboard requests </topics/callbacks>` | `tests/test_clipboard_mime.py` |
| `OSC 7501` | {doc}`Program status and semantic prompts </topics/shell>` | `tests/test_status.py` |
| SIXEL and `APC G` | {doc}`Image placement and limits </topics/graphics>` | `tests/test_graphics.py` |

## Compare implementations

The {doc}`companion programs </topics/companions>` share a capability
registry and byte-level examples. The conformance suite replays the
wire vectors and checks intermediate state at different read boundaries.
Use `uv run pytest tests/test_conformance_vectors.py` from a checkout.

`tests/test_differential_ghostty.py` checks split input against recorded
sessions. Set `LIBGHOSTTY_VT_PATH` to a compiled `libghostty-vt` library
to run the optional comparison with `uv run pytest -m ghostty`. See
{doc}`compatibility` for Unicode `17.0.0` guarantees and future Unicode upgrade
rules, and see the
{doc}`provenance rules <adr/0001-clean-room-provenance-and-license-firewall>`
before adding a fixture.
