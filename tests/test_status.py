"""Tests for ``libvt.status`` (``OSC 7501`` / ``9;4``) and ``OSC 133/7/52``."""

from __future__ import annotations

import base64
import typing as t
from dataclasses import dataclass

import pytest

import libvt
import libvt.events as vt_events
from libvt.config import (
    ClipboardReadPolicy,
    ColorScheme,
    Limits,
    Policy,
    Profile,
    QueryBehavior,
)
from libvt.contrib.tmux.profile import TMUX_OBSERVER_POLICY, TMUX_PROFILE
from libvt.events import (
    Bell,
    ClipboardReadRequested,
    ClipboardWrite,
    ColorSchemeQueried,
    CwdSource,
    Event,
    InBandResize,
    Passthrough,
    ProgramStatusChanged,
    PromptKind,
    PromptMark,
    ShellCommandReported,
    ShellPropertyChanged,
    TitleChanged,
    TitleTarget,
    WorkingDirectoryChanged,
)
from libvt.status import BlockKind, StatusState
from libvt.terminal import StopOn


def test_osc_7501_hierarchy_urgency_spoof_rejection_and_pruning() -> None:
    """Rex ``OSC 7501`` enforces grammar, hierarchy, urgency, and lifecycle pruning."""
    pull_term = libvt.Terminal(rows=4, cols=30, record_events=False)
    pull_term.feed(b"\x1b]7501;?\x07")
    pull_reply = pull_term.drain_replies()
    assert pull_reply.startswith(b"\x1b]7501;?:")
    assert pull_reply.endswith(b"\x07")

    suppressed = libvt.Terminal(
        rows=4,
        cols=30,
        policy=Policy(allow_program_status_query=False),
    )
    suppressed.feed(b"\x1b]7501;?\x07")
    assert suppressed.drain_replies() == b""

    term = libvt.Terminal(rows=6, cols=40, record_events=True)
    term.feed(b"\x1b]7501;?\x1b\\")
    assert term.drain_replies().endswith(b"\x1b\\")

    term.feed(b"\x1b]9;4;1;35\x07")
    assert term.program_status is not None
    assert (term.program_status.state, term.program_status.progress) == (
        StatusState.WORKING,
        35,
    )

    b64_title = base64.b64encode("Compiling 日本".encode()).decode("ascii")
    term.feed(
        f"\x1b]7501;state=working:id=build:app=cargo:progress=50:title={b64_title}\x1b\\".encode(),
    )
    term.feed(b"\x1b]7501;state=blocked:id=build/sign:kind=auth\x1b\\")
    term.feed(b"\x1b]9;4;0\x07")

    child = term.program_statuses["build/sign"]
    assert (child.effective_app, child.kind) == ("cargo", BlockKind.AUTH)
    assert term.program_statuses["build"].title == "Compiling 日本"
    assert term.program_status == child

    spoof_b64 = base64.b64encode("ok\u202eevil".encode()).decode("ascii")
    term.feed(f"\x1b]7501;state=error:id=spoof:title={spoof_b64}\x1b\\".encode())
    assert "spoof" not in term.program_statuses

    term.feed(b"\x1b]7501;state=working\x1b\\")
    term.feed(b"\x1b]133;A;k=s\x07")
    assert "" in term.program_statuses
    term.feed(b"\x1b]133;A\x07")
    assert "" not in term.program_statuses

    term.feed(b"\x1b]7501;state=done:id=lint\x1b\\")
    term.notify_process_exit()
    assert "lint" in term.program_statuses
    assert "build" not in term.program_statuses

    term.feed(b"\x1b]7501;state=working:id=tree\x1b\\")
    term.feed(b"\x1b]7501;state=working:id=tree/leaf\x1b\\")
    term.feed(b"\x1b]7501;state=clear:id=tree\x1b\\")
    assert "tree" not in term.program_statuses
    assert "tree/leaf" not in term.program_statuses
    assert any(isinstance(e, ProgramStatusChanged) for e in term.drain_events())


