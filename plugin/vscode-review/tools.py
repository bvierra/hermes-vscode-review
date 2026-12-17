"""What Hermes actually runs: the hooks, and the three tools the model calls.

Everything the plugin knows about a session lives in this module, behind one
lock, because the hooks and the delivery thread all read it. A session is only
ever known here when its directory is inside a git repository and the broker
has written its token; without either, every hook is a no-op and every tool
says why.

Nothing in here raises into a Hermes turn. A broker that is down, a repository
that cannot be snapshotted, a plugin API that changed shape: all of them cost a
log line, and the turn carries on.

Stdlib only.
"""

from __future__ import annotations

import atexit
import functools
import glob
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from typing import Any

from . import client as client_module
from . import procutil
from . import snapshot as snapshot_module
from . import supervisor
from .background import SessionWorker
from .client import BrokerClient, BrokerDown, BrokerError, BrokerUnavailable, load_token
from .delivery import (
    CarriedDeliveries,
    DeliveryLoop,
    PendingBox,
    carry_mid_turn,
    confirm_carried,
    flush_at_turn_end,
    make_inject_idle,
    rebox_unconfirmed,
    request_text,
)
from .session import SessionInfo, bound_session_key
from .snapshot import SnapshotResult, end_of_turn_snapshot, head, merge_base, repo_root

log = logging.getLogger("vscode_review")

TOOLSET = "vscode-review"
DEFAULT_BROKER_URL = "http://127.0.0.1:47913"
#: Where a Windows VS Code's launcher sits, seen from WSL, when ``code_path``
#: is not set: a per-user install, then a machine-wide one.
WINDOWS_CODE_GLOBS = (
    "/mnt/c/Users/*/AppData/Local/Programs/Microsoft VS Code/bin/code",
    "/mnt/c/Program Files/Microsoft VS Code/bin/code",
)
#: Native Windows: the launcher under ``%LOCALAPPDATA%`` (the per-user
#: installer's default), then under ``%ProgramFiles%`` (the system installer).
WINDOWS_NATIVE_CODE_PATHS = (
    ("LOCALAPPDATA", ("Programs", "Microsoft VS Code", "bin", "code.cmd")),
    ("ProgramFiles", ("Microsoft VS Code", "bin", "code.cmd")),
)
#: macOS: the app bundle in /Applications, then in the user's ~/Applications.
MACOS_CODE_PATHS = (
    "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code",
    "~/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code",
)
THREAD_STATUSES = ("open", "resolved", "outdated", "all")

NO_TOKEN = "review broker token not found; start the broker"
NOT_A_REPO = "this session is not in a git repository"
SNAPSHOT_FAILED = "the working tree could not be snapshotted"
SNAPSHOT_PENDING = (
    "the snapshot is still being taken; it will appear in Hermes Reviews when ready"
)
RELOADED = "the review plugin was reloaded; try again"

# How long a tool call waits for a registration that is already queued,
# rather than resolving the session a second time: one git lookup and one
# upsert, at their own budgets.
REGISTRATION_WAIT = snapshot_module.DEFAULT_TIMEOUT + client_module.DEFAULT_TIMEOUT

# How long a process that is exiting gives the background work it has not
# finished. A kanban worker's last turn is the one the user most wants to see,
# and the worker has nothing else to do, so it waits; the gateway hosts every
# other session and must not have its shutdown held up.
EXIT_DRAIN_SECONDS = 25.0
GATEWAY_DRAIN_SECONDS = 2.0

# How long review_request waits for its turn behind this session's other
# snapshots. One job's worst case is the git budget plus the post, and there
# can be one end-of-turn snapshot already running when the model asks, so the
# wait covers two of them and a little more.
REVIEW_SNAPSHOT_WAIT = 2 * (
    snapshot_module.DEFAULT_TIMEOUT + client_module.DEFAULT_TIMEOUT
) + 5

# The broker drops a process that has gone quiet, so one heartbeat a turn is
# plenty; a turn can also be a second long, hence the floor.
HEARTBEAT_EVERY = 60.0
# A session nobody has touched for a day is not coming back in this process.
SESSION_TTL = 24 * 60 * 60.0
# How often one repository's expired snapshot refs are swept up. A day's worth
# of them is a handful of refs, so sweeping any more often buys nothing.
PRUNE_EVERY = 24 * 60 * 60.0


class _ReviewJob:
    """A review request's snapshot, and what the tool call waiting on it needs.

    One per session at a time. A model that asks again while the first ask is
    still queued joins this rather than adding a second review request to
    the user's sidebar, and the note it gave is the newer of the two.
    """

    def __init__(self, note: str | None, paths: list[str] | None) -> None:
        self.done = threading.Event()
        self.note = note
        self.paths = paths
        self.started = False
        self.reloaded = False
        self.made: tuple[SnapshotResult, dict[str, Any]] | None = None
        self.error: BaseException | None = None


# --------------------------------------------------------------------------
# Process-wide state
# --------------------------------------------------------------------------

_LOCK = threading.RLock()
_CTX: Any = None
#: Every session this process has seen that lives in a repository.
_SESSIONS: dict[str, SessionInfo] = {}
#: Sessions whose registration is still queued on their background thread,
#: each with the event that job sets when it is done one way or another.
_REGISTERING: dict[str, threading.Event] = {}
#: Whether a turn is running, per session. The authority for it: a session's
#: own record may not exist yet while its registration is still queued.
_RUNNING: dict[str, bool] = {}
#: Sessions whose directory is not a repository, with the directory that was
#: checked. Not asked again while they stay there; a session moved to another
#: directory (Hermes can change a live chat's workspace) is looked at afresh.
_IGNORED: dict[str, str] = {}
#: Sessions review_request pointed at a repository other than the one their
#: directory is in (the work is in a worktree the session never cd'd into):
#: the directory they were in then, and the repository. Held while the
#: session stays in that directory; moving the workspace drops it.
_PINNED: dict[str, tuple[str, str]] = {}
#: The commit each session's diffs are taken against, as it currently stands.
_BASE: dict[str, str] = {}
#: The last tree posted per session, so an unchanged one is not posted twice.
_LAST_TREE: dict[str, str] = {}
_POSTED: set[str] = set()
_SEEN_AT: dict[str, float] = {}
#: When each repository last had its old snapshot refs pruned, by repo root.
#: Per process: a prune missed because another process did it first costs a
#: day's refs, and a shared file to coordinate on costs more than that.
_LAST_PRUNE: dict[str, float] = {}
#: The review request each session has in flight, for the retry that joins it
#: and the reload that has to let its waiters go.
_PENDING_REVIEWS: dict[str, _ReviewJob] = {}
#: Bumped by every reload. Work that began under an older one is thrown away
#: rather than written back over state the reload has just cleared.
_GENERATION = 0
_BOX = PendingBox()
#: Deliveries appended to a tool result but not yet seen reaching the model.
_CARRIED = CarriedDeliveries()
#: Where the end-of-turn snapshot runs, so the hook does not wait for it.
_WORKER = SessionWorker()
_LOOP: DeliveryLoop | None = None
_TOKEN: str | None = None
_TOKEN_MISSING_LOGGED = False
_LAST_HEARTBEAT = 0.0
#: Whether this process has already asked to be told when it is exiting. Once
#: is enough: a reload rebinds the context, not the interpreter.
_EXIT_REGISTERED = False


