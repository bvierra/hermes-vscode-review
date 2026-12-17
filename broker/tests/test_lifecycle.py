"""How the broker is found, asked to stop, and stopped.

Whoever starts the broker — a Hermes process, a developer — has to be able to
tell that one is up and which version it is without holding the token, and to
stop it with the token. These tests cover the two routes that make that
possible and the ``stop`` command built on them; the ones that start a real
server do so on a free port with a data directory of their own.
"""

from __future__ import annotations

import asyncio
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import aiohttp
import pytest

import hermes_review_broker
from hermes_review_broker import api, gitread
from hermes_review_broker.api import SERVER_OPTIONS, make_app
from hermes_review_broker.router import Router

TOKEN = "e" * 64
AUTH = {"Authorization": f"Bearer {TOKEN}"}

#: The directory the broker package is imported from, for child processes.
PLUGIN_DIR = str(Path(hermes_review_broker.__file__).resolve().parent.parent)

#: The installed broker's port; no test here may ever touch it.
INSTALLED_PORT = 47913


class NoKanban:
    """These tests never route anything to a card."""


@pytest.fixture
def app(store):
    return make_app(store, Router(store, NoKanban()), gitread, TOKEN)


@pytest.fixture
async def client(aiohttp_client, app):
    return await aiohttp_client(app, server_kwargs=dict(SERVER_OPTIONS))


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert port != INSTALLED_PORT
    return port


async def health_status(port: int) -> int | None:
    """The status ``/v1/health`` answers with, or None if nothing listens.

    Windows takes about 2 s to refuse a connection to a loopback port that
    nothing listens on (it retries the SYN first), so the timeout is well
    past that: the refusal arrives, and a server that accepts but never
    answers still fails the test.
    """
    try:
        async with aiohttp.ClientSession() as http:
            async with http.get(
                f"http://127.0.0.1:{port}/v1/health",
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                return resp.status
    except aiohttp.ClientError:
        return None


# -- health ------------------------------------------------------------------


async def test_health_needs_no_token_and_reports_version(client):
    resp = await client.get("/v1/health")

    assert resp.status == 200
    assert await resp.json() == {
        "service": "hermes-review-broker",
        "version": hermes_review_broker.__version__,
        "pid": os.getpid(),
    }
    assert hermes_review_broker.__version__ == "0.2.0"


async def test_health_is_the_only_unauthenticated_route(app, client):
    """Every route but the health check is refused without the token, the
    event socket included: the exemption is one path, not a prefix."""
    answered = {}
    for route in app.router.routes():
        path = re.sub(r"\{[^}]+\}", "x", route.resource.canonical)
        resp = await client.request(route.method, path)
        answered[(route.method, path)] = resp.status

    open_routes = {key for key, status in answered.items() if status != 401}
    assert {path for _, path in open_routes} == {"/v1/health"}
    assert ("GET", "/v1/health") in open_routes
    # Everything else really was asked, not just skipped.
    assert len(answered) - len(open_routes) >= 20
    # Neither a neighbour of the path nor a longer one rides on its exemption.
    for path in ("/v1/health/", "/v1/healthz", "/v1/health/../tree"):
        assert (await client.get(path)).status == 401, path


# -- shutdown ----------------------------------------------------------------


async def test_shutdown_requires_the_token(client, store):
    for headers in ({}, {"Authorization": "Bearer nope"}):
        resp = await client.post("/v1/shutdown", headers=headers)
        assert resp.status == 401

    # Still serving, and the store is still open.
    assert (await client.get("/v1/health")).status == 200
    assert store.get_session("nobody") is None


async def test_shutdown_stops_the_server_and_closes_the_store(app, store):
    port = free_port()
    server = asyncio.create_task(api.serve(app, "127.0.0.1", port))
    for _ in range(100):
        if server.done():
            await server  # it failed to start: say why
        if await health_status(port) == 200:
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("the broker never answered its health check")

    async with aiohttp.ClientSession() as http:
        async with http.post(
            f"http://127.0.0.1:{port}/v1/shutdown", headers=AUTH
        ) as resp:
            assert resp.status == 202

    await asyncio.wait_for(server, timeout=10)
    assert await health_status(port) is None
    with pytest.raises(sqlite3.ProgrammingError):
        store.get_session("nobody")


# -- the stop command --------------------------------------------------------


def broker_env(home: Path, port: int) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = PLUGIN_DIR
    env["HERMES_REVIEW_HOME"] = str(home)
    env["HERMES_REVIEW_PORT"] = str(port)
    return env


def run_stop(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "hermes_review_broker", "stop"],
        env=env, capture_output=True, text=True, timeout=30,
    )


