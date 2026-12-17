"""Public module owners, reader tasks and display-field summaries."""

from __future__ import annotations

import dataclasses


@dataclasses.dataclass(frozen=True)
class Module:
    """A module and its public entry points, grouped by caller task."""

    title: str
    sections: dict[str, str]


PREVIOUS_MODULES = {
    "libvt.contrib.pytest": "libvt.pytest_plugin",
    "libvt.contrib.accelerator": "libvt.accelerator",
}

MODULES = {
    "frame": Module(
        "Frames & Cells",
        {
            "Read the viewport": "Frame Region Row Cell Run Cursor FrameSource BLANK",
            "Locate cells and rows": (
                "Position PixelPosition Size CellPixels Rect Span CellSpan Match"
            ),
            "Track a publication": "Revision Changes RowChanges Fidelity changes",
            "Read shell metadata": (
                "Shell Command CommandOutput PromptKind PromptZone StatusMap"
            ),
        },
    ),
    "terminal": Module(
        "Terminal",
        {
            "Run an emulator": "Terminal render strip",
            "Step through input": "Step Boundary HoldToken",
        },
    ),
    "observation": Module(
        "Observation & Views",
        {
            "Read a bounded stream": (
                "Observer Condition matches frame_bytes Publications"
            ),
            "Keep a scroll position": "View Bookmark Visible Offscreen Expired",
        },
    ),
    "style": Module(
        "Styles & Colors",
        {
            "Inspect a cell": (
                "Style Color AnsiColor Indexed RGB UnderlineStyle Hyperlink"
            ),
            "Resolve and encode colors": "Appearance sgr wire",
        },
    ),
    "graphics": Module(
        "Graphics",
        {
            "Locate an image": "Placement",
            "Inspect a payload": "extract_png_dimensions scan_sixel_geometry",
        },
    ),
    "input": Module(
        "Input",
        {
            "Describe an interaction": "Key Text Paste Mouse Focus InputEvent",
            "Encode for the active modes": (
                "InputState MouseTracker encode NewlineMode is_safe_paste paste_text"
            ),
        },
    ),
    "parser": Module(
        "Parser",
        {
            "Decode a byte stream": "Parser ParserState ParserEncoding",
            "Implement a receiver": "ActionSink WireActionSink Params WireParams",
            "Inspect actions": (
                "Action Print Execute Esc Csi Osc Dcs Apc ParseDiagnostic"
            ),
        },
    ),
    "events": Module(
        "Events",
        {
            "Receive callbacks": "Event KnownEvent Diagnostic Bell Passthrough",
            "Read guest metadata": (
                "TitleChanged DirectoryChanged PromptMark CommandReported "
                "ShellPropertyChanged StatusChanged"
            ),
            "Handle requests": (
                "Notification NotificationSource NotificationUrgency Urgency "
                "ClipboardWrite ClipboardRead WindowResizeRequested ColorSchemeQueried"
            ),
            "Track display changes": (
                "Erased EraseCause GraphicChanged Resized InBandResize HoldChanged"
            ),
        },
    ),
    "config": Module(
        "Config & Theme",
        {
            "Set host policy and resource limits": "Config Policy Limits",
            "Build a guest profile": (
                "Profile Identity ScreenBehavior InputBehavior UnicodeBehavior "
                "QueryBehavior"
            ),
            "Set the starting palette": "Theme ColorScheme RGB",
        },
    ),
    "profiles": Module(
        "Guest profiles",
        {
            "Choose a terminal personality": (
                "DEFAULT GHOSTTY KITTY XTERM LINUX_CONSOLE"
            ),
        },
    ),
    "modes": Module("Modes", {"Interpret mode reports": "DecMode AnsiMode ModeSet"}),
    "status": Module("Status", {"Read a task": "ProgramStatus StatusState BlockKind"}),
    "host": Module(
        "Host Directories",
        {"Interpret an OSC directory": "ReportedDirectory reported directory_path"},
    ),
    "unicode": Module(
        "Unicode",
        {"Measure terminal text": "graphemes width joins prop"},
    ),
    "codec": Module(
        "Trace Explain",
        {"Disassemble bytes": "explain ExplainedSpan format_explain"},
    ),
    "session": Module(
        "Sessions",
        {
            "Start a child": "spawn run Process Session",
            "Read a result": "Completed Capture InputDelivery Source",
            "Specify launch options": "Argv SpawnOptions RunOptions",
        },
    ),
    "aio": Module(
        "Async I/O",
        {
            "Start or attach a session": (
                "spawn run attach AsyncProcess AsyncReadSession AsyncWriteSession"
            ),
            "Drive a POSIX PTY": (
                "open_pty PtySession PtyTerminal PtyOptions TtyMode AsyncSession"
            ),
            "Pump an existing stream": "AsyncTerminalStream",
            "Supply a transport or observe output": "Reader Writer AsyncObserver",
        },
    ),
    "backends": Module(
        "Backends",
        {
            "Choose a transport": (
                "probe clean_environment canonical_line BackendInfo Feature Backend "
                "PosixPty ConPty"
            )
        },
    ),
    "contrib.tmux": Module(
        "tmux",
        {
            "Capture a pane": (
                "capture_pane decode_capture PaneCapture "
                "SavedPrimaryCapture CaptureCommand"
            ),
            "Compose a window": (
                "list_window capture_window WindowCapture parse_layout compose "
                "Layout PaneBorder"
            ),
            "Watch a control client": (
                "connect ControlClient ControlParser ControlEvent "
                "unescape_tmux_control_output PaneControl PaneObserver"
            ),
            "Choose an inner profile": "PROFILE profile parse_version",
        },
    ),
    "testing": Module(
        "Assertions & Goldens",
        {
            "Assert display cells": (
                "assert_screen assert_box Actual CursorExpectation"
            ),
            "Compare snapshots": "golden Golden diff",
            "Drive a scripted guest": "ScriptedTransport",
            "Format a failure": (
                "vt_screen VtScreenView serialize_vt_snapshot format_screen_box "
                "format_vt_diff_lines format_flight_recorder"
            ),
        },
    ),
    "contrib.pytest": Module(
        "pytest Plugin",
        {
            "Supply a terminal or parser": (
                "vt_terminal vt_factory TerminalFactory vt_parser vt_recorder"
            ),
            "Drive a child": (
                "vt_spawn vt_async_spawn vt_pty ProcessFactory AsyncProcessFactory "
                "PtyFactory"
            ),
            "Isolate a tmux server": "vt_tmux TmuxServer",
            "Scale a wait deadline": "vt_timeout",
        },
    ),
    "contrib.syrupy": Module(
        "Syrupy",
        {
            "Store a typed snapshot": (
                "vt_snapshot VtSnapshotExtension get_vt_snapshot_extension"
            ),
        },
    ),
    "recorder": Module(
        "Flight recorder",
        {
            "Retain recent bytes": (
                "FlightRecorder TerminalRecorder CompositeRecorder "
                "find_flight_recorder format_flight_recorder"
            ),
        },
    ),
    "recording": Module(
        "Checkpoints & Replay",
        {"Resume or replay a terminal": "Checkpoint Recording clone"},
    ),
    "errors": Module(
        "Exceptions",
        {
            "Observe an error": (
                "VtError ProtocolError LimitExceeded ObservationGap EndOfStream "
                "WaitTimeout"
            ),
            "Diagnose a transport or input": (
                "BackendError ProcessFailed RunTimeout UnsupportedFeature "
                "ClosedSession UnsafePasteError RequestExpired"
            ),
            "Recover saved state": (
                "ForeignSourceError ExpiredBookmark CheckpointError "
                "IncompleteRecording ScreenMismatch"
            ),
        },
    ),
    "contrib.accelerator": Module(
        "Native Engine",
        {
            "Select an engine or scanner": "select",
            "Read the implementation": (
                "status counters ImplementationStatus EngineCounters"
            ),
        },
    ),
}

