"""Launch a private tmux server and read a real child acknowledgment."""

from __future__ import annotations

import asyncio
import os
import shlex
import subprocess
import sys
import tempfile
import typing as t
from pathlib import Path

from libvt.contrib import tmux

if t.TYPE_CHECKING:
    from libvt.frame import Frame


async def read_version(socket: Path) -> str:
    """Attach to the private socket for one query, then detach."""
    async with tmux.connect(socket=socket) as client:
        return client.version


async def list_panes(client: tmux.ControlClient) -> tuple[str, ...]:
    """Discover pane IDs from the addressed window."""
    layout = await client.execute(tmux.list_window("@0"))
    return tuple(pane_id for pane_id, _ in layout.panes)


async def watch_ready(client: tmux.ControlClient, pane: str) -> tmux.PaneObserver:
    """Register the pane watcher before sending any input."""
    observed = await client.watch_pane(pane)
    await observed.wait_for("READY", timeout=15)
    return observed


async def send_name(client: tmux.ControlClient, pane: str) -> None:
    """Send one line to a specific pane through its scoped input handle."""
    async with client.control_pane(pane) as target:
        await target.send_line("Ada")


async def read_window(client: tmux.ControlClient) -> tmux.WindowCapture:
    """Capture the layout and each pane from the same native server."""
    layout = await client.execute(tmux.list_window("@0"))
    return await client.execute(
        tmux.capture_window(layout, tmux_version=client.version)
    )


async def receipt(socket: Path) -> tuple[str, str, bool]:
    """Collect the addressed acknowledgment and the composed window."""
    async with tmux.connect(socket=socket) as client:
        (pane,) = await list_panes(client)
        observed = await watch_ready(client, pane)
        await send_name(client, pane)
        frame: Frame = await observed.wait_for("Saved Ada", timeout=15)
        window = await read_window(client)
        line = next(row.text for row in frame if "Saved Ada" in row.text)
        return pane, line, bool(window.frame.find("Saved Ada"))


def main() -> None:
    """Start a temporary tmux instance and clean it up after both clients detach."""
    guest = "print('READY',flush=True); print('Saved '+input(),flush=True); input()"
    with tempfile.TemporaryDirectory() as directory:
        socket = Path(directory) / "tmux.sock"
        command = ["tmux", "-f", os.devnull, "-S", str(socket)]
        subprocess.run(
            [
                *command,
                "new-session",
                "-d",
                "-s",
                "demo",
                shlex.join([sys.executable, "-c", guest]),
            ],
            check=True,
        )
        try:
            version = asyncio.run(read_version(socket))
            pane, line, in_window = asyncio.run(receipt(socket))
            sys.stdout.write(
                f"tmux {version}\n{pane} {line}\nVisible in window {in_window}\n"
            )
        finally:
            subprocess.run([*command, "kill-server"], check=False)


if __name__ == "__main__":
    main()
