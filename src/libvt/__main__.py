"""Render, strip, explain or replay a terminal stream."""

from __future__ import annotations

import argparse
import contextlib
import pathlib
import sys
from typing import TYPE_CHECKING

from .codec import _safe_text, format_explain
from .config import _DEFAULT_CONFIG
from .errors import VtError
from .recording import Recording, _read_envelope, _read_up_to
from .terminal import render, strip

if TYPE_CHECKING:
    from typing import TextIO


def _positive(value: str) -> int:
    msg = f"expected a positive integer, got {value!r}"
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(msg) from None
    if number < 1:
        raise argparse.ArgumentTypeError(msg)
    return number


def _write_line(target: TextIO, output: str) -> None:
    line = output if output.endswith("\n") else output + "\n"
    if (stream := getattr(target, "buffer", None)) is None:
        target.write(line)
    else:
        stream.write(line.encode("utf-8"))


def main(argv: list[str] | None = None) -> int:
    """Render, strip, explain or replay terminal data from the command line."""
    cli = argparse.ArgumentParser(prog="python -m libvt")
    choices = cli.add_subparsers(dest="operation", required=True)
    commands = {
        "render": "Show the final display after processing the input.",
        "strip": "Print text in arrival order without applying cursor movement.",
        "explain": "Describe control sequences and their byte offsets.",
        "replay": "Reconstruct a recording or a saved test failure.",
    }
    for name, description in commands.items():
        p = choices.add_parser(name, help=description, description=description)
        p.add_argument(
            "file",
            nargs=None if name == "replay" else "?",
            type=pathlib.Path,
            help="Read a file or use - for standard input.",
        )
        if name == "render":
            p.add_argument("--rows", type=_positive, default=24)
            p.add_argument("--cols", type=_positive, default=80)
            p.add_argument(
                "--unwrap", action="store_true", help="Join soft-wrapped rows."
            )
        if name == "replay":
            p.add_argument("--to", help="Stop at this recording mark.")
            p.add_argument(
                "--chunk-size",
                type=_positive,
                help="Feed at most this many bytes at a time.",
            )
    args = cli.parse_args(argv)
    status = 0
    try:
        if args.operation == "replay":
            with (
                contextlib.nullcontext(sys.stdin.buffer)
                if args.file == pathlib.Path("-")
                else args.file.open("rb")
            ) as source:
                header = source.readline(256)
                limits = _DEFAULT_CONFIG.limits
                if header.startswith(b"libvt "):
                    number, raw = _read_envelope(
                        source, "recording", limits, header=header
                    )
                    recording = Recording._from_payload(number, raw, limits)
                    output, status, diagnostic = recording._replay_output(
                        args.to, args.chunk_size
                    )
                    if diagnostic:
                        _write_line(sys.stderr, diagnostic)
                else:
                    from ._failure_replay import replay_failure

                    if args.to is not None:
                        cli.error("version-one pytest failures have no named marks")
                    limit = limits.max_checkpoint_bytes
                    raw = header + _read_up_to(source, limit + 1 - len(header))
                    if len(raw) > limit:
                        cli.error("pytest failure artifact exceeds byte ceiling")
                    output, status = replay_failure(raw, args.chunk_size)
        else:
            raw = (
                sys.stdin.buffer.read()
                if args.file is None or args.file == pathlib.Path("-")
                else args.file.read_bytes()
            )
            if args.operation == "strip":
                output = strip(raw)
            elif args.operation == "render":
                output = render(raw, rows=args.rows, cols=args.cols, unwrap=args.unwrap)
            else:
                output = format_explain(raw)
    except OSError as exc:
        cli.error(_safe_text(f"{exc.filename or args.file}: {exc.strerror or exc}"))
    except (VtError, ValueError, KeyError) as exc:
        cli.error(_safe_text(str(exc)))
    if output:
        _write_line(sys.stdout, output)
    return status


if __name__ == "__main__":
    raise SystemExit(main())
