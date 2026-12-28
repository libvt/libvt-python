"""Host effects and ordinary device queries are independent."""

from __future__ import annotations

import dataclasses
import gzip
import json
import pathlib
import typing as t

import pytest

import libvt as vt
from libvt import events


@pytest.mark.parametrize("prefix", [b"", b"?"], ids=["ansi", "private"])
@pytest.mark.parametrize("selector", [b"", b"0"], ids=["omitted", "zero"])
def test_decrqm_selector_defaults_to_zero(prefix: bytes, selector: bytes) -> None:
    """Mode zero stays unrecognized when recognized ANSI and DEC modes are set."""
    term = vt.Terminal()
    term.feed(b"\x1b[4h\x1b[?1h")
    for byte in b"\x1b[" + prefix + selector + b"$p":
        term.feed(bytes((byte,)))
    assert term.take_replies() == b"\x1b[" + prefix + b"0;0$y"
    term.feed(b"\x1b[4$p\x1b[?1$p")
    assert term.take_replies() == b"\x1b[4;1$y\x1b[?1;1$y"


def test_termcap_list_and_requested_status_follow_working_modes() -> None:
    """Answer each capability in order while the published viewport is held."""
    term = vt.Terminal(rows=4, cols=14)
    term.feed(b'\x1bP$qs\x1b\\\x1b[?2026h\x1b[?69h\x1b[3;9s\x1b[1"q')
    term.feed(b'\x1bP$qs\x1b\\\x1bP$q"q\x1b\\')
    assert term.take_replies() == (b'\x1bP0$r\x1b\\\x1bP1$r3;9s\x1b\\\x1bP1$r1"q\x1b\\')
    term.feed(b"\x1bP+q;536D756C78;46;5463;524742;636f6c6f7273;;\x1b\\")
    assert term.take_replies() == (
        b"\x1bP1+r536d756c78=1b5b343a25703125646d\x1b\\"
        b"\x1bP0+r\x1b\\\x1bP1+r5463\x1b\\"
        b"\x1bP1+r524742=382f382f38\x1b\\\x1bP1+r636f6c6f7273=323536\x1b\\"
    )


def test_host_defaults_and_status_negotiation() -> None:
    """Host permissions and ordered Rex and CPR replies have independent gates."""
    received = []
    term = vt.Terminal(rows=4, cols=20, on_event=received.append)
    term.feed(
        b"\x1b]52;c;?\x07\x1b]52;c;UEFZ\x07\x1bPtmux;DATA\x1b\\\x1b]7501;?\x1b\\\x1b[6n"
    )
    assert not any(
        isinstance(v, (events.ClipboardRead, events.ClipboardWrite, events.Passthrough))
        for v in received
    )
    assert term.take_replies() == (
        b"\x1b]7501;?:states=idle,working,done,blocked,error:"
        b"kinds=permission,question,auth\x1b\\\x1b[1;1R"
    )
    policy = vt.Policy(emit_replies=False)
    term = vt.Terminal(config=vt.Config(policy=policy))
    term.feed(b"\x1b]7501;?\x07\x1b[6n")
    assert term.take_replies() == b""


def test_clipboard_single_use_reset_and_reply_budget() -> None:
    """A granted empty clipboard and an expired request have distinct outcomes."""
    requests = []
    term = vt.Terminal(
        config=vt.Config(
            policy=vt.Policy(clipboard_read="ask"),
            limits=dataclasses.replace(
                vt.Limits(), max_pending_requests=1, max_reply_bytes=20
            ),
        ),
        on_event=requests.append,
    )
    term.feed(b"\x1b]52;c;?\x07\x1b]52;c;?\x07\x1b[6n")
    read = next(r for r in requests if isinstance(r, events.ClipboardRead))
    read.reply("")
    assert term.take_replies() == b"\x1b[1;1R\x1b]52;c;\x1b\\"
    from libvt.errors import RequestExpired

    with pytest.raises(RequestExpired):
        read.reply("again")
    term.feed(b"\x1b]52;c;?\x07")
    read = requests[-1]
    term.reset()
    with pytest.raises(RequestExpired):
        read.decline()


def test_status_changes_only_on_an_accepted_mutation() -> None:
    """A status boundary stops at the terminator of a changed task."""
    from libvt.terminal import Boundary

    changed: list[events.Event] = []
    term = vt.Terminal(on_event=changed.append)
    active = b"\x1b]7501;state=working:id=ci:app=make\x07"
    blocked = b"\x1b]7501;state=blocked:id=ci/sign:kind=auth:msg=aGk\x07"
    term.feed(active + blocked)
    saved = term.frame
    selected = saved.statuses.most_urgent
    assert selected is not None
    assert (selected.id, selected.effective_app, selected.message) == (
        "ci/sign",
        "make",
        "hi",
    )
    ignored = blocked + b"\x1b]7501;state=working:id=ci:progress=101\x07"
    step = term.feed_until(ignored + b"Z", stop=Boundary.STATUS)
    assert step.at_end and not step.matched
    clear = b"\x1b]7501;state=clear:id=ci\x07"
    step = term.feed_until(clear + b"Q", stop=Boundary.STATUS)
    assert step.offset == len(clear) and step.matched == Boundary.STATUS
    assert not term.frame.statuses and len(saved.statuses) == 2
    removed = [
        e.id
        for e in changed
        if isinstance(e, events.StatusChanged) and e.status is None
    ]
    assert removed == ["ci", "ci/sign"]


@pytest.mark.parametrize("alternate", [True, False])
def test_current_output_tracks_a_command_without_prompt_zones(alternate: bool) -> None:
    """Command capture follows each publication even when no zone is retained."""
    limits = vt.Limits(max_shell_marks=20 if alternate else 0)
    term = vt.Terminal(rows=2, cols=8, config=vt.Config(limits=limits))
    term.feed((b"\x1b[?1049h" if alternate else b"") + b"\x1b]133;C\x07")
    term.feed(b"hello")
    first = term.frame
    term.feed(b"!")
    for frame, text in ((first, "hello"), (term.frame, "hello!")):
        assert not frame.prompt_zones and frame.text == text
        command = frame.shell.current
        assert command is not None and command.output is not None
        assert command.output.text == text


def test_prompt_fallback_and_process_exit_are_separate_lifecycle_events() -> None:
    """A primary prompt and direct exit prune active tasks, preserving done tasks."""
    from libvt.terminal import Boundary

    term = vt.Terminal()
    term.feed(b"\x1b]9;4;1;63\x07\x1b]133;A;k=s\x07")
    assert term.frame.statuses[""].progress == 63
    prompt = b"\x1b]633;A\x07"
    result = term.feed_until(prompt + b"!", stop=Boundary.PROMPT_MARK | Boundary.STATUS)
    assert result.offset == len(prompt)
    assert result.matched == Boundary.STATUS | Boundary.PROMPT_MARK
    done = b"\x1b]7501;state=done:id=ci\x07"
    term.feed(done + b"\x1b]7501;state=blocked:id=ci/prompt\x07")
    with term.record() as recording:
        term.notify_process_exit()
    assert tuple(term.frame.statuses) == ("ci",)
    assert recording.replay().frame == term.frame
    stop = term.feed_until(b"\x1bcNEXT", stop=Boundary.STATUS)
    assert stop.offset == 2 and stop.matched == Boundary.STATUS


def test_native_child_exit_prunes_published_active_tasks() -> None:
    """The direct process watcher publishes completion of foreground work."""
    import sys

    code = (
        "import os,sys;"
        "os.write(1,b'\\x1b]7501;state=working:id=job\\x07READY');"
        "sys.stdin.readline()"
    )
    with vt.spawn([sys.executable, "-u", "-c", code]) as process:
        ready = process.wait_for("READY", timeout=5)
        assert "job" in ready.statuses
        process.send_text("\r")
        assert process.wait_exit(timeout=5) == 0
        assert not process.frame.statuses and "job" in ready.statuses