def test_osc_133_osc_7_osc_52_queries_and_tmux_passthrough() -> None:
    """``OSC 133/7/52``, terminal queries, and ``DCS tmux;`` passthrough obey policy."""
    term = libvt.Terminal(
        rows=3,
        cols=20,
        scrollback=20,
        profile=Profile(queries=QueryBehavior(color_scheme=ColorScheme.LIGHT)),
        record_events=True,
    )
    for idx in range(4):
        term.feed(
            f"\x1b]133;A\x07$ \x1b]133;B\x07c{idx}\r\n"
            f"\x1b]133;C\x07o\r\n\x1b]133;D;0\x07".encode(),
        )
    zones = term.prompt_zones
    assert [z.abs_row for z in zones] == sorted(z.abs_row for z in zones)
    assert zones[-1].exit_code == 0
    assert not hasattr(zones[0], "row")

    snap = term.snapshot()
    assert snap.viewport_row(zones[0].abs_row) is None
    assert snap.at_abs(zones[0].abs_row).text == "$ c0"
    last_vr = snap.viewport_row(zones[-1].abs_row)
    assert last_vr is not None
    assert snap.at_abs(zones[-1].abs_row).text == snap[last_vr].text

    evict_term = libvt.Terminal(rows=2, cols=12, scrollback=1)
    evict_term.feed(b"\x1b]133;A\x07p0\r\np1\r\np2\r\np3")
    evict_snap = evict_term.snapshot()
    assert (evict_snap.scrolled_total, evict_snap.evicted_total) == (2, 1)
    evicted_zone = evict_snap.prompt_zones[0]
    assert evict_snap.viewport_row(evicted_zone.abs_row) is None
    with pytest.raises(IndexError):
        evict_snap.at_abs(evicted_zone.abs_row)

    zero_sb = libvt.Terminal(rows=2, cols=12, scrollback=0)
    zero_tok = zero_sb.sync_token()
    zero_sb.feed(b"\x1b[3J\x1b]133;A\x07cmd\r\nline1\r\nline2")
    zero_delta = zero_sb.changes_since(zero_tok)
    assert zero_delta.full_resync is False
    zero_snap = zero_sb.snapshot()
    assert (zero_snap.scrolled_total, zero_snap.evicted_total) == (1, 1)
    assert zero_snap.viewport_row(zero_snap.prompt_zones[0].abs_row) is None
    with pytest.raises(IndexError):
        zero_snap.at_abs(zero_snap.prompt_zones[0].abs_row)
    assert zero_snap.at_abs(1).text == "line1"
    assert zero_snap.at_abs(2).text == "line2"
    zero_sb.resize(rows=2, cols=14, reflow=True)
    zero_reflow = zero_sb.snapshot()
    assert (zero_reflow.scrolled_total, zero_reflow.evicted_total) == (1, 1)
    assert zero_reflow.at_abs(1).text == "line1"

    ed3_term = libvt.Terminal(rows=2, cols=12, scrollback=10)
    ed3_term.feed(b"\x1b]133;A\x07old\r\nv0\r\nv1\x1b[3J")
    ed3_snap = ed3_term.snapshot()
    assert (ed3_snap.scrolled_total, ed3_snap.evicted_total) == (1, 1)
    assert ed3_snap.viewport_row(ed3_snap.prompt_zones[0].abs_row) is None
    with pytest.raises(IndexError):
        ed3_snap.at_abs(ed3_snap.prompt_zones[0].abs_row)
    assert ed3_snap.at_abs(1).text == "v0"
    with pytest.raises(TypeError):
        ed3_snap.at_abs(True)
    with pytest.raises(TypeError):
        ed3_snap.viewport_row(False)

    # Alt-screen OSC 133;A pruning ProgramStatusStore bumps _aux_revision for sync.
    alt_st = libvt.Terminal(rows=3, cols=16)
    alt_st.feed(b"\x1b[?1049h\x1b]7501;state=working:id=job\x07")
    st_tok = alt_st.sync_token()
    alt_st.feed(b"\x1b]133;A\x07")
    assert alt_st.committed.program_status is None
    assert alt_st.changes_since(st_tok).metadata_changed is True

    # Multi-row scroll > rows + scrollback preserves scrolled == evicted + len(history).
    bulk_sb = libvt.Terminal(rows=2, cols=8, scrollback=3)
    bulk_sb.feed(b'r0\r\nr1\x1bP0;1;0q"1;1;8;160#0!8~\x1b\\')
    bulk_snap = bulk_sb.snapshot()
    assert (
        bulk_snap.scrolled_total,
        bulk_snap.evicted_total,
        len(bulk_snap.history),
    ) == (10, 7, 3)

    # Reflow overflowing scrollback preserves scrolled == evicted + len(history).
    narrow_sb = libvt.Terminal(rows=2, cols=10, scrollback=2)
    narrow_sb.feed(b"0123456789\r\nabcdefghij")
    narrow_sb.resize(rows=2, cols=2, reflow=True)
    narrow_snap = narrow_sb.snapshot()
    assert (narrow_snap.scrolled_total, narrow_snap.evicted_total) == (8, 6)
    assert narrow_snap.at_abs(6).text == "cd"

    term.feed(b"\x1b]7;file://localhost/tmp/my%20dir\x07")
    assert (term.cwd, term.cwd_uri) == ("/tmp/my dir", "file://localhost/tmp/my%20dir")
    term.feed(b"\x1b]7;file://remote-box.example/srv\x07")
    assert (term.cwd, term.cwd_uri) == ("", "file://remote-box.example/srv")
    term.feed(b"\x1b]7;file://localhost/bad%00path\x07")
    assert term.cwd == ""
    term.feed(b"\x1b]7;\x07")
    assert (term.cwd, term.cwd_uri) == ("", "")

    clip_b64 = base64.b64encode(b"copied").decode("ascii")
    term.feed(f"\x1b]52;c;{clip_b64}\x07\x1b]52;c;?\x07".encode("ascii"))
    assert term.drain_replies() == b""
    events = term.drain_events()
    assert (
        WorkingDirectoryChanged(uri="file://remote-box.example/srv", path="/srv")
        in events
    )
    assert ClipboardWrite(selection="c", text="copied") in events

    term.feed(
        b"\x1b[>q\x1bP$qm\x1b\\\x1bP+q544e\x1b\\\x1b]10;?\x07\x1b[?2031h\x1b[?996n",
    )
    replies = term.drain_replies()
    assert b"\x1bP>|libvt" in replies
    assert b"\x1bP1$r" in replies
    assert b"\x1bP1+r544e=" in replies
    assert b"\x1b]10;rgb:" in replies
    assert b"\x1b[?997;2n" in replies
    assert ColorSchemeQueried(scheme=ColorScheme.LIGHT) in term.drain_events()

    term.feed(b"\x1bPtmux;\x1b\x1b]2;spoofed-title\x07\x1b\\")
    assert term.title == ""
    assert term.drain_events() == (Passthrough(data=b"\x1b]2;spoofed-title\x07"),)

    allow_term = libvt.Terminal(
        rows=3,
        cols=20,
        policy=Policy(allow_passthrough=True),
        record_events=True,
    )
    allow_term.feed(b"\x1bPtmux;\x1b\x1b]2;hel\x1b\\" + b"\x1bPtmux;lo\x07\x1b\\")
    assert allow_term.title == "hello"
    allow_term.feed(
        b"\x1bPtmux;\x1b\x1bPtmux;"
        b"\x1b\x1b\x1b\x1b]7501;state=done:id=nested2\x1b\x1b\x1b\x1b\\"
        b"\x1b\x1b\\\x1b\\",
    )
    assert "nested2" in allow_term.program_statuses

    tmux_term = libvt.Terminal(
        rows=3,
        cols=20,
        profile=TMUX_PROFILE,
        policy=Policy(strict=True),
        record_events=True,
    )
    tmux_term.feed(b"\x1bkbuild-win\x1b\\OK\x1b]10;rgb:11/22/33\x1b\\\x1b]110\x1b\\")
    assert (tmux_term.text, tmux_term.window_name) == ("OK", "build-win")
    assert (
        TitleChanged(
            title="build-win",
            target=TitleTarget.TMUX_WINDOW_NAME,
        )
        in tmux_term.drain_events()
    )


