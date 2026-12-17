"""Behaviour of the broker's SQLite data layer."""

from __future__ import annotations

import sqlite3
import threading

import pytest
from conftest import make_session, make_snapshot

from hermes_review_broker.store import (
    ROUTE_ABANDON_SECONDS,
    SCHEMA_VERSION,
    Store,
)


def _user_version(path) -> int:
    db = sqlite3.connect(str(path))
    try:
        return db.execute("PRAGMA user_version").fetchone()[0]
    finally:
        db.close()


def test_new_database_is_stamped_with_the_schema_version(tmp_path, clock):
    path = tmp_path / "fresh.db"

    store = Store(path, now=clock)
    store.close()

    assert _user_version(path) == SCHEMA_VERSION == 6


def test_reopening_a_stamped_database_works(tmp_path, clock):
    path = tmp_path / "again.db"
    first = Store(path, now=clock)
    first.upsert_session(make_session("sess-a"))
    first.close()

    second = Store(path, now=clock)
    try:
        assert second.get_session("sess-a") is not None
        assert _user_version(path) == SCHEMA_VERSION
    finally:
        second.close()


def test_database_from_an_older_schema_is_refused_by_name(tmp_path, clock):
    path = tmp_path / "stale.db"
    db = sqlite3.connect(str(path))
    db.execute("CREATE TABLE deliveries (id TEXT PRIMARY KEY, state TEXT)")
    db.execute("PRAGMA user_version = 0")
    db.commit()
    db.close()

    with pytest.raises(RuntimeError) as err:
        Store(path, now=clock)

    message = str(err.value)
    assert str(path) in message
    assert "schema version 0" in message
    assert "delete it" in message


def test_database_without_the_routing_columns_is_refused_by_name(tmp_path, clock):
    """The deliveries table grew two columns, so a file stamped with the
    version before them must be refused rather than half-read."""
    path = tmp_path / "preroute.db"
    db = sqlite3.connect(str(path))
    db.execute(
        """
        CREATE TABLE deliveries (
            rid        INTEGER PRIMARY KEY AUTOINCREMENT,
            id         TEXT UNIQUE,
            session_id TEXT NOT NULL,
            kind       TEXT NOT NULL,
            content    TEXT NOT NULL,
            state      TEXT NOT NULL DEFAULT 'queued',
            created_at REAL NOT NULL
        )
        """
    )
    db.execute("PRAGMA user_version = 1")
    db.commit()
    db.close()

    with pytest.raises(RuntimeError) as err:
        Store(path, now=clock)

    message = str(err.value)
    assert str(path) in message
    assert "schema version 1" in message
    assert "delete it" in message


def test_snapshot_seq_increments_per_session(store, clock):
    store.upsert_session(make_session("sess-a"))
    store.upsert_session(make_session("sess-b"))

    first = store.add_snapshot("sess-a", make_snapshot(created_at=clock.now))
    second = store.add_snapshot("sess-a", make_snapshot(created_at=clock.now + 1))
    other = store.add_snapshot("sess-b", make_snapshot(created_at=clock.now + 2))

    assert first.seq == 1
    assert second.seq == 2
    assert other.seq == 1


def test_snapshot_keeps_the_file_cap_and_the_real_count(store, clock):
    """A capped file list says so, and an uncapped one counts itself."""
    store.upsert_session(make_session("sess-a"))
    files = [{"status": "M", "path": "a.py"}, {"status": "M", "path": "b.py"}]

    whole = store.add_snapshot(
        "sess-a", make_snapshot(created_at=clock.now, files=files)
    )
    capped = store.add_snapshot(
        "sess-a",
        make_snapshot(
            created_at=clock.now + 1, files=files, truncated=True, total_files=9123
        ),
    )

    assert (whole.truncated, whole.total_files) == (False, 2)
    assert (capped.truncated, capped.total_files) == (True, 9123)
    assert store.get_snapshot(capped.id).total_files == 9123


