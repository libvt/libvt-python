.. example-for:: terminal/boundary

Stop the wire input at the start of a synchronized paint. The offset returned by :meth:`Terminal.feed_until` points at the first still-unconsumed byte.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=5)
   >>> from libvt.terminal import Boundary
   >>> wire = b"\x1b[?2026hNEW"
   >>> step = term.feed_until(wire, stop=Boundary.SYNC_START)
   >>> bool(step.matched & Boundary.SYNC_START), wire[step.offset:], step.at_end
   (True, b'NEW', False)

.. example-for:: terminal/holdtoken

Expire the exact interval returned by :attr:`Terminal.sync_hold`. Reusing the same token cannot release a later interval.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=6)
   >>> term.feed(b"\x1b[?2026hwait")
   >>> expired = term.sync_hold
   >>> term.expire_sync(expired), term.frame.text
   (True, 'wait')
   >>> term.feed(b"\x1b[?2026h!")
   >>> term.expire_sync(expired), term.frame.text, term.working_frame().text
   (False, 'wait', 'wait!')

.. example-for:: terminal/render

Render a narrow viewport from a complete stream. Select logical text to join the two halves of a wrapped word.

.. doctest::

   >>> from libvt.terminal import render
   >>> render(b"abcd", rows=2, cols=3), render(b"abcd", rows=2, cols=3, unwrap=True)
   ('abc\nd', 'abcd')

.. example-for:: terminal/step

Resume at :attr:`Step.offset` after stopping at a prompt mark. The prompt text belongs to the second call.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=6)
   >>> from libvt.terminal import Boundary
   >>> wire = b"\x1b]133;A\x07$ "
   >>> first = term.feed_until(wire, stop=Boundary.PROMPT_MARK)
   >>> second = term.feed_until(wire, offset=first.offset)
   >>> wire[:first.offset], second.at_end, term.frame.text
   (b'\x1b]133;A\x07', True, '$ ')

.. example-for:: terminal/strip

Extract printable output and its newline from a colored log. Use :func:`render` when cursor movement determines what remains on screen.

.. doctest::

   >>> from libvt.terminal import strip
   >>> strip(b"\x1b[31merror\x1b[0m\nnext")
   'error\nnext'

.. example-for:: terminal/terminal

Apply an in-place progress update. :attr:`Terminal.frame` retains the previous paint while a later feed overwrites the first line.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=7)
   >>> term.feed(b"0%")
   >>> before = term.frame
   >>> term.feed(b"\r100%")
   >>> before.text, term.frame.text
   ('0%', '100%')

.. example-for:: terminal/terminal/configure-geometry-and-input

After resizing, note the new width and encode a guest-negotiated key using :meth:`Terminal.encode`.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=2, cols=4)
   >>> term.feed(b"\x1b[?1h")
   >>> from libvt.input import Key
   >>> term.resize(rows=3, cols=10)
   >>> tuple(term.frame.size), term.encode(Key("left"))
   ((3, 10), b'\x1bOD')

.. example-for:: terminal/terminal/save-and-restore-execution

Fork a terminal while it holds an unfinished cursor-position query. Finish the query on each branch and read their independent reply queues.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=8)
   >>> term.feed(b"AB\x1b[6")
   >>> branch = term.fork()
   >>> branch.feed(b"n")
   >>> branch.take_replies(), term.take_replies()
   (b'\x1b[1;3R', b'')
   >>> term.feed(b"n")
   >>> term.take_replies()
   b'\x1b[1;3R'

.. example-for:: recording/checkpoint

Save a complete publication, then resume and append on a new source. Its first subsequent feed leaves the original terminal's cells intact.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=6)
   >>> term.feed(b"AB")
   >>> recovered = Terminal.resume(term.checkpoint())
   >>> recovered.feed(b"C")
   >>> term.frame.text, recovered.frame.text, recovered.frame.revision == term.frame.revision
   ('AB', 'ABC', False)

.. example-for:: recording/clone

