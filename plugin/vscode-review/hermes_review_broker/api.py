"""The broker's HTTP API, as the Hermes plugin processes speak it.

Everything here runs on one event loop, while the store holds a lock and talks
to SQLite: so every store and router call is handed to the default executor and
awaited, and no handler touches the database on the loop.

The delivery hand-out is a claim, not a read: a long-poll claims rows for a
lease, the plugin injects them and acks, and the ack is fenced on the claiming
process. A plugin that dies between the two loses nothing — the lease runs out
and the next poll claims the same rows again.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict
from typing import Any

from aiohttp import WSCloseCode, web

from . import __version__
from .events import DEFAULT_BACKLOG, EventHub
from .messages import ThreadForMessage, format_review, format_send_now
from .store import SessionIn, SnapshotIn, Store

__all__ = [
    "DEFAULT_RETENTION_DAYS",
    "MAX_WAIT_SECONDS",
    "HEALTH_PATH",
    "SERVER_OPTIONS",
    "SERVICE_NAME",
    "make_app",
    "request_shutdown",
    "serve",
    "wake",
]

#: How the app must be served, whoever serves it.
#:
#: ``handler_cancellation`` makes a client hanging up cancel the handler that
#: was serving it. The long-poll is why: it is the one request routinely
#: parked for half a minute doing nothing, and it is written to give its claim
#: back when it is cancelled. Pass these to ``run_app``, to an ``AppRunner``,
#: or to a test server — serving the app without them leaves a dropped
#: connection holding a lease.
SERVER_OPTIONS: dict[str, Any] = {"handler_cancellation": True}

#: The one route answered without the token: whoever is about to start a
#: broker has to be able to tell that one is already up, and which version.
HEALTH_PATH = "/v1/health"

#: What the health check calls this service, so a caller can tell it from
#: anything else that happens to hold the port.
SERVICE_NAME = "hermes-review-broker"

#: How long a shutdown waits for in-flight requests before it cuts them off.
SHUTDOWN_TIMEOUT_SECONDS = 5.0

#: The longest a long-poll may park a request, whatever the client asks for.
MAX_WAIT_SECONDS = 30.0

#: How long a claimed delivery stays off the queue before it is handed out again.
DELIVERY_LEASE_SECONDS = 60.0

_DEFAULT_WAIT_SECONDS = 25.0

#: How long a session with no activity is kept, with everything under it.
DEFAULT_RETENTION_DAYS = 30.0

#: How often retention runs while the broker is up.
PURGE_INTERVAL_SECONDS = 24 * 60 * 60.0


# --------------------------------------------------------------------------
# App keys
# --------------------------------------------------------------------------

STORE: web.AppKey[Store] = web.AppKey("store")
ROUTER: web.AppKey[Any] = web.AppKey("router")
GITREAD: web.AppKey[Any] = web.AppKey("gitread")
EVENTS: web.AppKey[EventHub] = web.AppKey("events")
NOW: web.AppKey[Callable[[], float]] = web.AppKey("now")
WAKEUPS: web.AppKey["Wakeups"] = web.AppKey("wakeups")
PRESENCE: web.AppKey["Presence"] = web.AppKey("presence")
SUBMITS: web.AppKey[dict[str, asyncio.Lock]] = web.AppKey("submits")
SHUTDOWN: web.AppKey[asyncio.Event] = web.AppKey("shutdown")
SOCKETS: web.AppKey[set[web.WebSocketResponse]] = web.AppKey("sockets")


# --------------------------------------------------------------------------
# Long-poll wakeups and process presence
# --------------------------------------------------------------------------


class Wakeups:
    """One event per poll that is parked for a process right now.

    An event only exists while its poll waits on it. A wake for a process
    with no waiter is dropped on purpose: whatever it was about is already in
    the database, so the next poll's claim finds it without being told.

    The event belongs to the poll, not to the process. A process may have two
    polls up at once — a restarted plugin whose old poll has not timed out
    yet, two tabs on one session — and a shared event lets the later one
    swallow the earlier one's wakeup by clearing it, parking a poll that had
    already been told to go and look for a whole timeout. Each poll waiting
    on its own event means a wake reaches every poll that was listening, and
    the claim, which is atomic, settles which of them actually gets the rows.
    """

    def __init__(self) -> None:
        self._waiters: dict[str, set[asyncio.Event]] = {}

    @contextlib.contextmanager
    def waiting(self, process_id: str) -> Iterator[asyncio.Event]:
        event = asyncio.Event()
        self._waiters.setdefault(process_id, set()).add(event)
        try:
            yield event
        finally:
            waiting = self._waiters[process_id]
            waiting.discard(event)
            if not waiting:
                del self._waiters[process_id]

    def set(self, process_id: str) -> None:
        for event in tuple(self._waiters.get(process_id, ())):
            event.set()


class Presence:
    """Which sessions each process is hosting, as it last told us.

    The store's liveness clock is stamped per session, and the plugin's poll
    names only the process. This map is what turns the one into the other. A
    session belongs to exactly one process: registering it under a new one —
    ``hermes --resume``, a retried kanban card — takes it off the old process,
    so a stale poll can never stamp itself back on to a session it lost.
    """

    def __init__(self) -> None:
        self._by_process: dict[str, set[str]] = {}
        self._owner: dict[str, str] = {}

    def bind(self, process_id: str, session_ids: list[str]) -> None:
        for session_id in session_ids:
            previous = self._owner.get(session_id)
            if previous is not None and previous != process_id:
                held = self._by_process.get(previous)
                if held is not None:
                    held.discard(session_id)
                    if not held:
                        del self._by_process[previous]
            self._owner[session_id] = process_id
            self._by_process.setdefault(process_id, set()).add(session_id)

    def sessions(self, process_id: str) -> list[str]:
        return sorted(self._by_process.get(process_id, ()))


def wake(app: web.Application, process_id: str | None) -> None:
    """Let a parked long-poll for ``process_id`` return now.

    Called after anything that puts work in a process's queue: an enqueue from
    an extension route, or a rebind that moves a card's deliveries on to the
    session a new process has just claimed.
    """
    if process_id:
        app[WAKEUPS].set(process_id)


# --------------------------------------------------------------------------
# Plumbing
# --------------------------------------------------------------------------


async def _run(func: Callable[..., Any], *args: Any) -> Any:
    """Run a blocking store or router call off the event loop."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: func(*args))


#: The refusals this API makes, as the status each is reported under.
_FAILURES = {
    400: web.HTTPBadRequest,
    404: web.HTTPNotFound,
    409: web.HTTPConflict,
    500: web.HTTPInternalServerError,
}


