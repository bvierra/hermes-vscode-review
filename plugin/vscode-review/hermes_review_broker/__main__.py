"""``python -m hermes_review_broker serve | token | install-unit``.

The broker is a per-user service on the loopback interface. Its whole access
control is one token file in the data directory, so that directory is created
``0700`` and the token ``0600``, generated once on the first start and never
rotated behind a running plugin's back.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
import tempfile
from pathlib import Path

from aiohttp import web

from . import gitread
from .api import DEFAULT_RETENTION_DAYS, SERVER_OPTIONS, make_app
from .kanban import SubprocessKanbanRunner
from .router import Router
from .store import Store

__all__ = [
    "DEFAULT_PORT",
    "broker_home",
    "ensure_token",
    "install_unit",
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

_UNIT_NAME = "hermes-review-broker.service"
_UNIT_TEMPLATE = Path(__file__).resolve().parent.parent.parent / "systemd" / _UNIT_NAME
_EXECSTART_PLACEHOLDER = "@EXECSTART@"


def broker_home() -> Path:
    """The data directory for this user, from the environment or the default."""
    raw = os.environ.get(_HOME_ENV)
    return Path(raw).expanduser() if raw else DEFAULT_HOME.expanduser()


def prepare_home(home: Path) -> Path:
    """Create the data directory, readable by nobody else."""
    home.mkdir(parents=True, exist_ok=True)
    home.chmod(0o700)
    return home


def ensure_token(home: Path) -> str:
    """Return this installation's token, generating it on the first call.

    The file is created with its final mode, not chmod-ed into place after the
    fact: there is no window in which the token is on disk world-readable.

    Two services can start at once — a systemd unit and a hand-run `serve`,
    two units racing after a reboot — and both find no token. Exactly one of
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


def install_unit(target: Path, python: str) -> Path:
    """Write the user unit, pointed at ``python`` from this checkout.

    ``systemctl`` is not run: enabling and starting a service is the user's
    call, not an installer's.
    """
    try:
        template = _UNIT_TEMPLATE.read_text()
    except FileNotFoundError:
        # The unit points at a checkout's venv, so it is only ever written
        # from a checkout. Say which file is missing rather than half-write.
        raise SystemExit(f"unit template not found: {_UNIT_TEMPLATE}") from None
    unit = template.replace(
        _EXECSTART_PLACEHOLDER, f"{python} -m hermes_review_broker serve"
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(unit)
    return target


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
    web.run_app(app, host=HOST, port=port, print=None, **SERVER_OPTIONS)
    return 0


def _token(_args: argparse.Namespace) -> int:
    home = broker_home()
    prepare_home(home)
    print(ensure_token(home))
    return 0


def _install_unit(_args: argparse.Namespace) -> int:
    target = Path("~/.config/systemd/user").expanduser() / _UNIT_NAME
    install_unit(target, python=sys.executable)
    print(f"wrote {target}")
    print("enable it yourself: systemctl --user enable --now hermes-review-broker")
    return 0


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
            "  A broker started by the systemd unit reads these from the unit,\n"
            "  not from the shell you type in.\n"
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

    commands.add_parser(
        "install-unit", help="write the systemd user unit (does not start it)"
    ).set_defaults(func=_install_unit)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