def setup(ctx: Any) -> None:
    """Bind the plugin context. Called once by ``register``."""
    global _CTX, _EXIT_REGISTERED
    _CTX = ctx
    if not _EXIT_REGISTERED:
        atexit.register(drain_at_exit)
        _EXIT_REGISTERED = True


def exit_drain_seconds() -> float:
    """How long this process may spend finishing its work on the way out."""
    return (
        EXIT_DRAIN_SECONDS
        if os.environ.get("HERMES_KANBAN_TASK")
        else GATEWAY_DRAIN_SECONDS
    )


def drain_at_exit(budget: float | None = None) -> bool:
    """Finish the background work this process has left, within a budget.

    The snapshot of a turn is taken on a daemon thread, and a kanban worker
    exits as soon as its last turn is over: without this, the final state of
    a card's work - the one state the user most wants to look at - is the one
    that never reaches the broker. A worker has nothing else to do, so it
    waits for it; the gateway hosts every other session and only gives the
    work the moment it already had.

    Returns whether everything was finished. Never raises: this runs while
    the interpreter is shutting down.
    """
    left = exit_drain_seconds() if budget is None else budget
    deadline = time.monotonic() + left
    try:
        drained = _WORKER.wait_idle(max(0.0, left))
        loop = _LOOP
        if loop is not None:
            # The acks this process still owes, inside the same budget: a
            # delivery the broker never hears about is handed to the card's
            # next session, which shows the user the same review twice.
            acks = threading.Thread(
                target=loop.acks.retry_pending,
                name="vscode-review-exit-acks",
                daemon=True,
            )
            acks.start()
            acks.join(max(0.0, deadline - time.monotonic()))
            drained = drained and not acks.is_alive()
    except BaseException:  # pragma: no cover - shutdown is not a place to raise
        return False
    if not drained:
        log.warning(
            "vscode-review gave up after %.0fs: a snapshot or an ack did not finish",
            left,
        )
    return drained


def reset_state() -> None:
    """Forget everything: a plugin reload, or one test after another."""
    global _CTX, _LOOP, _BOX, _CARRIED, _WORKER, _TOKEN, _TOKEN_MISSING_LOGGED
    global _LAST_HEARTBEAT, _GENERATION
    with _LOCK:
        # Before anything is stopped: a snapshot running right now reads this
        # when it comes back, and has to see that its world has gone.
        _GENERATION += 1
        waiting = list(_PENDING_REVIEWS.values())
        _PENDING_REVIEWS.clear()
        registering = list(_REGISTERING.values())
        _REGISTERING.clear()
    for done in registering:
        # Whatever was going to register these is about to be thrown away;
        # a tool call waiting for one must not sit out its whole bound.
        done.set()
    for job in waiting:
        # A tool call is blocked on each of these. The work it was waiting
        # for is about to be thrown away, so it is told now rather than
        # sitting out the whole budget for an answer that is not coming.
        job.reloaded = True
        job.done.set()
    loop = _LOOP
    _LOOP = None
    if loop is not None:
        try:
            loop.stop()
        except Exception:  # pragma: no cover - stop() swallows its own
            log.exception("the review delivery loop could not be stopped")
    try:
        _WORKER.stop()
    except Exception:  # pragma: no cover - stop() swallows its own
        log.exception("the review background worker could not be stopped")
    with _LOCK:
        _SESSIONS.clear()
        _RUNNING.clear()
        _IGNORED.clear()
        _PINNED.clear()
        _BASE.clear()
        _LAST_TREE.clear()
        _POSTED.clear()
        _SEEN_AT.clear()
        _LAST_PRUNE.clear()
        # A request that arrived while the reload was stopping things was
        # taken by a worker that was not stopping yet, and the stop has just
        # thrown its job away. It is waiting for an answer nobody is going to
        # bring, so it is told the same thing the earlier waiters were.
        late = list(_PENDING_REVIEWS.values())
        _PENDING_REVIEWS.clear()
        late_registrations = list(_REGISTERING.values())
        _REGISTERING.clear()
    for job in late:
        job.reloaded = True
        job.done.set()
    for done in late_registrations:
        done.set()
    _BOX = PendingBox()
    _CARRIED = CarriedDeliveries()
    _WORKER = SessionWorker()
    _TOKEN = None
    _TOKEN_MISSING_LOGGED = False
    _LAST_HEARTBEAT = 0.0
    _CTX = None


def box() -> PendingBox:
    """The deliveries waiting for something to carry them."""
    return _BOX


def delivery_loop() -> DeliveryLoop | None:
    """This process's one delivery loop, once something has needed it."""
    return _LOOP


def snapshot_worker() -> SessionWorker:
    """The thread the end-of-turn snapshots are handed to."""
    return _WORKER


def sessions() -> dict[str, SessionInfo]:
    """A copy of what this process knows, for the delivery loop to read."""
    with _LOCK:
        return dict(_SESSIONS)


# --------------------------------------------------------------------------
# Settings, token, client
# --------------------------------------------------------------------------


