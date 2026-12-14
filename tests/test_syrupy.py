"""Tests for the optional Syrupy snapshot extension and its pytest fixture."""

from __future__ import annotations

import collections.abc
import importlib
import os
import pathlib
import re
import subprocess
import sys
import typing as t

import pytest
from syrupy.data import Snapshot as SyrupySnapshot, SnapshotCollection

from libvt import Frame, Terminal
from libvt.contrib.syrupy import VtSnapshotExtension
from libvt.testing import serialize_vt_snapshot, vt_screen

_DROPPED_ENV = (
    "ANSI_COLORS_DISABLED",
    "BUILD_NUMBER",
    "CI",
    "NO_COLOR",
    "PYTEST_ADDOPTS",
    "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    "PYTEST_PLUGINS",
)


def _child_env(**extra: str) -> dict[str, str]:
    """Return an environment where a child pytest chooses its own colour."""
    env = {k: v for k, v in os.environ.items() if k not in _DROPPED_ENV}
    return env | extra


def _pytest_command(*args: str) -> list[str]:
    return [
        sys.executable,
        "-I",
        "-X",
        "utf8",
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
        *args,
    ]


def _run_pytest(
    cwd: pathlib.Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _pytest_command(*args),
        cwd=cwd,
        env=_child_env() if env is None else env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=30,
    )


def _run_in_terminal(
    argv: list[str], cwd: pathlib.Path, env: dict[str, str]
) -> tuple[int, str]:
    """Run a command on a pseudo-terminal and return its exit code and output."""
    assert sys.platform != "win32", "POSIX only"
    import pty

    master_fd, slave_fd = pty.openpty()
    try:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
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
    return proc.wait(timeout=30), b"".join(chunks).decode("utf-8", errors="replace")


def _terminal(data: bytes, *, rows: int = 1, cols: int = 4) -> Terminal:
    term = Terminal(rows=rows, cols=cols)
    term.feed(data)
    return term


def _round_trip(
    ext: VtSnapshotExtension, name: str, data: str, folder: pathlib.Path
) -> str:
    """Write a snapshot file and read its text back, as a later run would."""
    path = str(folder / f"{name}.ambr")
    collection = SnapshotCollection(location=path)
    collection.add(SyrupySnapshot(name=name, data=data))
    ext.write_snapshot_collection(snapshot_collection=collection)
    saved = ext.read_snapshot_collection(path).get(name)
    assert saved is not None
    assert isinstance(saved.data, str)
    return saved.data


def test_extension_serializes_pane_objects_inside_containers() -> None:
    """An object that offers a screen is asked once and keeps its place in a list."""
    term = _terminal(b"Menu: [A]  B", cols=14)
    asked: collections.Counter[str] = collections.Counter()

    class Targeted:
        def __vt_target__(self) -> tuple[Frame, frozenset[str]]:
            asked["target"] += 1
            return term.frame, frozenset()

    class Captured:
        def capture_vt(self) -> Frame:
            asked["capture"] += 1
            return term.frame

    ext = VtSnapshotExtension()
    nested = ext.serialize({"pane": [Targeted(), {"tab": Captured()}]})
    assert asked == {"target": 1, "capture": 1}
    assert nested.count("│Menu: [A]  B  │") == 2
    assert nested.count("<terminal frame>") == 2

    # A pane compared directly is also captured once.
    ext.serialize(Captured())
    assert asked["capture"] == 2

    with pytest.raises(AttributeError):
        getattr(importlib.import_module("libvt.contrib.syrupy"), "_missing")  # noqa: B009


