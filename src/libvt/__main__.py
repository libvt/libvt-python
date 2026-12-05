"""Command-line entry point for ``python -m libvt`` (explain, render, replay, strip)."""

from __future__ import annotations

import argparse
import pathlib
import sys

from libvt._ucd import sanitize_terminal_text
from libvt.codec import format_explain
from libvt.terminal import render, strip


def _read_input(path: str | None) -> bytes:
    if path is None or path == "-":
        return sys.stdin.buffer.read()
    return pathlib.Path(path).read_bytes()


def _positive_dimension(value: str) -> int:
    try:
        dimension = int(value)
    except ValueError:
        dimension = 0
    if dimension < 1:
        msg = f"expected a positive integer, got {value!r}"
        raise argparse.ArgumentTypeError(msg)
    return dimension


def main(argv: list[str] | None = None) -> int:
    """Run ``python -m libvt`` subcommands."""
    parser = argparse.ArgumentParser(
        prog="python -m libvt",
        description="Inspect VT byte streams and replay terminal failures.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_explain = sub.add_parser("explain", help="Disassemble VT escape sequences")
    p_explain.add_argument("file", nargs="?", default="-", help="Input file or '-'")

    p_render = sub.add_parser("render", help="Render VT stream to plain screen text")
    p_render.add_argument("file", nargs="?", default="-", help="Input file or '-'")
    p_render.add_argument(
        "--rows", type=_positive_dimension, default=24, help="Screen rows"
    )
    p_render.add_argument(
        "--cols", type=_positive_dimension, default=80, help="Screen columns"
    )

    p_strip = sub.add_parser("strip", help="Strip VT control sequences from input")
    p_strip.add_argument("file", nargs="?", default="-", help="Input file or '-'")

    p_replay = sub.add_parser(
        "replay", help="Replay a pytest terminal failure artifact"
    )
    p_replay.add_argument("file", help="Replay artifact file or '-'")
    p_replay.add_argument(
        "--chunk-size",
        type=_positive_dimension,
        help="Split each feed into N-byte chunks",
    )

    args = parser.parse_args(argv)
    try:
        raw = _read_input(args.file)
    except OSError as exc:
        path = sanitize_terminal_text(args.file)
        parser.error(f"cannot read {path}: {exc.strerror or exc}")

    if args.command == "replay":
        from libvt._replay import _format_replay

        try:
            out, matches = _format_replay(raw, args.chunk_size)
        except ValueError as exc:
            p_replay.error(sanitize_terminal_text(str(exc)))
        sys.stdout.buffer.write((out + "\n").encode("utf-8"))
        return 0 if matches else 1

    if args.command == "explain":
        out = format_explain(raw)
    elif args.command == "render":
        out = render(raw, rows=args.rows, cols=args.cols)
    else:
        out = strip(raw)

    if out:
        sys.stdout.write(out + ("\n" if not out.endswith("\n") else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
