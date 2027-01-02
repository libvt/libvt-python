"""Native tmux capture plans and their rendered, immutable results."""

from __future__ import annotations

import asyncio
import os
import pathlib
import shutil
import subprocess
import time
import typing as t

import pytest

from libvt.config import Config
from libvt.contrib import tmux
from libvt.errors import ObservationGap, ProtocolError


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux unavailable")
def test_native_command_batches_bracket_focus_and_preserve_captured_wraps(
    tmp_path: pathlib.Path,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """A native window batch reports a stale focus and retains pane wraps."""
    socket = tmp_path / "windows.sock"
    argv = ["tmux", "-f", "/dev/null", "-S", str(socket)]

    def native(*args: str) -> bytes:
        return subprocess.check_output([*argv, *args])

    version = native("-V").decode().strip()
    native("new-session", "-d", "-s", "receipts", "-x", "17", "-y", "4", "sleep 20")
    try:
        native("set-option", "status", "off")
        native("split-window", "-h", "-t", "%0", "sleep 20")
        native("respawn-pane", "-k", "-t", "%0", "printf '123456789'; exec sleep 20")
        native("respawn-pane", "-k", "-t", "%1", "printf R-SIDE; exec sleep 20")
        deadline = time.monotonic() + 5
        for pane, expected in (("%0", b"123456789"), ("%1", b"R-SIDE")):
            while expected not in native("capture-pane", "-J", "-p", "-t", pane):
                if time.monotonic() >= deadline:
                    pytest.fail(f"{pane} did not publish its sentinel")
                time.sleep(0.01)
        listing = tmux.list_window("@0")
        layout = listing.parse(native(*listing.argv))
        assert layout.size == (4, 17) and layout.active == "%1"
        native("select-pane", "-t", "%0")
        command = tmux.capture_window(layout, tmux_version=version)
        raw = native(*command.argv)
        result = command.parse(raw)
        assert not result.layout_stable and result.panes["%0"].frame.grid[0].wrapped
        assert result.frame[0].display_text == "12345678│R-SIDE  "
        assert result.frame[1, 0].text == "9"
        assert result.frame.input_state is None
        fresh = listing.parse(native(*listing.argv))
        plan = tmux.capture_window(fresh, tmux_version=version)
        expected_window = plan.parse(native(*plan.argv))
        assert expected_window.layout_stable
        with pytest.raises(ValueError, match="incomplete"):
            command.parse(raw.splitlines()[:-1])
        direct = tmux.capture_pane("%0", tmux_version=version, history_lines=0)
        assert direct.parse(native(*direct.argv)).frame.logical_text == "123456789"

        async def control_batches() -> None:
            async with tmux.connect(socket=socket) as server:
                live = await server.watch_pane("%0")
                assert live.frame[0].wrapped
                discovered = await server.execute(tmux.list_window("@0"))
                captured = await server.execute(
                    tmux.capture_window(discovered, tmux_version=version)
                )
                assert (
                    captured.layout_stable
                    and captured.frame.grid == expected_window.frame.grid
                )
                async with live.observe() as previous:
                    restored = await live.resync()
                    with pytest.raises(ObservationGap, match="requested") as gap:
                        await previous.wait_for("unseen", timeout=1)
                    assert gap.value.baseline == restored
                with pytest.raises(ProtocolError):
                    await server.execute(
                        tmux.capture_pane("%9999", tmux_version=version)
                    )
                assert (await server.execute(direct)).frame.logical_text == "123456789"
                async with asyncio.timeout(vt_timeout(10)):
                    held = asyncio.create_task(
                        server._commands(
                            (
                                "wait-for -S libvt_capture_started",
                                "wait-for libvt_capture_release",
                                "display-message -p ignored",
                            )
                        )
                    )
                    await asyncio.to_thread(native, "wait-for", "libvt_capture_started")
                    held.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await held
                    follow = asyncio.create_task(server.execute(direct))
                    native("wait-for", "-S", "libvt_capture_release")
                    assert (await follow).frame.logical_text == "123456789"
                async with live.observe() as interval, asyncio.timeout(vt_timeout(10)):
                    blocked = asyncio.create_task(
                        server._commands(
                            (
                                "wait-for -S libvt_waiter_entered",
                                "wait-for libvt_waiter_go",
                            )
                        )
                    )
                    await asyncio.to_thread(native, "wait-for", "libvt_waiter_entered")
                    recapture = asyncio.create_task(live.resync())
                    await asyncio.sleep(0)
                    recapture.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await recapture
                    native("wait-for", "-S", "libvt_waiter_go")
                    await blocked
                    with pytest.raises(ObservationGap) as changed:
                        await interval.wait_for("not present", timeout=vt_timeout(10))
                    assert changed.value.baseline == live.frame

        asyncio.run(control_batches())
        assert native("has-session", "-t", "receipts") == b""
    finally:
        native("kill-server")


@pytest.mark.parametrize(
    ("version", "flagged", "trimmed"),
    [("3.3a", False, False), ("3.4", False, True), ("3.7c", True, True)],
)
def test_capture_commands_select_version_and_reject_invalid_records(
    version: str, flagged: bool, trimmed: bool
) -> None:
    """The server version selects line flags, trimmed cells and joined rows."""
    plan = tmux.capture_pane(
        "session;", tmux_version=version, nonce="receipt_123", history_lines=12
    )
    assert ("-F" in plan.argv) == flagged
    assert ("-T" in plan.argv) == trimmed
    assert ("-J" in plan.argv) == (not flagged)
    assert "-12" in plan.argv and "session\\;" in plan.argv
    with pytest.raises(ValueError, match="incomplete"):
        plan.parse(b"receipt_123:fake\n")
    with pytest.raises(ValueError, match="nonce"):
        tmux.list_window(nonce="x\n")
    with pytest.raises(ValueError, match="target"):
        tmux.capture_pane("one\ntwo")


def test_capture_defaults_to_tmux_3_4_compatible_flags() -> None:
    """Default capture plans omit -F so tmux 3.4-3.6 servers do not reject them."""
    from libvt.frame import Size
    from libvt.surface import Rect

    pane_default = tmux.capture_pane("%0", nonce="default_case")
    assert "-F" not in pane_default.argv
    assert "-T" in pane_default.argv
    assert "-J" in pane_default.argv

    layout = tmux.Layout(
        window_id="@0",
        size=Size(4, 10),
        panes=(("%0", Rect(0, 0, 4, 10)),),
    )
    window_default = tmux.capture_window(layout, nonce="default_window")
    default_capture_steps = [
        argv for name, argv in window_default._steps if argv[0] == "capture-pane"
    ]
    assert default_capture_steps
    assert all("-F" not in step_argv for step_argv in default_capture_steps)

    pane_37 = tmux.capture_pane("%0", tmux_version="3.7", nonce="version_37")
    assert "-F" in pane_37.argv
    window_38 = tmux.capture_window(layout, tmux_version="3.8a", nonce="version_38")
    v38_capture_steps = [
        argv for name, argv in window_38._steps if argv[0] == "capture-pane"
    ]
    assert any("-F" in step_argv for step_argv in v38_capture_steps)


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux unavailable")
def test_addressed_window_keeps_native_styled_pane_border_formats(
    tmp_path: pathlib.Path,
) -> None:
    """The addressed borders follow the same expanded formats as an attached client."""
    from libvt import spawn

    socket = tmp_path / "border.sock"
    argv = ["tmux", "-2", "-f", "/dev/null", "-S", str(socket)]

    def native(*args: str) -> bytes:
        return subprocess.check_output([*argv, *args])

    version = native("-V").decode().strip()
    native("new-session", "-d", "-s", "borders", "-x", "56", "-y", "7", "sleep 20")
    try:
        native("set-option", "status", "off")
        native("split-window", "-h", "-t", "%0", "sleep 20")
        native("set-window-option", "pane-border-status", "top")
        native("set-window-option", "pane-border-style", "fg=cyan")
        native("set-window-option", "pane-active-border-style", "fg=green")
        plain = "R6-PANE-#{pane_index}"
        rich = (
            "#{?pane_active,#[reverse],}#[fg=yellow,bold]#P:界#[default]"
            "#[align=right]#[range=user|close][x]#[norange]"
        )
        native("set-window-option", "pane-border-format", plain)
        listing = tmux.list_window("@0")

        def layout() -> tmux.Layout:
            return listing.parse(native(*listing.argv))

        before = layout()
        env = {k: v for k, v in os.environ.items() if k not in {"TMUX", "TMUX_PANE"}}
        with spawn(
            [*argv, "attach-session", "-t", "borders"],
            rows=7,
            cols=56,
            env={**env, "TERM": "xterm-256color", "LC_ALL": "C.UTF-8"},
        ) as attached:
            for fmt, sentinel in ((plain, "R6-PANE-1"), (rich, "1:界")):
                native("set-window-option", "pane-border-format", fmt)
                outside = attached.wait_for(sentinel, timeout=5)
                current = layout()
                capture = tmux.capture_window(current, tmux_version=version)
                addressed = capture.parse(native(*capture.argv))
                assert addressed.layout_stable
                assert addressed.frame[0].display_text == outside[0].display_text
                for symbol in ("1:界", "[x]") if fmt == rich else ("R6-PANE-1",):
                    for hit in outside.find_cells(symbol):
                        assert addressed.frame[hit.row, hit.start].style == (
                            outside[hit.row, hit.start].style
                        )
            stale = tmux.capture_window(before, tmux_version=version)
            old = stale.parse(native(*stale.argv))
            assert not old.layout_stable and "R6-PANE-0" in old.frame.lines[0]
    finally:
        native("kill-server")


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux unavailable")
@pytest.mark.parametrize("send_before_ready", [False, True])
def test_watched_pane_restores_escape_prefix_and_native_resize(
    tmp_path: pathlib.Path,
    *,
    send_before_ready: bool,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """Restore a partial CSI and distinguish the respawn epoch from input readiness."""
    import sys

    socket = tmp_path / "tracked.sock"
    argv = ["tmux", "-f", "/dev/null", "-S", str(socket)]
    child = tmp_path / "child.py"
    gate = tmp_path / "release-child"
    child.write_text(
        """import os, pathlib, sys, time, tty
if len(sys.argv) > 1:
    gate = pathlib.Path(sys.argv[1])
    while not gate.exists():
        time.sleep(0.01)
tty.setraw(0)
os.write(1, b'fresh' if len(sys.argv) > 1 else b'boot\\r\\nabcdefghij\\x1b[2;')
while key := os.read(0, 1):
    if key == b'k':
        os.write(1, b'7H+')
    elif key == b'p':
        os.write(1, b'\\x1b[Hresize\\x1b[3;')
    elif key == b'z':
        os.write(1, b'9Hz')
    elif key == b'm':
        os.write(1, b'\\x1b[2;1Hreceived')
""",
        encoding="utf-8",
    )

    def native(*args: str) -> bytes:
        return subprocess.check_output([*argv, *args])

    async def exercise() -> None:
        async with asyncio.timeout(vt_timeout(20)):
            while b"[2;" not in native("capture-pane", "-pP", "-t", "%0"):
                await asyncio.sleep(0.02)
            async with tmux.connect(socket=socket) as server:
                watcher = await server.watch_pane("%0")
                initial = watcher.frame
                assert (
                    await watcher.wait_for(lambda f: f is initial, timeout=0) is initial
                )
                async with server.control_pane("%0") as keyboard:
                    await keyboard.send_text("k")
                    first = await watcher.wait_for("+")
                    assert first[1, 6].text == "+" and initial[1, 6].text == "g"
                    await keyboard.send_text("p")
                    await watcher.wait_for("resize")
                    while b"[3;" not in native("capture-pane", "-pP", "-t", "%0"):
                        await asyncio.sleep(0.02)
                    async with watcher.observe() as previous:
                        native("resize-window", "-t", "@0", "-x", "42", "-y", "12")
                        with pytest.raises(ObservationGap) as lost:
                            await previous.wait_for("after resize", timeout=3)
                        assert lost.value.baseline is not None
                        assert lost.value.baseline.size == (12, 42)
                    assert initial.size == (8, 24)
                    await keyboard.send_text("z")
                    placed = await watcher.wait_for(lambda f: f[2, 8].text == "z")
                    assert placed.find_cells("z")[-1].row == 2
                    epoch = watcher.frame.revision.epoch
                    await keyboard.send_text("p")
                    while b"[3;" not in native("capture-pane", "-pP", "-t", "%0"):
                        await asyncio.sleep(0.02)
                    native(
                        "respawn-pane",
                        "-k",
                        "-t",
                        "%0",
                        sys.executable,
                        "-I",
                        str(child),
                        str(gate),
                    )
                    while watcher.frame.revision.epoch == epoch:
                        await asyncio.sleep(0.02)
                    if send_before_ready:
                        await keyboard.send_text("m")
                        await watcher.wait_for(lambda frame: frame.lines[0] == "m")
                        assert (
                            native("capture-pane", "-p", "-t", "%0").splitlines()[0]
                            == b"m"
                        )
                    gate.touch()
                    banner = "mfresh" if send_before_ready else "fresh"
                    ready = await watcher.wait_for(
                        lambda frame: frame.lines[0] == banner
                    )
                    assert ready.revision.epoch != epoch and ready.lines[1] == ""
                    await keyboard.send_text("m")
                    restored = await watcher.wait_for("received")
                    assert restored.lines[:2] == (banner, "received")
                    assert native("capture-pane", "-p", "-t", "%0").splitlines()[
                        :2
                    ] == [banner.encode(), b"received"]
                    assert initial.lines[:2] == ("boot", "abcdefghij")

    native(
        "new-session",
        "-d",
        "-s",
        "tracked",
        "-x",
        "24",
        "-y",
        "8",
        sys.executable,
        "-I",
        str(child),
    )
    try:
        native("set-window-option", "window-size", "manual")
        asyncio.run(exercise())
    finally:
        native("kill-server")


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux unavailable")
def test_watched_pane_continues_from_native_ruler_margins_and_hold(
    tmp_path: pathlib.Path,
    vt_timeout: t.Callable[[float], float],
) -> None:
    """Follow native output after attaching to an already configured tmux screen."""
    import shlex
    import sys

    socket = tmp_path / "modes.sock"
    argv = ["tmux", "-f", "/dev/null", "-S", str(socket)]
    child = tmp_path / "app.py"
    child.write_text(
        r"""import os, tty
tty.setraw(0)
os.write(1, b"\x1b[2;3rREADY\r\n\x1b[3g\x1b[4G\x1bH\r\x1b[5 q\x1b[?7l")
while key := os.read(0, 1):
    if key == b"t": os.write(1, b"\tZ")
    if key == b"w": os.write(1, b"\x1b[2;18HAB")
    if key == b"m": os.write(1, b"\x1b[3;1Hmark\r\nNATIVE")
    if key == b"h": os.write(1, b"\x1b[?2026h")
    if key == b"d": os.write(1, b"\r\x1b[KDIRTY")
    if key == b"e": os.write(1, b"\x1b[?2026lDONE")
""",
        encoding="utf-8",
    )

    def native(*args: str) -> bytes:
        return subprocess.check_output([*argv, *args])

    def fmt(field: str) -> str:
        return (
            native("display-message", "-p", "-t", "%0", "#{" + field + "}")
            .decode()
            .strip()
        )

    async def exercise() -> None:
        async with asyncio.timeout(vt_timeout(15)):
            while fmt("pane_tabs") != "3":
                await asyncio.sleep(0.01)
            version = native("-V").decode().strip()
            plan = tmux.capture_pane("%0", tmux_version=version)
            async with tmux.connect(socket=socket) as server:
                pane = await server.watch_pane("%0")
                initial = pane.frame
                assert "READY" in initial.text and 7 not in initial.modes
                if fmt("cursor_shape") == "bar":
                    assert initial.cursor and initial.cursor.shape == "bar"
                async with server.control_pane("%0") as keys:
                    for key, word, row, col in (
                        ("t", "Z", 1, 3),
                        ("w", "B", 1, 17),
                        ("m", "NATIVE", 2, 0),
                    ):
                        await keys.send_text(key)
                        observed = await pane.wait_for(word, timeout=vt_timeout(10))
                        actual = await server.execute(plan)
                        assert observed.lines == actual.frame.lines
                        assert observed[row, col].text == word[0]
                        assert initial[row, col].text == " "
                    has_hold = fmt("synchronized_output_flag") in ("0", "1")
                    await keys.send_text("h")
                    if has_hold:
                        while fmt("synchronized_output_flag") != "1":
                            await asyncio.sleep(0.005)
                    held = await pane.resync()
                    await keys.send_text("d")
                    while b"DIRTY" not in native("capture-pane", "-p", "-t", "%0"):
                        await asyncio.sleep(0.005)
                    await server.execute(plan)
                    if has_hold:
                        assert pane.frame is held and "DIRTY" not in held.text
                    await keys.send_text("e")
                    assert (
                        "DIRTYDONE"
                        in (await pane.wait_for("DONE", timeout=vt_timeout(10))).text
                    )

    native(
        "new-session",
        "-d",
        "-x",
        "18",
        "-y",
        "4",
        shlex.join([sys.executable, "-u", str(child)]),
    )
    try:
        asyncio.run(exercise())
    finally:
        native("kill-server")


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux unavailable")
def test_watched_panes_belong_to_the_attached_session(tmp_path: pathlib.Path) -> None:
    """Read any addressed capture and subscribe only to the owning live session."""
    from libvt.errors import ClosedSession

    socket = tmp_path / "scope.sock"
    argv = ["tmux", "-f", "/dev/null", "-S", str(socket)]

    def native(*args: str) -> str:
        return subprocess.check_output([*argv, *args], text=True).strip()

    def new(name: str) -> str:
        return native(
            "new-session",
            "-d",
            "-P",
            "-F",
            "#{pane_id}",
            "-s",
            name,
            "printf READY; exec cat",
        )

    left = new("left")
    try:
        spare = native(
            "split-window", "-d", "-P", "-F", "#{pane_id}", "printf SPARE; exec cat"
        )
        right = new("right")
        deadline = time.monotonic() + 6
        for pane, sentinel in ((left, "READY"), (right, "READY"), (spare, "SPARE")):
            while sentinel not in native("capture-pane", "-p", "-t", pane):
                assert time.monotonic() < deadline, (pane, sentinel)
                time.sleep(0.01)

        async def run() -> None:
            async with tmux.connect(socket=socket) as client:
                session = native("list-clients", "-F", "#{session_name}")
                outside = right if session == "left" else left
                one_shot = await client.execute(
                    tmux.capture_pane(outside, tmux_version=client.version)
                )
                assert one_shot.frame.text == "READY"
                with pytest.raises(ProtocolError, match=r"outside.*session"):
                    await client.watch_pane(outside)
            async with tmux.connect(socket=socket, session="left") as client:
                moving = await client.watch_pane(left)
                stable = await client.watch_pane(spare)
                saved = moving.frame
                original_size = stable.frame.size
                async with moving.observe() as previous, stable.observe() as survivor:
                    native("join-pane", "-d", "-s", left, "-t", right)
                    measured = tuple(
                        map(
                            int,
                            native(
                                "display-message",
                                "-p",
                                "-t",
                                spare,
                                "#{pane_height} #{pane_width}",
                            ).split(),
                        )
                    )
                    assert measured != original_size
                    with pytest.raises(ObservationGap, match="session"):
                        await previous.wait_for("child moved", timeout=4)
                    with pytest.raises(
                        ObservationGap, match="geometry changed"
                    ) as resize:
                        await survivor.wait_for("after joining panes", timeout=4)
                    assert (
                        resize.value.baseline and resize.value.baseline.size == measured
                    )
                with pytest.raises(ClosedSession):
                    _ = moving.frame
                native("send-keys", "-t", spare, "still-live", "Enter")
                assert (
                    "still-live"
                    in (await stable.wait_for("still-live", timeout=4)).text
                )
                assert saved.text == "READY"
            async with tmux.connect(socket=socket, session="right") as client:
                moved = await client.watch_pane(left)
                native("send-keys", "-t", left, "new-session", "Enter")
                assert (
                    "new-session"
                    in (await moved.wait_for("new-session", timeout=4)).text
                )

        asyncio.run(run())
    finally:
        native("kill-server")


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux unavailable")
@pytest.mark.parametrize("bad_first", [False, True])
def test_control_command_hooks_and_missing_pane_preserve_other_watchers(
    tmp_path: pathlib.Path, bad_first: bool
) -> None:
    """Native hook responses and a failed watch belong to their respective caller."""
    socket = tmp_path / "guards.sock"
    argv = ["tmux", "-f", "/dev/null", "-S", str(socket)]

    def native(*args: str) -> str:
        return subprocess.check_output([*argv, *args], text=True).strip()

    good = native(
        "new-session", "-d", "-P", "-F", "#{pane_id}", "printf GOOD; exec cat"
    )
    try:
        bad = native("split-window", "-d", "-P", "-F", "#{pane_id}", "sleep 30")
        native("kill-pane", "-t", bad)
        native("set-hook", "-g", "after-display-message", "display-message -p hook")
        deadline = time.monotonic() + 6
        while "GOOD" not in native("capture-pane", "-p", "-t", good):
            assert time.monotonic() < deadline
            time.sleep(0.01)

        async def run() -> None:
            async with tmux.connect(socket=socket) as client:
                targets = (bad, good) if bad_first else (good, bad)
                results = await asyncio.gather(
                    *(client.watch_pane(pane) for pane in targets),
                    return_exceptions=True,
                )
                by_id = dict(zip(targets, results, strict=True))
                assert isinstance(by_id[bad], ProtocolError)
                healthy = by_id[good]
                assert isinstance(healthy, tmux.PaneObserver)
                assert healthy.frame.text == "GOOD"
                native("send-keys", "-t", good, "confirmed", "Enter")
                assert (
                    "confirmed" in (await healthy.wait_for("confirmed", timeout=4)).text
                )

        asyncio.run(run())
    finally:
        native("kill-server")


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux unavailable")
def test_pane_removed_between_native_pause_and_capture(tmp_path: pathlib.Path) -> None:
    """Drain the failed capture group before accepting a healthy pane's next command."""
    socket = tmp_path / "pause.sock"

    def native(*args: str) -> str:
        return subprocess.check_output(
            ["tmux", "-S", str(socket), "-f", "/dev/null", *args], text=True
        ).strip()

    healthy = native(
        "new-session", "-d", "-P", "-F", "#{pane_id}", "printf KEEP; exec cat"
    )
    try:
        doomed = native("split-window", "-d", "-P", "-F", "#{pane_id}", "sleep 15")

        async def run() -> None:
            async with tmux.connect(socket=socket) as client:
                pane = await client.watch_pane(healthy)
                await pane.wait_for("KEEP", timeout=5)
                native(
                    "set-hook", "-g", "after-refresh-client", f"kill-pane -t {doomed}"
                )
                with pytest.raises(ProtocolError, match="pane"):
                    await client.watch_pane(doomed)
                assert (
                    doomed
                    not in native("list-panes", "-a", "-F", "#{pane_id}").splitlines()
                )
                native("set-hook", "-gu", "after-refresh-client")
                again = await client.execute(
                    tmux.capture_pane(healthy, tmux_version=client.version)
                )
                assert "KEEP" in again.frame.text
                native("send-keys", "-t", healthy, "aftermath", "Enter")
                assert "aftermath" in (await pane.wait_for("aftermath", timeout=5)).text

        asyncio.run(run())
    finally:
        native("kill-server")


def test_pane_terminal_alternate_entry_inherits_primary_cursor_fidelity() -> None:
    """Alternate entry inherits primary cursor availability and clears wraps."""
    from libvt.contrib._tmux_client import _PaneTerminal

    primary = tmux.decode_capture(
        b"shell$ ",
        rows=4,
        cols=16,
        metadata={
            "pane_id": "%0",
            "alternate_on": 0,
            "cursor_y": 0,
            "cursor_x": 7,
            "cursor_flag": 1,
        },
    )
    term = _PaneTerminal(rows=4, cols=16, config=Config(profile=tmux.profile()))
    term._restore_pane(primary)
    term.feed(b"\x1b[?1049h\x1b[?25l\x1b[2J\x1b[1;5Hhi")

    alt_frame = term.frame
    assert alt_frame.buffer_kind == "alternate"
    assert alt_frame.cursor is not None
    assert alt_frame.cursor.position == (0, 6)
    assert alt_frame.cursor.visible is False
    assert "cursor_position" not in alt_frame.fidelity.unavailable
    assert alt_frame.fidelity.exact_cells is True
    assert alt_frame.fidelity.exact_wraps is True

    blind = tmux.decode_capture(
        b"shell$ ",
        rows=4,
        cols=16,
        metadata={"pane_id": "%0", "alternate_on": 0},
    )
    blind_term = _PaneTerminal(rows=4, cols=16, config=Config(profile=tmux.profile()))
    blind_term._restore_pane(blind)
    blind_term.feed(b"\x1b[?1049h")
    assert "cursor_position" in blind_term.frame.fidelity.unavailable
    assert blind_term.frame.cursor is None

    blind_term.feed(b"\x1bc")
    from libvt.frame import Fidelity

    assert blind_term.frame.fidelity == Fidelity()
    assert blind_term.frame.cursor is not None
    assert blind_term.frame.cursor.position == (0, 0)
    assert blind_term._primary_fidelity == Fidelity()
    assert blind_term._alternate_fidelity == Fidelity()


def test_pane_terminal_blind_cup_and_ris_fidelity() -> None:
    """CUP/HVP confirm cursor_position if origin_flag is known; RIS resets fidelity."""
    from libvt.contrib._tmux_client import _PaneTerminal
    from libvt.frame import Fidelity

    blind = tmux.decode_capture(
        b"shell$ ",
        rows=4,
        cols=16,
        metadata={"pane_id": "%0", "alternate_on": 0},
    )
    term = _PaneTerminal(rows=4, cols=16, config=Config(profile=tmux.profile()))
    term._restore_pane(blind)
    # Without origin_flag, CUP leaves cursor_position unconfirmed.
    term.feed(b"\x1b[2;4Hhello")
    assert "cursor_position" in term.frame.fidelity.unavailable
    assert term.frame.cursor is None

    # Confirming origin_flag and positioning via CUP clears cursor_position.
    term.feed(b"\x1b[?6l\x1b[2;4Hhello")
    assert "cursor_position" not in term.frame.fidelity.unavailable
    assert term.frame.cursor is not None
    assert term.frame.cursor.position == (1, 8)

    # HVP works immediately when origin_flag metadata was captured.
    origin_known = tmux.decode_capture(
        b"shell$ ",
        rows=4,
        cols=16,
        metadata={"pane_id": "%0", "alternate_on": 0, "origin_flag": 0},
    )
    hvp_term = _PaneTerminal(rows=4, cols=16, config=Config(profile=tmux.profile()))
    hvp_term._restore_pane(origin_known)
    hvp_term.feed(b"\x1b[3;2fx")
    assert "cursor_position" not in hvp_term.frame.fidelity.unavailable
    assert hvp_term.frame.cursor is not None
    assert hvp_term.frame.cursor.position == (2, 2)

    # RIS restores full primary and alternate fidelity.
    term.feed(b"\x1bc")
    assert term.frame.fidelity == Fidelity()
    assert term.frame.cursor is not None
    assert term.frame.cursor.position == (0, 0)
    assert term._primary_fidelity == Fidelity()
    assert term._alternate_fidelity == Fidelity()


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux unavailable")
def test_pane_observer_resync_keeps_source_scope_for_epoch_reason(
    tmp_path: pathlib.Path,
) -> None:
    """Resync replaces the baseline within the same scope for epoch changes."""
    socket = tmp_path / "resync-scope.sock"
    argv = ["tmux", "-f", "/dev/null", "-S", str(socket)]

    def native(*args: str) -> str:
        return subprocess.check_output([*argv, *args], text=True).strip()

    pane_id = native(
        "new-session", "-d", "-P", "-F", "#{pane_id}", "printf INIT; exec cat"
    )
    try:

        async def run() -> None:
            async with tmux.connect(socket=socket) as client:
                observer = await client.watch_pane(pane_id)
                await observer.wait_for("INIT", timeout=5)
                before = observer.frame.revision
                await observer.resync()
                changes = observer.changes_since(before)
                assert changes.full_repaint is True
                assert changes.reason == "epoch changed"

        asyncio.run(run())
    finally:
        native("kill-server")