def test_invalid_directory_and_remote_paths_are_lexical() -> None:
    """Malformed guest input cannot interrupt display or acquire a local authority."""
    import pathlib

    from libvt.host import directory_path

    seen: list[events.Event] = []
    t = vt.Terminal(on_event=seen.append)
    t.feed(b"\x1b]7;file://[bad/path\x07OK")
    assert t.frame.text == "OK"
    directory = t.frame.cwd
    assert directory and directory.raw == b"file://[bad/path"
    assert directory_path(directory, flavor="posix", authorities=()) is None
    t.feed(b"\x1b]7;file://builder/work/%E7%95%8C\x07")
    remote = t.frame.cwd
    assert remote and remote.authority == "builder"
    assert directory_path(remote, flavor="posix", authorities=()) is None
    assert directory_path(
        remote, flavor="posix", authorities=("builder",)
    ) == pathlib.PurePosixPath("/work/界")
    t.feed(b"\x1b]633;P;Cwd=C:\\work\\x20dir;nonce\x07")
    win = t.frame.cwd
    assert win and win.family == "OSC 633" and win.raw == b"C:\\work\\x20dir"
    assert directory_path(
        win, flavor="windows", authorities=()
    ) == pathlib.PureWindowsPath(r"C:\work dir")
    t.feed(b"\x1b]9;9;\\\\builder\\share\\p\x07")
    unc = t.frame.cwd
    assert unc and unc.authority == "builder"
    assert directory_path(unc, flavor="windows", authorities=()) is None
    assert directory_path(
        unc, flavor="windows", authorities=("builder",)
    ) == pathlib.PureWindowsPath(r"\\builder\share\p")
    t.feed(b"\x1b]7;file:///tmp/%ff\x07")
    assert (
        t.frame.cwd
        and directory_path(t.frame.cwd, flavor="posix", authorities=()) is None
    )
    assert isinstance(seen[-1], events.DirectoryChanged)


def test_nested_reported_commands_retain_logical_output_and_deduplicate_marks() -> None:
    """A nested completion restores the outer command and reports incomplete output."""
    seen: list[events.Event] = []
    term = vt.Terminal(rows=4, cols=6, on_event=seen.append)

    def mark(n: int, args: str) -> None:
        term.feed(f"\x1b]{n};{args}\x07".encode())

    mark(633, "E;outer;nonce1")
    mark(133, "A")
    mark(633, "A")
    mark(633, "C")
    term.feed(b"OUT\r\n")
    mark(633, "A")
    mark(633, r"E;make\x20all;nonce2")
    mark(633, "C")
    term.feed(b"abcdefgh")
    term.resize(rows=4, cols=5)
    in_progress = term.frame.shell.current
    assert in_progress and in_progress.text == "make all"
    assert in_progress.output.text == "abcdefgh" and not in_progress.output.complete
    mark(633, "D")
    mark(133, "D;7")
    inner = term.frame.shell.last_finished
    assert inner and (inner.text, inner.exit_code) == ("make all", 7)
    assert inner.output.complete and inner.output.text == "abcdefgh"
    assert term.frame.shell.current and term.frame.shell.current.text == "outer"
    term.feed(b"\r\nEND")
    mark(133, "D;0")
    outer = term.frame.shell.last_finished
    assert outer and outer.output.complete and outer.output.text == "OUT\nabcdefgh\nEND"
    assert term.frame.shell.commands == (inner, outer)
    assert [e.text for e in seen if isinstance(e, events.CommandReported)] == [
        "outer",
        "make all",
    ]
    assert [e.nonce for e in seen if isinstance(e, events.CommandReported)] == [
        "nonce1",
        "nonce2",
    ]
    assert [e.kind for e in seen if isinstance(e, events.PromptMark)] == [
        "A",
        "C",
        "A",
        "C",
        "D",
        "D",
    ]

    term = vt.Terminal(rows=2, cols=6, config=vt.Config(scrollback=0))
    mark(633, "C")
    term.feed(b"old\r\ntwo\r\nthree")
    mark(633, "D;0")
    clipped = term.frame.shell.last_finished
    assert (
        clipped and not clipped.output.complete and clipped.output.text == "two\nthree"
    )


def test_resumed_command_and_reported_shell_properties() -> None:
    """A checkpoint taken during a reported command resumes its unfinished output."""
    seen: list[events.Event] = []
    term = vt.Terminal(rows=2, cols=5, on_event=seen.append)
    term.feed(b"\x1b]633;P;IsWindows=False;tag\x07\x1b]633;E;build\x07\x1b]633;C\x07ab")
    assert events.ShellPropertyChanged("IsWindows", "False") in seen
    other = vt.Terminal.resume(term.checkpoint())
    for subject in (term, other):
        subject.feed(b"cdef\x1b]633;D;0\x07")
        done = subject.frame.shell.last_finished
        assert done and done.text == "build" and done.output.text == "abcdef"
        assert done.output.complete


def test_named_profile_queries_and_tmux_version_gates() -> None:
    """The emulated program sees the identity and capabilities of its chosen profile."""
    from libvt import profiles
    from libvt.contrib import tmux

    queries = b"\x1b[c\x1b[>c\x1b[>q\x1b[>1u\x1b[?u\x1b[>4;2m\x1b[?4m\x1b]7501;?\x07"
    kitty = vt.Terminal(config=vt.Config(profile=profiles.KITTY))
    kitty.feed(queries)
    assert (
        kitty.take_replies()
        == b"\x1b[?62;c\x1b[>1;4000;29c\x1bP>|kitty(0.40.0)\x1b\\\x1b[?1u"
    )
    inner = vt.Terminal(
        rows=2,
        cols=5,
        config=vt.Config(profile=tmux.profile("next-3.9", sixel=True, clipboard=True)),
    )
    inner.feed(queries)
    assert (
        inner.take_replies()
        == b"\x1b[?1;2;4;52c\x1b[>84;0;0c\x1bP>|tmux next-3.9\x1b\\"
        b"\x1b[>4;2m\x1b]7501;?\x07"
    )
    inner.feed(b"one\r\ntwo\r\nthree\x1b[?1049hflash\x1bc")
    assert inner.frame.buffer_kind == "alternate"
    prior = inner.working_frame(buffer="primary")
    assert prior.lines == ("two", "three") and [r.text for r in prior.history] == [
        "one"
    ]
    inner.feed(b"\x1b[?1049l")
    assert inner.frame.lines == ("two", "three")
    inner = vt.Terminal(rows=2, cols=5, config=vt.Config(profile=tmux.profile("3.4")))
    inner.feed(b"1234X\x1b[2b\x1bP$q q\x1b\\")
    assert inner.frame.lines == ("1234X", "") and inner.take_replies() == b""


def test_graphics_register_queries_reset_and_recipient_limits() -> None:
    """SIXEL registers persist through DECSTR and reset under RIS."""
    from libvt.frame import CellPixels

    t = vt.Terminal(rows=2, cols=5, cell_pixels=CellPixels(7, 13))
    t.feed(b"\x1b[?1;3;512S\x1b[?2;3;700;400S\x1b[!p\x1b[?1;1S\x1b[?2;1S")
    assert (
        t.take_replies()
        == b"\x1b[?1;0;512S\x1b[?2;0;700;400S\x1b[?1;0;512S\x1b[?2;0;700;400S"
    )
    t.feed(b"\x1bc\x1b[?1;1S\x1b[?2;1S\x1b[?99;1S\x1b[?1;9S")
    assert t.take_replies() == b"\x1b[?1;0;256S\x1b[?2;0;35;26S\x1b[?99;1S\x1b[?1;2S"