def test_configure_pathlike_and_unhashable_scrubbers() -> None:
    """Path-like scrubbers configure a class even when the object cannot be hashed."""

    class UnhashablePath(os.PathLike[str]):
        def __init__(self, path: str) -> None:
            self.path = path

        def __fspath__(self) -> str:
            return self.path

        def __eq__(self, other: object) -> bool:
            return isinstance(other, UnhashablePath) and self.path == other.path

    work = "/tmp/run[0]/c++"
    unhashable = UnhashablePath(work)
    with pytest.raises(TypeError, match="unhashable"):
        hash(unhashable)

    windows = pathlib.PureWindowsPath(r"C:\Temp\job")
    rules = [(unhashable, "<WORK>"), (windows, "<WTMP>")]
    configured = VtSnapshotExtension.configure(scrubbers=rules)
    assert VtSnapshotExtension.configure(
        scrubbers=[(UnhashablePath(work), "<WORK>")]
    ) is (
        VtSnapshotExtension.configure(
            scrubbers=[(pathlib.PurePosixPath(work), "<WORK>")]
        )
    )

    uri = "file:///C:/Temp/job"
    lines = [f"work={work}/run.log", "win=c:/Temp/job/a.log", f"uri={uri}/a.log"]
    term = Terminal(rows=3, cols=2 * max(map(len, lines)))
    term.feed_text("\r\n".join(lines))
    rendered = configured().serialize(term)
    assert rendered == serialize_vt_snapshot(term, scrubbers=rules)
    assert "│work=<WORK>/run.log" in rendered
    assert "│win=<WTMP>/a.log" in rendered
    assert f"│uri={uri}/a.log" in rendered
    explicit = configured().serialize(
        vt_screen(term, scrubbers=[(re.escape(uri), "<URI>")])
    )
    assert "│uri=<URI>/a.log" in explicit

    class EmptyPath:
        def __fspath__(self) -> str:
            return ""

    class BytesPath:
        def __fspath__(self) -> bytes:
            return b"/tmp/raw"

    with pytest.raises(ValueError, match="must not be empty"):
        VtSnapshotExtension.configure(scrubbers=[(EmptyPath(), "<TMP>")])
    with pytest.raises(TypeError, match="PathLike"):
        VtSnapshotExtension.configure(scrubbers=[(BytesPath(), "<TMP>")])  # ty: ignore[invalid-argument-type]
    with pytest.raises(TypeError, match="scrubber"):
        VtSnapshotExtension.configure(scrubbers=[(123, "<X>")])  # ty: ignore[invalid-argument-type]


