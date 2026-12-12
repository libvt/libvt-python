Use an optional integration
===========================

:class:`~libvt.terminal.Terminal`, the native process drivers and
:func:`~libvt.testing.assert_box` ship in the dependency-free base wheel.
Choose an integration when your caller uses an external program, library or
testing framework.

.. grid:: 1 1 2 2
   :gutter: 2 2 3 3

   .. grid-item-card:: pytest fixtures
      :link: /examples/testing/pytest-fixtures
      :link-type: doc

      Create a fresh emulator, parser, recorder or child for each test.

   .. grid-item-card:: Syrupy snapshots
      :link: /examples/testing/syrupy-snapshots
      :link-type: doc

      Record a published frame in an Amber file and compare the next run.

   .. grid-item-card:: tmux integration
      :link: /topics/tmux-pane
      :link-type: doc

      Decode a saved capture or run a command against a named live pane.

   .. grid-item-card:: Native scanner
      :link: /topics/companion-scanner
      :link-type: doc

      Build a local shared library and measure its printable-run scanner.

Install or load the pytest plugins
----------------------------------

From the source distribution, install ``.[pytest]`` for
:mod:`libvt.contrib.pytest`. Use ``.[syrupy]`` for both pytest and
:mod:`libvt.contrib.syrupy`. Ordinary pytest discovery registers the
fixtures automatically. A suite that disables discovery can select them
explicitly.

.. code-block:: console

   $ python -m pip install '.[syrupy]'
   $ PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -p syrupy -p libvt.contrib.pytest -p libvt.contrib.syrupy

:fixture:`vt_factory` starts a terminal with caller-selected geometry. The
:doc:`snapshot recipe </examples/testing/syrupy-snapshots>` shows its saved
form. ``--vt-replay-dir=failures`` writes failure recordings for tracked
tests.

Test a POSIX child with asyncio
-------------------------------

:fixture:`vt_pty` returns a :class:`~libvt.contrib.pytest.PtyFactory`. Its
async context opens a native PTY on entry and reaps the child on exit.
Use :fixture:`vt_spawn` for an entered synchronous process and
:fixture:`vt_async_spawn` for the same native child driven from asyncio. All
three factories capture output from the first read when replay recording is
enabled. :fixture:`vt_tmux` starts a tmux server on a private socket, and
:fixture:`vt_timeout` scales wait deadlines for a slow machine. The
:doc:`full-screen program recipes </topics/full-screen-programs>` show each one.

.. code-block:: python

   import asyncio
   import sys

   from libvt.contrib.pytest import PtyFactory


   def test_prompt(vt_pty: PtyFactory) -> None:
       async def interact() -> None:
           argv = [sys.executable, "-u", "-c", "print('ready'); print(input())"]
           async with vt_pty(argv, rows=3, cols=12) as child:
               await child.wait_for("ready")
               child.send_line("hello")
               assert await child.process.wait() == 0

       asyncio.run(interact())

Outside pytest, :func:`~libvt.aio.open_pty` supplies the same context.
:meth:`~libvt.aio.PtySession.drain` waits for its bounded input queue to
reach the configured high-water mark. Closing a session while accepted
input remains unwritten wakes a pending drain with ``OSError(ECANCELED)``. New writes during close
raise ``OSError(EBADF)``.

A child can exit while its worker still has the terminal open. Await
``child.process.wait()`` for that direct child's status. Read
:meth:`~libvt.aio.PtyTerminal.working_frame` to inspect held output and
:attr:`~libvt.aio.PtyTerminal.frame` for the last publication. Natural
EOF publishes the remaining output. :attr:`~libvt.aio.PtySession.closed_before_eof`
records whether local shutdown began while the terminal was still open.

For a child launched by :func:`~libvt.aio.open_pty` on Linux with process-group
pidfd support, :meth:`~libvt.aio.PtySession.aclose` signals the original group
by its pinned identity, including after its leader exits. It allows hangup and
termination handlers to finish before forcing exit. On hosts without that
kernel capability, close releases the PTY and reaps its direct child.
A :doc:`transferred PTY </topics/native-child>` signals its supplied direct child.
The :doc:`process session guide </topics/hosting>` covers direct-child
operations on :class:`~libvt.session.Process`.

Use a program or shared library
-------------------------------

:func:`~libvt.contrib.tmux.decode_capture` decodes stored bytes with the
base wheel. :func:`~libvt.contrib.tmux.connect` uses a native ``tmux``
executable on the caller's PATH and an existing server socket.
:func:`~libvt.contrib.accelerator.select` loads a shared library supplied by
the caller. Install the ``tmux`` executable or compile the scanner
separately. The ``tmux`` and ``accelerator`` package extras add no Python
dependencies. The ``native`` extra installs the ``libvt-native`` engine, which
:doc:`the first terminal loads automatically <packed-cells>`.