def test_host_theme_and_guest_palette_have_separate_lifetimes() -> None:
    """The current host theme is revealed when a guest removes an override."""
    term = vt.Terminal(rows=2, cols=6)
    term.feed(
        b"\x1b[31mX\x1b[?2026h\x1b]4;1;#112233;2;rgb:a/b/c\x07\x1b]11;#abcdef\x07"
    )
    old = term.frame
    assert old.appearance.colors(old[0, 0]) == ((205, 0, 0), (30, 30, 30))
    assert term.working_frame().appearance.colors(old[0, 0]) == (
        (17, 34, 51),
        (171, 205, 239),
    )
    term.feed(b"\x1b[?2026l\x1b[?2031h")
    base = old.appearance.theme
    host = base.replace(
        palette_overrides={1: (200, 10, 20), 2: (10, 180, 30)},
        background=(250, 250, 250),
        scheme="light",
    )
    term.set_theme(host)
    term.set_theme(host)
    assert term.take_replies() == b"\x1b[?997;2n"
    assert term.frame.appearance.colors(term.frame[0, 0]) == (
        (17, 34, 51),
        (171, 205, 239),
    )
    term = vt.Terminal.resume(term.checkpoint())
    term.feed(
        b"\x1b]104;1;999\x07\x1b]111;extra\x07\x1b]4;1;?;2;?\x07\x1b]10;?;?;?\x1b\\"
    )
    assert term.take_replies() == (
        b"\x1b]4;1;rgb:c8c8/0a0a/1414\x07\x1b]4;2;rgb:aaaa/bbbb/cccc\x07"
        b"\x1b]10;rgb:e5e5/e5e5/e5e5\x1b\\\x1b]11;rgb:abab/cdcd/efef\x1b\\"
        b"\x1b]12;rgb:e5e5/e5e5/e5e5\x1b\\"
    )
    term.feed(b"\x1b[!p\x1b]4;2;?\x07\x1b]111\x07\x1b]11;?\x07")
    assert (
        term.take_replies()
        == b"\x1b]4;2;rgb:0a0a/b4b4/1e1e\x07\x1b]11;rgb:fafa/fafa/fafa\x07"
    )
    term.feed(b"\x1b]4;1;#ffffff;bad;?;2;#000000\x07\x1b]4;2;?\x07")
    assert term.take_replies() == b"\x1b]4;2;rgb:0a0a/b4b4/1e1e\x07"
    term.feed(b"\x1bc")
    assert term.frame.appearance.theme == host


def test_desktop_notifications_follow_the_guest_protocol_and_budget() -> None:
    """An opt-in host receives complete bounded desktop notifications."""
    import base64

    seen: list[events.Event] = []
    term = vt.Terminal(
        config=vt.Config(
            policy=vt.Policy(allow_notification_queries=True),
            limits=vt.Limits(max_pending_notifications=2, max_notification_bytes=64),
        ),
        on_event=seen.append,
    )
    term.feed("\x1b]9;Build\u202eok\x07".encode())
    term.feed(
        b"\x1b]9;1;100\x07\x1b]9;5\x07\x1b]9;4;foo\x07\x1b]777;notify;Test;step;2\x07"
    )
    jp = "日本".encode()
    for chunk in (jp[:4], jp[4:]):
        term.feed(
            b"\x1b]99;i=id:d=0:e=1:p=title:u=2;"
            + base64.b64encode(chunk).rstrip(b"=")
            + b"\x1b\\"
        )
    from libvt.errors import CheckpointError

    checkpoint = term.checkpoint()
    with pytest.raises(CheckpointError, match="notifications"):
        vt.Terminal.resume(checkpoint, limits=vt.Limits(max_pending_notifications=0))
    term = vt.Terminal.resume(checkpoint, on_event=seen.append)
    term.feed(b"\x1b]99;i=id:d=0:p=body;finished\x1b\\\x1b]99;i=id:p=icon;ignored\x07")
    term.feed(b"\x1b]99;i=q:p=?;?\x07")
    assert term.take_replies() == b"\x1b]99;i=q:p=?;p=title,body:a=focus:u=0,1,2\x07"
    assert [e for e in seen if isinstance(e, events.Notification)] == [
        events.Notification("", "Build\\u202eok", "normal", source="OSC 9"),
        events.Notification("", "4;foo", "normal", source="OSC 9"),
        events.Notification("Test", "step;2", "normal", source="OSC 777"),
        events.Notification(
            "日本", "finished", "high", source="OSC 99", notification_id="id"
        ),
    ]
    seen.clear()
    term = vt.Terminal(
        config=vt.Config(
            limits=vt.Limits(max_pending_notifications=1, max_notification_bytes=10)
        ),
        on_event=seen.append,
    )
    term.feed(
        b"\x1b]99;i=1:d=0;first\x07\x1b]99;i=2:d=0;next\x07\x1b]99;i=1:p=body;end\x07"
    )
    term.feed(b"\x1bc\x1b]99;i=2:p=body;after RIS\x07\x1b]9;" + b"\1" * 10 + b"\x07")
    notifications = [e for e in seen if isinstance(e, events.Notification)]
    assert [(n.title, n.body) for n in notifications] == [
        ("", "end"),
        ("", "after RIS"),
        ("", "\\x01\\x01"),
    ]
    seen.clear()
    muted = vt.Terminal(
        config=vt.Config(policy=vt.Policy(allow_notifications=False)),
        on_event=seen.append,
    )
    muted.feed(b"\x1b]9;X\x07\x1b]99;i=q:p=?;?\x07\x1b]777;notify;X;Y\x07")
    assert not seen and not muted.take_replies()


def test_window_title_icon_and_bounded_saved_titles() -> None:
    """Saving and restoring a title keeps the icon independent."""
    seen: list[events.Event] = []
    term = vt.Terminal(
        config=vt.Config(policy=vt.Policy(allow_title_report=True)),
        on_event=seen.append,
    )
    term.feed(b"\x1b]0;both\x07\x1b[22t\x1b]1;icon\x07\x1b]2;win\x07\x1b[23t")
    term.feed(b"\x1b]1;saved\x07\x1b[22;1t\x1b]2;kept\x07\x1b]1;temp\x07\x1b[23;1t")
    titles = [e for e in seen if isinstance(e, events.TitleChanged)]
    assert [(e.title, e.target) for e in titles] == [
        ("both", "both"),
        ("icon", "icon"),
        ("win", "window"),
        ("both", "both"),
        ("saved", "icon"),
        ("kept", "window"),
        ("temp", "icon"),
        ("saved", "icon"),
    ]
    assert term.frame.title == "kept" and term.frame.icon_title == "saved"
    term.feed("\x1b]2;a\\b界\x07\x1b[21t".encode())
    assert term.take_replies() == b"\x1b]lab\x1b\\"


