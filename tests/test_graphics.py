"""Image transfer replies, placement geometry and resource ceilings."""

from __future__ import annotations

import base64
import gzip
import pathlib
import struct
import zlib

import pytest

import libvt as vt
from libvt.frame import CellPixels, Rect
from libvt.recording import Checkpoint


def _packet(fields: bytes, payload: bytes = b"") -> bytes:
    return b"\x1b_G" + fields + b";" + payload + b"\x1b\\"


def _chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data))
    )


def _png() -> tuple[bytes, bytes]:
    head = b"\x89PNG\r\n\x1a\n" + _chunk(
        b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 6, 0, 0, 0)
    )
    data = zlib.compress(
        bytes([1, 10, 20, 30, 255, 5, 0, 0, 0, 4, 0, 0, 0, 0, 1, 0, 0, 0])
    )
    return head, _chunk(b"IDAT", data) + _chunk(b"IEND", b"")


def test_png_geometry_and_validated_pixel_acknowledgment() -> None:
    """A complete inline PNG may be acknowledged after decoding its scanlines."""
    head, pixels = _png()
    term = vt.Terminal(rows=3, cols=6, cell_pixels=CellPixels(1, 1))
    data = base64.b64encode(zlib.compress(head + pixels))
    term.feed(_packet(b"a=T,f=100,i=8,p=3,o=z,m=1", data[:16]))
    assert term.frame.graphics == () and term.take_replies() == b""
    term.feed(_packet(b"m=0", data[16:]))
    assert term.take_replies() == _packet(b"i=8,p=3", b"OK")
    assert term.frame.graphics[0].rect == Rect(0, 0, 2, 2)
    assert term.frame.cursor is not None and term.frame.cursor.position == (1, 2)
    term.feed(_packet(b"a=T,f=100,i=9", base64.b64encode(head)))
    assert term.frame.graphics[-1].pixel_size == (2, 2)
    assert b"OK" not in term.take_replies()
    bad_crc = (head + pixels)[:-1] + b"x"
    term.feed(_packet(b"a=T,f=100,i=10", base64.b64encode(bad_crc)))
    assert b"EINVAL" in term.take_replies()
    assert all(p.image_id != 10 for p in term.frame.graphics)


def test_local_resource_transfers_and_assembled_decoded_budget() -> None:
    """An unsupported medium or oversized decoded object cannot create an image."""
    term = vt.Terminal(
        config=vt.Config(
            limits=vt.Limits(max_transfer_bytes=128, max_active_transfer_bytes=180)
        )
    )
    term.feed(_packet(b"a=T,t=f,i=2", base64.b64encode(b"local-missing-image.png")))
    assert b"EINVAL" in term.take_replies() and not term.frame.graphics
    compressed = base64.b64encode(zlib.compress(bytes(512)))
    term.feed(_packet(b"a=T,f=32,s=8,v=16,o=z,i=7,m=1", compressed[:8]))
    term.feed(_packet(b"m=0", compressed[8:]))
    assert b"OK" not in term.take_replies() and not term.frame.graphics
    term.feed(_packet(b"a=T,f=24,s=1,v=1,i=8", base64.b64encode(b"abc")))
    assert term.take_replies() == _packet(b"i=8", b"OK")
    assert term.frame.graphics[0].image_id == 8


def test_placements_follow_buffer_and_parent_during_resize() -> None:
    """Reflow projects the parent anchor and keeps the relative child offset."""
    term = vt.Terminal(rows=3, cols=5, cell_pixels=CellPixels(1, 1))
    term.feed(b"12345X" + _packet(b"a=T,f=24,i=3,p=1,s=1,v=1", b"YWJj"))
    term.feed(_packet(b"a=p,i=3,p=2,P=3,Q=1,H=1,V=1"))
    saved = term.frame
    assert [p.rect[:2] for p in saved.graphics] == [(1, 1), (2, 2)]
    term.feed(b"\x1b[?1049h")
    assert term.frame.graphics == ()
    term.resize(rows=3, cols=10)
    term.feed(b"\x1b[?1049l")
    assert [p.rect[:2] for p in term.frame.graphics] == [(0, 6), (1, 7)]
    term.feed(_packet(b"a=d,d=i,i=3,p=1"))
    assert term.frame.graphics == ()
    assert len(saved.graphics) == 2


@pytest.mark.parametrize("address", [b"P=3", b"P=3,Q=1"], ids=["image", "placement"])
@pytest.mark.parametrize("split", [False, True], ids=["whole", "bytewise"])
def test_refreshed_parent_moves_descendants_without_changing_draw_order(
    address: bytes, *, split: bool
) -> None:
    """Resolve the anchor before the relative offsets, even after a refresh."""
    term = vt.Terminal(rows=5, cols=5)
    wire = (
        b"12345X"
        + _packet(b"a=T,f=24,i=3,p=1,s=1,v=1,C=1", b"YWJj")
        + _packet(b"a=p,i=3,p=2,H=1,V=1," + address)
        + _packet(b"a=p,i=3,p=3,P=3,Q=2,H=1,V=1")
        + _packet(b"a=p,i=3,p=1,C=1")
    )
    if split:
        for byte in wire:
            term.feed(bytes([byte]))
    else:
        term.feed(wire)
    assert term.take_replies().count(b";OK") == 4
    before = term.frame
    term.resize(rows=5, cols=10)
    assert [(p.placement_id, p.rect[:2]) for p in term.frame.graphics] == [
        (2, (1, 7)),
        (3, (2, 8)),
        (1, (0, 6)),
    ]
    assert [p.rect[:2] for p in before.graphics] == [(2, 2), (3, 3), (1, 1)]
    term.feed(_packet(b"a=p,i=3,p=1,P=3,Q=3"))
    assert b"ECYCLE" in term.take_replies()


