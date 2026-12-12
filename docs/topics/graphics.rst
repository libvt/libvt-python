Locate visible graphics
=======================

Read :attr:`~libvt.frame.Frame.graphics` for immutable placements. The
:doc:`graphics recipe </examples/protocols-events/graphics-placements>`
includes decoded SIXEL and Kitty images. :attr:`~libvt.graphics.Placement.rect`
locates the image in retained rows and display columns.

Inspect a SIXEL footprint
-------------------------

>>> from libvt import Terminal
>>> term = Terminal(rows=4, cols=8)
>>> term.feed(b'\x1bPq"1;1;8;6#1;2;100;0;0!8~\x1b\\')
>>> image, = term.frame.graphics
>>> image.protocol, image.occupies(image.rect.row, image.rect.col)
('sixel', True)

Track an edit
-------------

* :meth:`~libvt.graphics.Placement.occupies` tests an absolute retained row and display column, including a clipped or masked footprint.
* A selective text erase preserves a SIXEL image. A scrolling margin can mask part of the image while the remaining cells keep their placement identity.
* A Kitty virtual placement supplies positioning metadata and occupies no visible cells. :class:`~libvt.graphics.Placement` also exposes source pixels, offsets and layer.

Address a Kitty placement
-------------------------

The wire fields for the image ID, image number, placement ID and parent IDs
accept unsigned decimal integers through 4294967295. Read a response with
:meth:`~libvt.terminal.Terminal.take_replies`. A reply to an invalid placement
includes the valid image address. A continuation keeps the upload's original
address and its quiet setting.

An unfinished upload reserves its explicit ``i=`` image ID. A numbered or
anonymous Kitty upload and a SIXEL source each receive a free ID. Finishing
the first upload preserves the other source's
:attr:`~libvt.graphics.Placement.image_id` and pixel dimensions.
:meth:`~libvt.terminal.Terminal.checkpoint` preserves that reservation for
the resumed terminal.

Several completed images may share an ``I=`` number. Placing by number
selects the newest surviving image with that number. Deleting it exposes
the preceding numbered image. An explicit retransmission to its ``i=`` ID
replaces the original pixels and retires their number when it completes.
Earlier checkpoints stored only the most recent association for each number.

>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=4)
>>> term.feed(b"\x1b_Ga=T,i=7,p=4294967295,C=1,f=24,s=1,v=1;YWJj\x1b\\")
>>> term.frame.graphics[0].placement_id
4294967295
>>> term.take_replies()
b'\x1b_Gi=7,p=4294967295;OK\x1b\\'
>>> term.feed(b"\x1b_Ga=p,i=7,p=4294967296;\x1b\\")
>>> term.take_replies()
b'\x1b_Gi=7;EINVAL:invalid uint32 p\x1b\\'

Attach an image to a placement
------------------------------

Use ``P`` to name a parent image and ``Q`` to choose a placement.
Omitting ``Q`` selects the latest physical placement of that image.
During reflow the terminal locates each parent before applying its
children's offsets, even if the guest refreshed the parent last.
Deleting the last eligible parent or clearing it from scrollback removes
the dependent placements. A virtual placement cannot be a child.

Release a shared image
----------------------

Both screens can place the same stored Kitty image. Uppercase delete
selectors such as ``d=I``, ``d=N`` and ``d=A`` remove matching placements on
the active screen. The terminal frees a selected raster and its number
after its last placement on either screen disappears. Removing a parent
also removes its dependent placements. Lowercase selectors keep the raster
available for another placement.

>>> from libvt import Terminal
>>> term = Terminal(rows=2, cols=8)
>>> term.feed(b"\x1b_Ga=T,I=19,p=11,f=24,s=2,v=1,C=1;YWJjZGVm\x1b\\")
>>> primary = term.frame
>>> term.feed(b"\x1b[?1049h\x1b_Ga=p,I=19,p=22,C=1;\x1b\\")
>>> term.feed(b"\x1b_Ga=d,d=N,I=19,p=22;\x1b\\\x1b[?1049l")
>>> term.feed(b"\x1b_Ga=p,I=19,p=31,C=1;\x1b\\")
>>> [p.placement_id for p in term.frame.graphics]
[11, 31]
>>> [p.placement_id for p in primary.graphics]
[11]

A completed explicit replacement changes future ID lookups on both
screens. Each :class:`~libvt.frame.Frame` keeps the placement geometry it
published, including after the raster is released.
