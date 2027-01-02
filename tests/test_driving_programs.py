"""Recipes for full-screen programs and the fixtures they use."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import typing as t

import pytest

from libvt.recording import Recording
from tests._docs_codeblocks import parse_markdown_blocks

if t.TYPE_CHECKING:
    from collections.abc import Callable

    from libvt.contrib.pytest import AsyncProcessFactory, TmuxServer

ROOT = pathlib.Path(__file__).parents[1]
PAGE = ROOT / "docs" / "topics" / "full-screen-programs.md"
POSIX = sys.platform != "win32"


def test_the_page_skips_each_recipe_only_where_its_program_cannot_run() -> None:
    """The guards name the platform and, for fzf, the program."""
    lines = PAGE.read_text(encoding="utf-8").splitlines()
    guards = {}
    for block in parse_markdown_blocks(PAGE, ROOT):
        if block.language == "{doctest}":
            heading = next(
                line
                for line in reversed(lines[: block.start_line])
                if line.startswith("## ")
            )
            option, _, guard = block.body.splitlines()[0].partition(" ")
            assert option == ":skipif:", heading
            guards[heading] = guard
    assert len(guards) == 3
    for heading, guard in guards.items():
        assert eval(guard) is (  # the page's own skip guard
            not POSIX or ("fzf" in heading and shutil.which("fzf") is None)
        ), heading


def test_every_pytest_recipe_on_the_page_passes(tmp_path: pathlib.Path) -> None:
    """Each ``def test_`` block runs under pytest with the real fixtures."""
    snippets = [
        b
        for b in parse_markdown_blocks(PAGE, ROOT)
        if b.language == "python" and "def test_" in b.body
    ]
    assert {m for b in snippets for m in re.findall(r"def (test_\w+)", b.body)} == {
        "test_click",
        "test_async_click",
        "test_readline_prompt",
        "test_fzf_picks_a_line",
        "test_async_child",
        "test_shell_in_a_private_tmux",
    }
    for number, block in enumerate(snippets):
        (tmp_path / f"test_recipe_{number}.py").write_text(block.body, encoding="utf-8")
    done = run_pytest(tmp_path, "-rs", *sorted(p.name for p in tmp_path.glob("test_*")))
    assert done.returncode == 0, done.stdout + done.stderr
    skipped = re.findall(r"SKIPPED .*?: (.*)", done.stdout)
    expected = []
    if shutil.which("fzf") is None or not POSIX:
        expected.append("fzf is not installed")
    if not POSIX:
        expected.append("readline needs a POSIX terminal")
        expected.extend(["uses POSIX tty"] * 2)
    if shutil.which("tmux") is None:
        expected.append("tmux is not installed")
    assert sorted(skipped) == sorted(expected)


def run_pytest(
    folder: pathlib.Path, *args: str, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run pytest in a fresh interpreter with this checkout's plugin loaded."""
    environment = {
        **os.environ,
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        **(env or {}),
    }
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--no-header",
            "-p",
            "no:cacheprovider",
            "-p",
            "libvt.contrib.pytest",
            "--rootdir",
            str(folder),
            *args,
        ],
        cwd=folder,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def test_run_pytest_inherits_timeout_scale(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nested pytest runs keep the caller's ``LIBVT_TIMEOUT_SCALE``."""
    monkeypatch.setenv("LIBVT_TIMEOUT_SCALE", "5")
    (tmp_path / "test_scale_env.py").write_text(
        "import os\n"
        "def test_inherited(vt_timeout):\n"
        "    assert os.environ.get('LIBVT_TIMEOUT_SCALE') == '5'\n"
        "    assert vt_timeout(5) == 25\n",
        encoding="utf-8",
    )
    done = run_pytest(tmp_path, "test_scale_env.py")
    assert done.returncode == 0, done.stdout + done.stderr


def reap(pid: int) -> None:
    """Stop a process a failed test may have left, ignoring one that is gone."""
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))


