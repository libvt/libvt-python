"""Run the public suite under python, auto and native, and report what it skipped.

usage: python scripts/run_implementations.py [pytest arguments]

Each leg is one pytest run with ``LIBVT_IMPLEMENTATION`` set to ``python``, left unset
(``auto``) or set to ``native``. The command exits non-zero when a leg fails, when a
test skipped because no native engine is installed, or when the native leg could not
run. Without the ``libvt-native`` distribution the engine tests skip, which is the
condition this command exists to expose.
"""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys

SKIP_PREFIX = "no native engine installed"
COUNTS = ("passed", "failed", "error", "skipped", "xfailed", "xpassed")
SKIP_LINE = re.compile(r"^SKIPPED \[(\d+)\] (\S+?):\d+: (.*)$")


def leg(name: str, extra: list[str]) -> tuple[int, dict[str, int], dict[str, int]]:
    """Run pytest once; return its exit code, outcome counts and engine-less skips."""
    env = {k: v for k, v in os.environ.items() if k != "LIBVT_IMPLEMENTATION"}
    if name != "auto":
        env["LIBVT_IMPLEMENTATION"] = name
    command = [sys.executable, "-m", "pytest", "-rs", "-q", "--no-header", *extra]
    sys.stdout.write(
        f"\n== LIBVT_IMPLEMENTATION={name if name != 'auto' else '(unset)'}\n"
    )
    sys.stdout.flush()
    counts = dict.fromkeys(COUNTS, 0)
    missing: dict[str, int] = {}
    with subprocess.Popen(
        command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    ) as child:
        assert child.stdout is not None
        for line in child.stdout:
            sys.stdout.write(line)
            if found := SKIP_LINE.match(line.rstrip()):
                if found.group(3).startswith(SKIP_PREFIX):
                    missing[found.group(2)] = missing.get(found.group(2), 0) + int(
                        found.group(1)
                    )
                continue
            if re.search(r"\d+ (passed|failed|skipped|error)", line):
                for word in COUNTS:
                    if hit := re.search(rf"(\d+) {word}", line):
                        counts[word] = int(hit.group(1))
    return child.returncode, counts, missing


def main(argv: list[str]) -> int:
    """Run the three legs and print one table; return 1 on any failure or gap."""
    installed = (
        importlib.util.find_spec("libvt._vtengine") is not None
        or importlib.util.find_spec("libvt_native") is not None
    )
    results: dict[str, tuple[int, dict[str, int], dict[str, int]]] = {}
    for name in ("python", "auto", "native"):
        if name == "native" and not installed:
            continue
        results[name] = leg(name, argv)
    out = [
        "",
        "implementation  exit  passed  failed  skipped  skipped for lack of engine",
    ]
    gaps = 0
    for name, (code, counts, missing) in results.items():
        total = sum(missing.values())
        gaps += total
        out.append(
            f"{name:<14} {code:>5} {counts['passed']:>7} "
            f"{counts['failed'] + counts['error']:>7} {counts['skipped']:>8} {total:>8}"
        )
        out.extend(
            f"    {n:>5} skipped in {path}" for path, n in sorted(missing.items())
        )
    if not installed:
        out.append("native: not run, no native engine is installed")
    sys.stdout.write("\n".join(out) + "\n")
    failed = any(code != 0 for code, _, _ in results.values())
    return 1 if failed or gaps or not installed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