def fail(status: int, message: str) -> web.HTTPException:
    """An expected refusal, carrying ``{"error": ...}`` and no traceback."""
    return _FAILURES[status](
        text=json.dumps({"error": message}), content_type="application/json"
    )


def _bad_request(message: str) -> web.HTTPException:
    return fail(400, message)


def _not_found(message: str) -> web.HTTPException:
    return fail(404, message)


async def _body(request: web.Request) -> dict[str, Any]:
    if not request.can_read_body:
        return {}
    try:
        data = await request.json()
    except Exception as exc:  # noqa: BLE001 - any malformed body is one answer
        raise _bad_request(f"invalid JSON body: {exc}") from exc
    if not isinstance(data, dict):
        raise _bad_request("body must be a JSON object")
    return data


@web.middleware
async def _errors(request: web.Request, handler: Any) -> web.StreamResponse:
    """Nothing leaves this service as a traceback."""
    try:
        return await handler(request)
    except web.HTTPException as exc:
        # Our own refusals already carry `{"error": ...}`; aiohttp's router
        # raises its 404 and 405 as plain text, and both clients parse
        # `error` out of every failure. Redirects are left alone.
        if exc.status < 400 or exc.content_type == "application/json":
            raise
        return web.json_response(
            {"error": exc.reason or f"HTTP {exc.status}"},
            status=exc.status,
            headers={
                name: value
                for name, value in exc.headers.items()
                if name.lower() not in ("content-type", "content-length")
            },
        )
    except Exception as exc:  # noqa: BLE001 - the client gets a sentence, the log the rest
        request.app.logger.exception("unhandled error serving %s", request.rel_url)
        return web.json_response({"error": str(exc) or exc.__class__.__name__},
                                 status=500)


def _auth(token: str) -> Any:
    # Compared as bytes: `compare_digest` on `str` refuses any operand outside
    # ASCII, and the header is whatever the client sent.
    expected = f"Bearer {token}".encode()

    @web.middleware
    async def middleware(request: web.Request, handler: Any) -> web.StreamResponse:
        if request.path == HEALTH_PATH:
            # Exactly this path, never a prefix: it says the service's name,
            # version and pid, and nothing a caller without the token could
            # use against it.
            return await handler(request)
        offered = request.headers.get("Authorization", "").encode("utf-8", "replace")
        if not hmac.compare_digest(offered, expected):
            # An empty body: a wrong token learns nothing from the answer.
            return web.Response(status=401)
        return await handler(request)

    return middleware


# --------------------------------------------------------------------------
# Serialisation
# --------------------------------------------------------------------------


def _session_in(data: dict[str, Any]) -> SessionIn:
    # Unknown keys are ignored rather than refused: a newer plugin talking to
    # an older broker still registers its sessions.
    fields = SessionIn.__dataclass_fields__
    kwargs = {name: data[name] for name in fields if name in data}
    try:
        session = SessionIn(**kwargs)
    except TypeError as exc:
        raise _bad_request(f"bad session: {exc}") from exc
    if not session.session_id:
        raise _bad_request("session_id is required")
    return session


def _snapshot_in(data: dict[str, Any], prev_snapshot_id: str | None) -> SnapshotIn:
    # The plugin's wire names for the two git object ids are `tree` and
    # `base`; `ref_commit` is the ref that keeps the tree alive in the repo,
    # and the broker reads the tree directly, so it is not stored.
    tree_oid = data.get("tree") or data.get("tree_oid")
    if not tree_oid:
        raise _bad_request("tree is required")
    files = data.get("files") or []
    if not isinstance(files, list):
        raise _bad_request("files must be a list")
    paths = data.get("paths")
    if paths is not None and not isinstance(paths, list):
        raise _bad_request("paths must be a list or null")
    return SnapshotIn(
        tree_oid=str(tree_oid),
        base_commit=data.get("base") or data.get("base_commit"),
        created_at=data.get("created_at"),
        files=files,
        prev_snapshot_id=prev_snapshot_id,
        turn_id=data.get("turn_id"),
        review_requested=bool(data.get("review_requested")),
        note=data.get("note"),
        base_moved=bool(data.get("base_moved")),
        paths=paths,
        # A plugin from before the file cap sends neither field: everything it
        # had is in `files`, so nothing was left out and the count is its length.
        truncated=bool(data.get("truncated")),
        total_files=data.get("total_files"),
    )


def _review_request(snapshot: Any, repo_root: str) -> dict[str, Any]:
    return {
        "snapshot_id": snapshot.id,
        "session_id": snapshot.session_id,
        "seq": snapshot.seq,
        "repo_root": repo_root,
        "paths": snapshot.paths,
        "files": snapshot.files,
        "created_at": snapshot.created_at,
    }


# --------------------------------------------------------------------------
# Routes: plugin side
# --------------------------------------------------------------------------

routes = web.RouteTableDef()


# -- lifecycle ---------------------------------------------------------------


@routes.get(HEALTH_PATH)
async def get_health(request: web.Request) -> web.Response:
    return web.json_response(
        {"service": SERVICE_NAME, "version": __version__, "pid": os.getpid()}
    )


@routes.post("/v1/shutdown")
async def post_shutdown(request: web.Request) -> web.Response:
    # Not stopped here: `serve` is waiting on the event, and its graceful
    # shutdown lets this reply finish before the connections are dropped.
    asyncio.get_running_loop().call_soon(request_shutdown, request.app)
    return web.json_response({"stopping": True}, status=202)


@routes.post("/v1/sessions")
async def post_session(request: web.Request) -> web.Response:
    """Register or refresh a session, and hand its card's queue to it."""
    app = request.app
    store = app[STORE]
    data = await _body(request)
    session = _session_in(data)
    session_id = await _run(store.upsert_session, session)
    if session.process_id:
        app[PRESENCE].bind(session.process_id, [session_id])
    if session.task_id:
        # A card outlives the session that was running when the user reviewed it:
        # its queued deliveries follow the card on to whoever runs it now.
        moved = await _run(
            store.rebind_task_deliveries, session.task_id, session_id, app[NOW]()
        )
        if moved:
            app[EVENTS].publish("delivery.updated", {"session_id": session_id})
    wake(app, session.process_id)
    app[EVENTS].publish("session.updated", {"session_id": session_id})
    return web.json_response({"session_id": session_id})