@dataclass(frozen=True, slots=True, kw_only=True, match_args=False)
class _CustomMuxEvent(Event):
    pane_id: str
    payload: bytes
    chunks: tuple[bytes, ...] = ()


def test_open_event_base_titles_cwd_sources_and_osc_633() -> None:
    """Open ``Event`` base, ``TitleTarget``, ``CwdSource``, and ``OSC 633``."""
    assert not hasattr(vt_events, "WindowRenamed")

    pos_ctor: t.Any = TitleChanged
    with pytest.raises(TypeError):
        pos_ctor("positional")

    custom = _CustomMuxEvent(pane_id="%1", payload=b"abc")
    assert isinstance(custom, Event)
    bounded = libvt.Terminal(
        rows=2,
        cols=20,
        record_events=True,
        limits=Limits(max_events=4, max_event_bytes=256),
    )
    bounded._emit_event(custom)
    bounded.feed(b"\x07")
    drained_custom = bounded.drain_events()
    assert drained_custom == (custom, Bell())
    assert all(isinstance(ev, Event) for ev in drained_custom)
    # Oversized nested container on custom Event is dropped under max_event_bytes.
    oversized = _CustomMuxEvent(pane_id="%2", payload=b"", chunks=(b"x" * 512,))
    bounded._emit_event(oversized)
    assert bounded.drain_events() == ()

    # TitleChanged targets: OSC 0 (BOTH), OSC 1 (ICON), OSC 2 (WINDOW), CSI 22/23 t.
    term = libvt.Terminal(
        rows=4,
        cols=30,
        policy=Policy(strict=True),
        record_events=True,
    )
    term.feed(
        b"\x1b]0;both-t\x07\x1b[22t\x1b]1;icon-t\x07\x1b]2;win-t\x07\x1b[23t"
        b"\x1b]1;icon-s\x07\x1b[22;1t\x1b]2;win-keep\x07\x1b]1;icon-tmp\x07"
        b"\x1b[23;1t\x1b[22;99t\x1b[23;99t"
    )
    assert (term.title, term.icon_title) == ("win-keep", "icon-s")
    assert term.drain_events() == (
        TitleChanged(title="both-t", target=TitleTarget.BOTH),
        TitleChanged(title="icon-t", target=TitleTarget.ICON),
        TitleChanged(title="win-t", target=TitleTarget.WINDOW),
        TitleChanged(title="both-t", target=TitleTarget.BOTH),
        TitleChanged(title="icon-s", target=TitleTarget.ICON),
        TitleChanged(title="win-keep", target=TitleTarget.WINDOW),
        TitleChanged(title="icon-tmp", target=TitleTarget.ICON),
        TitleChanged(title="icon-s", target=TitleTarget.ICON),
    )

    # CwdSource across OSC 7, OSC 9;9, and OSC 633;P;Cwd= (with \X3b, \x20, & nonce).
    term.feed(
        b"\x1b]7;file://localhost/tmp/one%E2%80%AE\x07"
        b"\x1b]9;9;/tmp/two\x07"
        b"\x1b]633;P;Cwd=/tmp/dir\\X3bthree\\x20;nonce-p\x07"
        b"\x1b]633;P;IsWindows=False;nonce-w\x07"
    )
    assert term.cwd == "/tmp/dir;three "
    assert term.drain_events() == (
        WorkingDirectoryChanged(
            uri="file://localhost/tmp/one%E2%80%AE",
            path="/tmp/one\\u202e",
            source=CwdSource.OSC_7,
        ),
        WorkingDirectoryChanged(
            uri="/tmp/two",
            path="/tmp/two",
            source=CwdSource.OSC_9_9,
        ),
        WorkingDirectoryChanged(
            uri="/tmp/dir;three ",
            path="/tmp/dir;three ",
            source=CwdSource.OSC_633_P,
        ),
        ShellPropertyChanged(name="IsWindows", value="False"),
    )

    # Dual OSC 133 + OSC 633 deduplication & exit_code backfill + 633;E escaping.
    stream = (
        b"\x1b]633;P;ContinuationPrompt=> \x07"
        b"\x1b]633;E;printf \\\\x3b\\x3becho\\x0aok;nonce-7\x07"
        b"\x1b]133;A\x07\x1b]633;A\x07$ "
        b"\x1b]633;B\x07\x1b]133;B\x07cmd\r\n"
        b"\x1b]633;C\x07out\r\n"
        b"\x1b]633;D\x07\x1b]133;D;42\x07"
        b"\x1b]633;F;subshell=1\x07"
    )
    # 633;P and 633;E must NOT trigger StopOn.PROMPT_MARK; 133;A stops first.
    step1 = term.feed_until(stream, stop=StopOn.PROMPT_MARK)
    assert step1.stopped_on == StopOn.PROMPT_MARK
    # Next feed_until skips suppressed duplicate 633;A and stops on 633;B!
    step2 = term.feed_until(
        stream,
        offset=step1.offset,
        stop=StopOn.PROMPT_MARK,
    )
    assert step2.stopped_on == StopOn.PROMPT_MARK
    term.feed(stream[step2.offset :])

    assert [(z.kind, z.exit_code) for z in term.prompt_zones] == [
        (PromptKind.PROMPT_START, None),
        (PromptKind.COMMAND_START, None),
        (PromptKind.COMMAND_EXECUTED, None),
        (PromptKind.COMMAND_FINISHED, 42),
    ]
    evs = term.drain_events()
    assert ShellPropertyChanged(name="ContinuationPrompt", value="> ") in evs
    assert (
        ShellCommandReported(
            command="printf \\x3b;echo\nok",
            nonce="nonce-7",
        )
        in evs
    )
    prompt_marks = [e for e in evs if isinstance(e, PromptMark)]
    assert len(prompt_marks) == 4
    assert prompt_marks[-1].zone.exit_code == 42

    # max_prompt_zones=0 still deduplicates dual 133+633 marks, and k=c/k=r
    # continuation prompts preserve active OSC 7501 working status.
    zero_z = libvt.Terminal(
        rows=2,
        cols=20,
        record_events=True,
        limits=Limits(max_prompt_zones=0),
    )
    zero_z.feed(
        b"\x1b]7501;state=working:id=job\x07\x1b]133;A;k=c\x07\x1b]633;A;k=r\x07"
    )
    assert zero_z.program_status is not None
    assert len([e for e in zero_z.drain_events() if isinstance(e, PromptMark)]) == 1


