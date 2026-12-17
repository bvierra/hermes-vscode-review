"""Work a hook must not be made to wait for.

Hermes gives an output hook a bounded slice of the turn, and a callback that
overruns it is suppressed for the whole process rather than for the session
that caused it. The end-of-turn snapshot is git followed by an HTTP post, and
this process controls the speed of neither, so it runs here while the hook
returns.

Each session gets its own daemon thread, made the first time that session
has work and retired once it has been idle for a minute, so a snapshot stuck
in git for one repository never stands between another session and the
broker. Within a session the jobs run one at a time, in the order they were
submitted. A job that may be coalesced replaces the coalescable job waiting
at the back of its session's queue, so a repository slower than the turns
drops the trees nobody will miss and keeps the newest. A job submitted with
``coalescable=False`` is never replaced and never overtaken: it is the
caller that has something to say about this exact moment, and the order the
broker sees has to be the order they happened in.

Stdlib only.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

log = logging.getLogger(__name__)

Job = Callable[[], None]

#: How long an idle thread sleeps before looking again. It is woken on every
#: submission, so this is only a backstop.
IDLE_TICK = 1.0
#: How long a session's thread waits for more work before retiring. A session
#: that comes back simply gets another one.
IDLE_EXIT = 60.0


class SessionWorker:
    """One background thread per session, running its jobs one at a time."""

    def __init__(self, name: str = "vscode-review-background") -> None:
        self._name = name
        self._cond = threading.Condition()
        self._pending: dict[str, list[tuple[bool, Job]]] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._busy = 0
        self._stopping = False

    def submit(self, session_id: str, job: Job, coalescable: bool = True) -> bool:
        """Queue ``job`` behind whatever this session already has waiting.

        A coalescable job replaces the coalescable job at the back of the
        queue, if there is one, rather than lengthening it. Returns False
        when the job was dropped because the worker is stopping, so a caller
        waiting for it can say so instead of waiting for nothing.
        """
        with self._cond:
            if self._stopping:
                log.debug("a background review job was dropped: the worker is stopping")
                return False
            session = str(session_id)
            queue = self._pending.setdefault(session, [])
            before = list(queue)
            if coalescable and queue and queue[-1][0]:
                queue[-1] = (True, job)
            else:
                queue.append((coalescable, job))
            self._cond.notify_all()
            try:
                # Reentrant: the condition's lock is an RLock, and holding it
                # across this closes the window where a retiring thread and a
                # new submission could both decide the other was handling it.
                self._ensure_thread(session)
            except BaseException:
                # A process at its thread ceiling raises rather than refusing
                # politely, and the caller is about to be told its job was
                # not taken. Leaving it queued would have a later
                # submission's thread run it anyway, long after the call
                # that asked for it reported that it had failed.
                queue[:] = before
                if not queue:
                    self._pending.pop(session, None)
                raise
        return True

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Block until nothing is queued or running. False if it timed out."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._pending or self._busy:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cond.wait(left)
            return True

    def stop(self, timeout: float = 2.0) -> None:
        """Drop what is queued and let the threads finish. Never raises."""
        with self._cond:
            self._stopping = True
            self._pending.clear()
            self._cond.notify_all()
            threads = list(self._threads.values())
            self._threads.clear()
        here = threading.current_thread()
        for thread in threads:
            if thread is not here:
                thread.join(timeout=timeout)

    # -- the threads -------------------------------------------------------

    def _ensure_thread(self, session_id: str) -> None:
        with self._cond:
            if self._stopping:
                return
            thread = self._threads.get(session_id)
            if thread is not None and thread.is_alive():
                return
            # A daemon thread: a snapshot in flight must never hold up a
            # Hermes process that is shutting down.
            thread = threading.Thread(
                target=self._run, args=(session_id,), name=self._name, daemon=True
            )
            # Started while the lock is held: a thread that has been created
            # but not started is not alive yet, so a second caller looking in
            # between would see no worker and make another one. The new thread
            # simply waits for the lock it is about to need anyway.
            thread.start()
            self._threads[session_id] = thread

    def _retire(self, session_id: str) -> None:
        """Stop being this session's thread. Called with the lock held."""
        if self._threads.get(session_id) is threading.current_thread():
            del self._threads[session_id]

    def _run(self, session_id: str) -> None:
        idle_until = time.monotonic() + IDLE_EXIT
        while True:
            with self._cond:
                while True:
                    if self._stopping:
                        self._retire(session_id)
                        return
                    queue = self._pending.get(session_id)
                    if queue:
                        break
                    left = idle_until - time.monotonic()
                    if left <= 0:
                        # Nothing for a while. Going now and coming back when
                        # there is work costs less than a thread per session
                        # for the life of the process.
                        self._retire(session_id)
                        return
                    self._cond.wait(min(IDLE_TICK, left))
                _, job = queue.pop(0)
                if not queue:
                    del self._pending[session_id]
                self._busy += 1
            try:
                job()
            except BaseException:
                # Not just Exception: a job that fails harder than that would
                # otherwise take this thread with it, and whatever is queued
                # behind it has a caller waiting for an answer only the job
                # can give.
                log.exception("a background review job for %s failed", session_id)
            finally:
                with self._cond:
                    self._busy -= 1
                    self._cond.notify_all()
            idle_until = time.monotonic() + IDLE_EXIT
