# Drive a terminal application

{py:func}`~libvt.session.run` runs a child to completion. Use
{py:func}`~libvt.session.spawn` when your next input depends on what it draws.

```{doctest}
>>> import sys
>>> from libvt import run
>>> child = run([sys.executable, "-c", "print('READY')"], rows=3, cols=12, timeout=30)
>>> child.returncode, "READY" in child.frame.lines
(0, True)
```

## Choose a transport

::::{grid} 1 1 2 2
:gutter: 2 2 3 3

:::{grid-item-card} Drive a native child
:link: native-child
:link-type: doc

Wait for a prompt, deliver input and collect its reply.
:::

:::{grid-item-card} Attach asyncio streams
:link: attached-streams
:link-type: doc

Compare `libvt.aio` handles, observe incoming bytes and decide who closes the writer.
:::

:::{grid-item-card} Wait for a repaint
:link: session-waits
:link-type: doc

Catch short-lived output or inspect a timeout.
:::

:::{grid-item-card} Optional integrations
:link: integrations
:link-type: doc

Install extras for Syrupy and pytest, or use bundled native acceleration and tmux.
:::

::::

## tmux captures and composition

::::{grid} 1 1 3 3
:gutter: 2 2 3 3

:::{grid-item-card} Capture an addressed tmux pane
:link: tmux-pane
:link-type: doc

Distinguish sampled cells from missing cursor or mode evidence.
:::

:::{grid-item-card} Follow live pane output
:link: tmux-watch
:link-type: doc

Attach a watcher, then handle resize or respawn.
:::

:::{grid-item-card} Compose a tmux window
:link: tmux-window
:link-type: doc

Combine independent captures and paint their pane dividers.
:::

::::

```{toctree}
:hidden:

Native child processes <native-child>
Asyncio streams <attached-streams>
Waiting on repaints <session-waits>
tmux pane capture <tmux-pane>
Live tmux watcher <tmux-watch>
Composing tmux windows <tmux-window>
Optional integrations <integrations>
```

## Choose what the guest can query

An interactive `Terminal()` answers emulated-state and configured-theme queries
by default while denying privileged host operations unless opted in (`clipboard_read`
/ `clipboard_write` / `allow_title_report` / `allow_passthrough`). A passive
reader silences all replies with `Policy(emit_replies=False)`.

| Request | Default `Policy()` | `allow_color_queries=False` | `emit_replies=False` |
| --- | --- | --- | --- |
| Emulated state (`CSI 6 n`, `DA`, `?2026$p`) | Answers from state | Answers from state | `b""` |
| Theme color query (`OSC 10 ; ?`, `OSC 11 ; ?`) | Configured RGB reply | `b""` | `b""` |
| Subscribed theme notification (`?2031`, `set_theme`) | Emits `?997` on change | Emits `?997` on change | `b""` |
| Clipboard (`OSC 52`), title report (`CSI 21 t`), passthrough | `b""` (denied) | `b""` (denied) | `b""` |

```{doctest}
>>> from libvt import Config, Policy, Terminal
>>> term = Terminal()
>>> term.feed(b"\x1b[6n\x1b]52;c;?\x07\x1b[21t")
>>> term.take_replies()
b'\x1b[1;1R'
```

Use `Policy(allow_color_queries=False)` to suppress direct color queries.
A guest that subscribes to color-scheme changes can still receive those
notifications. For a passive reader, silence all emulator replies.

```{doctest}
>>> from libvt import Config, Policy, Terminal
>>> reader = Terminal(config=Config(policy=Policy(emit_replies=False)))
>>> reader.feed(b"\x1b[6n\x1b]10;?\x07")
>>> reader.take_replies()
b''
```

Use `Policy(strict=True)` to turn a diagnostic for an unrecognized
control into {py:exc}`~libvt.errors.ProtocolError`. A known request can be
denied without raising. Checksum reports receive no reply. A PTY event
queue that cannot retain a clipboard request declines it so the next
request can reach the host.