def test_passive_observer_policy_clipboard_read_event_and_ground_state() -> None:
    """``emit_replies=False``, ``ClipboardReadPolicy``, and ``at_ground_state``."""
    obs = libvt.Terminal(
        rows=4,
        cols=20,
        policy=TMUX_OBSERVER_POLICY,
        record_events=True,
    )
    obs.feed(
        b"OK\x1b[c\x1b[>c\x1b[5n\x1b[6n\x1b[>q\x1b[?2026$p\x1bP$qm\x1b\\"
        b"\x1bP+q544e\x1b\\\x1b]4;1;?\x07\x1b]10;?\x07\x1b]7501;?\x07"
        b"\x1b[?996n\x1b[?2048h"
    )
    obs.resize(rows=5, cols=22)
    assert obs.text == "OK"
    assert obs.drain_replies() == b""
    obs_events = obs.drain_events()
    assert any(isinstance(e, ColorSchemeQueried) for e in obs_events)
    assert any(isinstance(e, InBandResize) for e in obs_events)

    # ClipboardReadPolicy.EMIT_EVENT emits ClipboardReadRequested with 0 reply bytes;
    # enqueue_reply() delivers host-supplied bytes explicitly (bounded by limits).
    clip_t = libvt.Terminal(
        rows=2,
        cols=16,
        policy=Policy(
            emit_replies=False,
            clipboard_read=ClipboardReadPolicy.EMIT_EVENT,
        ),
        limits=Limits(max_reply_bytes=32),
        record_events=True,
    )
    clip_t.feed(
        b"\x1b]52;p;?\x07\x1b]52;;?\x07\x1b]52;pc;?\x07"
        b"\x1b]52;\x00\r\ninject;?\x07\x1b]52;\xff;?\x07\x1b]52;xyz;?\x07"
    )
    assert clip_t.drain_replies() == b""
    assert clip_t.drain_events() == (
        ClipboardReadRequested(selection="p"),
        ClipboardReadRequested(selection="c"),
        ClipboardReadRequested(selection="pc"),
    )

    payload = b"\x1b]52;p;" + base64.b64encode(b"hi") + b"\x07"
    clip_t.enqueue_reply(payload)
    clip_t.enqueue_reply(b"x" * 64)
    assert clip_t.drain_replies() == payload

    # Parser.at_ground_state and Terminal.at_ground_state across CSI, OSC, and UTF-8.
    gt = libvt.Terminal(rows=2, cols=10)
    assert gt.at_ground_state is True
    gt.feed(b"\x1b[31")
    assert gt.at_ground_state is False
    gt.feed(b"m")
    assert gt.at_ground_state is True
    utf8_bytes = "日".encode()
    gt.feed(utf8_bytes[:1])
    assert gt.at_ground_state is False
    gt.feed(utf8_bytes[1:])
    assert gt.at_ground_state is True

    pt = libvt.Terminal(rows=2, cols=10, policy=Policy(allow_passthrough=True))
    pt.feed(b"\x1bPtmux;\x1b\x1b[31\x1b\\")
    assert pt.at_ground_state is False
    pt.feed(b"\x1bPtmux;m\x1b\\")
    assert pt.at_ground_state is True

    # DECRQCRA (CSI * y) is a dispatched no-op even under Policy(strict=True).
    strict_t = libvt.Terminal(rows=2, cols=10, policy=Policy(strict=True))
    strict_t.feed(b"\x1b[1;1;1;1;2;2*y")
    assert strict_t.drain_replies() == b""