@pytest.mark.parametrize("split", [False, True], ids=["whole", "bytewise"])
def test_last_unnumbered_parent_releases_the_child(*, split: bool) -> None:
    """A child attached by image survives while the image still has a parent."""
    term = vt.Terminal(rows=3, cols=6)

    def send(wire: bytes) -> None:
        if split:
            for byte in wire:
                term.feed(bytes([byte]))
        else:
            term.feed(wire)

    send(_packet(b"a=T,i=7,p=1,f=24,s=1,v=1,C=1", b"YWJj"))
    send(_packet(b"a=p,i=7,C=1"))
    send(_packet(b"a=T,i=8,p=2,f=24,s=1,v=1,P=7,H=2,C=1", b"YWJj"))
    send(_packet(b"a=d,d=i,i=7,p=1"))
    assert [(p.image_id, p.placement_id) for p in term.frame.graphics] == [
        (7, 0),
        (8, 2),
    ]
    term.take_replies()
    send(_packet(b"a=p,i=7,P=7,C=1"))
    assert b"ECYCLE" in term.take_replies()
    send(_packet(b"a=d,d=I,i=7"))
    assert not term.frame.graphics
    send(_packet(b"a=p,i=8,p=3,C=1"))
    assert b"ENOENT" in term.take_replies()


def test_clearing_the_last_archived_parent_removes_its_visible_child() -> None:
    """A relative child needs a physical anchor among the retained rows."""
    term = vt.Terminal(rows=3, cols=6)
    term.feed(_packet(b"a=T,i=7,p=1,f=24,s=1,v=1,C=1", b"YWJj"))
    term.feed(_packet(b"a=T,i=8,p=2,f=24,s=1,v=1,P=7,Q=1,V=1,H=1,C=1", b"YWJj"))
    term.feed(b"\r\n" * 3)
    assert len(term.frame.graphics) == 2
    term.feed(b"\x1b[3J")
    assert term.frame.graphics == ()


def test_virtual_placement_cannot_be_relative() -> None:
    """Reject an invalid refresh before removing the existing placement."""
    term = vt.Terminal(rows=3, cols=6)
    term.feed(_packet(b"a=T,i=7,p=1,f=24,s=1,v=1,C=1", b"YWJj"))
    term.feed(_packet(b"a=p,i=7,p=2,C=1"))
    term.take_replies()
    before = term.frame
    term.feed(_packet(b"a=p,i=7,p=2,U=1,P=7,Q=1"))
    assert b"EINVAL" in term.take_replies()
    assert term.frame.graphics == before.graphics


def test_graphics_metadata_and_scaled_crop_after_publication() -> None:
    """Measure the real source crop, subcell offset and aspect-scaled extent."""
    from libvt.graphics import extract_png_dimensions, scan_sixel_geometry

    head, _pixels = _png()
    assert extract_png_dimensions(head) == (2, 2)
    assert extract_png_dimensions(head[:23]) is None
    assert scan_sixel_geometry(b'"1;1;10;23~"1;1;2;3') == (2, 6)
    assert scan_sixel_geometry(b"!00000003~$-!8000000~", max_dimension=8) == (8, 8)
    term = vt.Terminal(rows=6, cols=10, cell_pixels=CellPixels(8, 16))
    pixels = base64.b64encode(bytes(range(48)))
    term.feed(_packet(b"a=t,f=24,s=4,v=4,i=8", pixels))
    term.feed(_packet(b"a=p,i=8,p=2,c=4,x=2,y=1,w=2,h=3,X=4,Y=8,C=1,z=-1"))
    before = term.frame.graphics[0]
    assert before.rect == Rect(0, 0, 4, 4)
    assert (
        before.source_x,
        before.source_y,
        before.source_width,
        before.source_height,
    ) == (2, 1, 2, 3)
    assert (before.cell_offset_x, before.cell_offset_y, before.z_index) == (4, 8, -1)
    term.feed(_packet(b"a=p,i=8,p=2,r=2,w=3,h=3,X=3,Y=4,C=1"))
    assert term.frame.graphics[0].rect == Rect(0, 0, 2, 4)
    assert before.rect == Rect(0, 0, 4, 4)


