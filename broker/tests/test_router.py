"""Routing of a delivery to a live process or to the kanban CLI (§7.3)."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from typing import Any

import pytest
from conftest import make_session, make_snapshot

from hermes_review_broker.kanban import SubprocessKanbanRunner
from hermes_review_broker.router import KanbanError, RouteResult, Router

PROCESS = "4242-abcdef01"
MESSAGE = "[VS Code review · session sess-a · snapshot #1 · verdict: changes requested]"


class FakeKanban:
    """A kanban runner that records calls instead of shelling out."""

    def __init__(self, task: dict[str, Any] | None = None) -> None:
        self.task = task or {
            "id": "t_1",
            "title": "Do the thing",
            "status": "running",
            "assignee": "default",
            "workspace_kind": "dir",
            "workspace_path": "/home/b/repo",
        }
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.raises: BaseException | None = None
        self.new_id = "t_99999999"
        #: Seconds ``show`` spends before answering. The real CLI takes a
        #: process launch, which is the window a second caller slips through.
        self.show_delay = 0.0

    def _record(self, name: str, *args: Any) -> None:
        self.calls.append((name, args))
        if self.raises is not None:
            raise self.raises

    def show(self, task_id: str) -> dict[str, Any]:
        self.calls.append(("show", (task_id,)))
        if self.show_delay:
            time.sleep(self.show_delay)
        return dict(self.task, id=task_id)

    def send_back(self, task_id: str, reason: str) -> None:
        self._record("send_back", task_id, reason)

    def complete(self, task_id: str, summary: str) -> None:
        self._record("complete", task_id, summary)

    def create_followup(self, parent: dict[str, Any], body: str) -> str:
        self._record("create_followup", parent, body)
        return self.new_id

    def comment(self, task_id: str, text: str) -> None:
        self._record("comment", task_id, text)

    def named(self, name: str) -> list[tuple[Any, ...]]:
        return [args for called, args in self.calls if called == name]


def a_delivery(
    store,
    *,
    kind: str = "desktop",
    verdict: str = "changes_requested",
    with_thread: bool = True,
    session_id: str = "sess-a",
    **session_overrides,
):
    """Register a session, optionally open a thread on it, and queue a review."""
    store.upsert_session(
        make_session(session_id, kind=kind, process_id=PROCESS, **session_overrides)
    )
    comment_ids: list[str] = []
    if with_thread:
        snap = store.add_snapshot(session_id, make_snapshot(created_at=1_000_000.0))
        thread = store.create_thread(
            snap.id, "src/foo.py", "snapshot", 40, 44, "code", "", "", "rename this"
        )
        comment_ids = [c.id for c in store.comments_for_thread(thread.id)]
    review = store.create_review(session_id, verdict, "summary", comment_ids)
    return store.enqueue_delivery(session_id, MESSAGE, "review", review_id=review.id)


def a_router(store, kanban, clock) -> Router:
    return Router(store=store, kanban=kanban, now=clock)


# -- interactive sessions --------------------------------------------------


def test_live_interactive_queues_for_process(store, clock) -> None:
    kanban = FakeKanban()
    delivery = a_delivery(store)

    result = a_router(store, kanban, clock).route(delivery)

    assert result.state == "queued"
    assert result.how == f"process:{PROCESS}"
    assert kanban.calls == []


def test_detached_interactive_stays_queued_with_reason(store, clock) -> None:
    kanban = FakeKanban()
    delivery = a_delivery(store)
    clock.advance(10_000)

    result = a_router(store, kanban, clock).route(delivery)

    assert result.state == "queued"
    assert result.reason == "session not running"
    assert kanban.calls == []


# -- kanban sessions -------------------------------------------------------


def test_kanban_running_with_live_worker_goes_to_process(store, clock) -> None:
    kanban = FakeKanban()
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="running")

    result = a_router(store, kanban, clock).route(delivery)

    assert result.state == "queued"
    assert result.how == f"process:{PROCESS}"
    assert kanban.named("send_back") == []
    assert kanban.named("comment") == []


def test_kanban_review_changes_requested_sends_back(store, clock) -> None:
    kanban = FakeKanban(task={"id": "t_1", "title": "T", "status": "review"})
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="review")

    result = a_router(store, kanban, clock).route(delivery)

    assert kanban.named("send_back") == [("t_1", MESSAGE)]
    assert result.state == "queued"
    assert result.how == "kanban:send-back"


def test_kanban_review_looks_good_no_open_threads_completes(store, clock) -> None:
    kanban = FakeKanban(task={"id": "t_1", "title": "T", "status": "review"})
    delivery = a_delivery(
        store,
        kind="kanban",
        task_id="t_1",
        card_status="review",
        verdict="looks_good",
        with_thread=False,
    )

    result = a_router(store, kanban, clock).route(delivery)

    assert kanban.named("complete") == [("t_1", MESSAGE)]
    assert kanban.named("send_back") == []
    assert result.how == "kanban:complete"
    assert result.state == "delivered"


def test_kanban_review_looks_good_with_open_threads_requests_changes(
    store, clock
) -> None:
    kanban = FakeKanban(task={"id": "t_1", "title": "T", "status": "review"})
    delivery = a_delivery(
        store,
        kind="kanban",
        task_id="t_1",
        card_status="review",
        verdict="looks_good",
        with_thread=True,
    )

    result = a_router(store, kanban, clock).route(delivery)

    assert kanban.named("send_back") == [("t_1", MESSAGE)]
    assert kanban.named("complete") == []
    assert result.how == "kanban:send-back"


def test_kanban_done_creates_followup(store, clock) -> None:
    task = {
        "id": "t_1",
        "title": "Do the thing",
        "status": "done",
        "assignee": "default",
        "workspace_kind": "dir",
        "workspace_path": "/home/b/repo",
    }
    kanban = FakeKanban(task=task)
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="done")

    result = a_router(store, kanban, clock).route(delivery)

    (parent, body), = kanban.named("create_followup")
    assert parent["id"] == "t_1"
    assert parent["assignee"] == "default"
    assert parent["workspace_path"] == "/home/b/repo"
    assert body == MESSAGE
    assert kanban.new_id in (result.how or "")


def test_kanban_blocked_comments(store, clock) -> None:
    kanban = FakeKanban(task={"id": "t_1", "title": "T", "status": "blocked"})
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="blocked")

    result = a_router(store, kanban, clock).route(delivery)

    assert kanban.named("comment") == [("t_1", MESSAGE)]
    assert result.state == "queued"
    assert result.reason == "queued for the card's next run"


# -- routing the same delivery twice ---------------------------------------


DONE_TASK = {
    "id": "t_1",
    "title": "Do the thing",
    "status": "done",
    "assignee": "default",
    "workspace_kind": "dir",
    "workspace_path": "/home/b/repo",
}


def test_second_route_of_a_done_card_creates_no_second_card(store, clock) -> None:
    """A retried request must not put two follow-up cards on the user's board."""
    kanban = FakeKanban(task=DONE_TASK)
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="done")
    router = a_router(store, kanban, clock)

    first = router.route(delivery)
    second = router.route(delivery)

    assert len(kanban.named("create_followup")) == 1
    assert second == first


