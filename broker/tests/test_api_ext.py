"""The extension-facing half of the HTTP API.

Every test here speaks the wire VS Code speaks: it reads the sidebar tree and
file content, leaves threads and drafts, sends or submits them, retries a
failed delivery, and listens on the event socket. The store underneath is a
real one on a temp file and the content routes read a real git repo, so the
draft-only rules and the blob placeholders are exercised rather than mocked.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import Any

import aiohttp
import pytest
from conftest import make_session
from test_api import AUTH, PROC_A, TOKEN, FakeKanban

from hermes_review_broker import gitread
from hermes_review_broker.api import (
    EVENTS,
    SERVER_OPTIONS,
    _dispatch,
    _push_events,
    make_app,
)
from hermes_review_broker.router import Router
from hermes_review_broker.store import SessionIn


@pytest.fixture
def kanban() -> FakeKanban:
    return FakeKanban()


@pytest.fixture
def app(store, kanban, clock):
    router = Router(store, kanban, now=clock)
    return make_app(store, router, gitread, TOKEN, now=clock)


@pytest.fixture
async def client(aiohttp_client, app):
    return await aiohttp_client(app, server_kwargs=dict(SERVER_OPTIONS))


# -- helpers ---------------------------------------------------------------


async def register(client, **overrides) -> str:
    session = make_session(**overrides)
    payload = {
        field: getattr(session, field) for field in SessionIn.__dataclass_fields__
    }
    resp = await client.post("/v1/sessions", json=payload, headers=AUTH)
    assert resp.status == 200, await resp.text()
    return (await resp.json())["session_id"]


async def post_snapshot(client, session_id: str, **body) -> dict[str, Any]:
    payload = {"tree": "tree0", "ref_commit": "c0", "base": "base0", "files": []}
    payload.update(body)
    resp = await client.post(
        f"/v1/sessions/{session_id}/snapshots", json=payload, headers=AUTH
    )
    assert resp.status == 200, await resp.text()
    return await resp.json()


async def make_thread(client, snapshot_id: str, body: str = "fix this", **over):
    payload = {
        "snapshot_id": snapshot_id,
        "path": "a.txt",
        "side": "snapshot",
        "start_line": 1,
        "end_line": 1,
        "anchor_text": "hello",
        "context_before": "",
        "context_after": "",
        "body": body,
    }
    payload.update(over)
    resp = await client.post("/v1/threads", json=payload, headers=AUTH)
    assert resp.status == 200, await resp.text()
    return await resp.json()


async def wait_for(predicate, timeout: float = 2.0) -> None:
    """Give the server a moment to reach a state nothing reports back."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never came true")


def commit_of(repo, tree: str) -> str:
    return repo.git(
        "-c", "user.name=t", "-c", "user.email=t@e", "commit-tree", tree, "-m", "base"
    ).strip()


async def with_repo(client, repo, contents: dict[str, str | bytes], **over):
    """A registered session on a real repo, plus a snapshot of ``contents``.

    The snapshot names the files it holds, as the plugin's does: a thread may
    only be anchored on a path the snapshot actually carries.
    """
    base_tree = repo.write_tree({"a.txt": "base text\n"})
    base = commit_of(repo, base_tree)
    tree = repo.write_tree(contents)
    session_id = await register(client, repo_root=str(repo.path))
    payload = {"files": [{"status": "M", "path": p} for p in contents]}
    payload.update(over)
    snapshot = await post_snapshot(
        client, session_id, tree=tree, base=base, **payload
    )
    return session_id, snapshot


# -- auth ------------------------------------------------------------------


async def test_missing_or_wrong_token_401(client):
    for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": TOKEN}):
        resp = await client.get("/v1/tree", headers=headers)
        assert resp.status == 401
        assert await resp.read() == b""


# -- tree and review requests ----------------------------------------------


async def test_tree_lists_repos_sessions_and_snapshots(client):
    session_id = await register(client)
    await post_snapshot(client, session_id, files=[{"status": "M", "path": "a.txt"}])

    resp = await client.get("/v1/tree", headers=AUTH)
    assert resp.status == 200
    tree = await resp.json()
    assert [repo["repo_root"] for repo in tree] == ["/home/b/repo"]
    sessions = tree[0]["sessions"]
    assert sessions[0]["session_id"] == session_id
    assert [s["seq"] for s in sessions[0]["snapshots"]] == [1]


async def test_snapshot_records_truncated_and_total_files(client):
    session_id = await register(client)
    full = await post_snapshot(
        client, session_id, files=[{"status": "M", "path": "a.txt"}]
    )
    assert full["truncated"] is False
    assert full["total_files"] == 1

    capped = await post_snapshot(
        client,
        session_id,
        files=[{"status": "M", "path": "a.txt"}],
        truncated=True,
        total_files=4321,
    )
    assert capped["truncated"] is True
    assert capped["total_files"] == 4321