def test_pre_crop_checkpoint_restores_published_graphics(
    tmp_path: pathlib.Path,
) -> None:
    """Resume a real earlier wheel's saved placement and pending CSI."""
    fixture = pathlib.Path(__file__).parent / "data/published-9e640497-graphics.vtcp.gz"
    decoded = tmp_path / "older.vtcp"
    decoded.write_bytes(gzip.decompress(fixture.read_bytes()))
    limits = vt.Limits(max_continuation_bytes=16)
    term = vt.Terminal.resume(Checkpoint.load(decoded, limits=limits), limits=limits)
    before = term.frame
    assert before[0, 0].text == "Ω" and before[0, 0].width == 2
    assert before.graphics[0].rect == Rect(0, 2, 1, 1)
    term.feed(b"4HX")
    assert term.frame[1, 3].text == "X"
    assert before[1, 3].text == " "


def test_sixel_mask_is_retained_and_follows_cell_edits(tmp_path: pathlib.Path) -> None:
    """Paint over one cell, crop its publication, then erase a complete band."""
    raster = b'\x1bPq"1;1;24;48#1!24~-!24~-!24~\x1b\\'
    term = vt.Terminal(rows=6, cols=8, cell_pixels=CellPixels(8, 16))
    term.feed(raster)
    before = term.frame.graphics[0]
    assert before.rect == Rect(0, 0, 3, 3)
    term.feed(b"\x1b[2;2HX")
    after = term.frame.graphics[0]
    assert not after.occupies(1, 1) and after.occupies(0, 1)
    assert after.visible_mask == 0b111101111 and before.occupies(1, 1)
    path = tmp_path / "sixel.vtcp"
    term.checkpoint().save(path)
    resumed = vt.Terminal.resume(Checkpoint.load(path))
    resumed.resize(rows=6, cols=2, reflow=False)
    cropped = resumed.frame.graphics[0]
    assert cropped.rect == Rect(0, 0, 3, 2)
    assert cropped.visible_mask == 0b110111 and cropped.source_width == 16
    resumed.feed(b"\x1b[1;1H\x1b[2K")
    lower = resumed.frame.graphics[0]
    assert lower.rect == Rect(1, 0, 2, 2)
    assert (lower.source_y, lower.source_height) == (16, 32)
    assert lower.occupies(1, 0) and not lower.occupies(1, 1)
    resumed.feed(b"\x1b[2J")
    assert not resumed.frame.graphics


def test_versioned_sixel_overlap_and_virtual_placement() -> None:
    """Discriminate whole-image overlap, per-cell erasure and Kitty overlays."""
    from libvt.contrib import tmux

    raster = b'\x1bPq"1;1;16;32#0!16~\x1b\\'
    for version, keep in (("3.8a", False), ("next-3.9", True)):
        term = vt.Terminal(
            rows=4, cols=8, config=vt.Config(profile=tmux.profile(version))
        )
        term.feed(raster)
        saved = term.frame.graphics[0]
        term.feed(b"\x1b[H\x1b[X")
        assert bool(term.frame.graphics) is keep and saved.occupies(0, 0)
        if keep:
            assert term.frame.graphics[0].occupies(0, 1)
            assert not term.frame.graphics[0].occupies(0, 0)
    term = vt.Terminal(rows=4, cols=8)
    term.feed(_packet(b"a=T,U=1,f=24,s=1,v=1,i=1,p=1", b"AQID"))
    hidden = term.frame.graphics[0]
    assert not hidden.occupies(0, 0)
    with pytest.raises(TypeError):
        hidden.occupies(True, 0)
    term.feed(_packet(b"a=p,i=1,p=2,z=-4,C=1"))
    term.feed(b"\x1b[HX")
    assert term.frame.graphics[-1].occupies(0, 0)
    assert term.frame.graphics[-1].layer == "below_text"


def test_distinct_sixel_sources_cannot_parent_a_kitty_image() -> None:
    """Keep independent raster identities across later uploads and checkpoints."""
    term = vt.Terminal(rows=8, cols=8)
    term.feed(b"\x1bPq!8~\x1b\\\x1bPq!4~\x1b\\")
    first, second = term.frame.graphics
    assert 0 < first.image_id < second.image_id
    term.feed(_packet(b"a=t,i=2,f=24,s=1,v=1", b"AQID"))
    term.take_replies()
    term.feed(_packet(f"a=p,i=2,p=2,P={first.image_id},V=1".encode()))
    assert b"ENOPARENT" in term.take_replies() and term.frame.graphics == (
        first,
        second,
    )
    fork = term.fork()
    fork.feed(b"\x1bPq~\x1b\\")
    assert fork.frame.graphics[-1].image_id > second.image_id
    assert term.frame.graphics == (first, second)


@pytest.mark.parametrize("version", [None, "3.8a", "3.9"])
def test_selective_erase_keeps_reported_graphics_for_every_cell_policy(
    version: str | None,
) -> None:
    """DEC selective line and display erases preserve the captured image."""
    from libvt.contrib import tmux

    profile = tmux.profile(version, sixel=True) if version else vt.profiles.DEFAULT
    term = vt.Terminal(
        rows=6,
        cols=10,
        cell_pixels=CellPixels(8, 16),
        config=vt.Config(profile=profile),
    )
    term.feed(b'\x1b[2;2H\x1b[1"qP\x1b[0"qT')
    term.feed(b'\x1b[2;2H\x1bPq"1;1;32;48#0!32~\x1b\\')
    kept = term.frame
    for erase in (b"\x1b[?0K", b"\x1b[?1J", b"\x1b[?2J"):
        term.feed(b"\x1b[3;3H" + erase)
        assert term.frame.graphics == kept.graphics
        assert term.frame.graphics[0].occupies(2, 2)
    assert term.frame[1, 1].text == "P" and term.frame[1, 1].protected
    assert not term.frame[1, 2].written
    term.feed(b"\x1b[2J")
    if version is None:
        assert term.frame.graphics == ()
    else:
        assert term.frame.scrolled_total == 4
        assert len(term.frame.history) == 4 and term.frame.graphics == kept.graphics
        assert term.frame.viewport_row(2) is None
        term.feed(b"\x1b[3J")
        assert term.frame.graphics == ()
    assert kept.graphics[0].occupies(2, 2)