def alive(pid: int) -> bool:
    """Whether the operating system still lists a process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def exited(pid: int) -> bool:
    """Whether a process has exited. Only its parent can reap it, so a zombie counts."""
    if not alive(pid):
        return True
    try:
        stat = pathlib.Path(f"/proc/{pid}/stat").read_text()
    except OSError:  # no /proc on this platform, or the parent just reaped it
        stat = ""
    if stat:
        state = stat.rpartition(")")[2].split()[0]
    else:
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
    return not state or state.startswith("Z")


class TestAsynchronousTwin:
    """``vt_async_spawn`` is ``vt_spawn`` for a coroutine."""

    @pytest.mark.skipif(not POSIX, reason="needs POSIX process signals")
    def test_the_context_reaps_the_child_and_a_second_use_starts_a_new_one(
        self, vt_async_spawn: AsyncProcessFactory
    ) -> None:
        """Each entry launches a child; leaving the context ends it."""

        async def drive() -> tuple[int, int, bool]:
            argv = [sys.executable, "-c", "import time; time.sleep(60)"]
            async with vt_async_spawn(argv) as first:
                first_pid = first.pid
            async with vt_async_spawn(argv) as second:
                second_pid = second.pid
            return first_pid, second_pid, alive(first_pid)

        first, second, still_alive = asyncio.run(drive())
        assert first != second
        assert not still_alive
        assert not alive(second)

    @pytest.mark.skipif(not POSIX, reason="needs POSIX process signals")
    def test_teardown_closes_a_child_a_test_left_open(
        self, tmp_path: pathlib.Path
    ) -> None:
        """A test that never leaves the context has its child ended at teardown."""
        pids, state = tmp_path / "pid.txt", tmp_path / "state.txt"
        (tmp_path / "conftest.py").write_text(
            f"""
import os
import pathlib

import pytest


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_teardown(item, nextitem):
    # Look right after the fixtures finish, before interpreter exit can reap anything.
    yield
    try:
        os.kill(int(pathlib.Path({str(pids)!r}).read_text()), 0)
        found = "alive"
    except ProcessLookupError:
        found = "gone"
    pathlib.Path({str(state)!r}).write_text(found)
""",
            encoding="utf-8",
        )
        (tmp_path / "test_leak.py").write_text(
            f"""
import asyncio
import pathlib
import sys

KEEP = []
CHILD = (
    "import signal, time; "
    "signal.signal(signal.SIGHUP, signal.SIG_IGN); time.sleep(60)"
)


def test_leave_the_context_open(vt_async_spawn):
    loop = asyncio.new_event_loop()
    context = vt_async_spawn([sys.executable, "-c", CHILD])
    child = loop.run_until_complete(context.__aenter__())
    KEEP.append((loop, context, child))
    pathlib.Path({str(pids)!r}).write_text(str(child.pid))
""",
            encoding="utf-8",
        )
        done = run_pytest(tmp_path, "test_leak.py")
        pid = int(pids.read_text())
        try:
            assert done.returncode == 0, done.stdout + done.stderr
            assert state.read_text() == "gone"
        finally:
            reap(pid)

    @pytest.mark.skipif(not POSIX, reason="the child uses a POSIX terminal")
    def test_a_failed_test_keeps_the_screen_the_assertion_saw(
        self, tmp_path: pathlib.Path
    ) -> None:
        """With ``--vt-replay-dir`` the recording of an asynchronous child is kept."""
        (tmp_path / "test_failed.py").write_text(
            """
import asyncio
import sys

from libvt.testing import assert_screen


def test_child(vt_async_spawn):
    async def drive():
        argv = [sys.executable, "-u", "-c", "print('hello'); input()"]
        async with vt_async_spawn(argv, rows=3, cols=12) as child:
            await child.wait_for("hello", timeout=30)
            assert_screen(child.frame, ["wrong"])

    asyncio.run(drive())
