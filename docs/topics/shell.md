# Read shell prompts and program status

Read {py:attr}`~libvt.frame.Frame.shell` for reported commands and
{py:attr}`~libvt.frame.Frame.statuses` for Rex tasks. The
{doc}`Rex status recipe </examples/protocols-events/status-osc-7501>` shows
state transitions. {py:attr}`~libvt.frame.StatusMap.most_urgent` selects the
task. {py:attr}`~libvt.status.ProgramStatus.effective_app` follows its reported
parent application.

## Find the task that needs attention

```{doctest}
>>> from libvt import Terminal
>>> term = Terminal()
>>> term.feed(b"\x1b]7501;id=build:state=working:app=make\x07")
>>> term.feed(b"\x1b]7501;id=build/sign:state=blocked:kind=auth\x07")
>>> task = term.frame.statuses.most_urgent
>>> task.id, task.effective_app, task.kind.value
('build/sign', 'make', 'auth')
```

Clearing a task removes its descendants. When the status budget fills,
a new task can displace the oldest non-root task. A new primary prompt
or {py:meth}`~libvt.terminal.Terminal.notify_process_exit` clears working,
blocked and idle tasks. Completed and failed tasks remain available.

## Locate a shell boundary

{py:attr}`~libvt.frame.Frame.prompt_zones` records primary-shell positions in
wire order with absolute row and display column. A
{py:class}`~libvt.events.PromptMark` callback supplies the live position. An
archived frame or an imported tmux pane can have incomplete history. Check
{py:attr}`~libvt.frame.Frame.fidelity` before interpreting an absent boundary.

Use {py:meth}`~libvt.frame.Frame.at_abs` to read a marked row while it is
retained. Marks can outlive an evicted row. Reflow updates the positions
of surviving marks. Alternate-screen marks reach the callback without
replacing the primary buffer's history.

An OSC 633 E report supplies command text. The C and D markers delimit
output. Finishing a nested command restores its parent in `frame.shell.current`.
Check `command.output.complete` before using the output. A running command
or one that lost its first rows to eviction can have only partial output.
OSC 133 and OSC 633 reports at the same boundary can share a marker.
A later finish report can supply a missing exit code.

## Interpret a reported directory

{py:class}`~libvt.host.ReportedDirectory` preserves the guest's raw spelling.
Use {py:func}`~libvt.host.directory_path` to interpret the directory under the
caller's local-host rules. A Windows UNC result requires approval for its
server, whether it came from a file URI or a slash-delimited share name.
A remote drive-letter URI needs a host-specific mapping.
The optional `encoding` decodes the peer’s path bytes. If they cannot be
decoded, the retained report still exposes its original bytes and display text.

```{doctest}
>>> from libvt.host import directory_path, reported
>>> remote = reported(b"//builder/work/notes")
>>> directory_path(remote, flavor="windows", authorities=()) is None
True
>>> directory_path(remote, flavor="windows", authorities={"builder"}).as_posix()
'//builder/work/notes'
```