@pytest.mark.parametrize(
    ("start", "height", "bounds", "occupied"),
    [
        (1, 1, (1, 1, 1, 2), (1,)),
        (2, 1, (0, 1, 1, 2), (0,)),
        (2, 3, (2, 1, 2, 2), (2, 3)),
        (1, 5, (1, 1, 5, 2), (1, 5)),
        (3, 3, (5, 1, 1, 2), (5,)),
        (5, 1, (5, 1, 1, 2), (5,)),
    ],
)
def test_scrolled_margin_maps_one_placement_across_archived_and_fixed_rows(
    start: int,
    height: int,
    bounds: tuple[int, int, int, int],
    occupied: tuple[int, ...],
) -> None:
    """An archived inner margin retains the occupied bands and placement identity."""
    from libvt.contrib import tmux

    t = vt.Terminal(
        rows=6,
        cols=10,
        cell_pixels=CellPixels(8, 16),
        config=vt.Config(profile=tmux.profile("3.9", sixel=True)),
    )
    t.feed(f'\x1b[{start};2H\x1bPq"1;1;16;{16 * height}#0!16~\x1b\\'.encode())
    old = t.frame
    t.feed(b"\x1b[2;4r\x1b[4;1H\n")
    assert t.frame.scrolled_total == 1
    (p,) = t.frame.graphics
    assert p.rect == bounds
    assert tuple(y for y in range(10) if p.occupies(y, 1)) == occupied
    (saved,) = old.graphics
    assert p.image_id == saved.image_id and (saved.rect.row, saved.rect.rows) == (
        start - 1,
        height,
    )


def test_full_erase_preserves_archived_and_virtual_kitty_placements() -> None:
    """ED 2 affects active painted images and preserves virtual and archived entries."""
    t = vt.Terminal(rows=2, cols=5, cell_pixels=CellPixels(8, 16))
    t.feed(_packet(b"a=T,f=24,s=1,v=1,i=1,p=1,C=1", b"AQID"))
    t.feed(b"\x1b[2;1H\n")
    t.feed(_packet(b"a=T,f=24,s=1,v=1,i=2,p=2,C=1", b"AQID"))
    t.feed(_packet(b"a=T,U=1,f=24,s=1,v=1,i=3,p=3", b"AQID"))
    t.feed(b"\x1b[2J")
    assert [p.image_id for p in t.frame.graphics] == [1, 3]
    t.feed(b"\x1b[3J")
    assert [p.image_id for p in t.frame.graphics] == [3]


def test_scroll_masks_only_the_columns_inside_horizontal_margins() -> None:
    """One SIXEL image retains its side columns and disjoint top and bottom rows."""
    term = vt.Terminal(rows=6, cols=10, cell_pixels=CellPixels(8, 16))
    term.feed(b'\x1b[1;2H\x1bPq"1;1;48;80#0!48~\x1b\\')
    before = term.frame
    term.feed(b"\x1b[?69h\x1b[3;5s\x1b[2;4r\x1b[4;3H\n")
    (image,) = term.frame.graphics
    assert image.rect == (0, 1, 5, 6) and image.image_id == before.graphics[0].image_id
    for y in range(5):
        assert [x for x in range(8) if image.occupies(y, x)] == (
            [1, 2, 3, 4, 5, 6] if y in (0, 4) else [1, 5, 6]
        )
    assert before.graphics[0].occupies(2, 3)


def test_archived_image_crops_at_the_retained_history_limit() -> None:
    """ED sees image-only rows and trims their source pixels at the archive boundary."""
    from libvt.contrib import tmux

    term = vt.Terminal(
        rows=6,
        cols=10,
        cell_pixels=CellPixels(8, 16),
        config=vt.Config(profile=tmux.profile("3.9", sixel=True), scrollback=2),
    )
    term.feed(b'\x1b[2;2H\x1bPq"1;1;32;48#0!32~\x1b\\')
    original = term.frame
    term.feed(b"\x1b[2J")
    (p,) = term.frame.graphics
    assert (term.frame.scrolled_total, term.frame.evicted_total) == (4, 2)
    assert (p.rect, p.source_y, p.source_height) == ((2, 1, 2, 4), 16, 32)
    term.feed(b"\x1b[2J")
    assert term.frame.graphics == (p,) and p.occupies(3, 4)
    assert original.graphics[0].rect == (1, 1, 3, 4)


