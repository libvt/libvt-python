"""Isolated POSIX exec trampoline; the inherited slave becomes its control tty."""

from __future__ import annotations

import sys

if sys.platform == "win32":
    msg = "a POSIX terminal is required"
    raise ImportError(msg)

import fcntl
import os
import signal
import sys
import termios


def main() -> None:
    err = int(sys.argv[1])
    try:
        os.set_inheritable(err, False)
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        sigs = {
            signal.SIGHUP,
            signal.SIGCHLD,
            signal.SIGINT,
            signal.SIGQUIT,
            signal.SIGTSTP,
            signal.SIGTTIN,
            signal.SIGTTOU,
            signal.SIGWINCH,
            signal.SIGPIPE,
        }
        for sig in sigs:
            signal.signal(sig, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, sigs)
        os.tcsetpgrp(0, os.getpgrp())
        os.execvpe(sys.argv[2], sys.argv[2:], os.environ)
    except OSError as exc:
        os.write(err, str(exc.errno).encode())
        os._exit(127)


if __name__ == "__main__":
    main()