# The unit of navigation is the caller's operation. Long classes have separate
# pages so their detailed signatures remain usable on a small screen.
TASKS = {
    "ScreenBehavior": {
        "Reflow, margins and erasure": (
            "reflow_on_resize erase_to_history left_right_margins "
            "top_margin_scrolls_to_history erase_severs_history_wrap "
            "sixel_erase_policy wide_overwrite relative_horizontal_vertical "
            "line_edits_home_column"
        ),
        "Cursor, modes and guest negotiation": (
            "pending_wrap_phantom_col rep_uses_last_graphic rep_wraps "
            "dec_soft_reset reset_active_buffer clear_primary_history_on_alt "
            "preserve_alternate_cursor default_g1 column_change xtsave_enabled "
            "separate_alt_save_cursor allow_encoding_switch allow_esc_k_title"
        ),
    },
    "Limits": {
        "Bound parser and screen storage": (
            "max_cells max_params max_grapheme_codepoints max_repeat max_osc_bytes "
            "max_dcs_bytes max_apc_bytes max_reply_bytes max_scrollback_bytes"
        ),
        "Bound protocols and saved state": (
            "max_pending_requests max_shell_marks max_status_records max_images "
            "max_placements max_keyboard_depth max_checkpoint_bytes "
            "max_continuation_bytes max_transfer_bytes max_active_transfer_bytes "
            "max_image_dimension max_pending_notifications max_notification_bytes"
        ),
    },
    "Frame": {
        "Locate viewport and history rows": (
            "viewport_row at_abs viewport retained history scrolled_total evicted_total"
        ),
        "Export or compare a frame": "to_html to_vt row_changes_since frame",
        "Inspect terminal metadata": (
            "buffer_kind cell_pixels modes input_state title icon_title window_name "
            "cwd shell statuses graphics fidelity prompt_zones"
        ),
    },
    "Terminal": {
        "Feed bytes and read replies": (
            "feed feed_text feed_until finish encoding parser_state at_ground_state "
            "enqueue_reply take_replies"
        ),
        "Observe published and working cells": (
            "frame working_frame changes_since observe open_view sync_hold expire_sync"
        ),
        "Configure geometry and input": (
            "resize validate_size set_theme input_state encode reset"
        ),
        "Save and restore execution": (
            "record recorder checkpoint resume fork notify_process_exit"
        ),
    },
    "Process": {
        "Send input": "send send_event send_key send_text paste send_line drain",
        "Manage the native child": (
            "returncode wait_exit wait_eof resize terminate kill close"
        ),
    },
    "AsyncTerminalStream": {
        "Read a prepared stream": "start pump_once wait_for frame eof resize aclose",
        "Send input and replies": (
            "send send_text send_key send_event paste send_line drain write_eof "
            "write_buffer_size"
        ),
    },
    "AsyncProcess": {
        "Send input": "send send_event send_key send_text paste send_line drain",
        "Manage the native child": (
            "pid returncode wait_exit resize terminate kill aclose"
        ),
    },
    "Placement": {
        "Locate occupied cells": (
            "protocol image_id placement_id rect virtual layer occupies visible_mask"
        ),
        "Read pixel geometry and layering": (
            "z_index pixel_size parent offset source_x source_y source_width "
            "source_height cell_offset_x cell_offset_y"
        ),
    },
}

