"""Long-polling for review deliveries, and getting them into a session."""

from __future__ import annotations

import threading
import time

import pytest

from client import BrokerClient, BrokerUnavailable
from delivery import (
    BOX_TTL,
    MID_TURN_MARKER,
    MAX_SEEN,
    AckLedger,
    CarriedDeliveries,
    DeliveryLoop,
    PendingBox,
    carry_mid_turn,
    confirm_carried,
    delivery_marker,
    flush_at_turn_end,
    make_inject_idle,
    rebox_unconfirmed,
    request_text,
)
from session import SessionInfo

DELIVERIES = r"/v1/processes/[^/]+/deliveries"
ACKS = r"/v1/deliveries/[^/]+/ack"
TEXT = "[VS Code review - session s1 - snapshot #1 - verdict: changes requested]"


def session(session_id: str = "s1", key: str = "agent:main:local:dm:s1", **kwargs) -> SessionInfo:
    return SessionInfo(session_id=session_id, session_key=key, **kwargs)


def delivery(delivery_id: str = "d1", session_id: str = "s1", content: str = TEXT) -> dict:
    return {"delivery_id": delivery_id, "session_id": session_id, "content": content}


class Injector:
    """Stands in for the real `inject_message` call."""

    def __init__(self, result: bool = True) -> None:
        self.result = result
        self.calls: list[tuple[str, str]] = []

    def __call__(self, info: SessionInfo, text: str) -> bool:
        self.calls.append((info.session_id, text))
        return self.result


class FakeClock:
    """Records what the loop asked to sleep for, without sleeping."""

    def __init__(self, enough_after: int = 3) -> None:
        self.sleeps: list[float] = []
        self.enough = threading.Event()
        self._enough_after = enough_after
        self._lock = threading.Lock()

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
            reached = len(self.sleeps) >= self._enough_after
        if reached:
            self.enough.set()
        time.sleep(0)  # let the main thread run

    def time(self) -> float:
        return time.time()


class DeadClient:
    """A client for a broker that is down."""

    process_id = "p1"

    def __init__(self) -> None:
        self.polls = 0

    def poll(self, process_id: str, wait: float = 25):
        self.polls += 1
        raise BrokerUnavailable("connection refused")

    def ack(self, *args, **kwargs):  # pragma: no cover - never reached here
        raise AssertionError("nothing to ack when the broker is down")


@pytest.fixture
def client(fake_broker) -> BrokerClient:
    fake_broker.accept_acks()
    return BrokerClient(fake_broker.base_url, "tok", process_id="p1")


@pytest.fixture
def acks(client) -> AckLedger:
    """The carriers settle through the same ledger the loop uses."""
    return AckLedger(client)


@pytest.fixture
def running_loop():
    """Start loops here so a failing assertion still stops the thread."""
    started: list[DeliveryLoop] = []

    def start(loop: DeliveryLoop) -> DeliveryLoop:
        loop.start()
        started.append(loop)
        return loop

    yield start
    for loop in started:
        loop.stop()


def ack_bodies(fake_broker) -> list[dict]:
    return [rec.body for rec in fake_broker.taken("POST", ACKS)]


def boxed(box: PendingBox, session_id: str) -> list[tuple[str, str]]:
    """What is boxed, without the time it was boxed at."""
    return [(delivery_id, text) for delivery_id, text, _ in box.take(session_id)]


def failing_acks(times: int):
    """An ack route that is down for its first ``times`` calls."""
    left = {"n": times}
    lock = threading.Lock()

    def handler(rec):
        with lock:
            if left["n"] > 0:
                left["n"] -= 1
                return (503, {"error": "broker is restarting"})
        return {"applied": True, "state": "delivered"}

    return handler


# --------------------------------------------------------------------------
# The loop
# --------------------------------------------------------------------------


def test_loop_runs_its_cycle_work_on_its_own_thread(
    fake_broker, client, running_loop, wait_until
):
    """Whatever a turn's hook must not wait for rides the poll cycle."""
    fake_broker.serve_batches([])
    ran: list[str] = []

    def on_cycle() -> None:
        ran.append(threading.current_thread().name)
        if len(ran) == 1:
            raise RuntimeError("a cycle that fails must not stop the loop")

    running_loop(
        DeliveryLoop(
            client, "p1", dict, PendingBox(), Injector(), wait=0, on_cycle=on_cycle
        )
    )

    wait_until(lambda: len(ran) >= 2, what="two cycles")
    assert all(name == "vscode-review-deliveries" for name in ran)