def test_second_route_of_a_review_card_sends_back_once(store, clock) -> None:
    kanban = FakeKanban(task={"id": "t_1", "title": "T", "status": "review"})
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="review")
    router = a_router(store, kanban, clock)

    first = router.route(delivery)
    second = router.route(delivery)

    assert kanban.named("send_back") == [("t_1", MESSAGE)]
    assert second == first
    assert second.how == "kanban:send-back"


def test_second_route_of_a_blocked_card_comments_once(store, clock) -> None:
    kanban = FakeKanban(task={"id": "t_1", "title": "T", "status": "blocked"})
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="blocked")
    router = a_router(store, kanban, clock)

    first = router.route(delivery)
    second = router.route(delivery)

    assert kanban.named("comment") == [("t_1", MESSAGE)]
    assert second == first


def test_a_requeued_delivery_is_routed_again(store, clock) -> None:
    """A kanban call that failed once — a timeout, a busy board — must be
    retriable: after a requeue the same delivery reaches the CLI again."""
    kanban = FakeKanban(task={"id": "t_1", "title": "T", "status": "blocked"})
    kanban.raises = KanbanError("timed out after 60s")
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="blocked")
    router = a_router(store, kanban, clock)

    failed = router.route(delivery)
    assert failed.state == "undelivered"

    kanban.raises = None
    retried = router.route(store.requeue_delivery(delivery.id, clock()))

    assert retried.state == "queued"
    assert retried.how == "kanban:comment"
    assert len(kanban.named("comment")) == 2
    stored = store.get_delivery(delivery.id)
    assert stored.state == "queued"
    assert stored.route_how == "kanban:comment"


