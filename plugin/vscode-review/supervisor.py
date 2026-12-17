"""Start, upgrade and watch the review broker from inside Hermes.

Stdlib only, and no imports from the rest of the plugin: this file is also
loaded on its own (by path) where only it is needed.

Every Hermes process runs the plugin - the gateway, each CLI session, each
kanban worker - so any of them may find the broker missing and start it.
``ensure_broker`` is how they agree:

* a broker that answers ``GET /v1/health`` with this plugin's version or a
  newer one (or with a version that does not parse) is used as it is;
* an older one is asked to stop (``POST /v1/shutdown``) and replaced, but only
  when the vendored version is strictly newer, so processes running different
  plugin versions never take turns replacing each other;
* a port that answers without a health route (a broker from before it
  existed) cannot be stopped from here: that is reported, and nothing is
  spawned, because the port is taken and a new broker could not bind it;
* nothing answering: one process wins ``<home>/spawn.lock`` and starts
  ``python -m hermes_review_broker serve`` detached from itself; the others
  wait for it to come up.

Spawning happens only for a loopback ``broker_url`` and while the plugin's
``manage_broker`` setting is on. Otherwise the broker is only probed. A
process makes at most one attempt every ``RETRY_EVERY`` seconds, so a broker
that cannot start is not restarted on every turn.
"""

from __future__ import annotations

import atexit
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

log = logging.getLogger("vscode_review")

PLUGIN_DIR = Path(__file__).resolve().parent
BROKER_PACKAGE = "hermes_review_broker"
SERVICE = "hermes-review-broker"
HEALTH_PATH = "/v1/health"
STOP_PATH = "/v1/shutdown"

DEFAULT_URL = "http://127.0.0.1:47913"
DEFAULT_PORT = 47913
DEFAULT_HOME = "~/.hermes/plugin-data/vscode-review"
DEFAULT_TIMEOUT = 8.0
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})

#: At most one start (or stop) attempt per process in this many seconds.
RETRY_EVERY = 30.0
#: A spawn lock older than this belongs to a process that died holding it.
STALE_LOCK_SECONDS = 30.0
#: ``broker.log`` is moved to ``broker.log.1`` once it grows past this.
LOG_LIMIT = 1024 * 1024
#: One health probe; a broker that cannot answer this fast is not usable.
PROBE_TIMEOUT = 2.0
POLL_EVERY = 0.1

#: Windows process creation flags, spelled out: ``subprocess`` only defines
#: them on Windows.
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200

NO_AIOHTTP = "the review broker needs aiohttp in Hermes's Python"

_VERSION_RE = re.compile(r"""^__version__\s*=\s*["']([^"']+)["']""", re.MULTILINE)

# -- process state -----------------------------------------------------------

#: Serializes this process's own callers; other processes meet at the lock file.
_GUARD = threading.Lock()
_LAST_ATTEMPT: float | None = None
_LAST_REASON: str | None = None
_AIOHTTP_REPORTED = False
#: Brokers this process started, kept so they are reaped when they exit.
_SPAWNED: list[subprocess.Popen[Any]] = []


def reset() -> None:
    """Forget the rate limit and what was reported: a test, or a reload."""
    global _LAST_ATTEMPT, _LAST_REASON, _AIOHTTP_REPORTED
    _LAST_ATTEMPT = None
    _LAST_REASON = None
    _AIOHTTP_REPORTED = False


def spawned() -> list[subprocess.Popen[Any]]:
    """The brokers this process started that have not been reaped yet."""
    return list(_SPAWNED)


# -- versions ----------------------------------------------------------------


def vendored_version() -> str:
    """The version of the broker package shipped next to this file.

    Read from its source rather than imported: the plugin runs in Hermes's
    interpreter and never imports the broker (or aiohttp) itself.
    """
    source = (PLUGIN_DIR / BROKER_PACKAGE / "__init__.py").read_text(encoding="utf-8")
    match = _VERSION_RE.search(source)
    if match is None:  # pragma: no cover - a broken checkout
        raise RuntimeError(f"no __version__ in {BROKER_PACKAGE}/__init__.py")
    return match.group(1)


def parse_version(text: Any) -> tuple[int, ...] | None:
    """``"0.2.0"`` -> ``(0, 2, 0)``; anything not dotted integers -> None."""
    parts = str(text or "").strip().split(".")
    try:
        return tuple(int(part) for part in parts)
    except ValueError:
        return None