async def test_review_requests_since_pages_with_after_id(client, clock):
    session_id = await register(client)
    first = await post_snapshot(client, session_id, review_requested=True)
    clock.advance(5)
    second = await post_snapshot(client, session_id, review_requested=True)

    resp = await client.get("/v1/review-requests", params={"since": "0"}, headers=AUTH)
    assert resp.status == 200
    both = await resp.json()
    assert [r["snapshot_id"] for r in both] == [first["id"], second["id"]]
    assert set(both[0]) == {
        "snapshot_id", "session_id", "seq", "repo_root", "paths", "files",
        "created_at",
    }

    # The cursor is the pair: a request sharing the instant is not skipped.
    resp = await client.get(
        "/v1/review-requests",
        params={"since": str(first["created_at"]), "after_id": first["id"]},
        headers=AUTH,
    )
    assert [r["snapshot_id"] for r in await resp.json()] == [second["id"]]


async def test_review_requests_after_an_unknown_snapshot_404(client):
    resp = await client.get(
        "/v1/review-requests", params={"since": "0", "after_id": "S9"}, headers=AUTH
    )
    assert resp.status == 404
    assert "error" in await resp.json()


async def test_snapshot_publishes_the_agreed_review_requested_payload(client, app):
    session_id = await register(client)
    with app[EVENTS].subscribe() as events:
        snapshot = await post_snapshot(client, session_id, review_requested=True)
        seen = {}
        while (event := events.get_nowait()) is not None:
            seen[event.type] = event.payload
    assert seen["review.requested"] == {
        "snapshot_id": snapshot["id"],
        "session_id": session_id,
        "seq": 1,
        "repo_root": "/home/b/repo",
        "paths": None,
        "files": [],
        "created_at": snapshot["created_at"],
    }


# -- content ---------------------------------------------------------------


async def test_content_serves_both_sides_as_plain_text(client, repo):
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})

    resp = await client.get(
        f"/v1/snapshots/{snapshot['id']}/content",
        params={"side": "snapshot", "path": "a.txt"},
        headers=AUTH,
    )
    assert resp.status == 200
    assert resp.content_type == "text/plain"
    assert resp.charset == "utf-8"
    assert await resp.text() == "new text\n"

    resp = await client.get(
        f"/v1/snapshots/{snapshot['id']}/content",
        params={"side": "base", "path": "a.txt"},
        headers=AUTH,
    )
    assert await resp.text() == "base text\n"


async def test_content_binary_placeholder(client, repo):
    _, snapshot = await with_repo(client, repo, {"a.txt": b"\x89PNG\x00\x00binary"})
    resp = await client.get(
        f"/v1/snapshots/{snapshot['id']}/content",
        params={"side": "snapshot", "path": "a.txt"},
        headers=AUTH,
    )
    assert resp.status == 200
    assert await resp.text() == "(binary file)"


async def test_content_too_large_placeholder(client, repo):
    big = "x" * (gitread.MAX_TEXT_BYTES + 1)
    _, snapshot = await with_repo(client, repo, {"a.txt": big})
    resp = await client.get(
        f"/v1/snapshots/{snapshot['id']}/content",
        params={"side": "snapshot", "path": "a.txt"},
        headers=AUTH,
    )
    assert resp.status == 200
    assert (await resp.text()).startswith("(file too large to show:")


async def test_content_refusals(client, repo):
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    sid = snapshot["id"]

    unknown_path = await client.get(
        f"/v1/snapshots/{sid}/content",
        params={"side": "snapshot", "path": "nope.txt"},
        headers=AUTH,
    )
    assert unknown_path.status == 404
    assert "error" in await unknown_path.json()

    unknown_snapshot = await client.get(
        "/v1/snapshots/S99/content",
        params={"side": "snapshot", "path": "a.txt"},
        headers=AUTH,
    )
    assert unknown_snapshot.status == 404

    for params in (
        {"path": "a.txt"},
        {"side": "both", "path": "a.txt"},
        {"side": "snapshot"},
    ):
        resp = await client.get(
            f"/v1/snapshots/{sid}/content", params=params, headers=AUTH
        )
        assert resp.status == 400, params
        assert "error" in await resp.json()


# -- threads and drafts ----------------------------------------------------


async def test_new_thread_carries_one_draft_and_publishes(client, repo, app):
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    with app[EVENTS].subscribe() as events:
        thread = await make_thread(client, snapshot["id"])
        published = [e for e in iter(events.get_nowait, None)]

    assert thread["status"] == "open"
    assert [(c["author"], c["body"], c["state"]) for c in thread["comments"]] == [
        ("reviewer", "fix this", "draft")
    ]
    updates = [e for e in published if e.type == "thread.updated"]
    assert updates and updates[-1].payload["thread_id"] == thread["id"]
    assert updates[-1].payload["comments"][0]["body"] == "fix this"


async def test_thread_on_an_unknown_snapshot_404(client):
    resp = await client.post(
        "/v1/threads",
        json={
            "snapshot_id": "S99", "path": "a.txt", "side": "snapshot",
            "start_line": 1, "end_line": 1, "anchor_text": "", "body": "x",
        },
        headers=AUTH,
    )
    assert resp.status == 404


