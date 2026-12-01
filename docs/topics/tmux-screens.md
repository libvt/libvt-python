# Which screen am I testing?

Choose the screen whose behavior your test checks. A tmux pane capture shows
the application's grid. An attached tmux client renders the window, including
copy mode, borders and the status line. Use an attached client when checking
what a person can see or click.

## Compare a pane with its copy-mode viewport

The example opens an archive on the left and a mouse-aware picker on the right.
The archive prints 32 ledger entries and `ARCHIVE LIVE`. After tmux enters
copy mode and moves to the start of history, the two observations differ.

| Observation | Text in the archive pane |
| --- | --- |
| Application grid from {func}`~libvt.contrib.tmux.capture.build_tmux_capture_command` | `ARCHIVE LIVE` |
| Rendering from a tmux client attached through {func}`~libvt.aio.open_pty` | `Ledger entry 00` |

The example runs the capture bundle against the same server and crops the
attached snapshot by **cell** coordinates. The one-row offset accounts for the
status line above the window. The example selects at the start of the ledger
and checks for the configured selection background in the attached frame.

```{literalinclude} ../../examples/tmux_screens.py
:language: python
:start-at: Compare the application grid
:end-before: Read the mode grid
:dedent: 16
```

When `tmux list-commands capture-pane` advertises `-M`, use it to read the
copy-mode grid. Read `#{scroll_position}` while the pane is in copy mode and
use an inclusive range from `-scroll` through `pane_height - 1 - scroll`.
Without that range, the command can return rows closer to the live grid.
An attached client also observes presentation details such as selection and
the copy-mode position indicator.

```{literalinclude} ../../examples/tmux_screens.py
:language: python
:start-at: Read the mode grid
:end-before: Leave copy mode
:dedent: 16
```

On builds that omit `-M`, use the attached snapshot for the visible rows.
Control mode can supply application output and layout changes to a test through
{mod}`libvt.contrib.tmux.control`. Use the attached PTY to observe tmux's
rendering of that layout.

## Translate a click after resize

Cancel copy mode, resize the attached PTY, and wait for tmux to report the new
client and window dimensions. Query `#{pane_top}` and `#{pane_left}` again.
For this single-client, unpanned window with status at the top, add the
one-row status line and the pane origin to the target's local row and column.
Here `PIN` holds the target's `(row, column)` inside the picker.

```{literalinclude} ../../examples/tmux_screens.py
:language: python
:start-at: outer_row = 1 + top + PIN[0]
:end-at: outer_col = left + PIN[1]
:dedent: 20
```

Use zero-based rows and columns for {class}`~libvt.input.MouseEvent`. The
encoder converts them to the one-based coordinates on the mouse protocol
wire. Check the target against the attached snapshot. Borders and status
cells belong to tmux. A change to the window, status position, or a viewport
offset can change the mapping.

The picker starts unfocused. With mouse enabled and the example server's
default bindings, the click focuses it. The example sends both button edges
and waits for the picker to report the pane-local coordinates before checking
the active pane and sending the key.

```{literalinclude} ../../examples/tmux_screens.py
:language: python
:start-at: MouseEvent accepts zero-based
:end-before: The child has received
:dedent: 16
```

## Run the example

From the repository root with libvt installed, run the
{download}`example <../../examples/tmux_screens.py>` on POSIX with tmux 3.1 or
newer that advertises `capture-pane -N`. The example starts a private server and shuts it
down on exit.

```console
$ python examples/tmux_screens.py
```

Use `--tmux` to select another binary. Run with `--stale-origin` to see the
picker receive column 11 in place of column 3 after the split's origin moves.