def _setting(key: str, default: str) -> str:
    try:
        value = _CTX.get_config(key, default)
    except Exception:
        log.exception("the vscode-review setting %s could not be read", key)
        return default
    text = str(value or "").strip()
    return text or default


def broker_url() -> str:
    return _setting("broker_url", DEFAULT_BROKER_URL).rstrip("/")


def code_path() -> str:
    return _setting("code_path", "") or find_code()


@functools.lru_cache(maxsize=1)
def find_code() -> str:
    """The VS Code launcher, when ``code_path`` is not set.

    The usual install locations come first, then ``code`` on PATH. A per-user
    install comes before a machine-wide one everywhere.

    - Windows: ``code.cmd`` under ``%LOCALAPPDATA%``, then ``%ProgramFiles%``.
    - macOS: the app bundle in /Applications, then in ~/Applications.
    - Linux: the Windows install seen from WSL under /mnt/c. It is preferred
      to anything on PATH: inside a Remote-WSL terminal, ``code`` on PATH is
      the remote shim, which would open the repository in that remote window
      rather than the editor in front of the user.
    """
    if procutil.is_windows():
        for env_name, parts in WINDOWS_NATIVE_CODE_PATHS:
            root = os.environ.get(env_name)
            if root:
                candidate = os.path.join(root, *parts)
                if os.path.isfile(candidate):
                    return candidate
    elif procutil.is_macos():
        for raw in MACOS_CODE_PATHS:
            candidate = os.path.expanduser(raw)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    else:
        for pattern in WINDOWS_CODE_GLOBS:
            for candidate in sorted(glob.glob(pattern)):
                if os.access(candidate, os.X_OK):
                    return candidate
    return shutil.which("code") or "code"


def ref_retention_days() -> float:
    """How long a snapshot ref is kept. 0 or less turns pruning off.

    Read directly rather than through ``_setting``, which treats a falsy value
    as absent: here 0 is the setting, and it means never prune.
    """
    default = snapshot_module.DEFAULT_RETENTION_DAYS
    try:
        raw = _CTX.get_config("ref_retention_days", default)
    except Exception:
        log.exception("the vscode-review setting ref_retention_days could not be read")
        return default
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    try:
        days = float(raw)
    except (TypeError, ValueError):
        log.warning(
            "the vscode-review setting ref_retention_days is not a number: %r", raw
        )
        return snapshot_module.DEFAULT_RETENTION_DAYS
    return days if days > 0 else 0.0


def _unreachable() -> str:
    return f"review broker is not reachable at {broker_url()}"


def manage_broker() -> bool:
    """Whether this plugin may start (and replace) the broker itself."""
    try:
        raw = _CTX.get_config("manage_broker", True)
    except Exception:
        log.exception("the vscode-review setting manage_broker could not be read")
        return True
    if isinstance(raw, str):
        return raw.strip().lower() not in ("false", "no", "0", "off")
    return True if raw is None else bool(raw)


def ensure_broker(
    timeout: float = supervisor.DEFAULT_TIMEOUT, revived: list[bool] | None = None
) -> str | None:
    """Make sure the broker is up; None when it is, else why not. Never raises.

    ``revived`` is the supervisor's: see ``supervisor.ensure_broker``.
    """
    try:
        return supervisor.ensure_broker(
            timeout, url=broker_url(), manage=manage_broker(), revived=revived
        )
    except Exception as exc:
        log.exception("vscode-review could not check on the review broker")
        return f"the review broker could not be checked: {exc}"


_SUPERVISING = threading.Lock()


def start_broker_in_background() -> None:
    """Check on the broker from a daemon thread, for callers that must not wait.

    One at a time: a hook that finds no token on every turn must not pile up
    threads while the first one is still waiting for the broker to come up.
    """
    if not _SUPERVISING.acquire(blocking=False):
        return

    def run() -> None:
        try:
            ensure_broker()
        finally:
            _SUPERVISING.release()

    try:
        threading.Thread(target=run, name="vscode-review-broker", daemon=True).start()
    except BaseException:
        _SUPERVISING.release()
        raise


def _token(wait: bool = False) -> str | None:
    """The broker's shared secret, read once it exists.

    A missing token means the broker has never been started. The plugin
    starts it: a tool call (``wait``) waits for that, within the supervisor's
    bound, and reads the token again; a hook only sets it going in the
    background, so a later turn finds the token. When it still cannot be
    found, that is said once and then left alone.
    """
    global _TOKEN, _TOKEN_MISSING_LOGGED
    if _TOKEN is None:
        _TOKEN = load_token()
        if _TOKEN is None:
            if wait:
                ensure_broker()
                _TOKEN = load_token()
            else:
                start_broker_in_background()
        if _TOKEN is None and not _TOKEN_MISSING_LOGGED:
            _TOKEN_MISSING_LOGGED = True
            log.info("vscode-review is idle: %s", NO_TOKEN)
    return _TOKEN


def _client(wait: bool = False) -> BrokerClient | None:
    token = _token(wait)
    if token is None:
        return None
    return BrokerClient(broker_url(), token)


def _with_restart(call: Any) -> str:
    """Run a tool's body; if the broker is down, start it and try once more.

    It runs again only when both say the broker was down: the connection
    itself failed, and the supervisor found nothing answering and brought a
    broker back. A 5xx or a timeout came from a broker that had the request
    and may have stored it, and so did any failure while a broker was
    answering all along; a second run would post it twice, so those reach
    the caller as they are.
    """
    global _TOKEN
    try:
        return call()
    except BrokerDown:
        revived: list[bool] = []
        if ensure_broker(revived=revived) is not None or revived != [True]:
            raise
        # A broker started from nothing has a new token to read.
        _TOKEN = None
        return call()


def _ensure_loop(client: BrokerClient) -> DeliveryLoop | None:
    """Start this process's one delivery loop, the first time it is needed."""
    global _LOOP
    with _LOCK:
        if _LOOP is not None:
            return _LOOP
        loop = DeliveryLoop(
            client,
            None,
            sessions,
            _BOX,
            make_inject_idle(_CTX),
            # The loop's thread is already waiting on the broker, so the
            # heartbeat rides its poll cycle rather than a turn's hook.
            on_cycle=lambda: _heartbeat(client),
        )
        _LOOP = loop
    loop.start()
    return loop


