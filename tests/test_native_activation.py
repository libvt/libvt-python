"""Automatic native activation: the first terminal picks the engine, and says why.

Every check runs in a fresh interpreter, because the choice is made once per process.
Checks that need the real engine skip unless the ``libvt-native`` distribution is
installed; the failure-mode checks use a stand-in package and run everywhere.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import sysconfig
import textwrap
import typing as t
from pathlib import Path

import pytest

from tests.implementation_contract import NO_PACKAGE

HAS_ENGINE = (
    importlib.util.find_spec("libvt._vtengine") is not None
    or importlib.util.find_spec("libvt_native") is not None
)
needs_engine = pytest.mark.skipif(not HAS_ENGINE, reason=NO_PACKAGE)
CPYTHON = sys.implementation.name == "cpython"

ROOT_EXPORTS = {
    "Config",
    "Frame",
    "FrameSource",
    "Limits",
    "Policy",
    "Profile",
    "Style",
    "Terminal",
    "Theme",
    "__version__",
    "render",
    "run",
    "spawn",
    "strip",
}


def run_child(
    code: str,
    *,
    implementation: str | None = None,
    stub: Path | None = None,
    blocked: bool = False,
    warnings_as_errors: bool = True,
    optimized: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run code in a fresh interpreter with one activation setting and read its JSON."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"LIBVT_IMPLEMENTATION", "PYTHON_GIL", "LIBVT_NATIVE_ENGINE"}
    }
    if implementation is not None:
        env["LIBVT_IMPLEMENTATION"] = implementation
    prelude = ""
    if stub is not None:
        prelude = (
            f"import sys; sys.modules['libvt._vtengine'] = None; "
            f"sys.path.insert(0, {str(stub)!r})\n"
        )
    if blocked:
        prelude = (
            "import sys; sys.modules['libvt_native'] = None; "
            "sys.modules['libvt._vtengine'] = None\n"
        )
    flags = ["-W", "error"] if warnings_as_errors else []
    if optimized:
        flags.append("-O")
    return subprocess.run(
        [sys.executable, *flags, "-c", prelude + textwrap.dedent(code)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )


def report(done: subprocess.CompletedProcess[str]) -> dict[str, t.Any]:
    """Read the JSON a child printed last, after checking that it exited cleanly."""
    assert done.returncode == 0, done.stderr[-2000:]
    return t.cast("dict[str, t.Any]", json.loads(done.stdout.splitlines()[-1]))


def test_root_exports_and_lazy_import_are_unchanged() -> None:
    """Importing libvt loads no engine, no ctypes and chooses nothing."""
    out = report(
        run_child(
            """
            import json, sys
            import libvt
            from libvt.contrib import accelerator
            status = accelerator.status()
            counters = accelerator.counters()
            print(json.dumps({
                "exports": sorted(libvt.__all__),
                "loaded": sorted(
                    {
                        "libvt_native",
                        "libvt._vtengine",
                        "ctypes",
                        "libvt.contrib._native_engine",
                    }
                    & set(sys.modules)
                ),
                "status": [
                    status.requested,
                    status.active,
                    status.reason,
                    status.resolved,
                ],
                "counters_active": counters.active,
            }))
            """
        )
    )
    assert out["exports"] == sorted(ROOT_EXPORTS)
    assert out["loaded"] == []
    assert out["status"] == ["auto", False, "not yet resolved", False]
    assert out["counters_active"] is False

    env_out = report(
        run_child(
            """
            import json
            from libvt.contrib import accelerator
            status = accelerator.status()
            print(json.dumps([status.requested, status.active, status.resolved]))
            """,
            implementation="python",
        )
    )
    assert env_out == ["python", False, False]


@needs_engine
@pytest.mark.skipif(not CPYTHON, reason="the engine serves CPython only")
def test_a_plain_terminal_enters_the_engine_without_any_selection() -> None:
    """With libvt-native installed, no override and no select, a Terminal is native."""
    out = report(
        run_child(
            """
            import json
            import libvt
            from libvt.contrib import accelerator

            def make():
                return libvt.Terminal(rows=6, cols=40)

            native, pure = make(), make()
            pure._native = None
            lines = b"".join(b"line %d\\r\\n" % n for n in range(40))
            data = lines + b"\\x1b[1mbold\\x1b[0m"
            for term in (native, pure):
                term.feed(data[:100])
                term.feed(data[100:])
            counters = accelerator.counters()
            status = accelerator.status()
            print(json.dumps({
                "active": status.active,
                "requested": status.requested,
                "resolved": status.resolved,
                "library": status.library,
                "counters_active": counters.active,
                "calls": counters.native_calls,
                "applied": counters.bytes_applied,
                "attached": native._eng is not None,
                "pure_attached": pure._eng is not None,
                "same": native.frame.lines == pure.frame.lines
                and native.frame.cursor == pure.frame.cursor,
            }))
            """
        )
    )
    assert out["active"] is True
    assert out["requested"] == "auto"
    assert out["resolved"] is True
    assert out["counters_active"] is True
    assert str(out["library"]).endswith(".so") or str(out["library"]).endswith(".pyd")
    assert out["attached"] is True
    assert out["pure_attached"] is False
    assert out["calls"] > 0
    assert out["applied"] > 0
    assert out["same"] is True


def test_python_mode_never_loads_the_engine() -> None:
    """LIBVT_IMPLEMENTATION=python keeps every terminal pure and loads nothing."""
    out = report(
        run_child(
            """
            import json, sys
            import libvt
            from libvt.contrib import accelerator
            term = libvt.Terminal(rows=3, cols=10)
            term.feed(b"hello")
            status = accelerator.status()
            print(json.dumps({
                "loaded": sorted(
                    {"libvt_native", "libvt._vtengine", "libvt.contrib._native_engine"}
                    & set(sys.modules)
                ),
                "status": [
                    status.requested,
                    status.active,
                    status.reason,
                    status.resolved,
                ],
                "counters_active": accelerator.counters().active,
                "engine": term._eng is not None,
            }))
            """,
            implementation="python",
        )
    )
    assert out["loaded"] == []
    assert out["status"] == ["python", False, "LIBVT_IMPLEMENTATION=python", True]
    assert out["counters_active"] is False
    assert out["engine"] is False


def test_a_checkpoint_can_construct_the_first_terminal(tmp_path: Path) -> None:
    """Loading a file leaves selection lazy. Resuming makes the same choice as init."""
    import libvt

    path = tmp_path / "first.vtc"
    libvt.Terminal(rows=3, cols=10).checkpoint().save(path)
    implementation = "native" if CPYTHON and HAS_ENGINE else "python"
    code = f"""
        import json
        from libvt import Terminal
        from libvt.contrib import accelerator
        from libvt.recording import Checkpoint

        saved = Checkpoint.load({str(path)!r})
        before = accelerator.status().reason
        term = Terminal.resume(saved)
        term.feed(b"ready")
        status = accelerator.status()
        print(json.dumps({{
            "before": before,
            "requested": status.requested,
            "active": status.active,
            "line": term.frame.lines[0],
            "bytes": accelerator.counters().bytes_applied,
        }}))
    """
    out = report(run_child(code, implementation=implementation))
    assert out["before"] == "not yet resolved"
    assert out["requested"] == implementation
    assert out["active"] == (implementation == "native")
    assert out["line"] == "ready"
    assert out["bytes"] == (5 if implementation == "native" else 0)

    bad = run_child(code, implementation="fast")
    assert bad.returncode != 0
    assert "ValueError: LIBVT_IMPLEMENTATION" in bad.stderr


@pytest.mark.skipif(not CPYTHON, reason="Only CPython discovers the engine")
@pytest.mark.parametrize("mode", ["auto", "native"])
def test_discovery_failure_obeys_the_requested_implementation(mode: str) -> None:
    """A finder may reject the optional package before its import starts."""
    result = report(
        run_child(
            """
            import json, sys
            import libvt
            from libvt.contrib import accelerator

            class Finder:
                def find_spec(self, fullname, path, target=None):
                    if fullname in {"libvt._vtengine", "libvt_native"}:
                        raise ModuleNotFoundError("native packages disabled")
                    return None

            sys.meta_path.insert(0, Finder())
            try:
                term = libvt.Terminal(rows=1, cols=8)
                term.feed(b"hello")
                outcome = term.frame.text
            except RuntimeError as error:
                outcome = type(error).__name__
            status = accelerator.status()
            print(json.dumps({
                "outcome": outcome, "active": status.active, "reason": status.reason,
            }))
            """,
            implementation=mode,
        )
    )
    assert result["outcome"] == ("hello" if mode == "auto" else "NativeAdmissionError")
    assert result["active"] is False
    assert "native packages disabled" in result["reason"]


def test_an_unknown_value_raises_at_the_first_terminal() -> None:
    """A typo in LIBVT_IMPLEMENTATION is an error, not a silent fallback."""
    out = report(
        run_child(
            """
            import json
            import libvt
            from libvt.contrib import accelerator
            try:
                libvt.Terminal()
            except ValueError as error:
                message = str(error)
            else:
                message = ""
            print(json.dumps({
                "message": message,
                "resolved": accelerator.status().reason,
            }))
            """,
            implementation="fast",
        )
    )
    assert "auto, python or native" in str(out["message"])
    assert out["resolved"] == "not yet resolved"


STUBS = {
    "missing": ("not installed", None),
    "abi": ("ABI mismatch", "abi"),
    "kat": ("known-answer", "kat"),
    "cpu": ("CPU", "cpu"),
    "import-error": ("does not import", "import-error"),
}

STUB_INIT = """
from __future__ import annotations
{body}
"""

STUB_ENGINE = """
from libvt.contrib import _native_engine