@routes.post("/v1/processes/{pid}/heartbeat")
async def post_heartbeat(request: web.Request) -> web.Response:
    app = request.app
    process_id = request.match_info["pid"]
    data = await _body(request)
    session_ids = data.get("session_ids") or []
    if not isinstance(session_ids, list):
        raise _bad_request("session_ids must be a list")
    session_ids = [str(s) for s in session_ids]
    app[PRESENCE].bind(process_id, session_ids)
    await _run(app[STORE].mark_process_seen, process_id, session_ids, app[NOW]())
    return web.json_response({})


@routes.post("/v1/sessions/{sid}/snapshots")
async def post_snapshot(request: web.Request) -> web.Response:
    app = request.app
    store = app[STORE]
    gitread = app[GITREAD]
    session_id = request.match_info["sid"]
    session = await _run(store.get_session, session_id)
    if session is None:
        raise _not_found(f"unknown session: {session_id}")
    data = await _body(request)

    previous = await _run(store.snapshots_for_session, session_id)
    prev = previous[-1] if previous else None
    snapshot = await _run(
        store.add_snapshot, session_id, _snapshot_in(data, prev.id if prev else None)
    )

    if prev is not None:
        repo = session["repo_root"]

        def changed(thread: Any) -> bool:
            return gitread.lines_changed(
                repo,
                prev.tree_oid,
                snapshot.tree_oid,
                thread.path,
                thread.start_line,
                thread.end_line,
            )

        marked = await _run(store.mark_outdated, session_id, changed)
        for thread_id in marked:
            app[EVENTS].publish(
                "thread.updated",
                {"thread_id": thread_id, "session_id": session_id,
                 "status": "outdated"},
            )

    body = asdict(snapshot)
    app[EVENTS].publish("snapshot.created", body)
    if snapshot.review_requested:
        app[EVENTS].publish(
            "review.requested", _review_request(snapshot, session["repo_root"])
        )
    return web.json_response(body)


@routes.get("/v1/processes/{pid}/deliveries")
async def get_deliveries(request: web.Request) -> web.Response:
    """Long-poll: claim this process's queued deliveries, waiting for one."""
    app = request.app
    store = app[STORE]
    process_id = request.match_info["pid"]
    wait = _wait_seconds(request.query.get("wait"))

    session_ids = app[PRESENCE].sessions(process_id)
    if session_ids:
        await _run(store.mark_process_seen, process_id, session_ids, app[NOW]())

    # Filled in by the executor thread as the claim lands, so that what this
    # poll took is knowable here even when the claim's return value never
    # makes it back: the rows are in the database either way.
    held: list[str] = []
    claims: list[asyncio.Future[Any]] = []

    def claim_now() -> list[dict[str, Any]]:
        claimed = store.claim_deliveries(
            process_id, app[NOW](), DELIVERY_LEASE_SECONDS
        )
        held.extend(d.id for d in claimed)
        return [
            {"delivery_id": d.id, "session_id": d.session_id, "content": d.content}
            for d in claimed
        ]

    async def claim() -> list[dict[str, Any]]:
        # Shielded: cancelling this request cannot cancel a claim already
        # running in a thread, it can only throw its result away. Shielding
        # keeps the claim alive to finish and record itself in `held`, which
        # is what makes giving the rows back possible at all.
        future = asyncio.get_running_loop().run_in_executor(None, claim_now)
        claims.append(future)
        return await asyncio.shield(future)

    try:
        # Registered as a waiter before the first claim, so a wake that lands
        # between the two is still on this poll's own event when the claim
        # comes up empty, and the wait below returns at once.
        with app[WAKEUPS].waiting(process_id) as woken:
            handed = await claim()
            if not handed and wait > 0:
                with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                    await asyncio.wait_for(woken.wait(), timeout=wait)
                handed = await claim()
        return await _hand_over(request, handed)
    except (asyncio.CancelledError, ConnectionResetError):
        # The plugin never got these rows. Without this they would sit under a
        # lease nobody holds until it ran out, so a dropped connection would
        # cost the next poll a full lease before the same rows came back.
        _release(app, store, claims, held, process_id)
        raise


async def _hand_over(
    request: web.Request, handed: list[dict[str, Any]]
) -> web.Response:
    """Write the claimed rows out, failing loudly if the client is gone.

    The response is written here rather than left to aiohttp so that a client
    that went away is an exception this handler can answer, instead of a
    quiet write failure after the handler has already returned.
    """
    transport = request.transport
    if transport is None or transport.is_closing():
        raise ConnectionResetError("client disconnected before the deliveries")
    response = web.json_response(handed)
    await response.prepare(request)
    await response.write_eof()
    return response


def _release(
    app: web.Application,
    store: Store,
    claims: list[asyncio.Future[Any]],
    held: list[str],
    process_id: str,
) -> None:
    """Hand this poll's rows back, off both the loop and this request's fate.

    Nothing here is awaited: this runs while the handler is being cancelled,
    where any further await of ours is thrown away on arrival. A claim still
    running in a thread is waited for by callback — until it returns, ``held``
    does not yet name the rows it took.
    """
    loop = asyncio.get_running_loop()

    def give_back(_: Any = None) -> None:
        if not held:
            return
        done = loop.run_in_executor(None, store.release_claims, held, process_id)
        done.add_done_callback(_log_release_failure(app, held))

    pending = [future for future in claims if not future.done()]
    if pending:
        asyncio.gather(*pending, return_exceptions=True).add_done_callback(give_back)
    else:
        give_back()


def _log_release_failure(
    app: web.Application, held: list[str]
) -> Callable[[asyncio.Future[Any]], None]:
    def done(future: asyncio.Future[Any]) -> None:
        failure = None if future.cancelled() else future.exception()
        if failure is not None:
            app.logger.warning("could not release claims %s: %s", held, failure)

    return done


def _wait_seconds(raw: str | None) -> float:
    if raw is None or raw == "":
        return _DEFAULT_WAIT_SECONDS
    try:
        wait = float(raw)
    except ValueError as exc:
        raise _bad_request(f"wait must be a number: {raw!r}") from exc
    return max(0.0, min(wait, MAX_WAIT_SECONDS))