def test_loop_dedupes_redelivered_id(fake_broker, client, running_loop, wait_until):
    """A lost ack has the broker hand the same delivery out again."""
    fake_broker.serve_batches([[delivery()], [delivery()]])
    inject = Injector()
    sessions = {"s1": session()}

    running_loop(DeliveryLoop(client, "p1", lambda: sessions, PendingBox(), inject, wait=0))

    wait_until(lambda: len(fake_broker.taken("GET", DELIVERIES)) >= 3, what="three polls")

    assert inject.calls == [("s1", TEXT)]
    assert len(ack_bodies(fake_broker)) == 1


def test_loop_acks_failure_reason_when_inject_false(
    fake_broker, client, running_loop, wait_until
):
    fake_broker.serve_batches([[delivery()]])
    inject = Injector(result=False)
    sessions = {"s1": session()}

    running_loop(DeliveryLoop(client, "p1", lambda: sessions, PendingBox(), inject, wait=0))

    wait_until(lambda: ack_bodies(fake_broker), what="an ack")

    assert ack_bodies(fake_broker)[0] == {
        "process_id": "p1",
        "ok": False,
        "reason": "inject refused",
        "how": None,
    }


def test_loop_acks_next_turn_when_injected(fake_broker, client, running_loop, wait_until):
    fake_broker.serve_batches([[delivery()]])
    sessions = {"s1": session()}

    running_loop(DeliveryLoop(client, "p1", lambda: sessions, PendingBox(), Injector(), wait=0))

    wait_until(lambda: ack_bodies(fake_broker), what="an ack")

    assert ack_bodies(fake_broker)[0] == {
        "process_id": "p1",
        "ok": True,
        "reason": None,
        "how": "next-turn",
    }


def test_running_session_boxes_then_steers(fake_broker, client, running_loop, wait_until):
    """Mid-turn, a delivery waits for the next tool result instead of injecting."""
    fake_broker.serve_batches([[delivery()]])
    box = PendingBox()
    inject = Injector()
    sessions = {"s1": session(running=True)}

    loop = running_loop(
        DeliveryLoop(client, "p1", lambda: sessions, box, inject, wait=0)
    )
    wait_until(lambda: len(fake_broker.taken("GET", DELIVERIES)) >= 2, what="the first batch")

    assert inject.calls == []
    assert ack_bodies(fake_broker) == []

    held = CarriedDeliveries()
    carried = carry_mid_turn(box, held, "s1", "tool output")

    assert carried == f"tool output{MID_TURN_MARKER}{delivery_marker('d1')}\n{TEXT}"
    assert ack_bodies(fake_broker) == [], "carrying is not yet delivering"

    confirm_carried(held, loop.acks, carried)

    # The request's path does not wait for the ack; the loop's thread sends it.
    wait_until(lambda: ack_bodies(fake_broker), what="the steer ack")
    assert ack_bodies(fake_broker) == [
        {"process_id": "p1", "ok": True, "reason": None, "how": "steer"}
    ]
    # Nothing boxed any more: the middleware leaves the next result alone.
    assert carry_mid_turn(box, held, "s1", "tool output") is None


def test_worker_without_key_keeps_box(fake_broker, client, running_loop, wait_until):
    """A worker has no session key, so nothing can be injected into it."""
    fake_broker.serve_batches([[delivery()]])
    box = PendingBox()
    inject = Injector()
    info = session(key="", kind="kanban", task_id="t_1")
    sessions = {"s1": info}

    loop = running_loop(DeliveryLoop(client, "p1", lambda: sessions, box, inject, wait=0))
    wait_until(lambda: len(fake_broker.taken("GET", DELIVERIES)) >= 2, what="the first batch")

    assert inject.calls == []

    assert flush_at_turn_end(box, loop.acks, info, inject) is False

    assert inject.calls == []
    assert ack_bodies(fake_broker) == []
    assert (
        carry_mid_turn(box, CarriedDeliveries(), "s1", "later tool output")
        == f"later tool output{MID_TURN_MARKER}{delivery_marker('d1')}\n{TEXT}"
    )


