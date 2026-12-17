"""The plugin-facing half of the HTTP API.

Every test here speaks the wire a Hermes plugin process speaks: it registers a
session, posts a snapshot, long-polls for deliveries, acks them, and reads or
answers threads. The store underneath is a real one on a temp file, so the
claim and ack fencing these routes depend on is exercised, not mocked.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import os
import secrets
import stat
import threading
import time
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from conftest import make_session, make_snapshot

from hermes_review_broker import gitread
from hermes_review_broker.__main__ import ensure_token, prepare_home
from hermes_review_broker.api import SERVER_OPTIONS, make_app, wake
from hermes_review_broker.router import Router
from hermes_review_broker.store import SessionIn

TOKEN = "f" * 64
AUTH = {"Authorization": f"Bearer {TOKEN}"}

PROC_A = "111-aaaaaaaa"
PROC_B = "222-bbbbbbbb"


class FakeKanban:
    """A kanban CLI that records calls instead of running anything."""

    def __init__(self, status: str = "running") -> None:
        self.status = status
        self.calls: list[tuple[str, ...]] = []

    def show(self, task_id: str) -> dict[str, Any]:
        self.calls.append(("show", task_id))
        return {"id": task_id, "status": self.status, "title": "a card"}

    def send_back(self, task_id: str, reason: str) -> None:
        self.calls.append(("send_back", task_id, reason))

    def complete(self, task_id: str, summary: str) -> None:
        self.calls.append(("complete", task_id, summary))

    def create_followup(self, parent: dict[str, Any], body: str) -> str:
        self.calls.append(("create_followup", parent["id"], body))
        return "t_new"

    def comment(self, task_id: str, text: str) -> None:
        self.calls.append(("comment", task_id, text))


@pytest.fixture
def kanban() -> FakeKanban:
    return FakeKanban()


@pytest.fixture
def app(store, kanban, clock):
    router = Router(store, kanban, now=clock)
    return make_app(store, router, gitread, TOKEN, now=clock)


@pytest.fixture
async def client(aiohttp_client, app):
    # Served exactly as the service serves it, cancellation included.
    return await aiohttp_client(app, server_kwargs=dict(SERVER_OPTIONS))


async def register(client, **overrides) -> str:
    """Register a session over the wire and return its id."""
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


async def poll(client, process_id: str, wait: float = 0) -> list[dict[str, Any]]:
    resp = await client.get(
        f"/v1/processes/{process_id}/deliveries", params={"wait": str(wait)},
        headers=AUTH,
    )
    assert resp.status == 200, await resp.text()
    return await resp.json()


# -- auth ------------------------------------------------------------------


async def test_missing_or_wrong_token_401(client):
    for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": TOKEN}):
        resp = await client.get("/v1/sessions/sess-a/threads", headers=headers)
        assert resp.status == 401
        assert await resp.read() == b""


async def test_token_is_compared_in_constant_time(client, monkeypatch):
    """The token check does not short-circuit on the first differing byte."""
    calls: list[tuple[Any, Any]] = []
    real = hmac.compare_digest

    def recording(a: Any, b: Any) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr("hermes_review_broker.api.hmac.compare_digest", recording)
    resp = await client.get("/v1/sessions/sess-a/threads", headers=AUTH)

    assert resp.status == 200, await resp.text()
    assert calls, "the bearer header was not compared with hmac.compare_digest"
    # On bytes: compare_digest on str refuses anything outside ASCII.
    assert all(isinstance(a, bytes) and isinstance(b, bytes) for a, b in calls)


async def test_non_ascii_token_header_is_401_not_500(client):
    """A header the comparison cannot encode is a refusal, not a crash."""
    resp = await client.get(
        "/v1/sessions/sess-a/threads",
        headers={"Authorization": "Bearer caf\N{LATIN SMALL LETTER E WITH ACUTE}"},
    )
    assert resp.status == 401
    assert await resp.read() == b""


async def test_unknown_path_without_token_is_401_not_404(client):
    """Auth answers before routing: an unknown path leaks no route table."""
    resp = await client.get("/v1/nope")
    assert resp.status == 401


async def test_router_refusals_carry_the_error_shape(client):
    """aiohttp's own 404 and 405 come back as ``{"error": ...}`` JSON."""
    missing = await client.get("/v1/nope", headers=AUTH)
    assert missing.status == 404
    assert missing.content_type == "application/json"
    assert (await missing.json())["error"]

    wrong_method = await client.delete("/v1/sessions", headers=AUTH)
    assert wrong_method.status == 405
    assert wrong_method.content_type == "application/json"
    assert (await wrong_method.json())["error"]


# -- snapshots -------------------------------------------------------------