def test_sidebar_hides_sessions_without_changes(store, clock):
    store.upsert_session(make_session("sess-empty"))
    store.upsert_session(make_session("sess-changed"))
    store.add_snapshot("sess-empty", make_snapshot(created_at=clock.now, files=[]))
    store.add_snapshot("sess-changed", make_snapshot(created_at=clock.now))

    tree = store.sidebar_tree()

    listed = {s.session_id for repo in tree for s in repo.sessions}
    assert listed == {"sess-changed"}


def test_overlap_flag(store, clock):
    t = clock.now
    store.upsert_session(make_session("sess-a"))
    store.upsert_session(make_session("sess-b"))
    store.upsert_session(make_session("sess-c"))
    store.upsert_session(make_session("sess-d", repo_root="/home/b/other"))
    store.upsert_session(make_session("sess-e"))

    # A and B touch the same file at overlapping times.
    store.add_snapshot("sess-a", make_snapshot(created_at=t))
    store.add_snapshot("sess-a", make_snapshot(created_at=t + 100))
    store.add_snapshot("sess-b", make_snapshot(created_at=t + 50))
    # C shares the repo but at a disjoint time and on a different file.
    store.add_snapshot(
        "sess-c",
        make_snapshot(
            created_at=t + 10_000, files=[{"status": "M", "path": "src/c.py"}]
        ),
    )
    # D changes the same file name but lives in another repo.
    store.add_snapshot("sess-d", make_snapshot(created_at=t + 50))
    # E changes the very same file in the same repo, long after A and B stopped.
    store.add_snapshot("sess-e", make_snapshot(created_at=t + 10_000))

    by_session = {
        s.session_id: s for repo in store.sidebar_tree() for s in repo.sessions
    }

    assert by_session["sess-a"].snapshots[0].overlap_with == ["sess-b"]
    assert by_session["sess-b"].snapshots[0].overlap_with == ["sess-a"]
    assert by_session["sess-c"].snapshots[0].overlap_with == []
    assert by_session["sess-d"].snapshots[0].overlap_with == []
    assert by_session["sess-e"].snapshots[0].overlap_with == []


def test_mark_outdated_uses_predicate(store, clock):
    store.upsert_session(make_session("sess-a"))
    snap = store.add_snapshot("sess-a", make_snapshot(created_at=clock.now))
    stale = store.create_thread(
        snapshot_id=snap.id,
        path="src/a.py",
        side="snapshot",
        start_line=40,
        end_line=44,
        anchor_text="def a():\n    return 1\n",
        context_before="",
        context_after="",
        body="this is wrong",
    )
    fresh = store.create_thread(
        snapshot_id=snap.id,
        path="src/b.py",
        side="snapshot",
        start_line=1,
        end_line=2,
        anchor_text="x = 1\n",
        context_before="",
        context_after="",
        body="also look here",
    )
    done = store.create_thread(
        snapshot_id=snap.id,
        path="src/a.py",
        side="snapshot",
        start_line=40,
        end_line=44,
        anchor_text="def a():\n    return 1\n",
        context_before="",
        context_after="",
        body="already handled",
    )
    store.set_thread_status(done.id, "resolved")

    changed = store.mark_outdated("sess-a", lambda th: th.path == "src/a.py")

    assert changed == [stale.id]
    by_id = {th.id: th for th in store.threads_for_session("sess-a", status=None)}
    assert by_id[stale.id].status == "outdated"
    assert by_id[fresh.id].status == "open"
    assert by_id[done.id].status == "resolved"


def test_outdated_thread_keeps_its_anchor(store, clock):
    store.upsert_session(make_session("sess-a"))
    snap = store.add_snapshot("sess-a", make_snapshot(created_at=clock.now))
    thread = store.create_thread(
        snapshot_id=snap.id,
        path="src/a.py",
        side="snapshot",
        start_line=40,
        end_line=41,
        anchor_text="def a():\n    return 1\n",
        context_before="# header\n",
        context_after="# footer\n",
        body="rename me",
    )

    # A later snapshot renames the file away; the thread goes stale but keeps
    # the quoted code so the delivery can still show it.
    store.add_snapshot(
        "sess-a",
        make_snapshot(
            created_at=clock.now + 10,
            files=[{"status": "R", "path": "src/renamed.py", "old_path": "src/a.py"}],
        ),
    )
    store.mark_outdated("sess-a", lambda th: th.path == "src/a.py")

    (stale,) = store.threads_for_session("sess-a", status="outdated")
    assert stale.id == thread.id
    assert stale.anchor_text == "def a():\n    return 1\n"
    assert stale.context_before == "# header\n"
    assert stale.start_line == 40