@pytest.mark.parametrize(
    ("mode", "initial", "write", "off", "on"),
    [
        (4, b"ABC\x1b[1;2H", b"X", ("AXC", ""), ("AXBC", "")),
        (20, b"AB", b"\nX", ("AB", "  X"), ("AB", "X")),
    ],
)
@pytest.mark.parametrize("enabled", [False, True])
def test_private_selector_cannot_toggle_or_report_ansi_modes(
    mode: int,
    initial: bytes,
    write: bytes,
    off: tuple[str, str],
    on: tuple[str, str],
    enabled: bool,
    tmp_path: pathlib.Path,
) -> None:
    """Keep the ANSI setting and an adjacent valid private setting across reload."""
    from libvt.recording import Checkpoint

    limits = vt.Limits(max_continuation_bytes=16)
    term = vt.Terminal(rows=2, cols=7, config=vt.Config(limits=limits))
    term.feed(initial)
    flag = 10000 + mode
    term.feed(f"\x1b[{mode}{'h' if enabled else 'l'}".encode())
    term.feed(f"\x1b[?{flag};2004{'l' if enabled else 'h'}".encode())
    term.feed(f"\x1b[{mode}$p\x1b[?{flag}$".encode())
    path = tmp_path / "modes.vtcp"
    term.checkpoint().save(path)
    for session in (term, vt.Terminal.resume(Checkpoint.load(path, limits=limits))):
        session.feed(b"p" + write)
        assert session.frame.lines == (on if enabled else off)
        assert (flag in session.frame.modes) == enabled
        assert (2004 in session.frame.modes) != enabled
        assert session.take_replies() == (
            f"\x1b[{mode};{1 if enabled else 2}$y\x1b[?{flag};0$y".encode()
        )


def test_ansi_modes_ignore_private_save_restore_and_other_selectors() -> None:
    """Named and bulk private restores leave the two standard modes alone."""
    term = vt.Terminal(rows=1, cols=7)
    term.feed(b"\x1b[?7;10004;10020s\x1b[?s\x1b[4;20h\x1b[?7l")
    term.feed(b"\x1b[?7;10004;10020r\x1b[?r\x1b[>4;20l\x1b[=4;20l\x1b[<4;20l")
    assert {7, 10004, 10020} <= term.frame.modes
    term.feed(b"\x1b[4;20l\x1b[?10004;10020h\x1b[>4;20h\x1b[=4;20h\x1b[<4;20h")
    assert not {10004, 10020}.intersection(term.frame.modes)
    term.feed(b"\x1b[4;20h\x1bc\x1b[4$p\x1b[20$p\x1b[?10004$p\x1b[?10020$p")
    assert term.take_replies() == b"\x1b[4;2$y\x1b[20;2$y\x1b[?10004;0$y\x1b[?10020;0$y"


def test_named_private_modes_restore_only_saved_values(tmp_path: pathlib.Path) -> None:
    """Preserve recorded off bits, skip unsaved bits and replay both after reload."""
    from libvt.recording import Checkpoint

    term = vt.Terminal(rows=3, cols=8)
    term.feed(b"\x1b[?66h\x1b[?66;2004s\x1b[?66l\x1b[?2004;1004h\x1b[2;4H")
    path = tmp_path / "private.vtcp"
    term.checkpoint().save(path)
    for observer in (term, term.fork(), vt.Terminal.resume(Checkpoint.load(path))):
        observer.feed(b"\x1b[?66;2004;1004;6r\x1b[?66$p\x1b[?2004$p\x1b[?1004$p\x1b[6n")
        assert (
            observer.take_replies()
            == b"\x1b[?66;1$y\x1b[?2004;2$y\x1b[?1004;1$y\x1b[2;4R"
        )
        observer.feed(b"\x1b[?66l\x1b[!p\x1b[?r\x1b[?66$p")
        assert observer.take_replies() == b"\x1b[?66;1$y"
        observer.feed(b"\x1bc\x1b[?2004h\x1b[?2004r\x1b[?2004$p")
        assert observer.take_replies() == b"\x1b[?2004;1$y"


def test_all_private_modes_skip_cursor_and_transient_hold() -> None:
    """Restore a mouse group and a saved buffer without homing an unchanged cursor."""
    from libvt.contrib import tmux

    term = vt.Terminal(rows=3, cols=8)
    term.feed(b"\x1b[?1002;1006h\x1b[?1049hAB\x1b[?2026h\x1b[?s\x1b[?2026l")
    term.feed(b"\x1b[?1003;1016h\x1b[?r\x1b[?47$p\x1b[?1049$p\x1b[6n")
    assert term.take_replies() == b"\x1b[?47;2$y\x1b[?1049;1$y\x1b[1;3R"
    assert not term.sync_hold
    assert (term.input_state.mouse_tracking, term.input_state.mouse_encoding) == (
        1002,
        1006,
    )
    term.feed(b"\x1b[?47s\x1b[?1049l\x1b[?1047r\x1b[?1047$p")
    assert term.take_replies() == b"\x1b[?1047;1$y"
    assert term.frame.buffer_kind == "alternate" and term.frame.text == ""
    term.feed(b"\x1b[2;6H\x1b[?1048h\x1b[?1048s\x1b[3;1H\x1b[?1048r\x1b[6n")
    assert term.take_replies() == b"\x1b[3;1R"
    tm = vt.Terminal(config=vt.Config(profile=tmux.PROFILE))
    tm.feed(b"\x1b[?25s\x1b[?25l\x1b[?25r\x1b[?25$p")
    assert tm.take_replies() == b"\x1b[?25;2$y"


def test_restored_reverse_wrap_and_sixel_display() -> None:
    """A saved private mode drives both cursor motion and SIXEL placement."""
    from libvt.frame import CellPixels, Rect

    term = vt.Terminal(rows=4, cols=4, cell_pixels=CellPixels(8, 16))
    term.feed(b"\x1b[?45;80h\x1b[?45;80s\x1b[?45;80l\x1b[?45;80r")
    term.feed(b"abcd!\x1b[2;1H\b\x1b[6n")
    assert term.take_replies() == b"\x1b[1;4R"
    term.feed(b'\x1b[3;3H\x1bPq"1;1;16;16#1!16~\x1b\\\x1b[6n')
    assert term.frame.graphics[0].rect == Rect(0, 0, 1, 2)
    assert term.take_replies() == b"\x1b[3;3R"


def test_older_checkpoint_retains_named_mode_resets(tmp_path: pathlib.Path) -> None:
    """Replay pending CUP and explicitly saved on/off modes from the 22f2f2dc wheel."""
    from libvt.recording import Checkpoint

    source = pathlib.Path(__file__).parent / "data/published-22f2f2dc-private.vtcp.gz"
    path = tmp_path / "previous.vtcp"
    path.write_bytes(gzip.decompress(source.read_bytes()))
    limits = vt.Limits(max_continuation_bytes=16)
    term = vt.Terminal.resume(Checkpoint.load(path, limits=limits), limits=limits)
    assert term.frame.prompt_zones == ()
    term.feed(
        b"3HX\x1b[?2004;1004h\x1b[?66;2004;1004r\x1b[?66$p\x1b[?2004$p\x1b[?1004$p"
    )
    assert term.frame.lines == ("ok", "  X")
    assert term.take_replies() == b"\x1b[?66;1$y\x1b[?2004;2$y\x1b[?1004;2$y"
    term.feed(b"\x1bc\x1b[?1004h\x1b[?1004r\x1b[?1004$p")
    assert term.take_replies() == b"\x1b[?1004;1$y"


def test_bulk_restore_orders_column_controls_and_preserves_untouched_hold() -> None:
    """Restore permission and preserve-content before resizing to 132 columns."""
    term = vt.Terminal(rows=3, cols=80)
    term.feed(b"\x1b[?40;95;3hkeep\x1b[?s\x1b[?3;40l")
    assert term.frame.cols == 80 and term.frame[0].text == "keep"
    term.feed(b"\x1b[?r")
    assert term.frame.cols == 132 and term.frame[0].text == "keep"
    term.feed(b"\x1b[?2026h\x1b[?2026s\x1b[?2026l\x1b[?r")
    assert not term.sync_hold
    term.feed(b"\x1b[?2026r")
    assert term.sync_hold is not None
    term.feed(b"\x1b[?2026l\x1b[?8l\x1b[!p\x1b[?8$p")
    assert term.take_replies() == b"\x1b[?8;1$y"


