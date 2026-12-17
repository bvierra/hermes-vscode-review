"""The plugin starts, replaces and watches the review broker.

Tests that start a real broker use a free port (never the default one) and a
temporary review home, and every broker one of them started is killed when
it ends, by pid.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import supervisor
import tools as tools_module
import vscode_review

LIVE_PORT = 47913
TOKEN = "s3cret"


# -- helpers -----------------------------------------------------------------


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    assert port != LIVE_PORT
    return port


def kill_pid(pid: int) -> None:
    """Stop one broker by pid and wait for it to be gone."""
    if os.name == "nt":
        # No signals and no kill(pid, 0) probe there (signal 0 would terminate
        # it too): taskkill ends it, and the caller's wait() reaps it.
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, check=False
        )
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
        try:
            # Our own child: reap it, or it lingers as a zombie that kill(0) finds.
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass
    os.kill(pid, signal.SIGKILL)


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "review-home"
    monkeypatch.setenv("HERMES_REVIEW_HOME", str(path))
    return path


@pytest.fixture
def brokers():
    """Pids of brokers a test started some other way; all killed at the end."""
    pids: list[int] = []
    yield pids
    for process in supervisor.spawned():
        if isinstance(process, subprocess.Popen):
            kill_pid(process.pid)
            process.wait(timeout=10)
    supervisor._SPAWNED.clear()
    for pid in pids:
        kill_pid(pid)


@pytest.fixture
def no_spawn(monkeypatch):
    """Record any spawn instead of doing it."""
    calls: list[tuple[Any, ...]] = []

    def fake(home, port):
        calls.append((home, port))
        raise AssertionError("the supervisor tried to spawn a broker")

    monkeypatch.setattr(supervisor, "spawn", fake)
    return calls


class FakeOldBroker:
    """A tiny stdlib server on a free port, answering health as told."""

    def __init__(self, version: str | None, status: int = 200, honour_stop: bool = True):
        self.version = version
        self.status = status
        self.honour_stop = honour_stop
        self.requests: list[tuple[str, str, str]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                return

            def _answer(self, status: int, payload: Any) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802
                owner.requests.append(("GET", self.path, self.headers.get("Authorization", "")))
                if self.path == "/v1/health" and owner.status == 200:
                    self._answer(
                        200,
                        {"service": "hermes-review-broker", "version": owner.version, "pid": 1},
                    )
                else:
                    self._answer(owner.status if owner.status != 200 else 404, {"error": "no"})

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                auth = self.headers.get("Authorization", "")
                owner.requests.append(("POST", self.path, auth))
                if (
                    owner.honour_stop
                    and owner.status == 200
                    and self.path == "/v1/shutdown"
                    and auth == f"Bearer {TOKEN}"
                ):
                    self._answer(202, {"stopping": True})
                    threading.Thread(target=owner.close, daemon=True).start()
                else:
                    self._answer(401 if owner.status == 200 else owner.status, {"error": "no"})

        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.closed = False

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.server.shutdown()
            self.server.server_close()

    def posts(self) -> list[str]:
        return [path for method, path, _ in self.requests if method == "POST"]


@pytest.fixture
def fake_old():
    made: list[FakeOldBroker] = []

    def _make(*args, **kwargs) -> FakeOldBroker:
        server = FakeOldBroker(*args, **kwargs)
        made.append(server)
        return server

    yield _make
    for server in made:
        server.close()


def health(url: str) -> dict[str, Any]:
    import urllib.request

    with urllib.request.urlopen(url + "/v1/health", timeout=5) as reply:
        return json.loads(reply.read())


def broker_pid(url: str, process: subprocess.Popen[Any] | int) -> int:
    """The pid ``/v1/health`` reports, checked against the process started.

    The pid is the same on a second asking, so one broker answers. On POSIX
    it is the started process itself. On Windows a venv's ``python.exe`` is
    a launcher that runs the real interpreter as its child, so the pid
    ``Popen`` holds is the launcher's and the broker's own is another one.
    """
    pid = health(url)["pid"]
    assert health(url)["pid"] == pid, "two different brokers answered"
    assert supervisor.pid_alive(pid)
    started = process if isinstance(process, int) else process.pid
    if os.name != "nt":
        assert pid == started
    return pid


# -- spawning a real broker --------------------------------------------------


@pytest.mark.real_supervisor
def test_spawns_a_broker_when_none_is_running(home, brokers):
    url = f"http://127.0.0.1:{free_port()}"

    assert supervisor.ensure_broker(20.0, url=url, home=home) is None

    answer = health(url)
    assert answer["service"] == "hermes-review-broker"
    assert answer["version"] == supervisor.vendored_version()
    assert (home / "token").read_text().strip()
    [process] = supervisor.spawned()
    assert answer["pid"] == broker_pid(url, process)
    assert process.args == [sys.executable, "-m", "hermes_review_broker", "serve"]
    if os.name != "nt":
        # Its own session, so a Ctrl-C or the end of this process leaves it alone.
        assert os.getsid(process.pid) == process.pid
        assert os.getsid(process.pid) != os.getsid(0)
    assert (home / "broker.log").exists()
    assert not (home / "spawn.lock").exists()


@pytest.mark.real_supervisor
def test_reuses_a_running_broker_of_the_same_version(home, fake_old, no_spawn):
    old = fake_old(supervisor.vendored_version())

    assert supervisor.ensure_broker(5.0, url=old.url, home=home) is None
    assert old.posts() == []
    assert no_spawn == []


@pytest.mark.real_supervisor
def test_replaces_an_older_broker(home, fake_old, brokers):
    home.mkdir()
    (home / "token").write_text(TOKEN + "\n")
    old = fake_old("0.1.0")

    assert supervisor.ensure_broker(20.0, url=old.url, home=home) is None

    assert ("POST", "/v1/shutdown", f"Bearer {TOKEN}") in old.requests
    answer = health(old.url)
    assert answer["version"] == supervisor.vendored_version()
    [process] = supervisor.spawned()
    assert answer["pid"] == broker_pid(old.url, process)


@pytest.mark.real_supervisor
def test_never_replaces_a_newer_broker(home, fake_old, no_spawn):
    home.mkdir()
    (home / "token").write_text(TOKEN + "\n")
    newer = fake_old("9.0.0")

    assert supervisor.ensure_broker(5.0, url=newer.url, home=home) is None
    assert newer.posts() == []
    assert no_spawn == []


@pytest.mark.real_supervisor
@pytest.mark.parametrize("version", ["0.3.0rc1", "dev", ""])
def test_an_unparsable_broker_version_is_never_stopped(home, fake_old, no_spawn, version):
    """A pre-release or dev build of our own broker is kept, not downgraded."""
    home.mkdir()
    (home / "token").write_text(TOKEN + "\n")
    dev = fake_old(version)

    assert supervisor.ensure_broker(5.0, url=dev.url, home=home) is None
    assert dev.posts() == []
    assert no_spawn == []


@pytest.mark.real_supervisor
@pytest.mark.parametrize("status", [404, 401])
def test_old_broker_without_health_is_left_alone(home, fake_old, no_spawn, caplog, status):
    """A broker from before the health route: 404, or 401 from its token check."""
    home.mkdir()
    (home / "token").write_text(TOKEN + "\n")
    old = fake_old(None, status=status)
    caplog.set_level(logging.INFO, logger="vscode_review")

    first = supervisor.ensure_broker(5.0, url=old.url, home=home)
    second = supervisor.ensure_broker(5.0, url=old.url, home=home)

    assert first is not None and "cannot be stopped" in first
    assert second == first
    assert old.posts() == []
    assert no_spawn == []
    warnings = [r for r in caplog.records if "cannot be stopped" in r.getMessage()]
    assert len(warnings) == 1, "a second attempt was made inside 30 s"

    # Once the 30 s are up, it is looked at again (and still left alone).
    supervisor._LAST_ATTEMPT -= supervisor.RETRY_EVERY + 1
    assert supervisor.ensure_broker(5.0, url=old.url, home=home) == first
    assert len([r for r in caplog.records if "cannot be stopped" in r.getMessage()]) == 2
    assert no_spawn == []


RACER = """
import importlib.util, json, sys, time
spec = importlib.util.spec_from_file_location("supervisor_copy", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
start_at = float(sys.argv[4])
while time.time() < start_at:
    time.sleep(0.001)
reason = module.ensure_broker(30.0, url=sys.argv[2], home=sys.argv[3])
print(json.dumps({"reason": reason, "spawned": [p.pid for p in module.spawned()]}))
"""


@pytest.mark.real_supervisor
def test_two_processes_racing_start_one_broker(home, brokers, tmp_path):
    url = f"http://127.0.0.1:{free_port()}"
    script = tmp_path / "racer.py"
    script.write_text(RACER)
    start_at = time.time() + 2.0
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    racers = [
        subprocess.Popen(
            [sys.executable, str(script), supervisor.__file__, url, str(home), str(start_at)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        for _ in range(2)
    ]
    results = []
    for racer in racers:
        out, err = racer.communicate(timeout=60)
        assert racer.returncode == 0, err.decode()
        results.append(json.loads(out.decode().strip().splitlines()[-1]))
    started = [pid for result in results for pid in result["spawned"]]
    brokers.extend(started)

    assert [result["reason"] for result in results] == [None, None]
    assert len(started) == 1, f"both processes started a broker: {results}"
    broker_pid(url, started[0])


@pytest.mark.real_supervisor
def test_stale_spawn_lock_is_taken_over(home, brokers):
    url = f"http://127.0.0.1:{free_port()}"
    home.mkdir()
    lock = home / "spawn.lock"
    lock.write_text(f"999999 {time.time() - 120:.3f}\n")
    old = time.time() - (supervisor.STALE_LOCK_SECONDS + 30)
    os.utime(lock, (old, old))

    assert supervisor.ensure_broker(20.0, url=url, home=home) is None
    assert len(supervisor.spawned()) == 1
    assert not lock.exists()


def dead_pid() -> int:
    """The pid of a child that has exited and been reaped."""
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait(timeout=30)
    return child.pid


def test_a_lock_from_a_dead_pid_is_taken_over_at_once(home):
    """A holder that died a second ago is not waited out for 30 s."""
    home.mkdir()
    lock = home / "spawn.lock"
    lock.write_text(f"{dead_pid()} {time.time():.3f}\n")

    assert supervisor.acquire_lock(home)
    assert lock.read_text().split()[0] == str(os.getpid())
    supervisor.release_lock(home)
    assert not lock.exists()


def test_a_fresh_lock_from_a_live_pid_is_respected(home):
    home.mkdir()
    lock = home / "spawn.lock"
    lock.write_text(f"{os.getppid()} {time.time():.3f}\n")

    assert not supervisor.acquire_lock(home)
    assert lock.read_text().split()[0] == str(os.getppid())


def test_release_never_removes_another_holders_lock(home):
    """Ours was taken over (or never ours): the current holder keeps it."""
    home.mkdir()
    lock = home / "spawn.lock"
    other = f"{os.getppid()} {time.time():.3f}\n"
    lock.write_text(other)

    supervisor.release_lock(home)

    assert lock.read_text() == other


HOLDER = """
import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location("supervisor_copy", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert module.acquire_lock(Path(sys.argv[2]))
assert (Path(sys.argv[2]) / "spawn.lock").exists()
print("held")
"""


def test_the_lock_is_released_at_exit(home, tmp_path):
    """A process that ends while holding the lock lets go of it."""
    home.mkdir()
    script = tmp_path / "holder.py"
    script.write_text(HOLDER)
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)

    done = subprocess.run(
        [sys.executable, str(script), supervisor.__file__, str(home)],
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )

    assert done.returncode == 0, done.stderr.decode()
    assert done.stdout.decode().strip() == "held"
    assert not (home / "spawn.lock").exists()


@pytest.mark.real_supervisor
def test_a_fresh_spawn_lock_is_respected(home, no_spawn):
    """Someone else is starting it right now: wait for theirs, start none."""
    url = f"http://127.0.0.1:{free_port()}"
    home.mkdir()
    # A live pid: a lock whose holder is gone is not respected.
    (home / "spawn.lock").write_text(f"{os.getppid()} {time.time():.3f}\n")

    reason = supervisor.ensure_broker(1.0, url=url, home=home)

    assert reason is not None and "did not come up" in reason
    assert no_spawn == []
    assert (home / "spawn.lock").exists()


@pytest.mark.real_supervisor
def test_a_broker_is_usable_only_once_its_token_is_there(home, monkeypatch):
    """Health alone is not enough: a caller needs the token to talk to it."""
    current = supervisor.Health("ours", version=supervisor.vendored_version(), pid=1)
    monkeypatch.setattr(supervisor, "probe", lambda url, timeout=0: current)
    home.mkdir()
    url = f"http://127.0.0.1:{free_port()}"

    reason = supervisor._wait_usable(url, home, time.monotonic() + 0.3, None)

    assert reason is not None and "did not come up" in reason
    (home / "token").write_text(TOKEN)
    assert supervisor._wait_usable(url, home, time.monotonic() + 0.3, None) is None


@pytest.mark.real_supervisor
def test_a_spawn_that_loses_the_bind_still_finds_the_running_broker(home, fake_old):
    """Another process's broker took the port first: ours exits, theirs serves."""
    home.mkdir()
    (home / "token").write_text(TOKEN + "\n")
    running = fake_old(supervisor.vendored_version())
    loser = subprocess.Popen([sys.executable, "-c", "raise SystemExit(1)"])
    loser.wait(timeout=10)  # it has exited before the first look

    assert supervisor._wait_usable(running.url, home, time.monotonic() + 5, loser) is None


@pytest.mark.real_supervisor
def test_a_spawn_that_exits_with_nothing_answering_is_reported(home):
    home.mkdir()
    url = f"http://127.0.0.1:{free_port()}"
    loser = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
    loser.wait(timeout=10)

    reason = supervisor._wait_usable(url, home, time.monotonic() + 5, loser)

    assert reason is not None and "exited as it started (exit 3)" in reason


# -- when not to spawn -------------------------------------------------------


@pytest.mark.real_supervisor
def test_does_not_spawn_for_a_non_loopback_broker_url(home, no_spawn, monkeypatch):
    monkeypatch.setattr(supervisor, "probe", lambda url, timeout=0: supervisor.Health("down"))

    reason = supervisor.ensure_broker(2.0, url="http://192.0.2.10:47913", home=home)

    assert reason is not None and "not on this machine" in reason
    assert no_spawn == []
    assert not home.exists()


@pytest.mark.real_supervisor
def test_manage_broker_false_never_spawns(home, no_spawn, monkeypatch):
    monkeypatch.setattr(supervisor, "probe", lambda url, timeout=0: supervisor.Health("down"))
    url = f"http://127.0.0.1:{free_port()}"

    reason = supervisor.ensure_broker(2.0, url=url, manage=False, home=home)

    assert reason is not None and "manage_broker is off" in reason
    assert no_spawn == []

    # The setting, as the plugin reads it, reaches the supervisor.
    for value in (False, "false", "no", "0", "off"):
        monkeypatch.setattr(
            tools_module, "_CTX", SettingsCtx({"broker_url": url, "manage_broker": value})
        )
        assert tools_module.manage_broker() is False
        reason = tools_module.ensure_broker(2.0)
        assert reason is not None and "manage_broker is off" in reason
    monkeypatch.setattr(tools_module, "_CTX", SettingsCtx({"broker_url": url}))
    assert tools_module.manage_broker() is True
    assert no_spawn == []


@pytest.mark.real_supervisor
def test_missing_aiohttp_is_reported_once(home, no_spawn, monkeypatch, caplog):
    monkeypatch.setattr(supervisor, "probe", lambda url, timeout=0: supervisor.Health("down"))
    real_find_spec = supervisor.importlib.util.find_spec

    def find_spec(name, *args, **kwargs):
        if name == "aiohttp":
            return None
        return real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(supervisor.importlib.util, "find_spec", find_spec)
    caplog.set_level(logging.INFO, logger="vscode_review")
    url = f"http://127.0.0.1:{free_port()}"

    first = supervisor.ensure_broker(2.0, url=url, home=home)
    second = supervisor.ensure_broker(2.0, url=url, home=home)

    assert first == second == supervisor.NO_AIOHTTP
    assert no_spawn == []
    reported = [r for r in caplog.records if supervisor.NO_AIOHTTP in r.getMessage()]
    assert len(reported) == 1


@pytest.mark.real_supervisor
def test_missing_aiohttp_leaves_an_older_broker_running(home, fake_old, no_spawn, monkeypatch):
    """Stopping a working broker that nothing here can replace would leave none."""
    home.mkdir()
    (home / "token").write_text(TOKEN + "\n")
    old = fake_old("0.1.0")
    real_find_spec = supervisor.importlib.util.find_spec

    def find_spec(name, *args, **kwargs):
        if name == "aiohttp":
            return None
        return real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(supervisor.importlib.util, "find_spec", find_spec)

    assert supervisor.ensure_broker(5.0, url=old.url, home=home) == supervisor.NO_AIOHTTP

    assert "/v1/shutdown" not in old.posts()
    assert health(old.url)["version"] == "0.1.0"
    assert no_spawn == []


# -- how it spawns -----------------------------------------------------------


class RecordingPopen:
    made: list[RecordingPopen] = []

    def __init__(self, args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.pid = 4242
        self.returncode = None
        RecordingPopen.made.append(self)

    def poll(self):
        return None


@pytest.fixture
def recording_popen(monkeypatch):
    RecordingPopen.made = []
    monkeypatch.setattr(supervisor.subprocess, "Popen", RecordingPopen)
    yield RecordingPopen.made
    supervisor._SPAWNED[:] = [p for p in supervisor._SPAWNED if not isinstance(p, RecordingPopen)]


@pytest.mark.real_supervisor
def test_windows_spawn_uses_detached_creation_flags(home, recording_popen, monkeypatch):
    home.mkdir()
    with monkeypatch.context() as patch:
        patch.setattr(os, "name", "nt")
        supervisor.spawn(home, 50123)

    [made] = recording_popen
    assert made.args == [sys.executable, "-m", "hermes_review_broker", "serve"]
    assert made.kwargs["creationflags"] == 0x00000008 | 0x00000200
    assert made.kwargs["close_fds"] is True
    assert "start_new_session" not in made.kwargs
    assert not made.kwargs.get("shell")
    assert made.kwargs["stdin"] is subprocess.DEVNULL
    assert made.kwargs["cwd"] == str(home)
    assert made.kwargs["env"]["HERMES_REVIEW_PORT"] == "50123"


@pytest.mark.real_supervisor
def test_posix_spawn_starts_a_new_session(home, recording_popen, monkeypatch):
    home.mkdir()
    with monkeypatch.context() as patch:
        patch.setattr(os, "name", "posix")
        supervisor.spawn(home, 50124)

    [made] = recording_popen
    assert made.kwargs["start_new_session"] is True
    assert "creationflags" not in made.kwargs
    assert not made.kwargs.get("shell")
    env = made.kwargs["env"]
    assert env["HERMES_REVIEW_HOME"] == str(home)
    paths = env["PYTHONPATH"].split(os.pathsep)
    assert paths[0] == str(Path(supervisor.__file__).resolve().parent)


@pytest.mark.real_supervisor
def test_broker_log_rotates_past_one_mib(home):
    home.mkdir()
    (home / "broker.log").write_bytes(b"x" * (supervisor.LOG_LIMIT + 1))

    supervisor.rotate_log(home)

    assert (home / "broker.log.1").stat().st_size == supervisor.LOG_LIMIT + 1
    assert not (home / "broker.log").exists()

    (home / "broker.log").write_bytes(b"small")
    supervisor.rotate_log(home)
    assert (home / "broker.log").read_bytes() == b"small"


# -- the plugin's hook points ------------------------------------------------


class SettingsCtx:
    """Just enough of Hermes's plugin context for the supervisor's settings."""

    def __init__(self, settings: dict[str, Any]) -> None:
        self.settings = settings
        self.hooks: list[Any] = []
        self.tools: dict[str, Any] = {}

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def register_hook(self, name, callback):
        self.hooks.append(name)

    def register_middleware(self, kind, callback):
        pass

    def register_tool(self, name, handler, **kwargs):
        self.tools[name] = handler

    def session_cwd(self):
        return ""


@pytest.mark.real_supervisor
def test_tool_call_restarts_a_stopped_broker_and_retries_once(home, brokers, monkeypatch):
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    home.mkdir()
    # A broker is running, as one would be from earlier in the session...
    first = supervisor.spawn(home, port)
    assert supervisor._wait_usable(url, home, time.monotonic() + 20, first) is None
    tools_module.reset_state()
    monkeypatch.setattr(tools_module, "_CTX", SettingsCtx({"broker_url": url}))
    assert tools_module._token()
    first_pid = broker_pid(url, first)
    # ...and then it stops.
    kill_pid(first.pid)
    first.wait(timeout=10)

    calls: list[float] = []
    real = supervisor.ensure_broker

    def counting(timeout=supervisor.DEFAULT_TIMEOUT, **kwargs):
        calls.append(timeout)
        return real(timeout, **kwargs)

    monkeypatch.setattr(supervisor, "ensure_broker", counting)

    answer = json.loads(tools_module.review_reply({"thread_id": "t-1", "body": "hi"}))

    # The retry reached a broker: the new one, which has never heard of t-1.
    assert answer["success"] is False
    assert answer["error"].startswith("broker returned 404"), answer
    assert len(calls) == 1
    live = [p for p in supervisor.spawned() if p.poll() is None]
    assert len(live) == 1 and live[0].pid != first.pid
    assert broker_pid(url, live[0]) != first_pid

    # Down again, and this time it cannot be brought back: one attempt, no loop.
    kill_pid(live[0].pid)
    live[0].wait(timeout=10)
    monkeypatch.setattr(
        supervisor, "ensure_broker", lambda timeout=0, **kw: calls.append(timeout) or "nope"
    )
    answer = json.loads(tools_module.review_reply({"thread_id": "t-1", "body": "hi"}))
    assert answer == {"success": False, "error": f"review broker is not reachable at {url}"}
    assert len(calls) == 2
    tools_module.reset_state()


def current_fake(fake_broker, home, monkeypatch, reply_handler):
    """A fake broker that is up and current, with the tools pointed at it."""
    fake_broker.on(
        "GET",
        r"/v1/health",
        lambda rec: {
            "service": "hermes-review-broker",
            "version": supervisor.vendored_version(),
            "pid": 1,
        },
    )
    fake_broker.on("POST", r"/v1/threads/[^/]+/replies", reply_handler)
    home.mkdir()
    (home / "token").write_text(TOKEN + "\n")
    tools_module.reset_state()
    monkeypatch.setattr(tools_module, "_CTX", SettingsCtx({"broker_url": fake_broker.base_url}))
    calls: list[Any] = []
    real = supervisor.ensure_broker

    def counting(timeout=supervisor.DEFAULT_TIMEOUT, **kwargs):
        reason = real(timeout, **kwargs)
        calls.append(reason)
        return reason

    monkeypatch.setattr(supervisor, "ensure_broker", counting)
    return calls


@pytest.mark.real_supervisor
def test_a_5xx_from_a_running_broker_is_not_retried(home, fake_broker, monkeypatch, no_spawn):
    """The broker may have stored the reply before failing: sending it again duplicates it."""
    current_fake(fake_broker, home, monkeypatch, lambda rec: (503, {"error": "busy"}))

    answer = json.loads(tools_module.review_reply({"thread_id": "t-1", "body": "hi"}))

    assert answer["success"] is False
    assert len(fake_broker.taken("POST", r"/v1/threads/t-1/replies")) == 1
    assert no_spawn == []
    tools_module.reset_state()


@pytest.mark.real_supervisor
def test_a_read_timeout_is_not_retried(home, fake_broker, monkeypatch, no_spawn):
    """A request that timed out was sent; the broker may still be committing it."""
    release = threading.Event()

    def slow(rec):
        release.wait(5)
        return {"id": "c-1"}

    current_fake(fake_broker, home, monkeypatch, slow)

    class QuickClient(tools_module.BrokerClient):
        def __init__(self, base_url, token, **kwargs):
            super().__init__(base_url, token, timeout=0.5, **kwargs)

    monkeypatch.setattr(tools_module, "BrokerClient", QuickClient)
    try:
        answer = json.loads(tools_module.review_reply({"thread_id": "t-1", "body": "hi"}))
    finally:
        release.set()

    assert answer["success"] is False
    assert len(fake_broker.taken("POST", r"/v1/threads/t-1/replies")) == 1
    assert no_spawn == []
    tools_module.reset_state()


@pytest.mark.real_supervisor
def test_a_5xx_is_not_retried_even_when_a_broker_comes_back(
    home, fake_broker, monkeypatch, no_spawn
):
    """The broker that answered 5xx had the request, whatever happens to it next."""
    current_fake(fake_broker, home, monkeypatch, lambda rec: (500, {"error": "boom"}))
    asked: list[Any] = []

    def brought_back(timeout=0, revived=None, **kwargs):
        asked.append(timeout)
        if revived is not None:
            revived.append(True)
        return None

    monkeypatch.setattr(supervisor, "ensure_broker", brought_back)

    answer = json.loads(tools_module.review_reply({"thread_id": "t-1", "body": "hi"}))

    assert answer["success"] is False
    assert len(fake_broker.taken("POST", r"/v1/threads/t-1/replies")) == 1
    assert asked == []
    tools_module.reset_state()


@pytest.mark.real_supervisor
def test_a_dropped_connection_to_a_running_broker_is_not_retried(
    home, fake_broker, monkeypatch, no_spawn
):
    """A reset while a broker answers all along may come after it acted on the request."""
    ensured = current_fake(fake_broker, home, monkeypatch, lambda rec: {"id": "c-1"})
    sent: list[str] = []

    def dropped(self, thread_id, body, resolve=False):
        sent.append(thread_id)
        raise tools_module.BrokerDown("POST /v1/threads/t-1/replies: connection reset")

    monkeypatch.setattr(tools_module.BrokerClient, "reply", dropped)

    answer = json.loads(tools_module.review_reply({"thread_id": "t-1", "body": "hi"}))

    assert answer["success"] is False
    assert ensured == [None], "the supervisor was not asked"
    assert sent == ["t-1"]
    assert no_spawn == []
    tools_module.reset_state()


@pytest.mark.real_supervisor
def test_revived_is_reported_only_when_a_broker_was_brought_back(home, fake_old, brokers):
    url = f"http://127.0.0.1:{free_port()}"
    revived: list[bool] = []
    assert supervisor.ensure_broker(20.0, url=url, home=home, revived=revived) is None
    assert revived == [True]

    revived = []
    assert supervisor.ensure_broker(5.0, url=url, home=home, revived=revived) is None
    assert revived == [False]

    # An older broker was answering: replaced, but it was never down.
    (home / "token").write_text(TOKEN + "\n")
    old = fake_old("0.1.0")
    supervisor.reset()  # the start above set off the rate limit
    revived = []
    assert supervisor.ensure_broker(20.0, url=old.url, home=home, revived=revived) is None
    assert revived == [False]

    # Nothing answers and nothing can be started.
    revived = []
    dead = f"http://127.0.0.1:{free_port()}"
    assert supervisor.ensure_broker(2.0, url=dead, manage=False, home=home, revived=revived)
    assert revived == [False]


def test_a_tool_call_without_a_token_asks_for_the_broker(
    home, monkeypatch, no_broker_supervision
):
    home.mkdir()
    tools_module.reset_state()
    monkeypatch.setattr(tools_module, "_CTX", SettingsCtx({"broker_url": "http://127.0.0.1:1"}))

    answer = json.loads(tools_module.review_reply({"thread_id": "t-1", "body": "hi"}))

    assert answer == {"success": False, "error": tools_module.NO_TOKEN}
    assert len(no_broker_supervision) == 1
    assert no_broker_supervision[0]["url"] == "http://127.0.0.1:1"
    tools_module.reset_state()


def test_plugin_load_does_not_wait_for_the_broker(home, monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def slow(timeout=0, **kwargs):
        started.set()
        release.wait(10)
        return None

    monkeypatch.setattr(supervisor, "ensure_broker", slow)
    tools_module.reset_state()
    ctx = SettingsCtx({"broker_url": "http://127.0.0.1:1"})
    loader = threading.Thread(target=vscode_review.register, args=(ctx,), daemon=True)
    try:
        loader.start()
        loader.join(2.0)
        assert not loader.is_alive(), "plugin load waited for the broker"
        assert started.wait(5), "plugin load never asked for the broker"
        assert ctx.tools, "plugin load did not finish registering"
    finally:
        release.set()
        tools_module.reset_state()