@pytest.mark.parametrize("wrapped", [False, True])
def test_staged_png_reserves_the_filtered_scanlines(
    tmp_path: pathlib.Path, wrapped: bool
) -> None:
    """Charge the IHDR-declared raster on input, every seed and an exact interval."""
    from libvt.errors import CheckpointError
    from libvt.recording import Recording

    header = b"\x89PNG\r\n\x1a\n" + _chunk(
        b"IHDR", struct.pack(">IIBBBBB", 12, 10, 8, 0, 0, 0, 0)
    )
    raster = header + _chunk(b"IDAT", zlib.compress(bytes(130))) + _chunk(b"IEND", b"")
    assert len(header) == 33 and len(raster) == 69
    fields = b"a=t,f=100,i=11,m=1" + (b",o=z" if wrapped else b"")

    def stage(payload: bytes) -> bytes:
        return _packet(
            fields, base64.b64encode(zlib.compress(payload) if wrapped else payload)
        )

    image, finish = stage(raster), _packet(b"i=11,m=0")
    rgb = _packet(b"a=t,f=24,i=12,s=1,v=1,m=1", b"YWJj")
    drop = _packet(b"a=d,d=I,i=11")
    one_less = vt.Limits(max_transfer_bytes=129)
    constrained = vt.Terminal(rows=2, cols=4, config=vt.Config(limits=one_less))
    for sample in (header, raster):
        constrained.feed(stage(sample))
        assert b"ENOSPC" in constrained.take_replies()
    constrained.feed(rgb + _packet(b"i=12,m=0"))
    assert b"OK" in constrained.take_replies()
    owner = vt.Terminal(rows=2, cols=4)
    owner.feed(image + rgb)
    assert not owner.take_replies()
    seed = owner.checkpoint()
    cp, trace = tmp_path / "state.vtc", tmp_path / "journal.vtr"
    seed.save(cp)
    with owner.record() as seeded:
        pass
    seeded.save(trace)
    for limit in (one_less, vt.Limits(max_active_transfer_bytes=132)):
        with pytest.raises(CheckpointError):
            vt.Terminal.resume(seed, limits=limit)
        with pytest.raises(CheckpointError):
            Checkpoint.load(cp, limits=limit)
        with pytest.raises(CheckpointError):
            Recording.load(trace, limits=limit)
    boundary = vt.Limits(max_transfer_bytes=130, max_active_transfer_bytes=133)
    for restored in (
        seed.restore(limits=boundary),
        Checkpoint.load(cp, limits=boundary).restore(),
        Recording.load(trace, limits=boundary).replay(),
    ):
        restored.feed(finish + _packet(b"i=12,m=0"))
        assert restored.take_replies().count(b"OK") == 2
    clean = vt.Terminal(rows=2, cols=4)
    with clean.record() as history:
        clean.feed(b"A")
        history.mark("before", frame=clean.frame)
        clean.feed(image + rgb + drop + b"B")
    history.save(trace)
    for limit in (one_less, vt.Limits(max_active_transfer_bytes=132)):
        recorded = Recording.load(trace, limits=limit)
        for size in (None, 1, 7):
            assert recorded.replay(to="before", chunk_size=size).frame.text == "A"
            with pytest.raises(CheckpointError):
                recorded.replay(chunk_size=size)
    assert history.replay().frame.text == "AB"


@pytest.mark.parametrize("key", ["i", "I", "p", "P", "Q"])
def test_uint32_control_identity_ranges_do_not_commit_an_image(key: str) -> None:
    """Identify an invalid field using a valid reply address and no new placement."""
    term = vt.Terminal(rows=2, cols=4)
    common = b"a=T,f=24,s=1,v=1,C=1"
    for bad in (b"4294967296", b"-1", b"9" * 4500):
        prefix = b"" if key in ("i", "I") else b",i=17"
        term.feed(_packet(common + prefix + b"," + key.encode() + b"=" + bad, b"YWJj"))
        expected = (
            b""
            if not prefix
            else _packet(b"i=17", b"EINVAL:invalid uint32 " + key.encode())
        )
        assert term.take_replies() == expected and not term.frame.graphics
    term.feed(_packet(common + b",i=4294967295,p=4294967295", b"YWJj"))
    assert term.take_replies() == _packet(b"i=4294967295,p=4294967295", b"OK")
    assert [(p.image_id, p.placement_id) for p in term.frame.graphics] == [
        (4294967295, 4294967295)
    ]