def test_loop_boxes_a_delivery_for_a_session_it_does_not_know(
    fake_broker, client, running_loop, wait_until
):
    """A session this process has not registered yet must not lose its review."""
    fake_broker.serve_batches([[delivery(session_id="s9")]])
    box = PendingBox()
    inject = Injector()

    running_loop(DeliveryLoop(client, "p1", lambda: {}, box, inject, wait=0))
    wait_until(lambda: len(fake_broker.taken("GET", DELIVERIES)) >= 2, what="the first batch")

    assert inject.calls == []
    assert boxed(box, "s9") == [("d1", TEXT)]


def test_loop_backs_off_when_unavailable(running_loop):
    clock = FakeClock(enough_after=3)
    dead = DeadClient()

    loop = DeliveryLoop(dead, "p1", dict, PendingBox(), Injector(), clock=clock, wait=0)
    running_loop(loop)

    assert clock.enough.wait(timeout=5), "the loop never backed off"
    loop.stop()

    assert clock.sleeps[:3] == [1, 2, 4]


def test_backoff_is_capped_at_sixty_seconds(running_loop):
    clock = FakeClock(enough_after=10)

    loop = DeliveryLoop(DeadClient(), "p1", dict, PendingBox(), Injector(), clock=clock, wait=0)
    running_loop(loop)

    assert clock.enough.wait(timeout=5), "the loop never backed off"
    loop.stop()

    assert clock.sleeps[:7] == [1, 2, 4, 8, 16, 32, 60]
    assert max(clock.sleeps) == 60


def test_backoff_resets_after_a_good_poll(fake_broker, client, running_loop, wait_until):
    answers = [(500, {"error": "down"}), (200, [])]

    def flaky(rec):
        return answers.pop(0) if answers else []

    fake_broker.on("GET", DELIVERIES, flaky)
    clock = FakeClock(enough_after=1)
    loop = DeliveryLoop(client, "p1", dict, PendingBox(), Injector(), clock=clock, wait=0)

    running_loop(loop)
    wait_until(lambda: len(fake_broker.taken("GET", DELIVERIES)) >= 4, what="four polls")
    loop.stop()

    assert clock.sleeps == [1]


def test_stop_returns_within_two_seconds(client, fake_broker, running_loop):
    fake_broker.serve_batches([])
    loop = DeliveryLoop(client, "p1", dict, PendingBox(), Injector(), wait=0)
    running_loop(loop)

    started = time.monotonic()
    loop.stop()

    assert time.monotonic() - started < 2


def test_a_loop_polling_as_someone_else_than_its_client_is_refused(client):
    """Acks are fenced against the claiming process: a mismatch is a silent no-op."""
    with pytest.raises(ValueError):
        DeliveryLoop(client, "p2", dict, PendingBox(), Injector(), wait=0)


def test_a_loop_without_a_process_id_polls_as_its_client(client):
    loop = DeliveryLoop(client, None, dict, PendingBox(), Injector(), wait=0)

    assert loop.process_id == client.process_id


def test_a_loop_that_was_stopped_can_be_started_again(
    fake_broker, client, running_loop, wait_until
):
    """Hermes may reload a plugin, and the second life must poll like the first."""
    fake_broker.serve_batches([])
    loop = DeliveryLoop(client, "p1", dict, PendingBox(), Injector(), wait=0)

    running_loop(loop)
    wait_until(lambda: fake_broker.taken("GET", DELIVERIES), what="the first poll")
    loop.stop()
    polled = len(fake_broker.taken("GET", DELIVERIES))

    running_loop(loop)

    wait_until(
        lambda: len(fake_broker.taken("GET", DELIVERIES)) > polled + 1,
        what="polls after the restart",
    )


