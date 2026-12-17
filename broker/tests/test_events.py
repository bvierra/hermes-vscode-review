"""The event hub's contract, as the WebSocket readers depend on it.

A connected VS Code window is a subscriber that may stop reading at any
moment — a laptop lid, a stalled socket — while the broker goes on handling
requests. So these tests pin the two promises that makes: publishing is a
plain call that always returns, and a reader that falls behind loses its
oldest events and is told how many, rather than holding anybody up.
"""

from __future__ import annotations

import asyncio

from hermes_review_broker.events import Event, EventHub


def drain(subscription) -> list[Event]:
    """Everything waiting for this subscriber right now, oldest first."""
    out = []
    while (event := subscription.get_nowait()) is not None:
        out.append(event)
    return out


def test_a_subscriber_over_its_backlog_keeps_the_newest_events():
    """The latest state of the world is the part worth keeping."""
    hub = EventHub(backlog=3)
    with hub.subscribe() as subscription:
        for n in range(10):
            hub.publish("snapshot.created", {"n": n})

        kept = drain(subscription)

    assert [event.payload["n"] for event in kept] == [7, 8, 9]
    assert subscription.dropped == 7


def test_dropped_is_a_running_total_that_reading_does_not_reset():
    """A reader can tell it missed something whenever it next looks."""
    hub = EventHub(backlog=2)
    with hub.subscribe() as subscription:
        for n in range(5):
            hub.publish("snapshot.created", {"n": n})
        drain(subscription)
        assert subscription.dropped == 3

        # Reading did not zero the count, so a second lapse adds to it.
        for n in range(5, 9):
            hub.publish("snapshot.created", {"n": n})
        drain(subscription)

    assert subscription.dropped == 5


def test_a_subscriber_within_its_backlog_drops_nothing():
    hub = EventHub(backlog=8)
    with hub.subscribe() as subscription:
        for n in range(8):
            hub.publish("thread.updated", {"n": n})
        kept = drain(subscription)

    assert [event.payload["n"] for event in kept] == list(range(8))
    assert subscription.dropped == 0


def test_every_subscriber_gets_every_event():
    """Two windows on the same workspace both see the whole stream."""
    hub = EventHub(backlog=16)
    with hub.subscribe() as first, hub.subscribe() as second:
        assert hub.subscriber_count == 2
        hub.publish("session.updated", {"session_id": "sess-a"})
        hub.publish("review.requested", {"snapshot_id": "S1"})

        assert [(e.type, e.payload) for e in drain(first)] == [
            ("session.updated", {"session_id": "sess-a"}),
            ("review.requested", {"snapshot_id": "S1"}),
        ]
        assert [(e.type, e.payload) for e in drain(second)] == [
            ("session.updated", {"session_id": "sess-a"}),
            ("review.requested", {"snapshot_id": "S1"}),
        ]


def test_unsubscribing_stops_delivery():
    """A window that closed costs the publisher nothing at all."""
    hub = EventHub(backlog=4)
    with hub.subscribe() as subscription:
        hub.publish("session.updated", {"n": 0})
    assert hub.subscriber_count == 0

    hub.publish("session.updated", {"n": 1})

    assert [event.payload["n"] for event in drain(subscription)] == [0]


def test_publishing_to_a_reader_that_never_reads_still_returns():
    """A stalled window must not hold a request handler up.

    Far more events than the backlog, published from the event loop with
    nothing draining them: the call is a plain one that returns, so the
    handler that published goes on to answer its request.
    """
    hub = EventHub(backlog=4)
    with hub.subscribe() as stalled:
        for n in range(5000):
            event = hub.publish("snapshot.created", {"n": n})
            assert isinstance(event, Event)

        assert len(drain(stalled)) == 4
        assert stalled.dropped == 4996


async def test_publishing_never_yields_to_the_event_loop():
    """Nothing a publisher does can be interleaved with another task."""
    hub = EventHub(backlog=2)
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0)

    running = asyncio.ensure_future(ticker())
    await asyncio.sleep(0)
    with hub.subscribe():
        before = ticks
        for n in range(200):
            hub.publish("snapshot.created", {"n": n})
        after = ticks
    running.cancel()

    assert after == before


async def test_a_waiting_reader_is_handed_the_next_event():
    hub = EventHub(backlog=4)
    with hub.subscribe() as subscription:
        waiting = asyncio.ensure_future(subscription.get())
        await asyncio.sleep(0)
        assert not waiting.done()

        hub.publish("delivery.updated", {"delivery_id": "D1"})
        event = await asyncio.wait_for(waiting, timeout=1)

    assert event.as_json() == {
        "type": "delivery.updated",
        "payload": {"delivery_id": "D1"},
    }