@routes.post("/v1/deliveries/{id}/ack")
async def post_ack(request: web.Request) -> web.Response:
    """Record what the plugin did with a delivery it claimed.

    An ack from a process that does not hold the claim, or a second ack for a
    delivery already settled, is answered ``{"applied": false}`` rather than an
    error: the plugin has nothing useful to retry, and a 4xx would have it try
    forever.
    """
    app = request.app
    store = app[STORE]
    delivery_id = request.match_info["id"]
    data = await _body(request)
    process_id = data.get("process_id")
    if not process_id:
        raise _bad_request("process_id is required")

    delivery = await _run(store.get_delivery, delivery_id)
    if delivery is None:
        raise _not_found(f"unknown delivery: {delivery_id}")

    ok = bool(data.get("ok"))
    reason = data.get("reason")
    how = data.get("how")
    acked = await _run(
        store.ack_delivery, delivery_id, ok, reason, how, str(process_id)
    )
    if acked is None:
        return web.json_response({"applied": False, "state": delivery.state})

    comment_ids = await _run(_comment_ids, store, acked)
    await _run(_apply_comment_states, store, acked, ok, reason)
    # The comments go out with the outcome, not just with the queuing: this is
    # the only announcement that knows *how* a delivery arrived — carried into
    # the turn that was running, or waiting for the next one — and a window
    # told that without being told which comments it settled cannot say how
    # any of them went.
    app[EVENTS].publish(
        "delivery.updated",
        {"delivery_id": acked.id, "session_id": acked.session_id,
         "state": acked.state, "how": acked.how, "reason": acked.reason,
         "route_how": acked.route_how, "routed_at": acked.routed_at,
         "comment_ids": comment_ids},
    )
    return web.json_response({"applied": True, "state": acked.state})


def _apply_comment_states(
    store: Store, delivery: Any, ok: bool, reason: str | None
) -> None:
    """Show the user, on every comment the delivery carried, how it ended."""
    state = "delivered" if ok else "undelivered"
    for comment_id in _comment_ids(store, delivery):
        store.set_comment_state(comment_id, state, reason)


def _comment_ids(store: Store, delivery: Any) -> list[str]:
    if delivery.comment_id:
        return [delivery.comment_id]
    if not delivery.review_id:
        return []
    review = store.get_review(delivery.review_id)
    return list(review.comment_ids) if review else []


@routes.get("/v1/sessions/{sid}/threads")
async def get_threads(request: web.Request) -> web.Response:
    store = request.app[STORE]
    session_id = request.match_info["sid"]
    status = request.query.get("status", "open")
    if status not in ("open", "resolved", "outdated", "all"):
        raise _bad_request(f"unknown status: {status}")

    def read() -> list[dict[str, Any]]:
        out = []
        for thread in store.threads_for_session(session_id, status):
            body = asdict(thread)
            body["comments"] = [
                asdict(c) for c in store.comments_for_thread(thread.id)
            ]
            out.append(body)
        return out

    return web.json_response(await _run(read))


@routes.post("/v1/threads/{tid}/replies")
async def post_reply(request: web.Request) -> web.Response:
    """Hermes answering the user on a thread, optionally resolving it."""
    app = request.app
    store = app[STORE]
    thread_id = request.match_info["tid"]
    data = await _body(request)
    body = data.get("body")
    if not body or not str(body).strip():
        raise _bad_request("body is required")

    thread = await _run(store.get_thread, thread_id)
    if thread is None:
        raise _not_found(f"unknown thread: {thread_id}")

    # A reply is written straight into the review UI, so it is delivered the
    # moment it is stored: there is nothing left to queue.
    comment = await _run(store.add_comment, thread_id, "hermes", str(body), "delivered")
    if data.get("resolve"):
        thread = await _run(store.set_thread_status, thread_id, "resolved")
    app[EVENTS].publish(
        "thread.updated",
        {"thread_id": thread_id, "session_id": thread.session_id,
         "status": thread.status},
    )
    return web.json_response(asdict(comment))


# --------------------------------------------------------------------------
# Routes: extension side
# --------------------------------------------------------------------------


@routes.get("/v1/tree")
async def get_tree(request: web.Request) -> web.Response:
    """The repo → session → snapshot tree the sidebar renders."""
    tree = await _run(request.app[STORE].sidebar_tree)
    return web.json_response([asdict(repo) for repo in tree])


@routes.get("/v1/review-requests")
async def get_review_requests(request: web.Request) -> web.Response:
    """Review requests since a cursor, for a window that was closed or asleep."""
    store = request.app[STORE]
    raw = request.query.get("since")
    try:
        since = float(raw) if raw not in (None, "") else 0.0
    except ValueError as exc:
        raise _bad_request(f"since must be a number: {raw!r}") from exc
    after_id = request.query.get("after_id") or None
    try:
        requests = await _run(store.review_requests_since, since, after_id)
    except KeyError as exc:
        raise _not_found(f"unknown snapshot: {after_id}") from exc
    return web.json_response(requests)


#: What a file that is not text is served as. The size check lives in
#: ``gitread``; this one cannot, because what reaches here is already decoded —
#: a NUL survives that decode, and is still what says "not text".
BINARY_PLACEHOLDER = "(binary file)"

_NUL_SNIFF_CHARS = 8000

_CONTENT_SIDES = {"base": "base_commit", "snapshot": "tree_oid"}


@routes.get("/v1/snapshots/{id}/content")
async def get_content(request: web.Request) -> web.Response:
    """One file as it stood on one side of a snapshot's diff."""
    store = request.app[STORE]
    gitread = request.app[GITREAD]
    snapshot_id = request.match_info["id"]

    side = request.query.get("side")
    if side not in _CONTENT_SIDES:
        raise _bad_request(f"side must be base or snapshot: {side!r}")
    path = request.query.get("path")
    if not path:
        raise _bad_request("path is required")

    snapshot = await _run(store.get_snapshot, snapshot_id)
    if snapshot is None:
        raise _not_found(f"unknown snapshot: {snapshot_id}")
    treeish = getattr(snapshot, _CONTENT_SIDES[side])
    if not treeish:
        # A first snapshot with no base has no `base` side to read.
        raise _not_found(f"snapshot {snapshot_id} has no {side}")
    session = await _run(store.get_session, snapshot.session_id)
    if session is None:
        raise _not_found(f"unknown session: {snapshot.session_id}")

    text = await _run(gitread.blob_text_for_display, session["repo_root"], treeish, path)
    if text is None:
        # Absent from the tree, or no tree left to be absent from: the plugin
        # deletes the refs an old snapshot was written against, and git then
        # collects it. Both read the same to cat-file, and a window told the
        # file was never there would go looking for a mistake that is really
        # this snapshot having expired.
        if not await _run(gitread.tree_exists, session["repo_root"], treeish):
            raise _not_found("snapshot content is no longer available (pruned)")
        raise _not_found(f"not in this {side}: {path}")
    if "\x00" in text[:_NUL_SNIFF_CHARS]:
        text = BINARY_PLACEHOLDER
    return web.Response(text=text, content_type="text/plain", charset="utf-8")


def _thread_json(store: Store, thread: Any) -> dict[str, Any]:
    """A thread with its whole comment history, the only shape the user is shown."""
    body = asdict(thread)
    body["comments"] = [asdict(c) for c in store.comments_for_thread(thread.id)]
    return body


