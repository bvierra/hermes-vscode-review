"""The threads the snapshots are handed to."""

from __future__ import annotations

import threading
import time

import pytest

import background as background_module

WORKER_NAME = "worker-under-test"


def live_workers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == WORKER_NAME]


def test_submitting_from_two_threads_at_once_starts_one_thread(monkeypatch):
    """One thread per session, or a session's jobs could run beside each other.

    Starting the thread used to happen after the lock was released, and a
    thread that has been created but not started is not yet alive, so a
    second caller looking in that window saw no worker and made another one.
    """
    worker = background_module.SessionWorker(name=WORKER_NAME)
    plain_thread = threading.Thread

    class SlowToStart(plain_thread):
        """Hold the window open wide enough to see, instead of racing for it."""

        def start(self) -> None:
            time.sleep(0.2)
            super().start()

    monkeypatch.setattr(background_module.threading, "Thread", SlowToStart)

    racers = [plain_thread(target=worker._ensure_thread, args=("s",)) for _ in range(4)]
    try:
        for racer in racers:
            racer.start()
        for racer in racers:
            racer.join(timeout=10)
        live = live_workers()
        assert len(live) == 1, f"{len(live)} worker threads"
    finally:
        worker.stop()


@pytest.mark.parametrize("attempt", range(5))
def test_a_stalled_session_does_not_hold_up_another(attempt):
    """A slow repository is one session's problem, not the whole process's.

    Two sessions in two repositories share this worker, so a snapshot stuck
    in git for one of them must not stand between the other and the broker.
    """
    worker = background_module.SessionWorker(name=WORKER_NAME)
    release = threading.Event()
    holding = threading.Event()
    ran = threading.Event()

    try:
        worker.submit("session-a", lambda: (holding.set(), release.wait(10.0)))
        assert holding.wait(10.0), "the stalled job never started"

        worker.submit("session-b", ran.set, coalescable=False)

        assert ran.wait(0.5), "a second session waited behind the first one's job"
    finally:
        release.set()
        worker.stop()


def test_a_session_thread_retires_when_idle_and_is_made_again(monkeypatch):
    """A session nobody is working in should not keep a thread for the process's life."""
    monkeypatch.setattr(background_module, "IDLE_EXIT", 0.2)
    worker = background_module.SessionWorker(name=WORKER_NAME)
    first = threading.Event()
    again = threading.Event()

    try:
        worker.submit("s", first.set)
        assert first.wait(10.0), "the first job never ran"

        deadline = time.monotonic() + 5.0
        while live_workers() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not live_workers(), "an idle session kept its thread"

        worker.submit("s", again.set)
        assert again.wait(10.0), "no thread was made for the next job"
    finally:
        worker.stop()


def test_a_job_that_fails_hard_does_not_strand_the_queue_behind_it():
    """A failure past ``Exception`` used to take the session's thread with it.

    Whoever submitted the next job may be blocked on an Event only that job
    can set, so a thread that dies here leaves that caller waiting out its
    whole budget for work that is never going to run.
    """
    worker = background_module.SessionWorker(name=WORKER_NAME)
    gate = threading.Event()
    holding = threading.Event()
    after = threading.Event()

    def dies_hard() -> None:
        holding.set()
        gate.wait(10.0)
        raise KeyboardInterrupt("torn down under the job")

    try:
        worker.submit("s", dies_hard, coalescable=False)
        assert holding.wait(10.0), "the first job never started"
        worker.submit("s", after.set, coalescable=False)

        gate.set()

        assert after.wait(5.0), "the job behind a hard failure never ran"
    finally:
        gate.set()
        worker.stop()


def test_a_review_job_is_never_replaced_by_a_later_turn():
    """Coalescing is for turns; what a tool asked for keeps its place."""
    worker = background_module.SessionWorker(name=WORKER_NAME)
    gate = threading.Event()
    holding = threading.Event()
    ran: list[str] = []

    worker.submit("s", lambda: (holding.set(), gate.wait(10.0)))
    assert holding.wait(10.0), "the first job never started"
    worker.submit("s", lambda: ran.append("turn-one"))
    worker.submit("s", lambda: ran.append("requested"), coalescable=False)
    worker.submit("s", lambda: ran.append("turn-two"))
    worker.submit("s", lambda: ran.append("turn-three"))
    gate.set()

    try:
        assert worker.wait_idle(10.0), "the worker never drained"
        assert ran == ["turn-one", "requested", "turn-three"]
    finally:
        worker.stop()


def test_a_handover_that_raises_leaves_no_job_behind(monkeypatch):
    """A process at its thread ceiling raises; the job must not survive it.

    The caller is told the handover failed and reports that to the model,
    so a job left queued is one a later submission's thread runs anyway -
    the review nobody is waiting for, posted after the call that asked for
    it said it had failed.
    """
    worker = background_module.SessionWorker(name=WORKER_NAME)
    plain_thread = threading.Thread
    at_the_ceiling = {"now": True}
    ran: list[str] = []

    class NoMoreThreads(plain_thread):
        def start(self) -> None:
            if at_the_ceiling["now"]:
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(background_module.threading, "Thread", NoMoreThreads)

    try:
        with pytest.raises(RuntimeError, match="can't start new thread"):
            worker.submit("s", lambda: ran.append("orphan"), coalescable=False)

        assert worker.wait_idle(1.0), "the job nobody took is still queued"

        at_the_ceiling["now"] = False
        assert worker.submit("s", lambda: ran.append("wanted"), coalescable=False)
        assert worker.wait_idle(10.0), "the worker never drained"
        assert ran == ["wanted"], "a later thread ran the job that was refused"
    finally:
        worker.stop()


def test_a_handover_that_raises_keeps_the_job_it_would_have_coalesced():
    """Undoing the failed submission must not take the queue's own work with it."""
    worker = background_module.SessionWorker(name=WORKER_NAME)
    gate = threading.Event()
    holding = threading.Event()
    ran: list[str] = []

    try:
        worker.submit("s", lambda: (holding.set(), gate.wait(10.0)))
        assert holding.wait(10.0), "the first job never started"
        worker.submit("s", lambda: ran.append("waiting"))

        def refuse(session_id: str) -> None:
            raise RuntimeError("can't start new thread")

        worker._ensure_thread = refuse  # type: ignore[method-assign]
        with pytest.raises(RuntimeError):
            worker.submit("s", lambda: ran.append("refused"))
        del worker._ensure_thread

        gate.set()
        assert worker.wait_idle(10.0), "the worker never drained"
        assert ran == ["waiting"], "the queue lost the job it already had"
    finally:
        gate.set()
        worker.stop()