async def anchor_refusal(client, snapshot_id: str, **over):
    """Post a thread that should be refused, and hand back the response."""
    payload = {
        "snapshot_id": snapshot_id,
        "path": "a.txt",
        "side": "snapshot",
        "start_line": 1,
        "end_line": 1,
        "anchor_text": "hello",
        "body": "fix this",
    }
    payload.update(over)
    return await client.post("/v1/threads", json=payload, headers=AUTH)


async def test_thread_refuses_a_reversed_line_range(client, repo):
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    resp = await anchor_refusal(client, snapshot["id"], start_line=50, end_line=1)
    assert resp.status == 400
    assert "error" in await resp.json()


async def test_thread_refuses_a_line_before_the_first(client, repo):
    """Line numbers start at 1. A 0 is the extension having sent an index."""
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    for start in (0, -3):
        resp = await anchor_refusal(
            client, snapshot["id"], start_line=start, end_line=start
        )
        assert resp.status == 400, start
        assert "error" in await resp.json()


async def test_thread_refuses_a_path_the_snapshot_does_not_have(client, repo):
    """An anchor on a file the diff never touched quotes nothing at Hermes."""
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    for path in ("does/not/exist.py", ""):
        resp = await anchor_refusal(client, snapshot["id"], path=path)
        assert resp.status == 400, path
        assert "error" in await resp.json()


async def test_thread_on_the_base_side_takes_the_old_path(client, repo):
    """A renamed file is at its old path on the base side and only there."""
    _, snapshot = await with_repo(
        client,
        repo,
        {"b.txt": "new text\n"},
        files=[{"status": "R", "path": "b.txt", "old_path": "a.txt"}],
    )
    ok = await anchor_refusal(client, snapshot["id"], side="base", path="a.txt")
    assert ok.status == 200, await ok.text()

    refused = await anchor_refusal(
        client, snapshot["id"], side="snapshot", path="a.txt"
    )
    assert refused.status == 400


async def test_thread_refuses_an_empty_anchor_text(client, repo):
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    for anchor in ("", "   ", None):
        resp = await anchor_refusal(client, snapshot["id"], anchor_text=anchor)
        assert resp.status == 400, anchor
        assert "error" in await resp.json()


async def test_thread_refuses_an_unknown_side(client, repo):
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    resp = await anchor_refusal(client, snapshot["id"], side="left")
    assert resp.status == 400
    assert "error" in await resp.json()


async def test_thread_on_a_truncated_snapshot_takes_any_path(client, repo):
    """A capped file list is not the whole diff, so a path missing from it
    says nothing about whether the file is in the snapshot."""
    _, snapshot = await with_repo(
        client,
        repo,
        {"a.txt": "new text\n"},
        files=[{"status": "M", "path": "a.txt"}],
        truncated=True,
        total_files=9123,
    )
    resp = await anchor_refusal(client, snapshot["id"], path="far/down/z.py")
    assert resp.status == 200, await resp.text()


async def test_thread_on_a_path_the_review_request_nominated(client, repo):
    """Hermes may ask for a file outside the diff — "look at the caller too".
    The window opens it, so a comment on it is a comment on a file of this
    review, whatever the changed list says."""
    _, snapshot = await with_repo(
        client,
        repo,
        {"a.txt": "new text\n"},
        files=[{"status": "M", "path": "a.txt"}],
        paths=["notes/plan.md"],
    )
    resp = await anchor_refusal(client, snapshot["id"], path="notes/plan.md")
    assert resp.status == 200, await resp.text()


async def test_thread_on_an_unchanged_file_in_the_tree(client, repo):
    """A file this turn did not touch is still in the snapshot's tree, and a
    comment on it quotes real code at Hermes."""
    _, snapshot = await with_repo(
        client,
        repo,
        {"a.txt": "new text\n", "b.txt": "untouched\n"},
        files=[{"status": "M", "path": "a.txt"}],
    )
    resp = await anchor_refusal(client, snapshot["id"], path="b.txt")
    assert resp.status == 200, await resp.text()


async def test_thread_on_the_base_side_refuses_an_added_file(client, repo):
    """An added file has no base side: it is not in the base tree, and
    reading it there is a 404. The anchor may only name where it exists."""
    _, snapshot = await with_repo(
        client,
        repo,
        {"a.txt": "new text\n", "new.txt": "added\n"},
        files=[{"status": "A", "path": "new.txt"}],
    )
    refused = await anchor_refusal(
        client, snapshot["id"], side="base", path="new.txt"
    )
    assert refused.status == 400
    assert "error" in await refused.json()

    ok = await anchor_refusal(client, snapshot["id"], path="new.txt")
    assert ok.status == 200, await ok.text()


async def test_reply_draft_is_added_to_the_thread(client, repo):
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"])

    resp = await client.post(
        f"/v1/threads/{thread['id']}/comments", json={"body": "and this"},
        headers=AUTH,
    )
    assert resp.status == 200
    comment = await resp.json()
    assert (comment["author"], comment["state"]) == ("reviewer", "draft")

    threads = await (
        await client.get(
            f"/v1/sessions/{thread['session_id']}/threads",
            params={"status": "all"}, headers=AUTH,
        )
    ).json()
    assert [c["body"] for c in threads[0]["comments"]] == ["fix this", "and this"]


