# Frame publication and terminal ownership

## Read a display

{py:attr}`~libvt.terminal.Terminal.frame` publishes an immutable viewport.
During a synchronized update it keeps the previous display until the guest
commits. {py:meth}`~libvt.terminal.Terminal.working_frame` exposes the
in-progress paint. The {doc}`publication guide </topics/publications>` feeds
one update and reads both values.

## Follow updates

A renderer records its last successful revision and calls
{py:meth}`~libvt.terminal.Terminal.changes_since`. A test can subscribe before
sending input through {py:meth}`~libvt.terminal.Terminal.observe`. A stalled
reader gets {py:exc}`~libvt.errors.ObservationGap` and a recovery baseline.
The {doc}`incremental updates recipe </examples/terminal-basics/incremental-deltas>`
compares two actual publications.

## Own a transport

{py:func}`~libvt.session.spawn` owns a child and its terminal. The child's
{py:meth}`~libvt.session.Process.wait_exit` and the transport's
{py:meth}`~libvt.session.Process.wait_eof` observe different boundaries.
{py:func}`~libvt.aio.attach` accepts an independently owned connection.
See the {doc}`native child </topics/native-child>` and
{doc}`stream attachment </topics/attached-streams>` examples.