def test_profile_mode_support_and_independent_cursor_slot() -> None:
    """Column, pointer and cursor replies agree with the profiled command effects."""
    from libvt import profiles
    from libvt.contrib import tmux

    tm = vt.Terminal(rows=4, cols=96, config=vt.Config(profile=tmux.PROFILE))
    tm.feed(
        b"\x1b[2;4r\x1b[?6h\x1b[2;3Hpanel\x1b[?40;95;3h\x1b[?3$p\x1b[?40$p\x1b[?95$p"
    )
    assert tm.take_replies() == b"\x1b[?3;4$y\x1b[?40;0$y\x1b[?95;0$y"
    assert tm.frame.cols == 96 and tm.frame.text == "" and tm.frame.cursor
    assert tm.frame.cursor.position == (1, 0)
    tm.feed(
        b"\x1b[?6l\x1b[3;1H\x1b7\x1b[1;5H\x1b[?1048h\x1b[?1048$p\x1b[3;3H\x1b[?1049h"
    )
    tm = tm.fork()
    tm.feed(b"\x1b[?1049l\x1b8\x1b[6n\x1b[2;5H\x1b[5;10s\x1b[4;7H\x1b[u\x1b[6n")
    assert tm.take_replies() == b"\x1b[?1048;0$y\x1b[3;1R\x1b[2;5R"

    linux = vt.Terminal(
        rows=4, cols=88, config=vt.Config(profile=profiles.LINUX_CONSOLE)
    )
    linux.feed(b"\x1b[2;5HSTAY\x1b[?40;3h\x1b[?3$p\x1b[?40$p\x1b[6n")
    assert linux.frame.cols == 88 and linux.frame[1].text == "    STAY"
    assert linux.take_replies() == b"\x1b[?3;0$y\x1b[?40;0$y\x1b[2;9R"

    base = vt.Config()
    protocols = tuple(
        item for item in base.profile.input.mouse_protocols if item != "pixel"
    )
    input_profile = dataclasses.replace(base.profile.input, mouse_protocols=protocols)
    supported = dataclasses.replace(base.profile, input=input_profile)
    term = vt.Terminal(config=vt.Config(profile=supported))
    term.feed(b"\x1b[?1016h\x1b[?1016$p")
    assert (
        term.take_replies() == b"\x1b[?1016;0$y"
        and term.input_state.mouse_encoding == 0
    )


def test_deccolm_reset_and_retained_export() -> None:
    """132-column frames repaint at column 132 after the originating terminal resets."""
    base = vt.Config()
    screen = dataclasses.replace(base.profile.screen, column_change="always")
    profile = dataclasses.replace(base.profile, screen=screen)
    term = vt.Terminal(rows=3, cols=96, config=vt.Config(profile=profile))
    term.feed(b"\x1b[?3h\x1b[1;125HEDGE132!")
    saved = term.frame
    assert saved.cols == 132 and saved[0].text.endswith("EDGE132!")
    term.feed(b"\x1bc")
    assert term.frame.cols == 80 and 3 not in term.frame.modes
    receiver = vt.Terminal(rows=3, cols=80)
    receiver.feed(saved.to_vt())
    assert receiver.frame.cols == 132 and receiver.frame[0].text.endswith("EDGE132!")
    assert 3 in receiver.frame.modes and 40 not in receiver.frame.modes
    retained = vt.Terminal(rows=3, cols=94)
    retained.feed(b"x\x1bc")
    assert retained.frame.cols == 94


@pytest.mark.parametrize(
    ("identity", "expected"),
    [
        ("default", (2, 2, 2, 2, 2, 2)),
        ("tmux", (4, 0, 0, 0, 0, 2)),
        ("clear", (4, 0, 0, 2, 2, 2)),
        ("ignore", (0, 0, 0, 2, 2, 2)),
        ("no-pixels", (2, 2, 2, 2, 2, 0)),
    ],
)
def test_private_mode_query_and_mutation_share_the_profile(
    identity: str, expected: tuple[int, ...]
) -> None:
    """Six profile-gated private modes report their supported set/reset state."""
    from libvt.contrib import tmux

    profile = vt.Config().profile
    if identity == "tmux":
        profile = tmux.PROFILE
    if identity in ("clear", "ignore"):
        screen = dataclasses.replace(
            profile.screen, column_change="clear" if identity == "clear" else "ignore"
        )
        profile = dataclasses.replace(profile, screen=screen)
    if identity == "no-pixels":
        protocols = tuple(p for p in profile.input.mouse_protocols if p != "pixel")
        profile = dataclasses.replace(
            profile, input=dataclasses.replace(profile.input, mouse_protocols=protocols)
        )
    term = vt.Terminal(rows=3, cols=10, config=vt.Config(profile=profile))
    for n, code in zip((3, 40, 95, 69, 1048, 1016), expected, strict=True):
        query = f"\x1b[?{n}$p".encode()
        term.feed(query)
        assert term.take_replies() == f"\x1b[?{n};{code}$y".encode()
        if code != 2:
            term.feed(f"\x1b[?{n}h".encode() + query)
            assert n not in term.frame.modes
            assert term.take_replies() == f"\x1b[?{n};{code}$y".encode()


def test_erase_receiver_sees_ordered_ranges_in_the_held_working_screen() -> None:
    """ED and EL report the physical rectangles and preserve the held publication."""
    seen: list[tuple[events.Erased, tuple[str, ...], tuple[str, ...]]] = []

    def receive(event: events.Event) -> None:
        if isinstance(event, events.Erased):
            seen.append((event, term.frame.lines, term.working_frame().lines))

    term = vt.Terminal(rows=3, cols=5, on_event=receive)
    term.feed(b"aaaaa\r\nbbbbb\r\nccccc")
    held = term.frame
    term.feed(b"\x1b[?2026h\x1b[2;3H\x1b[J")
    assert [e.rect for e, _, _ in seen] == [(1, 2, 1, 3), (2, 0, 1, 5)]
    assert all(e.cause == "ed" and e.active_is_alt is False for e, _, _ in seen)
    assert [working for _, _, working in seen] == [
        ("aaaaa", "bb", "ccccc"),
        ("aaaaa", "bb", ""),
    ]
    assert all(frame == held.lines for _, frame, _ in seen)
    term.feed(b"\x1b[1K\x1b[?2026l")
    assert seen[-1][0].rect == (1, 0, 1, 3)
    assert seen[-1][0].cause is events.EraseCause.EL
    assert term.frame.lines == ("aaaaa", "", "")
    assert events.Erased(seen[-1][0].rect) == seen[-1][0]


def test_scroll_erase_receiver_uses_margins_and_the_chosen_buffer() -> None:
    """Only the newly exposed scroll band is erased by movement or auto-wrap."""
    seen: list[events.Event] = []
    t = vt.Terminal(rows=5, cols=9, on_event=seen.append)
    t.feed(b"\x1b[?1049h\x1b[?69h\x1b[3;7s\x1b[2;4r\x1b[4;3H\n")
    t.feed(b"\x1b[2;3H\x1bM\x1b[99S\x1b[3;4H\x1b[99L\x1b[99M")
    t.feed(b"\x1b[4;7HAB\x1b[?1049l")
    assert [
        (e.rect, e.cause, e.active_is_alt) for e in seen if isinstance(e, events.Erased)
    ] == [
        ((3, 2, 1, 5), "scroll", True),
        ((1, 2, 1, 5), "scroll", True),
        ((1, 2, 3, 5), "scroll", True),
        ((2, 2, 2, 5), "scroll", True),
        ((2, 2, 2, 5), "scroll", True),
        ((3, 2, 1, 5), "scroll", True),
    ]
    seen.clear()
    t.feed(b"\x1b[?69h\x1b[3;7s\x1b[2;4r\x1b[4;1H\n\x1b[2;1H\x1bM\x1b[L\x1b[M")
    assert not seen
    t.feed(b"\x1b[?1049h\x1bc")
    assert [
        (e.rect, e.cause, e.active_is_alt) for e in seen if isinstance(e, events.Erased)
    ] == [((0, 0, 5, 9), "reset", False)]