def _publish_thread(app: web.Application, body: dict[str, Any]) -> None:
    """Announce a thread, as the whole thread plus the keys 4a's events carry.

    The plugin-side routes announce a change as ``{thread_id, session_id,
    status}``; this one carries the thread itself, so a window can render the
    change without a re-read. ``thread_id`` is repeated beside ``id`` so one
    handler reads both kinds of ``thread.updated`` without caring which route
    sent it.
    """
    app[EVENTS].publish("thread.updated", {**body, "thread_id": body["id"]})


async def _thread_response(app: web.Application, thread_id: str) -> web.Response:
    """Read a thread back, publish it, and answer with it.

    Every change to a thread or one of its comments goes out the same way, so
    a window that did not make the change renders exactly what the one that
    did sees.
    """
    store = app[STORE]

    def read() -> dict[str, Any] | None:
        thread = store.get_thread(thread_id)
        return None if thread is None else _thread_json(store, thread)

    body = await _run(read)
    if body is None:
        raise _not_found(f"unknown thread: {thread_id}")
    _publish_thread(app, body)
    return web.json_response(body)


def _anchored_paths(snapshot: Any, side: str) -> set[str]:
    """The paths a thread may be anchored on, on one side of the diff.

    A file that moved is at its old name on the base side and its new one in
    the snapshot, so each side admits only the name it actually has.
    """
    paths = set()
    for entry in snapshot.files or ():
        if side != "base":
            paths.add(entry.get("path") or "")
            continue
        old_path = entry.get("old_path")
        if not old_path and str(entry.get("status") or "").upper().startswith("A"):
            # A file this turn added is in the base tree under no name at
            # all, so its new one does not stand in for one.
            continue
        paths.add(old_path or entry.get("path") or "")
    return paths - {""}


async def _anchorable(
    app: web.Application, snapshot: Any, side: str, path: str
) -> bool:
    """Whether a thread may be anchored on this path, on this side.

    The changed list is not the whole of what the window shows. A review
    request may nominate files outside the diff, and the window opens any
    file in the tree beside them, so a comment is only pointing at code that
    does not exist when the path is in neither and in the tree on that side
    under no name either.
    """
    if snapshot.truncated:
        # A capped list is not the whole diff: its silence says nothing.
        return True
    if path in _anchored_paths(snapshot, side) or path in set(snapshot.paths or ()):
        return True
    treeish = getattr(snapshot, _CONTENT_SIDES[side], None)
    if not treeish:
        return False
    session = await _run(app[STORE].get_session, snapshot.session_id)
    if session is None:
        return False
    size = await _run(
        app[GITREAD].blob_size, session["repo_root"], treeish, path
    )
    return size is not None


@routes.post("/v1/threads")
async def post_thread(request: web.Request) -> web.Response:
    """the user's first comment on a line range, as a thread with one draft.

    The anchor is checked here rather than taken on trust. A thread is quoted
    at Hermes as ``path:start-end`` and re-measured against every later
    snapshot, so a range that runs backwards, a line before the first one or
    a path the snapshot never had is not a harmless record: it is a comment
    pointing the model at code that does not exist.
    """
    app = request.app
    store = app[STORE]
    data = await _body(request)
    snapshot_id = data.get("snapshot_id")
    if not snapshot_id:
        raise _bad_request("snapshot_id is required")
    body = data.get("body")
    if not body or not str(body).strip():
        raise _bad_request("body is required")
    # The snapshot first: an anchor is only wrong relative to one, so a
    # thread on a snapshot that is not there is a 404 whatever else it says.
    snapshot = await _run(store.get_snapshot, str(snapshot_id))
    if snapshot is None:
        raise _not_found(f"unknown snapshot: {snapshot_id}")

    try:
        start_line = int(data.get("start_line", 0))
        end_line = int(data.get("end_line", start_line))
    except (TypeError, ValueError) as exc:
        raise _bad_request(f"line numbers must be integers: {exc}") from exc
    side = str(data.get("side") or "snapshot")
    if side not in _CONTENT_SIDES:
        raise _bad_request(f"side must be base or snapshot: {side!r}")
    if start_line < 1:
        raise _bad_request(f"start_line must be 1 or more: {start_line}")
    if end_line < start_line:
        raise _bad_request(
            f"end_line must not be before start_line: {start_line}..{end_line}"
        )
    anchor_text = data.get("anchor_text")
    if not isinstance(anchor_text, str) or not anchor_text.strip():
        raise _bad_request("anchor_text is required")

    path = str(data.get("path") or "")
    if not path or not await _anchorable(app, snapshot, side, path):
        raise _bad_request(f"not a file in this {side}: {path!r}")

    thread = await _run(
        store.create_thread,
        str(snapshot_id),
        path,
        side,
        start_line,
        end_line,
        anchor_text,
        str(data.get("context_before") or ""),
        str(data.get("context_after") or ""),
        str(body),
    )
    return await _thread_response(app, thread.id)


@routes.post("/v1/threads/{tid}/comments")
async def post_thread_comment(request: web.Request) -> web.Response:
    """Another draft from the user on a thread they already opened."""
    app = request.app
    store = app[STORE]
    thread_id = request.match_info["tid"]
    data = await _body(request)
    body = data.get("body")
    if not body or not str(body).strip():
        raise _bad_request("body is required")

    thread = await _run(store.get_thread, thread_id)
    if thread is None:
        raise _not_found(f"unknown thread: {thread_id}")
    comment = await _run(store.add_comment, thread_id, "reviewer", str(body), "draft")
    _publish_thread(app, await _run(_thread_json, store, thread))
    return web.json_response(asdict(comment))


async def _draft(store: Store, comment_id: str) -> Any:
    """A comment that may still be changed, or the refusal that says why not."""
    comment = await _run(store.get_comment, comment_id)
    if comment is None:
        raise _not_found(f"unknown comment: {comment_id}")
    if comment.state != "draft":
        raise fail(409, f"comment {comment_id} is {comment.state}, not a draft")
    return comment


@routes.patch("/v1/comments/{cid}")
async def patch_comment(request: web.Request) -> web.Response:
    app = request.app
    store = app[STORE]
    comment_id = request.match_info["cid"]
    data = await _body(request)
    body = data.get("body")
    if not body or not str(body).strip():
        raise _bad_request("body is required")

    comment = await _draft(store, comment_id)
    edited = await _run(store.edit_comment, comment_id, str(body))
    thread = await _run(store.get_thread, comment.thread_id)
    if thread is not None:
        _publish_thread(app, await _run(_thread_json, store, thread))
    return web.json_response(asdict(edited))


