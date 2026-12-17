"""What an ack tells the windows about the delivery it settled."""

from __future__ import annotations

from test_api import AUTH, PROC_A
from test_api_ext import (  # noqa: F401 - app/client/kanban are fixtures
    app,
    client,
    kanban,
    make_thread,
    poll,
    submit,
    with_repo,
)
from test_delivery_dedupe import one_draft

from hermes_review_broker.api import EVENTS


def updates(events) -> list[dict]:
    seen = []
    while True:
        event = events.get_nowait()
        if event is None:
            return seen
        if event.type == "delivery.updated":
            seen.append(event.payload)


async def test_the_ack_names_the_comments_it_settled(client, repo, app):
    """How a delivery arrived — mid-turn or on the next turn — is known only
    at the ack, and the comments it settled are named only before it. A window
    that is told one without the other cannot say how a comment went."""
    session_id, _snapshot_id, comment = await one_draft(client, repo)
    delivery = (await (await submit(client, session_id)).json())["delivery"]
    assert delivery["id"] in [d["delivery_id"] for d in await poll(client, PROC_A)]

    with app[EVENTS].subscribe() as events:
        acked = await client.post(
            f"/v1/deliveries/{delivery['id']}/ack",
            json={"process_id": PROC_A, "ok": True, "how": "steer"},
            headers=AUTH,
        )
        assert acked.status == 200
        published = updates(events)

    assert len(published) == 1
    payload = published[0]
    assert payload["delivery_id"] == delivery["id"]
    assert payload["state"] == "delivered"
    assert payload["how"] == "steer"
    assert payload["comment_ids"] == [comment]
    assert set(payload) >= {"route_how", "reason", "session_id"}


async def test_a_failed_ack_names_them_too(client, repo, app):
    """The same the other way: a comment that went nowhere is shown as such
    against the delivery that failed, with the reason it carried."""
    session_id, _snapshot_id, comment = await one_draft(client, repo)
    delivery = (await (await submit(client, session_id)).json())["delivery"]
    await poll(client, PROC_A)

    with app[EVENTS].subscribe() as events:
        await client.post(
            f"/v1/deliveries/{delivery['id']}/ack",
            json={"process_id": PROC_A, "ok": False, "reason": "board busy"},
            headers=AUTH,
        )
        published = updates(events)

    assert [p["comment_ids"] for p in published] == [[comment]]
    assert published[0]["state"] == "undelivered"
    assert published[0]["reason"] == "board busy"
