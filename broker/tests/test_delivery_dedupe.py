"""One comment, one live carrier.

A send or a submit that failed leaves a delivery behind, still retriable. The
next send of the same comment is that retry, never a second carrier: two live
deliveries quoting one remark mean the session is told the same thing twice,
and — when the session is a card — acted on twice.
"""

from __future__ import annotations

from test_api import AUTH, PROC_A
from test_api_ext import (  # noqa: F401 - app/client/kanban are fixtures
    app,
    client,
    fail_the_delivery,
    kanban,
    make_thread,
    poll,
    submit,
    with_repo,
)


async def one_draft(client, repo) -> tuple[str, str, str]:
    """A session on a real repo with one unsent comment on it."""
    session_id, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"], body="rename this")
    return session_id, snapshot["id"], thread["comments"][0]["id"]


async def test_a_resubmit_supersedes_the_review_delivery_that_failed(
    client, repo, store
):
    """The comments of a failed review come back into the unsent pool, so the
    next submit bundles them into a new delivery. The failed one must stop
    carrying them: left retriable it is a second copy of the same review, and
    a second kanban action for it."""
    session_id, _snapshot_id, comment = await one_draft(client, repo)
    first = (await (await submit(client, session_id)).json())["delivery"]
    await fail_the_delivery(client, first["id"])
    assert store.get_comment(comment).state == "undelivered"

    second = (await (await submit(client, session_id)).json())["delivery"]
    assert second["id"] != first["id"]

    failed = store.get_delivery(first["id"])
    assert failed.state == "superseded"
    assert failed.superseded_by == second["id"]

    retry = await client.post(f"/v1/deliveries/{first['id']}/retry", headers=AUTH)
    assert retry.status == 409
    assert second["id"] in (await retry.json())["error"]

    # Exactly one delivery is handed to the session.
    assert [d["delivery_id"] for d in await poll(client, PROC_A)] == [second["id"]]


async def test_a_delivered_delivery_is_never_superseded(client, repo, store):
    """Superseding is for a carrier that could still go. One that already
    arrived is history, and rewriting it would lose what the session was
    told."""
    session_id, snapshot_id, comment = await one_draft(client, repo)
    first = (await (await submit(client, session_id)).json())["delivery"]
    claimed = await poll(client, PROC_A)
    assert first["id"] in [d["delivery_id"] for d in claimed]
    acked = await client.post(
        f"/v1/deliveries/{first['id']}/ack",
        json={"process_id": PROC_A, "ok": True, "how": "steer"},
        headers=AUTH,
    )
    assert acked.status == 200
    assert store.get_comment(comment).state == "delivered"

    await make_thread(client, snapshot_id, body="one more")
    second = (await (await submit(client, session_id)).json())["delivery"]

    assert second["id"] != first["id"]
    settled = store.get_delivery(first["id"])
    assert settled.state == "delivered"
    assert settled.superseded_by is None