# --------------------------------------------------------------------------
# Hooks
# --------------------------------------------------------------------------


def on_session_start(**kwargs: Any) -> None:
    """Note that a session is starting, and hand its registration over.

    Hermes fires this at the start of every turn, so the registration is an
    upsert and the base is recorded only the first time.

    The hook itself does no git and no HTTP. It carries neither a tool call
    id nor a turn id, so Hermes gates every session's call on the same key:
    a hook that is slow for one session makes the next session's be dropped
    rather than queued, leaving that session unknown for its whole turn. So
    the work goes to the session's own background thread, and everything
    that needs it either waits for it with a bound or queues behind it.
    """
    try:
        _on_session_start(kwargs)
    except Exception:
        log.exception("vscode-review could not start a session")
    return None


def _on_session_start(kwargs: dict[str, Any]) -> None:
    session_id = str(kwargs.get("session_id") or "")
    # Read where they still mean something: both are bound to the thread
    # Hermes called the hook on, and the registration runs on another.
    here = _cwd()
    with _LOCK:
        ignored = _IGNORED.get(session_id) == here
    if not session_id or ignored:
        return
    client = _client()
    if client is None:
        return
    # Started here, on the hook's thread: it makes a thread and no request,
    # and a delivery arriving mid-turn has to find a loop running already.
    _ensure_loop(client)

    key = bound_session_key()
    with _LOCK:
        _RUNNING[session_id] = True
        _SEEN_AT[session_id] = time.time()
        info = _SESSIONS.get(session_id)
        if info is not None:
            info.running = True
        done = _REGISTERING.get(session_id)
        if done is None:
            done = threading.Event()
            _REGISTERING[session_id] = done

    def register() -> None:
        _register_session(session_id, dict(kwargs), here, key, done)

    # Never coalesced: a registration a later turn's snapshot replaced would
    # leave the broker with no session to hang that snapshot on.
    if not _WORKER.submit(session_id, register, coalescable=False):
        _finish_registering(session_id, done)


def _register_session(
    session_id: str,
    kwargs: dict[str, Any],
    cwd: str,
    session_key: str,
    done: threading.Event,
) -> None:
    """Resolve the repository and upsert the session. On the worker's thread."""
    try:
        with _LOCK:
            if _IGNORED.get(session_id) == cwd:
                return
            previous = _SESSIONS.get(session_id)
        client = _client()
        if client is None:
            return
        moved = previous is not None and bool(cwd) and previous.cwd != cwd
        root = (
            previous.repo_root
            if previous is not None and not moved
            else _root_for(session_id, cwd)
        )
        if not root:
            # Not a repository: not spoken about again while it stays here.
            with _LOCK:
                _IGNORED[session_id] = cwd
                if moved:
                    _forget_repo(session_id)
            log.debug("vscode-review ignores session %s: %s", session_id, NOT_A_REPO)
            return
        with _LOCK:
            _IGNORED.pop(session_id, None)
            if previous is not None and root != previous.repo_root:
                # Moved to another repository: its diffs start over against
                # that repository's own HEAD, not the old one's commit.
                _forget_repo(session_id)
                previous = None

        info = SessionInfo.from_hook(
            _CTX, kwargs, previous, repo_root=root, session_key=session_key, cwd=cwd
        )
        with _LOCK:
            base = _BASE.get(session_id)
            if base is None:
                base = head(root)
                _BASE[session_id] = base
            # The turn may already have ended while this waited its turn, so
            # the hooks' record of it wins over what the session started as.
            info.running = _RUNNING.get(session_id, True)
            _SESSIONS[session_id] = info
    finally:
        # Before the upsert: what waits on this needs the session, not the
        # broker's acknowledgement of it.
        _finish_registering(session_id, done)
    _register(client, info, base)


def _finish_registering(session_id: str, done: threading.Event) -> None:
    """Let go of whoever is waiting for this session to be known."""
    with _LOCK:
        if _REGISTERING.get(session_id) is done:
            del _REGISTERING[session_id]
    done.set()


def _await_registration(session_id: str, timeout: float = REGISTRATION_WAIT) -> None:
    """Wait, with a bound, for a registration this session already has queued."""
    with _LOCK:
        done = _REGISTERING.get(session_id)
    if done is None:
        return
    if not done.wait(timeout):
        log.debug("vscode-review: session %s is still being registered", session_id)


def _root_for(session_id: str, cwd: str) -> str:
    """The repository a session in ``cwd`` is about: its pin, else ``cwd``'s."""
    with _LOCK:
        pinned = _PINNED.get(session_id)
        if pinned is not None and pinned[0] != cwd:
            # The workspace moved since the pin: where it is now wins.
            del _PINNED[session_id]
            pinned = None
    return pinned[1] if pinned is not None else repo_root(cwd)


def _point_session(kwargs: dict[str, Any], repo: str, base: str) -> str | None:
    """Point the session at ``repo`` and/or diff it from ``base``. An error, or None."""
    session_id = str(kwargs.get("session_id") or "")
    if not session_id:
        return "this session has no id, so it cannot be reviewed"
    _await_registration(session_id)
    here = _cwd()
    if repo:
        target = repo_root(os.path.expanduser(repo))
        if not target:
            return f"{repo} is not inside a git repository"
    else:
        with _LOCK:
            known = _SESSIONS.get(session_id)
        target = known.repo_root if known is not None else _root_for(session_id, here)
        if not target:
            return NOT_A_REPO
    start = ""
    if base:
        start = merge_base(target, base)
        if not start:
            return f"{base} is not a commit that shares history with HEAD in {target}"
    with _LOCK:
        _IGNORED.pop(session_id, None)
        known = _SESSIONS.get(session_id)
        if known is not None and known.repo_root != target:
            _forget_repo(session_id)
        if repo:
            _PINNED[session_id] = (here, target)
        if start:
            _BASE[session_id] = start
    return None


