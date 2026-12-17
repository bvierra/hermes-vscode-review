"""Send now against a comment some other delivery is still carrying."""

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
from test_delivery_dedupe import one_draft


async def test_send_now_supersedes_the_failed_review_carrying_the_comment(
    client, repo, store
):
    """A review carries its comments through its review id, so a send-now that
    only looked for deliveries of its own kind saw nothing and queued a second
    carrier for a remark a failed review still held."""
    session_id, _snapshot_id, comment = await one_draft(client, repo)
    review = (await (await submit(client, session_id)).json())["delivery"]
    await fail_the_delivery(client, review["id"])

    sent = await client.post(f"/v1/comments/{comment}/send-now", headers=AUTH)
    assert sent.status == 200, await sent.text()
    sent_id = (await sent.json())["id"]

    failed = store.get_delivery(review["id"])
    assert failed.state == "superseded"
    assert failed.superseded_by == sent_id

    retry = await client.post(f"/v1/deliveries/{review['id']}/retry", headers=AUTH)
    assert retry.status == 409
    assert [d["delivery_id"] for d in await poll(client, PROC_A)] == [sent_id]


async def test_send_now_leaves_a_review_carrying_other_comments_retriable(
    client, repo, store
):
    """A send-now speaks for one comment. A failed review that also carries
    its siblings is the only thing that can still carry *them*, so taking it
    away to protect this one remark would kill their Retry: the button would
    answer 409 and name a delivery that does not hold them. Only a carrier
    that carries nothing beyond this comment is superseded."""
    session_id, snapshot_id, first = await one_draft(client, repo)
    second_thread = await make_thread(
        client, snapshot_id, body="and rename this one too", start_line=2, end_line=2
    )
    second = second_thread["comments"][0]["id"]

    review = (await (await submit(client, session_id)).json())["delivery"]
    assert set(store.delivery_comment_ids(store.get_delivery(review["id"]))) == {
        first,
        second,
    }
    await fail_the_delivery(client, review["id"])

    sent = await client.post(f"/v1/comments/{first}/send-now", headers=AUTH)
    assert sent.status == 200, await sent.text()
    sent_id = (await sent.json())["id"]

    # The review still carries the second comment, so it is still live.
    carrier = store.get_delivery(review["id"])
    assert carrier.state == "undelivered"
    assert carrier.superseded_by is None
    assert review["id"] in [
        d.id for d in store.live_carriers(session_id, [second])
    ]

    # And its Retry still works, and re-sends the second comment.
    retry = await client.post(f"/v1/deliveries/{review['id']}/retry", headers=AUTH)
    assert retry.status == 200, await retry.text()
    handed_out = await poll(client, PROC_A)
    assert sorted(d["delivery_id"] for d in handed_out) == sorted(
        [sent_id, review["id"]]
    )
    again = next(d for d in handed_out if d["delivery_id"] == review["id"])
    assert "and rename this one too" in str(again)