def test_stop_command_stops_a_running_broker(tmp_path):
    port = free_port()
    env = broker_env(tmp_path / "home", port)
    broker = subprocess.Popen(
        [sys.executable, "-m", "hermes_review_broker", "serve"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        deadline = time.monotonic() + 15
        while asyncio.run(health_status(port)) != 200:
            assert broker.poll() is None, broker.stdout.read()
            assert time.monotonic() < deadline, "the broker never came up"
            time.sleep(0.1)

        stopped = run_stop(env)

        assert stopped.returncode == 0, stopped.stdout + stopped.stderr
        assert broker.wait(timeout=10) == 0
        assert asyncio.run(health_status(port)) is None
    finally:
        if broker.poll() is None:
            broker.kill()
            broker.wait()
        broker.stdout.close()


def open_silent_socket(port: int, token: str) -> socket.socket:
    """Open the event socket by hand and then never read from it again.

    A window that is asleep: it will not answer the broker's close frame,
    which an aiohttp client would do on its own.
    """
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(
        (
            "GET /v1/events HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"Authorization: Bearer {token}\r\n"
            "\r\n"
        ).encode()
    )
    answer = b""
    while b"\r\n\r\n" not in answer:
        chunk = sock.recv(4096)
        assert chunk, f"the broker closed the handshake: {answer!r}"
        answer += chunk
    assert answer.startswith(b"HTTP/1.1 101"), answer
    return sock


class SilentClose:
    """Lets the test close a hand-made socket like an aiohttp one."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock

    async def close(self) -> None:
        self.sock.close()


@pytest.mark.parametrize("client", ["aiohttp", "silent"])
def test_shutdown_with_a_websocket_client_exits_promptly(tmp_path, client):
    """An open event socket does not keep a stopping broker alive, whether
    the window answers the close (aiohttp) or never does (silent)."""
    port = free_port()
    home = tmp_path / "home"
    env = broker_env(home, port)
    broker = subprocess.Popen(
        [sys.executable, "-m", "hermes_review_broker", "serve"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    try:
        deadline = time.monotonic() + 15
        while asyncio.run(health_status(port)) != 200:
            assert broker.poll() is None, broker.stdout.read()
            assert time.monotonic() < deadline, "the broker never came up"
            time.sleep(0.1)
        token = (home / "token").read_text().strip()
        auth = {"Authorization": f"Bearer {token}"}

        async def connect_then_stop() -> float:
            async with aiohttp.ClientSession() as http:
                if client == "aiohttp":
                    ws: Any = await http.ws_connect(
                        f"ws://127.0.0.1:{port}/v1/events", headers=auth
                    )
                    await ws.send_json({"type": "hello", "folders": []})
                else:
                    ws = SilentClose(open_silent_socket(port, token))
                # The handler has registered the socket once it is upgraded.
                await asyncio.sleep(0.2)
                async with http.post(
                    f"http://127.0.0.1:{port}/v1/shutdown", headers=auth
                ) as resp:
                    assert resp.status == 202
                stopped_at = time.monotonic()
                # Keep the socket open, unread, until the process is gone.
                while broker.poll() is None and time.monotonic() - stopped_at < 8:
                    await asyncio.sleep(0.05)
                took = time.monotonic() - stopped_at
                await ws.close()
                return took

        took = asyncio.run(connect_then_stop())

        assert broker.poll() is not None, "the broker was still running after 8 s"
        assert took < 3.0, f"the broker took {took:.2f}s to exit"
        assert broker.returncode == 0
    finally:
        if broker.poll() is None:
            broker.kill()
            broker.wait()
        broker.stdout.close()


def test_stop_command_succeeds_when_nothing_is_running(tmp_path):
    env = broker_env(tmp_path / "never-started", free_port())

    stopped = run_stop(env)

    assert stopped.returncode == 0, stopped.stdout + stopped.stderr
    assert "not running" in stopped.stdout