def _forget_repo(session_id: str) -> None:
    """Drop what was known about a session's old repository. Under ``_LOCK``."""
    _SESSIONS.pop(session_id, None)
    _BASE.pop(session_id, None)
    _LAST_TREE.pop(session_id, None)
    _POSTED.discard(session_id)


def _register(client: BrokerClient, info: SessionInfo, base: str | None) -> None:
    """Upsert the session with the broker, and make sure deliveries can land.

    The broker knows nothing of a session until this is sent, and answers a
    snapshot for an unknown one with a 404, so every path that comes to know
    a session goes through here.
    """
    _ensure_loop(client)
    try:
        client.register_session(info.to_payload(client.process_id, base or None))
    except (BrokerUnavailable, BrokerError) as exc:
        log.warning(
            "vscode-review could not register session %s: %s", info.session_id, exc
        )


def pre_llm_call(**kwargs: Any) -> None:
    """A turn is running, so a delivery rides a tool result rather than an inject."""
    try:
        session_id = str(kwargs.get("session_id") or "")
        with _LOCK:
            if session_id in _RUNNING or session_id in _SESSIONS:
                _RUNNING[session_id] = True
                _SEEN_AT[session_id] = time.time()
            info = _SESSIONS.get(session_id)
            if info is not None:
                info.running = True
    except Exception:
        log.exception("vscode-review could not mark a turn as running")
    return None


def tool_execution(**kwargs: Any) -> Any:
    """Run the tool, then append anything boxed for this session to its result.

    This is middleware rather than a ``transform_tool_result`` hook because
    Hermes hands every such hook the same original result and keeps the first
    string any of them returns: another plugin's transform would silently
    drop the review, and the model would never see a comment the sidebar
    calls delivered. Middleware wraps the execution itself, so the appended
    text *is* the tool's result, and every later transform sees it.
    """
    next_call = kwargs.get("next_call")
    if not callable(next_call):
        # Hermes always passes it; a chain that does not is not ours to run.
        raise TypeError("vscode-review: tool_execution middleware needs next_call")
    result = next_call()
    try:
        return _carry_on_result(result, str(kwargs.get("session_id") or ""))
    except Exception:
        log.exception("vscode-review could not carry a delivery on a tool result")
        return result


def _carry_on_result(result: Any, session_id: str) -> Any:
    """The carried result, or the tool's own when there is nothing to carry.

    A result that is not text is left alone: appending to it would change
    what the tool returned, so the review waits in the box for one that is.
    """
    if _LOOP is None or not session_id or not isinstance(result, str):
        return result
    carried = carry_mid_turn(_BOX, _CARRIED, session_id, result)
    return result if carried is None else carried


def llm_request(**kwargs: Any) -> None:
    """Ack the carried deliveries whose marker is in the request going out.

    Read-only: returning None leaves the payload exactly as Hermes built it.
    This is the first moment the review is known to have reached the model —
    ``apply_llm_request_middleware`` is handed the provider kwargs themselves,
    with the whole message list, immediately before the request is sent — so
    it is where a carry becomes a delivery.
    """
    try:
        loop = _LOOP
        if loop is None or not _CARRIED.waiting():
            return None
        confirm_carried(_CARRIED, loop.acks, request_text(kwargs.get("request")))
    except Exception:
        log.exception("vscode-review could not confirm a carried delivery")
    return None


def post_llm_call(**kwargs: Any) -> None:
    """The turn is over: hand anything boxed over, and ask for a snapshot.

    Hermes waits on this hook and gives up on the callback - for every session
    in the process - if it takes too long, so the snapshot and its post run on
    a background thread and only the bookkeeping happens here.
    """
    try:
        _post_llm_call(kwargs)
    except Exception:
        log.exception("vscode-review could not finish a turn")
    return None


def _post_llm_call(kwargs: dict[str, Any]) -> None:
    session_id = str(kwargs.get("session_id") or "")
    with _LOCK:
        info = _SESSIONS.get(session_id)
        # A session whose registration is still queued is a known session:
        # the snapshot goes behind that job rather than being dropped.
        if info is None and session_id not in _REGISTERING:
            return
        _RUNNING[session_id] = False
        if info is not None:
            info.running = False
        _SEEN_AT[session_id] = time.time()

    client = _client()
    if client is None:
        return

    loop = _LOOP
    if loop is not None and info is not None:
        # Anything carried on a tool result that never went out was not
        # delivered, whatever the sidebar would like to say; it goes back in
        # the box first, so the flush below can own it like any other.
        rebox_unconfirmed(_BOX, _CARRIED, session_id)
        # Cheap, and it has to settle before the turn ends: a delivery that
        # misses this inject waits for a tool call that may never come.
        flush_at_turn_end(_BOX, loop.acks, info, make_inject_idle(_CTX))

    turn_id = kwargs.get("turn_id")
    _WORKER.submit(
        session_id, lambda: _snapshot_in_background(client, session_id, turn_id)
    )


def _snapshot_in_background(
    client: BrokerClient, session_id: str, turn_id: Any
) -> None:
    """The end-of-turn snapshot, off the hook's thread. Never raises.

    The session is read here rather than passed in: this job can be queued
    behind the registration that first resolves it, and what that job wrote
    is what this one has to snapshot.
    """
    with _LOCK:
        info = _SESSIONS.get(session_id)
    if info is None:
        # The registration ahead of this decided there was nothing to review.
        return
    try:
        _snapshot_and_post(client, info, turn_id=turn_id)
    except (BrokerUnavailable, BrokerError) as exc:
        log.warning("vscode-review could not post a snapshot: %s", exc)
        return
    except Exception:
        log.exception("vscode-review could not snapshot the end of a turn")
        return
    # Only once the turn's own work is done, and only here: this is the one
    # path that is already off the hook's thread and in no hurry. A review
    # request has a tool call waiting on its thread and must never pay for it.
    maybe_prune_refs(info.repo_root or "")