async def test_draft_can_be_edited_and_deleted(client, repo):
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"])
    draft = thread["comments"][0]["id"]

    edited = await client.patch(
        f"/v1/comments/{draft}", json={"body": "reworded"}, headers=AUTH
    )
    assert edited.status == 200
    assert (await edited.json())["body"] == "reworded"

    deleted = await client.delete(f"/v1/comments/{draft}", headers=AUTH)
    assert deleted.status == 200
    threads = await (
        await client.get(
            f"/v1/sessions/{thread['session_id']}/threads",
            params={"status": "all"}, headers=AUTH,
        )
    ).json()
    assert threads[0]["comments"] == []


async def test_edit_sent_comment_409(client, repo, store):
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"])
    sent = thread["comments"][0]["id"]
    store.set_comment_state(sent, "delivered")

    edit = await client.patch(
        f"/v1/comments/{sent}", json={"body": "too late"}, headers=AUTH
    )
    assert edit.status == 409
    assert "error" in await edit.json()

    delete = await client.delete(f"/v1/comments/{sent}", headers=AUTH)
    assert delete.status == 409
    assert store.get_comment(sent).body == "fix this"


async def test_resolve_and_reopen_set_the_thread_status(client, repo, app):
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"])

    with app[EVENTS].subscribe() as events:
        resolved = await client.post(
            f"/v1/threads/{thread['id']}/resolve", headers=AUTH
        )
        assert (await resolved.json())["status"] == "resolved"
        published = [e for e in iter(events.get_nowait, None)]
    assert published[-1].payload["status"] == "resolved"
    assert published[-1].payload["comments"]

    reopened = await client.post(f"/v1/threads/{thread['id']}/reopen", headers=AUTH)
    assert (await reopened.json())["status"] == "open"


# -- send now, reviews, retry ----------------------------------------------


async def poll(client, process_id: str) -> list[dict[str, Any]]:
    resp = await client.get(
        f"/v1/processes/{process_id}/deliveries", params={"wait": "0"}, headers=AUTH
    )
    assert resp.status == 200, await resp.text()
    return await resp.json()


async def test_send_now_queues_a_delivery_for_the_session(client, repo, store, app):
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"], body="rename this")
    draft = thread["comments"][0]["id"]

    with app[EVENTS].subscribe() as events:
        resp = await client.post(f"/v1/comments/{draft}/send-now", headers=AUTH)
        published = [e for e in iter(events.get_nowait, None)]
    assert resp.status == 200
    delivery = await resp.json()
    assert delivery["kind"] == "send_now"
    assert delivery["comment_id"] == draft
    assert "[VS Code comment · send now]" in delivery["content"]
    assert "rename this" in delivery["content"]
    assert store.get_comment(draft).state == "queued"

    updates = [e for e in published if e.type == "delivery.updated"]
    assert updates[-1].payload["delivery_id"] == delivery["id"]
    assert updates[-1].payload["comment_ids"] == [draft]
    # An ordinary queue for a live session: nothing was routed anywhere, and
    # the announcement has to be tellable apart from one that was.
    assert updates[-1].payload["route_how"] is None
    assert updates[-1].payload["routed_at"] is None

    handed = await poll(client, PROC_A)
    assert [d["delivery_id"] for d in handed] == [delivery["id"]]


async def test_a_send_back_says_so_in_the_announcement(client, repo, store, app, kanban):
    """A comment on a card in review goes to the board as a send-back and
    still reads as queued. The window has to be able to say which it was, so
    the routing outcome travels with the event."""
    kanban.status = "review"
    base = commit_of(repo, repo.write_tree({"a.txt": "base text\n"}))
    tree = repo.write_tree({"a.txt": "new text\n"})
    session_id = await register(
        client, repo_root=str(repo.path), kind="kanban", task_id="t_1"
    )
    snapshot = await post_snapshot(
        client,
        session_id,
        tree=tree,
        base=base,
        files=[{"status": "M", "path": "a.txt"}],
    )
    thread = await make_thread(client, snapshot["id"], body="rename this")
    draft = thread["comments"][0]["id"]

    with app[EVENTS].subscribe() as events:
        resp = await client.post(f"/v1/comments/{draft}/send-now", headers=AUTH)
        published = [e for e in iter(events.get_nowait, None)]
    assert resp.status == 200, await resp.text()

    assert [c[0] for c in kanban.calls] == ["show", "send_back"]
    payload = [e for e in published if e.type == "delivery.updated"][-1].payload
    assert payload["state"] == "queued"
    assert payload["route_how"] == "kanban:send-back"
    assert payload["routed_at"] is not None
    assert (await resp.json())["route_how"] == "kanban:send-back"