""",
            encoding="utf-8",
        )
        folder = tmp_path / "journals"
        done = run_pytest(tmp_path, f"--vt-replay-dir={folder}", "test_failed.py")
        assert done.returncode == 1 and "ScreenMismatch" in done.stdout
        (journal,) = folder.glob("*.vtr")
        replay = Recording.load(journal).replay(chunk_size=1)
        assert replay.frame.lines[0] == "hello"

    @pytest.mark.skipif(not POSIX, reason="the child uses a POSIX terminal")
    def test_a_program_that_cannot_start_raises_in_the_test(
        self, vt_async_spawn: AsyncProcessFactory, tmp_path: pathlib.Path
    ) -> None:
        """The error reaches the test and teardown has nothing to close."""

        async def drive() -> None:
            async with vt_async_spawn([str(tmp_path / "missing-program")]):
                pytest.fail("a missing program must not start")

        with pytest.raises(OSError, match="missing-program"):
            asyncio.run(drive())


needs_tmux = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux unavailable")


class TestPrivateTmuxServer:
    """``vt_tmux`` owns a server nobody else can reach."""

    @needs_tmux
    def test_the_server_listens_on_its_own_socket(self, vt_tmux: TmuxServer) -> None:
        """Ask tmux which socket it listens on and which sessions it holds."""
        assert vt_tmux.argv[1:3] == ("-f", os.devnull)
        pane = vt_tmux.new_session("owned", "cat", rows=6, cols=30)
        assert pane.startswith("%")
        assert vt_tmux.run("display-message", "-p", "#{socket_path}").strip() == str(
            vt_tmux.socket
        )
        assert vt_tmux.run("list-sessions", "-F", "#{session_name}").split() == [
            "owned"
        ]
        assert vt_tmux.socket.parent.name.startswith("vt-tmux-")
        assert len(str(vt_tmux.socket)) < 100

    @needs_tmux
    def test_the_control_client_attaches_to_the_same_server(
        self, vt_tmux: TmuxServer, vt_timeout: Callable[[float], float]
    ) -> None:
        """``connect`` reaches the sessions the fixture created."""
        pane = vt_tmux.new_session("demo", "sh", rows=8, cols=40)

        async def drive() -> str:
            async with vt_tmux.connect() as client:
                feed = await client.watch_pane(pane)
                async with (
                    client.control_pane(pane) as control,
                    feed.observe() as seen,
                ):
                    await control.send_line("printf 'VERIFIED-%s\\n' PANE")
                    found = await seen.wait_for_appearance(
                        "VERIFIED-PANE", timeout=vt_timeout(5)
                    )
                    return found.text

        assert "VERIFIED-PANE" in asyncio.run(drive())

    @needs_tmux
    @pytest.mark.parametrize("outcome", ["passes", "fails"])
    def test_teardown_stops_the_server_and_deletes_the_socket(
        self, tmp_path: pathlib.Path, outcome: str
    ) -> None:
        """The server exits and the directory goes, whether or not the test passed."""
        report = tmp_path / "server.json"
        (tmp_path / "test_server.py").write_text(
            f"""
import json
import pathlib


def test_start_a_server(vt_tmux):
    vt_tmux.new_session("owned", "sleep", "60")
    pid = int(vt_tmux.run("display-message", "-p", "#{{pid}}"))
    pathlib.Path({str(report)!r}).write_text(
        json.dumps({{"socket": str(vt_tmux.socket), "pid": pid}})
    )
    assert {outcome == "passes"}