@pytest.mark.integration
@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX terminal")
@pytest.mark.slow  # Load plugins in fresh pytest sessions.
def test_default_failure_output_keeps_column_summary_and_pty_colors(
    tmp_path: pathlib.Path,
) -> None:
    """A failed comparison names changed columns and styles, with colour on a tty."""
    (tmp_path / "test_full24.py").write_text(
        """
import os
import pytest
from libvt import Terminal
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
    original = _run_pytest(tmp_path, "--snapshot-update", "test_full24.py")
    assert original.returncode == 0, original.stdout + original.stderr

    changed = _child_env(TUI_FOOTER="v2", TUI_COLOR="31")
    plain = _run_pytest(tmp_path, "test_full24.py", env=changed)
    assert plain.returncode == 1, plain.stdout + plain.stderr
    assert "row 23 cols 9..10: '1' -> '2'" in plain.stdout
    assert "styles:" in plain.stdout

    code, shown = _run_in_terminal(_pytest_command("test_full24.py"), tmp_path, changed)
    assert code == 1
    assert "\x1b[48;5;" in shown
    assert "\x1b\x1b" not in shown


def _positional_matcher(data: object, path: t.Any, /) -> object:
    return "<masked>" if path and path[-1][0] == 1 else data


def _named_matcher(*, data: object, path: t.Any) -> object:
    return "<masked>" if path and path[-1][0] == 1 else data


@pytest.mark.parametrize(
    "matcher", [_positional_matcher, _named_matcher], ids=("positional", "named")
)
def test_nested_frame_sections_honor_amber_filters(
    matcher: collections.abc.Callable[..., object],
) -> None:
    """Excluded keys and matcher results never become frame sections."""
    ext = VtSnapshotExtension()

    def serialize(term: Terminal) -> str:
        return ext.serialize(
            (
                [{"a'b": vt_screen(term), "hidden": vt_screen(term)}],
                vt_screen(term),
            ),
            exclude=lambda prop, path: prop == "hidden",
            matcher=matcher,
        )

    expected = serialize(_terminal(b"LEFT", cols=5))
    received = serialize(_terminal(b"NEXT", cols=5))
    assert "hidden" not in received
    assert "<masked>" in received
    lines = list(ext.diff_lines(received, expected))
    assert "[#0][#0][\"a'b\"] row 0 cols 0..3: 'LEF' -> 'NEX'" in lines
    assert sum("│NEXT │" in line for line in lines) == 1


@pytest.mark.parametrize("kind", ["sections", "box", "custom-key"])
def test_opaque_snapshot_keeps_boxed_text_opaque(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A custom representation that contains a screen box is compared as plain text."""
    # Syrupy chooses its colours from the environment alone.
    monkeypatch.setenv("NO_COLOR", "1")

    class Verbatim:
        def __init__(self, text: str) -> None:
            self.text = text

        def __repr__(self) -> str:
            return self.text

    ext = VtSnapshotExtension()

    def render(term: Terminal) -> str:
        if kind == "sections":
            return ext.serialize({"pane": vt_screen(term)})
        return serialize_vt_snapshot(term)

    class Key:
        def __repr__(self) -> str:
            return "('logs', 1)"

    key = Key()
    if kind == "custom-key":
        # A key with no stable spelling cannot name a section.
        expected = ext.serialize({key: _terminal(b"LEFT")})
        received = ext.serialize({key: _terminal(b"NEXT")})
    else:
        expected = ext.serialize(Verbatim(render(_terminal(b"LEFT"))))
        received = ext.serialize(Verbatim(render(_terminal(b"NEXT"))))

    lines = list(ext.diff_lines(received, expected))
    assert any("│NEXT│" in line for line in lines)
    assert not any("row 0 cols" in line for line in lines)
    assert not any("│^ ^ │" in line for line in lines)


@pytest.mark.parametrize(
    ("key", "label"),
    [
        (1.5, "1.5"),
        (("logs", (True, -2.25)), "('logs', (True, -2.25))"),
        (b"ops", "b'ops'"),
        (frozenset({1, 2}), "frozenset({1, 2})"),
        (True, "True"),
    ],
    ids=("float", "tuple", "bytes", "frozenset", "bool"),
)
def test_saved_nested_frame_keys_preserve_types(
    key: collections.abc.Hashable,
    label: str,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A typed key and a string spelled like it stay separate saved screens."""
    monkeypatch.setenv("NO_COLOR", "1")
    ext = VtSnapshotExtension()
    old, new = _terminal(b"LEFT"), _terminal(b"NEXT")
    saved = _round_trip(
        ext,
        "panes",
        ext.serialize(
            {
                "panes": [
                    None,
                    {key: old, label: new, "note": serialize_vt_snapshot(old)},
                ]
            }
        ),
        tmp_path,
    )
    received = ext.serialize(
        {
            "panes": [
                None,
                {"note": serialize_vt_snapshot(new), label: old, key: new},
            ]
        }
    )

    lines = list(ext.diff_lines(received, saved))

    assert f"[panes][#1][{label}] row 0 cols 0..3: 'LEF' -> 'NEX'" in lines
    assert f"[panes][#1][{label!r}] row 0 cols 0..3: 'NEX' -> 'LEF'" in lines
    assert lines.count("          │^ ^ │") == 2
    assert not any(line.startswith("[panes][#1][note] row") for line in lines)


@pytest.mark.parametrize("separator", ["\u2028", "\u2029"], ids=("LS", "PS"))
def test_saved_nested_frame_preserves_unicode_row_width(
    separator: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A line or paragraph separator stays one display column in a saved screen."""
    monkeypatch.setenv("NO_COLOR", "1")
    ext = VtSnapshotExtension()
    old = Terminal(rows=1, cols=6)
    old.feed_text(f"A{separator}X")
    new = Terminal(rows=1, cols=6)
    new.feed_text(f"A{separator}Y")
    saved = _round_trip(ext, "pane", ext.serialize({"pane": old}), tmp_path)

    lines = list(ext.diff_lines(ext.serialize({"pane": new}), saved))
    assert "[pane] row 0 cols 2..3: 'X' -> 'Y'" in lines
    assert "      │  ^   │" in lines


@pytest.mark.integration
@pytest.mark.parametrize("modules", [False, True], ids=["entry-points", "modules"])
@pytest.mark.slow  # Load plugins in fresh pytest sessions.
def test_syrupy_snapshot_marker_updates_terminal_only_fixture(
    modules: bool, tmp_path: pathlib.Path
) -> None:
    """An update filtered by the marker rewrites each test using a screen snapshot."""
    env = _child_env(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    args = ["-q"]
    if modules:
        (tmp_path / "conftest.py").write_text(
            "pytest_plugins = ['syrupy', 'libvt.contrib.pytest', "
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
    # A project fixture of the same name is not a terminal snapshot.
    (tmp_path / "test_project.py").write_text(
        "import pytest\n"
        "@pytest.fixture\n"
        "def vt_snapshot():\n"
        "    return 'local'\n"
        "def test_local(vt_snapshot):\n"
        "    assert vt_snapshot == 'local'\n",
        encoding="utf-8",
    )
    # A wrapper around the plugin fixture, and an alias of it, are snapshots.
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

    original = _run_pytest(tmp_path, *args, "--snapshot-update", env=env)
    assert original.returncode == 0, original.stdout + original.stderr
    case.write_text(first.replace("RIGHT", "UPDATED"), encoding="utf-8")
    direct = _run_pytest(tmp_path, *args, "-k", "test_receipt", env=env)
    assert direct.returncode == 1
    assert "UPDATED" in direct.stdout
    filtered = _run_pytest(
        tmp_path, *args, "-m", "syrupy_snapshot", "--snapshot-update", env=env
    )
    assert filtered.returncode == 0, filtered.stdout
    assert "4 passed, 1 deselected" in filtered.stdout, filtered.stdout
    final = _run_pytest(tmp_path, *args, env=env)
    assert final.returncode == 0, final.stdout
    assert "5 passed" in final.stdout, final.stdout


@pytest.mark.integration
@pytest.mark.slow  # Load plugins in fresh pytest sessions.
def test_vt_snapshot_fixture_loads_only_when_syrupy_is_installed(
    tmp_path: pathlib.Path,
) -> None:
    """The fixture is listed with Syrupy active and skips when Syrupy is disabled."""

    def fixtures(*args: str) -> list[str]:
        shown = _run_pytest(tmp_path, *args, "--fixtures")
        assert shown.returncode in (0, 5), shown.stdout + shown.stderr
        return [line.split()[0] for line in shown.stdout.splitlines() if line]

    active = fixtures("-p", "syrupy")
    assert "vt_snapshot" in active
    assert "vt_terminal" in active
    inactive = fixtures("-p", "no:syrupy")
    assert "vt_snapshot" not in inactive
    assert "vt_terminal" in inactive

    (tmp_path / "test_explicit_import_skip.py").write_text(
        "from libvt.contrib.syrupy import vt_snapshot\n"
        "def test_explicit_skip(vt_snapshot):\n"
        "    assert vt_snapshot is not None\n",
        encoding="utf-8",
    )
    disabled = _run_pytest(tmp_path, "-p", "no:syrupy", "test_explicit_import_skip.py")
    assert disabled.returncode == 0, disabled.stdout + disabled.stderr
    assert "1 skipped" in disabled.stdout
