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

## Supported sequence matrix

Behavior for each family depends on the active {class}`~libvt.config.Profile`,
{class}`~libvt.config.Policy`, and {class}`~libvt.config.Limits`.

| Family | Sequences handled |
| --- | --- |
| `C0` & `C1` | `BEL`, `BS`, `HT`, `LF`, `VT`, `FF`, `CR`, `SO`/`SI`, `CAN`/`SUB` (abort string/control), `ESC`, plus Latin-1 8-bit `IND` (`0x84`), `NEL` (`0x85`), `RI` (`0x8D`) |
| `ESC` | `IND` (`D`), `NEL` (`E`), `HTS` (`H`), `RI` (`M`), `SS2`/`SS3` (`N`/`O`), `LS2`/`LS3` (`n`/`o`), `DECSC`/`DECRC` (`7`/`8`), `RIS` (`c`), `DECALN` (`#8`), `DECKPAM`/`DECKPNM` (`=`/`>`), `ST` (`\`), G0–G3 charsets (`()*+` `0`/`A`/`B`/`U`), UTF-8 switch (`%@`/`%G` when enabled), `tmux` window rename (`k...ST` when `allow_esc_k_title=True`) |
| `CSI` cursor & margins | `CUU`/`CUD`/`CUF`/`CUB` (`A`–`D`), `CNL`/`CPL` (`E`/`F`), `CHA`/`VPA`/`HPR`/`VPR` (`G`/`` ` ``/`d`/`a`/`e`), `CUP`/`HVP` (`H`/`f`), `CHT`/`CBT` (`I`/`Z`), `TBC` (`g`), `SCOSC`/`SCORC` (`s`/`u` when margins off), `DECSTBM`/`DECSLRM` (`r`/`s`), `XTWINOPS` (`t` ops `8`, `14`, `16`, `18`, `21`, `22`, `23`) |
| `CSI` edit, erase & styles | `ICH`/`DCH` (`@`/`P`), `IL`/`DL` (`L`/`M`), `SU`/`SD` (`S`/`T`), `ECH` (`X`), `REP` (`b`), `ED`/`EL` (`J`/`K`), `DECSED`/`DECSEL` (`?J`/`?K`), `DECSCA` (`"q`), `DECSTR` (`!p`), `DECSCUSR` (` q`), `SGR` (`m` including colon `4:x`, `38:2`, `48:2`, `58:2`), `SM`/`RM` (`h`/`l`), `DECSET`/`DECRST` (`?h`/`?l`), `XTSAVE`/`XTRESTORE` (`?s`/`?r`) |
| `CSI` queries & input | `DSR` (`n`/`?n`), `DA1`/`DA2` (`c`/`>c`), `DECRQM` (`$p`/`?$p`), `XTVERSION` (`>q`), `modifyOtherKeys` (`>m`/`?m`), Kitty keyboard stack and queries (`>u`/`<u`/`=u`/`?u`) |
| `DCS` | `SIXEL` geometry (`q`), `DECRQSS` (`$q`), `XTGETTCAP` (`+q`), `tmux;` passthrough envelope (`t` when `allow_passthrough=True`) |
| `OSC` | `0`/`1`/`2` titles, `7` & `9;9` & `1337;CurrentDir` directories, `8` hyperlinks, `9;4` progress, `10`/`11`/`12`/`4`/`104`/`110`/`111`/`112` colors, `52` & `5522` clipboard, `133`/`633` semantic prompts, `7501` Rex program status, `9`/`99`/`777` notifications |
| `APC` | `APC G` Kitty graphics placement and erase tracking (`libvt.graphics`) |
| Modes ({mod}`libvt.modes`) | {class}`~libvt.modes.AnsiMode`: `4` (`INSERT`), `20` (`NEWLINE`). {class}`~libvt.modes.DecMode`: `?1`, `?3`, `?5`, `?6`, `?7`, `?8`, `?9`, `?25`, `?40`, `?45`, `?47`, `?66`, `?67`, `?69`, `?80`, `?95`, `?1000`, `?1002`, `?1003`, `?1004`, `?1005`, `?1006`, `?1007`, `?1015`, `?1016`, `?1047`, `?1048`, `?1049`, `?2004`, `?2026`, `?2027`, `?2031`, `?2048` |

## Compare implementations

The {doc}`companion programs </topics/companions>` share a capability
registry and byte-level examples. The conformance suite replays the
wire vectors and checks intermediate state at different read boundaries.
Use `uv run pytest tests/test_conformance_vectors.py` from a checkout.

`tests/test_differential_ghostty.py` checks split input against recorded
sessions. Set `LIBGHOSTTY_VT_PATH` to a compiled `libghostty-vt` library
to run the optional comparison with `uv run pytest -m ghostty`. See
{doc}`compatibility` for Unicode `17.0.0` guarantees and future Unicode upgrade
rules, and see {doc}`provenance` alongside
{doc}`ADR 0001 <adr/0001-clean-room-provenance-and-license-firewall>`
before adding a fixture.