def maybe_prune_refs(repo: str, now: float | None = None) -> bool:
    """Prune ``repo``'s old snapshot refs, at most once a day per process.

    Returns whether the prune ran. The deletion is cheap but not free, and
    nothing a day's worth of refs does is urgent, so each repository is
    visited once and then left alone until tomorrow.
    """
    if not repo:
        return False
    days = ref_retention_days()
    if days <= 0:
        return False
    moment = time.time() if now is None else now
    with _LOCK:
        if moment - _LAST_PRUNE.get(repo, 0.0) < PRUNE_EVERY:
            return False
        # Recorded before the prune, not after: a prune that fails or times
        # out must not be retried on every turn for the rest of the day.
        _LAST_PRUNE[repo] = moment
    try:
        snapshot_module.prune_refs(repo, max_age_days=days, now=moment)
    except Exception:  # pragma: no cover - prune_refs swallows its own
        log.exception("vscode-review could not prune the snapshot refs of %s", repo)
    return True


def _heartbeat(client: BrokerClient) -> None:
    """Tell the broker which sessions this process still answers for.

    Called from the delivery loop's own thread, where an unanswering broker
    costs nothing but the poll that was going to wait anyway.
    """
    global _LAST_HEARTBEAT
    now = time.time()
    with _LOCK:
        if now - _LAST_HEARTBEAT < HEARTBEAT_EVERY:
            return
        _LAST_HEARTBEAT = now
        for session_id, seen in list(_SEEN_AT.items()):
            if now - seen > SESSION_TTL:
                del _SEEN_AT[session_id]
        alive = sorted(_SEEN_AT)
    if not alive:
        return
    try:
        client.heartbeat(client.process_id, alive)
    except (BrokerUnavailable, BrokerError) as exc:
        log.debug("vscode-review heartbeat failed: %s", exc)


# --------------------------------------------------------------------------
# Snapshots
# --------------------------------------------------------------------------


def _snapshot_and_post(
    client: BrokerClient,
    info: SessionInfo,
    turn_id: Any = None,
    review_requested: bool = False,
    note: str | None = None,
    paths: list[str] | None = None,
) -> tuple[SnapshotResult, dict[str, Any]] | None:
    """Snapshot the tree and post it, unless there is nothing new to say.

    A snapshot that failed or timed out, and one the broker has already been
    told about, both return None. A review request is an explicit act, so it is
    posted whether the tree moved or not.
    """
    session_id = info.session_id
    with _LOCK:
        base = _BASE.get(session_id, "")
        generation = _GENERATION
    # Unique per session across processes and worktrees; the broker numbers
    # its own snapshots, this only has to name a ref nothing else holds.
    seq = int(time.time() * 1000)
    result, effective, base_moved = end_of_turn_snapshot(
        info.repo_root or "", session_id, seq, base
    )
    with _LOCK:
        reloaded = _GENERATION != generation
    if reloaded:
        # A reload happened while git was working. Posting now would put a
        # dead session back in the sidebar and write state that was cleared.
        log.debug("vscode-review: a snapshot from before a reload was dropped")
        return None
    if effective is not None:
        with _LOCK:
            _BASE[session_id] = effective
    if result is None:
        log.warning("vscode-review: snapshot skipped for session %s", session_id)
        return None

    if not review_requested:
        with _LOCK:
            unchanged = _LAST_TREE.get(session_id) == result.tree
            never_posted = session_id not in _POSTED
        if unchanged:
            log.debug("vscode-review: tree unchanged, nothing posted")
            return None
        if not result.files and never_posted:
            # A chat that has changed nothing stays out of the sidebar.
            log.debug("vscode-review: no changes yet, nothing posted")
            return None

    stored = client.post_snapshot(
        session_id,
        {
            "tree_oid": result.tree,
            "base_commit": effective or None,
            "files": [
                {"status": f.status, "path": f.path, "old_path": f.old_path}
                for f in result.files
            ],
            "review_requested": bool(review_requested),
            "base_moved": bool(base_moved),
            "truncated": bool(result.truncated),
            "total_files": int(result.total_files),
            "turn_id": str(turn_id) if turn_id else None,
            "note": note or None,
            "paths": [str(p) for p in paths] if paths else None,
        },
    )
    with _LOCK:
        _LAST_TREE[session_id] = result.tree
        _POSTED.add(session_id)
    return result, stored


def _snapshot_for_review(
    client: BrokerClient,
    info: SessionInfo,
    note: str | None = None,
    paths: list[str] | None = None,
) -> tuple[tuple[SnapshotResult, dict[str, Any]] | None, bool, bool]:
    """Take the review request's snapshot on this session's worker thread.

    The broker numbers snapshots as they arrive, so a snapshot still running
    for this session would otherwise land after this one and become the
    latest, carrying an older tree than the one the model just asked to have
    reviewed. Queueing here puts the two in the order they were asked for,
    and this call waits so the tool can still answer with the broker's own
    sequence number.

    Returns the snapshot, whether the wait ran out, and whether a reload took
    the work away. A snapshot that is still going when the wait ends is not
    cancelled: it posts when it can, with the review request on it.
    """
    session_id = info.session_id
    with _LOCK:
        waiting = _PENDING_REVIEWS.get(session_id)
        if waiting is not None and not waiting.done.is_set():
            # This session has already asked and is still waiting. One human
            # request is one review, however many times the model tries.
            if not waiting.started:
                waiting.note = note
                waiting.paths = paths
            state, mine = waiting, False
        else:
            state, mine = _ReviewJob(note, paths), True
            _PENDING_REVIEWS[session_id] = state

    if mine:
        try:
            taken = _WORKER.submit(
                session_id, _review_job(client, info, state), coalescable=False
            )
        except BaseException as exc:
            # The handover itself failed - a process at its thread ceiling
            # raises rather than refusing - so nothing is ever going to run
            # this job. It must not be left for the next call to join.
            state.error = exc
            _release_review(session_id, state)
            raise
        if not taken:
            state.reloaded = True
            _release_review(session_id, state)
            return None, False, True

    if not state.done.wait(REVIEW_SNAPSHOT_WAIT):
        return None, True, False
    if state.reloaded:
        return None, False, True
    if state.error is not None:
        raise state.error
    return state.made, False, False


def _release_review(session_id: str, state: _ReviewJob) -> None:
    """Take this job out of the pending ones and let its waiters go.

    Every way a review job can end goes through here, because a job left in
    ``_PENDING_REVIEWS`` with its event unset is one the next call joins and
    waits out the whole budget for.
    """
    with _LOCK:
        if _PENDING_REVIEWS.get(session_id) is state:
            del _PENDING_REVIEWS[session_id]
    state.done.set()