Clone the active pen as well as the viewport. Only the branch receives the next bold character.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=4)
   >>> term.feed(b"\x1b[1mA")
   >>> from libvt.recording import clone
   >>> copy = clone(term)
   >>> copy.feed(b"B")
   >>> term.frame.text, copy.frame.text, copy.frame[0, 1].style.bold
   ('A', 'AB', True)

.. example-for:: recording/recording

Mark a retained publication before recording another update. Replaying to the named mark recovers that earlier frame.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=6)
   >>> with term.record() as journal:
   ...     term.feed(b"old")
   ...     journal.mark("before", frame=term.frame)
   ...     term.feed(b"\rnew")
   >>> journal.marks, journal.replay(to="before").frame.text, journal.replay().frame.text
   (('before',), 'old', 'new')

.. example-for:: observation/bookmark

Bookmark a found cell before changing the viewport width. :meth:`View.locate` follows the character when the source reflows it onto another row.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=3, cols=6)
   >>> term.feed(b"abcdef")
   >>> view = term.open_view()
   >>> mark = view.bookmark(view.frame.find("f")[0])
   >>> before = view.locate(mark)
   >>> term.resize(rows=3, cols=3)
   >>> tuple(before.position), tuple(view.locate(mark).position)
   ((0, 5), (1, 2))

.. example-for:: observation/condition

Wait on a predicate that needs both a title and a cell. :meth:`~libvt.observation.Observer.wait_for` returns the satisfying publication.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=5)
   >>> from libvt.observation import Condition
   >>> ready: Condition = lambda frame: frame.title == "sync" and frame.text == "OK"
   >>> with term.observe() as seen:
   ...     term.feed(b"\x1b]2;sync\x07OK")
   ...     result = seen.wait_for(ready, timeout=0)
   >>> result.title, result.text
   ('sync', 'OK')

.. example-for:: observation/expired

A hard reset removes the bookmarked content. The view reports :class:`Expired` when asked to locate the old mark.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=5)
   >>> term.feed(b"old")
   >>> from libvt.observation import Expired
   >>> view = term.open_view()
   >>> mark = view.bookmark(view.frame.find("old")[0])
   >>> term.reset()
   >>> isinstance(view.locate(mark), Expired)
   True

.. example-for:: observation/frame-bytes

Compare a frame's retention charge before and after the guest sets a long title. A subscriber's byte budget includes variable-length metadata.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=4)
   >>> from libvt.observation import frame_bytes
   >>> smallest = frame_bytes(term.frame)
   >>> term.feed(b"\x1b]2;" + b"A" * 80 + b"\x07")
   >>> frame_bytes(term.frame) >= smallest + 80
   True

.. example-for:: observation/matches

Search a logical line across a physical wrap or supply a predicate over the captured frame.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=2, cols=3)
   >>> term.feed(b"abcde")
   >>> from libvt.observation import matches
   >>> matches(term.frame, "cde"), matches(term.frame, lambda f: f.cursor.row == 1)
   (True, True)

.. example-for:: observation/offscreen

Printing a new line can move retained content into history. Scroll the view up to locate that same bookmark again.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=5)
   >>> term.feed(b"mark")
   >>> from libvt.observation import Offscreen
   >>> view = term.open_view()
   >>> mark = view.bookmark(view.frame.find("mark")[0])
   >>> term.feed(b"\r\nnext")
   >>> isinstance(view.locate(mark), Offscreen)
   True
   >>> view.scroll(1)
   >>> tuple(view.locate(mark).position)
   (0, 0)

.. example-for:: observation/publications

An application-owned publication source can distribute immutable frames. Register after publishing the initial frame, then push a second publication to its subscriber.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=6)
   >>> from libvt.observation import Publications
   >>> bus = Publications()
   >>> bus.publish(term.frame)
   >>> with bus.observe() as reader:
   ...     term.feed(b"ready")
   ...     bus.publish(term.frame)
   ...     print(reader.wait_for("ready", timeout=0).text)
   ready
   >>> bus.finish()

.. example-for:: observation/visible

