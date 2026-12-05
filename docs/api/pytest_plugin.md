# `libvt.pytest_plugin`

`libvt` registers an import-light `pytest11` plugin providing `vt_*` terminal,
parser, recorder, and POSIX PTY fixtures when
[pytest](https://docs.pytest.org/en/stable/) is installed:

```console
$ uv add --dev "libvt[pytest]>=0.0.1a6,<0.1"
```

## Quick start

Declare any `vt_*` fixture as a test parameter; `pytest` injects it
automatically. `libvt`'s own `conftest.py` also seeds these fixtures in
`doctest_namespace` so the examples below execute in CI:

```python
>>> from libvt.pytest_plugin import TerminalFactory
>>> from libvt.testing import assert_screen_box
>>> def test_inline_status(vt_factory: TerminalFactory) -> None:
...     term = vt_factory(rows=2, cols=10)
...     term.feed(b"\x1b[1;32mOK\x1b[0m\r\nready")
...     assert_screen_box(
...         term,
...         """
...         ┌──────────┐
...         │OK        │
...         │ready     │
...         └──────────┘
...         """,
...         cursor=(1, 5),
...     )
>>> test_inline_status(vt_factory)  # doctest: +HIDE
```

## Which fixture to request

- Request {fixture}`vt_terminal` when a standard `24x80` terminal with an
  attached {class}`~libvt.recorder.FlightRecorder` fits the test.
- Request {fixture}`vt_factory` when the test chooses custom `(rows, cols)`,
  scrollback limits, or terminal profiles.
- Request {fixture}`vt_recorder` when sharing or inspecting the 4 KiB
  `FlightRecorder` directly.
- Request {fixture}`vt_parser` when testing low-level VT500 byte parsing
  without a screen grid.
- Request {fixture}`vt_pty` when spawning an interactive subprocess on a POSIX
  pseudo-terminal (automatically skips on Windows).

## Fixture summary

| Fixture | Scope | Provides |
| --- | --- | --- |
| {fixture}`vt_terminal` | function | `24x80` {class}`~libvt.terminal.Terminal` wired to {fixture}`vt_recorder` |
| {fixture}`vt_factory` | function | {class}`~libvt.pytest_plugin.TerminalFactory` for custom geometry or profiles |
| {fixture}`vt_recorder` | function | 4 KiB {class}`~libvt.recorder.FlightRecorder` ring buffer |
| {fixture}`vt_parser` | function | Streaming {class}`~libvt.parser.Parser` |
| {fixture}`vt_pty` | function | POSIX {class}`~libvt.pytest_plugin.PtyFactory` (`win32` skip) |

## Terminal fixtures

```{eval-rst}
.. py:module:: libvt.pytest_plugin

.. autofixture:: libvt.pytest_plugin.vt_terminal

.. autofixture:: libvt.pytest_plugin.vt_factory

.. autofixture:: libvt.pytest_plugin.vt_recorder
```

## Parser & PTY fixtures

```{eval-rst}
.. autofixture:: libvt.pytest_plugin.vt_parser

.. autofixture:: libvt.pytest_plugin.vt_pty
```

## Factory protocols

```{eval-rst}
.. autoclass:: libvt.pytest_plugin.TerminalFactory
   :members: __call__

.. autoclass:: libvt.pytest_plugin.PtyFactory
   :members: __call__
```
