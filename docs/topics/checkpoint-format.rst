Checkpoint file format
======================

Use :py:meth:`~libvt.recording.Checkpoint.save` to write an emulator state and
:py:meth:`~libvt.recording.Checkpoint.load` to read one. See
:doc:`checkpoints` for examples. This page describes the bytes for anyone
inspecting a file or writing a reader in another language.

A format 2 checkpoint contains a header line and one JSON document.
The same state produces the same bytes across input splits, Python processes
and implementations. The document describes the terminal in named fields,
independent of how the writer stores its rows.

The file
--------

.. code-block:: text

   libvt checkpoint 2 state/2 unicode-17.0 <length>
   <length bytes of JSON>

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - Header field
     - Meaning
   * - ``libvt checkpoint``
     - Marks a checkpoint. A recording starts ``libvt recording``.
   * - ``2``
     - The format number. A reader accepts the numbers it knows.
   * - ``state/2``
     - The schema name for that number.
   * - ``unicode-17.0``
     - The Unicode table the saved cell widths came from.
   * - ``<length>``
     - The payload size in bytes. A shorter or longer file is rejected.

A reader that encounters a newer format number raises
:py:exc:`~libvt.errors.CheckpointError`. The header must match the payload.
Format 1 starts with ``[`` and format 2 starts with ``{``. Saving a loaded
format 1 checkpoint preserves its original bytes. Taking a new checkpoint
from the resumed terminal writes format 2.

A recording that starts from a format 2 state has a different header,
``libvt recording 2 journal/2 unicode-17.0 <length>``. This identifies the
version of its initial state before the reader decodes the journal.
The journal also holds the input and host decisions needed for replay.

.. doctest::

   >>> import json, pathlib, tempfile
   >>> from libvt import Terminal
   >>> term = Terminal(rows=2, cols=6)
   >>> term.feed(b"\x1b]2;demo\x07\x1b[31mred\x1b[m ok")
   >>> with tempfile.TemporaryDirectory() as folder:
   ...     path = pathlib.Path(folder) / "state.vtc"
   ...     term.checkpoint().save(path)
   ...     header, _, payload = path.read_bytes().partition(b"\n")
   >>> header.rsplit(b" ", 1)[0]
   b'libvt checkpoint 2 state/2 unicode-17.0'
   >>> document = json.loads(payload)
   >>> sorted(document)
   ['buffers', 'config', 'format', 'links', 'parser', 'published', 'rows', 'terminal', 'unicode']
   >>> document["terminal"]["title"]
   'demo'
   >>> row = document["rows"][document["buffers"]["primary"]["lines"][0]]
   >>> row["text"], row["style"], row["styles"]
   ('red ok', [1, 3, 0, 3], [{'fg': {'ansi': 1}}])

.. _checkpoint-format-canonical-json:

Canonical JSON
--------------

Two writers that hold the same state write the same bytes. The rules are:

- The payload is UTF-8 and ASCII only, written with ``\u`` escapes for other
  characters. Objects have their keys in ascending code point order. There is no
  whitespace: ``,`` and ``:`` separate items and keys.
- Numbers are integers, never floating point, and are written without exponent
  or sign padding. ``NaN`` and infinities do not occur. A key appears once.
- Text that can hold any byte (replies, payloads, notices, a directory's raw
  bytes) is base64 with the standard alphabet and padding.
- Maps with integer keys use ``[key, value]`` pairs in ascending key order,
  except when order affects the next operation. Preserve insertion order
  for saved modes, numbered images, transfers, transfer attributes, statuses
  and notices.
- A set is a list in ascending order.
- A field that has no value is ``null``. A writer omits a key only where a table
  below says it may.

A reader rejects a document that breaks these rules in a way it can detect: a
repeated key, a number out of range, an unknown field, a missing field, a value
of the wrong type. It reports ``CheckpointError``, never another exception.

.. _checkpoint-format-what-the-document-does-not-hold:

What the document does not hold
-------------------------------

A checkpoint carries the state that controls what the terminal does next.
Two displays with the same text can have different row identities, cursor
positions or pending replies. These differences survive a restore. Local
revision numbers and process handles stay out of the file.

- Revision and hold tokens carry a source and a serial number local to the live
  terminal. A restored terminal numbers its publications from one, and an open
  hold keeps only its epoch.
- Row caches, compression forms, the byte charge cache and the native engine's
  handles are rebuilt on use.
- Event handlers, recorders, pending host requests and the effect queue belong to
  the host. Saving fails while a host request is pending.
- Rows with identical records share an entry in the row table. Each record
  includes the row identity and the origins of its cells. A reader uses these
  to report replacements even when the text stays the same.

Two more relationships affect how the terminal continues.

- The emulator charges a hyperlink's bytes once for each run of neighbouring
  cells that hold the same link object, and that charge decides when scrollback
  evicts a row. The link table therefore has one entry for each link object, and
  two links with the same address stay two entries.
- The terminal skips a publication when nothing changed, and that includes the
  inactive buffer. ``terminal.inactive_current`` is ``true`` when the inactive
  buffer is still as it was at the last publication, so the rows listed in
  ``terminal.inactive`` are its current history and viewport rows. It is
  ``false`` when the buffer has changed since, and the next publication happens
  even if nothing else changed.

.. _checkpoint-format-top-level:

Top level
---------

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - Field
     - Value
   * - ``format``
     - The integer ``2``.
   * - ``unicode``
     - The Unicode table version, ``"17.0"``.
   * - ``config``
     - The terminal's configuration. See :ref:`Configuration <checkpoint-format-configuration>`.
   * - ``parser``
     - The decoder state between two bytes. See :ref:`Parser <checkpoint-format-parser>`.
   * - ``buffers``
     - ``primary`` and ``alternate``, each a :ref:`buffer <checkpoint-format-buffers>`.
   * - ``terminal``
     - Everything else the terminal remembers. See :ref:`Terminal <checkpoint-format-terminal>`.
   * - ``published``
     - The last published frame. See :ref:`Published frame <checkpoint-format-published-frame>`.
   * - ``links``
     - The :ref:`link table <checkpoint-format-links>`.
   * - ``rows``
     - The :ref:`row table <checkpoint-format-rows>`.

.. _checkpoint-format-rows:

Rows
----

Every row of every buffer, history and published frame is an entry in ``rows``.
A holder names a row by its index in that list. Entries are distinct: a row with
the same record as an earlier one is that earlier entry. A writer numbers the
entries in the order it first meets them. It visits ``buffers.alternate``, then
``buffers.primary``, then ``terminal``, then ``published``, and each record's fields in
ascending key order, so a buffer's ``history`` comes before its ``lines``. A reader
accepts any numbering whose references are in range.

A row stores columns as parallel arrays, one slot per display column. A cell
object is never written.

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - Field
     - Value
   * - ``cols``
     - The width in columns, from 1 through 2,147,483,647.
   * - ``identity``
     - The row identity the owning buffer gave it.
   * - ``wrapped``
     - ``true`` when the row continues on the next row.
   * - ``glyph``
     - Optional. The text of a wide glyph that a one-column reflow hid. A row with ``glyph`` is one blank written column wide.
   * - ``text``
     - Optional. One entry per column from column 0. A blank column is a space and a continuation or spacer column is the empty string. The value is one string when every column holds exactly one scalar, otherwise a list of strings, one per column. Absent when every column is a space.
   * - ``kind``
     - Optional. Run-length list of column kinds. Absent when every column has the default kind.
   * - ``style``
     - Optional. Run-length list of indices into ``styles``.
   * - ``styles``
     - The row's own style table. Index 0 is the default style and is not listed, so ``style`` value *n* names ``styles[n - 1]``. Present with ``style``.
   * - ``link``
     - Optional. Run-length list of indices into the top-level ``links`` table. 0 is no link, *n* is ``links[n - 1]``.
   * - ``origin``
     - Optional. Run-length list of each column's origin tag as the difference from the previous column's tag, with 0 before column 0. Absent when every tag is 0.

Columns after the last one that differs from a blank default column are not
written, so the arrays cover the same prefix of the row and ``cols`` gives the full
width. A blank row has none of the optional fields. A reader pads a short array
with defaults and rejects arrays of different lengths.

A run-length list is flat: ``[value, count, value, count, ...]``. Each count is at
least 1 and the counts add up to the number of columns the arrays cover. In the
example above, ``[1, 3, 0, 3]`` is style 1 for three columns, then the default
style for three.

A column's kind packs four facts into one integer: ``role | width << 2 | written << 4 | protected << 5``. The role is 0 for a normal cell, 1 for the first
column of a wide glyph, 2 for its continuation and 3 for a spacer. The width is
the number of columns the glyph covers (0, 1 or 2). ``written`` and ``protected``
are 0 or 1. The default kind is 4: a normal one-column, unwritten, unprotected
cell.

The ``style`` table holds objects with only the fields that differ from the default
style.

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - Style field
     - Value
   * - ``fg``, ``bg``, ``underline_color``
     - A color, omitted when unset.
   * - ``underline``
     - The integer underline style, omitted when 0.
   * - ``bold``, ``dim``, ``italic``, ``blink``, ``reverse``, ``conceal``, ``strike``, ``overline``
     - ``true``, omitted when false.

A color is an object with one key: ``ansi`` (0 through 15), ``index`` (0 through 255)
or ``rgb`` (a list of three channels).

.. _checkpoint-format-links:

Links
-----

``links`` is a list of objects with ``uri`` (a string) and ``id`` (a string or ``null``).
A cell, a saved cursor and the terminal's open link name an entry by its position
plus one. A writer numbers entries in the order it first meets them while writing
rows and fields in the order above, and writes an entry only when something holds
it.

.. _checkpoint-format-buffers:

Buffers
-------

``buffers.primary`` and ``buffers.alternate`` have the same fields. The alternate
buffer keeps no history.

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - Field
     - Value
   * - ``size``
     - ``[rows, cols]``. The product is at most ``max_cells``.
   * - ``lines``
     - The viewport: one row index per row, exactly ``rows`` entries, each ``cols`` wide.
   * - ``history``
     - Archived rows, oldest first, as row indices. At most the configured scrollback.
   * - ``history_clear``
     - ``[count, scrolled]``. Each clear of a nonempty history increments ``count`` and records the current ``scrolled_total``.
   * - ``scrolled_total``
     - Rows scrolled out of the viewport so far.
   * - ``y``, ``x``
     - The cursor, inside the viewport.
   * - ``pending``
     - ``true`` when the next character wraps first.
   * - ``top``, ``bottom``, ``left``, ``right``
     - The scroll region and margins, inclusive. ``top`` is at most ``bottom`` and ``left`` at most ``right``.
   * - ``tabs``
     - Tab stops as columns. A stop can lie past the right edge after the terminal narrowed.
   * - ``saved``
     - The cursor saved by DECSC, as a :ref:`saved cursor <checkpoint-format-records>`.
   * - ``saved_charset``
     - The character sets saved with it.
   * - ``saved_modes``
     - Two booleans saved with the cursor: origin mode (6) and autowrap (7).
   * - ``keys``
     - The base keyboard flags followed by up to ``max_keyboard_depth`` pushes.
   * - ``modify_other_keys``
     - The modifyOtherKeys level.
   * - ``last``, ``leading``
     - The text of the last graphic cluster and its open prefix, used to join the next scalar. Each is at most ``max_grapheme_codepoints`` scalars.
   * - ``anchor``
     - ``[row, col]`` of the cell an open grapheme join extends, or ``null``.
   * - ``sequence``, ``glyph_sequence``
     - Row and glyph counters. Increment a counter before assigning the next identity. Negate the glyph counter for origins in the alternate buffer.
   * - ``placements``
     - Graphics placements. See :ref:`Records <checkpoint-format-records>`.
   * - ``zones``
     - Prompt zones. See :ref:`Records <checkpoint-format-records>`.

.. _checkpoint-format-terminal:

Terminal
--------

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - Field
     - Value
   * - ``alt``
     - ``true`` while the alternate buffer is active.
   * - ``modes``
     - The enabled mode numbers, ascending.
   * - ``saved_modes``
     - ``[mode, value]`` pairs in save order. XTRESTORE applies that order when no modes are named.
   * - ``title``, ``icon_title``, ``window_name``
     - Strings.
   * - ``saved_titles``
     - ``[kind, [values]]`` pairs, the saved title stack.
   * - ``charset``, ``charsets``, ``single_shift``, ``using_utf8``
     - The active character set number, the four designated sets, a pending single shift (or ``null``) and whether UTF-8 decoding is on.
   * - ``saved_docs_charset``
     - The character sets in force before a switch to UTF-8, or ``null``.
   * - ``dec_save``
     - ``cursor``, ``charset`` and ``modes``: the save slot a profile with ``separate_alt_save_cursor`` uses for DECSC outside an alternate-screen switch.
   * - ``pen``, ``link``, ``protected``
     - The style, the open link (0 or a ``links`` position) and the protection flag the next character takes.
   * - ``cursor_shape``, ``blinking``
     - The cursor appearance.
   * - ``tracking``, ``mouse_encoding``
     - The mouse protocol and encoding numbers.
   * - ``has_alt_save``
     - ``true`` after a switch to the alternate screen saved the cursor.
   * - ``legacy_mode_resets``
     - ``true`` when a mode restore resets modes that no save recorded.
   * - ``guest_colors``, ``guest_palette``
     - ``[index, [r, g, b]]`` pairs a program set.
   * - ``theme``, ``host_theme``
     - A :ref:`theme <checkpoint-format-configuration>`, or ``null`` when equal to the configuration's.
   * - ``cwd``
     - The reported working directory, or ``null``.
   * - ``shell``, ``runs``, ``last_mark``, ``pending_command``
     - Shell history, open commands, the last mark and the command text awaiting its start mark. See :ref:`checkpoint-format-commands`.
   * - ``statuses``
     - ``[key, status]`` pairs from the program status store, in insertion order.
   * - ``notices``
     - ``[id, {title, body, urgency}]`` pairs of unread notifications, in order.
   * - ``images``, ``numbered_images``, ``next_image``, ``transfers``
     - Image dimensions as ``[id, [width, height]]``, ``[id, number]`` pairs, the next image ID and unfinished uploads as ``[id, {attrs, body}]``. Store ``attrs`` as ordered pairs and ``body`` in base64. An unnamed continuation uses the last transfer.
   * - ``sixel_canvas``, ``sixel_colors``, ``pixels``
     - The Sixel canvas size, the register count and the cell pixel size, each ``null`` when unset.
   * - ``inactive``
     - The inactive buffer's history and viewport rows as of the last publication, as row indices.
   * - ``inactive_current``
     - ``true`` when the inactive buffer has not changed since the last publication, so ``inactive`` lists its current history and viewport rows. A writer that does not track this writes ``false``.
   * - ``hold``
     - ``null``, or ``{"epoch": n}`` while a synchronized update is open.
   * - ``epoch``
     - The terminal epoch.
   * - ``replies``
     - Reply bytes not yet taken, base64.
   * - ``dirty``, ``failed``, ``finished``, ``native_status``
     - Booleans.

.. _checkpoint-format-commands:

An open shell command
~~~~~~~~~~~~~~~~~~~~~

``last_mark`` is ``null`` or the list ``[family, kind, primary, line, col,
glyph_sequence, secondary]``. The family identifies the OSC protocol.
The final flag marks a secondary prompt. Each entry in ``runs`` contains
the reported command ``text`` or ``null``, the buffer flag ``primary``,
the row identity ``line`` and the starting column ``col``. ``begin`` and
``other_begin`` hold the glyph counters for that buffer and the other buffer
when output started.

On a two-row terminal, eleven lines scroll nine rows into history. Erase
that history and start output with OSC 133. At this point the cursor is on
the second row, and the history-clear pair is ``[1, 9]``. The complete file is in
``tests/data/checkpoint-v2-open-command.vtc``.

.. doctest::

   >>> import json, pathlib, tempfile
   >>> from libvt import Terminal
   >>> term = Terminal(rows=2, cols=8)
   >>> term.feed("\r\n".join("1234567890x").encode())
   >>> term.feed(b"\x1b[3J\x1b]133;C\x07")
   >>> with tempfile.TemporaryDirectory() as folder:
   ...     path = pathlib.Path(folder) / "command.vtc"
   ...     term.checkpoint().save(path)
   ...     state = json.loads(path.read_bytes().partition(b"\n")[2])
   >>> state["buffers"]["primary"]["history_clear"]
   [1, 9]
   >>> state["terminal"]["last_mark"]
   [133, 'C', True, 11, 1, 11, False]
   >>> state["terminal"]["runs"][0]
   {'begin': 11, 'col': 1, 'line': 11, 'other_begin': 0, 'primary': True, 'text': None}

.. _checkpoint-format-parser:

Parser
------

The parser fields are the decoder state between two bytes, so a sequence split
across reads resumes where it stopped.

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - Field
     - Value
   * - ``state``
     - One of ``ground``, ``esc``, ``csi``, ``csi_ignore``, ``dcs_header``, ``dcs``, ``dcs_ignore``, ``osc``, ``apc``, ``ignored``, ``rename``.
   * - ``header``, ``payload``
     - The header and the payload collected so far for a pending string control. ``payload`` is base64. Together they fit ``max_continuation_bytes``.
   * - ``dcs``
     - The control that opened a device control string, or ``null``. A control holds ``prefix``, ``intermediates``, ``final``, ``groups`` and ``discarded_colons``.
   * - ``decoder``
     - ``pending`` (base64) and ``flag``: a partly received multibyte character.
   * - ``encoding``, ``initial_encoding``
     - Encoding names.
   * - ``offset``, ``start``
     - Bytes consumed so far, and the offset at which the pending sequence began.
   * - ``overflow``, ``ended``, ``string_escape``
     - Flags for a string that overran, a stream that ended and an ESC seen inside a string.
   * - ``abort_dispatch_osc``, ``allow_encoding_switch``, ``tmux_passthrough``, ``tmux_window_rename``, ``tmux_prefix``, ``extra_slots``, ``extra_colons``
     - Option flags and counters the decoder keeps.

.. _checkpoint-format-published-frame:

Published frame
---------------

``published`` is the frame an observer sees. It differs from the live state only
during a synchronized update, when it keeps the last frame shown.

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - Field
     - Value
   * - ``buffer``
     - ``"primary"`` or ``"alternate"``.
   * - ``cols``
     - The width of every ``grid`` row.
   * - ``grid``, ``history``
     - Row indices. ``grid`` times ``cols`` is at most ``max_cells``.
   * - ``cursor``
     - ``null``, or ``position``, ``shape``, ``visible``, ``blinking`` and ``pending_wrap``.
   * - ``title``, ``icon_title``, ``window_name``, ``cwd``
     - As in the terminal.
   * - ``modes``, ``reverse``, ``theme``
     - The enabled modes, the reverse-video flag and the theme at that frame.
   * - ``input_state``
     - ``null``, or the input encoder state: ``keyboard_flags``, ``modify_other_keys``, ``application_cursor``, ``application_keypad``, ``mouse_tracking``, ``mouse_encoding``, ``focus_reporting``, ``bracketed_paste``, ``auto_repeat``, ``backarrow_is_bs`` and ``alternate_scroll``.
   * - ``shell``, ``prompt_zones``, ``statuses``, ``graphics``
     - Shell marks, prompt zones, statuses and placements at that frame.
   * - ``fidelity``
     - ``exact_cells``, ``exact_wraps``, ``single_generation`` and the sorted ``unavailable`` list.
   * - ``cell_pixels``
     - ``[width, height]`` or ``null``.
   * - ``epoch``, ``scrolled``, ``last_clear``, ``archives``
     - The epoch, the scroll count, the ``history_clear`` pair and a flag that says whether the buffer retains scrollback.

.. _checkpoint-format-configuration:

Configuration
-------------

``config`` holds ``scrollback``, ``newline_mode``, ``encoding``, ``theme``, and the
``profile``, ``policy`` and ``limits`` records. Their field names and meanings are
those of :py:class:`~libvt.config.Config`, :py:class:`~libvt.config.Profile`,
:py:class:`~libvt.config.Policy` and :py:class:`~libvt.config.Limits`. Byte
strings are base64 and sets are sorted lists. A ``theme`` is ``background``,
``cursor`` and ``foreground`` as ``[r, g, b]``, a ``palette`` of 256 colors as one
1,536-character hex string, and a ``scheme`` string.

.. _checkpoint-format-records:

Records
-------

.. list-table::
   :header-rows: 1
   :widths: 28 72

   * - Record
     - Fields
   * - Saved cursor
     - ``y``, ``x``, ``pending``, ``pen`` (a style), ``link`` (0 or a ``links`` position), ``protected``.
   * - Saved character sets
     - ``sets`` (four names), ``active`` and ``single_shift``.
   * - Placement
     - ``protocol``, ``image_id``, ``placement_id``, ``rect``, ``offset``, ``cell_offset_x``, ``cell_offset_y``, ``source_x``, ``source_y``, ``source_width``, ``source_height``, ``pixel_size``, ``parent``, ``virtual``, ``visible_mask`` and ``z_index``.
   * - Prompt zone
     - ``abs_row``, ``col``, ``kind`` and ``exit_code``.
   * - Directory
     - ``authority``, ``family``, ``spelling`` and ``raw`` (base64).
   * - Status
     - ``app``, ``effective_app``, ``id``, ``kind``, ``message``, ``progress``, ``state`` and ``title``.
   * - Shell
     - ``commands``, ``current`` and ``last_finished``; a command is ``text``, ``exit_code`` and ``output`` (``text`` and ``complete``).

A SIXEL placement with some cells erased has a ``visible_mask``. Its value
is a base64 string of little-endian bytes, omitting high zero bytes. Bit
``row * cols + col`` counts from zero at the top left of the placement.
A set bit means that cell remains visible. A null mask leaves all cells
visible. Partial masks cover at most 16,384 cells.

.. _checkpoint-format-reading-a-checkpoint-safely:

Reading a checkpoint safely
---------------------------

Resume only files you trust. The saved configuration includes host permissions.
Resource limits still apply when the reader decodes a trusted file.

- The payload, excluding the header, fits the recipient's ``max_checkpoint_bytes``.
- Each viewport has at most ``max_cells`` cells. A history row can be
  wider than the current viewport after a resize without reflow.
- Count 16 bytes a row and 17 bytes a cell for both working viewports and
  both viewports at the last publication. During a held resize the published
  viewports can still have the old size. Add twice the smaller scrollback
  byte limit and one mebibyte for the row table's decoding budget.
- History holds at most the configured scrollback rows and its retained bytes fit
  the scrollback byte limit.
- The statuses, notices, transfers, images, placements and shell marks fit the
  matching ``max_status_records``, ``max_pending_notifications``,
  ``max_transfer_bytes``, ``max_images``, ``max_placements`` and ``max_shell_marks``.
  Queued replies fit ``max_reply_bytes``. A pending sequence fits
  ``max_continuation_bytes``.
- Cursor, margins and style, link and row indices lie in range. A tab stop
  can lie beyond the current width after the terminal narrows.

The reader raises :py:exc:`~libvt.errors.CheckpointError` if decoding or
restoring the state fails.

.. _checkpoint-format-change-rules:

Change rules
------------

A new field in format 2 is added only with a new format number. A reader rejects
an unknown field, so an older libvt never resumes from state it would drop. The
number of a format never changes meaning.
