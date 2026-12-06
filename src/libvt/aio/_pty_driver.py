"""OS-specific non-blocking PTY master I/O drivers for :mod:`libvt.aio`."""

from __future__ import annotations

import dataclasses
import os
import sys

from ._core import _PEER_EOF_ERRNOS


@dataclasses.dataclass(frozen=True, slots=True)
class _PosixPtyDriver:
    """Bounded per-turn read and write pacing tuned to a host PTY discipline."""

    name: str
    write_chunk_bytes: int
    read_chunk_bytes: int
    read_turn_budget: int
    drain_readable_before_write: bool = True

    def read_nonblocking(
        self,
        fd: int,
        *,
        max_bytes: int | None = None,
    ) -> tuple[bytes, bool, OSError | None]:
        """Drain non-blocking PTY master output up to ``read_turn_budget``.

        Returns ``(data, hit_eof, read_error)``. Looping until ``BlockingIOError``
        or *max_bytes* avoids leaving bytes stranded when a kernel (such as
        Darwin/XNU) caps each individual master ``read()`` at 1 KiB.
        """
        budget = self.read_turn_budget if max_bytes is None else max_bytes
        if budget <= 0:
            return (b"", False, None)
        chunks: list[bytes] = []
        total = 0
        hit_eof = False
        read_error: OSError | None = None
        while total < budget:
            step = min(self.read_chunk_bytes, budget - total)
            try:
                chunk = os.read(fd, step)
            except (BlockingIOError, InterruptedError):
                break
            except OSError as exc:
                if exc.errno in _PEER_EOF_ERRNOS:
                    hit_eof = True
                else:
                    read_error = exc
                break
            if not chunk:
                hit_eof = True
                break
            chunks.append(chunk)
            total += len(chunk)
        if not chunks:
            return (b"", hit_eof, read_error)
        data = chunks[0] if len(chunks) == 1 else b"".join(chunks)
        return (data, hit_eof, read_error)

    def write_nonblocking(
        self,
        fd: int,
        data: memoryview,
        *,
        max_bytes: int | None = None,
    ) -> tuple[int, int]:
        """Attempt one paced non-blocking write and return ``(written, attempted)``."""
        limit = self.write_chunk_bytes if max_bytes is None else max_bytes
        attempted = min(len(data), limit)
        if attempted <= 0:
            return (0, 0)
        with data[:attempted] as chunk:
            written = os.write(fd, chunk)
        return (written, attempted)


_LINUX_PTY_DRIVER = _PosixPtyDriver(
    name="linux",
    write_chunk_bytes=4_096,
    read_chunk_bytes=16_384,
    read_turn_budget=65_536,
    drain_readable_before_write=True,
)

# Darwin/XNU caps master read() at ~1 KiB per syscall and enforces a ~1 KiB
# TTYHOG output high-water mark before ttyecho() drops echoes.
_DARWIN_PTY_DRIVER = _PosixPtyDriver(
    name="darwin",
    write_chunk_bytes=512,
    read_chunk_bytes=4_096,
    read_turn_budget=65_536,
    drain_readable_before_write=True,
)

_POSIX_PTY_DRIVER = _PosixPtyDriver(
    name="posix",
    write_chunk_bytes=1_024,
    read_chunk_bytes=8_192,
    read_turn_budget=65_536,
    drain_readable_before_write=True,
)


def _pty_driver_for_platform(platform: str | None = None) -> _PosixPtyDriver:
    """Select the host-appropriate POSIX PTY master I/O driver."""
    target = sys.platform if platform is None else platform
    if target.startswith("linux"):
        return _LINUX_PTY_DRIVER
    if target == "darwin":
        return _DARWIN_PTY_DRIVER
    return _POSIX_PTY_DRIVER