""",
            encoding="utf-8",
        )
        done = run_pytest(tmp_path, "test_server.py")
        info = json.loads(report.read_text())
        folder = pathlib.Path(info["socket"]).parent
        try:
            assert done.returncode == (0 if outcome == "passes" else 1), done.stdout
            assert not folder.exists()
            assert exited(info["pid"])
        finally:
            reap(info["pid"])
            shutil.rmtree(folder, ignore_errors=True)

    def test_the_test_skips_cleanly_when_tmux_is_not_installed(
        self, tmp_path: pathlib.Path
    ) -> None:
        """A machine without tmux reports a skip, not an error."""
        empty = tmp_path / "empty-path"
        empty.mkdir()
        (tmp_path / "test_absent.py").write_text(
            "def test_needs_tmux(vt_tmux):\n    raise AssertionError('ran')\n",
            encoding="utf-8",
        )
        done = run_pytest(tmp_path, "-rs", "test_absent.py", env={"PATH": str(empty)})
        assert done.returncode == 0, done.stdout + done.stderr
        assert "1 skipped" in done.stdout and "tmux is not installed" in done.stdout

    @pytest.mark.skipif(not POSIX, reason="Unix socket paths")
    def test_a_long_temporary_directory_still_gets_a_short_socket_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A path past the socket limit would stop tmux from listening."""
        from libvt.contrib.tmux import TmuxServer

        monkeypatch.setattr(tempfile, "tempdir", "/tmp/" + "x" * 90)
        server = TmuxServer("tmux")
        try:
            assert len(str(server.socket)) < 100
        finally:
            server.kill()

    def test_the_server_does_not_inherit_the_callers_tmux_variables(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A test run inside tmux must not reach for the surrounding server."""
        from libvt.contrib.tmux import TmuxServer

        monkeypatch.setenv("TMUX", "/tmp/outer,1,0")
        monkeypatch.setenv("TMUX_PANE", "%9")
        server = TmuxServer("tmux")
        try:
            assert "TMUX" not in server.env and "TMUX_PANE" not in server.env
            assert server.env["TERM"] == "xterm-256color"
        finally:
            server.kill()

    def test_stopping_twice_or_a_server_that_never_started_is_not_an_error(
        self,
    ) -> None:
        """``kill`` is idempotent and still deletes the directory."""
        from libvt.contrib.tmux import TmuxServer

        server = TmuxServer(str(pathlib.Path(os.devnull).parent / "missing-tmux"))
        folder = server.socket.parent
        assert folder.is_dir()
        server.kill()
        server.kill()
        assert not folder.exists()


class TestTimeoutScale:
    """``LIBVT_TIMEOUT_SCALE`` lengthens the deadlines passed through ``vt_timeout``."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [(None, 5), ("", 5), ("1", 5), ("3", 15), ("0.5", 2.5), (" 2 ", 10)],
    )
    def test_the_scale_multiplies_the_seconds(
        self,
        vt_timeout: Callable[[float], float],
        monkeypatch: pytest.MonkeyPatch,
        raw: str | None,
        expected: float,
    ) -> None:
        """Unset, empty and one leave a deadline as written."""
        if raw is None:
            monkeypatch.delenv("LIBVT_TIMEOUT_SCALE", raising=False)
        else:
            monkeypatch.setenv("LIBVT_TIMEOUT_SCALE", raw)
        assert vt_timeout(5) == expected
        assert vt_timeout(0) == 0

    @pytest.mark.parametrize("raw", ["0", "-1", "abc", "inf", "nan", "1e999", "2x"])
    def test_a_scale_that_would_disable_waits_is_an_error(
        self,
        vt_timeout: Callable[[float], float],
        monkeypatch: pytest.MonkeyPatch,
        raw: str,
    ) -> None:
        """Zero, negative and non-numeric values name the variable."""
        monkeypatch.setenv("LIBVT_TIMEOUT_SCALE", raw)
        with pytest.raises(ValueError, match="LIBVT_TIMEOUT_SCALE"):
            vt_timeout(5)

    @pytest.mark.parametrize("seconds", [-1, float("inf"), float("nan"), True])
    def test_seconds_must_be_finite_and_not_negative(
        self, vt_timeout: Callable[[float], float], seconds: float
    ) -> None:
        """The deadline you pass is checked, not only the scale."""
        with pytest.raises(ValueError, match="seconds"):
            vt_timeout(seconds)


