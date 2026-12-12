.. example-for:: pytest-plugin/processfactory

A :class:`~libvt.contrib.pytest.ProcessFactory` launches the child immediately. The fixture owns teardown after the test checks its published size and return code.

.. container:: libvt-pytest-example

   .. code-block:: python

      import sys
      from libvt.contrib.pytest import ProcessFactory

   .. literalinclude:: /_ext/reference_examples/fixture_usage.py
      :language: python
      :pyobject: test_process_factory

The :download:`fixture example file </_ext/reference_examples/fixture_usage.py>`
can also be collected directly with pytest.

.. example-for:: pytest-plugin/ptyfactory

A :class:`~libvt.contrib.pytest.PtyFactory` returns an async context. This POSIX test starts the child on entry and checks its actual output.

.. container:: libvt-pytest-example

   .. code-block:: python

      import asyncio
      import os
      import sys
      import pytest
      from libvt.contrib.pytest import PtyFactory

   .. literalinclude:: /_ext/reference_examples/fixture_usage.py
      :language: python
      :pyobject: test_pty_factory

The :download:`fixture example file </_ext/reference_examples/fixture_usage.py>`
can also be collected directly with pytest.

.. example-for:: pytest-plugin/terminalfactory

A :class:`~libvt.contrib.pytest.TerminalFactory` can model two different devices in one test. Four bytes wrap only on the narrower viewport.

.. container:: libvt-pytest-example

   .. code-block:: python

      from libvt.contrib.pytest import TerminalFactory

   .. literalinclude:: /_ext/reference_examples/fixture_usage.py
      :language: python
      :pyobject: test_factory_geometry

The :download:`fixture example file </_ext/reference_examples/fixture_usage.py>`
can also be collected directly with pytest.

.. example-for:: pytest-plugin/vt-factory

Use :fixture:`vt_factory` when the test needs a callback. A BEL reaches the callback while the preceding characters stay on screen.

.. container:: libvt-pytest-example

   .. code-block:: python

      from libvt.contrib.pytest import TerminalFactory
      from libvt.events import Bell

   .. literalinclude:: /_ext/reference_examples/fixture_usage.py
      :language: python
      :pyobject: test_event_callback

The :download:`fixture example file </_ext/reference_examples/fixture_usage.py>`
can also be collected directly with pytest.

.. example-for:: pytest-plugin/vt-parser

Feed two separate reads through the function-scoped :fixture:`vt_parser` and inspect the completed cursor-query action.

.. container:: libvt-pytest-example

   .. code-block:: python

      from libvt.parser import Parser

   .. literalinclude:: /_ext/reference_examples/fixture_usage.py
      :language: python
      :pyobject: test_incremental_parser

The :download:`fixture example file </_ext/reference_examples/fixture_usage.py>`
can also be collected directly with pytest.

.. example-for:: pytest-plugin/vt-pty

Use :fixture:`vt_pty` to send a line on a POSIX controlling terminal. The asserted phrase is printed by the child after it reads the submitted name.

.. container:: libvt-pytest-example

   .. code-block:: python

      import asyncio
      import os
      import sys
      import pytest
      from libvt.contrib.pytest import PtyFactory

   .. literalinclude:: /_ext/reference_examples/fixture_usage.py
      :language: python
      :pyobject: test_pty_input

The :download:`fixture example file </_ext/reference_examples/fixture_usage.py>`
can also be collected directly with pytest.

.. example-for:: pytest-plugin/vt-recorder

The function-scoped :fixture:`vt_recorder` observes bytes processed by :fixture:`vt_terminal`. The expected tail includes the carriage return used to overwrite the first cell.

.. container:: libvt-pytest-example

   .. code-block:: python

      from libvt import Terminal
      from libvt.recorder import FlightRecorder

   .. literalinclude:: /_ext/reference_examples/fixture_usage.py
      :language: python
      :pyobject: test_raw_tail

The :download:`fixture example file </_ext/reference_examples/fixture_usage.py>`
can also be collected directly with pytest.

.. example-for:: pytest-plugin/vt-spawn

Submit input after a native child publishes its prompt. :fixture:`vt_spawn` closes the owned process at teardown.

.. container:: libvt-pytest-example

   .. code-block:: python

      import sys
      from libvt.contrib.pytest import ProcessFactory

   .. literalinclude:: /_ext/reference_examples/fixture_usage.py
      :language: python
      :pyobject: test_spawn_ack

The :download:`fixture example file </_ext/reference_examples/fixture_usage.py>`
can also be collected directly with pytest.

.. example-for:: pytest-plugin/vt-terminal

Read the actual cell style and first row from the default terminal fixture before the test ends.

.. container:: libvt-pytest-example

   .. code-block:: python

      from libvt import Terminal

   .. literalinclude:: /_ext/reference_examples/fixture_usage.py
      :language: python
      :pyobject: test_default_terminal

The :download:`fixture example file </_ext/reference_examples/fixture_usage.py>`
can also be collected directly with pytest.

.. example-for:: syrupy/vt-snapshot

.. _save-a-snapshot-with-pytest:

Save and compare a snapshot
---------------------------

Install ``libvt[syrupy]`` and download
:download:`fixture_usage.py </_ext/reference_examples/fixture_usage.py>`.
Run these commands from the download directory.