def test_erasure_noops_do_not_generate_false_receipts() -> None:
    """Mode switches, history clear and phantom cells produce no erase."""
    from libvt.contrib import tmux

    seen: list[events.Event] = []
    t = vt.Terminal(
        rows=2, cols=4, config=vt.Config(profile=tmux.PROFILE), on_event=seen.append
    )
    t.feed(b"\x1b[?1049h\x1b[?1049l\x1b[3J\x1b[?22J\x1b[9K\x1b[9J\x1b[!p")
    t.feed(b"\x1b#8\x1b[H\x1b[@\x1b[P\x1b[1;4H!\x1b[K\x1b[99X")
    assert not [e for e in seen if isinstance(e, events.Erased)]
    assert t.frame[0, 3].text == "!"
    t.feed(b"\x1b[?1049h\x1bc")
    resets = [e for e in seen if isinstance(e, events.Erased)]
    assert (
        len(resets) == 1
        and resets[0].cause == "reset"
        and resets[0].active_is_alt is True
    )


def test_oversize_graphic_scroll_emits_one_bounded_rectangle_before_placement() -> None:
    """One tall SIXEL can scroll by several viewports but emits one exposed band."""
    from libvt.frame import CellPixels

    seen: list[events.Event] = []
    t = vt.Terminal(rows=4, cols=8, cell_pixels=CellPixels(8, 16), on_event=seen.append)
    t.feed(b'\x1b[3;1H\x1bPq"1;1;16;128#1~\x1b\\')
    assert [type(e) for e in seen] == [events.Erased, events.GraphicChanged]
    cleared = seen[0]
    assert isinstance(cleared, events.Erased)
    assert cleared.rect == (0, 0, 4, 8) and cleared.cause == "scroll"


def test_ed1_receiver_can_inspect_the_prefix_and_decline_a_guest_resize() -> None:
    """The complete ED1 is visible in both callbacks, before the later size request."""
    seen: list[tuple[events.Event, tuple[str, ...]]] = []

    def receive(event: events.Event) -> None:
        seen.append((event, term.working_frame().lines))

    term = vt.Terminal(rows=3, cols=5, on_event=receive)
    term.feed(b"AAAAA\r\nBBBBB\r\nCCCCC\x1b[2;3H\x1b[1J\x1b[8;4;9t")
    assert len(seen) == 3
    first, second, request = (e for e, _ in seen)
    assert isinstance(first, events.Erased) and first.rect == (0, 0, 1, 5)
    assert isinstance(second, events.Erased) and second.rect == (1, 0, 1, 3)
    assert isinstance(request, events.WindowResizeRequested) and request.size == (4, 9)
    assert all(lines == ("", "   BB", "CCCCC") for _, lines in seen)
    assert term.frame.size == (3, 5)


def test_notification_router_uses_protocol_and_urgency_without_parsing_labels() -> None:
    """Route original OSC values while retaining the packet's notification fields."""
    import typing

    from libvt.events import (
        KnownEvent,
        Notification,
        NotificationSource,
        NotificationUrgency,
    )

    class AppEvent(events.Event):
        pass

    known = typing.get_args(KnownEvent.__value__)
    assert AppEvent not in known
    log: list[events.Event] = []
    term = vt.Terminal(on_event=log.append)
    term.feed(b"\x1b]9;plain\x07\x1b]777;notify;CI;body;more\x07")
    term.feed(b"\x1b]99;i=x:d=0:u=2;build\x07\x1b]99;i=x:p=body;ready\x07")
    term.feed(b"\x1b]99;u=0;idle\x07\x1b[1K\x07")
    assert all(type(event) in known for event in log)
    receipts = [e for e in log if isinstance(e, Notification)]
    assert [e.protocol for e in receipts] == [
        NotificationSource.OSC_9,
        NotificationSource.OSC_777,
        NotificationSource.OSC_99,
        NotificationSource.OSC_99,
    ]
    assert [e.source for e in receipts] == ["OSC 9", "OSC 777", "OSC 99", "OSC 99"]
    assert receipts[0] == Notification(source=NotificationSource.OSC_9, body="plain")
    assert receipts[1] == Notification("CI", "body;more", "normal", source="OSC 777")
    assert receipts[2] == Notification(
        source=NotificationSource.OSC_99,
        title="build",
        body="ready",
        notification_id="x",
        urgency=NotificationUrgency.HIGH,
    )
    assert receipts[3].urgency is NotificationUrgency.LOW
    assert [e.urgency.value for e in receipts if e.urgency] == [
        "normal",
        "normal",
        "high",
        "low",
    ]
    assert [e.protocol.value for e in receipts if e.protocol] == [
        "osc_9",
        "osc_777",
        "osc_99",
        "osc_99",
    ]
    anonymous = Notification("application", "received")
    assert anonymous.protocol is None and anonymous.urgency is None


@pytest.mark.parametrize("bytewise", [False, True])
def test_clipboard_events_require_a_valid_target_and_payload_delimiter(
    bytewise: bool,
) -> None:
    """Accept the historical OSC 52 selection alphabet, empty target and bounds."""
    received: list[events.Event] = []
    term = vt.Terminal(
        config=vt.Config(policy=vt.Policy(clipboard_read="ask", clipboard_write=True)),
        on_event=received.append,
    )
    selectors = [b"", b"p", b"pc", b"cpqs01234567", b"7" * 16]
    invalid = [b"x", b"8", b"c\xff", b"c\r", b"7" * 17]
    values = [*selectors, *invalid]
    data = b"".join(
        b"\x1b]52;" + target + suffix + b"\x07"
        for target in values
        for suffix in (b";?", b";aGk=", b";", b";@@", b";a", b"")
    )
    if bytewise:
        for index in range(len(data)):
            term.feed(data[index : index + 1])
    else:
        term.feed(data)
    assert not term.take_replies()
    assert [
        (type(e), e.selection, getattr(e, "text", None))
        for e in received
        if isinstance(e, (events.ClipboardRead, events.ClipboardWrite))
    ] == [
        (kind, (target or b"c").decode("ascii"), text)
        for target in selectors
        for kind, text in (
            (events.ClipboardRead, None),
            (events.ClipboardWrite, "hi"),
            (events.ClipboardWrite, ""),
            (events.ClipboardWrite, ""),
        )
    ]


def test_clipboard_request_retains_its_selection_and_recorded_answer() -> None:
    """Two connections can grant different text to the same immutable target."""
    import contextlib

    from libvt.errors import RequestExpired

    sources = []
    with contextlib.ExitStack() as sessions:
        for expected in (b"aGk=", b""):
            received: list[events.Event] = []
            term = vt.Terminal(
                config=vt.Config(policy=vt.Policy(clipboard_read="ask")),
                on_event=received.append,
            )
            rec = sessions.enter_context(term.record())
            term.feed(b"\x1b]52;;?\x07")
            (request,) = received
            assert isinstance(request, events.ClipboardRead)
            attribute = "selection"
            with pytest.raises(AttributeError):
                setattr(request, attribute, "p")
            assert request.selection == "c"
            sources.append((term, rec, request, expected))
        sources[1][2].reply("")
        sources[0][2].reply("hi")

    for term, rec, request, encoded in sources:
        expected = b"\x1b]52;c;" + encoded + b"\x1b\\"
        assert term.take_replies() == expected
        assert rec.replay(chunk_size=1).take_replies() == expected
        with pytest.raises(RequestExpired):
            request.decline()


