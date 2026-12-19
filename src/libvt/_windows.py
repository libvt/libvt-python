"""ConPTY creation, channel ownership and natural versus initiated shutdown."""

from __future__ import annotations

import contextlib
import ctypes as ct
import ctypes.wintypes as win
import errno
import msvcrt
import os
import subprocess
import sys
import threading
import time
import typing as t

from .backends import ConPty
from .errors import ClosedSession
from .frame import CellPixels, Size

if sys.platform != "win32":
    msg = "ConPTY requires Windows"
    raise ImportError(msg)


class Coord(ct.Structure):
    _fields_ = [("X", ct.c_short), ("Y", ct.c_short)]


class Startup(ct.Structure):
    _fields_ = [
        ("cb", win.DWORD),
        ("reserved", win.LPWSTR),
        ("desktop", win.LPWSTR),
        ("title", win.LPWSTR),
        ("x", win.DWORD),
        ("y", win.DWORD),
        ("width", win.DWORD),
        ("height", win.DWORD),
        ("cols", win.DWORD),
        ("rows", win.DWORD),
        ("fill", win.DWORD),
        ("flags", win.DWORD),
        ("show", win.WORD),
        ("reserved_len", win.WORD),
        ("reserved_bytes", ct.c_void_p),
        ("stdin", win.HANDLE),
        ("stdout", win.HANDLE),
        ("stderr", win.HANDLE),
    ]


class Extended(ct.Structure):
    _fields_ = [("startup", Startup), ("attributes", ct.c_void_p)]


class ProcessInfo(ct.Structure):
    _fields_ = [
        ("process", win.HANDLE),
        ("thread", win.HANDLE),
        ("pid", win.DWORD),
        ("tid", win.DWORD),
    ]


class Functions:
    def __init__(self) -> None:
        self.dll = ct.WinDLL("kernel32", use_last_error=True)
        h = win.HANDLE
        p = ct.c_void_p
        d = win.DWORD
        s = ct.c_size_t
        b = win.BOOL
        self.create = self.bind(
            "CreatePseudoConsole", ct.c_long, [Coord, h, h, d, ct.POINTER(h)]
        )
        self.size = self.bind("ResizePseudoConsole", ct.c_long, [h, Coord])
        self.close = self.bind("ClosePseudoConsole", None, [h])
        self.release = (
            self.bind("ReleasePseudoConsole", ct.c_long, [h])
            if hasattr(self.dll, "ReleasePseudoConsole")
            else None
        )
        self.init = self.bind(
            "InitializeProcThreadAttributeList", b, [p, d, d, ct.POINTER(s)]
        )
        self.update = self.bind("UpdateProcThreadAttribute", b, [p, d, s, p, s, p, p])
        self.delete = self.bind("DeleteProcThreadAttributeList", None, [p])
        self.launch = self.bind(
            "CreateProcessW",
            b,
            [
                win.LPCWSTR,
                win.LPWSTR,
                p,
                p,
                b,
                d,
                p,
                win.LPCWSTR,
                ct.POINTER(Extended),
                ct.POINTER(ProcessInfo),
            ],
        )
        self.close_handle = self.bind("CloseHandle", b, [h])
        self.wait = self.bind("WaitForSingleObject", d, [h, d])
        self.status = self.bind("GetExitCodeProcess", b, [h, ct.POINTER(d)])
        self.stop = self.bind("TerminateProcess", b, [h, win.UINT])
        self.peek = self.bind("PeekNamedPipe", b, [h, p, d, p, ct.POINTER(d), p])

    # ctypes resolves these function pointer signatures from the Windows DLL at runtime.
    def bind(self, name: str, result: type | None, args: list[type]) -> t.Any:
        f = getattr(self.dll, name)
        f.restype = result
        f.argtypes = args
        return f


def _bool(result: int) -> None:
    if not result:
        raise ct.WinError(ct.get_last_error())


def _hr(result: int) -> None:
    if result < 0:
        hr = result & 0xFFFFFFFF
        code = hr & 0xFFFF if (hr >> 16) == 0x8007 else ct.c_int32(result).value
        raise ct.WinError(code)


def _coord(size: Size) -> Coord:
    if max(size) > 32767:
        msg = "ConPTY geometry exceeds native range"
        raise ValueError(msg)
    return Coord(size.cols, size.rows)


