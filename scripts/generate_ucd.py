"""Compile verified Unicode 17 tables into ``libvt._properties``."""

from __future__ import annotations

import argparse
import base64
import hashlib
import pathlib
import urllib.request
import zlib

UNICODE_VERSION = "17.0.0"
_BASE_URL = f"https://www.unicode.org/Public/{UNICODE_VERSION}"

PINNED_UCD_FILES: dict[str, tuple[str, str]] = {
    "DerivedCoreProperties.txt": (
        f"{_BASE_URL}/ucd/DerivedCoreProperties.txt",
        "24c7fed1195c482faaefd5c1e7eb821c5ee1fb6de07ecdbaa64b56a99da22c08",
    ),
    "DerivedGeneralCategory.txt": (
        f"{_BASE_URL}/ucd/extracted/DerivedGeneralCategory.txt",
        "d62e5bab70ca74f099343f71224fa051cb1fdd61a1ab45c0488c44cfc0b6102e",
    ),
    "EastAsianWidth.txt": (
        f"{_BASE_URL}/ucd/EastAsianWidth.txt",
        "ea7ce50f3444a050333448dffef1cadd9325af55cbb764b4a2280faf52170a33",
    ),
    "GraphemeBreakProperty.txt": (
        f"{_BASE_URL}/ucd/auxiliary/GraphemeBreakProperty.txt",
        "d6b51d1d2ae5c33b451b7ed994b48f1f4dc62b2272a5831e7fd418514a6bae89",
    ),
    "GraphemeBreakTest.txt": (
        f"{_BASE_URL}/ucd/auxiliary/GraphemeBreakTest.txt",
        "e2d134d2c52919bace503ebb6a551c1855fe1a1faec18478c78fff254a1793ec",
    ),
    "emoji-data.txt": (
        f"{_BASE_URL}/ucd/emoji/emoji-data.txt",
        "2cb2bb9455cda83e8481541ecf5b6dfda66a3bb89efa3fa7c5297eccf607b72b",
    ),
    "emoji-variation-sequences.txt": (
        f"{_BASE_URL}/ucd/emoji/emoji-variation-sequences.txt",
        "bb3d09ef03f206012c7532dd52dc0a21c9efddba0135ea4cf0d9201b8b9bba7e",
    ),
}

GCB_IDS: dict[str, int] = {
    "Other": 0,
    "CR": 1,
    "LF": 2,
    "Control": 3,
    "Extend": 4,
    "ZWJ": 5,
    "Regional_Indicator": 6,
    "Prepend": 7,
    "SpacingMark": 8,
    "L": 9,
    "V": 10,
    "T": 11,
    "LV": 12,
    "LVT": 13,
}

INCB_IDS: dict[str, int] = {
    "None": 0,
    "Linker": 1,
    "Consonant": 2,
    "Extend": 3,
}

BIDI_SPOOF: frozenset[int] = frozenset(
    {
        0x061C,
        *range(0x202A, 0x202F),
        *range(0x2066, 0x206A),
    },
)


def _ensure_verified_file(ucd_dir: pathlib.Path, filename: str) -> pathlib.Path:
    url, expected_sha256 = PINNED_UCD_FILES[filename]
    path = ucd_dir / filename
    if not path.exists():
        ucd_dir.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(url, timeout=30) as resp:
            data = resp.read()
        path.write_bytes(data)
    actual_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    if actual_sha256 != expected_sha256:
        msg = (
            f"SHA-256 mismatch for {filename}: "
            f"expected {expected_sha256}, got {actual_sha256}"
        )
        raise RuntimeError(msg)
    return path


def _parse_codepoint_ranges(
    path: pathlib.Path,
    *,
    value_col: int = 1,
    filter_col1: str | None = None,
) -> dict[int, str]:
    result: dict[int, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split(";")]
        if filter_col1 is not None and parts[1] != filter_col1:
            continue
        val = parts[value_col]
        rng = parts[0]
        if ".." in rng:
            lo_s, hi_s = rng.split("..")
            lo, hi = int(lo_s, 16), int(hi_s, 16)
        else:
            lo = hi = int(rng, 16)
        for cp in range(lo, hi + 1):
            result[cp] = val
    return result


def _parse_emoji_sets(path: pathlib.Path) -> tuple[set[int], set[int]]:
    ext_pict: set[int] = set()
    emoji_mod: set[int] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split(";")]
        prop = parts[1]
        if prop not in ("Extended_Pictographic", "Emoji_Modifier"):
            continue
        rng = parts[0]
        if ".." in rng:
            lo_s, hi_s = rng.split("..")
            lo, hi = int(lo_s, 16), int(hi_s, 16)
        else:
            lo = hi = int(rng, 16)
        target = ext_pict if prop == "Extended_Pictographic" else emoji_mod
        target.update(range(lo, hi + 1))
    return ext_pict, emoji_mod


