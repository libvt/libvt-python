Runnable companions
===================

Install this wheel in the Python environment that runs the examples. All
four commands run from the project root. The Node port has its own incremental
parser, UTF-8 decoder and cell storage. Its subset includes ASCII, CJK
Unified Ideographs, combining diacritics U+0300 through U+036F, CR, LF,
soft wrap, CUP, EL, bold SGR and CPR. Other Unicode
classes and controls lie outside this example's capability claim. Its native
interface is the exported JavaScript class ``Terminal(rows, cols)``, with
``feed(Uint8Array)`` and ``result(widthCount)``. The smoke checks run the shared
fixture, a separate cursor movement, overwriting half a bold wide glyph,
a wide glyph at the margin, a combining accent, and all three EL modes.
Erasing either end of a wide wrap restores its neighboring cells. A cursor
skip stays unwritten when an erase exposes it. A typed space survives.
Both languages reject incorrect cursor and style expectations.

.. code-block:: console

   $ python companions/port.py

The source archive includes ``companions/capabilities.json``. Its ``module``
and each claim's ``fixtures`` resolve from the source distribution root.
The ``published-frame/portable-v1`` profile records its encoding, width
rules, coordinate system and observation boundary. The smoke consumer runs
each fixture in both languages using the supplied chunks, one whole input,
and one byte per feed. ``lines`` includes every physical row and preserves
typed trailing spaces. ``widths`` and ``bold_columns`` describe the first row.
The portable result has no per-cell written bitmap or soft-wrap flag.
Run a single case against JavaScript with this command.

.. code-block:: console

   $ node companions/port.mjs companions/fixtures/erase-unwritten-gap.json

The optional C scanner locates the end of a printable byte run. The smoke
compiles a private shared library with a C compiler, selects it only on one
terminal, compares frames and replies, and prints whole-redraw median timings.
The base wheel and its Python scanner require no compiler.

.. code-block:: console

   $ python companions/native.py

The desktop example maps a Tk window, renders styled cells and a cursor,
routes key events, and confirms the size accepted by the child. The smoke
captures the mapped X11 drawable in PNG format. It checks the green ink of
the narrow A, compares the wide 界 with the same font's missing glyph, and
checks the actual white cursor outline. The JSON output includes the selected
font family and ink counts.

The demo requires a font containing U+754C. On X11 it checks Fontconfig
for a suitable face. WSLg can use fonts already installed in the host's
Windows Fonts directory. To select an existing local file, pass
``--font-file /path/to/font.ttc``. If the font is unavailable, the command
prints the requirement and exits before starting the child. Run without
``--smoke`` for an interactive window.

.. code-block:: console

   $ python companions/gui.py --smoke window.png

The multiplexer launches two POSIX children. Each reports the position its
own terminal sent in reply to CPR. The smoke selects each pane, sends a key,
and verifies its distinct acknowledgment in the composite. It then widens
the left child to 31 columns. The child writes a blue wide glyph spanning
its 28-column slot edge. The composite retains a blue blank beside the
divider and hides the child's cursor in column 31. Shrinking a child clears
the uncovered part of its slot. Use
``--interactive`` to select panes and send additional keys.

.. code-block:: console

   $ python companions/mux.py