def test_osc_9_osc_99_and_osc_777_notifications() -> None:
    """``OSC 9``, Kitty ``OSC 99``, and ``OSC 777`` emit bounded ``Notification``."""
    from libvt.events import (
        KnownEvent,
        Notification,
        NotificationSource,
        NotificationUrgency,
    )
    from libvt.terminal import _KNOWN_EVENT_TYPES

    assert frozenset(t.get_args(KnownEvent.__value__)) == _KNOWN_EVENT_TYPES

    term = libvt.Terminal(
        rows=2,
        cols=20,
        policy=Policy(strict=True, allow_notification_queries=True),
        limits=Limits(max_pending_notifications=2, max_notification_bytes=64),
        record_events=True,
    )
    term.feed(b"\x1b]9;Build \xe2\x80\xaesucceeded\x07")
    term.feed(
        b"\x1b]9;4;1;50\x07\x1b]9;9;/tmp\x07"
        b"\x1b]9;1;100\x07\x1b]9;5\x07\x1b]9;10;1\x07"
        b"\x1b]9;5;warnings\x07\x1b]9;10;abc\x07\x1b]9;4;foo\x07"
    )
    term.feed(b"\x1b]777;notify;CI;step 1; step 2\x1b\\")
    # Split multi-byte UTF-8 across two unpadded e=1 chunks + d=1:p=icon:
    jp_bytes = "日本".encode()
    c1_b64 = base64.b64encode(jp_bytes[:4]).decode("ascii").rstrip("=")
    c2_b64 = base64.b64encode(jp_bytes[4:]).decode("ascii").rstrip("=")
    term.feed(f"\x1b]99;i=job-1:d=0:e=1:p=title:u=2;{c1_b64}\x1b\\".encode("ascii"))
    term.feed(f"\x1b]99;i=job-1:d=0:e=1:p=title;{c2_b64}\x1b\\".encode("ascii"))
    term.feed(b"\x1b]99;i=job-1:d=0:p=body;v1.0 live\x1b\\")
    term.feed(b"\x1b]99;i=job-1:d=1:p=icon;ignored-icon\x1b\\")
    # Anonymous (omitted i=) d=0 -> d=1 reassembly:
    term.feed(b"\x1b]99;d=0;AnonTitle\x1b\\\x1b]99;d=1:p=body;AnonBody\x1b\\")
    # Capability query echoes BEL vs ST:
    term.feed(b"\x1b]99;i=q1:p=?;?\x07\x1b]99;i=q2:p=?;?\x1b\\")

    evs = [e for e in term.drain_events() if isinstance(e, Notification)]
    assert evs == [
        Notification(source=NotificationSource.OSC_9, body="Build \\u202esucceeded"),
        Notification(source=NotificationSource.OSC_9, body="5;warnings"),
        Notification(source=NotificationSource.OSC_9, body="10;abc"),
        Notification(source=NotificationSource.OSC_9, body="4;foo"),
        Notification(
            source=NotificationSource.OSC_777, title="CI", body="step 1; step 2"
        ),
        Notification(
            source=NotificationSource.OSC_99,
            notification_id="job-1",
            title="日本",
            body="v1.0 live",
            urgency=NotificationUrgency.HIGH,
        ),
        Notification(
            source=NotificationSource.OSC_99,
            title="AnonTitle",
            body="AnonBody",
        ),
    ]
    assert term.cwd == "/tmp"
    assert term.program_status is not None
    replies = term.drain_replies()
    assert replies.startswith(b"\x1b]99;i=q1:p=?;")
    assert b"\x07\x1b]99;i=q2:p=?;" in replies and replies.endswith(b"\x1b\\")

    # RIS clears pending chunks; C0 escapes stay within max_notification_bytes:
    cap_t = libvt.Terminal(
        limits=Limits(max_pending_notifications=1, max_notification_bytes=10),
        record_events=True,
    )
    cap_t.feed(
        b"\x1b]99;i=stale:d=0;Stale\x1b\\\x1bc\x1b]99;i=stale:d=1:p=body;Fresh\x1b\\"
    )
    cap_t.feed(b"\x1b]9;" + (b"\x01" * 10) + b"\x07")
    cap_evs = [e for e in cap_t.drain_events() if isinstance(e, Notification)]
    assert (cap_evs[0].title, cap_evs[0].body) == ("", "Fresh")
    assert len(cap_evs[1].body.encode("utf-8")) <= 10

    muted = libvt.Terminal(
        policy=Policy(allow_notifications=False),
        record_events=True,
    )
    muted.feed(b"\x1b]9;hi\x07\x1b]777;notify;t;b\x07\x1b]99;;hi\x1b\\")
    assert muted.drain_events() == ()