def test_starting_a_running_loop_again_does_not_add_a_thread(
    fake_broker, client, running_loop, wait_until
):
    fake_broker.serve_batches([])
    loop = DeliveryLoop(client, "p1", dict, PendingBox(), Injector(), wait=0)

    running_loop(loop)
    wait_until(lambda: fake_broker.taken("GET", DELIVERIES), what="the first poll")
    loop.start()

    assert loop_threads() == 1


def loop_threads() -> int:
    return len(
        [
            thread
            for thread in threading.enumerate()
            if thread.name == "vscode-review-deliveries" and thread.is_alive()
        ]
    )


def test_seen_ids_are_bounded(fake_broker, client):
    """Settled deliveries age out, so a long-lived process stays bounded."""
    sessions = {"s1": session()}
    loop = DeliveryLoop(client, "p1", lambda: sessions, PendingBox(), Injector(), wait=0)

    for index in range(MAX_SEEN + 200):
        loop.handle(delivery(delivery_id=f"d{index}", session_id="s1"))

    assert len(loop.seen) == MAX_SEEN


def test_eviction_never_drops_a_delivery_that_is_still_boxed(fake_broker, client):
    """Evicting a boxed id would let the next redelivery be carried twice."""
    box = PendingBox()
    sessions = {"s1": session(), "s9": session(session_id="s9", key="")}
    loop = DeliveryLoop(client, "p1", lambda: sessions, box, Injector(), wait=0)

    loop.handle(delivery(delivery_id="boxed", session_id="s9"))
    for index in range(MAX_SEEN + 200):
        loop.handle(delivery(delivery_id=f"d{index}", session_id="s1"))

    assert "boxed" in loop.seen
    assert len(box.take("s9")) == 1


# --------------------------------------------------------------------------
# A box nothing ever drains
# --------------------------------------------------------------------------


class StoppedClock:
    """A clock the test moves on by hand."""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def test_a_stale_boxed_delivery_is_injected_when_the_session_can_take_it(
    fake_broker, client
):
    """The turn that was running when it arrived has long since ended."""
    clock = StoppedClock()
    box = PendingBox()
    inject = Injector()
    sessions = {"s1": session(running=True)}
    loop = DeliveryLoop(client, "p1", lambda: sessions, box, inject, clock=clock, wait=0)

    loop.handle(delivery())
    sessions["s1"] = session()  # idle again, and nothing ever called a tool
    clock.now += BOX_TTL + 1

    loop.expire_boxes()

    assert inject.calls == [("s1", TEXT)]
    assert ack_bodies(fake_broker) == [
        {"process_id": "p1", "ok": True, "reason": None, "how": "next-turn"}
    ]
    assert boxed(box, "s1") == []


def test_a_stale_boxed_delivery_nothing_can_take_is_failed(fake_broker, client):
    """Unacked for ever means redelivered for ever: say it was not delivered."""
    clock = StoppedClock()
    box = PendingBox()
    inject = Injector()
    loop = DeliveryLoop(client, "p1", dict, box, inject, clock=clock, wait=0)

    loop.handle(delivery(session_id="s9"))
    clock.now += BOX_TTL + 1

    loop.expire_boxes()

    assert inject.calls == []
    assert ack_bodies(fake_broker) == [
        {
            "process_id": "p1",
            "ok": False,
            "reason": (
                "not delivered: the session did not reach a tool call or turn end"
                " within 5 minutes"
            ),
            "how": None,
        }
    ]
    assert boxed(box, "s9") == []


def test_a_delivery_boxed_moments_ago_is_left_where_it_is(fake_broker, client):
    clock = StoppedClock()
    box = PendingBox()
    loop = DeliveryLoop(client, "p1", dict, box, Injector(), clock=clock, wait=0)

    loop.handle(delivery(session_id="s9"))
    clock.now += BOX_TTL - 1

    loop.expire_boxes()

    assert ack_bodies(fake_broker) == []
    assert boxed(box, "s9") == [("d1", TEXT)]


def test_the_loop_ages_the_box_on_every_pass(
    fake_broker, client, running_loop, wait_until
):
    clock = StoppedClock()
    box = PendingBox()
    fake_broker.serve_batches([])
    loop = DeliveryLoop(client, "p1", dict, box, Injector(), clock=clock, wait=0)

    loop.handle(delivery(session_id="s9"))
    clock.now += BOX_TTL + 1

    running_loop(loop)

    wait_until(lambda: ack_bodies(fake_broker), what="the stale delivery to be failed")
    assert ack_bodies(fake_broker)[0]["ok"] is False