def test_drafts_exclude_sent(store, clock):
    store.upsert_session(make_session("sess-a"))
    snap = store.add_snapshot("sess-a", make_snapshot(created_at=clock.now))
    thread = store.create_thread(
        snapshot_id=snap.id,
        path="src/a.py",
        side="snapshot",
        start_line=1,
        end_line=1,
        anchor_text="x = 1\n",
        context_before="",
        context_after="",
        body="first note",
    )
    sent = store.add_comment(thread.id, "reviewer", "send this now")
    kept = store.add_comment(thread.id, "reviewer", "hold this one")

    store.set_comment_state(sent.id, "queued")

    draft_ids = [c.id for c in store.drafts_for_session("sess-a")]
    assert sent.id not in draft_ids
    assert kept.id in draft_ids


def test_delivery_idempotent_ack(store, clock):
    store.upsert_session(make_session("sess-a", process_id="111-aaaaaaaa"))
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=None
    )

    first = store.ack_delivery(delivery.id, ok=True, reason=None, how="injected")
    second = store.ack_delivery(
        delivery.id, ok=False, reason="too late", how="kanban_comment"
    )

    assert first.ok is True
    assert second.ok is True
    assert second.how == "injected"
    assert second.reason is None
    assert [d.id for d in store.pending_deliveries("111-aaaaaaaa")] == []


def test_requeue_clears_a_failed_delivery_for_another_attempt(store, clock):
    """A delivery that failed on a kanban call is not finished: a retry has
    to find it queued, unclaimed and unrouted, with its comments waiting."""
    store.upsert_session(make_session("sess-a"))
    snap = store.add_snapshot("sess-a", make_snapshot(created_at=clock.now))
    thread = store.create_thread(
        snap.id, "src/foo.py", "snapshot", 1, 2, "code", "", "", "rename this"
    )
    comment_ids = [c.id for c in store.comments_for_thread(thread.id)]
    review = store.create_review("sess-a", "changes_requested", "s", comment_ids)
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=review.id
    )
    store.begin_route(delivery.id, clock.now)
    store.ack_delivery(delivery.id, ok=False, reason="kanban failed: timed out")
    for comment_id in comment_ids:
        store.set_comment_state(comment_id, "undelivered", "kanban failed: timed out")

    requeued = store.requeue_delivery(delivery.id, clock.now)

    assert requeued.state == "queued"
    assert requeued.routed_at is None
    assert requeued.ok is None
    assert requeued.reason is None
    assert [store.get_comment(c).state for c in comment_ids] == ["queued"] * len(
        comment_ids
    )
    assert store.begin_route(delivery.id, clock.now)


def test_requeue_refuses_a_delivery_that_did_not_fail(store, clock):
    store.upsert_session(make_session("sess-a"))
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=None
    )

    with pytest.raises(ValueError):
        store.requeue_delivery(delivery.id, clock.now)


def test_requeue_refuses_a_delivered_delivery(store, clock):
    """Requeueing a delivery that reached the board would run its side effect
    a second time — a second follow-up card for one review."""
    store.upsert_session(make_session("sess-a"))
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=None
    )
    store.begin_route(delivery.id, clock.now)
    store.ack_delivery(
        delivery.id, ok=True, reason="follow-up card t_2", how="kanban:followup:t_2"
    )

    with pytest.raises(ValueError, match="delivered"):
        store.requeue_delivery(delivery.id, clock.now)

    assert store.get_delivery(delivery.id).state == "delivered"