@routes.delete("/v1/comments/{cid}")
async def delete_comment(request: web.Request) -> web.Response:
    app = request.app
    store = app[STORE]
    comment_id = request.match_info["cid"]

    comment = await _draft(store, comment_id)
    await _run(store.delete_comment, comment_id)
    thread = await _run(store.get_thread, comment.thread_id)
    if thread is not None:
        _publish_thread(app, await _run(_thread_json, store, thread))
    return web.json_response({"deleted": comment_id})


@routes.post("/v1/threads/{tid}/resolve")
async def post_resolve(request: web.Request) -> web.Response:
    return await _set_status(request, "resolved")


@routes.post("/v1/threads/{tid}/reopen")
async def post_reopen(request: web.Request) -> web.Response:
    return await _set_status(request, "open")


async def _set_status(request: web.Request, status: str) -> web.Response:
    app = request.app
    store = app[STORE]
    thread_id = request.match_info["tid"]
    thread = await _run(store.get_thread, thread_id)
    if thread is None:
        raise _not_found(f"unknown thread: {thread_id}")
    await _run(store.set_thread_status, thread_id, status)
    return await _thread_response(app, thread_id)


# --------------------------------------------------------------------------
# Routes: sending what the user wrote
# --------------------------------------------------------------------------

VERDICTS = ("changes_requested", "looks_good")

#: How long a verdict that claimed no comments counts as the same submit
#: arriving twice. A double click is two requests milliseconds apart; a second
#: opinion on the same code minutes later is a real one and goes.
DUPLICATE_SUBMIT_SECONDS = 10.0


async def _queued(
    app: web.Application, work: Callable[[], Any], claimed: dict[str, str]
) -> Any:
    """Run the half of a send that follows the claim, or give the claim back.

    Taking the comments and queuing something that carries them are two
    writes, and only the first has happened by the time this runs. If the
    second does not, the comments are left marked sent with nothing sending
    them: no submit bundles them, no send claims them, no edit or delete
    touches them, and there is no delivery to retry. So the claim is undone
    and the failure is reported, which leaves the user where they started —
    looking at their drafts, able to click again.
    """
    try:
        return await _run(work)
    except web.HTTPException:
        # An answer this route meant to give; the claim stands or the
        # refusal itself explains what became of it.
        raise
    except Exception as exc:  # noqa: BLE001 - every failure means the same here
        await _run(app[STORE].restore_comment_states, claimed)
        raise fail(500, f"could not queue the send: {exc}") from exc


def _submit_lock(app: web.Application, session_id: str) -> asyncio.Lock:
    """One lock per session, so two Submit reviews on it run in turn.

    Without it both read the session's reviews before either writes one, and
    the second has nothing to recognise its own duplicate by.
    """
    return app[SUBMITS].setdefault(session_id, asyncio.Lock())


def _for_message(store: Store, thread: Any, comments: list[Any]) -> ThreadForMessage:
    """One thread as the formatter wants it, anchored on its own snapshot."""
    snapshot = store.get_snapshot(thread.snapshot_id)
    return ThreadForMessage(
        thread_id=thread.id,
        path=thread.path,
        start_line=thread.start_line,
        end_line=thread.end_line,
        snapshot_seq=snapshot.seq if snapshot else 0,
        anchor_text=thread.anchor_text,
        comments=[(c.author, c.body) for c in comments],
    )


async def _dispatch(
    app: web.Application, delivery: Any, comment_ids: list[str]
) -> Any:
    """Route a freshly queued delivery, wake its process and announce it.

    Routing is what decides where the text goes — the session's process, the
    card it came from, or nowhere — and it records the outcome itself, so the
    delivery is read back afterwards rather than assumed. The wake is what
    makes a parked long-poll pick the delivery up now instead of at the end
    of its timeout.

    The announcement carries the routing as well as the outcome. A queued
    delivery is three different things to a window — waiting for a live
    session, left on a card by a send-back or a comment, or still being
    decided by whoever holds the claim — and ``state`` alone tells them
    apart for none of them: ``route_how`` names the call that ran, and a
    ``routed_at`` with no ``route_how`` is a route still in flight.
    """
    store = app[STORE]
    await _run(app[ROUTER].route, delivery)
    settled = await _run(store.get_delivery, delivery.id) or delivery
    wake(app, settled.process_id)
    app[EVENTS].publish(
        "delivery.updated",
        {
            "delivery_id": settled.id,
            "session_id": settled.session_id,
            "state": settled.state,
            "how": settled.how,
            "reason": settled.reason,
            "route_how": settled.route_how,
            "routed_at": settled.routed_at,
            "comment_ids": comment_ids,
        },
    )
    return settled


@routes.post("/v1/comments/{cid}/send-now")
async def post_send_now(request: web.Request) -> web.Response:
    """Send one comment on its own, without waiting for a whole review."""
    app = request.app
    store = app[STORE]
    comment_id = request.match_info["cid"]

    existing = await _run(store.get_comment, comment_id)
    if existing is None:
        raise _not_found(f"unknown comment: {comment_id}")
    thread = await _run(store.get_thread, existing.thread_id)
    if thread is None:
        raise _not_found(f"unknown thread: {existing.thread_id}")

    # Claiming is what admits the send, not the read above: the state has to
    # be tested and moved in one step, or a second click gets the same answer
    # from the same unsent comment and the session is told twice.
    comment = await _run(store.claim_comment_for_send, comment_id)
    if comment is None:
        state = getattr(await _run(store.get_comment, comment_id), "state", "gone")
        raise fail(409, f"comment {comment_id} is {state}, not unsent")

    def enqueue() -> Any:
        # A send or a submit that failed left a delivery behind, still
        # retriable, and it may be a review rather than a send of this
        # comment: a review carries its comments through its review id, so
        # the lookup is "everything that still carries this comment", not
        # "deliveries of my own kind". All of them are a second copy of the
        # same remark, and all of them would go.
        carriers = store.live_carriers(thread.session_id, [comment_id])
        own = [
            d for d in carriers if d.kind == "send_now" and d.comment_id == comment_id
        ]
        if own:
            # This comment's own failed send is the one delivery that can
            # carry it again as it stands, so sending again is its retry.
            try:
                delivery = store.requeue_delivery(own[0].id, app[NOW]())
            except ValueError as exc:
                # A retry of the same delivery arriving in between has
                # already done this. Nothing is broken and nothing is owed.
                raise fail(409, str(exc)) from exc
        else:
            # Only this comment goes: a send-now is one remark, not the
            # thread's history, and the rest of the thread is either already
            # with the session or still a draft the user has not sent.
            content = format_send_now(
                thread.session_id, _for_message(store, thread, [comment])
            )
            delivery = store.enqueue_delivery(
                thread.session_id, content, kind="send_now", comment_id=comment_id
            )
        # The new delivery speaks for this one comment, so it can only take
        # over from a carrier that carries nothing more. A failed *review*
        # also holds this comment's siblings and is the only thing that can
        # still carry them: superseding it would leave their Retry answering
        # 409 with the id of a delivery that does not hold them. It stays
        # live. (A submit needs no such test — a new review claims every
        # draft and undelivered comment, so it is always the superset.)
        stale = [
            d.id
            for d in carriers
            if set(store.delivery_comment_ids(d)) <= {comment_id}
        ]
        store.supersede_deliveries(stale, delivery.id)
        return delivery

    delivery = await _queued(app, enqueue, {comment_id: existing.state})
    settled = await _dispatch(app, delivery, [comment_id])
    return web.json_response(asdict(settled))