Locate a search hit in the current view. The returned :attr:`Visible.position` uses zero-based display coordinates.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=6)
   >>> term.feed(b"OK 42")
   >>> view = term.open_view()
   >>> mark = view.bookmark(view.frame.find("42")[0])
   >>> where = view.locate(mark)
   >>> where.position.row, where.position.col
   (0, 3)

.. example-for:: graphics/extract-png-dimensions

Inspect the declared IHDR size of an in-memory PNG prefix. A dimension reading alone does not validate the remaining PNG chunks.

.. doctest::

   >>> from struct import pack
   >>> from libvt.graphics import extract_png_dimensions
   >>> header = b"\x89PNG\r\n\x1a\n" + pack(">I4sII", 13, b"IHDR", 12, 10)
   >>> extract_png_dimensions(header), extract_png_dimensions(header[:12])
   ((12, 10), None)

.. example-for:: graphics/scan-sixel-geometry

A SIXEL band is six pixels high. Three repeats in the first band and one in the next yield this bounding box.

.. doctest::

   >>> from libvt.graphics import scan_sixel_geometry
   >>> scan_sixel_geometry(b"!3~-~")
   (3, 12)

.. example-for:: graphics/placement

Transmit and place one RGB pixel using Kitty. The immutable :attr:`~libvt.frame.Frame.graphics` entry keeps the image and placement addresses.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=2, cols=5)
   >>> term.feed(b"\x1b_Ga=T,f=24,s=1,v=1,i=9,p=2,c=2,r=1,z=-1;AQID\x1b\\")
   >>> image, = term.frame.graphics
   >>> image.protocol, image.image_id, image.placement_id
   ('kitty', 9, 2)

.. example-for:: graphics/placement/locate-occupied-cells

Expand an image to two display cells and test the edges of its footprint with :meth:`Placement.occupies`.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=2, cols=5)
   >>> term.feed(b"\x1b_Ga=T,f=24,s=1,v=1,i=9,p=2,c=2,r=1,z=-1;AQID\x1b\\")
   >>> picture, = term.frame.graphics
   >>> tuple(picture.rect), [picture.occupies(0, x) for x in range(3)]
   ((0, 0, 1, 2), [True, True, False])

.. example-for:: graphics/placement/read-pixel-geometry-and-layering

Distinguish a one-pixel image's source size from its two-cell display extent. A negative z-index places it below text.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=2, cols=5)
   >>> term.feed(b"\x1b_Ga=T,f=24,s=1,v=1,i=9,p=2,c=2,r=1,z=-1;AQID\x1b\\")
   >>> picture, = term.frame.graphics
   >>> picture.pixel_size, picture.rect.cols, picture.layer
   ((1, 1), 2, 'below_text')

.. example-for:: host/directory-path

Project a guest-reported file URL as a POSIX path only when its authority belongs to the host's accepted set.

.. doctest::

   >>> from libvt.host import directory_path, reported
   >>> cwd = reported(b"file://builder/work/src")
   >>> directory_path(cwd, flavor="posix", authorities=()) is None
   True
   >>> str(directory_path(cwd, flavor="posix", authorities={"builder"}))
   '/work/src'

.. example-for:: host/reported

Read a peer's authority separately from its percent-encoded wire spelling. :func:`directory_path` can then project it for an authorized host.

.. doctest::

   >>> from libvt.host import reported
   >>> cwd = reported(b"file://builder/work/a%20b")
   >>> cwd.family, cwd.authority, cwd.raw.endswith(b"a%20b")
   ('OSC 7', 'builder', True)

.. example-for:: host/reporteddirectory

Capture a remote working directory from OSC 7 without opening that path. A retained frame keeps the guest's authority.

.. doctest::

   >>> from libvt import Terminal
   >>> term = Terminal(rows=1, cols=4)
   >>> term.feed(b"\x1b]7;file://builder/work\x07")
   >>> cwd = term.frame.cwd
   >>> cwd.authority, cwd.spelling
   ('builder', 'file://builder/work')