# --------------------------------------------------------------------------
# Acks that the broker did not hear
# --------------------------------------------------------------------------


def test_a_failed_steer_ack_is_retried_on_the_redelivery(fake_broker, client):
    """The model read it; the broker must learn that even if the first ack is lost."""
    fake_broker.on("POST", ACKS, failing_acks(1))
    box = PendingBox()
    inject = Injector()
    sessions = {"s1": session(running=True)}
    loop = DeliveryLoop(client, "p1", lambda: sessions, box, inject, wait=0)

    held = CarriedDeliveries()
    loop.handle(delivery())
    carried = carry_mid_turn(box, held, "s1", "tool output")
    assert carried == f"tool output{MID_TURN_MARKER}{delivery_marker('d1')}\n{TEXT}"
    confirm_carried(held, loop.acks, carried)
    assert ack_bodies(fake_broker) == [], "the tool result's path sends nothing itself"

    loop.acks.retry_pending()

    assert len(ack_bodies(fake_broker)) == 1, "the first ack was attempted"

    loop.handle(delivery())  # the broker hands it out again

    assert [body["how"] for body in ack_bodies(fake_broker)] == ["steer", "steer"]
    assert inject.calls == []
    assert boxed(box, "s1") == [], "a redelivery must never be boxed a second time"

    loop.handle(delivery())  # and once it is settled, nothing more is sent

    assert len(ack_bodies(fake_broker)) == 2


def test_a_pending_ack_is_retried_after_the_next_good_poll(
    fake_broker, client, running_loop, wait_until
):
    """A broker that was down at ack time hears about the delivery anyway."""
    fake_broker.serve_batches([[delivery()]])
    fake_broker.on("POST", ACKS, failing_acks(1))
    sessions = {"s1": session()}

    running_loop(DeliveryLoop(client, "p1", lambda: sessions, PendingBox(), Injector(), wait=0))

    wait_until(lambda: len(ack_bodies(fake_broker)) >= 2, what="the ack to be retried")

    bodies = ack_bodies(fake_broker)
    assert [body["how"] for body in bodies[:2]] == ["next-turn", "next-turn"]


def test_a_refused_ack_is_not_retried(fake_broker, client):
    """A 4xx is the broker's final word: retrying it would never stop."""
    fake_broker.on("POST", ACKS, lambda rec: (404, {"error": "no such delivery"}))
    sessions = {"s1": session()}
    loop = DeliveryLoop(client, "p1", lambda: sessions, PendingBox(), Injector(), wait=0)

    loop.handle(delivery())
    loop.acks.retry_pending()
    loop.acks.retry_pending()

    assert len(ack_bodies(fake_broker)) == 1


def test_an_unsettled_delivery_is_not_re_acked_while_it_waits_in_the_box(
    fake_broker, client
):
    """Only the carrier decides a boxed delivery's fate; a redelivery waits too."""
    box = PendingBox()
    sessions = {"s1": session(running=True)}
    loop = DeliveryLoop(client, "p1", lambda: sessions, box, Injector(), wait=0)

    loop.handle(delivery())
    loop.handle(delivery())

    assert ack_bodies(fake_broker) == []
    assert boxed(box, "s1") == [("d1", TEXT)]


# --------------------------------------------------------------------------
# Turn end and mid-turn carriers
# --------------------------------------------------------------------------


def test_turn_end_flush_injects_leftovers(fake_broker, acks):
    """Nothing called a tool after the delivery arrived, so inject it instead."""
    box = PendingBox()
    box.put("s1", "d1", TEXT)
    inject = Injector()
    info = session()

    assert flush_at_turn_end(box, acks, info, inject) is True

    assert inject.calls == [("s1", TEXT)]
    # Owed where the hook stood, sent on the loop's own thread.
    assert ack_bodies(fake_broker) == []
    acks.retry_pending()
    assert ack_bodies(fake_broker) == [
        {"process_id": "p1", "ok": True, "reason": None, "how": "next-turn"}
    ]
    assert boxed(box, "s1") == []