def test_requeue_takes_back_a_claim_nobody_finished(store, clock):
    """A route that was killed, or whose own bookkeeping failed, leaves the
    delivery queued with the right to act spent and no call named against it.
    Nobody is coming back for it, so a retry has to be able to take it — once
    it has been held long enough that no live route could still be in it."""
    store.upsert_session(make_session("sess-a"))
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=None
    )
    assert store.begin_route(delivery.id, clock.now)
    abandoned = store.get_delivery(delivery.id)
    assert (abandoned.state, abandoned.route_how) == ("queued", None)
    assert abandoned.routed_at is not None

    requeued = store.requeue_delivery(
        delivery.id, clock.advance(ROUTE_ABANDON_SECONDS)
    )

    assert requeued.state == "queued"
    assert requeued.routed_at is None
    assert store.begin_route(delivery.id, clock.now)


def test_requeue_refuses_a_claim_that_could_still_be_running(store, clock):
    """A claim held for a moment is not an abandoned one: it is byte for byte
    what a route looks like while its CLI call is in flight. Taking it would
    run that call a second time, so only the clock may release it."""
    store.upsert_session(make_session("sess-a"))
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=None
    )
    token = store.begin_route(delivery.id, clock.now)

    with pytest.raises(ValueError, match="still in progress"):
        store.requeue_delivery(delivery.id, clock.advance(ROUTE_ABANDON_SECONDS - 1))

    held = store.get_delivery(delivery.id)
    assert held.routed_at is not None
    assert store.begin_route(delivery.id, clock.now) is None
    store.record_route_how(delivery.id, "kanban:comment", token)
    assert store.get_delivery(delivery.id).route_how == "kanban:comment"


def test_a_route_that_lost_its_claim_cannot_stamp_or_clear_the_new_one(store, clock):
    """Once the age floor has released a claim and a second route has taken
    it, the first route is a ghost: whatever it reports has to land nowhere,
    or it would name its own call against someone else's claim — or hand that
    claim away to a third caller."""
    store.upsert_session(make_session("sess-a"))
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=None
    )
    stale = store.begin_route(delivery.id, clock.now)
    store.requeue_delivery(delivery.id, clock.advance(ROUTE_ABANDON_SECONDS))

    live = store.begin_route(delivery.id, clock.now)

    assert live is not None and live != stale
    assert store.record_route_how(delivery.id, "kanban:send-back", stale) is False
    assert store.clear_route(delivery.id, stale) is False
    holder = store.get_delivery(delivery.id)
    assert (holder.route_how, holder.routed_at) == (None, clock.now)

    assert store.record_route_how(delivery.id, "kanban:comment", live) is True
    assert store.get_delivery(delivery.id).route_how == "kanban:comment"


def test_requeue_refuses_a_queued_delivery_that_named_its_call(store, clock):
    """A delivery whose kanban call did run is not abandoned: requeueing it
    would put the same text on the card twice."""
    store.upsert_session(make_session("sess-a"))
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=None
    )
    token = store.begin_route(delivery.id, clock.now)
    store.record_route_how(delivery.id, "kanban:comment", token)

    with pytest.raises(ValueError, match="queued"):
        store.requeue_delivery(delivery.id, clock.advance(ROUTE_ABANDON_SECONDS))

    assert store.get_delivery(delivery.id).route_how == "kanban:comment"


def test_pending_follows_session_to_new_process(store, clock):
    store.upsert_session(make_session("sess-a", process_id="111-aaaaaaaa"))
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=None
    )
    assert [d.id for d in store.pending_deliveries("111-aaaaaaaa")] == [delivery.id]

    store.upsert_session(make_session("sess-a", process_id="222-bbbbbbbb"))

    assert store.pending_deliveries("111-aaaaaaaa") == []
    assert [d.id for d in store.pending_deliveries("222-bbbbbbbb")] == [delivery.id]


def test_review_requests_since_returns_requested_snapshots(store, clock):
    t = clock.now
    store.upsert_session(make_session("sess-a"))
    store.add_snapshot("sess-a", make_snapshot(created_at=t, review_requested=True))
    wanted = store.add_snapshot(
        "sess-a",
        make_snapshot(
            created_at=t + 100,
            review_requested=True,
            note="please look at the parser",
            paths=["src/a.py"],
        ),
    )
    store.add_snapshot("sess-a", make_snapshot(created_at=t + 200))

    requests = store.review_requests_since(t + 50)

    assert [r["snapshot_id"] for r in requests] == [wanted.id]
    (req,) = requests
    assert req["session_id"] == "sess-a"
    assert req["seq"] == wanted.seq
    assert req["repo_root"] == "/home/b/repo"
    assert req["paths"] == ["src/a.py"]
    assert req["files"] == [{"status": "M", "path": "src/a.py"}]
    assert req["created_at"] == t + 100