@pytest.mark.parametrize(
    ("key", "value", "error"),
    [
        ("p", "4294967296", b"i=8;EINVAL:invalid uint32 p"),
        ("Q", "4294967296", b"i=8;EINVAL:invalid uint32 Q"),
        ("I", "7", b"i=8,I=7;EINVAL:cannot specify both i and I"),
        ("q", "999999999999999", b""),
    ],
)
def test_continued_ids_and_quiet_follow_the_original_upload(
    tmp_path: pathlib.Path, key: str, value: str, error: bytes
) -> None:
    """A rejected continuation releases its transfer and preserves unrelated owners."""
    from libvt.recording import Recording

    term = vt.Terminal(rows=2, cols=4)
    quiet = b",q=2" if key == "q" else b""
    body = base64.b64encode(b"a" * 12)
    term.feed(_packet(b"a=T,i=8,C=1,f=24,s=2,v=2,m=1" + quiet, body[:8]))
    term.feed(_packet(b"a=t,i=27,f=24,s=1,v=1,m=1", b"YWJj"))
    seed = term.checkpoint()
    state, trace = tmp_path / "c", tmp_path / "r"
    seed.save(state)
    continuation = _packet(
        b"i=8," + key.encode() + b"=" + value.encode() + b",m=0", body[8:]
    )
    with term.record() as journal:
        term.feed(continuation)
    journal.save(trace)
    for source in (vt.Terminal.resume(seed), Checkpoint.load(state).restore()):
        source.feed(continuation)
        assert source.take_replies() == (
            b"\x1b_G" + error + b"\x1b\\" if error else b""
        )
        if error:
            source.feed(_packet(b"i=8,m=0", body[8:]) + _packet(b"a=p,i=8"))
            retry = source.take_replies()
            assert b"OK" not in retry and b"ENOENT" in retry
        source.feed(_packet(b"i=27,m=0"))
        assert source.take_replies() == _packet(b"i=27", b"OK")
    for size in (1, None):
        copy = Recording.load(trace).replay(chunk_size=size)
        assert copy.take_replies() == (b"\x1b_G" + error + b"\x1b\\" if error else b"")
        assert len(copy.frame.graphics) == int(not error)


def test_implicit_continuation_rejects_a_conflicting_image_number() -> None:
    """The original upload supplies the address of a conflicting continuation."""
    term = vt.Terminal(rows=2, cols=4)
    data = base64.b64encode(b"x" * 12)
    term.feed(
        _packet(b"a=t,f=24,s=2,v=2,i=6,m=1", data[:8]) + _packet(b"I=7,m=0", data[8:])
    )
    assert term.take_replies() == _packet(
        b"i=6,I=7", b"EINVAL:cannot specify both i and I"
    )
    term.feed(_packet(b"a=p,i=6"))
    assert b"ENOENT" in term.take_replies()


def test_valid_image_numbers_and_parent_identifiers_retain_their_addresses() -> None:
    """A numbered image can be placed again by number or referenced as a parent."""
    t = vt.Terminal(rows=4, cols=8)
    t.feed(_packet(b"a=T,I=4294967295,p=4294967295,f=24,s=1,v=1,C=1", b"YWJj"))
    (parent,) = t.frame.graphics
    assert t.take_replies() == _packet(
        f"i={parent.image_id},I=4294967295,p=4294967295".encode(), b"OK"
    )
    t.feed(_packet(b"a=p,I=4294967295,p=2,C=1"))
    assert t.take_replies() == _packet(
        f"i={parent.image_id},I=4294967295,p=2".encode(), b"OK"
    )
    t.feed(
        _packet(
            f"a=T,i=4,p=3,P={parent.image_id},Q=4294967295,C=1,f=24,s=1,v=1".encode(),
            b"YWJj",
        )
    )
    assert t.frame.graphics[-1].parent == (parent.image_id, 4294967295)
    t.take_replies()
    t.feed(_packet(b"a=q,I=4294967295,f=24,s=1,v=1", b"YWJj"))
    assert t.take_replies() == _packet(
        b"I=4294967295", b"EINVAL:image ID required for query"
    )


def test_pre_identifier_checkpoints_keep_only_valid_historical_owners() -> None:
    """Load actual previous-wheel files containing images, aliases or unfinished IDs."""
    import io
    import json

    from libvt.errors import CheckpointError
    from libvt.recording import Recording

    fixture = pathlib.Path(__file__).parent / "data/kitty-identifiers-09e4df15.json.gz"
    saved = json.loads(gzip.decompress(fixture.read_bytes()))
    for name, (checkpoint, recording) in saved.items():
        state = io.BytesIO(base64.b64decode(checkpoint))
        journal = io.BytesIO(base64.b64decode(recording))
        if name == "largest valid image and placement":
            for term in (
                vt.Terminal.resume(Checkpoint.load(state)),
                Recording.load(journal).replay(),
            ):
                (placement,) = term.frame.graphics
                assert (placement.image_id, placement.placement_id) == (4294967295,) * 2
        else:
            with pytest.raises(CheckpointError, match="identifier"):
                Checkpoint.load(state)
            with pytest.raises(CheckpointError, match="identifier"):
                Recording.load(journal)


