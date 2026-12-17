"""A small HTTP client for the review broker.

Stdlib only: this runs inside Hermes's own interpreter, so it may not import
anything the user did not already install for Hermes itself.

Two failures are told apart, because they need different answers:

``BrokerUnavailable``
    the broker is down, unreachable, slow or broken (connection error, timeout,
    5xx, unreadable body). Callers skip the work and log; a review broker that
    is not running must never break a Hermes turn.

``BrokerError``
    the broker answered, and said no (4xx). The request itself was wrong, so a
    tool handler reports it to the model instead of retrying for ever.
"""

from __future__ import annotations

import http.client
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

DEFAULT_HOME = "~/.hermes/plugin-data/vscode-review"
DEFAULT_TIMEOUT = 5.0
# A long poll is meant to block for `wait` seconds, so its socket timeout has
# to outlast the wait itself; the margin covers the round trip and the
# broker's own handover.
POLL_TIMEOUT_MARGIN = 10.0


class BrokerUnavailable(Exception):
    """The broker could not be reached, or failed on its own side."""


class BrokerDown(BrokerUnavailable):
    """The connection itself failed (refused, reset or aborted), with no answer.

    That is what a stopped broker looks like: refused on most hosts, while
    some (WSL's mirrored networking among them) accept the connection on the
    broker's behalf and then reset it. A 5xx or a timeout is never this: the
    broker had the request then, and may already have acted on it.
    """


_CONNECTION_FAILED = (ConnectionRefusedError, ConnectionResetError, ConnectionAbortedError)


def _refused(exc: BaseException) -> bool:
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    return isinstance(reason, _CONNECTION_FAILED)


class BrokerError(Exception):
    """The broker refused the request (4xx)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"broker returned {status}: {message}")
        self.status = status
        self.message = message


_PROCESS_ID: str | None = None


def process_id() -> str:
    """This Hermes process's broker identity, made once and kept.

    The pid alone is not enough: pids are reused, and a stale row for a dead
    process would then look like the live one.
    """
    global _PROCESS_ID
    if _PROCESS_ID is None:
        _PROCESS_ID = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
    return _PROCESS_ID


def load_token(home: str | os.PathLike[str] | None = None) -> str | None:
    """Read the shared secret the broker wrote, or None when there is none."""
    base = home if home is not None else os.environ.get("HERMES_REVIEW_HOME") or DEFAULT_HOME
    try:
        text = Path(base).expanduser().joinpath("token").read_text(encoding="utf-8")
    except OSError:
        return None
    return text.strip() or None


# Bound here so the class's own ``process_id`` property can still reach it.
_this_process_id = process_id


class BrokerClient:
    """Every call either returns, or raises BrokerUnavailable / BrokerError."""

    def __init__(
        self,
        base_url: str,
        token: str,
        timeout: float = DEFAULT_TIMEOUT,
        process_id: str | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._process_id = process_id

    @property
    def process_id(self) -> str:
        return self._process_id or _this_process_id()

    # -- routes ------------------------------------------------------------

    def register_session(self, info: dict[str, Any]) -> str:
        body = self._request("POST", "/v1/sessions", info)
        return str((body or {}).get("session_id", ""))

    def heartbeat(self, process_id: str, session_ids: list[str]) -> None:
        self._request(
            "POST",
            f"/v1/processes/{_seg(process_id)}/heartbeat",
            {"session_ids": list(session_ids)},
        )

    def post_snapshot(self, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", f"/v1/sessions/{_seg(session_id)}/snapshots", payload) or {}

    def poll(self, process_id: str, wait: float = 25) -> list[dict[str, Any]]:
        path = f"/v1/processes/{_seg(process_id)}/deliveries?{urllib.parse.urlencode({'wait': wait})}"
        body = self._request("GET", path, timeout=float(wait) + POLL_TIMEOUT_MARGIN)
        return list(body or [])

    def ack(
        self, delivery_id: str, ok: bool, reason: str | None = None, how: str | None = None
    ) -> dict[str, Any]:
        """Tell the broker what became of a delivery.

        ``process_id`` is always sent: the broker fences acks against the
        process that holds the claim, and an ack without it is a 400.
        """
        return (
            self._request(
                "POST",
                f"/v1/deliveries/{_seg(delivery_id)}/ack",
                {"process_id": self.process_id, "ok": bool(ok), "reason": reason, "how": how},
            )
            or {}
        )

    def threads(self, session_id: str, status: str = "open") -> list[dict[str, Any]]:
        query = urllib.parse.urlencode({"status": status})
        body = self._request("GET", f"/v1/sessions/{_seg(session_id)}/threads?{query}")
        return list(body or [])

    def reply(self, thread_id: str, body: str, resolve: bool = False) -> dict[str, Any]:
        return (
            self._request(
                "POST",
                f"/v1/threads/{_seg(thread_id)}/replies",
                {"body": body, "resolve": bool(resolve)},
            )
            or {}
        )

    # -- transport ---------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        body: Any = None,
        timeout: float | None = None,
    ) -> Any:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base_url + path, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self.token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")

        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:  # a subclass of URLError: catch it first
            raise _from_http_error(exc) from exc
        except urllib.error.URLError as exc:
            kind = BrokerDown if _refused(exc) else BrokerUnavailable
            raise kind(f"{method} {path}: {exc.reason}") from exc
        except http.client.HTTPException as exc:
            # urllib does not wrap what `getresponse()` and `read()` raise, and
            # a half-sent reply (IncompleteRead, BadStatusLine) is not an
            # OSError. A broker killed mid-answer is still a broker that is down.
            raise BrokerUnavailable(f"{method} {path}: {type(exc).__name__}: {exc}") from exc
        except (TimeoutError, OSError) as exc:
            # socket.timeout is TimeoutError, and ConnectionError is an OSError.
            kind = BrokerDown if _refused(exc) else BrokerUnavailable
            raise kind(f"{method} {path}: {exc}") from exc
        except Exception as exc:
            # Nothing else escapes: a review broker must never be the reason a
            # Hermes turn raises.
            raise BrokerUnavailable(f"{method} {path}: {type(exc).__name__}: {exc}") from exc

        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError as exc:
            # A broker that answers with something other than JSON is as good
            # as down, and nothing downstream could use the body anyway.
            raise BrokerUnavailable(f"{method} {path}: unreadable response") from exc


def _from_http_error(exc: urllib.error.HTTPError) -> Exception:
    if exc.code >= 500:
        return BrokerUnavailable(f"broker returned {exc.code}")
    return BrokerError(exc.code, _error_message(exc))


def _error_message(exc: urllib.error.HTTPError) -> str:
    """The broker's ``{"error": ...}`` text, or the status line (401 is empty)."""
    try:
        raw = exc.read()
    except OSError:
        raw = b""
    if raw:
        try:
            parsed = json.loads(raw)
        except ValueError:
            return raw.decode("utf-8", "replace")[:500]
        if isinstance(parsed, dict) and "error" in parsed:
            return str(parsed["error"])
        return str(parsed)[:500]
    return exc.reason or ""


def _seg(value: str) -> str:
    """Quote one path segment: ids come from the broker and the environment."""
    return urllib.parse.quote(str(value), safe="")