@pytest.mark.parametrize(
    "failure",
    [OSError("hermes: command not found"), RuntimeError("card payload has no id")],
    ids=["oserror", "runtimeerror"],
)
def test_an_unexpected_failure_leaves_the_delivery_retriable(
    store, clock, failure: Exception
) -> None:
    """A failure that is not the CLI's own error — a missing binary, a
    malformed card payload — must not wedge the review in the queue with the
    right to act already spent. It ends undelivered, names what broke, and a
    requeue lets the next attempt reach the board."""
    kanban = FakeKanban(task=DONE_TASK)
    kanban.raises = failure
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="done")
    router = a_router(store, kanban, clock)

    failed = router.route(delivery)

    assert failed.state == "undelivered"
    # Not "kanban failed": the store is read here too, and blaming the board
    # for the broker's own error sends the user to the wrong place.
    assert failed.reason == f"route failed: {type(failure).__name__}: {failure}"

    kanban.raises = None
    retried = router.route(store.requeue_delivery(delivery.id, clock()))

    assert retried.state == "delivered"
    assert retried.how == f"kanban:followup:{kanban.new_id}"
    assert len(kanban.named("create_followup")) == 2


def test_a_failing_board_is_named_as_the_board(store, clock) -> None:
    """The CLI's own error is the one failure that really is the board's:
    it says so plainly, without a Python type in front of the message."""
    kanban = FakeKanban(task=DONE_TASK)
    kanban.raises = KanbanError("kanban show t_1: timed out after 60s")
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="done")

    failed = a_router(store, kanban, clock).route(delivery)

    assert failed == RouteResult(
        "undelivered", None, "kanban failed: kanban show t_1: timed out after 60s"
    )


def test_a_caller_that_loses_the_race_is_told_routing_is_in_progress(
    store, clock
) -> None:
    """While another caller is mid-call the answer is not an ordinary queue:
    a done card is about to get a follow-up, not a next run. Say so, so the
    caller re-reads the delivery instead of believing the wrong reason."""
    kanban = FakeKanban(task=DONE_TASK)
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="done")
    assert store.begin_route(delivery.id, clock()) is not None

    result = a_router(store, kanban, clock).route(delivery)

    assert result == RouteResult("queued", "routing", "routing in progress")
    assert kanban.calls == []


def test_a_queued_outcome_still_reports_the_call_that_ran(store, clock) -> None:
    """Once the winner has finished, a queued outcome is an ordinary queue
    again and names the call that left it there."""
    kanban = FakeKanban(task={"id": "t_1", "title": "T", "status": "blocked"})
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="blocked")
    router = a_router(store, kanban, clock)

    router.route(delivery)
    second = router.route(delivery)

    assert second == RouteResult(
        "queued", "kanban:comment", "queued for the card's next run"
    )


def test_a_keyboard_interrupt_mid_route_is_not_swallowed(store, clock) -> None:
    """An interrupt is the operator stopping the broker, not a delivery
    failure: it must reach the caller rather than be recorded as one."""
    kanban = FakeKanban(task=DONE_TASK)
    kanban.raises = KeyboardInterrupt()
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="done")

    with pytest.raises(KeyboardInterrupt):
        a_router(store, kanban, clock).route(delivery)


def test_a_store_failure_after_the_kanban_call_leaves_a_retriable_delivery(
    store, clock, monkeypatch
) -> None:
    """The claim is taken before anything runs, so a store error while the
    outcome is being written must not strand the delivery holding it: the row
    is left as a claim nobody will finish, which a requeue picks up."""
    kanban = FakeKanban(task={"id": "t_1", "title": "T", "status": "blocked"})
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="blocked")
    router = a_router(store, kanban, clock)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(store, "set_comment_state", boom)
    failed = router.route(delivery)

    assert failed.state == "undelivered"
    assert kanban.named("comment") == [("t_1", MESSAGE)]

    monkeypatch.undo()
    retried = router.route(store.requeue_delivery(delivery.id, clock()))

    assert retried == RouteResult(
        "queued", "kanban:comment", "queued for the card's next run"
    )
    stored = store.get_delivery(delivery.id)
    assert stored.route_how == "kanban:comment"


