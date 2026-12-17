"""Process handling that differs between POSIX and Windows.

Every platform choice the plugin makes goes through ``is_windows()`` and
``is_macos()``, so each branch can be exercised on any machine by patching
those two.

Stdlib only: this runs inside Hermes's own interpreter.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from typing import Any

# Spelled out: ``subprocess`` only defines it on Windows.
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
# SIGKILL does not exist on Windows; the POSIX branch is the only user.
KILL_SIGNAL = getattr(signal, "SIGKILL", 9)


def is_windows() -> bool:
    return os.name == "nt"


def is_macos() -> bool:
    return sys.platform == "darwin"


def own_group_kwargs(*, no_window: bool = False) -> dict[str, Any]:
    """``Popen`` keywords that start the child in a process group of its own.

    POSIX: a new session, so the group id is the child's pid and a Ctrl-C in
    Hermes's terminal does not reach it. Windows has no sessions; a new
    process group keeps the console's Ctrl-C away from it instead.

    ``no_window``: for a console program such as git. When Hermes has no
    console of its own (the desktop app, a background gateway), Windows would
    otherwise open a console window for each such child. Ignored on POSIX.
    """
    if is_windows():
        flags = CREATE_NEW_PROCESS_GROUP
        if no_window:
            flags |= CREATE_NO_WINDOW
        return {"creationflags": flags}
    return {"start_new_session": True}


def kill_group(proc: subprocess.Popen) -> None:
    """Kill a child started with ``own_group_kwargs()`` and, on POSIX, its group.

    On POSIX the whole group goes, so a grandchild (a clean/smudge filter
    such as git-lfs) does not outlive it. Windows has no process-group kill:
    only the child itself is killed there.
    """
    if not is_windows():
        try:
            os.killpg(os.getpgid(proc.pid), KILL_SIGNAL)
            return
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def null_device() -> str:
    """The null device in the form git accepts for a path setting."""
    return "NUL" if is_windows() else "/dev/null"
