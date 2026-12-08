(changes)=
(changelog)=
(history)=

# Changelog

The {download}`complete CHANGES file <../CHANGES>` contains this edition's
change history and all earlier libvt release notes. Start with the changes
that affect your caller.

## Reading and rendering screens

- {py:meth}`~libvt.frame.Frame.viewport_row` locates an absolute row. A sliced {py:class}`~libvt.frame.Row` retains its physical columns and full source row. See {doc}`physical cells and search </topics/coordinates>`.
- {py:meth}`~libvt.frame.Frame.row_changes_since` advances a data replica from two saved publications. A renderer uses {py:meth}`~libvt.terminal.Terminal.changes_since` for its own repaint.
- {py:meth}`~libvt.graphics.Placement.occupies` exposes the surviving cells of a clipped or erased SIXEL footprint. The {doc}`graphics recipe </examples/protocols-events/graphics-placements>` displays the decoded images.

## Parsing and input

- {py:meth}`~libvt.parser.Parser.feed_wire_to` delivers primitive control fields. {py:attr}`~libvt.parser.Parser.phase` identifies a partial control. See {doc}`streaming parsing </topics/parsing>`.
- {py:class}`~libvt.events.Erased` carries the affected rectangle, cause and active buffer. {py:class}`~libvt.events.Notification` carries typed protocol and urgency.
- {py:meth}`~libvt.terminal.Terminal.encode` uses live keyboard and mouse modes. The {doc}`input recipe </examples/protocols-events/input-protocols>` shows the resulting bytes.

## Sessions and tmux

- {py:meth}`~libvt.session.Session.wait_for` observes consecutive publications. An early input closure preserves accepted byte counts in {py:class}`~libvt.session.InputDelivery`.
- {py:meth}`~libvt.contrib.tmux.ControlClient.watch_pane` follows its attached session and recaptures the pane after a geometry or PID change. See {doc}`following pane output </topics/tmux-watch>`.

## Testing and replay

- {py:func}`~libvt.testing.assert_box` checks soft-wrap markers. A changed wide glyph is reported over its full physical range.
- Failed assertions can save the observed input prefix, including partial bytes. The {doc}`failure replay guide </topics/failure-replay>` opens a journal or a historical failure JSON file.
- The {doc}`example gallery </examples/index>` includes the runnable source and observed results for each variant.
