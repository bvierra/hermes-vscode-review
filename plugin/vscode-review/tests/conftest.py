"""Make the plugin modules importable and keep git config out of the tests.

Hermes imports the plugin by path, so its modules import each other relatively
and only work as a package. The plugin directory's name is not an identifier,
so it is loaded here under one that is, and each submodule is also aliased
under its bare name: the tests say ``from client import ...`` and get the very
module ``vscode_review.client`` is, not a second copy of it.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import re
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlsplit

import pytest

PLUGIN_DIR = Path(__file__).resolve().parent.parent
PACKAGE = "vscode_review"
SUBMODULES = (
    "background",
    "client",
    "delivery",
    "procutil",
    "session",
    "snapshot",
    "supervisor",
    "tools",
)


def _load_plugin_package() -> None:
    if PACKAGE not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            PACKAGE,
            PLUGIN_DIR / "__init__.py",
            submodule_search_locations=[str(PLUGIN_DIR)],
        )
        if spec is None or spec.loader is None:  # pragma: no cover - a broken checkout
            raise ImportError(f"cannot load the plugin package from {PLUGIN_DIR}")
        module = importlib.util.module_from_spec(spec)
        # In sys.modules before it is executed: its own submodules import it.
        sys.modules[PACKAGE] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            del sys.modules[PACKAGE]
            raise
    for name in SUBMODULES:
        sys.modules.setdefault(name, importlib.import_module(f"{PACKAGE}.{name}"))


_load_plugin_package()


@pytest.fixture(autouse=True)
def no_broker_supervision(request, monkeypatch):
    """No test starts a real broker unless it says so.

    The plugin starts the broker on load and whenever it finds none, which
    in a test would mean probing (and spawning on) whatever URL the test
    configured. Tests marked ``real_supervisor`` get the real thing; every
    other test gets a stand-in that records the call and starts nothing.
    """
    supervisor = sys.modules["supervisor"]
    supervisor.reset()
    if request.node.get_closest_marker("real_supervisor") is not None:
        yield None
        supervisor.reset()
        return
    calls: list[dict[str, Any]] = []

    def stand_in(timeout: float = 0.0, **kwargs: Any) -> str:
        calls.append(dict(kwargs, timeout=timeout))
        return "broker supervision is off in this test"

    monkeypatch.setattr(supervisor, "ensure_broker", stand_in)
    yield calls


@pytest.fixture(autouse=True)
def isolated_git_config(monkeypatch):
    """The user's ~/.gitconfig (signing, hooks, aliases) must not reach a test repo."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


# ---------------------------------------------------------------------------
# A fake broker, so no test ever speaks to the real one.
# ---------------------------------------------------------------------------


@dataclass
class Recorded:
    """One request the fake broker answered."""

    method: str
    path: str
    query: dict[str, str]
    body: Any
    headers: dict[str, str] = field(default_factory=dict)


class FakeBroker:
    """An in-process stand-in for the broker's HTTP API.

    Routes are regexes matched against the path; the most recently registered
    match wins, so a test can override a default the fixture installed.
    """

    def __init__(self) -> None:
        self.base_url = ""
        self.requests: list[Recorded] = []
        self._routes: list[tuple[str, re.Pattern[str], Callable[[Recorded], Any]]] = []
        self._lock = threading.Lock()

    def on(self, method: str, pattern: str, handler: Callable[[Recorded], Any]) -> None:
        """Answer ``method`` on paths matching ``pattern`` with ``handler``.

        The handler returns either a payload or a ``(status, payload)`` pair.
        """
        with self._lock:
            self._routes.append((method.upper(), re.compile(pattern), handler))

    def record(self, rec: Recorded) -> None:
        with self._lock:
            self.requests.append(rec)

    def route(self, method: str, path: str) -> Callable[[Recorded], Any] | None:
        with self._lock:
            for route_method, pattern, handler in reversed(self._routes):
                if route_method == method and pattern.fullmatch(path):
                    return handler
        return None

    def taken(self, method: str, pattern: str) -> list[Recorded]:
        """Every recorded request matching ``method`` and the path ``pattern``."""
        compiled = re.compile(pattern)
        with self._lock:
            return [
                rec
                for rec in self.requests
                if rec.method == method.upper() and compiled.fullmatch(rec.path)
            ]

    def serve_batches(self, batches: list[list[dict[str, Any]]]) -> None:
        """Hand out one delivery batch per poll, then nothing for ever."""
        pending = list(batches)

        def handler(rec: Recorded) -> Any:
            with self._lock:
                return pending.pop(0) if pending else []

        self.on("GET", r"/v1/processes/[^/]+/deliveries", handler)

    def accept_acks(self) -> None:
        self.on(
            "POST",
            r"/v1/deliveries/[^/]+/ack",
            lambda rec: {"applied": True, "state": "delivered"},
        )


class _FakeBrokerHandler(BaseHTTPRequestHandler):
    broker: FakeBroker
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler's spelling
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib's name
        # Keep pytest output pristine.
        return

    def _dispatch(self, method: str) -> None:
        parsed = urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = raw.decode("utf-8", "replace")
        rec = Recorded(
            method=method,
            path=parsed.path,
            query=dict(parse_qsl(parsed.query)),
            body=body,
            headers={k.lower(): v for k, v in self.headers.items()},
        )
        self.broker.record(rec)

        handler = self.broker.route(method, parsed.path)
        if handler is None:
            status: int = 404
            payload: Any = {"error": f"no fake route: {method} {parsed.path}"}
        else:
            answer = handler(rec)
            if isinstance(answer, tuple):
                status, payload = answer
            else:
                status, payload = 200, answer

        data = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)


@pytest.fixture
def fake_broker():
    """A real HTTP server on an ephemeral loopback port, recording requests."""
    broker = FakeBroker()
    handler_cls = type("_BoundHandler", (_FakeBrokerHandler,), {"broker": broker})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    server.daemon_threads = True
    broker.base_url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield broker
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.fixture
def dead_port() -> int:
    """A loopback port nothing listens on, for connection-refused tests."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@pytest.fixture
def wait_until():
    """Block until ``predicate()`` is true, or fail the test."""

    # Generous on purpose: every predicate here is normally true within
    # milliseconds, so a long timeout costs nothing when the code is right
    # and only decides how a genuine hang is reported. A short one turns a
    # loaded machine into a failing test.
    def _wait(predicate: Callable[[], bool], timeout: float = 30.0, what: str = "") -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        raise AssertionError(f"timed out waiting for {what or predicate!r}")

    return _wait
