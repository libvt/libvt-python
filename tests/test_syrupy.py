"""Tests for ``libvt.contrib.syrupy`` ``.ambr`` extension and conditional hook."""

from __future__ import annotations

import collections.abc
import doctest
import importlib.metadata
import importlib.util
import os
import pathlib
import re
import subprocess
import sys

import pytest
from syrupy.data import Snapshot as SyrupySnapshot, SnapshotCollection
from syrupy.extensions.amber import AmberSnapshotExtension

from libvt.contrib.syrupy import (
    VtSnapshotExtension,
    get_vt_snapshot_extension,
)
from libvt.terminal import Snapshot, Terminal
from libvt.testing import format_vt_diff_lines, serialize_vt_snapshot, vt_screen


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    paths = [str(pathlib.Path(__file__).resolve().parents[1] / "src")]
    spec = importlib.util.find_spec("syrupy")
    if spec is not None and spec.submodule_search_locations:
        syr_pkg = pathlib.Path(next(iter(spec.submodule_search_locations))).resolve()
        paths.append(str(syr_pkg.parent))
    existing = env.get("PYTHONPATH", "")
    if existing:
        paths.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("NO_COLOR", None)
    env.pop("ANSI_COLORS_DISABLED", None)
    env.pop("CI", None)
    env.pop("BUILD_NUMBER", None)
    return env


def _run_in_pty(argv: list[str], env: dict[str, str]) -> tuple[int, str]:
    if sys.platform == "win32":
        pytest.skip("POSIX pty.openpty() required")

    import pty

    master_fd, slave_fd = pty.openpty()
    try:
        proc = subprocess.Popen(
            argv,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            close_fds=True,
        )
    finally:
        os.close(slave_fd)

    chunks: list[bytes] = []
    try:
        while True:
            try:
                data = os.read(master_fd, 4096)
            except OSError:
                break
            if not data:
                break
            chunks.append(data)
    finally:
        os.close(master_fd)
    rc = proc.wait(timeout=30)
    return rc, b"".join(chunks).decode("utf-8", errors="replace")