CONSTRUCT = frozenset(
    [
        "Terminal",
        "AsyncTerminalStream",
        "Parser",
        "Config",
        "Profile",
        "Policy",
        "Limits",
        "Theme",
        "Identity",
        "ScreenBehavior",
        "InputBehavior",
        "UnicodeBehavior",
        "QueryBehavior",
        "Key",
        "Text",
        "Paste",
        "Mouse",
        "Focus",
        "InputState",
        "MouseTracker",
        "Style",
        "Hyperlink",
        "Indexed",
        "RGB",
        "FlightRecorder",
        "CompositeRecorder",
        "ControlParser",
        "PosixPty",
        "ConPty",
        "CellPixels",
        "PixelPosition",
        "Rect",
        "Position",
        "Size",
        "Span",
    ]
)
INHERITED = {
    "Frame": "Region",
    "Process": "Session",
    "AsyncWriteSession": "AsyncReadSession",
}
SUMMARY = {
    "frame.BLANK": "The default unwritten, single-column cell.",
    "profiles.DEFAULT": "Use the default Published Frame guest capabilities.",
    "profiles.GHOSTTY": "Advertise the Ghostty personality and its editing rules.",
    "profiles.XTERM": "Advertise xterm keyboard and query capabilities.",
    "profiles.KITTY": "Advertise Kitty keyboard and graphics capabilities.",
    "profiles.LINUX_CONSOLE": "Use Linux console keyboard and display behavior.",
    "contrib.tmux.PROFILE": "Use the default guest profile for an inner tmux pane.",
    "parser.Action": "Union of the values returned by the streaming parser.",
    "parser.ParserEncoding": "Choose the UTF-8 or Latin-1 wire decoder.",
    "events.KnownEvent": "Union of the built-in terminal callbacks.",
    "events.Urgency": "Low, normal or high notification urgency.",
    "config.RGB": (
        "The red, green and blue channel tuple accepted by {py:class}`Theme`. "
        "Construct a direct cell color with {py:class}`~libvt.style.RGB`."
    ),
    "style.Color": "A named, indexed or RGB color, or the terminal default.",
    "input.InputEvent": "Union of keyboard, mouse, focus, text and paste requests.",
    "input.NewlineMode": "Choose how submitted text represents line endings.",
    "observation.Condition": (
        "Text to find or a predicate that receives a published Frame."
    ),
    "session.Argv": "Command arguments supplied to the native child process.",
    "backends.Backend": "A POSIX PTY or Windows ConPTY selection.",
    "testing.Actual": "A captured region or an owner that publishes a Frame.",
    "testing.CursorExpectation": (
        "A display position, an absent cursor or an unchecked cursor."
    ),
    "frame.Frame": (
        "An immutable viewport with its captured history, palette, cursor and guest "
        "metadata."
    ),
    "contrib.syrupy.vt_snapshot": (
        "Match typed terminal values with the installed Syrupy extension."
    ),
}