def test_session_liveness(store, clock):
    store.upsert_session(make_session("sess-live", process_id="111-aaaaaaaa"))
    store.upsert_session(make_session("sess-gone", process_id="111-aaaaaaaa"))
    store.upsert_session(
        make_session("sess-card", kind="kanban", task_id="t_1", card_status="done")
    )
    for sid in ("sess-live", "sess-gone", "sess-card"):
        store.add_snapshot(sid, make_snapshot(created_at=clock.now))

    store.mark_process_seen("111-aaaaaaaa", ["sess-live"], clock.now + 100)
    clock.advance(130)

    by_session = {
        s.session_id: s for repo in store.sidebar_tree() for s in repo.sessions
    }
    assert by_session["sess-live"].liveness == "live"
    assert by_session["sess-gone"].liveness == "detached"
    assert by_session["sess-card"].liveness == "done"


def test_review_collects_its_comments(store, clock):
    store.upsert_session(make_session("sess-a"))
    snap = store.add_snapshot("sess-a", make_snapshot(created_at=clock.now))
    thread = store.create_thread(
        snapshot_id=snap.id,
        path="src/a.py",
        side="snapshot",
        start_line=1,
        end_line=1,
        anchor_text="x = 1\n",
        context_before="",
        context_after="",
        body="first note",
    )
    (draft,) = store.drafts_for_session("sess-a")

    review = store.create_review(
        "sess-a", "changes_requested", "two small things", [draft.id]
    )

    assert review.verdict == "changes_requested"
    assert review.summary == "two small things"
    assert review.comment_ids == [draft.id]
    assert thread.id == draft.thread_id


def test_edit_and_delete_comment(store, clock):
    store.upsert_session(make_session("sess-a"))
    snap = store.add_snapshot("sess-a", make_snapshot(created_at=clock.now))
    thread = store.create_thread(
        snapshot_id=snap.id,
        path="src/a.py",
        side="snapshot",
        start_line=1,
        end_line=1,
        anchor_text="x = 1\n",
        context_before="",
        context_after="",
        body="first note",
    )
    extra = store.add_comment(thread.id, "reviewer", "typo here")

    edited = store.edit_comment(extra.id, "typo in the loop bound")
    assert edited.body == "typo in the loop bound"

    store.delete_comment(extra.id)
    assert extra.id not in [c.id for c in store.drafts_for_session("sess-a")]


def _open_thread(store, snapshot_id, *, path="src/a.py", line=1, body="first note"):
    return store.create_thread(
        snapshot_id=snapshot_id,
        path=path,
        side="snapshot",
        start_line=line,
        end_line=line,
        anchor_text="x = 1\n",
        context_before="",
        context_after="",
        body=body,
    )


def test_undelivered_comment_is_draft_again(store, clock):
    store.upsert_session(make_session("sess-a"))
    snap = store.add_snapshot("sess-a", make_snapshot(created_at=clock.now))
    thread = _open_thread(store, snap.id)
    failed = store.add_comment(thread.id, "reviewer", "this one did not get through")
    in_flight = store.add_comment(thread.id, "reviewer", "this one is on its way")

    store.set_comment_state(failed.id, "undelivered", "nothing was listening")
    store.set_comment_state(in_flight.id, "queued")

    draft_ids = [c.id for c in store.drafts_for_session("sess-a")]
    assert failed.id in draft_ids
    assert in_flight.id not in draft_ids


