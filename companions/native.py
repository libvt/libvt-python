"""Compile, select and time the optional C scanner on identical input."""

from __future__ import annotations

import argparse
import json
import pathlib
import platform
import statistics
import subprocess
import sys
import tempfile
import time

import libvt
from libvt.contrib.accelerator import select


def main() -> None:
    """Compare compiled and Python scanning on identical whole redraws."""
    p = argparse.ArgumentParser()
    p.add_argument("--rounds", type=int, default=4)
    args = p.parse_args()
    if args.rounds <= 0:
        p.error("--rounds must be positive")
    block = ("x" * 160 + "\x1b[31m界\x1b[0m\r\n").encode()
    data = block * 32 + b"\x1b[6n"

    def measured(path: pathlib.Path | None) -> tuple[libvt.Frame, bytes, float]:
        times = []
        for _ in range(args.rounds):
            term = libvt.Terminal(rows=12, cols=80)
            select(term, path, mode="scanner")
            start = time.perf_counter_ns()
            term.feed(data)
            times.append(time.perf_counter_ns() - start)
        return term.frame, term.take_replies(), statistics.median(times)

    with tempfile.TemporaryDirectory() as folder:
        out = pathlib.Path(folder) / (
            "scanner.dll" if sys.platform == "win32" else "scanner.so"
        )
        src = pathlib.Path(__file__).with_name("scanner.c")
        subprocess.run(
            ["cc", "-O3", "-shared", "-fPIC", str(src), "-o", str(out)], check=True
        )
        py = measured(None)
        native = measured(out)
        assert py[:2] == native[:2]
        pterm = libvt.Terminal()
        nterm = libvt.Terminal()
        select(pterm, None)
        select(nterm, out, mode="scanner")
        for chunk in (b"\x1b[1", b"m\xe7", b"\x95", b"\x8c\x1b[6", b"n"):
            pterm.feed(chunk)
            nterm.feed(chunk)
            assert pterm.frame == nterm.frame
        assert pterm.take_replies() == nterm.take_replies()
        sys.stdout.write(
            json.dumps(
                {
                    "operation": "VT printable-run scan in whole redraw",
                    "system": platform.platform(),
                    "python": platform.python_version(),
                    "bytes": len(data),
                    "rounds": args.rounds,
                    "python_median_ns": py[2],
                    "native_median_ns": native[2],
                    "identical": True,
                }
            )
            + "\n"
        )


if __name__ == "__main__":
    main()