ABI = {abi}
COW, COPY = 1, 2


def abi_version():
    return ABI


def set_unicode(index, blocks):
    return None


def bind(*args):
    return True


def global_counters(reset=False):
    return {{}}


class Engine:
    serial = 0

    def __init__(self, rows, cols, strategy):
        pass

    def hist_clear(self):
        pass

    def load(self, *args):
        pass

    def feed(self, data):
        return 0

    def rows(self, *args):
        return []
"""


def write_stub(base: Path, kind: str) -> Path:
    """Write a stand-in ``libvt_native`` package of one failing kind under base."""
    package = base / "libvt_native"
    package.mkdir()
    if kind == "import-error":
        (package / "__init__.py").write_text("raise ImportError('stub refuses')\n")
        return base
    supported = "False" if kind == "cpu" else "True"
    (package / "__init__.py").write_text(
        STUB_INIT.format(body=f"def cpu_supported():\n    return {supported}\n")
    )
    abi = "1" if kind == "abi" else "_native_engine._ABI"
    (package / "_vtengine.py").write_text(STUB_ENGINE.format(abi=abi))
    return base


@pytest.mark.parametrize("kind", list(STUBS))
def test_auto_falls_back_silently_and_native_raises(kind: str, tmp_path: Path) -> None:
    """A missing, mismatched, failing or unsupported engine means pure or a raise."""
    expected, stub_kind = STUBS[kind]
    stub = write_stub(tmp_path, stub_kind) if stub_kind else None
    if not CPYTHON:
        expected = "has no native engine"
    code = """
        import json
        import libvt
        from libvt.contrib import accelerator
        try:
            term = libvt.Terminal(rows=3, cols=12)
            term.feed(b"hi there")
            raised = ""
            lines = list(term.frame.lines)
        except Exception as error:
            raised = type(error).__name__ + ": " + str(error)
            lines = []
        status = accelerator.status()
        print(json.dumps({
            "raised": raised,
            "lines": lines,
            "active": status.active,
            "reason": status.reason,
            "requested": status.requested,
            "counters_active": accelerator.counters().active,
        }))
    """
    auto = report(run_child(code, stub=stub, blocked=stub is None))
    assert auto["raised"] == ""
    assert auto["lines"][0].startswith("hi there")
    assert auto["active"] is False
    assert expected in str(auto["reason"])
    assert auto["counters_active"] is False
    strict = report(
        run_child(code, implementation="native", stub=stub, blocked=stub is None)
    )
    assert str(strict["raised"]).startswith("NativeAdmissionError: ")
    assert "LIBVT_IMPLEMENTATION=native" in str(strict["raised"])
    assert expected in str(strict["raised"])
    assert strict["active"] is False
    assert expected in str(strict["reason"])


@pytest.mark.skipif(CPYTHON, reason="PyPy has no engine to load")
def test_native_is_strict_on_an_interpreter_without_an_engine() -> None:
    """On PyPy LIBVT_IMPLEMENTATION=native raises while auto and python stay pure."""
    code = """
        import json
        import libvt
        try:
            libvt.Terminal()
            raised = ""
        except RuntimeError as error:
            raised = str(error)
        print(json.dumps({"raised": raised}))
    """
    assert "no native engine" in str(
        report(run_child(code, implementation="native"))["raised"]
    )
    assert report(run_child(code, implementation="auto"))["raised"] == ""
    assert report(run_child(code, implementation="python"))["raised"] == ""


@needs_engine
@pytest.mark.skipif(not CPYTHON, reason="the engine serves CPython only")
def test_select_none_pins_one_terminal_while_another_keeps_the_engine() -> None:
    """A per-terminal restore beats the default engine, and select still overrides."""
    out = report(
        run_child(
            """
            import json
            import libvt
            from libvt.contrib import accelerator

            a, b = libvt.Terminal(rows=6, cols=40), libvt.Terminal(rows=6, cols=40)
            a.feed(b"one\\r\\n")
            b.feed(b"one\\r\\n")
            before = (a._eng is not None, b._eng is not None)
            accelerator.select(a, None, mode="engine")
            a.feed(b"x" * 100 + b"\\r\\n" * 9)
            b.feed(b"x" * 100 + b"\\r\\n" * 9)
            pinned = (a._eng is not None, b._eng is not None, a._native is None)
            c = libvt.Terminal(rows=6, cols=40)
            accelerator.select(c, None)  # passing None restores Python too
            c.feed(b"y")
            default_scanner = c._eng is None and c._native is None
            library = accelerator.status().library
            d = libvt.Terminal(rows=6, cols=40)
            accelerator.select(d, library, mode="engine")
            d.feed(b"z")
            override = d._eng is not None and d._native is not b._native
            print(json.dumps({
                "before": before, "pinned": pinned,
                "same": a.frame.lines == b.frame.lines,
                "default_scanner": default_scanner, "override": override,
            }))
            """
        )
    )
    assert out["before"] == [True, True]
    assert out["pinned"] == [False, True, True]
    assert out["same"] is True
    assert out["default_scanner"] is True
    assert out["override"] is True


@needs_engine
@pytest.mark.skipif(not CPYTHON, reason="the engine serves CPython only")
def test_clone_of_a_terminal_the_engine_serves_is_independent_and_pure() -> None:
    """Cloning hands the engine's viewport back first and copies what was fed."""
    out = report(
        run_child(
            """
            import json
            import libvt
            from libvt.contrib import accelerator
            from libvt.recording import clone

            term = libvt.Terminal(rows=3, cols=10)
            term.feed(b"abc\\r\\n\\x1b[1mB\\x1b[0m")
            served = accelerator.status().active and term._eng is not None
            copy = clone(term)
            copy.feed(b"Z")
            term.feed(b"Y")
            print(json.dumps({
                "served": served,
                "copy": copy.frame.lines[1],
                "term": term.frame.lines[1],
                "first": copy.frame.lines[0] == term.frame.lines[0] == "abc",
            }))
            """
        )
    )
    assert out == {"served": True, "copy": "BZ", "term": "BY", "first": True}