@pytest.mark.parametrize("terminator", [b"\x07", b"\x1b\\"])
def test_step_stops_at_an_accepted_program_status_change(terminator: bytes) -> None:
    """Keep the suffix unread and return the byte offset after BEL or ST."""
    from libvt.terminal import StopOn, Terminal

    term = Terminal(rows=2, cols=8)
    before = term.committed
    status = b"\x1b]7501;state=working:id=job" + terminator
    prefix = "界".encode()
    step = term.feed_until(prefix + status + b"NEXT", stop=StopOn.PROGRAM_STATUS)
    assert (step.offset, step.stopped_on) == (
        len(prefix + status),
        StopOn.PROGRAM_STATUS,
    )
    assert term.program_status is not None and term.program_status.id == "job"
    assert (term.lines, term.cursor.col, before.lines) == (("界", ""), 2, ("", ""))
    rest = term.feed_until(prefix + status + b"NEXT", offset=step.offset)
    assert rest.stopped_on == StopOn.EOF and term.lines == ("界NEXT", "")


def test_program_status_stop_ignores_rejected_input_and_queries() -> None:
    """Unchanged status records and rejected updates can be stepped over."""
    from libvt.terminal import StopOn, Terminal

    term = Terminal()
    unchanged = b"\x1b]7501;state=working:id=job\x07"
    term.feed(unchanged)
    wire = unchanged + b"\x1b]7501;state=nonsense:id=job\x07\x1b]7501;?\x07tail"
    result = term.feed_until(wire, stop=StopOn.PROGRAM_STATUS)
    assert result.stopped_on == StopOn.EOF and result.offset == len(wire)
    assert term.lines[0] == "tail"