def test_claimed_comments_are_put_back_as_they_were(store, clock):
    """A claim that is given up again hands each comment back the state it
    had, so a draft is a draft and a comment that went nowhere still says
    so rather than looking like one the user never sent."""
    store.upsert_session(make_session("sess-a"))
    snap = store.add_snapshot("sess-a", make_snapshot(created_at=clock.now))
    thread = _open_thread(store, snap.id)
    draft = store.add_comment(thread.id, "reviewer", "a fresh note")
    failed = store.add_comment(thread.id, "reviewer", "one that went nowhere")
    store.set_comment_state(failed.id, "undelivered", "nothing was listening")

    claimed, prior = store.claim_drafts_with_prior("sess-a")
    assert {c.state for c in claimed} == {"queued"}
    assert prior[draft.id] == "draft"
    assert prior[failed.id] == "undelivered"

    store.restore_comment_states(prior)
    assert store.get_comment(draft.id).state == "draft"
    assert store.get_comment(failed.id).state == "undelivered"
    assert [c.id for c in store.drafts_for_session("sess-a")] == [
        c.id for c in claimed
    ]


def test_review_requests_page_past_a_shared_timestamp(store, clock):
    t = clock.now
    store.upsert_session(make_session("sess-a"))
    first = store.add_snapshot(
        "sess-a", make_snapshot(created_at=t + 10, review_requested=True)
    )
    second = store.add_snapshot(
        "sess-a", make_snapshot(created_at=t + 10, review_requested=True)
    )

    both = store.review_requests_since(t)
    assert [r["snapshot_id"] for r in both] == [first.id, second.id]

    rest = store.review_requests_since(t + 10, after_id=first.id)
    assert [r["snapshot_id"] for r in rest] == [second.id]
    assert store.review_requests_since(t + 10, after_id=second.id) == []


def test_delivery_for_an_unknown_session_is_refused(store, clock):
    store.upsert_session(make_session("sess-a"))

    with pytest.raises(sqlite3.IntegrityError):
        store.enqueue_delivery("sess-typo", "review text", kind="review")

    assert store.pending_deliveries("111-aaaaaaaa") == []


def test_comment_id_is_never_reused_after_a_delete(store, clock):
    store.upsert_session(make_session("sess-a"))
    snap = store.add_snapshot("sess-a", make_snapshot(created_at=clock.now))
    thread = _open_thread(store, snap.id)
    store.add_comment(thread.id, "reviewer", "second")
    last = store.add_comment(thread.id, "reviewer", "third")

    store.delete_comment(last.id)
    replacement = store.add_comment(thread.id, "reviewer", "a different point")

    assert replacement.id != last.id
    assert store.get_comment(last.id) is None


def test_claim_hands_a_delivery_out_once(store, clock):
    store.upsert_session(make_session("sess-a", process_id="111-aaaaaaaa"))
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=None
    )

    first = store.claim_deliveries("111-aaaaaaaa", now=clock.now)
    second = store.claim_deliveries("111-aaaaaaaa", now=clock.now)

    assert [d.id for d in first] == [delivery.id]
    assert second == []
    assert [d.id for d in store.pending_deliveries("111-aaaaaaaa")] == [delivery.id]


def test_release_claims_puts_a_delivery_straight_back_on_the_queue(store, clock):
    """A claim given up is claimable again now, not after the lease runs out."""
    store.upsert_session(make_session("sess-a", process_id="111-aaaaaaaa"))
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=None
    )
    (claimed,) = store.claim_deliveries("111-aaaaaaaa", now=clock.now, lease=60.0)

    released = store.release_claims([claimed.id], "111-aaaaaaaa")

    assert released == 1
    again = store.claim_deliveries("111-aaaaaaaa", now=clock.now + 1)
    assert [d.id for d in again] == [delivery.id]


def test_release_claims_only_touches_this_holders_queued_rows(store, clock):
    """Another holder's claim, and a settled delivery, are left alone."""
    store.upsert_session(make_session("sess-a", process_id="111-aaaaaaaa"))
    held = store.enqueue_delivery("sess-a", "one", kind="review", review_id=None)
    settled = store.enqueue_delivery("sess-a", "two", kind="review", review_id=None)
    store.claim_deliveries("111-aaaaaaaa", now=clock.now, lease=60.0)
    store.ack_delivery(settled.id, ok=True, reason=None, how="injected")

    assert store.release_claims([held.id, settled.id], "222-bbbbbbbb") == 0
    assert store.claim_deliveries("111-aaaaaaaa", now=clock.now + 1) == []

    assert store.release_claims([held.id, settled.id], "111-aaaaaaaa") == 1
    assert store.get_delivery(settled.id).state == "delivered"
    back = store.claim_deliveries("111-aaaaaaaa", now=clock.now + 2)
    assert [d.id for d in back] == [held.id]


