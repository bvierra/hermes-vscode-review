"""The plugin's stdlib HTTP client for the broker."""

from __future__ import annotations

import os
import socket
import threading
import time

import pytest

import client as client_module
from client import BrokerClient, BrokerError, BrokerUnavailable, load_token, process_id

TOKEN = "deadbeef"

#: Windows refuses a loopback connection only after about 2 s (it retries the
#: SYN first), so a client meant to see the refusal waits longer than that.
#: The plugin's own client waits 5 s by default.
REFUSAL_TIMEOUT = 5


def make_client(fake_broker, **kwargs) -> BrokerClient:
    return BrokerClient(fake_broker.base_url, TOKEN, **kwargs)


# --------------------------------------------------------------------------
# A broker that is down must never raise anything else into a Hermes turn.
# --------------------------------------------------------------------------


def test_client_raises_broker_unavailable_on_refused(dead_port):
    client = BrokerClient(f"http://127.0.0.1:{dead_port}", TOKEN, timeout=REFUSAL_TIMEOUT)

    with pytest.raises(BrokerUnavailable):
        client.register_session({"session_id": "s1"})


def test_a_refused_connection_says_the_broker_is_down(dead_port):
    """Refused means nothing was sent, so the caller may safely send it again."""
    client = BrokerClient(f"http://127.0.0.1:{dead_port}", TOKEN, timeout=REFUSAL_TIMEOUT)

    with pytest.raises(client_module.BrokerDown):
        client.reply("t-1", "hi")


def test_client_raises_on_500(fake_broker):
    fake_broker.on("POST", r"/v1/sessions", lambda rec: (500, {"error": "boom"}))
    client = make_client(fake_broker)

    with pytest.raises(BrokerUnavailable) as raised:
        client.register_session({"session_id": "s1"})
    # The broker got the request: it is not down, and may have acted on it.
    assert not isinstance(raised.value, client_module.BrokerDown)


def test_client_raises_broker_error_with_status_on_404(fake_broker):
    fake_broker.on(
        "POST", r"/v1/sessions/[^/]+/snapshots", lambda rec: (404, {"error": "unknown session: s1"})
    )
    client = make_client(fake_broker)

    with pytest.raises(BrokerError) as caught:
        client.post_snapshot("s1", {"tree": "t"})

    assert caught.value.status == 404
    assert "unknown session" in caught.value.message


def test_client_raises_broker_error_on_401_with_empty_body(fake_broker):
    fake_broker.on("GET", r"/v1/sessions/[^/]+/threads", lambda rec: (401, None))
    client = make_client(fake_broker)

    with pytest.raises(BrokerError) as caught:
        client.threads("s1", "open")

    assert caught.value.status == 401


# --------------------------------------------------------------------------
# Requests
# --------------------------------------------------------------------------


def test_register_session_sends_bearer_token_and_returns_id(fake_broker):
    fake_broker.on("POST", r"/v1/sessions", lambda rec: {"session_id": rec.body["session_id"]})
    client = make_client(fake_broker)

    assert client.register_session({"session_id": "s1", "kind": "kanban"}) == "s1"

    sent = fake_broker.taken("POST", r"/v1/sessions")[0]
    assert sent.headers["authorization"] == f"Bearer {TOKEN}"
    assert sent.body == {"session_id": "s1", "kind": "kanban"}


def test_heartbeat_posts_session_ids_under_the_process(fake_broker):
    fake_broker.on("POST", r"/v1/processes/[^/]+/heartbeat", lambda rec: {})
    client = make_client(fake_broker)

    client.heartbeat("123-abcd", ["s1", "s2"])

    sent = fake_broker.taken("POST", r"/v1/processes/[^/]+/heartbeat")[0]
    assert sent.path == "/v1/processes/123-abcd/heartbeat"
    assert sent.body == {"session_ids": ["s1", "s2"]}


def test_poll_sends_wait_and_returns_deliveries(fake_broker):
    fake_broker.serve_batches([[{"delivery_id": "d1", "session_id": "s1", "content": "hi"}]])
    client = make_client(fake_broker)

    assert client.poll("123-abcd", wait=3) == [
        {"delivery_id": "d1", "session_id": "s1", "content": "hi"}
    ]

    sent = fake_broker.taken("GET", r"/v1/processes/[^/]+/deliveries")[0]
    assert sent.query == {"wait": "3"}


def test_poll_waits_longer_than_the_default_timeout(fake_broker):
    """A long poll's HTTP timeout is wait + 10 s, not the 5 s default."""

    def slow(rec):
        time.sleep(0.6)
        return []

    fake_broker.on("GET", r"/v1/processes/[^/]+/deliveries", slow)
    client = make_client(fake_broker, timeout=0.2)

    assert client.poll("123-abcd", wait=1) == []


def test_ack_always_sends_process_id(fake_broker):
    fake_broker.accept_acks()
    client = make_client(fake_broker, process_id="123-abcd")

    assert client.ack("d1", True, None, "steer") == {"applied": True, "state": "delivered"}

    sent = fake_broker.taken("POST", r"/v1/deliveries/[^/]+/ack")[0]
    assert sent.path == "/v1/deliveries/d1/ack"
    assert sent.body == {"process_id": "123-abcd", "ok": True, "reason": None, "how": "steer"}