def test_program_status_stop_covers_progress_and_prompt_pruning() -> None:
    """A prompt that prunes the active status reports both requested stops."""
    from libvt.terminal import StopOn, Terminal

    term = Terminal()
    status = StopOn.PROGRAM_STATUS
    progress = b"\x1b]9;4;1;50\x07"
    result = term.feed_until(progress + b"tail", stop=status)
    assert (result.offset, result.stopped_on) == (len(progress), status)
    assert term.program_status is not None and term.program_status.progress == 50
    prompt = b"\x1b]133;A\x07"
    stops = status | StopOn.PROMPT_MARK
    result = term.feed_until(prompt + b"tail", stop=stops)
    assert (result.offset, result.stopped_on) == (len(prompt), stops)
    assert term.program_status is None


def test_program_status_stop_when_hard_reset_clears_records() -> None:
    """RIS stops only when it removes at least one active status."""
    from libvt.terminal import StopOn, Terminal

    terminal = Terminal(rows=2, cols=6, record_events=True)
    terminal.feed(b"x\x1b]7501;state=working:id=job\x07")
    old = terminal.committed
    wire = b"\x1bcNEXT"
    reset = terminal.feed_until(wire, stop=StopOn.PROGRAM_STATUS)
    assert (reset.offset, reset.stopped_on) == (2, StopOn.PROGRAM_STATUS)
    assert terminal.program_status is None
    assert (terminal.lines, terminal.cursor.col, old.lines) == (("", ""), 0, ("x", ""))
    terminal.feed(wire[reset.offset :])
    assert terminal.lines == ("NEXT", "")
    empty = terminal.feed_until(wire, stop=StopOn.PROGRAM_STATUS)
    assert (empty.offset, empty.stopped_on) == (len(wire), StopOn.EOF)