def test_turn_end_flush_sends_everything_boxed_as_one_message(fake_broker, acks):
    box = PendingBox()
    box.put("s1", "d1", "first")
    box.put("s1", "d2", "second")

    inject = Injector()
    assert flush_at_turn_end(box, acks, session(), inject) is True

    assert inject.calls == [("s1", "first\n\nsecond")]
    acks.retry_pending()
    assert [body["how"] for body in ack_bodies(fake_broker)] == ["next-turn", "next-turn"]


def test_turn_end_flush_keeps_the_box_when_inject_refuses(fake_broker, acks):
    """A refused inject must not drop the review on the floor."""
    box = PendingBox()
    box.put("s1", "d1", TEXT)

    assert flush_at_turn_end(box, acks, session(), Injector(result=False)) is False

    assert ack_bodies(fake_broker) == []
    assert boxed(box, "s1") == [("d1", TEXT)]


def test_flush_with_nothing_boxed_does_nothing(fake_broker, acks):
    inject = Injector()

    assert flush_at_turn_end(box_with_nothing(), acks, session(), inject) is False

    assert inject.calls == []
    assert ack_bodies(fake_broker) == []


def box_with_nothing() -> PendingBox:
    return PendingBox()


def test_carry_mid_turn_appends_every_boxed_delivery(fake_broker, acks):
    box = PendingBox()
    held = CarriedDeliveries()
    box.put("s1", "d1", "first")
    box.put("s1", "d2", "second")

    carried = carry_mid_turn(box, held, "s1", "result")

    assert carried == (
        f"result{MID_TURN_MARKER}{delivery_marker('d1')}\nfirst"
        f"\n\n{delivery_marker('d2')}\nsecond"
    )
    assert ack_bodies(fake_broker) == [], "nothing is acked before the model has it"

    confirm_carried(held, acks, carried)
    acks.retry_pending()

    assert [body["how"] for body in ack_bodies(fake_broker)] == ["steer", "steer"]


def test_carry_mid_turn_leaves_other_sessions_boxed(fake_broker, acks):
    box = PendingBox()
    box.put("s2", "d2", "other")

    assert carry_mid_turn(box, CarriedDeliveries(), "s1", "result") is None
    assert boxed(box, "s2") == [("d2", "other")]


def test_the_carried_result_says_where_the_tool_output_ended(fake_broker, acks):
    """The model must not read the review as part of the tool's own output."""
    box = PendingBox()
    box.put("s1", "d1", "review text")

    assert carry_mid_turn(box, CarriedDeliveries(), "s1", "tool output") == (
        "tool output\n\n---\n[VS Code review delivered mid-turn]\n"
        "[vscode-review delivery d1]\nreview text"
    )


def test_carry_mid_turn_survives_a_broker_that_went_down(dead_port):
    """Carrying touches no broker at all; the ack is owed, and later."""
    box = PendingBox()
    box.put("s1", "d1", TEXT)
    down = BrokerClient(f"http://127.0.0.1:{dead_port}", "tok", timeout=1, process_id="p1")
    held = CarriedDeliveries()

    carried = carry_mid_turn(box, held, "s1", "result")

    assert carried == f"result{MID_TURN_MARKER}{delivery_marker('d1')}\n{TEXT}"
    confirm_carried(held, AckLedger(down), carried)


# --------------------------------------------------------------------------
# A carried delivery is only acked once the model's request carries it
# --------------------------------------------------------------------------


def test_a_carried_delivery_is_not_acked_until_its_marker_goes_out(fake_broker, acks):
    """Appending to a tool result is not delivery; being sent to the model is."""
    box = PendingBox()
    held = CarriedDeliveries()
    box.put("s1", "d1", TEXT)
    carried = carry_mid_turn(box, held, "s1", "tool output")

    # A request from before the carry, and one whose result another plugin
    # replaced: neither is this delivery reaching the model.
    assert confirm_carried(held, acks, request_text({"messages": [
        {"role": "user", "content": "do the thing"},
        {"role": "tool", "content": "tool output\n[OMH output compacted]"},
    ]})) == []
    acks.retry_pending()
    assert ack_bodies(fake_broker) == []

    confirmed = confirm_carried(held, acks, request_text({"messages": [
        {"role": "tool", "content": [{"type": "text", "text": carried}]},
    ]}))

    assert confirmed == ["d1"]
    acks.retry_pending()
    assert [body["how"] for body in ack_bodies(fake_broker)] == ["steer"]