def test_lazy_import_boundary_with_and_without_syrupy() -> None:
    """``import libvt.contrib.syrupy`` stays cold and exports only ``syrupy`` APIs."""
    repo_src = str(pathlib.Path(__file__).resolve().parents[1] / "src")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = repo_src
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    with_syrupy = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, libvt, libvt.contrib.syrupy as s; "
                "assert 'syrupy' not in sys.modules; "
                "assert 'libvt._ucd' not in sys.modules; "
                "assert 'libvt.testing' not in sys.modules; "
                "assert 'VtSnapshotExtension' in dir(s); "
                "assert not hasattr(s, 'vt_screen')"
            ),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert with_syrupy.returncode == 0

    without_syrupy = subprocess.run(
        [
            sys.executable,
            "-S",
            "-c",
            (
                f"import sys; sys.path.insert(0, {repo_src!r})\n"
                "import libvt, libvt.contrib.syrupy as s\n"
                "from libvt.terminal import Terminal\n"
                "from libvt.testing import serialize_vt_snapshot\n"
                "assert 'VtSnapshotExtension' not in dir(s)\n"
                "t = Terminal(rows=2, cols=8)\n"
                "t.feed(b'OK')\n"
                "assert '│OK      │' in serialize_vt_snapshot(t)\n"
            ),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert without_syrupy.returncode == 0

    meta = importlib.metadata.metadata("libvt")
    extras = set(meta.get_all("Provides-Extra") or [])
    assert {"pytest", "syrupy"} <= extras
    unconditional_deps = [
        req for req in (meta.get_all("Requires-Dist") or []) if "extra ==" not in req
    ]
    assert unconditional_deps == []


def test_configure_lru_cache_and_nested_containers() -> None:
    """``VtSnapshotExtension.configure()`` memoizes subclasses and serializes dicts."""
    ext_cls = get_vt_snapshot_extension()
    assert ext_cls is VtSnapshotExtension
    c1 = ext_cls.configure(scrubbers=[(r"pid=\d+", "pid=<PID>")])
    c2 = ext_cls.configure(scrubbers=[(r"pid=\d+", "pid=<PID>")])
    assert c1 is c2
    assert c1.configure(scrubbers=())._scrubbers == ()

    class _UnhashablePathLike:
        __hash__ = None  # type: ignore[assignment]

        def __init__(self, raw: str) -> None:
            self._raw = raw

        def __fspath__(self) -> str:
            return self._raw

    p_dir = pathlib.PurePosixPath("/tmp/work[0]/c++")
    cp1 = ext_cls.configure(scrubbers=[(p_dir, "<WORK>")])
    cp2 = ext_cls.configure(
        scrubbers=[(_UnhashablePathLike("/tmp/work[0]/c++"), "<WORK>")]
    )
    assert cp1 is cp2
    t_path = Terminal(rows=1, cols=32)
    t_path.feed_str("log=/tmp/work[0]/c++/run.log")
    assert "│log=<WORK>/run.log" in cp1().serialize(t_path)

    class _EmptyPath:
        def __fspath__(self) -> str:
            return ""

    with pytest.raises(ValueError, match="must not be empty"):
        ext_cls.configure(scrubbers=[(_EmptyPath(), "<TMP>")])

    t_prev = Terminal(rows=2, cols=14)
    t_prev.feed(b"Menu: [A]  B")
    t_next = Terminal(rows=2, cols=14)
    t_next.feed(b"Menu:  A  [B]")

    class _SnapHolder:
        def __init__(self, snap: Snapshot) -> None:
            self._snap = snap

        def __vt_target__(self) -> tuple[Snapshot, frozenset[str]]:
            return self._snap, frozenset()

    holder = _SnapHolder(t_prev.snapshot())
    inst = c1()
    nested = inst.serialize({"pane": [vt_screen(t_next), (holder, "raw")]})
    assert "Menu:  A  [B]" in nested
    assert "Menu: [A]  B" in nested

    with pytest.raises(AttributeError):
        _ = __import__("libvt.contrib.syrupy", fromlist=["_missing"])._missing


def test_configure_pathlike_and_unhashable_scrubbers(
    tmp_path: pathlib.Path,
) -> None:
    """``VtSnapshotExtension.configure()`` normalizes ``PathLike`` scrubbers."""

    class _UnhashablePath(os.PathLike[str]):
        def __init__(self, path: str) -> None:
            self.path = path

        def __fspath__(self) -> str:
            return self.path

        def __eq__(self, other: object) -> bool:
            return isinstance(other, _UnhashablePath) and self.path == other.path

    work_dir = tmp_path / "run[0]" / "c++"
    unhashable = _UnhashablePath(os.fspath(work_dir))
    with pytest.raises(TypeError, match="unhashable"):
        hash(unhashable)

    win_tmp = pathlib.PureWindowsPath(r"C:\Temp\job")
    scrubbers = [(unhashable, "<WORK>"), (win_tmp, "<WTMP>")]
    ext_a = VtSnapshotExtension.configure(scrubbers=scrubbers)
    ext_b = VtSnapshotExtension.configure(
        scrubbers=[
            (_UnhashablePath(os.fspath(work_dir)), "<WORK>"),
            (pathlib.PureWindowsPath(r"c:\Temp\job"), "<WTMP>"),
        ],
    )
    assert ext_a is ext_b
    assert ext_a.configure() is ext_a
    assert (
        VtSnapshotExtension.configure(
            scrubbers=[
                (unhashable, "<WORK>"),
                (pathlib.PureWindowsPath(r"C:\temp\job"), "<WTMP>"),
            ]
        )
        is not ext_a
    )

    uri = "file:///C:/Temp/job"
    lines = [f"work={work_dir}/run.log", "win=c:/Temp/job/a.log", f"uri={uri}/a.log"]
    term = Terminal(rows=3, cols=2 * max(map(len, lines)))
    term.feed_str("\r\n".join(lines))
    rendered = ext_a().serialize(term)
    assert rendered == serialize_vt_snapshot(term, scrubbers=scrubbers)
    assert "│work=<WORK>/run.log" in rendered
    assert "│win=<WTMP>/a.log" in rendered
    assert f"│uri={uri}/a.log" in rendered
    explicit = ext_a().serialize(vt_screen(term, scrubbers=[(re.escape(uri), "<URI>")]))
    assert "│uri=<URI>/a.log" in explicit


def test_configure_scrubber_pattern_validation() -> None:
    """Reject invalid scrubbers before looking up the configured extension."""

    class _EmptyPath:
        def __fspath__(self) -> str:
            return ""

    class _BytesPath:
        def __fspath__(self) -> bytes:
            return b"/tmp/raw"

    with pytest.raises(ValueError, match="must not be empty"):
        VtSnapshotExtension.configure(scrubbers=[(_EmptyPath(), "<TMP>")])
    with pytest.raises(TypeError, match="PathLike"):
        VtSnapshotExtension.configure(scrubbers=[(_BytesPath(), "<TMP>")])  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="scrubber"):
        VtSnapshotExtension.configure(scrubbers=[(123, "<X>")])  # ty: ignore[invalid-argument-type]


def test_syrupy_serializes_diff_against_prepared_baseline() -> None:
    """Use a prepared single-frame baseline through the syrupy entry point."""
    term = Terminal(rows=1, cols=10)
    term.feed(b"PENDING")
    baseline = vt_screen(term.committed, include_styles=False)
    term.feed(b"\r\x1b[2KAPPROVED")
    rendered = VtSnapshotExtension().serialize(vt_screen(term, diff=baseline))
    assert "- │PENDING   │" in rendered
    assert "+ │APPROVED  │" in rendered


def test_default_pytest_truncation_pty_colors_and_ci_carets(
    tmp_path: pathlib.Path,
) -> None:
    """Plain ``pytest``, PTY 256-color, and CI pipe all show exact column diffs."""
    test_file = tmp_path / "test_full24.py"
    test_file.write_text(
        """
import os
import pytest
from libvt.terminal import Terminal
from libvt.contrib.syrupy import VtSnapshotExtension

@pytest.fixture
def local_vt_snapshot(snapshot):
    return snapshot.use_extension(VtSnapshotExtension)

def test_24_row_tui(local_vt_snapshot):
    term = Terminal(rows=24, cols=80)
    footer = os.environ.get("TUI_FOOTER", "v1")
    color = os.environ.get("TUI_COLOR", "32")
    term.feed(f"\\x1b[?1049h\\x1b[H\\x1b[1;{color}mHEADER\\x1b[0m".encode())
    term.feed(f"\\x1b[24;1Hfooter: {footer}".encode())
    assert term == local_vt_snapshot
""".lstrip(),
        encoding="utf-8",
    )
    env = _child_env()
    upd = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "syrupy",
            "--snapshot-update",
            str(test_file),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert upd.returncode == 0, upd.stdout + upd.stderr

    bad_env = {**env, "TUI_FOOTER": "v2", "TUI_COLOR": "31"}
    fail_default = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "syrupy", str(test_file)],
        env=bad_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert fail_default.returncode == 1
    assert "row 23 cols 9..10: '1' -> '2'" in fail_default.stdout
    assert "styles:" in fail_default.stdout

    fail_vv = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "syrupy", "-vv", str(test_file)],
        env=bad_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert fail_vv.returncode == 1
    assert "│         ^" in fail_vv.stdout

    if sys.platform != "win32":
        rc_pty, out_pty = _run_in_pty(
            [sys.executable, "-m", "pytest", "-p", "syrupy", str(test_file)],
            bad_env,
        )
        assert rc_pty == 1
        assert "\x1b[48;5;" in out_pty
        assert "\x1b\x1b" not in out_pty

    assert len(format_vt_diff_lines("a", "b")) >= 2