@routes.post("/v1/sessions/{sid}/reviews")
async def post_review(request: web.Request) -> web.Response:
    """Submit every unsent comment in one session as one review."""
    app = request.app
    store = app[STORE]
    session_id = request.match_info["sid"]
    data = await _body(request)
    verdict = data.get("verdict")
    if verdict not in VERDICTS:
        raise _bad_request(f"verdict must be one of {', '.join(VERDICTS)}")
    summary = data.get("summary")
    if summary is not None:
        summary = str(summary)

    session = await _run(store.get_session, session_id)
    if session is None:
        raise _not_found(f"unknown session: {session_id}")

    claimed: dict[str, str] = {}

    def submit() -> tuple[Any, Any]:
        # The comments are claimed, not read: the claim is what decides this
        # review's contents, so a second Submit review — another window, or
        # one double click — finds nothing left and either refuses or sends
        # the verdict alone. Reading first and marking afterwards would let
        # both bundle the same comments.
        drafts, prior = store.claim_drafts_with_prior(session_id)
        claimed.update(prior)
        if not drafts:
            if verdict != "looks_good":
                # Asking for changes without saying which is not a review: the
                # comments were probably sent one by one already.
                raise fail(409, "changes_requested needs at least one unsent comment")
            # A verdict with nothing to carry is the one submit that cannot be
            # told apart from its own repeat by what it claims. The same
            # verdict and summary moments ago is that repeat: sending it again
            # would tell the session twice and act on the card twice.
            since = app[NOW]() - DUPLICATE_SUBMIT_SECONDS
            if any(
                r.verdict == verdict and r.summary == summary
                for r in store.reviews_for_session(session_id, since)
            ):
                raise fail(409, "already submitted")
        comment_ids = [c.id for c in drafts]
        review = store.create_review(session_id, verdict, summary, comment_ids)
        snapshots = store.snapshots_for_session(session_id)
        content = format_review(
            session_id,
            snapshots[-1].seq if snapshots else 0,
            verdict,
            summary,
            _review_threads(store, drafts),
        )
        queued = store.enqueue_delivery(
            session_id, content, kind="review", review_id=review.id
        )
        # Whatever carried these comments before failed, and they have moved
        # on to this review: leaving the old delivery retriable would send the
        # same remarks a second time, and act on the card a second time with
        # them. The carriers are read after the new one is written, so a
        # delivery that fails in between is still found by the next send.
        store.supersede_deliveries(
            [d.id for d in store.live_carriers(session_id, comment_ids)], queued.id
        )
        return review, queued

    # In turn, per session: the duplicate above is recognised by the review
    # the first submit wrote, so the second must not be reading while the
    # first is still deciding what to write.
    async with _submit_lock(app, session_id):
        review, delivery = await _queued(app, submit, claimed)
    settled = await _dispatch(app, delivery, list(review.comment_ids))
    return web.json_response(
        {"review": asdict(review), "delivery": asdict(settled)}
    )


def _review_threads(store: Store, drafts: list[Any]) -> list[ThreadForMessage]:
    """The threads the submitted comments belong to, each one whole.

    A draft is usually an answer to something: the thread is sent with its
    full history, Hermes's own replies included, so the model reads the
    exchange rather than one line out of it. Threads keep the order their
    first unsent comment was written in.
    """
    thread_ids: list[str] = []
    for draft in drafts:
        if draft.thread_id not in thread_ids:
            thread_ids.append(draft.thread_id)
    threads = []
    for thread_id in thread_ids:
        thread = store.get_thread(thread_id)
        if thread is None:
            continue
        threads.append(
            _for_message(store, thread, store.comments_for_thread(thread_id))
        )
    return threads


@routes.post("/v1/deliveries/{id}/retry")
async def post_retry(request: web.Request) -> web.Response:
    """Try a delivery that failed again, from the beginning."""
    app = request.app
    store = app[STORE]
    delivery_id = request.match_info["id"]

    if await _run(store.get_delivery, delivery_id) is None:
        raise _not_found(f"unknown delivery: {delivery_id}")
    try:
        delivery = await _run(store.requeue_delivery, delivery_id, app[NOW]())
    except ValueError as exc:
        raise fail(409, str(exc)) from exc
    comment_ids = await _run(_comment_ids, store, delivery)
    settled = await _dispatch(app, delivery, comment_ids)
    return web.json_response(asdict(settled))


# --------------------------------------------------------------------------
# The event socket
# --------------------------------------------------------------------------

#: How often the server pings an idle socket. A VS Code window on a laptop
#: that was asleep, or behind a NAT that dropped the flow, is otherwise
#: indistinguishable from a quiet one until the next event never arrives.
WS_HEARTBEAT_SECONDS = 20

#: How long a window may go on showing stale content after it dropped events
#: and the broker fell silent. Short, because every tick costs one wakeup per
#: connected window and nothing else.
RESYNC_CHECK_SECONDS = 0.5


@routes.get("/v1/events")
async def get_events(request: web.Request) -> web.StreamResponse:
    """Every event, to every connected window, as ``{type, data}``.

    The server does not filter: the extension knows which workspace folders
    its window has open and which repos they map to, and that mapping is not
    the broker's to guess. Pushing everything also means one window's filter
    being wrong cannot silence another's.

    The client opens with ``{"type": "hello", "folders": [...]}``. It is read
    and not acted on: the handshake is there so the extension has somewhere
    to say what it is looking at when the protocol grows, and so a socket
    that cannot talk is noticed at connect time rather than at the first
    event.
    """
    app = request.app
    ws = web.WebSocketResponse(heartbeat=WS_HEARTBEAT_SECONDS)
    await ws.prepare(request)
    app[SOCKETS].add(ws)
    try:
        await _serve_socket(app, ws)
    finally:
        app[SOCKETS].discard(ws)
    return ws