def test_a_failure_to_record_the_outcome_reads_the_same_on_the_delivery(
    store, clock, monkeypatch
) -> None:
    """A caller told ``undelivered`` and a row that still reads as a route in
    flight cannot both be true, and the row is the one every other reader
    gets. So the failure is written to the delivery as well — which also
    spares the retry the wait the claim's age floor would otherwise impose."""
    kanban = FakeKanban(task={"id": "t_1", "title": "T", "status": "blocked"})
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="blocked")
    router = a_router(store, kanban, clock)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(store, "set_comment_state", boom)
    failed = router.route(delivery)

    stored = store.get_delivery(delivery.id)
    assert (stored.state, stored.reason) == (failed.state, failed.reason)
    assert failed == RouteResult(
        "undelivered", None, "route failed: RuntimeError: database is locked"
    )


def test_a_session_read_that_fails_after_the_claim_is_recorded(
    store, clock, monkeypatch
) -> None:
    """Reading the session happens after the right to act is spent, so its
    failure has to end as an outcome an operator can retry, not as a claim
    that never reports back."""
    kanban = FakeKanban(task=DONE_TASK)
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="done")
    router = a_router(store, kanban, clock)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("no such table: sessions")

    monkeypatch.setattr(store, "get_session", boom)
    failed = router.route(delivery)

    assert failed == RouteResult(
        "undelivered", None, "route failed: RuntimeError: no such table: sessions"
    )
    assert kanban.calls == []

    monkeypatch.undo()
    retried = router.route(store.requeue_delivery(delivery.id, clock()))

    assert retried.state == "delivered"
    assert retried.how == f"kanban:followup:{kanban.new_id}"


#: Card status -> the kanban call that status must produce exactly once.
CONCURRENT_CASES = [
    ("done", "create_followup"),
    ("review", "send_back"),
    ("blocked", "comment"),
]


@pytest.mark.parametrize(("status", "action"), CONCURRENT_CASES)
@pytest.mark.parametrize("attempt", range(10))
def test_concurrent_routes_run_the_kanban_call_once(
    store, clock, status: str, action: str, attempt: int
) -> None:
    """Eight callers routing one delivery at the same instant — which is how
    an HTTP server with a thread pool calls this — must leave exactly one
    follow-up card, one send-back or one comment behind."""
    kanban = FakeKanban(task=dict(DONE_TASK, status=status))
    kanban.show_delay = 0.02
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status=status)
    router = a_router(store, kanban, clock)

    workers = 8
    barrier = threading.Barrier(workers)
    results: list[Any] = []
    failures: list[BaseException] = []

    def work() -> None:
        try:
            barrier.wait()
            results.append(router.route(delivery))
        except BaseException as exc:  # noqa: BLE001 - reported on the main thread
            failures.append(exc)

    pool = [threading.Thread(target=work) for _ in range(workers)]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join()

    assert failures == []
    assert len(results) == workers
    expected = (
        (dict(DONE_TASK, status=status), MESSAGE)
        if action == "create_followup"
        else ("t_1", MESSAGE)
    )
    assert kanban.named(action) == [expected]


def test_kanban_error_marks_undelivered(store, clock) -> None:
    kanban = FakeKanban(task={"id": "t_1", "title": "T", "status": "blocked"})
    kanban.raises = KanbanError("boom")
    delivery = a_delivery(store, kind="kanban", task_id="t_1", card_status="blocked")

    result = a_router(store, kanban, clock).route(delivery)

    assert result.state == "undelivered"
    assert "boom" in (result.reason or "")


# -- the real runner's argv ------------------------------------------------


class FakeRun:
    """Stands in for ``subprocess.run``; replays queued results in order."""

    def __init__(self, *results: tuple[int, str]) -> None:
        self.results = list(results)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append({"argv": argv, **kwargs})
        code, out = self.results.pop(0) if self.results else (0, "")
        return subprocess.CompletedProcess(argv, code, out, "stderr text")