def test_release_claims_of_nothing_is_not_a_write(store):
    assert store.release_claims([], "111-aaaaaaaa") == 0


def test_claim_lease_outlives_a_process_handover(store, clock):
    store.upsert_session(make_session("sess-a", process_id="111-aaaaaaaa"))
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=None
    )
    store.claim_deliveries("111-aaaaaaaa", now=clock.now, lease=60.0)

    store.upsert_session(make_session("sess-a", process_id="222-bbbbbbbb"))

    assert store.claim_deliveries("222-bbbbbbbb", now=clock.now + 30) == []
    taken = store.claim_deliveries("222-bbbbbbbb", now=clock.now + 61)
    assert [d.id for d in taken] == [delivery.id]
    assert store.claim_deliveries("222-bbbbbbbb", now=clock.now + 62) == []


def test_acked_delivery_is_never_claimed_again(store, clock):
    store.upsert_session(make_session("sess-a", process_id="111-aaaaaaaa"))
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=None
    )
    (claimed,) = store.claim_deliveries("111-aaaaaaaa", now=clock.now)
    store.ack_delivery(claimed.id, ok=True, reason=None, how="injected")

    assert store.claim_deliveries("111-aaaaaaaa", now=clock.now + 1_000) == []
    assert store.get_delivery(delivery.id).state == "delivered"


def test_rebind_task_deliveries_moves_queue_to_next_worker(store, clock):
    """A kanban card's queued deliveries follow the card, not the worker that
    happened to be running when the user submitted the review."""
    store.upsert_session(
        make_session("sess-1", kind="kanban", task_id="t_1", process_id="111-aaaaaaaa")
    )
    delivery = store.enqueue_delivery("sess-1", "review text", "review")
    store.upsert_session(
        make_session("sess-2", kind="kanban", task_id="t_1", process_id="222-bbbbbbbb")
    )

    moved = store.rebind_task_deliveries("t_1", "sess-2", now=clock.now)

    assert moved == 1
    assert store.get_delivery(delivery.id).session_id == "sess-2"
    assert store.claim_deliveries("111-aaaaaaaa", now=clock.now) == []
    claimed = store.claim_deliveries("222-bbbbbbbb", now=clock.now)
    assert [d.id for d in claimed] == [delivery.id]
    # Exactly once: the lease is still held, so a second poll gets nothing.
    assert store.claim_deliveries("222-bbbbbbbb", now=clock.now) == []


def test_rebind_task_deliveries_leaves_a_live_claim_alone(store, clock):
    """A delivery the old worker is still holding stays with it: moving it
    would let both sessions inject the same text."""
    store.upsert_session(
        make_session("sess-1", kind="kanban", task_id="t_1", process_id="111-aaaaaaaa")
    )
    delivery = store.enqueue_delivery("sess-1", "review text", "review")
    store.claim_deliveries("111-aaaaaaaa", now=clock.now, lease=60.0)
    store.upsert_session(
        make_session("sess-2", kind="kanban", task_id="t_1", process_id="222-bbbbbbbb")
    )

    assert store.rebind_task_deliveries("t_1", "sess-2", now=clock.now + 30) == 0
    assert store.get_delivery(delivery.id).session_id == "sess-1"
    # Once the lease has run out the delivery follows the card as usual.
    assert store.rebind_task_deliveries("t_1", "sess-2", now=clock.now + 61) == 1
    assert store.get_delivery(delivery.id).session_id == "sess-2"