async def test_a_delivery_another_caller_is_routing_is_not_announced_as_queued(
    client, store, app, clock
):
    """While another caller holds the right to act the outcome is still being
    decided — a follow-up card may be in the making. The event carries the
    claim, so the window re-reads the delivery instead of showing it waiting
    like any other queued one."""
    await register(client)
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=None
    )
    assert store.begin_route(delivery.id, clock()) is not None

    with app[EVENTS].subscribe() as events:
        await _dispatch(app, delivery, [])
        published = [e for e in iter(events.get_nowait, None)]

    payload = [e for e in published if e.type == "delivery.updated"][-1].payload
    assert payload["state"] == "queued"
    assert payload["routed_at"] is not None
    assert payload["route_how"] is None


async def test_send_now_on_a_delivered_comment_409(client, repo, store):
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"])
    comment = thread["comments"][0]["id"]
    store.set_comment_state(comment, "delivered")

    resp = await client.post(f"/v1/comments/{comment}/send-now", headers=AUTH)
    assert resp.status == 409
    assert "error" in await resp.json()


async def test_send_now_on_an_unknown_comment_404(client):
    resp = await client.post("/v1/comments/C99/send-now", headers=AUTH)
    assert resp.status == 404


async def test_review_sends_only_drafts(client, repo, store):
    """Send now on A, keep B a draft: the review carries B, and A goes once."""
    session_id, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread_a = await make_thread(client, snapshot["id"], body="comment A")
    thread_b = await make_thread(client, snapshot["id"], body="comment B")
    comment_a = thread_a["comments"][0]["id"]
    comment_b = thread_b["comments"][0]["id"]

    sent = await client.post(f"/v1/comments/{comment_a}/send-now", headers=AUTH)
    assert sent.status == 200

    resp = await client.post(
        f"/v1/sessions/{session_id}/reviews",
        json={"verdict": "changes_requested", "summary": "a few things"},
        headers=AUTH,
    )
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    content = body["delivery"]["content"]
    assert "comment B" in content
    assert "comment A" not in content
    assert "verdict: changes requested" in content
    assert "a few things" in content
    assert body["review"]["comment_ids"] == [comment_b]
    assert store.get_comment(comment_b).state == "queued"

    # A is queued exactly once, under its own send-now delivery.
    for_a = [
        d for d in store.pending_deliveries("111-aaaaaaaa") if d.comment_id == comment_a
    ]
    assert len(for_a) == 1


# -- two windows, or one double click --------------------------------------

#: How many times a race test repeats. Once proves nothing about a race: a
#: handler that takes the comments in two steps loses it on most runs, so the
#: loop is what makes the test fail reliably rather than sometimes.
RACE_ROUNDS = 10


async def submit(
    client,
    session_id: str,
    verdict: str = "changes_requested",
    summary: str = "a few things",
):
    return await client.post(
        f"/v1/sessions/{session_id}/reviews",
        json={"verdict": verdict, "summary": summary},
        headers=AUTH,
    )


def deliveries_carrying(store, text: str) -> list[Any]:
    """Every queued delivery whose message quotes this comment."""
    return [d for d in store.pending_deliveries(PROC_A) if text in d.content]


async def test_two_submits_at_once_send_the_comments_once(client, repo, store):
    """A double click on Submit review is two requests. Only one of them may
    take the drafts; the other has nothing left to send and says so."""
    session_id, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    for round_ in range(RACE_ROUNDS):
        body = f"round {round_}"
        thread = await make_thread(client, snapshot["id"], body=body)
        comment = thread["comments"][0]["id"]

        first, second = await asyncio.gather(
            submit(client, session_id), submit(client, session_id)
        )

        assert sorted((first.status, second.status)) == [200, 409]
        won = first if first.status == 200 else second
        assert (await won.json())["review"]["comment_ids"] == [comment]
        assert len(deliveries_carrying(store, body)) == 1
        assert store.get_comment(comment).state == "queued"


async def test_two_looks_good_submits_at_once_send_the_comments_once(
    client, repo, store
):
    """A verdict with no comments is still worth sending, so the submit that
    claimed nothing answers with a summary-only review rather than a refusal
    — but it must not carry the drafts the other one took."""
    session_id, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    for round_ in range(RACE_ROUNDS):
        body = f"round {round_}"
        thread = await make_thread(client, snapshot["id"], body=body)
        comment = thread["comments"][0]["id"]

        first, second = await asyncio.gather(
            submit(client, session_id, "looks_good"),
            submit(client, session_id, "looks_good"),
        )

        assert sorted((first.status, second.status)) == [200, 409]
        won = first if first.status == 200 else second
        assert (await won.json())["review"]["comment_ids"] == [comment]
        assert len(deliveries_carrying(store, body)) == 1
        assert store.get_comment(comment).state == "queued"