# -- talking to whatever is on the port --------------------------------------


class Health:
    """What the broker URL answered.

    ``kind`` is ``"down"`` (nothing answered), ``"ours"`` (this service, with
    ``version`` and ``pid``) or ``"other"`` (something answered, but not with
    this service's health: a broker from before the route existed, or another
    program on the port). ``status`` is the HTTP status for ``"other"``.
    """

    def __init__(self, kind: str, version: str = "", pid: int = 0, status: int = 0) -> None:
        self.kind = kind
        self.version = version
        self.pid = pid
        self.status = status

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Health({self.kind!r}, version={self.version!r}, status={self.status})"


def probe(url: str, timeout: float = PROBE_TIMEOUT) -> Health:
    """``GET /v1/health``, which needs no token."""
    try:
        with urllib.request.urlopen(url.rstrip("/") + HEALTH_PATH, timeout=timeout) as reply:
            raw = reply.read()
            status = reply.status
    except urllib.error.HTTPError as exc:
        exc.close()
        return Health("other", status=exc.code)
    except Exception:
        # Refused, reset, timed out, half an answer: nothing usable is there.
        return Health("down")
    try:
        body = json.loads(raw)
    except ValueError:
        return Health("other", status=status)
    if not isinstance(body, dict) or body.get("service") != SERVICE:
        return Health("other", status=status)
    try:
        pid = int(body.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    return Health("ours", version=str(body.get("version") or ""), pid=pid)


def is_current(health: Health) -> bool:
    """Ours, and at least as new as the broker this plugin ships.

    A version that does not parse (``0.3.0rc1``, a dev build) counts as
    current: it cannot be shown to be older, and stopping it could replace
    a newer build with an older one.
    """
    if health.kind != "ours":
        return False
    theirs = parse_version(health.version)
    return theirs is None or theirs >= (parse_version(vendored_version()) or ())


def request_stop(url: str, token: str | None, timeout: float = PROBE_TIMEOUT) -> bool:
    """Ask the broker to stop. True when it said it would."""
    if not token:
        return False
    request = urllib.request.Request(url.rstrip("/") + STOP_PATH, data=b"{}", method="POST")
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            return 200 <= reply.status < 300
    except urllib.error.HTTPError as exc:
        exc.close()
        return False
    except Exception:
        return False


def read_token(home: Path) -> str | None:
    try:
        text = (home / "token").read_text(encoding="utf-8")
    except OSError:
        return None
    return text.strip() or None


# -- the spawn lock ----------------------------------------------------------


#: Spawn locks this process holds, let go of at exit if still held then.
_HELD: set[Path] = set()


def pid_alive(pid: int) -> bool:
    """Whether a process with this pid exists. True when that cannot be told."""
    if pid <= 0:
        return True
    if os.name == "nt":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # it exists, but belongs to someone else
    return True


def _windows_pid_alive(pid: int) -> bool:  # pragma: no cover - Windows only
    # os.kill(pid, 0) would terminate it there: ask OpenProcess instead.
    try:
        import ctypes

        kernel32 = getattr(ctypes, "windll").kernel32  # only defined on Windows
        query_limited_information = 0x1000
        error_invalid_parameter = 87
        still_active = 259
        handle = kernel32.OpenProcess(query_limited_information, False, pid)
        if not handle:
            return kernel32.GetLastError() != error_invalid_parameter
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return True


def _lock_owner(text: str) -> int:
    """The pid a lock file names; 0 when it names none."""
    try:
        return int(text.split()[0])
    except (IndexError, ValueError):
        return 0


def acquire_lock(home: Path, now: float | None = None) -> bool:
    """Take ``<home>/spawn.lock``; False when a live holder has it.

    A lock whose recorded pid is not running is taken over at once. A lock
    older than ``STALE_LOCK_SECONDS`` is taken over too, as a backstop for a
    pid that cannot be read or was reused: its holder died between taking it
    and letting go, and would otherwise block every start.
    """
    path = home / "spawn.lock"
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            current = time.time() if now is None else now
            try:
                age = current - path.stat().st_mtime
                seen = path.read_text(encoding="utf-8")
            except FileNotFoundError:
                continue  # its holder just let go: try again
            owner = _lock_owner(seen)
            if owner and not pid_alive(owner):
                log.info("vscode-review takes over the spawn lock of exited pid %d", owner)
            elif age > STALE_LOCK_SECONDS:
                log.info("vscode-review takes over a stale broker spawn lock (%.0fs old)", age)
            else:
                return False
            _remove_if_unchanged(path, seen)
            continue
        try:
            os.write(fd, f"{os.getpid()} {time.time():.3f}\n".encode())
        finally:
            os.close(fd)
        _HELD.add(home)
        return True
    return False


def _remove_if_unchanged(path: Path, seen: str) -> None:
    """Remove the lock only if it still says what was judged stale.

    Narrows the window in which a process removes a lock that another one
    took over a moment earlier.
    """
    try:
        if path.read_text(encoding="utf-8") == seen:
            path.unlink()
    except FileNotFoundError:
        pass


def release_lock(home: Path) -> None:
    """Remove ``<home>/spawn.lock`` if this process still holds it."""
    _HELD.discard(home)
    path = home / "spawn.lock"
    try:
        if _lock_owner(path.read_text(encoding="utf-8")) == os.getpid():
            path.unlink()
    except FileNotFoundError:
        pass


@atexit.register
def _release_held_locks() -> None:
    # A daemon thread cut off at interpreter exit never reaches its finally.
    for home in list(_HELD):
        try:
            release_lock(home)
        except OSError:
            pass


# -- spawning ----------------------------------------------------------------


def rotate_log(home: Path) -> Path:
    """Keep one previous ``broker.log`` once the current one passes 1 MiB."""
    path = home / "broker.log"
    try:
        if path.stat().st_size > LOG_LIMIT:
            os.replace(path, home / "broker.log.1")
    except FileNotFoundError:
        pass
    return path


def broker_env(home: Path, port: int) -> dict[str, str]:
    """The broker's environment: ours, plus where it lives and what it imports.

    ``PYTHONPATH`` leads with the plugin directory, where the broker package
    is, followed by this interpreter's own path, where aiohttp is.
    """
    env = dict(os.environ)
    paths = [str(PLUGIN_DIR)]
    for entry in sys.path:
        if entry and entry not in paths and os.path.isdir(entry):
            paths.append(entry)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    env["HERMES_REVIEW_HOME"] = str(home)
    env["HERMES_REVIEW_PORT"] = str(port)
    return env


def spawn(home: Path, port: int) -> subprocess.Popen[Any]:
    """Start the broker detached from this process; it outlives us."""
    log_path = rotate_log(home)
    kwargs: dict[str, Any] = {
        "cwd": str(home),
        "env": broker_env(home, port),
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":
        kwargs["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        kwargs["close_fds"] = True
    else:
        kwargs["start_new_session"] = True
    with open(log_path, "ab") as out:
        process = subprocess.Popen(
            [sys.executable, "-m", BROKER_PACKAGE, "serve"], stdout=out, **kwargs
        )
    _SPAWNED.append(process)
    return process


def _reap() -> None:
    _SPAWNED[:] = [p for p in _SPAWNED if p.poll() is None]


# -- the one entry point -----------------------------------------------------


def review_home() -> Path:
    return Path(os.environ.get("HERMES_REVIEW_HOME") or DEFAULT_HOME).expanduser()


def cannot_stop(url: str) -> str:
    return (
        f"an older review broker at {url} cannot be stopped from here; "
        "stop it by hand and the next review call starts the current one"
    )


def ensure_broker(
    timeout: float = DEFAULT_TIMEOUT,
    *,
    url: str = DEFAULT_URL,
    manage: bool = True,
    home: str | os.PathLike[str] | None = None,
    revived: list[bool] | None = None,
) -> str | None:
    """Make sure a current broker answers at ``url``.

    Returns None when one does, else a one-line reason. Never raises, and
    never takes much longer than ``timeout``.

    ``revived``, when given, gets one entry: True only when nothing answered
    at ``url`` at first and a current broker answers now. A caller whose
    request failed may send it again only then; when a broker was answering
    all along, it may have acted on the request already.
    """
    deadline = time.monotonic() + max(0.0, timeout)
    url = url.rstrip("/")
    base = Path(home).expanduser() if home is not None else review_home()
    first: list[Health] = []
    reason: str | None
    if not _GUARD.acquire(timeout=max(0.0, timeout)):
        # Another thread here is already on it: its result is ours too.
        reason = None if is_current(probe(url)) else "the review broker is still starting"
    else:
        try:
            reason = _ensure(url, base, manage, deadline, first)
        except Exception as exc:  # a supervisor must never be why a turn fails
            log.exception("vscode-review could not supervise the review broker")
            reason = f"the review broker could not be started: {exc}"
        finally:
            _GUARD.release()
    if revived is not None:
        revived.append(reason is None and bool(first) and first[0].kind == "down")
    return reason


def _ensure(
    url: str, home: Path, manage: bool, deadline: float, first: list[Health] | None = None
) -> str | None:
    global _AIOHTTP_REPORTED
    _reap()
    health = probe(url)
    if first is not None:
        first.append(health)
    if is_current(health):
        return None

    parts = urllib.parse.urlsplit(url)
    if not manage or (parts.hostname or "") not in LOOPBACK_HOSTS:
        why = "manage_broker is off" if not manage else "it is not on this machine"
        if health.kind == "ours":
            return f"the review broker at {url} is older ({health.version}) and {why}"
        return f"the review broker at {url} is not running, and {why}"

    if _rate_limited():
        return _LAST_REASON or f"the review broker at {url} could not be started"

    if health.kind == "other":
        reason = cannot_stop(url)
        _attempted(reason)
        log.warning("vscode-review: %s (health answered %s)", reason, health.status)
        return reason

    # Before anything is stopped: an older broker that still works is better
    # than none, and none is what stopping it would leave if this Python
    # cannot run the broker.
    if importlib.util.find_spec("aiohttp") is None:
        if not _AIOHTTP_REPORTED:
            _AIOHTTP_REPORTED = True
            log.warning("vscode-review: %s", NO_AIOHTTP)
        return NO_AIOHTTP

    if health.kind == "ours":
        # Older than ours: ask it to go, then take its place.
        _attempted(None)
        if not request_stop(url, read_token(home)):
            return _failed(cannot_stop(url))
        while probe(url).kind != "down":
            if time.monotonic() >= deadline:
                return _failed(f"the older review broker at {url} did not stop in time")
            time.sleep(POLL_EVERY)
        log.info("vscode-review stopped review broker %s to start %s", health.version,
                 vendored_version())

    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not acquire_lock(home):
        # Another process is starting it: wait for that one.
        return _wait_usable(url, home, deadline, None)
    try:
        if is_current(probe(url)) and read_token(home):
            return None
        _attempted(None)
        process = spawn(home, parts.port or DEFAULT_PORT)
        log.info("vscode-review started the review broker (pid %d) at %s", process.pid, url)
        reason = _wait_usable(url, home, deadline, process)
        if reason is not None:
            return _failed(reason)
        return None
    finally:
        release_lock(home)


def _wait_usable(
    url: str, home: Path, deadline: float, process: subprocess.Popen[Any] | None
) -> str | None:
    """Wait for a current health answer AND the token file, within the deadline."""
    while True:
        if process is not None and process.poll() is not None:
            # It may have lost the port to a broker another process started
            # a moment earlier, which is just as good: look once more.
            if is_current(probe(url)) and read_token(home):
                return None
            return (
                f"the review broker exited as it started (exit {process.returncode}); "
                f"see {home / 'broker.log'}"
            )
        if is_current(probe(url)) and read_token(home):
            return None
        if time.monotonic() >= deadline:
            return f"the review broker at {url} did not come up in time"
        time.sleep(POLL_EVERY)


def _rate_limited() -> bool:
    return _LAST_ATTEMPT is not None and time.monotonic() - _LAST_ATTEMPT < RETRY_EVERY


def _attempted(reason: str | None) -> None:
    global _LAST_ATTEMPT, _LAST_REASON
    _LAST_ATTEMPT = time.monotonic()
    _LAST_REASON = reason


def _failed(reason: str) -> str:
    global _LAST_REASON
    _LAST_REASON = reason
    log.warning("vscode-review: %s", reason)
    return reason


def ensure_in_background(**kwargs: Any) -> threading.Thread:
    """Run ``ensure_broker`` on a daemon thread; for callers that must not wait."""
    thread = threading.Thread(
        target=ensure_broker, kwargs=kwargs, name="vscode-review-broker", daemon=True
    )
    thread.start()
    return thread