@needs_engine
@pytest.mark.skipif(not CPYTHON, reason="the engine serves CPython only")
def test_a_restore_inside_a_sequence_keeps_it_under_python_dash_o() -> None:
    """Bytes the engine held of an open sequence reach Python even with asserts off."""
    out = report(
        run_child(
            """
            import json
            import libvt
            from libvt.contrib import accelerator
            from libvt.testing import serialize_vt_snapshot as snapshot

            native = libvt.Terminal(rows=3, cols=20)
            pure = libvt.Terminal(rows=3, cols=20)
            pure._native = None
            for term in (native, pure):
                term.feed(b"ab\\x1b[3")
            held = accelerator.status().active and native._eng is not None
            accelerator.select(native, None, mode="engine")
            for term in (native, pure):
                term.feed(b"1mX\\x1b[0m")
            print(json.dumps({
                "held": held,
                "same": snapshot(native.frame) == snapshot(pure.frame),
                "styled": native.frame[0, 2].style.fg is not None,
            }))
            """,
            optimized=True,
        )
    )
    assert out == {"held": True, "same": True, "styled": True}


@needs_engine
@pytest.mark.skipif(not CPYTHON, reason="the engine serves CPython only")
def test_threads_constructing_together_admit_the_engine_once() -> None:
    """Two or more first constructions on different threads resolve one choice."""
    out = report(
        run_child(
            """
            import json, threading
            from libvt.contrib import _native_engine
            import libvt

            admitted = []
            original = _native_engine._verify

            def counting(path, strategy):
                admitted.append(threading.get_ident())
                return original(path, strategy)

            _native_engine._verify = counting
            gate = threading.Barrier(8)
            engines = []

            def work():
                gate.wait()
                term = libvt.Terminal(rows=4, cols=20)
                term.feed(b"abc\\r\\n")
                engines.append(term._eng is not None)

            threads = [threading.Thread(target=work) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            print(json.dumps({"admitted": len(admitted), "engines": engines}))
            """
        )
    )
    assert out["admitted"] == 1
    assert out["engines"] == [True] * 8