@pytest.mark.parametrize("emit", [False, True])
@pytest.mark.parametrize("allow", [False, True])
def test_passive_scheme_query_and_negotiated_resize_reports(
    emit: bool, allow: bool
) -> None:
    """Observe permitted host questions even when this reader sends no replies."""
    from libvt.config import ColorScheme
    from libvt.frame import CellPixels

    callbacks: list[events.Event] = []
    term = vt.Terminal(
        rows=2,
        cols=8,
        cell_pixels=CellPixels(8, 16),
        on_event=callbacks.append,
        config=vt.Config(
            policy=vt.Policy(emit_replies=emit, allow_color_queries=allow)
        ),
    )
    term.feed(b"\x1b[?996n\x1b[996n\x1b[?996$n\x1b[=996n\x1b[?5n")
    assert callbacks == ([events.ColorSchemeQueried(ColorScheme.DARK)] if allow else [])
    assert term.take_replies() == (b"\x1b[?997;1n" if emit and allow else b"")
    callbacks.clear()
    term.feed(b"\x1b[?2031h")
    theme = vt.Theme(scheme="light")
    term.set_theme(theme)
    term.set_theme(theme)
    assert term.take_replies() == (b"\x1b[?997;2n" if emit else b"")
    assert callbacks == []
    term.feed(b"\x1b[?996n\x1b[?2048h")
    assert callbacks == (
        [events.ColorSchemeQueried(ColorScheme.LIGHT)] if allow else []
    )
    term.take_replies()
    callbacks.clear()
    term.resize(rows=3, cols=12)
    assert callbacks == [events.Resized(3, 12), events.InBandResize(3, 12)]
    assert term.take_replies() == (b"\x1b[48;3;12;48;96t" if emit else b"")
    callbacks.clear()
    term.feed(b"\x1b[?2048l")
    term.resize(rows=4, cols=13)
    assert callbacks == [events.Resized(4, 13)] and term.take_replies() == b""


def test_profile_can_disable_color_queries_while_ordinary_cpr_progresses() -> None:
    """A disabled query family suppresses both its wire reply and its callback."""
    from libvt.config import QueryBehavior

    callbacks: list[events.Event] = []
    term = vt.Terminal(
        rows=2,
        cols=8,
        on_event=callbacks.append,
        config=vt.Config(
            profile=vt.Profile(queries=QueryBehavior(color_queries=False)),
        ),
    )
    term.feed(b"Z\x1b]10;?\x07\x1b[?996n\x1b[5n\x1b[?6n\x1b[=6n\x1b[6$n")
    assert term.take_replies() == b"\x1b[0n\x1b[?1;2R"
    assert callbacks == []


@pytest.mark.parametrize(
    ("raw", "declared", "grants"),
    [
        (b"//builder/work/notes", "builder", ("builder",)),
        (rb"\\builder\work\notes", "builder", ("builder",)),
        (b"file://builder/work/notes", "builder", ("builder",)),
        (b"file:////builder/work/notes", None, ("builder",)),
        (b"file:///%2fbuilder/work/notes", None, ("builder",)),
        (
            b"file://localhost//builder/work/notes",
            "localhost",
            ("localhost", "builder"),
        ),
    ],
)
def test_windows_directory_projection_requires_the_actual_unc_authority(
    raw: bytes,
    declared: str | None,
    grants: tuple[str, ...],
) -> None:
    """Keep both the reported authority and the host in the converted UNC path."""
    from libvt.host import directory_path

    callbacks: list[events.Event] = []
    term = vt.Terminal(rows=1, cols=8, on_event=callbacks.append)
    term.feed(b"\x1b]7;" + raw + b"\x07")
    saved = term.frame
    report = saved.cwd
    assert report and (report.raw, report.spelling, report.authority) == (
        raw,
        raw.decode("ascii"),
        declared,
    )
    assert callbacks == [events.DirectoryChanged(report)]
    for allowed in ((), ("other",), ("localhost",), "builder-more"):
        assert directory_path(report, flavor="windows", authorities=allowed) is None
    assert directory_path(
        report, flavor="windows", authorities=grants
    ) == pathlib.PureWindowsPath(r"\\builder\work\notes")
    # An older captured record can lack the authority that the Windows flavor sees.
    old = dataclasses.replace(report, authority=None)
    assert directory_path(old, flavor="windows", authorities=()) is None
    term.feed(b"\x1b]7;file:///C:/new\x07")
    assert saved.cwd is report


def test_directory_projection_preserves_local_roots_and_refuses_missing_paths() -> None:
    """Preserve local roots and keep remote drives separate from local drives."""
    from libvt.host import directory_path, reported

    def convert(
        raw: bytes, flavor: t.Literal["posix", "windows"]
    ) -> pathlib.PurePath | None:
        return directory_path(
            reported(raw), flavor=flavor, authorities={"builder", "localhost"}
        )

    assert convert(b"file:///C:/work", "windows") == pathlib.PureWindowsPath("C:/work")
    assert convert(b"file://localhost/C:/work", "windows") == pathlib.PureWindowsPath(
        "C:/work"
    )
    assert convert(b"file://builder/C:/work", "windows") is None
    assert convert(b"file://builder/C:/work", "posix") == pathlib.PurePosixPath(
        "/C:/work"
    )
    assert convert(b"file://builder/work/notes", "posix") == pathlib.PurePosixPath(
        "/work/notes"
    )
    assert convert(b"file:///", "posix") == pathlib.PurePosixPath("/")
    for raw in (b"file://", b"file://builder"):
        assert convert(raw, "posix") is None and convert(raw, "windows") is None
    for raw in (b"//builder", b"//builder/", b"file://builder/"):
        assert convert(raw, "windows") is None


@pytest.mark.parametrize(
    ("introducer", "body"),
    [
        (b"7;", b"file:///tmp/\xff"),
        (b"7;", b"file:///tmp/%FF"),
        (b"9;9;", b"/tmp/\xff"),
        (b"1337;CurrentDir=", b"/tmp/\xff"),
        (b"633;P;Cwd=", b"/tmp/\\xff"),
    ],
)
def test_directory_projection_decodes_the_peers_original_path_bytes(
    introducer: bytes,
    body: bytes,
) -> None:
    """Distinguish display substitution from the caller's filesystem encoding."""
    from libvt.host import directory_path

    term = vt.Terminal(rows=1, cols=5)
    term.feed(b"\x1b]" + introducer + body + b"\x07")
    report = term.frame.cwd
    assert report and report.raw == body
    assert directory_path(report, flavor="posix", authorities=()) is None
    assert directory_path(
        report, flavor="posix", authorities=(), encoding="latin-1"
    ) == pathlib.PurePosixPath("/tmp/ÿ")
    literal = "/tmp/�"
    term.feed(b"\x1b]9;9;" + literal.encode() + b"\x07")
    replacement = term.frame.cwd
    assert replacement and directory_path(
        replacement, flavor="posix", authorities=()
    ) == pathlib.PurePosixPath(literal)