async def _serve_socket(app: web.Application, ws: web.WebSocketResponse) -> None:
    with app[EVENTS].subscribe() as subscription:
        # Two directions, two tasks: whichever ends first ends the socket —
        # the client hanging up, or a push failing on a dead connection.
        reading = asyncio.create_task(_read_client(ws))
        pushing = asyncio.create_task(_push_events(ws, subscription))
        try:
            await asyncio.wait(
                (reading, pushing), return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in (reading, pushing):
                task.cancel()
            # Awaited, not just cancelled: leaving the block is what drops
            # the subscription, and a push still in flight would otherwise
            # be writing to a socket this handler has already let go of.
            await asyncio.gather(reading, pushing, return_exceptions=True)
    with contextlib.suppress(Exception):
        await ws.close()


async def _close_sockets(app: web.Application) -> None:
    """Close every event socket as the broker stops.

    Runs before aiohttp waits for in-flight handlers, so the socket handlers
    finish at once instead of holding the process for the whole shutdown
    timeout and then for the close of each socket. A window that never
    answers the close does not hold the stop up either.
    """
    sockets = list(app[SOCKETS])
    await asyncio.gather(
        *(
            ws.close(code=WSCloseCode.GOING_AWAY, message=b"broker stopping")
            for ws in sockets
        ),
        return_exceptions=True,
    )


async def _read_client(ws: web.WebSocketResponse) -> None:
    """Drain the client's side until it hangs up.

    Reading is also what drives aiohttp's heartbeat: the pongs that say the
    window is still there arrive on this side of the socket.
    """
    async for message in ws:
        if message.type is not web.WSMsgType.TEXT:
            continue
        with contextlib.suppress(ValueError):
            json.loads(message.data)


async def _push_events(ws: web.WebSocketResponse, subscription: Any) -> None:
    """Forward this window's events, and say when some never arrived.

    A window that fell behind — asleep, or on a stalled socket — loses its
    oldest events, and everything it has rendered since is then a guess. A
    ``resync`` carrying the running total says so, and is the extension's cue
    to re-read the tree and the threads rather than patch what it has.

    The counter is read on a short timer as well as before each event: what
    the window shows stops being true when the events are dropped, not when
    the next one happens along, and a broker that goes quiet straight after
    would otherwise leave it showing a guess indefinitely.
    """
    told = subscription.dropped
    while True:
        event = None
        with contextlib.suppress(asyncio.TimeoutError):
            event = await asyncio.wait_for(
                subscription.get(), RESYNC_CHECK_SECONDS
            )
        if subscription.dropped != told:
            told = subscription.dropped
            await ws.send_json({"type": "resync", "data": {"dropped": told}})
        if event is not None:
            await ws.send_json({"type": event.type, "data": event.payload})


# --------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------


def _purging(retention_days: float, interval: float) -> Any:
    """Keep the store's retention running for as long as the app is up.

    Once before the first request is served and then on the interval: a broker
    restarted more often than the interval would otherwise never purge at all,
    and one left up for weeks would never purge again.
    """

    async def context(app: web.Application) -> Any:
        async def purge() -> None:
            purged = await _run(
                app[STORE].purge_expired_sessions, app[NOW](), retention_days
            )
            if purged:
                # An open window patches its own copy of the tree from
                # events, so a purge it is not told about leaves it offering
                # sessions that no longer exist. Nothing says "these rows are
                # gone" one at a time, and a resync is the cue to re-read.
                app[EVENTS].publish("resync", {"purged": len(purged)})

        async def every(seconds: float) -> None:
            while True:
                await asyncio.sleep(seconds)
                # A purge that fails is this round's loss, not the broker's:
                # the next one tries again.
                with contextlib.suppress(Exception):
                    await purge()

        # The first round runs during startup, where a raise fails the app
        # itself: under the unit's Restart=on-failure that is a restart loop,
        # and the broker is then down for everybody because one old session
        # could not be deleted. Housekeeping never costs more than itself.
        try:
            await purge()
        except Exception:  # noqa: BLE001 - startup must survive any of them
            app.logger.exception("the startup retention purge failed")
        task = asyncio.create_task(every(interval))
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    return context


def make_app(
    store: Store,
    router: Any,
    gitread: Any,
    token: str,
    *,
    now: Callable[[], float] = time.time,
    backlog: int = DEFAULT_BACKLOG,
    retention_days: float = DEFAULT_RETENTION_DAYS,
    purge_interval: float = PURGE_INTERVAL_SECONDS,
) -> web.Application:
    """Wire the broker's routes over a store, a delivery router and git.

    ``backlog`` is how many events one window may fall behind by before its
    oldest are dropped and it is told to re-read. ``retention_days`` is how
    long a session with no activity is kept before it and everything under it
    are purged; zero or less turns that off.
    """
    app = web.Application(middlewares=[_errors, _auth(token)])
    app[STORE] = store
    app[ROUTER] = router
    app[GITREAD] = gitread
    app[EVENTS] = EventHub(backlog)
    app[NOW] = now
    app[WAKEUPS] = Wakeups()
    app[PRESENCE] = Presence()
    app[SUBMITS] = {}
    app[SHUTDOWN] = asyncio.Event()
    app[SOCKETS] = set()
    app.add_routes(routes)
    app.on_shutdown.append(_close_sockets)
    app.cleanup_ctx.append(_purging(retention_days, purge_interval))
    return app


def request_shutdown(app: web.Application) -> None:
    """Have ``serve`` stop the app it is running."""
    app[SHUTDOWN].set()


async def serve(
    app: web.Application,
    host: str,
    port: int,
    *,
    shutdown_timeout: float = SHUTDOWN_TIMEOUT_SECONDS,
) -> None:
    """Serve ``app`` until it is asked to stop, then stop cleanly.

    Cleanly means the listening socket closes first, so a health check fails
    at once; the requests in flight get ``shutdown_timeout`` to finish; the
    app's cleanup runs; and the store is closed last, once nothing can reach
    it any more.
    """
    runner = web.AppRunner(app, **SERVER_OPTIONS, shutdown_timeout=shutdown_timeout)
    await runner.setup()
    try:
        site = web.TCPSite(runner, host, port)
        await site.start()
        await app[SHUTDOWN].wait()
    finally:
        await runner.cleanup()
        app[STORE].close()