@needs_engine
def test_concurrent_unicode_installations_agree_on_one_table() -> None:
    """Only one of two distinct Unicode tables can become the process default."""
    out = report(
        run_child(
            """
            import array, json, threading
            from concurrent.futures import ThreadPoolExecutor
            try:
                from libvt import _vtengine
            except ImportError:
                from libvt_native import _vtengine

            # Use one block per page so both installations have time to start.
            index = array.array("H", range(0x1100))
            tables = [array.array("H", [width]) * 0x110000 for width in (1, 2)]
            gate = threading.Barrier(2, timeout=10)

            def install(table):
                gate.wait()
                try:
                    _vtengine.set_unicode(index, table)
                except ValueError:
                    return False
                return True

            with ThreadPoolExecutor(max_workers=2) as pool:
                accepted = list(pool.map(install, tables))
            print(json.dumps({"accepted": accepted}))
            """
        )
    )
    assert sorted(out["accepted"]) == [False, True]


@needs_engine
@pytest.mark.skipif(
    not sysconfig.get_config_var("Py_GIL_DISABLED"),
    reason="needs a free-threaded interpreter",
)
def test_the_engine_keeps_the_gil_off() -> None:
    """Loading the engine on a free-threaded build does not re-enable the GIL."""
    out = report(
        run_child(
            """
            import json, sys
            import libvt
            from libvt.contrib import accelerator
            term = libvt.Terminal(rows=4, cols=20)
            term.feed(b"abc\\r\\n")
            print(json.dumps({
                "gil": sys._is_gil_enabled(),
                "active": accelerator.status().active,
            }))
            """
        )
    )
    assert out["active"] is True
    assert out["gil"] is False