@pytest.mark.parametrize("origin", ["number", "anonymous", "sixel"])
def test_generated_id_skips_live_owners_across_checkpoint_and_replay(
    tmp_path: pathlib.Path, origin: str
) -> None:
    """Interleaved generated and explicit sources keep separate placements."""
    from libvt.recording import Recording

    named = _packet(b"a=T,I=71,p=21,f=24,s=1,v=1,C=1", b"YWJj")
    probe = vt.Terminal(rows=3, cols=8)
    probe.feed(named)
    first = probe.frame.graphics[0].image_id
    term = vt.Terminal(rows=3, cols=8)
    for ident in (first, first + 1):
        term.feed(_packet(f"a=t,i={ident},f=24,s=2,v=1,m=1".encode(), b"YWJj"))
    term.feed(_packet(f"a=t,i={first + 2},f=24,s=1,v=1".encode(), b"MTIz"))
    term.take_replies()
    state, trace = tmp_path / "state", tmp_path / "journal"
    term.checkpoint().save(state)
    with term.record() as empty:
        pass
    empty.save(trace)
    generated = {
        "number": named,
        "anonymous": _packet(b"a=T,p=21,C=1,f=24,s=1,v=1", b"YWJj"),
        "sixel": b"\x1bPq!8~\x1b\\",
    }[origin]
    for owner in (
        term,
        Checkpoint.load(state).restore(),
        Recording.load(trace).replay(),
    ):
        with owner.record() as log:
            owner.feed(generated)
            (placement,) = owner.frame.graphics
            assert placement.image_id == first + 3
            log.mark("independent", frame=owner.frame)
            for ident in (first + 1, first):
                owner.feed(_packet(f"i={ident},m=0".encode(), b"ZGVm"))
            assert owner.frame.graphics == (placement,)
            if origin == "number":
                owner.feed(_packet(b"a=p,I=71,p=22,C=1"))
                assert owner.frame.graphics[-1].pixel_size == (1, 1)
            owner.feed(_packet(f"a=p,i={first},p=23,C=1".encode()))
            assert owner.frame.graphics[-1].pixel_size == (2, 1)
        for size in (1, 5):
            assert log.replay(to="independent", chunk_size=size).frame.graphics == (
                placement,
            )
            assert log.replay(chunk_size=size).frame.graphics == owner.frame.graphics