def test_stale_holder_cannot_ack_a_reclaimed_delivery(store, clock):
    """The process whose lease ran out does not get to report the outcome."""
    store.upsert_session(make_session("sess-a", process_id="111-aaaaaaaa"))
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=None
    )
    (claimed_by_a,) = store.claim_deliveries("111-aaaaaaaa", now=clock.now)

    # A stalls past its lease; the session moves on and B reclaims the row.
    store.upsert_session(make_session("sess-a", process_id="222-bbbbbbbb"))
    (claimed_by_b,) = store.claim_deliveries("222-bbbbbbbb", now=clock.now + 61)

    fenced = store.ack_delivery(
        claimed_by_a.id,
        ok=False,
        reason="gave up",
        how="process",
        claimed_by="111-aaaaaaaa",
    )

    assert fenced is None
    still = store.get_delivery(delivery.id)
    assert still.state == "queued"
    assert still.claimed_by == "222-bbbbbbbb"
    assert still.reason is None

    acked = store.ack_delivery(
        claimed_by_b.id, ok=True, how="injected", claimed_by="222-bbbbbbbb"
    )

    assert acked is not None
    assert acked.state == "delivered"


def test_ack_without_a_claim_token_still_wins(store, clock):
    """The kanban paths ack a delivery they never claimed; that must still land."""
    store.upsert_session(make_session("sess-a", process_id="111-aaaaaaaa"))
    delivery = store.enqueue_delivery(
        "sess-a", "review text", kind="review", review_id=None
    )
    store.claim_deliveries("111-aaaaaaaa", now=clock.now)

    acked = store.ack_delivery(delivery.id, ok=True, reason=None, how="kanban_comment")

    assert acked.state == "delivered"
    assert acked.how == "kanban_comment"


def test_concurrent_writers_and_readers_all_land(store, clock):
    store.upsert_session(make_session("sess-a"))
    snap = store.add_snapshot("sess-a", make_snapshot(created_at=clock.now))
    writers, per_writer = 8, 50
    failures: list[BaseException] = []

    def work(worker: int) -> None:
        try:
            for i in range(per_writer):
                thread = _open_thread(
                    store,
                    snap.id,
                    path=f"src/w{worker}.py",
                    line=i + 1,
                    body=f"note {worker}-{i}",
                )
                store.add_comment(thread.id, "reviewer", "and another thing")
                store.threads_for_session("sess-a")
                store.drafts_for_session("sess-a")
        except BaseException as exc:  # noqa: BLE001 - reported on the main thread
            failures.append(exc)

    pool = [threading.Thread(target=work, args=(n,)) for n in range(writers)]
    for t in pool:
        t.start()
    for t in pool:
        t.join()

    assert failures == []
    assert len(store.threads_for_session("sess-a")) == writers * per_writer
    assert len(store.drafts_for_session("sess-a")) == writers * per_writer * 2


def _one_open_thread(store, clock, path: str = "src/a.py"):
    store.upsert_session(make_session("sess-a"))
    snap = store.add_snapshot("sess-a", make_snapshot(created_at=clock.now))
    return store.create_thread(
        snapshot_id=snap.id,
        path=path,
        side="snapshot",
        start_line=1,
        end_line=1,
        anchor_text="x = 1\n",
        context_before="",
        context_after="",
        body="look at this",
    )


def test_mark_outdated_leaves_the_store_usable_while_its_predicate_runs(
    store, clock
):
    """The predicate is a git subprocess per open thread, on the turn-end path.
    Run under the store's lock it stops every other caller in the process —
    every HTTP request and every plugin poll — for as long as git takes."""
    thread = _one_open_thread(store, clock)
    read: list[int] = []

    def changed(_thread) -> bool:
        reader = threading.Thread(
            target=lambda: read.append(len(store.threads_for_session("sess-a")))
        )
        reader.start()
        reader.join(timeout=5)
        return True

    marked = store.mark_outdated("sess-a", changed)

    assert read == [1], "another caller was blocked while the predicate ran"
    assert marked == [thread.id]


def test_mark_outdated_skips_a_thread_resolved_while_the_predicate_ran(
    store, clock
):
    """Letting the world move while the predicate runs means a thread may be
    resolved in between. The status is applied only to threads still open, and
    only those are reported, so nothing announces a change it did not make."""
    thread = _one_open_thread(store, clock)

    def changed(th) -> bool:
        resolver = threading.Thread(
            target=lambda: store.set_thread_status(th.id, "resolved")
        )
        resolver.start()
        resolver.join(timeout=5)
        return True

    marked = store.mark_outdated("sess-a", changed)

    assert marked == []
    assert store.get_thread(thread.id).status == "resolved"