def test_step_diff_and_pane_duck_typing_in_syrupy(
    tmp_path: pathlib.Path,
) -> None:
    """``VtSnapshotExtension`` supports ``diff=`` steps and duck-typed panes."""
    test_file = tmp_path / "test_step_and_pane.py"
    test_file.write_text(
        """
import os
import pytest
from libvt.contrib.syrupy import VtSnapshotExtension
from libvt.contrib.tmux.capture import decode_tmux_capture

@pytest.fixture
def s_vt(snapshot):
    return snapshot.use_extension(VtSnapshotExtension)

class FakeLibtmuxPane:
    def __init__(self):
        self.calls = 0
    def capture_vt(self):
        self.calls += 1
        footer = os.environ.get("PANE_FOOTER", "PANE_ROW_1")
        return decode_tmux_capture(["PANE_ROW_0", footer], rows=2, cols=12)

def test_incremental_diff_and_single_capture(vt_terminal, s_vt):
    vt_terminal.resize(rows=3, cols=14)
    vt_terminal.feed(b"Menu: [A]  B")
    assert vt_terminal == s_vt(name="step1")
    vt_terminal.feed(b"\\rMenu:  A  [B]")
    assert vt_terminal == s_vt(name="step2", diff="step1")
    pane = FakeLibtmuxPane()
    assert pane == s_vt(name="pane_duck")
    assert pane.calls == 1
""".lstrip(),
        encoding="utf-8",
    )
    env = _child_env()
    upd = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "syrupy",
            "--snapshot-update",
            str(test_file),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert upd.returncode == 0, upd.stdout + upd.stderr
    ok = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "syrupy", str(test_file)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr
    changed = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "syrupy", str(test_file)],
        env={**env, "PANE_FOOTER": "PANE_ROW_2"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert changed.returncode == 1, changed.stdout + changed.stderr
    assert "pane_duck" in changed.stdout
    assert "row 1 cols 9..10: '1' -> '2'" in changed.stdout


def test_vt_snapshot_extension_docstring_examples_execute() -> None:
    """Run ``Examples`` doctests on ``VtSnapshotExtension`` with explicit imports."""
    flags = doctest.ELLIPSIS | doctest.NORMALIZE_WHITESPACE
    finder = doctest.DocTestFinder()
    runner = doctest.DocTestRunner(optionflags=flags)
    executed = 0
    for test in finder.find(VtSnapshotExtension, name="VtSnapshotExtension", globs={}):
        if not test.examples:
            continue
        result = runner.run(test)
        assert result.failed == 0
        executed += 1
    assert executed >= 4


def test_vt_snapshot_conditional_pytest11_and_isolation(
    tmp_path: pathlib.Path,
) -> None:
    """``libvt_syrupy`` registers ``vt_snapshot`` iff ``syrupy`` is active."""
    env = _child_env()

    active_fx = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "syrupy", "--fixtures", str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert active_fx.returncode in (0, 5), active_fx.stdout + active_fx.stderr
    assert any(ln.startswith("vt_snapshot ") for ln in active_fx.stdout.splitlines())
    assert any(ln.startswith("vt_terminal ") for ln in active_fx.stdout.splitlines())

    inactive_fx = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:syrupy",
            "--fixtures",
            str(tmp_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert inactive_fx.returncode in (0, 5), inactive_fx.stdout + inactive_fx.stderr
    assert not any(
        ln.startswith("vt_snapshot ") for ln in inactive_fx.stdout.splitlines()
    )
    assert any(ln.startswith("vt_terminal ") for ln in inactive_fx.stdout.splitlines())

    test_file = tmp_path / "test_vt_snapshot_plugin.py"
    test_file.write_text(
        """
import os
from libvt.testing import vt_screen

def test_auto_fixture(vt_factory, vt_snapshot):
    term = vt_factory(rows=2, cols=16)
    status = os.environ.get("STATUS_WORD", "PASS")
    term.feed(f"\\x1b[1;32mpid=412  {status}\\x1b[0m".encode())
    assert vt_screen(term, scrubbers=[(r"pid=\\d+", "pid=<PID>")]) == vt_snapshot
""".lstrip(),
        encoding="utf-8",
    )
    upd = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "syrupy",
            "--snapshot-update",
            str(test_file),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert upd.returncode == 0, upd.stdout + upd.stderr

    ok = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "syrupy", str(test_file)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert ok.returncode == 0, ok.stdout + ok.stderr

    mismatch = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "syrupy", str(test_file)],
        env={**env, "STATUS_WORD": "FAIL"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert mismatch.returncode == 1
    assert "row 0 cols 11..15: 'PASS' -> 'FAIL'" in mismatch.stdout

    explicit_file = tmp_path / "test_explicit_import_skip.py"
    explicit_file.write_text(
        """
from libvt.contrib.syrupy import vt_snapshot

def test_explicit_skip(vt_snapshot):
    assert vt_snapshot is not None
""".lstrip(),
        encoding="utf-8",
    )
    disabled = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:syrupy", str(explicit_file)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert disabled.returncode == 0, disabled.stdout + disabled.stderr
    assert "1 skipped" in disabled.stdout


@pytest.mark.parametrize("modules", [False, True], ids=["entry-points", "modules"])
def test_snapshot_marker_updates_terminal_only_fixture(
    modules: bool, tmp_path: pathlib.Path
) -> None:
    """A filtered downstream update selects both Syrupy and terminal fixtures."""
    pytest.importorskip("syrupy")
    env = _child_env()
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    args = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    if modules:
        (tmp_path / "conftest.py").write_text(
            "pytest_plugins = ['syrupy', 'libvt.pytest_plugin', "
            "'libvt.contrib.syrupy']\n",
            encoding="utf-8",
        )
    else:
        args.extend(["-p", "syrupy", "-p", "libvt", "-p", "libvt_syrupy"])
    case = tmp_path / "test_receipt.py"
    first = (
        "from libvt import Terminal\n"
        "from libvt.testing import vt_screen\n"
        "def test_receipt(vt_snapshot):\n"
        "    t = Terminal(rows=1, cols=8)\n"
        "    t.feed(b'RIGHT')\n"
        "    assert vt_screen(t) == vt_snapshot\n"
        "def test_control(snapshot):\n"
        "    assert 'control' == snapshot\n"
    )
    case.write_text(first, encoding="utf-8")

    def run(*options: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*args, *options],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=30,
        )

    original = run("--snapshot-update")
    assert original.returncode == 0, original.stdout + original.stderr
    case.write_text(first.replace("RIGHT", "UPDATED"), encoding="utf-8")
    direct = run("-k", "test_receipt")
    assert direct.returncode == 1 and "UPDATED" in direct.stdout
    filtered = run("-m", "syrupy_snapshot", "--snapshot-update")
    assert filtered.returncode == 0 and "2 passed" in filtered.stdout, filtered.stdout
    final = run()
    assert final.returncode == 0 and "2 passed" in final.stdout, final.stdout


def test_snapshot_marker_follows_the_effective_fixture(tmp_path: pathlib.Path) -> None:
    """A local override can replace or delegate to the plugin's fixture."""
    (tmp_path / "test_project.py").write_text(
        "import pytest\n"
        "@pytest.fixture\n"
        "def vt_snapshot():\n"
        "    return 'local'\n"
        "def test_local(vt_snapshot):\n"
        "    assert vt_snapshot == 'local'\n",
        encoding="utf-8",
    )
    (tmp_path / "test_indirect.py").write_text(
        "import pytest\n"
        "from libvt import Terminal\n"
        "from libvt.contrib.syrupy import vt_snapshot as golden\n"
        "@pytest.fixture\n"
        "def vt_snapshot(vt_snapshot):\n"
        "    return vt_snapshot\n"
        "def test_wrapped(vt_snapshot):\n"
        "    assert Terminal(rows=1, cols=2) == vt_snapshot\n"
        "def test_alias(golden):\n"
        "    assert Terminal(rows=1, cols=2) == golden\n",
        encoding="utf-8",
    )
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "syrupy",
            "-p",
            "libvt_syrupy",
            "-m",
            "syrupy_snapshot",
            "--snapshot-update",
        ],
        cwd=tmp_path,
        env=_child_env() | {"PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert "2 passed, 1 deselected" in run.stdout
    assert "test_wrapped" in next(tmp_path.rglob("*.ambr")).read_text(encoding="utf-8")


def test_vt_snapshot_extension_amber_container_diffs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``VtSnapshotExtension.diff_lines`` pairs ``.ambr`` ``dict``/``list`` boxes."""
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    ext = VtSnapshotExtension()
    t_old = Terminal(rows=3, cols=24)
    t_old.feed(
        b"\x1b[32mCloning into alpha...\x1b[0m\r\nReceiving: 12%\r\nSyncing [0/2]"
    )
    t_new = Terminal(rows=3, cols=24)
    t_new.feed(
        b"\x1b[32m+ Synced alpha\x1b[0m\r\n"
        b"\x1b[31mx Failed beta\x1b[0m\r\n"
        b"Summary: 2 repos"
    )

    lines = list(
        ext.diff_lines(
            ext.serialize({"step": vt_screen(t_new)}),
            ext.serialize({"step": vt_screen(t_old)}),
        )
    )
    expected_hdr = (
        "header: size=24x3 cursor=(2,13,vis=True) alt=False modes=[] -> "
        "size=24x3 cursor=(2,16,vis=True) alt=False modes=[]"
    )
    summaries = [
        expected_hdr,
        "row 0 cols 0..21: 'Cloning into alpha...' -> '+ Synced alpha       '",
        "row 1 cols 0..14: 'Receiving: 12%' -> 'x Failed beta '",
        "row 2 cols 1..16: 'yncing [0/2]   ' -> 'ummary: 2 repos'",
        "styles: r0[0..21]: fg=green -> r0[0..14]: fg=green, r1[0..13]: fg=red",
    ]
    assert lines[:5] == [f"[step] {summary}" for summary in summaries]
    r0_idx = lines.index("-     │Cloning into alpha...   │")
    assert lines[r0_idx : r0_idx + 9] == [
        "-     │Cloning into alpha...   │",
        "+     │+ Synced alpha          │",
        "      │^^^^^^^^^^^^^ ^^^^^^^   │",
        "-     │Receiving: 12%          │",
        "+     │x Failed beta           │",
        "      │^^^^ ^^^^^^^^^          │",
        "-     │Syncing [0/2]           │",
        "+     │Summary: 2 repos        │",
        "      │ ^^^^^^^^^^^^^^^        │",
    ]

    t_fixed = Terminal(rows=2, cols=10)
    t_fixed.feed(b"\x1b[32mREADY\x1b[0m\r\nok")
    t_sec_old = Terminal(rows=2, cols=10)
    t_sec_old.feed(b"\x1b[32mREADY\x1b[0m\r\nwait")
    t_sec_new = Terminal(rows=2, cols=10)
    t_sec_new.feed(b"\x1b[31mERROR\x1b[0m\r\ndone")

    multi_lines = list(
        ext.diff_lines(
            ext.serialize(
                {"first": vt_screen(t_fixed), "second": vt_screen(t_sec_new)}
            ),
            ext.serialize(
                {"first": vt_screen(t_fixed), "second": vt_screen(t_sec_old)}
            ),
        )
    )
    assert "[second] row 0 cols 0..5: 'READY' -> 'ERROR'" in multi_lines
    assert "[second] row 1 cols 0..4: 'wait' -> 'done'" in multi_lines
    assert "[second] styles: r0[0..5]: fg=green -> r0[0..5]: fg=red" in multi_lines

    base = Terminal(rows=2, cols=16)
    base.feed(b"[x] api   [ ] db\r\n1 selected")
    step1 = Terminal(rows=2, cols=16)
    step1.feed(b"[x] api   [x] db\r\n1 selected")
    step2 = Terminal(rows=2, cols=16)
    step2.feed(b"[ ] api   [x] db\r\n1 selected")

    dict_diff = list(
        ext.diff_lines(
            ext.serialize({"diff": vt_screen(step2, diff=base)}),
            ext.serialize({"diff": vt_screen(step1, diff=base)}),
        )
    )
    assert not any(
        "row " in ln and "^" in ln
        for ln in dict_diff
        if not ln.startswith(("  ", "- ", "+ "))
    )
    caret_plus = dict_diff.index("+       │ ^         ^    │")
    assert dict_diff[caret_plus + 1] == "        │1 selected      │"

    flipped = list(
        ext.diff_lines(
            ext.serialize(
                {
                    "step1": vt_screen(step1, diff=base),
                    "step2": vt_screen(t_sec_new),
                }
            ),
            ext.serialize(
                {
                    "step1": vt_screen(base, diff=base),
                    "step2": vt_screen(t_sec_old),
                }
            ),
        )
    )
    assert "[step2] row 0 cols 0..5: 'READY' -> 'ERROR'" in flipped
    assert "[step2] row 1 cols 0..4: 'wait' -> 'done'" in flipped
    assert "[step2] styles: r0[0..5]: fg=green -> r0[0..5]: fg=red" in flipped
    assert not any(ln.startswith("[step1] row ") for ln in flipped)

    list_diff = list(
        ext.diff_lines(
            ext.serialize([vt_screen(base), vt_screen(t_sec_new)]),
            ext.serialize([vt_screen(base), vt_screen(t_sec_old)]),
        )
    )
    assert "[#1] row 0 cols 0..5: 'READY' -> 'ERROR'" in list_diff
    assert "[#1] styles: r0[0..5]: fg=green -> r0[0..5]: fg=red" in list_diff


def test_vt_snapshot_extension_diffs_legacy_nested_values_as_text() -> None:
    """A nested string and VT view with identical rendered text share a line diff."""
    ext = VtSnapshotExtension()
    old = Terminal(rows=1, cols=4)
    old.feed(b"LEFT")
    new = Terminal(rows=1, cols=4)
    new.feed(b"NEXT")
    amber = AmberSnapshotExtension()
    expected = amber.serialize(
        {
            "node": {
                "note": serialize_vt_snapshot(old),
                "pane": serialize_vt_snapshot(old),
            }
        }
    )
    received = amber.serialize(
        {
            "node": {
                "note": serialize_vt_snapshot(new),
                "pane": serialize_vt_snapshot(new),
            }
        }
    )

    lines = list(ext.diff_lines(received, expected))

    assert not any("row 0 cols" in line or "│^ ^ │" in line for line in lines)
    assert sum("│LEFT│" in line for line in lines) == 2
    assert sum("│NEXT│" in line for line in lines) == 2


def test_saved_nested_frames_keep_key_paths_and_carets(tmp_path: pathlib.Path) -> None:
    """Stored section keys distinguish nested frames from equal strings."""
    ext = VtSnapshotExtension()
    old = Terminal(rows=1, cols=4)
    old.feed(b"LEFT")
    new = Terminal(rows=1, cols=4)
    new.feed(b"NEXT")
    before = ext.serialize(
        {"node": {"pane": vt_screen(old), "note": serialize_vt_snapshot(old)}}
    )
    after = ext.serialize(
        {"node": {"note": serialize_vt_snapshot(new), "pane": vt_screen(new)}}
    )
    path = str(tmp_path / "screens.ambr")
    collection = SnapshotCollection(location=path)
    collection.add(SyrupySnapshot(name="screens", data=before))
    ext.write_snapshot_collection(snapshot_collection=collection)
    saved = ext.read_snapshot_collection(path).get("screens")
    assert saved is not None and isinstance(saved.data, str)

    lines = list(ext.diff_lines(after, saved.data))

    assert "[node][pane] row 0 cols 0..3: 'LEF' -> 'NEX'" in lines
    assert "        │^ ^ │" in lines
    assert not any("[node][note] row" in line for line in lines)
    assert sum("│LEFT│" in line for line in lines) == 2
    assert sum("│NEXT│" in line for line in lines) == 2


def test_nested_frame_sections_honor_amber_filters() -> None:
    """Only included, unmodified screens become sections."""
    ext = VtSnapshotExtension()
    old = Terminal(rows=1, cols=5)
    old.feed(b"LEFT")
    new = Terminal(rows=1, cols=5)
    new.feed(b"NEXT")

    def serialize(term: Terminal) -> str:
        return ext.serialize(
            ([{"a'b": vt_screen(term), "hidden": vt_screen(term)}], vt_screen(term)),
            exclude=lambda prop, path: prop == "hidden",
            matcher=lambda data, path: (
                "<masked>" if path and path[-1][0] == 1 else data
            ),
        )

    expected, received = serialize(old), serialize(new)
    assert "hidden" not in received and "<masked>" in received
    lines = list(ext.diff_lines(received, expected))
    assert "[#0][#0][\"a'b\"] row 0 cols 0..3: 'LEF' -> 'NEX'" in lines
    assert sum("│NEXT │" in line for line in lines) == 1


@pytest.mark.parametrize("kind", ["sections", "box"])
def test_opaque_snapshot_keeps_boxed_text_opaque(kind: str) -> None:
    """A custom representation can contain a complete VT or section record."""

    class Verbatim:
        def __init__(self, text: str) -> None:
            self.text = text

        def __repr__(self) -> str:
            return self.text

    ext = VtSnapshotExtension()
    old = Terminal(rows=1, cols=4)
    old.feed(b"LEFT")
    new = Terminal(rows=1, cols=4)
    new.feed(b"NEXT")

    def render(term: Terminal) -> str:
        if kind == "sections":
            return ext.serialize({"pane": vt_screen(term)})
        return serialize_vt_snapshot(term)

    expected = ext.serialize(Verbatim(render(old)))
    received = ext.serialize(Verbatim(render(new)))

    lines = list(ext.diff_lines(received, expected))
    assert any("│NEXT│" in line for line in lines)
    assert not any("row 0 cols" in line for line in lines)
    assert not any("│^ ^ │" in line for line in lines)


def test_distinct_dictionary_key_types_get_independent_frame_diffs() -> None:
    """A boolean key and its string spelling identify different screens."""
    ext = VtSnapshotExtension()

    def frame(value: bytes) -> Terminal:
        term = Terminal(rows=1, cols=6)
        term.feed(value)
        return term

    old = ext.serialize({"True": frame(b"AA"), True: frame(b"BB")})
    new = ext.serialize({True: frame(b"DD"), "True": frame(b"CC")})

    lines = list(ext.diff_lines(new, old))
    assert "['True'] row 0 cols 0..2: 'AA' -> 'CC'" in lines
    assert "[True] row 0 cols 0..2: 'BB' -> 'DD'" in lines
    assert lines.count("      │^^    │") == 2


@pytest.mark.parametrize(
    ("key", "label"),
    [
        (1.5, "1.5"),
        (("logs", (True, -2.25)), "('logs', (True, -2.25))"),
        (b"ops", "b'ops'"),
        (frozenset({1, 2}), "frozenset({1, 2})"),
    ],
    ids=("float", "tuple", "bytes", "frozenset"),
)
def test_saved_nested_frame_keys_preserve_types(
    key: collections.abc.Hashable, label: str, tmp_path: pathlib.Path
) -> None:
    """Round-trip a typed key alongside a string with the same spelling."""
    ext = VtSnapshotExtension()
    old, new = Terminal(rows=1, cols=4), Terminal(rows=1, cols=4)
    old.feed(b"LEFT")
    new.feed(b"NEXT")
    path = str(tmp_path / "panes.ambr")
    collection = SnapshotCollection(location=path)
    collection.add(
        SyrupySnapshot(
            name="panes", data=ext.serialize({"panes": {key: old, label: new}})
        )
    )
    ext.write_snapshot_collection(snapshot_collection=collection)
    saved = ext.read_snapshot_collection(path).get("panes")
    assert saved is not None and isinstance(saved.data, str)

    lines = list(
        ext.diff_lines(ext.serialize({"panes": {label: old, key: new}}), saved.data)
    )

    assert f"[panes][{label}] row 0 cols 0..3: 'LEF' -> 'NEX'" in lines
    assert f"[panes][{label!r}] row 0 cols 0..3: 'NEX' -> 'LEF'" in lines
    assert lines.count("        │^ ^ │") == 2


def test_nested_frame_uses_amber_diff_for_custom_key() -> None:
    """An arbitrary key can have the same representation as a builtin key."""

    class Key:
        def __repr__(self) -> str:
            return "('logs', 1)"

    ext = VtSnapshotExtension()
    key = Key()
    old, new = Terminal(rows=1, cols=4), Terminal(rows=1, cols=4)
    old.feed(b"LEFT")
    new.feed(b"NEXT")
    reports = list(ext.diff_lines(ext.serialize({key: new}), ext.serialize({key: old})))

    assert any("│LEFT│" in line for line in reports)
    assert any("│NEXT│" in line for line in reports)
    assert not any("row 0 cols" in line or "│^ ^ │" in line for line in reports)


@pytest.mark.parametrize("separator", ["\u2028", "\u2029"], ids=("LS", "PS"))
def test_saved_nested_frame_preserves_unicode_row_width(
    separator: str, tmp_path: pathlib.Path
) -> None:
    """Amber round-trips a Unicode separator as a cell within the box."""
    ext = VtSnapshotExtension()
    old = Terminal(rows=1, cols=6)
    old.feed_str(f"A{separator}X")
    new = Terminal(rows=1, cols=6)
    new.feed_str(f"A{separator}Y")
    path = str(tmp_path / "pane.ambr")
    collection = SnapshotCollection(location=path)
    collection.add(SyrupySnapshot(name="pane", data=ext.serialize({"pane": old})))
    ext.write_snapshot_collection(snapshot_collection=collection)
    expected = ext.read_snapshot_collection(path).get("pane")
    assert expected is not None and isinstance(expected.data, str)

    lines = list(ext.diff_lines(ext.serialize({"pane": new}), expected.data))
    assert "[pane] row 0 cols 2..3: 'X' -> 'Y'" in lines
    assert "      │  ^   │" in lines