async def test_snapshot_marks_previous_threads_outdated(client, store, repo):
    """A comment on a line a later snapshot rewrites goes ``outdated``."""
    first = repo.write_tree({"a.py": "one\ntwo\nthree\n"})
    second = repo.write_tree({"a.py": "one\nCHANGED\nthree\n"})
    session_id = await register(client, repo_root=str(repo.path))

    snap = await post_snapshot(client, session_id, tree=first)
    store.create_thread(
        snap["id"], "a.py", "snapshot", 2, 2, "two", "one", "three", "why two?"
    )
    await post_snapshot(client, session_id, tree=second)

    resp = await client.get(
        f"/v1/sessions/{session_id}/threads", params={"status": "all"}, headers=AUTH
    )
    assert resp.status == 200
    threads = await resp.json()
    assert [t["status"] for t in threads] == ["outdated"]
    assert threads[0]["comments"][0]["body"] == "why two?"


# -- long-poll -------------------------------------------------------------


async def test_longpoll_returns_on_enqueue(client, store, app):
    session_id = await register(client)
    poller = asyncio.ensure_future(poll(client, PROC_A, wait=10))
    await asyncio.sleep(0.1)
    assert not poller.done()

    delivery = store.enqueue_delivery(session_id, "review text", "review")
    wake(app, PROC_A)

    started = time.monotonic()
    got = await asyncio.wait_for(poller, timeout=2)
    assert time.monotonic() - started < 1
    assert got == [
        {
            "delivery_id": delivery.id,
            "session_id": session_id,
            "content": "review text",
        }
    ]