WAIT_DIAGNOSTICS = {
    "phase": "str",
    "frame": "Frame",
    "capture": "Capture | None",
    "condition": "Condition | None",
    "parser_state": "str | None",
    "recent_bytes": "bytes",
    "eof": "bool",
}

# Fields set by an owning process or subscriber have no class-level defaults.
INSTANCE_FIELDS = {
    "Process": {"pid": "int", "backend": "BackendInfo", "host_size": "Size"},
    "Observer": {"initial": "Frame", "last": "Frame"},
    "View": {"source": "FrameSource"},
    "Parser": {"encoding": "ParserEncoding", "state": "str", "offset": "int"},
    "Recording": {"complete": "bool", "source": "str"},
    "PaneControl": {"pane_id": "str", "server": "ControlClient"},
    "PaneObserver": {"pane_id": "str", "paused": "bool"},
    "ProtocolError": {"family": "str", "detail": "str", "offset": "int | None"},
    "ObservationGap": {
        "reason": "str",
        "last_revision": "Revision",
        "baseline": "Frame | None",
    },
    "BackendError": {"backend": "str", "operation": "str", "capture": "Capture"},
    "ProcessFailed": {"result": "Completed"},
    "WaitTimeout": {**WAIT_DIAGNOSTICS, "timeout": "float | None"},
    "RunTimeout": {
        **WAIT_DIAGNOSTICS,
        "capture": "Capture",
        "command": "tuple[str, ...]",
        "timeout": "float",
        "returncode": "int | None",
    },
    "EndOfStream": WAIT_DIAGNOSTICS,
    "ScreenMismatch": {"actual": "Region | None"},
}

FIELD_HELP = {
    "BackendInfo.name": "The backend identifier, such as `posix-pty` or `conpty`.",
    "BackendInfo.available": "Whether the host can honor this backend request.",
    "BackendInfo.reason": (
        "The reason a request is unavailable. Available requests carry `None`."
    ),
    "BackendInfo.features": "Capabilities of this request on the current host.",
    "PosixPty.mode": (
        "Initial line discipline. Choose `native` to keep the slave settings, "
        "or select `cooked`, `cbreak` or `raw`. The child can change it later."
    ),
    "PosixPty.echo": (
        "Override the slave's initial echo setting. `None` keeps the setting "
        "selected by the line discipline."
    ),
    "PosixPty.python_executable": (
        "Interpreter for the controlling-terminal launcher. `None` uses the "
        "current Python executable. The launcher then runs the requested child."
    ),
    "ConPty.eof": (
        "Use `natural` to wait for native stream EOF. `close_on_exit` closes "
        "the pseudoconsole after the direct child exits."
    ),
    "Revision.source": "Identifier scoped to the publication source.",
    "Revision.epoch": "Generation used to reject a baseline from before a reset.",
    "Revision.serial": "Sequence number within the matching source, epoch and view.",
    "Revision.view": "Viewport identity. Source publications use zero.",
    "Changes.frame": "The publication to draw before saving its revision.",
    "Changes.from_revision": (
        "The requested baseline, or `None` when no baseline was supplied."
    ),
    "Changes.full_repaint": "Draw the complete viewport when this flag is set.",
    "Changes.spans": (
        "Half-open column intervals in the target viewport. They include the "
        "previous and current visible cursor cells when the cursor changes."
    ),
    "Changes.scroll_rows": (
        "Number of rows newly retained in history. Apply the spans to the "
        "prior drawing using fixed viewport coordinates."
    ),
    "Changes.history_added": "Number of rows added to retained history.",
    "Changes.history_evicted": (
        "Number of retained baseline rows that are absent from the target."
    ),
    "Changes.cursor_changed": (
        "Whether the captured cursor changed, including its pending wrap state."
    ),
    "Changes.appearance_changed": (
        "Whether the theme, including its palette, or reverse-video state changed."
    ),
    "Changes.metadata_changed": (
        "Whether title, shell, status or terminal mode metadata changed."
    ),
    "Changes.graphics_changed": "Whether the captured graphics state changed.",
    "Changes.reason": "The explanation when a full repaint is needed.",
    "Style.underline": "SGR cells carry a named {py:class}`UnderlineStyle` value.",
    "Style.fg": "Named, indexed or direct {py:class}`RGB` foreground, or the default.",
    "RGB.r": "Red intensity from 0 to 255.",
    "RGB.g": "Green intensity from 0 to 255.",
    "RGB.b": "Blue intensity from 0 to 255.",
    "ScreenMismatch.actual": "The retained region captured at the failed assertion.",
    "RunTimeout.command": "Arguments passed to the native child.",
    "RunTimeout.timeout": "The one-shot deadline budget in seconds.",
    "RunTimeout.returncode": "Direct-child status after cleanup, when available.",
    "WaitTimeout.timeout": "The timeout in seconds, or `None` if unknown.",
    "WaitTimeout.frame": "The latest published frame at the timeout.",
    "WaitTimeout.capture": "Transport evidence recorded at the timeout when available.",
    "EndOfStream.frame": "The final publication available to this waiter.",
    "EndOfStream.capture": "Transport evidence captured at EOF when available.",
    "Process.pid": "The native identifier of the directly launched child.",
    "Process.host_size": "Most recently confirmed host geometry.",
    "Observer.initial": "The publication current when the observer registered.",
    "Observer.last": "The last publication returned to this subscriber.",
    "ObservationGap.baseline": "Recovery publication supplied by the source.",
    "Recording.complete": "Whether all operations fit inside the recording budget.",
    "Cell.text": "The grapheme retained in this display cell.",
    "Cell.width": (
        "Display columns occupied by the glyph. A continuation has width zero."
    ),
    "Cell.role": "Identifies a normal glyph, a wide leading cell or its continuation.",
    "Cell.style": "Frozen SGR attributes at the time this cell was written.",
    "Cell.hyperlink": "OSC 8 destination in effect when the glyph was written.",
    "Cell.written": "Whether the guest explicitly wrote this column.",
    "Cell.protected": "Whether selective erase preserves this cell.",
    "Row.cells": (
        "Physical cells in display-column order, including wide continuations."
    ),
    "Row.wrapped": "Whether this row soft-wraps into its successor.",
    "Row.identity": "An identity retained with the stored row.",
    "Region.grid": "The physical rows in this selection.",
    "Region.cols": "Width of the selection in display columns.",
    "Region.cursor": "Cursor in local coordinates when its position is available.",
    "Region.revision": (
        "The publication or view revision that produced this selection."
    ),
    "Region.appearance": "The captured theme and palette used to resolve cell colors.",
    "Frame.history": (
        "Retained rows before the top of the active viewport, oldest first."
    ),
    "Frame.cell_pixels": (
        "The measured width and height of a display cell when supplied."
    ),
    "Frame.buffer_kind": "The active buffer at publication.",
    "Frame.input_state": "Input modes captured with this publication.",
    "Frame.modes": "Mode numbers enabled at this revision.",
    "Frame.title": "The title last reported by the guest.",
    "Frame.icon_title": "The optional icon title reported by an OSC title command.",
    "Frame.window_name": (
        "The inner tmux window name when the guest profile permits it."
    ),
    "Frame.shell": "Current and completed commands reported by shell integration.",
    "Frame.statuses": "Rex tasks reported at this revision, keyed by task ID.",
    "Frame.cwd": "The reported directory, including its original wire spelling.",
    "Frame.graphics": "Image placements in retained-row coordinates.",
    "Frame.prompt_zones": "Primary-shell boundaries in wire order.",
    "Frame.fidelity": "Evidence available for this publication or external capture.",
}


