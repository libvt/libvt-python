# `libvt.aio` — Session Core

Shared session protocol, reply writer protocol, and PTY line discipline type
exported from {mod}`libvt.aio`.

```{eval-rst}
.. py:currentmodule:: libvt.aio

.. autoclass:: AsyncSession
   :members:
   :no-show-inheritance:

.. autoclass:: ReplyWriter
   :members:
   :no-show-inheritance:

.. py:type:: TtyMode
   :canonical: typing.Literal["cooked", "cbreak", "raw"]

   Slave pseudo-terminal line discipline mode passed to :func:`open_pty`.
```