def _review_job(client: BrokerClient, info: SessionInfo, state: _ReviewJob) -> Any:
    """The snapshot itself, as the worker thread will run it."""
    session_id = info.session_id

    def job() -> None:
        try:
            with _LOCK:
                # From here the note is settled: a retry arriving now is
                # asking about a snapshot that is already being taken.
                state.started = True
                note, paths = state.note, state.paths
            state.made = _snapshot_and_post(
                client, info, review_requested=True, note=note, paths=paths
            )
        except BaseException as exc:  # re-raised on whoever is waiting
            state.error = exc
        finally:
            _release_review(session_id, state)

    return job


# --------------------------------------------------------------------------
# Tool handlers
# --------------------------------------------------------------------------


def review_request(args: dict[str, Any], **kwargs: Any) -> str:
    """Snapshot the tree, post it as a review request, open VS Code."""
    try:
        return _with_restart(lambda: _review_request(args, kwargs))
    except BrokerUnavailable:
        return _fail(_unreachable())
    except BrokerError as exc:
        return _fail(str(exc))
    except Exception as exc:
        log.exception("review_request failed")
        return _fail(f"review_request failed: {exc}")


def _review_request(args: dict[str, Any], kwargs: dict[str, Any]) -> str:
    client = _client(wait=True)
    if client is None:
        return _fail(NO_TOKEN)
    repo = str(args.get("repo") or "").strip()
    base = str(args.get("base") or "").strip()
    if repo or base:
        pointed = _point_session(kwargs, repo, base)
        if pointed is not None:
            return _fail(pointed)
    info, error = _session_for(kwargs)
    if info is None:
        return _fail(error or NOT_A_REPO)

    paths = args.get("paths") or None
    if paths is not None and not isinstance(paths, list):
        return _fail("paths must be a list of repository-relative file paths")
    note = str(args.get("note") or "").strip()

    made, timed_out, reloaded = _snapshot_for_review(
        client,
        info,
        note=note or None,
        paths=[str(p) for p in paths] if paths else None,
    )
    if reloaded:
        return _fail(RELOADED)
    if timed_out:
        # The snapshot is still coming, and it carries the review request,
        # so the editor opens on it either way. Saying "try again" would
        # only ask a second time for the review already on its way.
        slow: dict[str, Any] = {
            "success": True,
            "pending": True,
            "message": SNAPSHOT_PENDING,
        }
        still_shut = _open_editor(info.repo_root or "")
        if still_shut is not None:
            slow["editor_error"] = still_shut
        return json.dumps(slow)
    if made is None:
        return _fail(SNAPSHOT_FAILED)
    result, stored = made

    answer: dict[str, Any] = {
        "success": True,
        "snapshot_seq": int(stored.get("seq") or 0),
        "files": len(result.files),
        "truncated": bool(result.truncated),
    }
    failed = _open_editor(info.repo_root or "")
    if failed is not None:
        answer["editor_error"] = failed
    return json.dumps(answer)


def review_reply(args: dict[str, Any], **kwargs: Any) -> str:
    """Answer one of the user's threads, and optionally resolve it."""
    try:
        return _with_restart(lambda: _review_reply(args, kwargs))
    except BrokerUnavailable:
        return _fail(_unreachable())
    except BrokerError as exc:
        return _fail(str(exc))
    except Exception as exc:
        log.exception("review_reply failed")
        return _fail(f"review_reply failed: {exc}")


def _review_reply(args: dict[str, Any], kwargs: dict[str, Any]) -> str:
    client = _client(wait=True)
    if client is None:
        return _fail(NO_TOKEN)
    thread_id = str(args.get("thread_id") or "").strip()
    if not thread_id:
        return _fail("thread_id is required")
    body = str(args.get("body") or "")
    if not body.strip():
        return _fail("body is required: a reply has to say something")
    resolve = bool(args.get("resolve"))

    client.reply(thread_id, body, resolve)
    return json.dumps(
        {
            "success": True,
            "thread_status": _thread_status(client, kwargs, thread_id, resolve),
        }
    )


def review_threads(args: dict[str, Any], **kwargs: Any) -> str:
    """List this session's review threads and the whole exchange on each."""
    try:
        return _with_restart(lambda: _review_threads(args, kwargs))
    except BrokerUnavailable:
        return _fail(_unreachable())
    except BrokerError as exc:
        return _fail(str(exc))
    except Exception as exc:
        log.exception("review_threads failed")
        return _fail(f"review_threads failed: {exc}")


def _review_threads(args: dict[str, Any], kwargs: dict[str, Any]) -> str:
    client = _client(wait=True)
    if client is None:
        return _fail(NO_TOKEN)
    info, error = _session_for(kwargs)
    if info is None:
        return _fail(error or NOT_A_REPO)
    status = str(args.get("status") or "open")
    if status not in THREAD_STATUSES:
        return _fail(f"unknown status: {status}")

    rows = client.threads(info.session_id, status)
    return json.dumps({"success": True, "threads": [_thread_view(r) for r in rows]})


# --------------------------------------------------------------------------
# Tool helpers
# --------------------------------------------------------------------------


def _fail(error: str) -> str:
    return json.dumps({"success": False, "error": error})


def _cwd() -> str:
    try:
        return str(_CTX.session_cwd() or "")
    except Exception:
        log.exception("vscode-review could not read the session's directory")
        return ""