def test_saved_frames_own_themes_from_mutable_color_sequences(
    tmp_path: pathlib.Path,
) -> None:
    """A caller can reuse each palette buffer immediately after creating the theme."""
    from libvt.recording import Checkpoint, Recording
    from libvt.testing import golden

    ink, paper, caret, red = [3, 4, 5], [6, 7, 8], [9, 10, 11], [12, 13, 14]
    palette = [list(color) for color in vt.Theme().palette]
    palette[1] = red
    theme = vt.Theme(foreground=ink, background=paper, cursor=caret, palette=palette)
    term = vt.Terminal(rows=1, cols=6)
    with term.record() as recording:
        term.feed(b"\x1b[?2031h\x1b[31mX\x1b[0mY")
        term.set_theme(theme)
        saved = term.frame
        snapshot = golden(saved, colors="resolved").serialize()
        html = saved.to_html()
        wire = saved.to_vt()
        before = term.checkpoint()
        palette[1] = [250, 0, 0]
        for source in (ink, paper, caret, red):
            source[0] = 99
        assert saved.appearance.colors(saved[0, 0]) == ((12, 13, 14), (6, 7, 8))
        assert saved.appearance.colors(saved[0, 1]) == ((3, 4, 5), (6, 7, 8))
        assert saved.appearance.theme.cursor == (9, 10, 11)
        assert golden(saved, colors="resolved").serialize() == snapshot
        assert (saved.to_html(), saved.to_vt()) == (html, wire)
        assert term.take_replies() == b"\x1b[?997;1n"
        term.set_theme(dataclasses.replace(theme))
        assert term.frame is saved and term.take_replies() == b""
    path = tmp_path / "appearance.vtc"
    before.save(path)
    assert vt.Terminal.resume(Checkpoint.load(path)).frame.to_html() == html
    journal = tmp_path / "appearance.vtr"
    recording.save(journal)
    assert Recording.load(journal).replay(chunk_size=1).frame.to_html() == html


@pytest.mark.parametrize("bad", [True, 1.5, -1, 256, "4"])
def test_invalid_host_color_components_leave_no_publication_or_reply(
    bad: object,
) -> None:
    """Reject invalid host channels before a terminal or journal can capture them."""
    term = vt.Terminal(rows=1, cols=8)
    term.feed(b"\x1b[?2031h")
    saved = term.frame
    component = json.loads(json.dumps(bad))
    color = [0, component, 0]
    for configure in (
        lambda: vt.Theme(foreground=color),
        lambda: vt.Theme(background=color),
        lambda: vt.Theme(cursor=color),
        lambda: vt.Theme(palette=[color] * 256),
    ):
        with pytest.raises(ValueError, match=r"0\.\.255"):
            term.set_theme(configure())
    assert term.frame is saved and term.take_replies() == b""


def test_named_host_scheme_validates_and_reports_the_accepted_value() -> None:
    """Retain the immutable spelling of an explicitly supplied scheme."""
    from libvt.config import ColorScheme

    term = vt.Terminal()
    term.feed(b"\x1b[?2031h")
    for name, scheme, wire in (
        ("light", ColorScheme.LIGHT, b"\x1b[?997;2n"),
        ("dark", ColorScheme.DARK, b"\x1b[?997;1n"),
    ):
        term.set_theme(vt.Theme(scheme=scheme))
        assert (
            term.frame.appearance.theme.scheme == name and term.take_replies() == wire
        )
        term.set_theme(vt.Theme(scheme=scheme))
        assert term.take_replies() == b""
    saved = term.frame
    for raw, error in (("true", TypeError), ("42", TypeError), ('"sepia"', ValueError)):
        with pytest.raises(error, match="scheme"):
            term.set_theme(vt.Theme(scheme=json.loads(raw)))
    assert term.frame is saved and term.take_replies() == b""


def test_theme_checks_the_captured_palette_length_before_indexed_lookup() -> None:
    """Trust the saved entries even when the source's reported length changes."""

    class Palette(list[tuple[int, int, int]]):
        def __len__(self) -> int:
            count = super().__len__()
            if count == 256:
                self.pop()
            return count

    theme = vt.Theme(palette=Palette(vt.Theme().palette))
    assert len(theme.palette) == 256
    term = vt.Terminal(rows=1, cols=2, config=vt.Config(theme=theme))
    term.feed(b"\x1b[38;5;255mX")
    assert term.frame.appearance.colors(term.frame[0, 0])[0] == (238, 238, 238)
    for colors in (theme.palette[:-1], (*theme.palette, (0, 0, 0))):
        with pytest.raises(ValueError, match="256 palette"):
            vt.Theme(palette=colors)


def test_interactive_and_passive_query_policy_matrix_and_reply_bounds() -> None:
    """Interactive defaults, allow_color_queries, emit_replies, and reply limits."""
    payload = b"\x1b[6n\x1b]10;?\x07\x1b]52;c;?\x07\x1b[21t"
    default_term = vt.Terminal(rows=2, cols=8)
    no_color_term = vt.Terminal(
        rows=2,
        cols=8,
        config=vt.Config(policy=vt.Policy(allow_color_queries=False)),
    )
    passive_term = vt.Terminal(
        rows=2,
        cols=8,
        config=vt.Config(policy=vt.Policy(emit_replies=False)),
    )
    default_term.feed(payload)
    assert default_term.take_replies() == b"\x1b[1;1R\x1b]10;rgb:e5e5/e5e5/e5e5\x07"
    no_color_term.feed(payload)
    assert no_color_term.take_replies() == b"\x1b[1;1R"
    passive_term.feed(payload)
    assert passive_term.take_replies() == b""

    # Byte-split sequences produce identical replies and respect max_reply_bytes.
    split_term = vt.Terminal(rows=2, cols=8)
    for byte in payload:
        split_term.feed(bytes((byte,)))
    assert split_term.take_replies() == b"\x1b[1;1R\x1b]10;rgb:e5e5/e5e5/e5e5\x07"

    bounded = vt.Terminal(
        rows=2,
        cols=8,
        config=vt.Config(limits=vt.Limits(max_reply_bytes=12)),
    )
    bounded.feed(b"\x1b[6n" * 100)
    assert bounded.take_replies() == b"\x1b[1;1R\x1b[1;1R"


def test_xterm_omits_unsupported_rectangular_editing_from_device_attributes() -> None:
    """DA1 parameter 28 would invite the guest to modify a rectangular area."""
    term = vt.Terminal(config=vt.Config(profile=vt.profiles.XTERM))
    term.feed(b"\x1b[c")
    assert term.take_replies() == b"\x1b[?64;1;2;4;6;9;15;16;17;18;21;22c"


@pytest.mark.parametrize("split", [False, True])
def test_rectangles_leave_window_requests_and_saved_titles_alone(split: bool) -> None:
    """Only plain CSI t operates on the window and title stack."""
    seen: list[events.Event] = []
    config = vt.Config(policy=vt.Policy(allow_title_report=True))
    term = vt.Terminal(rows=24, cols=80, config=config, on_event=seen.append)
    term.feed(b"\x1b]2;saved\x07\x1b[22;2t\x1b]2;live\x07")
    raw = (
        b"\x1b[8;1;8;3;7$t\x1b[18;1;18;3;7$t"
        b"\x1b[21;1;21;3;7$t\x1b[23;2;23;3;7$t\x1b[?18t"
    )
    step = 1 if split else len(raw)
    for start in range(0, len(raw), step):
        term.feed(raw[start : start + step])
    assert term.frame.title == "live"
    assert not term.take_replies()
    assert not any(isinstance(e, events.WindowResizeRequested) for e in seen)
    term.feed(b"\x1b[23;2t\x1b[18t\x1b[21t\x1b[8;40;100t")
    assert term.frame.title == "saved"
    assert term.take_replies() == b"\x1b[8;24;80t\x1b]lsaved\x1b\\"
    assert [
        tuple(e.size) for e in seen if isinstance(e, events.WindowResizeRequested)
    ] == [(40, 100)]