@pytest.mark.skipif(
    sys.platform == "win32" or not shutil.which("herdr"),
    reason="herdr unavailable",
)
@pytest.mark.parametrize(
    "allow_color", [True, False], ids=["default-color", "no-color"]
)
def test_herdr_live_color_queries_input_resize_and_detach(
    allow_color: bool,
    vt_timeout: Callable[[float], float],
) -> None:
    """Host live Herdr with color policy, pane split, resize and stop."""
    import libvt as vt
    from libvt.backends import clean_environment
    from libvt.frame import Size

    session = f"libvt-{os.getpid()}-{int(allow_color)}"
    config = vt.Config(policy=vt.Policy(allow_color_queries=allow_color))
    # Herdr binds session sockets under XDG_CONFIG_HOME; keep root short (< SUN_LEN).
    with tempfile.TemporaryDirectory(prefix="hrd-") as short_root:
        root = pathlib.Path(short_root)
        for name in ("cfg/herdr", "state", "data", "home", "work", "run"):
            (root / name).mkdir(parents=True)
        (root / "run").chmod(0o700)
        cfg = root / "cfg" / "herdr" / "config.toml"
        cfg.write_text("", encoding="utf-8")
        env = clean_environment()
        env.update(
            {
                "HOME": str(root / "home"),
                "SHELL": "/bin/sh",
                "XDG_CONFIG_HOME": str(root / "cfg"),
                "XDG_STATE_HOME": str(root / "state"),
                "XDG_DATA_HOME": str(root / "data"),
                "XDG_RUNTIME_DIR": str(root / "run"),
                "HERDR_CONFIG_PATH": str(cfg),
            }
        )
        try:
            with vt.spawn(
                ["herdr", "--session", session],
                rows=24,
                cols=80,
                cwd=root / "work",
                env=env,
                config=config,
            ) as child:
                initial = child.wait_for("│", timeout=vt_timeout(10))
                assert initial.size == Size(24, 80)
                child.wait_for("$ ", timeout=vt_timeout(10))
                if allow_color:
                    left_id = json.loads(
                        subprocess.check_output(
                            ["herdr", "--session", session, "pane", "list"],
                            env=env,
                            text=True,
                            timeout=vt_timeout(10),
                        )
                    )["result"]["panes"][0]["pane_id"]
                    child.send_line("L=left; printf '%s_%s\\n' \"L_${L}\" '界'")
                    child.wait_for("L_left_界", timeout=vt_timeout(10))
                    subprocess.run(
                        [
                            "herdr",
                            "--session",
                            session,
                            "pane",
                            "split",
                            "--direction",
                            "right",
                            "--focus",
                        ],
                        env=env,
                        check=True,
                        capture_output=True,
                        timeout=vt_timeout(10),
                    )
                    panes = json.loads(
                        subprocess.check_output(
                            ["herdr", "--session", session, "pane", "list"],
                            env=env,
                            text=True,
                            timeout=vt_timeout(10),
                        )
                    )["result"]["panes"]
                    assert len(panes) == 2
                    right_id = next(
                        p["pane_id"] for p in panes if p["pane_id"] != left_id
                    )
                    assert next(p["pane_id"] for p in panes if p["focused"]) == right_id
                    child.send_line("R=right; printf '%s_%s\\n' \"R_${R}\" '界'")
                    child.wait_for("R_right_界", timeout=vt_timeout(10))
                    left_text = subprocess.check_output(
                        ["herdr", "--session", session, "pane", "read", left_id],
                        env=env,
                        text=True,
                        timeout=vt_timeout(10),
                    )
                    right_text = subprocess.check_output(
                        ["herdr", "--session", session, "pane", "read", right_id],
                        env=env,
                        text=True,
                        timeout=vt_timeout(10),
                    )
                    assert "L_left_界" in left_text and "R_right_界" not in left_text
                    assert "R_right_界" in right_text and "L_left_界" not in right_text
                    child.resize(rows=22, cols=80)
                    child.wait_for(
                        lambda f: f.size == Size(22, 80) and "┘" in f.lines[21],
                        timeout=vt_timeout(10),
                    )
                    child.send_line('set -- $(stty size); echo "PSZ_${1}"')
                    resized = child.wait_for("PSZ_19", timeout=vt_timeout(10))
                    assert resized.size == Size(22, 80)
                else:
                    child.send_line("N=ok; printf '%s_%s\\n' 'NC' \"${N}\"")
                    child.wait_for("NC_ok", timeout=vt_timeout(10))
                subprocess.run(
                    ["herdr", "--session", session, "server", "stop"],
                    env=env,
                    check=True,
                    capture_output=True,
                    timeout=vt_timeout(10),
                )
                assert child.wait_exit(timeout=vt_timeout(10)) in (0, 1)
                assert child.wait_closed(timeout=vt_timeout(10)).eof
        finally:
            subprocess.run(
                ["herdr", "--session", session, "server", "stop"],
                env=env,
                check=False,
                capture_output=True,
                timeout=vt_timeout(10),
            )


