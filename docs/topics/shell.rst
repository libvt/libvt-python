Read shell prompts and program status
=====================================

Read :attr:`~libvt.frame.Frame.shell` for reported commands and
:attr:`~libvt.frame.Frame.statuses` for Rex tasks. The :doc:`Rex status
recipe </examples/protocols-events/status-osc-7501>` shows state transitions. :attr:`~libvt.frame.StatusMap.most_urgent` selects
the task. :attr:`~libvt.status.ProgramStatus.effective_app` follows its
reported parent application.

Find the task that needs attention
----------------------------------

>>> from libvt import Terminal
>>> term = Terminal()
>>> term.feed(b"\x1b]7501;id=build:state=working:app=make\x07")
>>> term.feed(b"\x1b]7501;id=build/sign:state=blocked:kind=auth\x07")
>>> task = term.frame.statuses.most_urgent
>>> task.id, task.effective_app, task.kind.value
('build/sign', 'make', 'auth')

Locate a shell boundary
-----------------------

:attr:`~libvt.frame.Frame.prompt_zones` records primary-shell positions in
wire order with absolute row and display column. A :class:`~libvt.events.PromptMark`
callback supplies the live position. An archived frame or an imported tmux
pane can have incomplete history. Check :attr:`~libvt.frame.Frame.fidelity`
before interpreting an absent boundary.

:class:`~libvt.host.ReportedDirectory` preserves the guest's raw spelling.
Use :func:`~libvt.host.directory_path` to interpret the directory under the
caller's local-host rules. A Windows UNC result requires approval for its
server, whether it came from a file URI or a slash-delimited share name.
A remote drive-letter URI needs a host-specific mapping.
The optional ``encoding`` decodes the peer’s path bytes. If they cannot be
decoded, the retained report still exposes its original bytes and display text.

>>> from libvt.host import directory_path, reported
>>> remote = reported(b"//builder/work/notes")
>>> directory_path(remote, flavor="windows", authorities=()) is None
True
>>> directory_path(remote, flavor="windows", authorities={"builder"}).as_posix()
'//builder/work/notes'