def _session_for(
    kwargs: dict[str, Any], remember: bool = True
) -> tuple[SessionInfo | None, str | None]:
    """The session a tool call belongs to, resolving it if the hooks have not.

    A tool can run in a session this process never saw start - a plugin loaded
    mid-session, a reload, or a turn whose hook Hermes skipped - so the same
    work the hook does is done here, registration included, rather than
    telling the model it has no session or letting the broker 404 it.

    ``remember`` is what separates using a session from merely asking about
    one: a read-back passes False and leaves this process exactly as it found
    it.
    """
    session_id = str(kwargs.get("session_id") or "")
    if session_id:
        # A hook has already handed this session's registration over; doing
        # the same work again here would race it to the broker.
        _await_registration(session_id)
    here = _cwd()
    with _LOCK:
        if session_id:
            known = _SESSIONS.get(session_id)
        else:
            known = next(iter(_SESSIONS.values())) if len(_SESSIONS) == 1 else None
        ignored = bool(session_id) and _IGNORED.get(session_id) == here
    # A session whose workspace has moved since it was registered is resolved
    # again, so its tools speak about the repository it is in now.
    if known is not None and not (here and known.cwd and known.cwd != here):
        return known, None
    if ignored:
        return None, NOT_A_REPO

    root = _root_for(session_id, here) if session_id else repo_root(here)
    if not root:
        if remember and session_id:
            with _LOCK:
                _IGNORED[session_id] = here
        return None, NOT_A_REPO
    if remember and known is not None and known.repo_root != root:
        with _LOCK:
            _forget_repo(known.session_id)

    info = SessionInfo.from_hook(_CTX, dict(kwargs), None, repo_root=root)
    if not info.session_id:
        return None, "this session has no id, so it cannot be reviewed"
    if not remember:
        return info, None
    with _LOCK:
        _SESSIONS[info.session_id] = info
        base = _BASE.setdefault(info.session_id, head(root))
        _SEEN_AT[info.session_id] = time.time()

    client = _client()
    if client is not None:
        _register(client, info, base)
    return info, None


def _open_editor(root: str) -> str | None:
    """Open the repository in VS Code. Returns the reason it could not be."""
    try:
        subprocess.Popen(
            [code_path(), str(root)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **procutil.own_group_kwargs(),
        )
    except OSError as exc:
        log.warning("vscode-review could not launch VS Code: %s", exc)
        return f"could not launch VS Code at {code_path()}: {exc}"
    return None


def _thread_status(
    client: BrokerClient, kwargs: dict[str, Any], thread_id: str, resolve: bool
) -> str:
    """What the thread's status is now the reply has landed.

    The reply route answers with the comment, so the status is read back. The
    reply itself has already succeeded, so a broker that fails this second call
    costs the exact status, not the tool.
    """
    assumed = "resolved" if resolve else "open"
    # A read: it must not be able to decide the session is unreviewable, nor
    # register one, as a side effect of looking a status up.
    info, _ = _session_for(kwargs, remember=False)
    if info is None:
        return assumed
    try:
        rows = client.threads(info.session_id, "all")
    except (BrokerUnavailable, BrokerError) as exc:
        log.debug("vscode-review could not read back thread %s: %s", thread_id, exc)
        return assumed
    for row in rows:
        if str(row.get("id") or "") == thread_id:
            return str(row.get("status") or assumed)
    return assumed


def _thread_view(row: dict[str, Any]) -> dict[str, Any]:
    """One thread as the model needs it: where it is, and what was said."""
    return {
        "id": str(row.get("id") or ""),
        "path": str(row.get("path") or ""),
        "side": str(row.get("side") or ""),
        "start_line": int(row.get("start_line") or 0),
        "end_line": int(row.get("end_line") or 0),
        "status": str(row.get("status") or ""),
        "anchor_text": str(row.get("anchor_text") or ""),
        "comments": [
            {"author": str(c.get("author") or ""), "body": str(c.get("body") or "")}
            for c in (row.get("comments") or [])
        ],
    }


# --------------------------------------------------------------------------
# What register() wires up
# --------------------------------------------------------------------------

HOOKS = (
    ("on_session_start", on_session_start),
    ("pre_llm_call", pre_llm_call),
    ("post_llm_call", post_llm_call),
)

#: The carrier is middleware, not a hook: it has to own the tool's result
#: rather than compete for it, and it has to see the request that proves the
#: model was given the review.
MIDDLEWARE = (
    ("tool_execution", tool_execution),
    ("llm_request", llm_request),
)

TOOLS = (
    {
        "name": "review_request",
        "handler": review_request,
        "description": (
            "Show the user the current diff in VS Code. Call this when the work is"
            " ready for them to review, or whenever they ask to see the diff, the"
            " changes or what you did. It snapshots the working tree, posts it"
            " to the review broker and opens the repository in VS Code; their"
            " comments come back to this session as a review message. If it"
            " answers pending, the editor is already open and the snapshot is"
            " still being taken: it will appear in Hermes Reviews on its own,"
            " so there is no need to call it again."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "note": {
                    "type": "string",
                    "description": "One line telling the user what to look at.",
                },
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Repository-relative paths to open first. Omit to let"
                        " them pick from the whole snapshot."
                    ),
                },
                "repo": {
                    "type": "string",
                    "description": (
                        "Absolute path of the repository or git worktree the"
                        " work is in, when that is not your working directory"
                        " (e.g. you edited a separate worktree). Later turns"
                        " keep snapshotting it."
                    ),
                },
                "base": {
                    "type": "string",
                    "description": (
                        "Branch or commit to diff from, e.g. origin/main, so"
                        " committed work on the branch shows too. Omit to show"
                        " the changes since this session started."
                    ),
                },
            },
            "required": [],
        },
    },
    {
        "name": "review_reply",
        "handler": review_reply,
        "description": (
            "Answer one review thread. When a review message arrives, reply on"
            " EVERY thread in it, including the ones you disagree with or did"
            " not act on, and set resolve to true only for the threads whose"
            " code you actually changed. The code may have moved since the"
            " snapshot the user commented on, so find it by the quoted code"
            " rather than by the line numbers."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "thread_id": {
                    "type": "string",
                    "description": "The thread's id, as the review message gives it.",
                },
                "body": {"type": "string", "description": "The reply to the user."},
                "resolve": {
                    "type": "boolean",
                    "description": "True only when you changed the code this thread is about.",
                },
            },
            "required": ["thread_id", "body"],
        },
    },
    {
        "name": "review_threads",
        "handler": review_threads,
        "description": (
            "List this session's review threads with the whole exchange on"
            " each, so you can see what is still open and what was already"
            " answered. The quoted code in each thread is how to locate it:"
            " the file may have changed since it was written."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": list(THREAD_STATUSES),
                    "description": "Which threads to list. Defaults to open.",
                }
            },
            "required": [],
        },
    },
)
