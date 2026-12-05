"""Attach a Win32 console client and adapt its pseudoconsole pipes to libvt."""

from __future__ import annotations

import asyncio
import collections.abc
import contextlib
import ctypes as c
import ctypes.wintypes as w
import subprocess
import sys
import threading
import time

from libvt.aio import AsyncTerminalStream
from libvt.aio._pty import _make_pty_terminal
from libvt.config import DEFAULT_POLICY, DEFAULT_PROFILE, Limits

from .subprocess import VT, _Attachment

if sys.platform == "win32":

    class Coord(c.Structure):
        _fields_ = [("X", w.SHORT), ("Y", w.SHORT)]

    class StartupInfo(c.Structure):
        _fields_ = [
            ("cb", w.DWORD),
            ("lpReserved", w.LPWSTR),
            ("lpDesktop", w.LPWSTR),
            ("lpTitle", w.LPWSTR),
            ("dwX", w.DWORD),
            ("dwY", w.DWORD),
            ("dwXSize", w.DWORD),
            ("dwYSize", w.DWORD),
            ("dwXCountChars", w.DWORD),
            ("dwYCountChars", w.DWORD),
            ("dwFillAttribute", w.DWORD),
            ("dwFlags", w.DWORD),
            ("wShowWindow", w.WORD),
            ("cbReserved2", w.WORD),
            ("lpReserved2", c.c_void_p),
            ("hStdInput", w.HANDLE),
            ("hStdOutput", w.HANDLE),
            ("hStdError", w.HANDLE),
        ]

    class StartupInfoEx(c.Structure):
        _fields_ = [("StartupInfo", StartupInfo), ("lpAttributeList", c.c_void_p)]

    class ProcessInfo(c.Structure):
        _fields_ = [
            ("hProcess", w.HANDLE),
            ("hThread", w.HANDLE),
            ("pid", w.DWORD),
            ("tid", w.DWORD),
        ]

    class _Kernel:
        def __init__(self) -> None:
            self.error = c.WinError
            self.last_error = c.get_last_error
            kernel = c.WinDLL("kernel32", use_last_error=True)

            try:
                self.release_console = kernel["ReleasePseudoConsole"]
            except AttributeError as exc:
                msg = "ConPTY EOF requires ReleasePseudoConsole (Windows build 26100)"
                raise NotImplementedError(msg) from exc
            self.release_console.restype = w.LONG
            self.release_console.argtypes = (w.HANDLE,)

            self.create_console = kernel["CreatePseudoConsole"]
            self.create_console.restype = w.LONG
            self.create_console.argtypes = (
                Coord,
                w.HANDLE,
                w.HANDLE,
                w.DWORD,
                c.POINTER(w.HANDLE),
            )

            self.resize_console = kernel["ResizePseudoConsole"]
            self.resize_console.restype = w.LONG
            self.resize_console.argtypes = (w.HANDLE, Coord)

            self.close_console = kernel["ClosePseudoConsole"]
            self.close_console.restype = None
            self.close_console.argtypes = (w.HANDLE,)

            self.init_attrs = kernel["InitializeProcThreadAttributeList"]
            self.init_attrs.restype = w.BOOL
            self.init_attrs.argtypes = (
                c.c_void_p,
                w.DWORD,
                w.DWORD,
                c.POINTER(c.c_size_t),
            )

            self.update_attr = kernel["UpdateProcThreadAttribute"]
            self.update_attr.restype = w.BOOL
            self.update_attr.argtypes = (
                c.c_void_p,
                w.DWORD,
                c.c_size_t,
                c.c_void_p,
                c.c_size_t,
                c.c_void_p,
                c.c_void_p,
            )

            self.delete_attrs = kernel["DeleteProcThreadAttributeList"]
            self.delete_attrs.restype = None
            self.delete_attrs.argtypes = (c.c_void_p,)

            self.create_process = kernel["CreateProcessW"]
            self.create_process.restype = w.BOOL
            self.create_process.argtypes = (
                w.LPCWSTR,
                w.LPWSTR,
                c.c_void_p,
                c.c_void_p,
                w.BOOL,
                w.DWORD,
                c.c_void_p,
                w.LPCWSTR,
                c.POINTER(StartupInfoEx),
                c.POINTER(ProcessInfo),
            )

            self.wait_handle = kernel["WaitForSingleObject"]
            self.wait_handle.restype = w.DWORD
            self.wait_handle.argtypes = (w.HANDLE, w.DWORD)

            self.get_exit = kernel["GetExitCodeProcess"]
            self.get_exit.restype = w.BOOL
            self.get_exit.argtypes = (w.HANDLE, c.POINTER(w.DWORD))

            self.terminate = kernel["TerminateProcess"]
            self.terminate.restype = w.BOOL
            self.terminate.argtypes = (w.HANDLE, w.UINT)

            self.close_handle = kernel["CloseHandle"]
            self.close_handle.restype = w.BOOL
            self.close_handle.argtypes = (w.HANDLE,)

        def check(self, value: int) -> None:
            if not value:
                raise self.error(self.last_error())

    def hr_ok(value: int, name: str) -> None:
        if value < 0:
            msg = f"{name} failed with HRESULT 0x{value & 0xFFFFFFFF:08x}"
            raise OSError(msg)

    def attach(
        api: _Kernel,
        console: w.HANDLE,
        args: tuple[str, ...],
        cwd: str | None,
        env: dict[str, str] | None,
    ) -> ProcessInfo:
        size = c.c_size_t()
        if api.init_attrs(None, 1, 0, c.byref(size)) or api.last_error() != 122:
            msg = "could not size the Win32 startup attributes"
            raise RuntimeError(msg)
        storage = c.create_string_buffer(size.value)
        api.check(api.init_attrs(storage, 1, 0, c.byref(size)))
        try:
            # PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE points directly at the HPCON.
            api.check(
                api.update_attr(
                    storage, 0, 0x00020016, console, c.sizeof(w.HANDLE), None, None
                )
            )
            startup = StartupInfoEx()
            startup.StartupInfo.cb = c.sizeof(startup)
            # Null standard handles here let the new console supply all three even
            # when the controller's own standard streams have been redirected.
            startup.StartupInfo.dwFlags = 0x100  # STARTF_USESTDHANDLES
            startup.lpAttributeList = c.addressof(storage)
            environment = None
            flags = 0x00080000  # EXTENDED_STARTUPINFO_PRESENT
            if env is not None:
                flags |= 0x400  # CREATE_UNICODE_ENVIRONMENT
                pairs = sorted(env.items(), key=lambda pair: pair[0].upper())
                environment = c.create_unicode_buffer(
                    "\0".join(f"{k}={v}" for k, v in pairs) + "\0"
                )
            info = ProcessInfo()
            command = c.create_unicode_buffer(subprocess.list2cmdline(args))
            api.check(
                api.create_process(
                    None,
                    command,
                    None,
                    None,
                    False,
                    flags,
                    environment,
                    cwd,
                    c.byref(startup),
                    c.byref(info),
                )
            )
            return info
        finally:
            api.delete_attrs(storage)

    def _run_in_daemon_thread[T](
        loop: asyncio.AbstractEventLoop,
        fn: collections.abc.Callable[[], T],
        *,
        name: str,
    ) -> asyncio.Future[T]:
        future: asyncio.Future[T] = loop.create_future()

        def _set_result(value: T) -> None:
            if not future.done():
                future.set_result(value)

        def _set_exception(exc: BaseException) -> None:
            if not future.done():
                future.set_exception(exc)

        def _worker() -> None:
            try:
                value = fn()
            except BaseException as exc:  # noqa: BLE001 - relay worker exception
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(_set_exception, exc)
            else:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(_set_result, value)

        threading.Thread(target=_worker, name=name, daemon=True).start()
        return future

    class WinChild:
        def __init__(self, api: _Kernel, info: ProcessInfo) -> None:
            self._api = api
            self.pid = info.pid
            self._handle = info.hProcess
            self._termination_requested = False
            try:
                self._api.check(self._api.close_handle(info.hThread))
                self._exit = _run_in_daemon_thread(
                    asyncio.get_running_loop(),
                    self._wait_handle,
                    name="libvt-conpty-wait",
                )
            except BaseException:
                self._api.close_handle(self._handle)
                raise

        def _wait_handle(self) -> int:
            if self._api.wait_handle(self._handle, 0xFFFFFFFF) != 0:
                raise self._api.error(self._api.last_error())
            status = w.DWORD()
            self._api.check(self._api.get_exit(self._handle, c.byref(status)))
            return status.value

        @property
        def returncode(self) -> int | None:
            return self._exit.result() if self._exit.done() else None

        async def wait(self) -> int:
            return await asyncio.shield(self._exit)

        def kill(self) -> None:
            if (
                self._termination_requested
                or self._api.wait_handle(self._handle, 0) == 0
            ):
                return
            if self._api.terminate(self._handle, 1):
                # TerminateProcess returns before the handle necessarily signals.
                self._termination_requested = True
            else:
                error = self._api.last_error()
                if self._api.wait_handle(self._handle, 0) != 0:
                    raise self._api.error(error)

        async def close(self) -> None:
            try:
                self.kill()
            finally:
                try:
                    await self.wait()
                finally:
                    if self._exit.done():
                        self._api.check(self._api.close_handle(self._handle))

    @contextlib.asynccontextmanager
    async def open_conpty(
        args: tuple[str, ...], options: VT, cwd: str | None, env: dict[str, str] | None
    ) -> collections.abc.AsyncGenerator[_Attachment]:
        import asyncio.windows_utils as winpipes

        api = _Kernel()

        def pipe(
            stack: contextlib.AsyncExitStack, *, input_pipe: bool
        ) -> tuple[winpipes.PipeHandle, winpipes.PipeHandle]:
            # The two ConPTY ends use synchronous I/O. The host's overlapped ends
            # let the Proactor drain output even while an input write is stalled.
            read, write = winpipes.pipe(
                duplex=input_pipe, overlapped=(not input_pipe, input_pipe)
            )
            return (
                stack.enter_context(winpipes.PipeHandle(read)),
                stack.enter_context(winpipes.PipeHandle(write)),
            )

        loop = asyncio.get_running_loop()
        async with contextlib.AsyncExitStack() as stack:
            con_in, host_out = pipe(stack, input_pipe=True)
            host_in, con_out = pipe(stack, input_pipe=False)
            reader = asyncio.StreamReader()
            read_transport, _ = await loop.connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(reader), host_in
            )
            stack.callback(read_transport.close)
            write_protocol = asyncio.StreamReaderProtocol(asyncio.StreamReader())
            write_transport, _ = await loop.connect_write_pipe(
                lambda: write_protocol, host_out
            )
            stack.callback(write_transport.close)
            writer = asyncio.StreamWriter(write_transport, write_protocol, None, loop)
            term = _make_pty_terminal(
                rows=options.rows,
                cols=options.cols,
                scrollback=options.scrollback,
                profile=DEFAULT_PROFILE,
                policy=DEFAULT_POLICY,
                limits=Limits(max_recorder_bytes=options.raw_limit),
            )
            stream = AsyncTerminalStream(reader, writer, terminal=term)
            pump = stream.start()
            stack.push_async_callback(stream.aclose)

            console = w.HANDLE()
            hr_ok(
                api.create_console(
                    Coord(options.cols, options.rows),
                    con_in.fileno(),
                    con_out.fileno(),
                    0,
                    c.byref(console),
                ),
                "CreatePseudoConsole",
            )

            async def finish_output() -> None:
                await _run_in_daemon_thread(
                    loop,
                    lambda: api.close_console(console),
                    name="libvt-conpty-close",
                )
                await asyncio.wait_for(asyncio.shield(pump), timeout=8)
                term.notify_process_exit()

            stack.push_async_callback(finish_output)
            try:
                process = WinChild(api, attach(api, console, args, cwd, env))
                stack.push_async_callback(process.close)
                hr_ok(api.release_console(console), "ReleasePseudoConsole")
            finally:
                con_in.close()
                con_out.close()

            def resize(*, rows: int, cols: int) -> None:
                hr_ok(
                    api.resize_console(console, Coord(cols, rows)),
                    "ResizePseudoConsole",
                )
                term.resize(rows=rows, cols=cols)
                stream._flush_terminal_replies()
                stream._update_sync_timer(time.monotonic())

            yield _Attachment(stream, process, resize)