.. code-block:: console

   $ python -m pytest fixture_usage.py::test_saved_snapshot --snapshot-update
   $ python -m pytest fixture_usage.py::test_saved_snapshot

The first command writes ``__snapshots__/fixture_usage.ambr``.
The second compares the styled wide cell with the stored frame.

.. container:: libvt-pytest-example

   .. code-block:: python

      from syrupy.assertion import SnapshotAssertion
      from libvt.contrib.pytest import TerminalFactory

   .. literalinclude:: /_ext/reference_examples/fixture_usage.py
      :language: python
      :pyobject: test_saved_snapshot

.. example-for:: pytest-plugin/asyncprocessfactory

Use :class:`~libvt.contrib.pytest.AsyncProcessFactory` to type the fixture. The child starts when the test enters the context.

.. container:: libvt-pytest-example

   .. code-block:: python

      import asyncio
      import sys
      from libvt.contrib.pytest import AsyncProcessFactory

   .. literalinclude:: /_ext/reference_examples/fixture_usage.py
      :language: python
      :pyobject: test_async_geometry

.. example-for:: pytest-plugin/vt-async-spawn

Wait for a prompt before sending a line. The context closes the child even if the assertion fails.

.. container:: libvt-pytest-example

   .. code-block:: python

      import asyncio
      import sys
      from libvt.contrib.pytest import AsyncProcessFactory

   .. literalinclude:: /_ext/reference_examples/fixture_usage.py
      :language: python
      :pyobject: test_async_reply

.. example-for:: pytest-plugin/tmuxserver

Use the pane ID from :meth:`~libvt.contrib.pytest.TmuxServer.new_session` to query that pane.

.. container:: libvt-pytest-example

   .. code-block:: python

      from libvt.contrib.pytest import TmuxServer

   .. literalinclude:: /_ext/reference_examples/fixture_usage.py
      :language: python
      :pyobject: test_pane_size

.. example-for:: pytest-plugin/vt-tmux

Start a private server with the first session. Pytest stops it after the test and skips the test if tmux is missing.

.. container:: libvt-pytest-example

   .. code-block:: python

      from libvt.contrib.pytest import TmuxServer

   .. literalinclude:: /_ext/reference_examples/fixture_usage.py
      :language: python
      :pyobject: test_private_session

.. example-for:: pytest-plugin/vt-timeout

Pass the usual timeout in seconds. Set ``LIBVT_TIMEOUT_SCALE=3`` to allow fifteen seconds for this wait on a slow machine.

.. container:: libvt-pytest-example

   .. code-block:: python

      import sys
      from collections.abc import Callable
      from libvt.contrib.pytest import ProcessFactory

   .. literalinclude:: /_ext/reference_examples/fixture_usage.py
      :language: python
      :pyobject: test_scaled_wait

.. example-for:: tmux/connect

Pass an existing tmux socket to :func:`connect`. Leaving the context detaches the control client after reading the server version.

.. container:: libvt-tmux-example

   .. code-block:: python

      from pathlib import Path
      from libvt.contrib import tmux

   .. literalinclude:: /_ext/reference_examples/tmux_demo.py
      :language: python
      :pyobject: read_version

The :download:`complete runnable demonstration </_ext/reference_examples/tmux_demo.py>`
starts a private server and checks the child's reply in the pane and window.

.. example-for:: tmux/controlclient

Use :meth:`ControlClient.execute` with :func:`list_window` to discover the addressed pane IDs. The private demonstration returns one pane, ``%0``.

.. container:: libvt-tmux-example

   .. code-block:: python

      from libvt.contrib import tmux

   .. literalinclude:: /_ext/reference_examples/tmux_demo.py
      :language: python
      :pyobject: list_panes

The :download:`complete runnable demonstration </_ext/reference_examples/tmux_demo.py>`
starts a private server and checks the child's reply in the pane and window.

.. example-for:: tmux/panecontrol

Send a complete line through :meth:`PaneControl.send_line`. The addressed child in the demonstration reads the line and prints ``Saved Ada``.

.. container:: libvt-tmux-example

   .. code-block:: python

      from libvt.contrib import tmux

   .. literalinclude:: /_ext/reference_examples/tmux_demo.py
      :language: python
      :pyobject: send_name

The :download:`complete runnable demonstration </_ext/reference_examples/tmux_demo.py>`
starts a private server and checks the child's reply in the pane and window.

.. example-for:: tmux/paneobserver

Subscribe to the addressed pane before sending input. :meth:`PaneObserver.wait_for` also examines the captured initial pane, so an already visible READY satisfies the wait.

.. container:: libvt-tmux-example

   .. code-block:: python

      from libvt.contrib import tmux

   .. literalinclude:: /_ext/reference_examples/tmux_demo.py
      :language: python
      :pyobject: watch_ready

The :download:`complete runnable demonstration </_ext/reference_examples/tmux_demo.py>`
starts a private server and checks the child's reply in the pane and window.

.. example-for:: tmux/windowcapture

Read the native layout before requesting a :class:`WindowCapture`. Its frame composes the pane publications at the discovered rectangles.

.. container:: libvt-tmux-example

   .. code-block:: python

      from libvt.contrib import tmux

   .. literalinclude:: /_ext/reference_examples/tmux_demo.py
      :language: python
      :pyobject: read_window

The :download:`complete runnable demonstration </_ext/reference_examples/tmux_demo.py>`
starts a private server and checks the child's reply in the pane and window.