TASK_GUIDE = {
    "frames/frame/locate-viewport-and-history-rows": (
        "Index a {py:class}`Frame` to read the visible rows. "
        "Use {py:meth}`Frame.at_abs` "
        "to look up a row from earlier output and {py:meth}`Frame.viewport_row` to "
        "check whether it is still visible. The {doc}`scrollback recipe "
        "</examples/terminal-basics/scrollback-reflow>` follows rows through a resize."
    ),
    "frames/frame/export-or-compare-a-frame": (
        "The {doc}`export recipe </examples/parsing-styling/formatter-exports>` "
        "writes one frame as HTML, VT or plain text. The {doc}`changed-row recipe "
        "</examples/terminal-basics/incremental-deltas>` applies row changes "
        "between two publications."
    ),
    "frames/frame/inspect-terminal-metadata": (
        "Follow {py:attr}`Frame.buffer_kind` in the {doc}`alternate-screen recipe "
        "</examples/terminal-basics/alt-screen-tui>` as the TUI enters and "
        "restores the shell."
    ),
    "terminal/terminal/observe-published-and-working-cells": (
        "The {doc}`retained-frame recipe </examples/terminal-basics/snapshots>` "
        "reads styled cells after the progress line repaints."
    ),
    "tmux/profile": (
        "The {doc}`inner-pane recipe </examples/tmux/tmux-profile>` selects "
        "a server version and reads a styled pane frame."
    ),
}