async def test_a_double_click_on_looks_good_completes_the_card_once(
    client, repo, store, kanban
):
    """A second Submit review that repeats a verdict and summary just sent,
    with nothing left to claim, is the same click arriving twice. Sending it
    again would tell the session twice and complete its card twice."""
    kanban.status = "review"
    base = commit_of(repo, repo.write_tree({"a.txt": "base text\n"}))
    tree = repo.write_tree({"a.txt": "new text\n"})
    session_id = await register(
        client, repo_root=str(repo.path), kind="kanban", task_id="t_1"
    )
    await post_snapshot(
        client,
        session_id,
        tree=tree,
        base=base,
        files=[{"status": "M", "path": "a.txt"}],
    )

    for round_ in range(RACE_ROUNDS):
        summary = f"round {round_}"
        first, second = await asyncio.gather(
            submit(client, session_id, "looks_good", summary),
            submit(client, session_id, "looks_good", summary),
        )

        assert sorted((first.status, second.status)) == [200, 409]
        refused = first if first.status == 409 else second
        assert (await refused.json())["error"] == "already submitted"
        completes = [c for c in kanban.calls if c[0] == "complete"]
        assert len(completes) == round_ + 1
        assert len([c for c in completes if summary in c[2]]) == 1


async def test_two_send_nows_at_once_queue_one_delivery(client, repo, store):
    """The same for one comment: two concurrent send-nows, one delivery."""
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    for round_ in range(RACE_ROUNDS):
        body = f"round {round_}"
        thread = await make_thread(client, snapshot["id"], body=body)
        comment = thread["comments"][0]["id"]
        send = f"/v1/comments/{comment}/send-now"

        first, second = await asyncio.gather(
            client.post(send, headers=AUTH), client.post(send, headers=AUTH)
        )

        assert sorted((first.status, second.status)) == [200, 409]
        for_comment = [
            d for d in store.pending_deliveries(PROC_A) if d.comment_id == comment
        ]
        assert len(for_comment) == 1
        assert store.get_comment(comment).state == "queued"


async def fail_the_delivery(client, delivery_id: str) -> None:
    """Hand the delivery out and ack it as having gone nowhere."""
    claimed = await poll(client, PROC_A)
    assert delivery_id in [d["delivery_id"] for d in claimed]
    acked = await client.post(
        f"/v1/deliveries/{delivery_id}/ack",
        json={"process_id": PROC_A, "ok": False, "reason": "board busy"},
        headers=AUTH,
    )
    assert acked.status == 200


async def test_send_now_on_an_undelivered_comment_reuses_its_delivery(
    client, repo, store
):
    """A send that failed left a delivery the user can retry. Sending again is
    that retry, not a second copy: two deliveries for one comment mean the
    session can be told the same thing twice, one click apart."""
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"], body="rename this")
    comment = thread["comments"][0]["id"]
    sent = await (
        await client.post(f"/v1/comments/{comment}/send-now", headers=AUTH)
    ).json()
    await fail_the_delivery(client, sent["id"])
    assert store.get_comment(comment).state == "undelivered"

    again = await client.post(f"/v1/comments/{comment}/send-now", headers=AUTH)
    assert again.status == 200, await again.text()
    assert (await again.json())["id"] == sent["id"]
    assert [d.id for d in store.deliveries_for_comment(comment)] == [sent["id"]]
    assert store.get_delivery(sent["id"]).state == "queued"
    assert store.get_comment(comment).state == "queued"
    assert [d["delivery_id"] for d in await poll(client, PROC_A)] == [sent["id"]]


async def test_a_review_takes_a_comment_whose_delivery_failed(client, repo, store):
    """The other half of unsent: a comment that went nowhere is the user's to
    submit again, in a review this time."""
    session_id, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"], body="rename this")
    comment = thread["comments"][0]["id"]
    sent = await (
        await client.post(f"/v1/comments/{comment}/send-now", headers=AUTH)
    ).json()
    await fail_the_delivery(client, sent["id"])

    resp = await submit(client, session_id)
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert body["review"]["comment_ids"] == [comment]
    assert "rename this" in body["delivery"]["content"]
    assert store.get_comment(comment).state == "queued"


def boom(*_args, **_kwargs):
    raise RuntimeError("disk full")


async def test_a_send_now_that_cannot_be_queued_leaves_the_comment_sendable(
    client, repo, store, monkeypatch
):
    """Taking the comment and queuing it are two writes. If the second never
    happens the first must not stand: a comment marked sent with nothing
    carrying it is unreachable from every route the user has."""
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"], body="rename this")
    comment = thread["comments"][0]["id"]

    monkeypatch.setattr(store, "enqueue_delivery", boom)
    resp = await client.post(f"/v1/comments/{comment}/send-now", headers=AUTH)
    assert resp.status == 500
    assert "error" in await resp.json()
    assert store.get_comment(comment).state == "draft"

    monkeypatch.undo()
    again = await client.post(f"/v1/comments/{comment}/send-now", headers=AUTH)
    assert again.status == 200, await again.text()
    assert store.get_comment(comment).state == "queued"


async def test_a_failed_send_that_cannot_be_requeued_stays_undelivered(
    client, repo, store, monkeypatch
):
    """The state put back is the one the comment had, not a guess: a comment
    whose delivery failed goes back to undelivered, not to draft."""
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"], body="rename this")
    comment = thread["comments"][0]["id"]
    sent = await (
        await client.post(f"/v1/comments/{comment}/send-now", headers=AUTH)
    ).json()
    await fail_the_delivery(client, sent["id"])

    monkeypatch.setattr(store, "requeue_delivery", boom)
    resp = await client.post(f"/v1/comments/{comment}/send-now", headers=AUTH)
    assert resp.status == 500
    assert store.get_comment(comment).state == "undelivered"