def _parse_emoji_vs_bases(path: pathlib.Path) -> set[int]:
    bases: set[int] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        seq = [int(tok, 16) for tok in line.split(";")[0].split()]
        if len(seq) == 2 and seq[1] == 0xFE0F:
            bases.add(seq[0])
    return bases


def build_tables(ucd_dir: pathlib.Path) -> tuple[bytes, bytes]:
    """Compile deduplicated stage-1 and stage-2 u16LE 256-codepoint tables."""
    gcb_map = _parse_codepoint_ranges(
        _ensure_verified_file(ucd_dir, "GraphemeBreakProperty.txt"),
        value_col=1,
    )
    incb_map = _parse_codepoint_ranges(
        _ensure_verified_file(ucd_dir, "DerivedCoreProperties.txt"),
        value_col=2,
        filter_col1="InCB",
    )
    eaw_map = _parse_codepoint_ranges(
        _ensure_verified_file(ucd_dir, "EastAsianWidth.txt"),
        value_col=1,
    )
    gc_map = _parse_codepoint_ranges(
        _ensure_verified_file(ucd_dir, "DerivedGeneralCategory.txt"),
        value_col=1,
    )
    ext_pict, emoji_mod = _parse_emoji_sets(
        _ensure_verified_file(ucd_dir, "emoji-data.txt"),
    )
    vs_bases = _parse_emoji_vs_bases(
        _ensure_verified_file(ucd_dir, "emoji-variation-sequences.txt"),
    )
    _ensure_verified_file(ucd_dir, "GraphemeBreakTest.txt")

    block_map: dict[bytes, int] = {}
    stage1_indices: list[int] = []
    stage2_blocks: list[bytes] = []

    for block_idx in range(0x110000 >> 8):
        base = block_idx << 8
        words: list[bytes] = []
        for offset in range(256):
            cp = base + offset
            gcb = GCB_IDS[gcb_map.get(cp, "Other")]
            incb = INCB_IDS[incb_map.get(cp, "None")]
            gc = gc_map.get(cp, "Cn")
            eaw = eaw_map.get(cp, "N")
            if (
                0xD800 <= cp <= 0xDFFF
                or cp < 0x20
                or 0x7F <= cp < 0xA0
                or gc in ("Mn", "Me", "Cf", "Mc")
                or gcb in (GCB_IDS["V"], GCB_IDS["T"])
            ):
                width = 0
            elif cp == 0x00AD or 0x1F1E6 <= cp <= 0x1F1FF:
                width = 1
            elif eaw in ("W", "F"):
                width = 2
            else:
                width = 1

            ea_ambig = 1 if (width == 1 and eaw == "A" and cp != 0xFFFD) else 0
            entry = (
                width
                | (gcb << 2)
                | (incb << 6)
                | ((1 if cp in ext_pict else 0) << 8)
                | ((1 if cp in emoji_mod else 0) << 9)
                | ((1 if cp in vs_bases else 0) << 10)
                | ((1 if cp in BIDI_SPOOF else 0) << 11)
                | (ea_ambig << 12)
            )
            words.append(entry.to_bytes(2, "little"))

        block = b"".join(words)
        idx = block_map.get(block)
        if idx is None:
            idx = len(stage2_blocks)
            block_map[block] = idx
            stage2_blocks.append(block)
        stage1_indices.append(idx)

    stage1_bytes = b"".join(idx.to_bytes(2, "little") for idx in stage1_indices)
    stage2_bytes = b"".join(stage2_blocks)
    return stage1_bytes, stage2_bytes


def render_module(stage1: bytes, stage2: bytes) -> str:
    """Pack both stages for ``libvt.unicode`` using little-endian offsets."""
    blob = len(stage1).to_bytes(4, "little") + stage1 + stage2
    encoded = base64.b85encode(zlib.compress(blob, level=9)).decode("ascii")
    lines = "".join(
        f'    "{encoded[i : i + 96]}"\n' for i in range(0, len(encoded), 96)
    )
    return (
        f'"""Unicode {UNICODE_VERSION} properties. Run scripts/generate_ucd.py.\n\n'
        "Each word stores width in bits 0..1, grapheme break in 2..5 and Indic\n"
        "conjunct break in 6..7. Bits 8..12 flag extended pictographs, emoji\n"
        "modifiers, variation bases, bidi controls and ambiguous width.\n"
        '"""\n\nfrom __future__ import annotations\n\n'
        f"PACKED = (\n{lines})\n"
    )


def main(argv: list[str] | None = None) -> int:
    """Write the packed table from SHA-256-verified Unicode data."""
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ucd-dir",
        type=pathlib.Path,
        default=repo_root / ".cache" / "ucd" / UNICODE_VERSION,
        help="Directory holding SHA-256-verified Unicode 17.0.0 UCD text files.",
    )
    args = parser.parse_args(argv)
    stage1, stage2 = build_tables(args.ucd_dir)
    target = repo_root / "src" / "libvt" / "_properties.py"
    target.write_text(render_module(stage1, stage2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