CLASS_HELP = {
    "style.RGB": (
        "Build a direct color for {py:attr}`Style.fg`, {py:attr}`Style.bg` or "
        "{py:attr}`Style.underline_color`. Its three channels also compare equal "
        "to a plain RGB tuple. Existing code can import this class as "
        "{py:class}`RgbColor`.\n\n"
        "```{doctest}\n"
        ">>> from libvt.style import RGB\n"
        ">>> ink = RGB(r=40, g=180, b=160)\n"
        ">>> ink.g, ink == (40, 180, 160)\n"
        "(180, True)\n"
        "```"
    ),
    "style.Indexed": (
        "An explicit palette index stays distinct from the same number in "
        "{py:class}`AnsiColor`. The previous import {py:class}`IndexedColor` "
        "constructs the same value."
    ),
    "style.UnderlineStyle": (
        "Compare {py:attr}`Style.underline` with a named wire value, such as "
        "{py:attr}`UnderlineStyle.CURLY` for SGR 4:3. "
        "{py:attr}`Style.underline_color` stores the line's color separately."
    ),
    "frame.Frame": (
        "Read {py:attr}`Terminal.frame <libvt.terminal.Terminal.frame>` or "
        "{py:attr}`Session.frame <libvt.session.Session.frame>` to retain a "
        "publication. The "
        "{doc}`wide-cell example </api/frames>` keeps a frame across a "
        "subsequent write."
    ),
    "frame.Region": (
        "Slice a {py:class}`~libvt.frame.Frame` by display column. The "
        "{doc}`physical coordinates guide </topics/coordinates>` shows how a "
        "crop retains its original position."
    ),
    "frame.Cell": (
        "Read a cell using {py:meth}`Region.__getitem__`. Its "
        "{py:class}`~libvt.style.Style` and optional "
        "{py:class}`~libvt.style.Hyperlink` stay with the saved publication."
    ),
    "frame.Row": (
        "Index {py:class}`Frame` or {py:class}`Region` to read a physical row. The "
        "{doc}`slicing recipe </examples/terminal-basics/views-slicing>` "
        "groups its cells with {py:attr}`Row.runs`."
    ),
    "frame.Revision": (
        "Pass a saved revision to "
        "{py:meth}`~libvt.terminal.Terminal.changes_since`. See "
        "{doc}`incremental redraw "
        "</examples/terminal-basics/incremental-deltas>` for a working "
        "renderer."
    ),
    "frame.Changes": (
        "Read the result of {py:meth}`~libvt.terminal.Terminal.changes_since`. A "
        "{py:class}`RowChanges` instead describes the data needed to update "
        "stored rows."
    ),
    "frame.RowChanges": (
        "Obtain a delta from {py:meth}`Frame.row_changes_since` and apply it "
        "with {py:meth}`RowChanges.apply_rows`."
    ),
    "frame.Fidelity": (
        "Read {py:attr}`Frame.fidelity` before using a value imported through "
        "{py:func}`~libvt.contrib.tmux.decode_capture`. The {doc}`pane guide "
        "</topics/tmux-pane>` shows which native samples establish each "
        "field."
    ),
    "terminal.Terminal": (
        "Call {py:meth}`Terminal.feed` with ordered guest output, then read "
        "{py:attr}`Terminal.frame`. The {doc}`quickstart </quickstart>` also "
        "shows when a caller needs {py:func}`~libvt.session.spawn`."
    ),
    "parser.Parser": (
        "Feed fragments through {py:meth}`Parser.feed` or supply a "
        "{py:class}`WireActionSink` to {py:meth}`Parser.feed_wire_to`. See "
        "{doc}`split control delivery </topics/parsing>`."
    ),
    "session.Session": (
        "Use {py:meth}`Session.wait_for` to match the screen and "
        "{py:meth}`Session.capture` for transport evidence. {py:func}`spawn` "
        "returns the writable {py:class}`Process`."
    ),
    "session.Process": (
        "Enter the context returned by {py:func}`spawn`. The {doc}`native child "
        "guide </topics/native-child>` waits for readiness, sends a line and "
        "confirms the child's reply."
    ),
    "session.Completed": (
        "Read the result of {py:func}`run`. Call "
        "{py:meth}`Completed.check_returncode` to convert a nonzero exit into "
        "{py:exc}`~libvt.errors.ProcessFailed`."
    ),
    "aio.AsyncProcess": (
        "Use {py:func}`spawn` in an asynchronous context. The {doc}`async PTY "
        "recipe </examples/subprocesses-async/aio-pty-session>` drives an "
        "owned child."
    ),
    "aio.AsyncTerminalStream": (
        "Use {py:meth}`AsyncTerminalStream.pump_once` to consume one read, or "
        "{py:meth}`AsyncTerminalStream.start` for background reads. The "
        "{doc}`stream guide </topics/attached-streams>` continues an existing terminal."
    ),
    "aio.AsyncObserver": (
        "Register {py:meth}`AsyncReadSession.observe` before the bytes arrive. "
        "The {doc}`attached-stream guide </topics/attached-streams>` uses "
        "{py:meth}`AsyncObserver.wait_for_appearance` to recover a transient frame."
    ),
    "aio.AsyncReadSession": (
        "Call {py:func}`attach` with a reader. The {doc}`attached-stream guide "
        "</topics/attached-streams>` reads the last publication at EOF."
    ),
    "aio.AsyncWriteSession": (
        "Pass a writer to {py:func}`attach` to enable input and device replies. "
        "{py:meth}`AsyncWriteSession.drain` waits for queued transport writes."
    ),
    "observation.Observer": (
        "Open {py:meth}`~libvt.terminal.Terminal.observe` before taking the "
        "action under test. {doc}`Waiting for a transient frame "
        "</topics/session-waits>` shows why two independent publications "
        "matter."
    ),
    "observation.View": (
        "Create a view with {py:meth}`~libvt.terminal.Terminal.open_view`. "
        "Retain a {py:class}`Bookmark` for a match that may move during reflow."
    ),
    "recording.Checkpoint": (
        "Save {py:meth}`~libvt.terminal.Terminal.checkpoint` and pass the loaded "
        "state to {py:meth}`~libvt.terminal.Terminal.resume`. The "
        "{doc}`checkpoint example </topics/checkpoints>` continues a split "
        "CSI."
    ),
    "recording.Recording": (
        "Start {py:meth}`~libvt.terminal.Terminal.record` to save ordered "
        "actions. Use {py:meth}`Recording.replay` to return to a mark. See "
        "{doc}`failure replay </topics/failure-replay>`."
    ),
    "graphics.Placement": (
        "Read {py:attr}`~libvt.frame.Frame.graphics` and check "
        "{py:meth}`Placement.occupies` before drawing a cell. See {doc}`visible "
        "placements </topics/graphics>`."
    ),
    "errors.RunTimeout": (
        "Inspect the direct child's status and the captured output after "
        "{py:func}`~libvt.session.run` or {py:func}`~libvt.aio.run` "
        "exceeds its budget. "
        "See the {doc}`native child guide </topics/native-child>`."
    ),
    "errors.WaitTimeout": (
        "Inspect the saved frame and transport capture when "
        "{py:meth}`~libvt.session.Session.wait_for` expires. {py:exc}`EndOfStream` "
        "signals that the stream ended first."
    ),
    "errors.ObservationGap": (
        "Read {py:attr}`ObservationGap.baseline` and obtain a new "
        "{py:class}`~libvt.observation.Observer`. See {doc}`transient repaints "
        "</topics/session-waits>`."
    ),
    "contrib.tmux.PaneCapture": (
        "Use {py:func}`decode_capture` on stored output or {py:func}`capture_pane` "
        "to build a native command. The {doc}`pane guide </topics/tmux-pane>` "
        "compares trim and fidelity evidence."
    ),
    "contrib.tmux.ControlClient": (
        "Use {py:func}`connect` to attach to an existing server. "
        "{py:meth}`ControlClient.watch_pane` follows its current occupant in the "
        "attached session."
    ),
    "contrib.syrupy.VtSnapshotExtension": (
        "Serialize a {py:class}`~libvt.terminal.Terminal`, "
        "{py:attr}`~libvt.terminal.Terminal.frame`, "
        "{py:class}`~libvt.frame.Region` or "
        "{py:class}`~libvt.testing.VtScreenView` in the single versioned "
        "format shared by {py:func}`~libvt.testing.serialize_vt_snapshot` and "
        "{py:func}`~libvt.testing.golden`. See the "
        "{doc}`Syrupy guide </topics/visual-snapshots>`."
    ),
}