def test_a_confirmed_delivery_is_not_acked_a_second_time(fake_broker, acks):
    """The marker stays in history for the rest of the turn."""
    box = PendingBox()
    held = CarriedDeliveries()
    box.put("s1", "d1", TEXT)
    carried = carry_mid_turn(box, held, "s1", "tool output")

    assert confirm_carried(held, acks, carried) == ["d1"]
    assert confirm_carried(held, acks, carried) == []


def test_an_unconfirmed_carried_delivery_is_reboxed_at_turn_end(fake_broker, acks):
    """A turn that ended without sending the result owes nobody a delivery."""
    box = PendingBox()
    held = CarriedDeliveries()
    box.put("s1", "d1", TEXT)
    carry_mid_turn(box, held, "s1", "tool output")

    assert rebox_unconfirmed(box, held, "s1") == ["d1"]

    assert boxed(box, "s1") == [("d1", TEXT)]
    acks.retry_pending()
    assert ack_bodies(fake_broker) == [], "it was never delivered, so never acked"


def test_a_confirmed_delivery_is_not_reboxed(fake_broker, acks):
    box = PendingBox()
    held = CarriedDeliveries()
    box.put("s1", "d1", TEXT)
    carried = carry_mid_turn(box, held, "s1", "tool output")
    confirm_carried(held, acks, carried)

    assert rebox_unconfirmed(box, held, "s1") == []
    assert boxed(box, "s1") == []


def test_a_reboxed_delivery_keeps_the_time_it_was_first_boxed():
    """Going round the carry loop is not a way to outlive the box's TTL."""
    box = PendingBox()
    held = CarriedDeliveries()
    box.put("s1", "d1", TEXT, at=1000.0)
    carry_mid_turn(box, held, "s1", "tool output")
    rebox_unconfirmed(box, held, "s1")

    assert box.older_than(1001.0) == [("s1", "d1", TEXT)]


def test_request_text_reads_nested_tool_results():
    """Providers nest a tool result differently; the marker is found anyway."""
    text = request_text({
        "model": "a-model",
        "messages": [
            {"role": "assistant", "content": None},
            {"role": "tool", "content": [{"type": "text", "text": "a [marker] b"}]},
        ],
    })

    assert "a [marker] b" in text


def test_request_text_ignores_anything_that_is_not_a_request():
    assert request_text(None) == ""
    assert request_text({"messages": None}) == ""


# --------------------------------------------------------------------------
# PendingBox
# --------------------------------------------------------------------------


def test_pending_box_take_removes_what_it_returns():
    box = PendingBox()
    box.put("s1", "d1", "one")

    assert boxed(box, "s1") == [("d1", "one")]
    assert boxed(box, "s1") == []


def test_pending_box_is_safe_from_several_threads():
    box = PendingBox()

    def fill(start: int) -> None:
        for index in range(start, start + 200):
            box.put("s1", f"d{index}", str(index))

    threads = [threading.Thread(target=fill, args=(base,)) for base in (0, 1000, 2000)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(box.take("s1")) == 600


# --------------------------------------------------------------------------
# inject_idle
# --------------------------------------------------------------------------


def test_inject_idle_calls_the_context_with_the_session_key():
    class Ctx:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        def inject_message(self, text: str, session_key: str = "") -> bool:
            self.calls.append((text, session_key))
            return True

    ctx = Ctx()

    assert make_inject_idle(ctx)(session(), TEXT) is True
    assert ctx.calls == [(TEXT, "agent:main:local:dm:s1")]


def test_inject_idle_is_false_when_the_context_raises():
    class Ctx:
        def inject_message(self, text: str, session_key: str = "") -> bool:
            raise RuntimeError("no gateway here")

    assert make_inject_idle(Ctx())(session(), TEXT) is False