def test_ack_defaults_its_process_id_to_this_process(fake_broker):
    fake_broker.accept_acks()
    client = make_client(fake_broker)

    client.ack("d1", False, "inject refused", None)

    sent = fake_broker.taken("POST", r"/v1/deliveries/[^/]+/ack")[0]
    assert sent.body["process_id"] == process_id()


def test_post_snapshot_returns_the_stored_snapshot(fake_broker):
    fake_broker.on(
        "POST",
        r"/v1/sessions/[^/]+/snapshots",
        lambda rec: {"id": "snap1", "seq": 3, "tree": rec.body["tree"]},
    )
    client = make_client(fake_broker)

    stored = client.post_snapshot("s1", {"tree": "abc", "base": "def", "files": []})

    assert stored == {"id": "snap1", "seq": 3, "tree": "abc"}


def test_threads_sends_the_status_filter(fake_broker):
    fake_broker.on("GET", r"/v1/sessions/[^/]+/threads", lambda rec: [{"id": "t1"}])
    client = make_client(fake_broker)

    assert client.threads("s1", "all") == [{"id": "t1"}]

    sent = fake_broker.taken("GET", r"/v1/sessions/[^/]+/threads")[0]
    assert sent.path == "/v1/sessions/s1/threads"
    assert sent.query == {"status": "all"}


def test_reply_posts_body_and_resolve(fake_broker):
    fake_broker.on("POST", r"/v1/threads/[^/]+/replies", lambda rec: {"id": "c1"})
    client = make_client(fake_broker)

    assert client.reply("t1", "fixed", resolve=True) == {"id": "c1"}

    sent = fake_broker.taken("POST", r"/v1/threads/[^/]+/replies")[0]
    assert sent.body == {"body": "fixed", "resolve": True}


# --------------------------------------------------------------------------
# Token and process identity
# --------------------------------------------------------------------------


def test_load_token_reads_and_strips_the_token_file(tmp_path):
    (tmp_path / "token").write_text("abc123\n")

    assert load_token(tmp_path) == "abc123"


def test_load_token_returns_none_when_there_is_no_token(tmp_path):
    assert load_token(tmp_path) is None


def test_load_token_defaults_to_the_review_home_env(tmp_path, monkeypatch):
    (tmp_path / "token").write_text("fromenv")
    monkeypatch.setenv("HERMES_REVIEW_HOME", str(tmp_path))

    assert load_token() == "fromenv"


def test_process_id_is_stable_and_carries_this_pid():
    first = process_id()

    assert first == process_id()
    assert first.startswith(f"{os.getpid()}-")
    assert len(first.split("-", 1)[1]) == 8


# --------------------------------------------------------------------------
# A broker that answers badly is still just a broker that is down
# --------------------------------------------------------------------------


@pytest.fixture
def raw_broker():
    """A socket answering one request with bytes of the test's choosing."""
    listeners: list[socket.socket] = []

    def serve(response: bytes | None) -> str:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listeners.append(listener)

        def run() -> None:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                try:
                    conn.recv(65536)
                    if response:
                        conn.sendall(response)
                except OSError:
                    pass

        threading.Thread(target=run, daemon=True).start()
        return f"http://127.0.0.1:{listener.getsockname()[1]}"

    yield serve
    for listener in listeners:
        listener.close()


def test_a_body_that_stops_short_is_a_broker_outage(raw_broker):
    """Content-Length promises 100 bytes and the broker dies after six."""
    url = raw_broker(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nsix!!!")
    client = BrokerClient(url, TOKEN, timeout=2)

    with pytest.raises(BrokerUnavailable):
        client.threads("s1")


def test_a_broker_that_hangs_up_before_answering_is_an_outage(raw_broker):
    client = BrokerClient(raw_broker(None), TOKEN, timeout=2)

    with pytest.raises(BrokerUnavailable):
        client.threads("s1")


def test_a_reply_that_is_not_http_is_an_outage(raw_broker):
    client = BrokerClient(raw_broker(b"MUMBLE\r\n\r\n"), TOKEN, timeout=2)

    with pytest.raises(BrokerUnavailable):
        client.threads("s1")


def test_a_two_hundred_that_is_not_json_is_an_outage(raw_broker):
    body = b"<html>a proxy said no</html>"
    url = raw_broker(
        b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body)
    )
    client = BrokerClient(url, TOKEN, timeout=2)

    with pytest.raises(BrokerUnavailable):
        client.threads("s1")


def test_a_broker_that_never_answers_times_out_as_an_outage(raw_broker):
    url = raw_broker(b"")  # accepts the request and says nothing
    client = BrokerClient(url, TOKEN, timeout=0.3)

    with pytest.raises(BrokerUnavailable):
        client.threads("s1")


def test_nothing_else_escapes_the_transport(monkeypatch, fake_broker):
    """Whatever urllib finds to raise, a caller only ever sees the two."""

    def explode(*args, **kwargs):
        raise ValueError("a urllib corner nobody has met yet")

    monkeypatch.setattr(client_module.urllib.request, "urlopen", explode)

    with pytest.raises(BrokerUnavailable):
        make_client(fake_broker).threads("s1")