def test_zellij_startup_handshake_and_synchronized_two_pane_redraw() -> None:
    """Verify Zellij startup query replies and atomic synchronized two-pane redraws."""
    import libvt as vt
    from libvt.frame import CellPixels
    from libvt.input import Paste, encode

    handshake = (
        b"\x1b[14t\x1b[16t\x1b]11;?\x1b\\\x1b]10;?\x1b\\\x1b[?2026$p"
        b"\x1b_Ga=q,i=31,s=1,v=1,t=d,f=24;AAAA\x1b\\"
        b"\x1b_Ga=q,i=32,s=4,v=4,t=d,f=24,o=z;eJxjYCANAAAAMAAB\x1b\\"
        b"\x1b]7501;?\x1b\\\x1b[?2027$p\x1b[c"
    )
    default_term = vt.Terminal(rows=24, cols=80, cell_pixels=CellPixels(8, 16))
    default_term.feed(handshake)
    assert default_term.take_replies() == (
        b"\x1b[4;384;640t"
        b"\x1b[6;16;8t"
        b"\x1b]11;rgb:1e1e/1e1e/1e1e\x1b\\"
        b"\x1b]10;rgb:e5e5/e5e5/e5e5\x1b\\"
        b"\x1b[?2026;2$y"
        b"\x1b_Gi=31;OK\x1b\\"
        b"\x1b_Gi=32;OK\x1b\\"
        b"\x1b]7501;?:states=idle,working,done,blocked,error:kinds=permission,question,auth\x1b\\"
        b"\x1b[?2027;1$y"
        b"\x1b[?62;22c"
    )

    no_color = vt.Terminal(
        rows=24,
        cols=80,
        cell_pixels=CellPixels(8, 16),
        config=vt.Config(policy=vt.Policy(allow_color_queries=False)),
    )
    no_color.feed(handshake)
    assert b"\x1b]11;" not in no_color.take_replies()

    passive = vt.Terminal(
        rows=24,
        cols=80,
        config=vt.Config(policy=vt.Policy(emit_replies=False)),
    )
    passive.feed(handshake)
    assert passive.take_replies() == b""

    # Synchronized (?2026h/?2026l) two-pane paint with wide glyphs and bracketed paste.
    default_term.feed(
        b"\x1b[?2026h\x1b[?2004h\x1b[2J\x1b[1;1H"
        b"LEFT \xe7\x95\x8c \xe2\x94\x82 RIGHT \xe7\x95\x8c"
    )
    assert default_term.frame.lines[0] == ""
    default_term.feed(b"\x1b[?2026l")
    published = default_term.frame
    assert published.lines[0] == "LEFT 界 │ RIGHT 界"
    assert published.input_state is not None
    assert encode(Paste("maple"), published.input_state) == b"\x1b[200~maple\x1b[201~"

    # Kitty keyboard push, CSI 2031 theme subscription/query, and detach teardown.
    default_term.feed(b"\x1b[>1u\x1b[?2031h\x1b[?996n")
    assert default_term.take_replies() == b"\x1b[?997;1n"
    default_term.set_theme(vt.Theme(scheme="light"))
    assert default_term.take_replies() == b"\x1b[?997;2n"
    default_term.feed(b"\x1b[<1u\x1b[?2031l")
    default_term.set_theme(vt.Theme(scheme="dark"))
    assert default_term.take_replies() == b""
