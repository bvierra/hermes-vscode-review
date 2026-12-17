"""``python -m hermes_review_broker serve | token | stop``.

The broker is a per-user service on the loopback interface. Its whole access
control is one token file in the data directory, so that directory is created
``0700`` and the token ``0600``, generated once on the first start and never
rotated behind a running plugin's back.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import signal
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from aiohttp import web

from . import gitread
from .api import (
    DEFAULT_RETENTION_DAYS,
    HEALTH_PATH,
    SERVICE_NAME,
    make_app,
    request_shutdown,
    serve,
)
from .kanban import SubprocessKanbanRunner
from .router import Router
from .store import Store

__all__ = [
    "DEFAULT_PORT",
    "broker_home",
    "ensure_token",
    "main",
    "prepare_home",
]

#: The loopback port the extension and the plugin both expect.
DEFAULT_PORT = 47913

HOST = "127.0.0.1"

#: Where the database and the token live, unless the environment says otherwise.
DEFAULT_HOME = Path("~/.hermes/plugin-data/vscode-review")

_HOME_ENV = "HERMES_REVIEW_HOME"
_PORT_ENV = "HERMES_REVIEW_PORT"
_RETENTION_ENV = "HERMES_REVIEW_RETENTION_DAYS"

#: How long ``stop`` waits for a broker it asked to stop to go away.
STOP_WAIT_SECONDS = 5.0


def broker_home() -> Path:
    """The data directory for this user, from the environment or the default."""
    raw = os.environ.get(_HOME_ENV)
    return Path(raw).expanduser() if raw else DEFAULT_HOME.expanduser()


def prepare_home(home: Path) -> Path:
    """Create the data directory, readable by nobody else.

    On Windows a mode only toggles the read-only flag and access is governed
    by the profile directory's ACL, so a refused chmod there is not fatal.
    """
    home.mkdir(parents=True, exist_ok=True)
    try:
        home.chmod(0o700)
    except OSError:
        if os.name != "nt":
            raise
    return home


def ensure_token(home: Path) -> str:
    """Return this installation's token, generating it on the first call.

    The file is created with its final mode, not chmod-ed into place after the
    fact: there is no window in which the token is on disk world-readable.

    Two brokers can start at once — two Hermes processes racing to start
    one, or one and a hand-run `serve` — and both find no token. Exactly one of
    them may win, and the other has to come away with the winner's token
    rather than a traceback or a second token nobody is listening for. The
    token is written to a file of its own and then linked into place, which
    is one atomic step that refuses to overwrite: the loser is told the file
    already exists and reads it, and because the link only happens once the
    contents are complete, what it reads is never half a token.
    """
    token_file = home / "token"
    existing = _read_token(token_file)
    if existing:
        return existing

    token = secrets.token_hex(32)
    fd, raw_pending = tempfile.mkstemp(dir=home, prefix="token.")
    pending = Path(raw_pending)
    try:
        os.write(fd, f"{token}\n".encode())
        os.close(fd)
        try:
            os.link(pending, token_file)
        except FileExistsError:
            # Somebody else got there first; theirs is the one in use.
            return _read_token(token_file) or token
    finally:
        pending.unlink(missing_ok=True)
    return token


def _read_token(token_file: Path) -> str | None:
    try:
        token = token_file.read_text().strip()
    except FileNotFoundError:
        return None
    return token or None


def _port(explicit: int | None) -> int:
    if explicit is not None:
        return explicit
    raw = os.environ.get(_PORT_ENV)
    if not raw:
        return DEFAULT_PORT
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"{_PORT_ENV} is not a port number: {raw!r}") from None


def _retention_days() -> float:
    """How long an idle session is kept, from the environment or the default.

    The same number the plugin prunes its snapshot refs by, so the rows and
    the git objects go at the same time. Zero turns retention off.
    """
    raw = os.environ.get(_RETENTION_ENV)
    if not raw:
        return DEFAULT_RETENTION_DAYS
    try:
        return float(raw)
    except ValueError:
        raise SystemExit(
            f"{_RETENTION_ENV} is not a number of days: {raw!r}"
        ) from None


def build_app(home: Path) -> web.Application:
    """Everything the service is, over the data directory at ``home``."""
    prepare_home(home)
    token = ensure_token(home)
    store = Store(home / "broker.db")
    router = Router(store, SubprocessKanbanRunner())
    return make_app(
        store, router, gitread, token, retention_days=_retention_days()
    )


def _serve(args: argparse.Namespace) -> int:
    home = broker_home()
    app = build_app(home)
    port = _port(args.port)
    print(f"hermes-review-broker: http://{HOST}:{port} (home {home})", flush=True)

    async def run() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            # Windows has no loop signal handlers; Ctrl-C there cancels the
            # run instead, and `serve` still cleans up on the way out.
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, request_shutdown, app)
        await serve(app, HOST, port)

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run())
    return 0


def _token(_args: argparse.Namespace) -> int:
    home = broker_home()
    prepare_home(home)
    print(ensure_token(home))
    return 0


def _health(base: str) -> dict | int | None:
    """What the health check says: its JSON, the HTTP status of a refusal,
    or None when nothing answers at all."""
    try:
        with urllib.request.urlopen(base + HEALTH_PATH, timeout=2) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as exc:
        return exc.code
    except (OSError, ValueError):
        return None
    return body if isinstance(body, dict) else 0


def _stop(args: argparse.Namespace) -> int:
    port = _port(args.port)
    base = f"http://{HOST}:{port}"
    health = _health(base)
    if health is None:
        print(f"hermes-review-broker: not running on port {port}")
        return 0
    if not isinstance(health, dict) or health.get("service") != SERVICE_NAME:
        print(
            f"hermes-review-broker: port {port} is answered by something that "
            "is not a broker this command can stop"
        )
        return 1

    token = _read_token(broker_home() / "token")
    if token is None:
        print(f"hermes-review-broker: no token in {broker_home()}; cannot stop it")
        return 1
    request = urllib.request.Request(
        base + "/v1/shutdown",
        method="POST",
        headers={"Authorization": f"Bearer {token}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5):
            pass
    except urllib.error.HTTPError as exc:
        print(f"hermes-review-broker: the broker refused to stop (HTTP {exc.code})")
        return 1
    except OSError:
        # It may have gone between the health check and the request; the
        # wait below is what decides.
        pass

    deadline = time.monotonic() + STOP_WAIT_SECONDS
    while time.monotonic() < deadline:
        if _health(base) is None:
            print(f"hermes-review-broker: stopped (pid {health.get('pid')})")
            return 0
        time.sleep(0.1)
    print(f"hermes-review-broker: still running after {STOP_WAIT_SECONDS:g}s")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hermes_review_broker",
        epilog=(
            "environment:\n"
            "  HERMES_REVIEW_HOME            data directory, default\n"
            "                                ~/.hermes/plugin-data/vscode-review\n"
            "  HERMES_REVIEW_PORT            port to listen on, default 47913\n"
            "  HERMES_REVIEW_RETENTION_DAYS  how long a session and everything\n"
            "                                under it are kept after its last\n"
            "                                activity, default 30; 0 turns\n"
            "                                retention off. A session holding an\n"
            "                                unsent draft comment is always kept.\n"
            "\n"
            "  stop reads HERMES_REVIEW_HOME and HERMES_REVIEW_PORT too, to find\n"
            "  the broker and its token. A broker the Hermes plugin started\n"
            "  read them from the Hermes process that started it.\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser("serve", help="run the broker")
    serve.add_argument("--port", type=int, default=None)
    serve.set_defaults(func=_serve)

    commands.add_parser(
        "token", help="print the token the extension connects with"
    ).set_defaults(func=_token)

    stop = commands.add_parser(
        "stop", help="ask a running broker to stop; succeeds if none is running"
    )
    stop.add_argument("--port", type=int, default=None)
    stop.set_defaults(func=_stop)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