async def test_a_delivery_requeued_underneath_a_send_is_not_an_error(
    client, repo, store, monkeypatch
):
    """A retry of the same delivery arriving in between has already done what
    this send wanted. That is a refusal to repeat it, not a broken server."""
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"], body="rename this")
    comment = thread["comments"][0]["id"]
    sent = await (
        await client.post(f"/v1/comments/{comment}/send-now", headers=AUTH)
    ).json()
    await fail_the_delivery(client, sent["id"])

    def already(*_args, **_kwargs):
        raise ValueError(f"delivery {sent['id']} is queued, not undelivered")

    monkeypatch.setattr(store, "requeue_delivery", already)
    resp = await client.post(f"/v1/comments/{comment}/send-now", headers=AUTH)
    assert resp.status == 409
    assert (await resp.json())["error"] == (
        f"delivery {sent['id']} is queued, not undelivered"
    )


async def test_a_review_that_cannot_be_queued_leaves_the_comments_drafts(
    client, repo, store, monkeypatch
):
    """The same for a whole review: every comment it claimed is the user's
    again, and the next Submit review picks them all back up."""
    session_id, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"], body="rename this")
    comment = thread["comments"][0]["id"]

    monkeypatch.setattr(store, "enqueue_delivery", boom)
    resp = await submit(client, session_id)
    assert resp.status == 500
    assert "error" in await resp.json()
    assert store.get_comment(comment).state == "draft"
    assert [c.id for c in store.drafts_for_session(session_id)] == [comment]

    monkeypatch.undo()
    again = await submit(client, session_id)
    assert again.status == 200, await again.text()
    assert (await again.json())["review"]["comment_ids"] == [comment]


async def test_review_message_carries_the_whole_thread(client, repo, store):
    session_id, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"], body="first")
    store.add_comment(thread["id"], "hermes", "answered", "delivered")
    await client.post(
        f"/v1/threads/{thread['id']}/comments", json={"body": "still wrong"},
        headers=AUTH,
    )

    resp = await client.post(
        f"/v1/sessions/{session_id}/reviews",
        json={"verdict": "changes_requested", "summary": None},
        headers=AUTH,
    )
    content = (await resp.json())["delivery"]["content"]
    assert "Reviewer: first" in content
    assert "Hermes: answered" in content
    assert "Reviewer: still wrong" in content
    assert f"(snapshot #{snapshot['seq']})" in content


async def test_review_rejects_an_unknown_verdict_400(client):
    session_id = await register(client)
    resp = await client.post(
        f"/v1/sessions/{session_id}/reviews",
        json={"verdict": "lgtm", "summary": ""},
        headers=AUTH,
    )
    assert resp.status == 400
    assert "error" in await resp.json()


async def test_looks_good_with_no_drafts_carries_just_the_summary(client, repo):
    session_id, _ = await with_repo(client, repo, {"a.txt": "new text\n"})
    resp = await client.post(
        f"/v1/sessions/{session_id}/reviews",
        json={"verdict": "looks_good", "summary": "ship it"},
        headers=AUTH,
    )
    assert resp.status == 200
    content = (await resp.json())["delivery"]["content"]
    assert "verdict: looks good" in content
    assert "ship it" in content
    assert "1. thread" not in content


async def test_changes_requested_with_no_drafts_409(client, repo):
    session_id, _ = await with_repo(client, repo, {"a.txt": "new text\n"})
    resp = await client.post(
        f"/v1/sessions/{session_id}/reviews",
        json={"verdict": "changes_requested", "summary": "hmm"},
        headers=AUTH,
    )
    assert resp.status == 409
    assert "error" in await resp.json()


async def test_review_for_an_unknown_session_404(client):
    resp = await client.post(
        "/v1/sessions/nope/reviews",
        json={"verdict": "looks_good", "summary": ""},
        headers=AUTH,
    )
    assert resp.status == 404


async def test_retry_requeues_an_undelivered_delivery(client, repo, store, app):
    session_id, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"])
    draft = thread["comments"][0]["id"]
    sent = await (
        await client.post(f"/v1/comments/{draft}/send-now", headers=AUTH)
    ).json()

    claimed = await poll(client, PROC_A)
    assert [d["delivery_id"] for d in claimed] == [sent["id"]]
    acked = await client.post(
        f"/v1/deliveries/{sent['id']}/ack",
        json={"process_id": PROC_A, "ok": False, "reason": "board busy"},
        headers=AUTH,
    )
    assert acked.status == 200
    assert store.get_delivery(sent["id"]).state == "undelivered"
    assert store.get_comment(draft).state == "undelivered"

    with app[EVENTS].subscribe() as events:
        retry = await client.post(f"/v1/deliveries/{sent['id']}/retry", headers=AUTH)
        published = [e for e in iter(events.get_nowait, None)]
    assert retry.status == 200
    assert (await retry.json())["state"] == "queued"
    assert store.get_delivery(sent["id"]).reason is None
    assert store.get_comment(draft).state == "queued"
    assert [e.payload["delivery_id"] for e in published] == [sent["id"]]

    # And it is handed out again.
    assert [d["delivery_id"] for d in await poll(client, PROC_A)] == [sent["id"]]


