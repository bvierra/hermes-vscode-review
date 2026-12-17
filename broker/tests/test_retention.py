"""Retention: a session and everything under it stop existing eventually.

The plugin deletes the hidden refs its snapshots were written against once
they are old enough, so the git objects behind an old snapshot go away. The
broker keeps the rows, so without a purge the sidebar goes on offering
snapshots whose content git can no longer produce — and the error a window
gets for one of them has to say that, not that the file was never there.
"""

from __future__ import annotations

import pytest
from conftest import make_session, make_snapshot
from test_api import AUTH, TOKEN, FakeKanban
from test_api_ext import (  # noqa: F401 - app/client/kanban are fixtures
    app,
    client,
    kanban,
    with_repo,
)

from hermes_review_broker import gitread
from hermes_review_broker.api import EVENTS, SERVER_OPTIONS, make_app
from hermes_review_broker.router import Router

DAY = 86400.0


def a_session_with_everything(store, clock, session_id: str) -> dict[str, str]:
    """A session carrying one of each row the purge has to take with it."""
    store.upsert_session(make_session(session_id))
    snapshot = store.add_snapshot(session_id, make_snapshot(created_at=clock.now))
    thread = store.create_thread(
        snapshot_id=snapshot.id,
        path="src/a.py",
        side="snapshot",
        start_line=1,
        end_line=1,
        anchor_text="x = 1\n",
        context_before="",
        context_after="",
        body="look at this",
    )
    comment = store.comments_for_thread(thread.id)[0]
    # Sent, as a review's comments are: an unsent draft holds its session
    # back from retention, which is a case of its own below.
    store.claim_drafts(session_id)
    review = store.create_review(session_id, "changes_requested", "a few", [comment.id])
    delivery = store.enqueue_delivery(
        session_id, "the review text", kind="review", review_id=review.id
    )
    return {
        "snapshot": snapshot.id,
        "thread": thread.id,
        "comment": comment.id,
        "review": review.id,
        "delivery": delivery.id,
    }


def test_purge_takes_an_expired_session_and_everything_under_it(store, clock):
    old = a_session_with_everything(store, clock, "sess-old")
    clock.advance(31 * DAY)
    fresh = a_session_with_everything(store, clock, "sess-new")

    assert store.purge_expired_sessions(clock.now, 30) == ["sess-old"]

    assert store.get_session("sess-old") is None
    assert store.get_snapshot(old["snapshot"]) is None
    assert store.get_thread(old["thread"]) is None
    assert store.get_comment(old["comment"]) is None
    assert store.get_review(old["review"]) is None
    assert store.get_delivery(old["delivery"]) is None

    assert store.get_session("sess-new") is not None
    assert store.get_snapshot(fresh["snapshot"]) is not None
    assert store.get_delivery(fresh["delivery"]) is not None


def test_a_session_still_posting_snapshots_is_not_expired(store, clock):
    """Last activity, not age: a long-running session whose process has been
    quiet about presence is still working if its snapshots are recent."""
    store.upsert_session(make_session("sess-a"))
    clock.advance(40 * DAY)
    store.add_snapshot("sess-a", make_snapshot(created_at=clock.now))

    assert store.purge_expired_sessions(clock.now, 30) == []
    assert store.get_session("sess-a") is not None


def test_a_session_holding_an_unsent_draft_is_never_purged(store, clock):
    """A comment typed and not sent is work nobody else has a copy of. A
    session is idle for retention's purposes only once everything on it has
    gone somewhere; until then the window goes on offering the draft."""
    store.upsert_session(make_session("sess-draft"))
    snapshot = store.add_snapshot("sess-draft", make_snapshot(created_at=clock.now))
    store.create_thread(
        snapshot_id=snapshot.id,
        path="src/a.py",
        side="snapshot",
        start_line=1,
        end_line=1,
        anchor_text="x = 1\n",
        context_before="",
        context_after="",
        body="I never got round to sending this",
    )
    clock.advance(400 * DAY)

    assert store.purge_expired_sessions(clock.now, 30) == []
    assert store.get_session("sess-draft") is not None

    # Once it has been sent, the session is ordinary again.
    store.claim_drafts("sess-draft")
    clock.advance(31 * DAY)
    assert store.purge_expired_sessions(clock.now, 30) == ["sess-draft"]
    assert store.get_session("sess-draft") is None


def test_retention_can_be_turned_off(store, clock):
    a_session_with_everything(store, clock, "sess-old")
    clock.advance(400 * DAY)

    assert store.purge_expired_sessions(clock.now, 0) == []
    assert store.get_session("sess-old") is not None


@pytest.fixture
def purging_app(store, clock):
    router = Router(store, FakeKanban(), now=clock)
    return make_app(
        store, router, gitread, TOKEN, now=clock, retention_days=30
    )