def test_subprocess_runner_argv_and_json(monkeypatch) -> None:
    task = {"id": "t_1", "title": "T", "status": "review"}
    fake = FakeRun(
        (0, "1Password: applied 1 secret\n" + json.dumps({"task": task})),
        (0, ""),
        (0, ""),
        (0, "created t_99999999\n"),
    )
    monkeypatch.setattr(subprocess, "run", fake)
    runner = SubprocessKanbanRunner(hermes="hermes", board="main")

    assert runner.show("t_1") == task
    runner.complete("t_1", "all good")
    runner.comment("t_1", "a note")
    new_id = runner.create_followup(
        {
            "id": "t_1",
            "title": "Do the thing",
            "assignee": "default",
            "workspace_kind": "dir",
            "workspace_path": "/home/b/repo",
        },
        "body text",
    )

    argvs = [call["argv"] for call in fake.calls]
    assert argvs[0] == ["hermes", "kanban", "--board", "main", "show", "t_1", "--json"]
    assert argvs[1] == [
        "hermes",
        "kanban",
        "--board",
        "main",
        "complete",
        "t_1",
        "--summary",
        "all good",
    ]
    assert argvs[2] == [
        "hermes",
        "kanban",
        "--board",
        "main",
        "comment",
        "t_1",
        "--",
        "a note",
    ]
    assert argvs[3][:6] == [
        "hermes",
        "kanban",
        "--board",
        "main",
        "create",
        "Review follow-up: Do the thing",
    ]
    assert argvs[3][6:] == [
        "--body-file",
        "-",
        "--assignee",
        "default",
        "--parent",
        "t_1",
        "--workspace",
        "dir:/home/b/repo",
    ]
    assert fake.calls[3]["input"] == "body text"
    assert new_id == "t_99999999"


def test_subprocess_runner_send_back_falls_back_to_reopen_review(monkeypatch) -> None:
    fake = FakeRun(
        (1, "task is not in an active review run"),
        (0, ""),
    )
    monkeypatch.setattr(subprocess, "run", fake)

    SubprocessKanbanRunner().send_back("t_1", "please fix")

    argvs = [call["argv"] for call in fake.calls]
    assert argvs[0] == [
        "hermes",
        "kanban",
        "request-changes",
        "t_1",
        "--",
        "please fix",
    ]
    assert argvs[1] == [
        "hermes",
        "kanban",
        "reopen-review",
        "t_1",
        "--reason",
        "please fix",
    ]


def test_subprocess_runner_send_back_reports_both_failures(monkeypatch) -> None:
    """A card that is not in review at all fails both verbs, and the first
    failure is usually the one that says why."""
    fake = FakeRun((1, "no active review run"), (1, "task t_1 is not in review"))
    monkeypatch.setattr(subprocess, "run", fake)

    with pytest.raises(KanbanError) as raised:
        SubprocessKanbanRunner().send_back("t_1", "please fix")

    message = str(raised.value)
    assert "no active review run" in message
    assert "task t_1 is not in review" in message


def test_subprocess_runner_raises_kanban_error(monkeypatch) -> None:
    fake = FakeRun((2, "nope"))
    monkeypatch.setattr(subprocess, "run", fake)

    with pytest.raises(KanbanError):
        SubprocessKanbanRunner().comment("t_1", "hi")


def test_subprocess_runner_scratch_workspace(monkeypatch) -> None:
    fake = FakeRun((0, "t_abcdef12"))
    monkeypatch.setattr(subprocess, "run", fake)

    SubprocessKanbanRunner().create_followup(
        {
            "id": "t_1",
            "title": "T",
            "assignee": "default",
            "workspace_kind": "scratch",
            "workspace_path": None,
        },
        "body",
    )

    assert fake.calls[0]["argv"][-2:] == ["--workspace", "scratch"]


def test_subprocess_runner_text_beginning_with_a_dash_stays_text(monkeypatch) -> None:
    """``--`` keeps free text out of the CLI's own flags."""
    fake = FakeRun((0, ""))
    monkeypatch.setattr(subprocess, "run", fake)

    SubprocessKanbanRunner().comment("t_1", "--board other")

    assert fake.calls[0]["argv"][-2:] == ["--", "--board other"]


def test_subprocess_runner_refuses_a_dir_card_with_no_path(monkeypatch) -> None:
    """A follow-up for a card that works in a repo must not land in a
    throwaway directory instead."""
    fake = FakeRun((0, "t_abcdef12"))
    monkeypatch.setattr(subprocess, "run", fake)

    with pytest.raises(KanbanError):
        SubprocessKanbanRunner().create_followup(
            {
                "id": "t_1",
                "title": "T",
                "assignee": "default",
                "workspace_kind": "dir",
                "workspace_path": None,
            },
            "body",
        )

    assert fake.calls == []