MODULE_GUIDE = {
    "terminal": (
        "Follow the {doc}`terminal walkthrough "
        "</examples/terminal-basics/walkthrough>` to feed a trace to "
        "{py:meth}`Terminal.feed` and inspect the published "
        "{py:attr}`Terminal.frame`."
    ),
    "frame": (
        "The {doc}`slicing recipe </examples/terminal-basics/views-slicing>` "
        "reads {py:class}`Region` and {py:class}`Row` values in physical columns."
    ),
    "observation": (
        "Try the {doc}`scrollback recipe "
        "</examples/terminal-basics/scrollback-reflow>` to keep a "
        "{py:class}`View` over a changing display."
    ),
    "style": (
        "The {doc}`SGR recipe </examples/parsing-styling/style-sgr-palette>` "
        "inspects colors, underline and emphasis through {py:class}`Style`."
    ),
    "graphics": (
        "The {doc}`SIXEL and Kitty recipe "
        "</examples/protocols-events/graphics-placements>` compares "
        "{py:class}`Placement` coordinates with decoded pixels."
    ),
    "input": (
        "The {doc}`input protocol recipe "
        "</examples/protocols-events/input-protocols>` encodes a "
        "{py:class}`Key`, paste and focus using the active {py:class}`InputState`."
    ),
    "parser": (
        "The {doc}`split-byte recipe "
        "</examples/parsing-styling/parser-chunking>` feeds partial controls "
        "to {py:meth}`Parser.feed` and inspects their final actions."
    ),
    "events": (
        "The {doc}`OSC callbacks recipe "
        "</examples/protocols-events/osc-events-export>` records typed "
        "{py:class}`Event` values beside the screen that produced them."
    ),
    "config": (
        "The {doc}`limits recipe "
        "</examples/configuration/limits-and-errors>` sets a {py:class}`Policy` "
        "and {py:class}`Limits` on the emulator."
    ),
    "profiles": (
        "The {doc}`profile comparison "
        "</examples/configuration/profiles-comparison>` runs an identical "
        "trace under named guest personalities."
    ),
    "modes": (
        "The {doc}`mode query recipe "
        "</examples/parsing-styling/modes-dec-ansi>` inspects a "
        "{py:class}`DecMode` before and after a guest mode change."
    ),
    "status": (
        "The {doc}`Rex recipe </examples/protocols-events/status-osc-7501>` "
        "tracks a reported {py:class}`ProgramStatus` as a task changes state."
    ),
    "host": (
        "The {doc}`OSC events recipe "
        "</examples/protocols-events/osc-events-export>` captures "
        "{py:class}`ReportedDirectory` metadata from guest output."
    ),
    "unicode": (
        "The {doc}`display-cell walkthrough "
        "</examples/terminal-basics/walkthrough>` shows why one grapheme can "
        "occupy two columns. Use {py:func}`width` to measure it."
    ),
    "codec": (
        "The {doc}`trace explanation recipe "
        "</examples/parsing-styling/render-strip-explain>` compares "
        "{py:func}`explain` with rendered and stripped text."
    ),
    "session": (
        "The {doc}`interactive child recipe "
        "</examples/subprocesses-async/subprocess-pty>` opens {py:func}`spawn`, "
        "submits input and waits for the child's reply."
    ),
    "aio": (
        "Use {py:func}`attach` in the {doc}`stream recipe "
        "</examples/subprocesses-async/aio-stream-transport>` or drive a "
        "native process with the {doc}`async PTY recipe "
        "</examples/subprocesses-async/aio-pty-session>`."
    ),
    "backends": (
        "The {doc}`native child recipe "
        "</examples/subprocesses-async/subprocess-pty>` launches a terminal "
        "process. Use {py:func}`probe` to inspect the selected backend's "
        "capabilities."
    ),
    "contrib.tmux": (
        "The {doc}`window recipe </examples/tmux/tmux-composite>` composes "
        "addressed panes. The {doc}`control recipe "
        "</examples/tmux/tmux-control>` parses captured command and pane "
        "records."
    ),
    "testing": (
        "The {doc}`physical assertion recipe "
        "</examples/testing/assert-screen-box>` checks cell layout with "
        "{py:func}`assert_box`. The {doc}`diff recipe "
        "</examples/testing/testing-diffs>` compares successive "
        "publications."
    ),
    "contrib.pytest": (
        "The {doc}`pytest recipe </examples/testing/pytest-fixtures>` "
        "creates an isolated terminal with {fixture}`vt_factory` and checks "
        "its content."
    ),
    "contrib.syrupy": (
        "The {doc}`Syrupy snapshot recipe "
        "</examples/testing/syrupy-snapshots>` serializes a terminal "
        "publication through {py:class}`VtSnapshotExtension`."
    ),
    "recorder": (
        "The {doc}`flight recorder recipe "
        "</examples/testing/recorder-replay>` contrasts the bytes retained "
        "by {py:class}`FlightRecorder` with the displayed cells."
    ),
    "recording": (
        "The {doc}`checkpoint guide </topics/checkpoints>` resumes partial "
        "input and uses {py:meth}`Recording.replay` to revisit a named mark."
    ),
    "errors": (
        "The {doc}`limit and error recipe "
        "</examples/configuration/limits-and-errors>` rejects an unsafe "
        "paste and compares a mismatched screen. A {doc}`session wait "
        "</topics/session-waits>` can raise {py:exc}`WaitTimeout` "
        "or {py:exc}`EndOfStream`."
    ),
    "contrib.accelerator": (
        "The {doc}`native scanner companion </topics/companion-scanner>` "
        "compiles its C scanner, calls {py:func}`select` and verifies the "
        "resulting frames. {doc}`The native engine </topics/packed-cells>` "
        "loads at the first terminal from bundled platform wheels or an "
        "installed `libvt-native` package; "
        "{py:func}`status` says whether it did."
    ),
}