async def test_the_broker_purges_when_it_starts(
    aiohttp_client, store, clock, purging_app
):
    """Nothing else in the broker ever runs on a timer, so a purge that only
    happened on the interval would never happen at all on a machine whose
    broker is restarted more often than once a day."""
    a_session_with_everything(store, clock, "sess-old")
    clock.advance(31 * DAY)

    client = await aiohttp_client(purging_app, server_kwargs=dict(SERVER_OPTIONS))
    resp = await client.get("/v1/tree", headers=AUTH)

    assert resp.status == 200
    assert await resp.json() == []
    assert store.get_session("sess-old") is None


async def test_a_purge_that_removed_a_session_tells_the_windows(
    aiohttp_client, store, clock, purging_app
):
    """An open window keeps its own copy of the tree and patches it from
    events. A purge it is never told about leaves it offering sessions that
    are gone until something else makes it re-read; `resync` is the cue."""
    a_session_with_everything(store, clock, "sess-old")
    clock.advance(31 * DAY)

    with purging_app[EVENTS].subscribe() as events:
        await aiohttp_client(purging_app, server_kwargs=dict(SERVER_OPTIONS))
        published = [e.type for e in iter(events.get_nowait, None)]

    assert "resync" in published


async def test_a_purge_of_nothing_says_nothing(
    aiohttp_client, store, clock, purging_app
):
    """Most rounds purge nothing. A resync on each of them would have every
    window re-reading the whole tree on a timer for no reason."""
    a_session_with_everything(store, clock, "sess-new")

    with purging_app[EVENTS].subscribe() as events:
        await aiohttp_client(purging_app, server_kwargs=dict(SERVER_OPTIONS))
        published = [e.type for e in iter(events.get_nowait, None)]

    assert published == []


async def test_a_purge_that_fails_does_not_stop_the_broker_starting(
    aiohttp_client, store, clock, purging_app, monkeypatch
):
    """The first purge runs during startup, and a raise there fails the app —
    under `Restart=on-failure` that is a restart loop, with the broker down
    for everybody because one old session could not be deleted."""

    def boom(*_args, **_kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(store, "purge_expired_sessions", boom)

    client = await aiohttp_client(purging_app, server_kwargs=dict(SERVER_OPTIONS))
    resp = await client.get("/v1/tree", headers=AUTH)

    assert resp.status == 200


def test_help_documents_the_retention_window(capsys):
    """Everything that changes where the broker keeps its data, or for how
    long, is named in one place."""
    from hermes_review_broker.__main__ import main

    with pytest.raises(SystemExit):
        main(["--help"])

    printed = capsys.readouterr().out
    assert "HERMES_REVIEW_RETENTION_DAYS" in printed
    assert "30" in printed
    assert "HERMES_REVIEW_HOME" in printed
    assert "HERMES_REVIEW_PORT" in printed


async def test_content_of_a_pruned_snapshot_says_it_is_gone(client, repo):
    """A tree the plugin's ref pruning let git collect reads, to cat-file,
    exactly like a file that was never in the snapshot. The user has to be able
    to tell "this is expired" from "you are looking at the wrong file"."""
    _, snapshot = await with_repo(client, repo, {"a.py": "one\n"})
    params = {"side": "snapshot", "path": "a.py"}
    live = await client.get(
        f"/v1/snapshots/{snapshot['id']}/content", params=params, headers=AUTH
    )
    assert live.status == 200
    assert await live.text() == "one\n"

    # What the plugin's retention does: nothing points at the tree any more.
    repo.git("read-tree", "--empty")
    repo.git(
        "-c", "gc.reflogExpire=now", "-c", "gc.reflogExpireUnreachable=now",
        "gc", "--prune=now",
    )

    gone = await client.get(
        f"/v1/snapshots/{snapshot['id']}/content", params=params, headers=AUTH
    )
    assert gone.status == 404
    assert (await gone.json())["error"] == (
        "snapshot content is no longer available (pruned)"
    )


async def test_a_file_absent_from_a_live_snapshot_still_says_that(client, repo):
    _, snapshot = await with_repo(client, repo, {"a.py": "one\n"})

    resp = await client.get(
        f"/v1/snapshots/{snapshot['id']}/content",
        params={"side": "snapshot", "path": "never.py"},
        headers=AUTH,
    )

    assert resp.status == 404
    assert (await resp.json())["error"] == "not in this snapshot: never.py"


def test_the_retention_window_comes_from_the_environment(monkeypatch):
    from hermes_review_broker.__main__ import _retention_days

    monkeypatch.delenv("HERMES_REVIEW_RETENTION_DAYS", raising=False)
    assert _retention_days() == 30

    monkeypatch.setenv("HERMES_REVIEW_RETENTION_DAYS", "7")
    assert _retention_days() == 7

    monkeypatch.setenv("HERMES_REVIEW_RETENTION_DAYS", "soon")
    with pytest.raises(SystemExit):
        _retention_days()