async def test_retry_of_a_queued_delivery_409(client, repo):
    _, snapshot = await with_repo(client, repo, {"a.txt": "new text\n"})
    thread = await make_thread(client, snapshot["id"])
    draft = thread["comments"][0]["id"]
    sent = await (
        await client.post(f"/v1/comments/{draft}/send-now", headers=AUTH)
    ).json()

    resp = await client.post(f"/v1/deliveries/{sent['id']}/retry", headers=AUTH)
    assert resp.status == 409
    assert "error" in await resp.json()


async def test_retry_of_an_unknown_delivery_404(client):
    resp = await client.post("/v1/deliveries/D99/retry", headers=AUTH)
    assert resp.status == 404


# -- the event socket ------------------------------------------------------


async def test_ws_requires_the_token(client):
    """The socket is refused at the handshake, with the same 401 the routes
    give. Any other failure — a refused connection, a path typo — would mean
    the socket is broken for a different reason and must not pass as this."""
    with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
        await client.ws_connect("/v1/events")
    assert refused.value.status == 401


async def test_ws_receives_review_requested(client, app):
    session_id = await register(client)
    ws = await client.ws_connect("/v1/events", headers=AUTH)
    await ws.send_json({"type": "hello", "folders": ["/home/b/repo"]})
    await wait_for(lambda: app[EVENTS].subscriber_count == 1)

    snapshot = await post_snapshot(client, session_id, review_requested=True)

    seen: dict[str, Any] = {}
    while "review.requested" not in seen:
        message = await asyncio.wait_for(ws.receive_json(), timeout=2)
        seen[message["type"]] = message["data"]
    assert seen["snapshot.created"]["id"] == snapshot["id"]
    assert seen["review.requested"] == {
        "snapshot_id": snapshot["id"],
        "session_id": session_id,
        "seq": 1,
        "repo_root": "/home/b/repo",
        "paths": None,
        "files": [],
        "created_at": snapshot["created_at"],
    }
    await ws.close()


async def test_ws_says_when_the_window_missed_events(
    aiohttp_client, store, kanban, clock
):
    """A window that fell behind — a laptop asleep, a stalled socket — loses
    its oldest events. It is told so before the next one, because what it is
    showing is no longer what the broker holds and only a re-read fixes it."""
    app = make_app(
        store, Router(store, kanban, now=clock), gitread, TOKEN, now=clock, backlog=2
    )
    client = await aiohttp_client(app, server_kwargs=dict(SERVER_OPTIONS))
    ws = await client.ws_connect("/v1/events", headers=AUTH)
    await ws.send_json({"type": "hello", "folders": []})
    await wait_for(lambda: app[EVENTS].subscriber_count == 1)

    # Published in one go, so the socket never gets a turn to drain between
    # them and the backlog really does overflow.
    for i in range(10):
        app[EVENTS].publish("thread.updated", {"i": i})

    message = await asyncio.wait_for(ws.receive_json(), timeout=2)
    assert message["type"] == "resync"
    assert message["data"] == {"dropped": 8}
    # And then the events it did keep, newest kept first.
    following = await asyncio.wait_for(ws.receive_json(), timeout=2)
    assert following["type"] == "thread.updated"
    assert following["data"] == {"i": 8}
    await ws.close()


class QuietSubscription:
    """A reader that fell behind and now has nothing coming: the socket it
    reads from is silent, as a broker between turns is."""

    def __init__(self) -> None:
        self.dropped = 0

    async def get(self):
        await asyncio.sleep(3600)
        raise AssertionError("nothing was published")


class RecordingWS:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, message: dict[str, Any]) -> None:
        self.sent.append(message)


async def test_ws_says_the_window_is_stale_before_the_next_event(client):
    """What the window is showing stops being true the moment events are
    dropped, not when the next one happens along. A broker that goes quiet
    straight after — the end of a turn — must not leave it showing a guess
    until something else occurs."""
    subscription = QuietSubscription()
    ws = RecordingWS()
    pushing = asyncio.create_task(_push_events(ws, subscription))
    try:
        await asyncio.sleep(0)
        subscription.dropped = 4
        await wait_for(lambda: ws.sent, timeout=1.5)
    finally:
        pushing.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pushing

    assert ws.sent == [{"type": "resync", "data": {"dropped": 4}}]


async def test_ws_disconnect_leaks_no_subscription(client, app):
    ws = await client.ws_connect("/v1/events", headers=AUTH)
    await ws.send_json({"type": "hello", "folders": []})
    await wait_for(lambda: app[EVENTS].subscriber_count == 1)

    await ws.close()
    await wait_for(lambda: app[EVENTS].subscriber_count == 0)