def test_image_address_wrap_respects_hidden_placements_and_released_transfers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Make wrap and exhaustion reachable without allocating four billion images."""
    import libvt.terminal as terminal_module

    monkeypatch.setattr(terminal_module, "_MAX_IDENTIFIER", 3)
    t = vt.Terminal(rows=3, cols=8)
    t.feed(_packet(b"a=t,i=3,f=24,s=2,v=1,m=1", b"YWJj"))
    t.feed(_packet(b"a=t,i=1,f=24,s=1,v=1", b"YWJj"))
    t.take_replies()
    t.feed(b"\x1bPq!8~\x1b\\")
    (retained,) = t.frame.graphics
    assert retained.image_id == 2
    t.feed(b"\x1b[?47h")
    named = _packet(b"a=T,I=71,p=21,f=24,s=1,v=1,C=1", b"YWJj")
    t.feed(named)
    assert b"ENOSPC" in t.take_replies() and t.frame.graphics == ()
    t.feed(_packet(b"a=d,d=I,i=3") + named)
    assert t.take_replies() == _packet(b"i=3,I=71,p=21", b"OK")
    assert t.frame.graphics[0].image_id == 3
    t.feed(b"\x1b[?47l")
    assert t.frame.graphics == (retained,)


def test_newest_surviving_image_number_across_restore_and_replay(
    tmp_path: pathlib.Path,
) -> None:
    """Deleting or replacing the latest numbered image exposes its predecessor."""
    from libvt.recording import Recording

    t = vt.Terminal(rows=2, cols=8)
    named = b"a=T,I=71,C=1,f=24,v=1"
    t.feed(_packet(named + b",s=1,p=21", b"YWJj"))
    first = t.frame.graphics[0].image_id
    t.feed(_packet(named + b",s=2,p=22", b"YWJjZGVm"))
    second = t.frame.graphics[-1].image_id
    assert first != second
    t.take_replies()
    seed = t.checkpoint()
    state, trace = tmp_path / "c", tmp_path / "r"
    seed.save(state)
    with t.record() as empty:
        pass
    empty.save(trace)
    lookup = _packet(b"a=p,I=71,p=24,C=1")
    for owner in (
        t,
        t.fork(),
        vt.Terminal.resume(seed),
        Checkpoint.load(state).restore(),
        Recording.load(trace).replay(),
    ):
        old = owner.frame
        with owner.record() as log:
            owner.feed(lookup)
            assert owner.frame.graphics[-1].pixel_size == (2, 1)
            owner.take_replies()
            owner.feed(_packet(f"a=d,d=I,i={second}".encode()) + lookup)
            assert owner.take_replies() == _packet(
                f"i={first},I=71,p=24".encode(), b"OK"
            )
            assert owner.frame.graphics[-1].pixel_size == (1, 1)
            log.mark("older", frame=owner.frame)
            # An explicit replacement gets the address and its own unnumbered pixels.
            owner.feed(
                _packet(f"a=T,i={first},p=25,C=1,f=24,s=2,v=1,m=1".encode(), b"YWJj")
            )
            owner.feed(lookup)
            assert owner.frame.graphics[-1].pixel_size == (1, 1)
            owner.take_replies()
            owner.feed(_packet(f"i={first},m=0".encode(), b"ZGVm") + lookup)
            assert b"ENOENT" in owner.take_replies()
            assert [
                (p.image_id, p.placement_id, p.pixel_size) for p in owner.frame.graphics
            ] == [(first, 25, (2, 1))]
        assert [p.pixel_size for p in old.graphics] == [(1, 1), (2, 1)]
        log.save(trace)
        saved = Recording.load(trace)
        for size in (1, 5):
            assert (
                saved.replay(to="older", chunk_size=size).frame.graphics[-1].image_id
                == first
            )
            assert saved.replay(chunk_size=size).frame.graphics == owner.frame.graphics


@pytest.mark.parametrize("mode", [47, 1047, 1049])
@pytest.mark.parametrize("selector", ["I", "N", "A"])
def test_hidden_kitty_placement_owns_data_until_its_last_reference(
    tmp_path: pathlib.Path, mode: int, selector: str
) -> None:
    """Two screen-local placements can share one stored, numbered image."""
    from libvt.recording import Recording

    t = vt.Terminal(rows=2, cols=6)
    common = b"a=T,I=19,f=24,v=1,C=1"
    t.feed(_packet(common + b",s=1,p=6", b"YWJj"))
    t.feed(_packet(common + b",s=2,p=11", b"YWJjZGVm"))
    primary = t.frame
    older, newest = primary.graphics
    t.feed(f"\x1b[?{mode}h".encode() + _packet(b"a=p,I=19,p=22,C=1"))
    alt = t.frame
    (on_alt,) = alt.graphics
    assert on_alt.image_id == newest.image_id and on_alt.pixel_size == (2, 1)
    t.take_replies()
    state, trace = tmp_path / "c", tmp_path / "r"
    t.checkpoint().save(state)
    with t.record() as seed:
        pass
    seed.save(trace)
    attrs = {"I": f"i={newest.image_id},p=22", "N": "I=19,p=22", "A": ""}[selector]
    delete = _packet(f"a=d,d={selector},{attrs}".rstrip(",").encode())
    direct = _packet(f"a=p,i={newest.image_id},p=31,C=1".encode())
    numbered = _packet(b"a=p,I=19,p=32,C=1")
    for owner in (t, Checkpoint.load(state).restore(), Recording.load(trace).replay()):
        with owner.record() as journal:
            owner.feed(delete)
            assert owner.frame.graphics == () and owner.take_replies() == b""
            journal.mark("deleted", frame=owner.frame)
            owner.feed(f"\x1b[?{mode}l".encode())
            assert owner.frame.graphics == primary.graphics
            owner.feed(direct + numbered)
            assert owner.take_replies().count(b"OK") == 2
            assert [p.image_id for p in owner.frame.graphics[-2:]] == [
                newest.image_id
            ] * 2
            journal.mark("survivors", frame=owner.frame)
            owner.feed(
                _packet(f"a=d,d=I,i={newest.image_id}".encode()) + direct + numbered
            )
            result = owner.take_replies()
            assert b"ENOENT" in result and result.count(b"OK") == 1
            assert owner.frame.graphics[-1].image_id == older.image_id
        for size in (1, 7):
            assert journal.replay(to="deleted", chunk_size=size).frame.graphics == ()
            restored = journal.replay(to="survivors", chunk_size=size).frame
            assert restored.graphics[-1].pixel_size == (2, 1)
            assert (
                journal.replay(chunk_size=size).frame.graphics == owner.frame.graphics
            )
    assert primary.graphics == (older, newest) and alt.graphics == (on_alt,)


@pytest.mark.parametrize("enter", [47, 1047, 1049])
@pytest.mark.parametrize("leave", [47, 1047, 1049])
def test_kitty_delete_counts_live_alternate_placements_after_a_mode_switch(
    enter: int, leave: int
) -> None:
    """DEC 47 retains its inactive grid until reentry. 1047 and 1049 clear it."""
    t = vt.Terminal(rows=2, cols=6)
    t.feed(
        f"\x1b[?{enter}h".encode() + _packet(b"a=T,i=8,f=24,s=1,v=1,p=1,C=1", b"YWJj")
    )
    earlier = t.frame
    t.take_replies()
    t.feed(f"\x1b[?{leave}l".encode())
    assert t.frame.buffer_kind == "primary" and t.frame.graphics == ()
    t.feed(_packet(b"a=d,d=I,i=8") + _packet(b"a=p,i=8,p=3,C=1"))
    response = t.take_replies()
    assert (b"OK" if leave == 47 else b"ENOENT") in response
    t.feed(f"\x1b[?{enter}h".encode())
    assert t.frame.graphics == () and earlier.graphics[0].placement_id == 1


@pytest.mark.parametrize("keep_child", [False, True])
def test_cascaded_kitty_child_frees_only_unreferenced_image_data(
    keep_child: bool,
) -> None:
    """The child's last placement may be on the active or hidden screen."""
    t = vt.Terminal(rows=2, cols=6)
    t.feed(_packet(b"a=t,i=8,f=24,s=1,v=1", b"YWJj"))
    if keep_child:
        t.feed(_packet(b"a=p,i=8,p=11,C=1"))
    t.feed(b"\x1b[?1049h" + _packet(b"a=T,i=7,p=1,f=24,s=1,v=1,C=1", b"YWJj"))
    t.feed(_packet(b"a=p,i=8,p=2,P=7,Q=1,C=1"))
    assert len(t.frame.graphics) == 2
    t.take_replies()
    t.feed(_packet(b"a=d,d=I,i=7,p=1"))
    assert t.frame.graphics == ()
    t.feed(b"\x1b[?1049l" + _packet(b"a=p,i=8,p=12,C=1"))
    assert (b"OK" if keep_child else b"ENOENT") in t.take_replies()
