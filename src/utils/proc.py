"""Async subprocess helper (no shell, low CPU priority, timeout, and safe process-tree termination)."""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
from pathlib import Path


class CommandError(RuntimeError):
    def __init__(self, args_: list[str], code: int, err: str) -> None:
        super().__init__(f"{Path(args_[0]).name} exited {code}: {err[-500:]}")
        self.code, self.err = code, err


def kill_proc_tree(pid: int | None) -> None:
    """Terminate a process and all its child processes safely (Windows & Linux)."""
    if not pid:
        return
    if os.name != "nt":
        try:
            os.killpg(pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        import psutil

        parent = psutil.Process(pid)
        children = parent.children(recursive=True)
        for child in children:
            try:
                child.kill()
            except psutil.Error:
                pass
        try:
            parent.kill()
        except psutil.Error:
            pass
        psutil.wait_procs(children + [parent], timeout=2)
    except Exception:
        pass


def _nice_child() -> None:
    try:
        os.nice(10)
    except OSError:
        pass


async def run_cmd(
    args: list[str],
    timeout: float = 600,
    cwd: str | Path | None = None,
    ok_codes: tuple[int, ...] = (0,),
    low_priority: bool = True,
) -> tuple[int, str, str]:
    """Run an external CLI asynchronously at below-normal OS priority so local desktop/polling stay responsive."""
    from core.config import settings
    from utils.queue_manager import PreviewModeIdle

    if getattr(settings, "ui_preview_mode", False):
        raise PreviewModeIdle("ui_preview_mode_active")
    extra: dict = {}
    if os.name == "nt":
        if low_priority:
            extra["creationflags"] = getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
    else:
        extra["start_new_session"] = True
        if low_priority:
            extra["preexec_fn"] = _nice_child
    proc = await asyncio.create_subprocess_exec(
        *map(str, args),
        cwd=str(cwd) if cwd else None,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **extra,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        await asyncio.to_thread(kill_proc_tree, proc.pid)
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(asyncio.shield(proc.communicate()), timeout=5)
        except (asyncio.TimeoutError, OSError, asyncio.CancelledError):
            pass
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise CommandError(args, -1, "timeout")
    o, e = out.decode(errors="replace"), err.decode(errors="replace")
    if proc.returncode not in ok_codes:
        raise CommandError(args, proc.returncode or -1, e or o)
    return proc.returncode or 0, o, e