class Channel:
    api: Functions
    pid: int

    def __init__(
        self,
        args: list[str],
        size: Size,
        request: ConPty,
        cwd: str | os.PathLike[str] | None,
        env: dict[str, str],
    ) -> None:
        coord = _coord(size)
        self.api = Functions()
        self._lock = threading.Lock()
        self._status: int | None = None
        self.console = win.HANDLE()
        self.process = win.HANDLE()
        self.read_fd = -1
        self.write_fd = -1
        with contextlib.ExitStack() as resources, contextlib.ExitStack() as temporary:
            read_in, self.write_fd = os.pipe()
            temporary.callback(os.close, read_in)
            resources.callback(os.close, self.write_fd)
            self.read_fd, write_out = os.pipe()
            temporary.callback(os.close, write_out)
            resources.callback(os.close, self.read_fd)
            _hr(
                self.api.create(
                    coord,
                    msvcrt.get_osfhandle(read_in),
                    msvcrt.get_osfhandle(write_out),
                    0,
                    ct.byref(self.console),
                )
            )
            resources.callback(self.end_console)
            length = ct.c_size_t()
            self.api.init(None, 1, 0, ct.byref(length))
            attrs = ct.create_string_buffer(length.value)
            _bool(self.api.init(attrs, 1, 0, ct.byref(length)))
            temporary.callback(self.api.delete, attrs)
            _bool(
                self.api.update(
                    attrs,
                    0,
                    0x00020016,
                    self.console,
                    ct.sizeof(win.HANDLE),
                    None,
                    None,
                )
            )
            startup = Extended()
            startup.startup.cb = ct.sizeof(Extended)
            # Zero standard handles let ConPTY initialize them even when the
            # launching process has redirected its own standard streams.
            startup.startup.flags = 0x100
            startup.attributes = ct.cast(attrs, ct.c_void_p).value
            info = ProcessInfo()
            command = ct.create_unicode_buffer(subprocess.list2cmdline(args))
            environment = ct.create_unicode_buffer(
                "\0".join(
                    f"{k}={v}"
                    for k, v in sorted(env.items(), key=lambda x: x[0].upper())
                )
                + "\0\0"
            )
            _bool(
                self.api.launch(
                    None,
                    command,
                    None,
                    None,
                    False,
                    0x80000 | 0x400,
                    environment,
                    os.fspath(cwd) if cwd else None,
                    ct.byref(startup),
                    ct.byref(info),
                )
            )
            self.pid = info.pid
            self.process = info.process
            temporary.callback(self.api.close_handle, info.thread)
            resources.callback(self.api.close_handle, self.process)
            if request.eof == "natural":
                assert self.api.release
                _hr(self.api.release(self.console))
            resources.pop_all()

    def read(self, timeout: float | None = None) -> bytes | None:
        try:
            if timeout is not None:
                available = win.DWORD()
                _bool(
                    self.api.peek(
                        msvcrt.get_osfhandle(self.read_fd),
                        None,
                        0,
                        None,
                        ct.byref(available),
                        None,
                    )
                )
                if not available.value:
                    time.sleep(min(0.01, timeout))
                    return None
            return os.read(self.read_fd, 65536)
        except OSError as exc:
            if exc.errno == errno.EPIPE or getattr(exc, "winerror", 0) in (109, 232):
                return b""
            raise

    def write(self, data: memoryview) -> int:
        return os.write(self.write_fd, data[:65536])

    def resize(self, size: Size, _cell_pixels: CellPixels | None, /) -> None:
        coord = _coord(size)
        with self._lock:
            if not self.console:
                msg = "terminal session closed"
                raise ClosedSession(msg)
            result = self.api.size(self.console, coord)
        if result < 0:
            hr = result & 0xFFFFFFFF
            if hr in (0x80070006, 0x8007006D, 0x800700E8, 0x80004003):
                msg = "terminal session closed"
                raise ClosedSession(msg)
            _hr(result)

    def wait(self) -> int:
        with self._lock:
            if self._status is not None:
                return self._status
            handle = self.process
        if not handle:
            msg = "Windows process handle closed"
            raise ChildProcessError(msg)
        if self.api.wait(handle, 0xFFFFFFFF) != 0:
            raise ct.WinError(ct.get_last_error())
        with self._lock:
            if self._status is not None:
                return self._status
            process = self.process
            if not process:
                msg = "Windows process handle closed"
                raise ChildProcessError(msg)
            result = win.DWORD()
            _bool(self.api.status(process, ct.byref(result)))
            self._status = result.value
            self.process = win.HANDLE()
            _bool(self.api.close_handle(process))
            return result.value

    def terminate(self) -> None:
        with self._lock:
            if (
                self._status is not None
                or not self.process
                or self.api.stop(self.process, 1)
            ):
                return
            error = ct.get_last_error()
            # TerminateProcess denies a second termination of a signaled process.
            if error == 5 and self.api.wait(self.process, 0) == 0:
                return
            raise ct.WinError(error)

    def kill(self) -> None:
        self.terminate()

    def end_console(self) -> None:
        with self._lock:
            console = self.console
            self.console = win.HANDLE()
        if console:
            self.api.close(console)

    def close_stream(self) -> None:
        self.end_console()
        with self._lock:
            read_fd, write_fd = self.read_fd, self.write_fd
            self.read_fd = self.write_fd = -1
        if read_fd != -1:
            os.close(read_fd)
        if write_fd != -1:
            os.close(write_fd)

    def close(self) -> None:
        self.close_stream()
        with self._lock:
            process = self.process
            self.process = win.HANDLE()
        if process:
            self.api.close_handle(process)