async def _settles(done: Any, timeout: float = 1.0) -> bool:
    """Let the loop run until ``done()`` holds, or give up and say so."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if done():
            return True
        await asyncio.sleep(0.005)
    return done()


async def test_a_poll_whose_client_vanishes_does_not_strand_its_claim(
    client, store, monkeypatch
):
    """A connection that drops mid-poll gives the rows back, not a 60 s lease.

    The claim and the disconnect are sequenced with events rather than with
    sleeps: the poll is held inside the claim until the client is gone.
    """
    session_id = await register(client)
    delivery = store.enqueue_delivery(session_id, "review text", "review")

    claimed = threading.Event()
    proceed = threading.Event()
    real_claim = store.claim_deliveries

    def claim_then_wait(*args: Any, **kwargs: Any) -> Any:
        rows = real_claim(*args, **kwargs)
        if rows:
            claimed.set()
            proceed.wait(5)
        return rows

    monkeypatch.setattr(store, "claim_deliveries", claim_then_wait)

    server = client.server.handler
    established = set(server.connections)
    url = client.make_url(f"/v1/processes/{PROC_A}/deliveries")
    async with aiohttp.ClientSession() as vanishing:
        parked = asyncio.ensure_future(
            vanishing.get(url, params={"wait": "10"}, headers=AUTH)
        )
        loop = asyncio.get_running_loop()
        assert await loop.run_in_executor(None, claimed.wait, 5), "never claimed"
        polling = set(server.connections) - established
        assert polling, "the poll is not on a connection of its own"
        parked.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await parked

    # Held inside the claim until the broker has seen that socket go, so the
    # poll resumes into a disconnect rather than racing one.
    assert await _settles(lambda: not polling & set(server.connections)), (
        "the broker never noticed the client leave"
    )
    proceed.set()
    monkeypatch.setattr(store, "claim_deliveries", real_claim)

    assert await _settles(lambda: store.get_delivery(delivery.id).claimed_by is None)

    assert [d["delivery_id"] for d in await poll(client, PROC_A, wait=0)] == [
        delivery.id
    ]


async def test_a_second_poll_does_not_swallow_the_first_ones_wakeup(
    client, store, app, monkeypatch
):
    """Two polls for one process both wake; the claim decides who gets the row.

    The one that was already parked when the wake arrived must not be left
    waiting out its whole timeout because a later poll arrived in between.
    """
    session_id = await register(client)

    inside = threading.Event()
    gate = threading.Event()
    real_claim = store.claim_deliveries
    first_claim = True

    def hold_the_first_claim(*args: Any, **kwargs: Any) -> Any:
        nonlocal first_claim
        rows = real_claim(*args, **kwargs)
        if first_claim:
            first_claim = False
            inside.set()
            gate.wait(5)
        return rows

    monkeypatch.setattr(store, "claim_deliveries", hold_the_first_claim)

    # Parked: registered as a waiter, held inside its own first claim.
    early = asyncio.ensure_future(poll(client, PROC_A, wait=5))
    loop = asyncio.get_running_loop()
    assert await loop.run_in_executor(None, inside.wait, 5), "the poll never claimed"

    delivery = store.enqueue_delivery(session_id, "review text", "review")
    wake(app, PROC_A)

    # A second poll arrives after that wake and takes the row.
    assert [d["delivery_id"] for d in await poll(client, PROC_A, wait=0)] == [
        delivery.id
    ]

    gate.set()
    started = time.monotonic()
    assert await asyncio.wait_for(early, timeout=2) == []
    assert time.monotonic() - started < 1, "the first poll waited its timeout out"


async def test_longpoll_times_out_empty(client):
    await register(client)
    started = time.monotonic()
    assert await poll(client, PROC_A, wait=1) == []
    assert time.monotonic() - started >= 1


# -- acks ------------------------------------------------------------------


async def test_ack_twice_is_noop(client, store):
    session_id = await register(client)
    delivery = store.enqueue_delivery(session_id, "review text", "review")
    assert len(await poll(client, PROC_A, wait=0)) == 1

    body = {"process_id": PROC_A, "ok": True, "reason": None, "how": "steer"}
    first = await client.post(
        f"/v1/deliveries/{delivery.id}/ack", json=body, headers=AUTH
    )
    assert first.status == 200
    assert (await first.json())["applied"] is True

    second = await client.post(
        f"/v1/deliveries/{delivery.id}/ack",
        json={**body, "ok": False, "how": "next-turn"},
        headers=AUTH,
    )
    assert second.status == 200
    assert (await second.json())["applied"] is False

    stored = store.get_delivery(delivery.id)
    assert (stored.state, stored.ok, stored.how) == ("delivered", True, "steer")


async def test_ack_by_a_process_that_does_not_hold_the_claim_is_fenced(client, store):
    session_id = await register(client)
    delivery = store.enqueue_delivery(session_id, "review text", "review")
    assert len(await poll(client, PROC_A, wait=0)) == 1

    resp = await client.post(
        f"/v1/deliveries/{delivery.id}/ack",
        json={"process_id": PROC_B, "ok": True, "how": "steer"},
        headers=AUTH,
    )
    assert resp.status == 200
    assert (await resp.json())["applied"] is False
    assert store.get_delivery(delivery.id).state == "queued"


async def test_ack_unknown_delivery_404(client):
    resp = await client.post(
        "/v1/deliveries/D-nope/ack",
        json={"process_id": PROC_A, "ok": True, "how": "steer"},
        headers=AUTH,
    )
    assert resp.status == 404
    assert "error" in await resp.json()


# -- resume and rebind -----------------------------------------------------


async def test_resumed_session_gets_queue_once(client, store):
    """``hermes --resume``: the new process gets the queue, exactly once."""
    session_id = await register(client, process_id=PROC_A)
    delivery = store.enqueue_delivery(session_id, "review text", "review")

    await register(client, process_id=PROC_B)  # same session, new process

    handed = await poll(client, PROC_B, wait=0)
    assert [d["delivery_id"] for d in handed] == [delivery.id]
    # Neither a second poll by the new owner nor one by the dead process may
    # hand the same text out again.
    assert await poll(client, PROC_B, wait=0) == []
    assert await poll(client, PROC_A, wait=0) == []


async def test_kanban_session_registration_rebinds_queue(client, store):
    first = await register(
        client, session_id="sess-worker-1", kind="kanban", task_id="t_card",
        process_id=PROC_A,
    )
    delivery = store.enqueue_delivery(first, "review text", "review")

    # The run ends, the card is retried, a new worker session registers.
    await register(
        client, session_id="sess-worker-2", kind="kanban", task_id="t_card",
        process_id=PROC_B,
    )

    handed = await poll(client, PROC_B, wait=0)
    assert [d["delivery_id"] for d in handed] == [delivery.id]
    assert handed[0]["session_id"] == "sess-worker-2"


async def test_registration_wakes_a_waiting_poller(client, store, app):
    first = await register(
        client, session_id="sess-worker-1", kind="kanban", task_id="t_card",
        process_id=PROC_A,
    )
    store.enqueue_delivery(first, "review text", "review")

    poller = asyncio.ensure_future(poll(client, PROC_B, wait=10))
    await asyncio.sleep(0.1)
    await register(
        client, session_id="sess-worker-2", kind="kanban", task_id="t_card",
        process_id=PROC_B,
    )
    got = await asyncio.wait_for(poller, timeout=2)
    assert [d["content"] for d in got] == ["review text"]


# -- heartbeat and replies -------------------------------------------------


async def test_heartbeat_keeps_the_session_live(client, store, clock):
    session_id = await register(client)
    clock.advance(600)
    assert store._liveness(store.get_session(session_id), clock.now) != "live"

    resp = await client.post(
        f"/v1/processes/{PROC_A}/heartbeat",
        json={"session_ids": [session_id]},
        headers=AUTH,
    )
    assert resp.status == 200
    assert await resp.json() == {}
    assert store._liveness(store.get_session(session_id), clock.now) == "live"


async def test_reply_posts_a_hermes_comment_and_can_resolve(client, store, repo):
    session_id = await register(client, repo_root=str(repo.path))
    snap = store.add_snapshot(session_id, make_snapshot(created_at=1_000_000.0))
    thread = store.create_thread(
        snap.id, "a.py", "snapshot", 1, 1, "one", "", "", "why?"
    )

    resp = await client.post(
        f"/v1/threads/{thread.id}/replies",
        json={"body": "fixed it", "resolve": True},
        headers=AUTH,
    )
    assert resp.status == 200
    comment = await resp.json()
    assert comment["author"] == "hermes"
    assert comment["body"] == "fixed it"
    assert store.get_thread(thread.id).status == "resolved"


async def test_reply_to_unknown_thread_404(client):
    resp = await client.post(
        "/v1/threads/T-nope/replies", json={"body": "hi"}, headers=AUTH
    )
    assert resp.status == 404
    assert "error" in await resp.json()


async def test_snapshot_for_unknown_session_404(client):
    resp = await client.post(
        "/v1/sessions/sess-nope/snapshots", json={"tree": "tree0"}, headers=AUTH
    )
    assert resp.status == 404


# -- the service entry point ----------------------------------------------


def test_token_file_mode_0600(tmp_path):
    """The token is the only secret here: nobody else on the box may read it."""
    home = tmp_path / "vscode-review"
    prepare_home(home)
    token = ensure_token(home)

    token_file = home / "token"
    if os.name != "nt":
        # Windows reports no POSIX modes; its profile directory's ACL is the guard.
        assert stat.S_IMODE(token_file.stat().st_mode) & 0o777 == 0o600
        assert stat.S_IMODE(home.stat().st_mode) & 0o777 == 0o700
    assert len(token) == 64
    bytes.fromhex(token)  # 32 random bytes, hex encoded
    assert token_file.read_text().strip() == token
    # Created once and never rotated behind the plugin's back.
    assert ensure_token(home) == token


def test_two_starts_racing_for_the_token_agree_on_one(tmp_path, monkeypatch):
    """Two services starting at once must not fight over the first token.

    Both are made to generate before either writes, so both try to create
    the file: the loser has to end up with the winner's token, in full, and
    neither may fall over.
    """
    home = tmp_path / "vscode-review"
    prepare_home(home)

    ready = threading.Barrier(2)
    real_token_hex = secrets.token_hex

    def generate_together(size: int) -> str:
        token = real_token_hex(size)
        ready.wait(5)
        return token

    monkeypatch.setattr(
        "hermes_review_broker.__main__.secrets.token_hex", generate_together
    )

    got: list[str] = []
    failed: list[BaseException] = []

    def start() -> None:
        try:
            got.append(ensure_token(home))
        except BaseException as exc:  # noqa: BLE001 - the test is what it raised
            failed.append(exc)

    starting = [threading.Thread(target=start) for _ in range(2)]
    for thread in starting:
        thread.start()
    for thread in starting:
        thread.join(10)

    assert not failed, failed
    assert len(got) == 2
    assert got[0] == got[1]
    assert (home / "token").read_text().strip() == got[0]
    if os.name != "nt":
        # Windows reports no POSIX modes; its profile directory's ACL is the guard.
        assert stat.S_IMODE((home / "token").stat().st_mode) & 0o777 == 0o600
    assert sorted(p.name for p in home.iterdir()) == ["token"]


def _refuse_chmod(self: Path, mode: int, **kwargs: Any) -> None:
    raise PermissionError(f"chmod {oct(mode)} refused")


def test_prepare_home_survives_a_refused_chmod_on_windows(tmp_path, monkeypatch):
    home = tmp_path / "vscode-review"
    monkeypatch.setattr(Path, "chmod", _refuse_chmod)
    monkeypatch.setattr(os, "name", "nt")

    assert prepare_home(home) == home

    assert home.is_dir()


def test_prepare_home_refused_chmod_on_posix_is_an_error(tmp_path, monkeypatch):
    home = tmp_path / "vscode-review"
    monkeypatch.setattr(Path, "chmod", _refuse_chmod)
    monkeypatch.setattr(os, "name", "posix")

    with pytest.raises(PermissionError):
        prepare_home(home)


async def test_snapshot_without_a_tree_400(client):
    session_id = await register(client)
    resp = await client.post(
        f"/v1/sessions/{session_id}/snapshots", json={"files": []}, headers=AUTH
    )
    assert resp.status == 400
    assert "error" in await resp.json()
