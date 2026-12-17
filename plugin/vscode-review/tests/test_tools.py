"""The hooks Hermes fires and the three tools the model calls."""

from __future__ import annotations

import itertools
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import procutil
import tools as tools_module
import vscode_review
from snapshot import FileChange, SnapshotResult

SESSION_ID = "local-" + "ab" * 32
TOKEN = "deadbeef"
CODE_PATH = "/fake/bin/code"


# --------------------------------------------------------------------------
# A repository, a fake Hermes, and a plugin registered against both
# --------------------------------------------------------------------------


def git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def toplevel(root: Path) -> str:
    """``root`` the way git prints it, which is how the plugin keeps it.

    On Windows that is ``C:/Users/...``, not ``str(Path)``'s ``C:\\Users\\...``.
    """
    return git(root, "rev-parse", "--show-toplevel")


@pytest.fixture
def repo(tmp_path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "review@example.com")
    git(root, "config", "user.name", "Review Test")
    (root / "README.md").write_text("hello\n")
    git(root, "add", "README.md")
    git(root, "commit", "-q", "-m", "first")
    # git's own idea of the path: a tmp dir can be reached through a symlink,
    # and every assertion about the repo root compares against what git says.
    return Path(git(root, "rev-parse", "--show-toplevel"))


class FakeCtx:
    """What Hermes hands a plugin, recording everything it is asked for."""

    def __init__(self, cwd: Path | str, settings: dict) -> None:
        self.cwd = str(cwd)
        self.settings = settings
        self.hooks: dict = {}
        self.middleware: dict = {}
        self.tools: dict = {}
        self.injected: list = []

    # -- the plugin API ----------------------------------------------------

    def register_hook(self, name, callback):
        self.hooks[name] = callback

    def register_middleware(self, kind, callback):
        self.middleware[kind] = callback

    def register_tool(self, name, toolset, schema, handler, description=""):
        self.tools[name] = {
            "toolset": toolset,
            "schema": schema,
            "handler": handler,
            "description": description,
        }

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def session_cwd(self):
        return self.cwd

    def session_surface(self):
        return "cli"

    def inject_message(self, text, session_key=""):
        self.injected.append((text, session_key))
        return True

    # -- firing hooks and calling tools ------------------------------------

    def start(self, session_id: str = SESSION_ID, wait: bool = True, **kwargs):
        """Fire the session hook, and by default let its registration land.

        The hook hands the repository lookup and the broker upsert to the
        session's background thread, so a test that asserts on what the
        broker was told has to wait for it; one that asserts on the hook
        itself passes ``wait=False``.
        """
        answer = self.hooks["on_session_start"](
            session_id=session_id, platform="cli", model="a-model", **kwargs
        )
        if wait:
            assert tools_module.snapshot_worker().wait_idle(20.0), (
                "the session was never registered"
            )
        return answer

    def end_turn(self, session_id: str = SESSION_ID, wait: bool = True, **kwargs):
        """Fire the end-of-turn hook, and by default let its snapshot land.

        The hook hands the snapshot to a background thread, so a test that
        asserts on what was posted has to wait for it; one that asserts on
        the hook itself passes ``wait=False``.
        """
        answer = self.hooks["post_llm_call"](
            session_id=session_id,
            task_id=session_id,
            turn_id="turn-1",
            user_message="do the thing",
            assistant_response="done",
            platform="cli",
            model="a-model",
            **kwargs,
        )
        if wait:
            assert tools_module.snapshot_worker().wait_idle(20.0), "the snapshot never finished"
        return answer

    def tool_result(
        self,
        result: str = "tool output",
        session_id: str = SESSION_ID,
        execute=None,
    ):
        """Run a tool through the plugin's execution middleware.

        ``execute`` stands in for the rest of Hermes's chain and the tool
        itself; by default it just returns ``result``.
        """
        calls: list = []

        def next_call(args=None):
            calls.append(args)
            return result

        answer = self.middleware["tool_execution"](
            tool_name="terminal",
            args={},
            next_call=execute or next_call,
            session_id=session_id,
            task_id=session_id,
            tool_call_id="call-1",
            turn_id="turn-1",
        )
        self.executed = calls
        return answer

    def llm_request(self, text: str, session_id: str = SESSION_ID):
        """Fire the plugin's request middleware for a request carrying ``text``."""
        request = {
            "model": "a-model",
            "messages": [
                {"role": "user", "content": "do the thing"},
                {"role": "tool", "content": [{"type": "text", "text": text}]},
            ],
        }
        answer = self.middleware["llm_request"](
            request=request,
            original_request=request,
            session_id=session_id,
            task_id=session_id,
            turn_id="turn-1",
            api_request_id="req-1",
        )
        self.last_request = request
        return answer

    def call(self, tool: str, args: dict | None = None, session_id: str = SESSION_ID):
        raw = self.tools[tool]["handler"](args or {}, session_id=session_id)
        return json.loads(raw)


@pytest.fixture
def review_home(tmp_path, monkeypatch) -> Path:
    """The broker's data dir, with the token it writes on first start."""
    home = tmp_path / "review-home"
    home.mkdir()
    (home / "token").write_text(TOKEN)
    monkeypatch.setenv("HERMES_REVIEW_HOME", str(home))
    return home


@pytest.fixture
def make_plugin(review_home, fake_broker, monkeypatch):
    """Register the plugin against a fake Hermes and a fake broker."""
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    # The delivery loop's thread would long-poll the fake broker for the whole
    # test run; the tests drive the box directly instead.
    monkeypatch.setattr(tools_module.DeliveryLoop, "start", lambda self: None)

    seq = itertools.count(1)
    fake_broker.on("POST", r"/v1/sessions", lambda rec: {"session_id": rec.body["session_id"]})
    fake_broker.on("POST", r"/v1/processes/[^/]+/heartbeat", lambda rec: {})
    fake_broker.on(
        "POST",
        r"/v1/sessions/[^/]+/snapshots",
        lambda rec: {"id": "snap", "seq": next(seq), "tree_oid": rec.body["tree_oid"]},
    )

    def _make(cwd, broker_url: str | None = None) -> FakeCtx:
        tools_module.reset_state()
        ctx = FakeCtx(
            cwd,
            {
                "broker_url": broker_url or fake_broker.base_url,
                "code_path": CODE_PATH,
            },
        )
        vscode_review.register(ctx)
        return ctx

    yield _make
    tools_module.reset_state()


@pytest.fixture
def plugin(make_plugin, repo) -> FakeCtx:
    return make_plugin(repo)


@pytest.fixture
def launches(monkeypatch) -> list:
    """Record what the plugin would have launched instead of launching it."""
    calls: list = []
    real_popen = subprocess.Popen

    class FakeProcess:
        pid = 4242

    def popen(argv, **kwargs):
        # Snapshots run git through the very same Popen, so only the editor is
        # intercepted; everything else still has to really run.
        if list(argv)[:1] == [CODE_PATH]:
            calls.append((list(argv), kwargs))
            return FakeProcess()
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(tools_module.subprocess, "Popen", popen)
    return calls


def snapshots(fake_broker) -> list:
    return fake_broker.taken("POST", r"/v1/sessions/[^/]+/snapshots")


def edit(repo: Path, text: str = "changed\n") -> None:
    (repo / "README.md").write_text(text)


# --------------------------------------------------------------------------
# Registration
# --------------------------------------------------------------------------


def test_register_wires_hooks_and_tools(plugin):
    assert set(plugin.hooks) == {
        "on_session_start",
        "pre_llm_call",
        "post_llm_call",
    }
    assert set(plugin.middleware) == {"tool_execution", "llm_request"}
    assert "transform_tool_result" not in plugin.hooks, (
        "Hermes keeps the first string any transform returns, so the carrier"
        " cannot live there"
    )
    assert set(plugin.tools) == {"review_request", "review_reply", "review_threads"}
    assert {t["toolset"] for t in plugin.tools.values()} == {"vscode-review"}
    for name, tool in plugin.tools.items():
        assert tool["schema"]["name"] == name
        assert tool["schema"]["parameters"]["type"] == "object"


def test_the_review_request_description_says_what_pending_means(plugin):
    """The model decides whether to call again from the description, not the result."""
    description = plugin.tools["review_request"]["description"]

    assert "pending" in description
    assert "Hermes Reviews" in description
    assert "no need to call it again" in description


def test_session_outside_git_is_ignored(make_plugin, fake_broker, tmp_path):
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    ctx = make_plugin(plain)

    ctx.start()
    ctx.end_turn()

    assert fake_broker.requests == []


def second_repo(tmp_path) -> Path:
    root = tmp_path / "other"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "review@example.com")
    git(root, "config", "user.name", "Review Test")
    (root / "notes.txt").write_text("other\n")
    git(root, "add", "notes.txt")
    git(root, "commit", "-q", "-m", "first")
    return Path(git(root, "rev-parse", "--show-toplevel"))


def registrations(fake_broker) -> list:
    return fake_broker.taken("POST", r"/v1/sessions$")


def test_a_session_moved_into_a_repo_is_picked_up(make_plugin, fake_broker, repo, tmp_path):
    """Changing a chat's working directory takes effect without restarting Hermes."""
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    ctx = make_plugin(plain)
    ctx.start()
    assert registrations(fake_broker) == []

    ctx.cwd = str(repo)
    ctx.start()

    [registered] = registrations(fake_broker)
    assert registered.body["repo_root"] == toplevel(repo)


def test_a_session_moved_to_another_repo_follows_it(plugin, repo, fake_broker, tmp_path):
    other = second_repo(tmp_path)
    plugin.start()
    plugin.cwd = str(other)
    plugin.start()

    roots = [r.body["repo_root"] for r in registrations(fake_broker)]
    assert roots[-1] == toplevel(other)
    # Its diffs are taken against the new repository, not the old one's commit.
    assert registrations(fake_broker)[-1].body["base_commit"] == git(other, "rev-parse", "HEAD")
    (other / "notes.txt").write_text("changed\n")
    plugin.end_turn()
    assert [f["path"] for f in snapshots(fake_broker)[-1].body["files"]] == ["notes.txt"]


# --------------------------------------------------------------------------
# Snapshots at the end of a turn
# --------------------------------------------------------------------------


def test_post_llm_call_skips_unchanged_tree(plugin, repo, fake_broker):
    plugin.start()
    edit(repo)

    plugin.end_turn()
    plugin.end_turn()

    assert len(snapshots(fake_broker)) == 1


def test_unchanged_tree_is_not_reposted(plugin, fake_broker):
    """A chat that changed nothing never appears in the sidebar at all."""
    plugin.start()

    plugin.end_turn()

    assert snapshots(fake_broker) == []


def test_post_llm_call_posts_the_changed_files_and_the_base(plugin, repo, fake_broker):
    plugin.start()
    base = git(repo, "rev-parse", "HEAD")
    edit(repo)
    (repo / "new.txt").write_text("new\n")

    plugin.end_turn()

    body = snapshots(fake_broker)[0].body
    assert body["base_commit"] == base
    assert body["review_requested"] is False
    assert body["truncated"] is False
    assert body["total_files"] == 2
    assert sorted(f["path"] for f in body["files"]) == ["README.md", "new.txt"]


def test_post_llm_call_broker_down_does_not_raise(make_plugin, repo, dead_port):
    ctx = make_plugin(repo, broker_url=f"http://127.0.0.1:{dead_port}")

    ctx.start()
    edit(repo)

    assert ctx.end_turn() is None


def test_missing_token_makes_hooks_noop(make_plugin, repo, fake_broker, monkeypatch, tmp_path):
    empty = tmp_path / "no-broker-yet"
    empty.mkdir()
    monkeypatch.setenv("HERMES_REVIEW_HOME", str(empty))
    ctx = make_plugin(repo)

    ctx.start()
    edit(repo)
    ctx.end_turn()

    assert fake_broker.requests == []
    assert ctx.call("review_request") == {
        "success": False,
        "error": "review broker token not found; start the broker",
    }


def test_hook_exception_never_propagates(plugin, repo, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("git fell over")

    monkeypatch.setattr(tools_module, "end_of_turn_snapshot", boom)
    plugin.start()
    edit(repo)

    assert plugin.end_turn() is None


# --------------------------------------------------------------------------
# The turn does not wait for the snapshot
# --------------------------------------------------------------------------


def stall_the_snapshot(
    monkeypatch,
    released: threading.Event,
    limit: float = 10.0,
    entered: threading.Event | None = None,
    canned: object | None = None,
):
    """Hold every snapshot until ``released``, counting the attempts.

    ``entered`` is set as the first attempt begins, so a test can open the
    window it needs instead of racing the worker thread for it. ``canned`` is
    returned by the *first* attempt instead of taking the real snapshot: what
    is being measured is when the worker runs, not what git produces, and a
    real snapshot inside the window makes the wait that follows depend on how
    fast the box runs several git subprocesses.
    """
    attempts: list[str] = []
    real = tools_module.end_of_turn_snapshot

    def stalled(root, session_id, seq, base):
        attempts.append(session_id)
        if entered is not None:
            entered.set()
        first = len(attempts) == 1
        released.wait(limit)
        if canned is not None and first:
            return canned
        return real(root, session_id, seq, base)

    monkeypatch.setattr(tools_module, "end_of_turn_snapshot", stalled)
    return attempts


def test_post_llm_call_returns_while_the_snapshot_is_stalled(
    plugin, repo, fake_broker, monkeypatch, wait_until
):
    """The hook must not spend a turn's hook budget on git or on the broker."""
    released = threading.Event()
    stall_the_snapshot(monkeypatch, released)
    answered = threading.Event()
    fake_broker.on(
        "POST",
        r"/v1/sessions/[^/]+/snapshots",
        lambda rec: (answered.wait(10.0), {"id": "s", "seq": 1, "tree_oid": "t"})[1],
    )
    plugin.start()
    edit(repo)

    began = time.monotonic()
    plugin.end_turn(wait=False)
    took = time.monotonic() - began

    assert took < 1.0, f"the hook blocked for {took:.1f}s"
    assert snapshots(fake_broker) == []
    released.set()
    answered.set()
    wait_until(lambda: len(snapshots(fake_broker)) == 1, what="the stalled snapshot")


def test_turns_behind_a_stalled_snapshot_coalesce(
    plugin, repo, fake_broker, monkeypatch, wait_until
):
    """A repository slower than the turns posts the last tree, not every tree."""
    released = threading.Event()
    entered = threading.Event()
    # The first attempt answers without touching git: the coalescing is what
    # is under test, and a real snapshot in the middle of it would make the
    # window depend on how long several git subprocesses take on this box.
    canned = (
        SnapshotResult(
            tree="t0", ref_commit="c0", files=[FileChange(status="M", path="README.md")]
        ),
        None,
        False,
    )
    attempts = stall_the_snapshot(
        monkeypatch, released, limit=30.0, entered=entered, canned=canned
    )
    plugin.start()

    edit(repo, "one\n")
    plugin.end_turn(wait=False)
    # The window has to be open before the turns that must coalesce into it,
    # or they are merely likely to arrive while the first attempt is held.
    wait_until(entered.is_set, what="the first snapshot to begin")
    (repo / "second.txt").write_text("two\n")
    plugin.end_turn(wait=False)
    (repo / "third.txt").write_text("three\n")
    plugin.end_turn(wait=False)
    # Only now: the stall ends once the turns it has to swallow are in.
    released.set()

    wait_until(lambda: len(attempts) >= 2, what="the coalesced snapshot")
    assert tools_module.snapshot_worker().wait_idle(30.0), "the snapshot never finished"
    assert len(attempts) == 2
    posted = snapshots(fake_broker)
    assert len(posted) <= 2
    assert "third.txt" in [f["path"] for f in posted[-1].body["files"]]


def test_a_snapshot_in_flight_does_not_outlive_a_reload(
    plugin, repo, fake_broker, monkeypatch, wait_until
):
    """What a reload forgot must not come back from a thread that was already busy."""
    released = threading.Event()
    attempts = stall_the_snapshot(monkeypatch, released, limit=10.0)
    plugin.start()
    edit(repo)
    plugin.end_turn(wait=False)
    wait_until(lambda: len(attempts) == 1, what="the snapshot to start")

    tools_module.reset_state()
    released.set()
    time.sleep(1.0)

    assert snapshots(fake_broker) == []


def test_post_llm_call_does_not_ack_on_the_hook_thread(
    plugin, repo, fake_broker, wait_until
):
    """A broker that accepts and never answers must not cost the hook its budget.

    Hermes bounds this hook for the whole process: a callback that overruns
    is abandoned and then suppressed for every session, so an end-of-turn
    flush that pays 5 s per boxed delivery takes the snapshots of unrelated
    sessions down with it.
    """
    answered = threading.Event()
    fake_broker.on(
        "POST",
        r"/v1/deliveries/[^/]+/ack",
        lambda rec: (answered.wait(30.0), {"applied": True, "state": "delivered"})[1],
    )
    plugin.start()
    # Injectable, so the flush has something to settle rather than box again.
    tools_module._SESSIONS[SESSION_ID].session_key = "gateway-key"
    for n in range(8):
        tools_module.box().put(SESSION_ID, f"d{n}", f"[VS Code review] thing {n}")

    began = time.monotonic()
    plugin.end_turn(wait=False)
    took = time.monotonic() - began

    assert took < 0.5, f"the hook blocked on the broker for {took:.1f}s"
    assert len(plugin.injected) == 1, "the deliveries were still handed over"
    answered.set()
    tools_module.delivery_loop().acks.retry_pending()
    wait_until(lambda: len(acks_taken(fake_broker)) == 8, what="the owed acks")
    assert {rec.body["how"] for rec in acks_taken(fake_broker)} == {"next-turn"}


def stall_the_repo_lookup(monkeypatch, released: threading.Event):
    """Hold the repository lookup, as a cold NFS or a busy git would."""
    real = tools_module.repo_root

    def stalled(cwd: str) -> str:
        released.wait(30.0)
        return real(cwd)

    monkeypatch.setattr(tools_module, "repo_root", stalled)


def test_on_session_start_does_not_wait_for_git_or_the_broker(
    plugin, repo, fake_broker, monkeypatch, wait_until
):
    """Every session shares this hook's gate key, so a slow one skips the others.

    ``on_session_start`` carries no tool or turn id, so Hermes gates it on
    one key for the whole process: while one session's hook is in flight
    another's is dropped, not queued, and that session is then unknown for
    the rest of its turn.
    """
    released = threading.Event()
    stall_the_repo_lookup(monkeypatch, released)
    accepted = threading.Event()
    fake_broker.on(
        "POST",
        r"/v1/sessions",
        lambda rec: (accepted.wait(30.0), {"session_id": rec.body["session_id"]})[1],
    )

    began = time.monotonic()
    plugin.start(wait=False)
    took = time.monotonic() - began

    assert took < 0.5, f"the hook blocked for {took:.1f}s"
    assert fake_broker.taken("POST", r"/v1/sessions") == []

    released.set()
    accepted.set()
    wait_until(
        lambda: len(fake_broker.taken("POST", r"/v1/sessions")) == 1,
        what="the registration the hook handed over",
    )
    assert tools_module.sessions()[SESSION_ID].repo_root == toplevel(repo)


def test_a_turn_ending_behind_a_slow_registration_still_snapshots(
    plugin, repo, fake_broker, monkeypatch, wait_until
):
    """The snapshot queues behind the registration rather than finding no session."""
    released = threading.Event()
    stall_the_repo_lookup(monkeypatch, released)
    plugin.start(wait=False)
    edit(repo)

    plugin.end_turn(wait=False)
    released.set()

    wait_until(lambda: len(snapshots(fake_broker)) == 1, what="the queued snapshot")
    assert [f["path"] for f in snapshots(fake_broker)[0].body["files"]] == ["README.md"]


# --------------------------------------------------------------------------
# The last turn of a process that is about to exit
# --------------------------------------------------------------------------


CHILD = Path(__file__).resolve().parent / "exit_child.py"
PLUGIN_DIR = Path(__file__).resolve().parent.parent


def run_exit_child(fake_broker, repo: Path, task: str | None, takes: float) -> tuple:
    """Run one turn in a child process that then exits. Returns (result, seconds)."""
    # The delivery loop polls for the child's whole life; answering slowly is
    # what the real broker does, and it keeps the long poll out of the way.
    fake_broker.on(
        "GET",
        r"/v1/processes/[^/]+/deliveries",
        lambda rec: (time.sleep(2.0), [])[1],
    )
    env = dict(os.environ)
    env.pop("HERMES_KANBAN_TASK", None)
    if task is not None:
        env["HERMES_KANBAN_TASK"] = task
    began = time.monotonic()
    done = subprocess.run(
        [
            sys.executable,
            str(CHILD),
            str(PLUGIN_DIR),
            fake_broker.base_url,
            str(repo),
            "local-worker-session",
            str(takes),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    return done, time.monotonic() - began


def test_a_kanban_worker_posts_its_last_snapshot_before_it_exits(
    plugin, repo, fake_broker
):
    """A card's final state is the one the user most wants, and it used to be lost.

    The end-of-turn snapshot is handed to a daemon thread, and a worker
    exits straight after its last turn, so the thread died before git had
    written the tree, let alone before the broker heard about it.
    """
    edit(repo)

    done, took = run_exit_child(fake_broker, repo, task="t_abcd1234", takes=0.6)

    assert done.returncode == 0, done.stderr
    assert len(snapshots(fake_broker)) == 1, "the worker's last snapshot was lost"
    assert took < tools_module.EXIT_DRAIN_SECONDS, f"it waited {took:.1f}s"


def test_a_process_with_no_card_is_not_held_up_when_it_exits(plugin, repo, fake_broker):
    """The gateway hosts every other session; its shutdown must not wait on git."""
    edit(repo)

    done, took = run_exit_child(fake_broker, repo, task=None, takes=20.0)

    assert done.returncode == 0, done.stderr
    assert took < tools_module.GATEWAY_DRAIN_SECONDS + 5.0, f"it waited {took:.1f}s"


def test_only_a_card_s_worker_spends_the_whole_exit_budget(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_abcd1234")
    assert tools_module.exit_drain_seconds() == tools_module.EXIT_DRAIN_SECONDS

    monkeypatch.delenv("HERMES_KANBAN_TASK")
    assert tools_module.exit_drain_seconds() == tools_module.GATEWAY_DRAIN_SECONDS


def test_the_turn_hook_leaves_the_heartbeat_to_the_delivery_loop(plugin, repo, fake_broker):
    """A heartbeat is one more HTTP call the hook's thread must not make."""
    plugin.start()
    edit(repo)

    plugin.end_turn()

    assert fake_broker.taken("POST", r"/v1/processes/[^/]+/heartbeat") == []


# --------------------------------------------------------------------------
# Mid-turn delivery
# --------------------------------------------------------------------------


def acks_taken(fake_broker) -> list:
    return fake_broker.taken("POST", r"/v1/deliveries/[^/]+/ack")


def test_the_tool_result_is_returned_unchanged_when_nothing_is_boxed(plugin):
    plugin.start()

    assert plugin.tool_result("the terminal said hello") == "the terminal said hello"


def test_the_middleware_carries_a_boxed_review_on_the_tool_result(plugin, fake_broker):
    fake_broker.accept_acks()
    plugin.start()
    tools_module.box().put(SESSION_ID, "d1", "[VS Code review] fix the thing")

    carried = plugin.tool_result("the terminal said hello")

    assert carried.startswith("the terminal said hello")
    assert "fix the thing" in carried
    assert "[vscode-review delivery d1]" in carried
    # The tool itself still ran, exactly once.
    assert plugin.executed == [None]


def test_the_review_is_acked_only_once_the_request_carries_it(plugin, fake_broker):
    """Appending text is not delivery: the request going out is the proof."""
    fake_broker.accept_acks()
    plugin.start()
    tools_module.box().put(SESSION_ID, "d1", "[VS Code review] fix the thing")
    carried = plugin.tool_result("the terminal said hello")

    plugin.llm_request("a request from before the carry")
    tools_module.delivery_loop().acks.retry_pending()

    assert acks_taken(fake_broker) == [], "nothing proves the model has it yet"

    plugin.llm_request(carried)
    tools_module.delivery_loop().acks.retry_pending()

    assert [rec.body["how"] for rec in acks_taken(fake_broker)] == ["steer"]
    assert acks_taken(fake_broker)[0].body["ok"] is True


def test_the_request_middleware_leaves_the_request_alone(plugin, fake_broker):
    """It only watches: returning a payload would make it a rewriter."""
    fake_broker.accept_acks()
    plugin.start()
    tools_module.box().put(SESSION_ID, "d1", "[VS Code review] fix the thing")
    carried = plugin.tool_result("the terminal said hello")

    assert plugin.llm_request(carried) is None
    assert plugin.last_request["messages"][0]["content"] == "do the thing"


def test_a_review_the_model_never_got_is_boxed_again_at_turn_end(plugin, fake_broker):
    """A turn that ended before the request went out still owes the review."""
    fake_broker.accept_acks()
    plugin.start()
    tools_module.box().put(SESSION_ID, "d1", "[VS Code review] fix the thing")
    plugin.tool_result("the terminal said hello")

    plugin.end_turn()

    tools_module.delivery_loop().acks.retry_pending()
    assert acks_taken(fake_broker) == [], "it was carried, not delivered"
    # Boxed again, so the next tool result or the TTL can carry it.
    assert [
        delivery_id for delivery_id, _, _ in tools_module.box().take(SESSION_ID)
    ] == ["d1"]


def test_carrying_does_not_wait_on_the_broker(plugin, fake_broker):
    """A tool call with nothing to do with reviews must not pay for a sick broker."""
    answered = threading.Event()
    fake_broker.on(
        "POST",
        r"/v1/deliveries/[^/]+/ack",
        lambda rec: (answered.wait(10.0), {"applied": True, "state": "delivered"})[1],
    )
    plugin.start()
    tools_module.box().put(SESSION_ID, "d1", "[VS Code review] fix the thing")

    began = time.monotonic()
    carried = plugin.tool_result("the terminal said hello")
    plugin.llm_request(carried)
    took = time.monotonic() - began

    assert "fix the thing" in carried
    assert took < 0.1, f"the carrier blocked for {took:.2f}s"
    assert acks_taken(fake_broker) == []
    answered.set()
    tools_module.delivery_loop().acks.retry_pending()
    assert acks_taken(fake_broker)[0].body["how"] == "steer"


def test_a_failing_tool_is_not_swallowed_by_the_carrier(plugin):
    """The middleware wraps the tool; it must not change what a failure does."""
    plugin.start()
    tools_module.box().put(SESSION_ID, "d1", "[VS Code review] fix the thing")

    def boom(args=None):
        raise RuntimeError("the tool blew up")

    with pytest.raises(RuntimeError, match="the tool blew up"):
        plugin.tool_result(execute=boom)

    # The review is still boxed: nothing carried it.
    assert len(tools_module.box().take(SESSION_ID)) == 1


def test_a_result_that_is_not_text_keeps_the_review_boxed(plugin):
    """Appending to a non-string result would corrupt it; the box waits."""
    plugin.start()
    tools_module.box().put(SESSION_ID, "d1", "[VS Code review] fix the thing")

    assert plugin.tool_result(execute=lambda args=None: {"content": "structured"}) == {
        "content": "structured"
    }
    assert len(tools_module.box().take(SESSION_ID)) == 1


# --------------------------------------------------------------------------
# review_request
# --------------------------------------------------------------------------


@pytest.mark.skipif(
    os.name == "nt",
    reason="the fake launchers are extensionless, which shutil.which on Windows does not find",
)
def test_find_code_prefers_a_windows_install_to_path(tmp_path, monkeypatch):
    """No user's path is baked in: the launcher is looked for, Windows first."""
    # The /mnt/c lookup is the Linux (WSL) branch; pin it on every CI runner.
    monkeypatch.setattr(procutil, "is_windows", lambda: False)
    monkeypatch.setattr(procutil, "is_macos", lambda: False)
    user = tmp_path / "Users" / "someone" / "bin" / "code"
    user.parent.mkdir(parents=True)
    user.write_text("#!/bin/sh\n")
    user.chmod(0o755)
    on_path = tmp_path / "path" / "code"
    on_path.parent.mkdir()
    on_path.write_text("#!/bin/sh\n")
    on_path.chmod(0o755)
    monkeypatch.setenv("PATH", str(on_path.parent))
    find = tools_module.find_code

    monkeypatch.setattr(tools_module, "WINDOWS_CODE_GLOBS", (str(tmp_path / "Users/*/bin/code"),))
    find.cache_clear()
    assert find() == str(user)

    monkeypatch.setattr(tools_module, "WINDOWS_CODE_GLOBS", (str(tmp_path / "nowhere/*/code"),))
    find.cache_clear()
    assert find() == str(on_path)

    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    find.cache_clear()
    assert find() == "code"
    find.cache_clear()


def test_review_request_launches_code_with_repo_root(plugin, repo, fake_broker, launches):
    plugin.start()
    edit(repo)

    answer = plugin.call("review_request", {"note": "ready for you"})

    assert answer["success"] is True
    assert answer["files"] == 1
    assert isinstance(answer["snapshot_seq"], int)
    argv, kwargs = launches[0]
    assert argv == [CODE_PATH, toplevel(repo)]
    # Its own session (POSIX) or process group (Windows): a Ctrl-C in Hermes's
    # terminal must not close the editor.
    for key, value in procutil.own_group_kwargs().items():
        assert kwargs[key] == value
    # The editor outlives the turn, so it must hold none of Hermes's streams:
    # anything it wrote would land in the middle of the session's own output.
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert snapshots(fake_broker)[-1].body["review_requested"] is True
    assert snapshots(fake_broker)[-1].body["note"] == "ready for you"


def test_review_request_can_point_at_another_worktree(plugin, repo, fake_broker, launches, tmp_path):
    """The work is in a worktree the session never cd'd into: review that one.

    With ``base`` the diff covers the branch's commits too, not only what is
    uncommitted, and the session stays on that repository for later turns.
    """
    other = second_repo(tmp_path)
    fork = git(other, "rev-parse", "HEAD")
    (other / "feature.txt").write_text("committed on the branch\n")
    git(other, "add", "feature.txt")
    git(other, "commit", "-q", "-m", "feature")
    plugin.start()

    answer = plugin.call(
        "review_request", {"note": "PR", "repo": str(other), "base": "HEAD~1"}
    )

    assert answer["success"] is True, answer
    assert registrations(fake_broker)[-1].body["repo_root"] == toplevel(other)
    posted = snapshots(fake_broker)[-1].body
    assert posted["base_commit"] == fork
    assert [f["path"] for f in posted["files"]] == ["feature.txt"]
    assert launches[-1][0] == [CODE_PATH, toplevel(other)]

    # The next turn still snapshots the worktree, though the session's own
    # directory is the first repository.
    (other / "notes.txt").write_text("more\n")
    plugin.end_turn()
    assert sorted(f["path"] for f in snapshots(fake_broker)[-1].body["files"]) == [
        "feature.txt",
        "notes.txt",
    ]


def test_review_request_refuses_a_repo_that_is_not_one(plugin, repo, fake_broker, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    plugin.start()

    answer = plugin.call("review_request", {"repo": str(plain)})

    assert answer["success"] is False
    assert "not inside a git repository" in answer["error"]
    assert snapshots(fake_broker) == []


def test_review_request_refuses_an_unknown_base(plugin, repo, fake_broker):
    plugin.start()

    answer = plugin.call("review_request", {"base": "no-such-branch"})

    assert answer["success"] is False
    assert "no-such-branch" in answer["error"]


def test_review_request_keeps_the_snapshot_when_code_cannot_be_launched(
    plugin, repo, fake_broker, monkeypatch
):
    """No VS Code on this machine still leaves the user a snapshot to look at."""

    real_popen = subprocess.Popen

    def no_such_binary(argv, **kwargs):
        # Only the editor is missing; the snapshot's git still has to run.
        if list(argv)[:1] == [CODE_PATH]:
            raise FileNotFoundError(2, "No such file or directory", CODE_PATH)
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(tools_module.subprocess, "Popen", no_such_binary)
    plugin.start()
    edit(repo)

    answer = plugin.call("review_request")

    assert answer["success"] is True
    assert answer["files"] == 1
    assert answer["editor_error"].startswith(f"could not launch VS Code at {CODE_PATH}")
    assert snapshots(fake_broker)[-1].body["review_requested"] is True


def test_review_request_registers_a_session_the_hooks_never_did(
    plugin, repo, fake_broker, launches
):
    """A plugin loaded mid-session, or a broker restarted on a fresh database.

    The snapshot route 404s a session the broker has never been told about,
    so a tool that resolves one itself has to register it the way the hook
    would have.
    """
    edit(repo)

    answer = plugin.call("review_request")

    assert answer["success"] is True
    registered = fake_broker.taken("POST", r"/v1/sessions")
    assert [rec.body["session_id"] for rec in registered] == [SESSION_ID]
    assert registered[0].body["repo_root"] == toplevel(repo)


def test_review_request_reposts_even_when_unchanged(plugin, repo, fake_broker, launches):
    plugin.start()
    edit(repo)
    plugin.end_turn()

    plugin.call("review_request")

    posted = snapshots(fake_broker)
    assert len(posted) == 2
    assert posted[0].body["review_requested"] is False
    assert posted[1].body["review_requested"] is True


def stall_the_first_snapshot(monkeypatch, released: threading.Event, limit: float = 10.0):
    """Hold only the first snapshot, so a later one is free to overtake it."""
    attempts: list[str] = []
    real = tools_module.end_of_turn_snapshot

    def maybe_stalled(root, session_id, seq, base):
        first = not attempts
        attempts.append(session_id)
        if first:
            released.wait(limit)
        return real(root, session_id, seq, base)

    monkeypatch.setattr(tools_module, "end_of_turn_snapshot", maybe_stalled)
    return attempts


@pytest.mark.parametrize("attempt", range(5))
def test_a_review_request_cannot_overtake_a_snapshot_already_in_flight(
    plugin, repo, fake_broker, monkeypatch, wait_until, launches, attempt
):
    """The broker numbers snapshots as they arrive, so the review request posts last.

    An end-of-turn snapshot that is still in git must reach the broker before
    the review request the model made afterwards; otherwise the older tree
    becomes the latest snapshot and hides the one a human was asked to read.
    """
    released = threading.Event()
    attempts = stall_the_first_snapshot(monkeypatch, released)
    plugin.start()
    edit(repo, "one\n")

    plugin.end_turn(wait=False)
    wait_until(lambda: len(attempts) == 1, what="the end-of-turn snapshot to start")

    answers: list = []
    caller = threading.Thread(target=lambda: answers.append(plugin.call("review_request")))
    caller.start()
    try:
        # Long enough that a review request free to snapshot on this thread
        # would have posted by now.
        time.sleep(0.3)
        released.set()
        caller.join(timeout=30)
    finally:
        released.set()
    assert not caller.is_alive(), "review_request never came back"

    assert answers[0]["success"] is True
    assert answers[0]["files"] == 1
    posted = snapshots(fake_broker)
    assert [rec.body["review_requested"] for rec in posted] == [False, True]
    # The broker numbers snapshots as it receives them, so the review
    # request's own number is the last one it handed out.
    assert answers[0]["snapshot_seq"] == len(posted)


def test_review_request_opens_the_editor_while_a_slow_snapshot_finishes(
    plugin, repo, fake_broker, monkeypatch, launches
):
    """A wait that runs out is not a failure: the snapshot is still coming.

    The job posts with the review request set when it finishes, so the
    extension opens the diffs then; telling the model to try again would
    only ask for the same review twice.
    """
    released = threading.Event()
    monkeypatch.setattr(tools_module, "REVIEW_SNAPSHOT_WAIT", 0.5)
    stall_the_first_snapshot(monkeypatch, released, limit=10.0)
    plugin.start()
    edit(repo)
    plugin.end_turn(wait=False)

    try:
        answer = plugin.call("review_request", {"note": "look at this"})
        assert answer == {
            "success": True,
            "pending": True,
            "message": (
                "the snapshot is still being taken;"
                " it will appear in Hermes Reviews when ready"
            ),
        }
        assert [argv[0] for argv, _ in launches] == [CODE_PATH]
    finally:
        released.set()

    assert tools_module.snapshot_worker().wait_idle(30.0), "the snapshot never finished"
    requested = [rec for rec in snapshots(fake_broker) if rec.body["review_requested"]]
    assert len(requested) == 1
    assert requested[0].body["note"] == "look at this"


def test_a_retry_while_a_review_is_pending_does_not_ask_for_a_second_one(
    plugin, repo, fake_broker, monkeypatch, launches
):
    """Two tries at one request are still one thing to review."""
    released = threading.Event()
    monkeypatch.setattr(tools_module, "REVIEW_SNAPSHOT_WAIT", 0.5)
    stall_the_first_snapshot(monkeypatch, released, limit=10.0)
    plugin.start()
    edit(repo)
    plugin.end_turn(wait=False)

    try:
        first = plugin.call("review_request", {"note": "first ask"})
        second = plugin.call("review_request", {"note": "second ask"})
        assert first["pending"] is True
        assert second["pending"] is True
    finally:
        released.set()

    assert tools_module.snapshot_worker().wait_idle(30.0), "the snapshot never finished"
    requested = [rec for rec in snapshots(fake_broker) if rec.body["review_requested"]]
    assert len(requested) == 1, "a retry queued a second review request"
    # It had not started, so the newer note is the one that was meant.
    assert requested[0].body["note"] == "second ask"


def test_a_reload_lets_a_waiting_review_request_go(plugin, repo, monkeypatch, launches):
    """A reload throws the queued work away, so nobody should wait out the budget."""
    released = threading.Event()
    stall_the_first_snapshot(monkeypatch, released, limit=10.0)
    plugin.start()
    edit(repo)
    plugin.end_turn(wait=False)

    answers: list = []
    finished: list = []

    def ask() -> None:
        answers.append(plugin.call("review_request"))
        finished.append(time.monotonic())

    caller = threading.Thread(target=ask)
    caller.start()
    try:
        # Long enough that the call is waiting on the stalled snapshot.
        time.sleep(0.3)
        mark = time.monotonic()
        tools_module.reset_state()
        caller.join(timeout=10)
    finally:
        released.set()

    assert finished, "review_request never came back"
    assert finished[0] - mark < 1.0, "the caller waited out the whole budget"
    assert answers[0] == {
        "success": False,
        "error": "the review plugin was reloaded; try again",
    }


def test_a_handover_that_raises_fails_the_call_and_leaves_no_orphan(
    plugin, repo, fake_broker, monkeypatch, launches
):
    """A worker that cannot take the job must not wedge the session for good.

    The pending entry goes in before the job is handed over, and the handover
    can raise rather than refuse politely: a process at its thread ceiling
    raises when it is asked for another one. The entry used to be left behind
    with nobody to finish it, so every later request joined it, waited out the
    whole budget and reported a snapshot that nobody was taking.
    """
    monkeypatch.setattr(tools_module, "REVIEW_SNAPSHOT_WAIT", 5.0)
    worker = tools_module.snapshot_worker()
    healthy = worker.submit
    tries: list[str] = []

    def flaky(session_id, job, **kwargs):
        tries.append(session_id)
        if len(tries) == 1:
            raise RuntimeError("can't start new thread")
        return healthy(session_id, job, **kwargs)

    # After the session is registered: that registration is handed to the
    # very same worker, and this is about the review request's handover.
    plugin.start()
    monkeypatch.setattr(worker, "submit", flaky)
    edit(repo)

    first = plugin.call("review_request", {"note": "first ask"})
    assert first == {
        "success": False,
        "error": "review_request failed: can't start new thread",
    }

    second = plugin.call("review_request", {"note": "second ask"})
    assert "pending" not in second, "the next call joined a job nobody was running"
    assert second["success"] is True
    assert second["files"] == 1
    requested = [rec for rec in snapshots(fake_broker) if rec.body["review_requested"]]
    assert [rec.body["note"] for rec in requested] == ["second ask"]


def test_a_reload_landing_mid_handover_does_not_promise_a_snapshot(
    plugin, repo, monkeypatch, launches
):
    """A request queued just before the reload throws the queue away.

    The reload lets go of the waiters it can see and only then empties the
    worker, so a request arriving in between is accepted by a worker that is
    not stopping yet and dropped a moment later. It has to be told that, not
    left to wait out the budget and then be told its review is on its way.
    """
    released = threading.Event()
    stall_the_first_snapshot(monkeypatch, released, limit=10.0)
    monkeypatch.setattr(tools_module, "REVIEW_SNAPSHOT_WAIT", 5.0)
    plugin.start()
    edit(repo)
    plugin.end_turn(wait=False)

    worker = tools_module.snapshot_worker()
    empty_the_queue = worker.stop
    answers: list = []
    finished: list = []
    racers: list = []

    def ask() -> None:
        answers.append(plugin.call("review_request"))
        finished.append(time.monotonic())

    def let_one_in_first(*args, **kwargs):
        caller = threading.Thread(target=ask)
        racers.append(caller)
        caller.start()
        # Long enough for it to have been accepted and to be waiting.
        time.sleep(0.3)
        return empty_the_queue(*args, **kwargs)

    monkeypatch.setattr(worker, "stop", let_one_in_first)

    try:
        tools_module.reset_state()
        back = time.monotonic()
        for racer in racers:
            racer.join(timeout=10)
    finally:
        released.set()

    assert finished, "the request that raced the reload never came back"
    assert answers[0] == {
        "success": False,
        "error": "the review plugin was reloaded; try again",
    }
    assert finished[0] - back < 1.0, "the caller waited on work the reload had dropped"


def test_review_request_outside_git_says_so(make_plugin, tmp_path, launches):
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    ctx = make_plugin(plain)

    assert ctx.call("review_request") == {
        "success": False,
        "error": "this session is not in a git repository",
    }
    assert launches == []


def test_review_request_broker_down_returns_error_json(make_plugin, repo, dead_port, launches):
    url = f"http://127.0.0.1:{dead_port}"
    ctx = make_plugin(repo, broker_url=url)
    ctx.start()
    edit(repo)

    assert ctx.call("review_request") == {
        "success": False,
        "error": f"review broker is not reachable at {url}",
    }
    assert launches == []


# --------------------------------------------------------------------------
# review_reply and review_threads
# --------------------------------------------------------------------------


def test_review_reply_passes_resolve(plugin, fake_broker):
    fake_broker.on("POST", r"/v1/threads/[^/]+/replies", lambda rec: {"id": "c1"})
    fake_broker.on(
        "GET",
        r"/v1/sessions/[^/]+/threads",
        lambda rec: [{"id": "t1", "status": "resolved"}],
    )
    plugin.start()

    answer = plugin.call("review_reply", {"thread_id": "t1", "body": "fixed", "resolve": True})

    assert answer == {"success": True, "thread_status": "resolved"}
    sent = fake_broker.taken("POST", r"/v1/threads/[^/]+/replies")[0]
    assert sent.path == "/v1/threads/t1/replies"
    assert sent.body == {"body": "fixed", "resolve": True}


def test_reading_a_thread_status_back_does_not_disable_the_session(
    make_plugin, repo, fake_broker, tmp_path
):
    """A status read-back must not decide the session is unreviewable."""
    fake_broker.on("POST", r"/v1/threads/[^/]+/replies", lambda rec: {"id": "c1"})
    fake_broker.on("GET", r"/v1/sessions/[^/]+/threads", lambda rec: [])
    elsewhere = tmp_path / "not-a-repo"
    elsewhere.mkdir()
    ctx = make_plugin(elsewhere)

    assert ctx.call("review_reply", {"thread_id": "t1", "body": "fixed"}) == {
        "success": True,
        "thread_status": "open",
    }

    # The session was in no repository while that status was read, but it is
    # in one now, and the plugin has to be able to see that.
    ctx.cwd = str(repo)
    edit(repo)
    assert ctx.call("review_request")["success"] is True


def test_review_reply_needs_a_thread_and_a_body(plugin):
    plugin.start()

    answer = plugin.call("review_reply", {"thread_id": "t1", "body": "   "})

    assert answer["success"] is False
    assert "body" in answer["error"]


def test_review_threads_lists_the_open_threads(plugin, fake_broker):
    fake_broker.on(
        "GET",
        r"/v1/sessions/[^/]+/threads",
        lambda rec: [
            {
                "id": "t1",
                "path": "src/app.py",
                "side": "head",
                "start_line": 10,
                "end_line": 12,
                "status": "open",
                "anchor_text": "def go():",
                "comments": [
                    {"id": "c1", "author": "reviewer", "body": "rename this", "state": "delivered"}
                ],
            }
        ],
    )
    plugin.start()

    answer = plugin.call("review_threads")

    assert answer["success"] is True
    assert answer["threads"] == [
        {
            "id": "t1",
            "path": "src/app.py",
            "side": "head",
            "start_line": 10,
            "end_line": 12,
            "status": "open",
            "anchor_text": "def go():",
            "comments": [{"author": "reviewer", "body": "rename this"}],
        }
    ]
    assert fake_broker.taken("GET", r"/v1/sessions/[^/]+/threads")[0].query == {"status": "open"}


def test_review_threads_broker_down_returns_error_json(make_plugin, repo, dead_port):
    url = f"http://127.0.0.1:{dead_port}"
    ctx = make_plugin(repo, broker_url=url)
    ctx.start()

    assert ctx.call("review_threads") == {
        "success": False,
        "error": f"review broker is not reachable at {url}",
    }


# --------------------------------------------------------------------------
# Retention: old snapshot refs are pruned, off the hook's thread
# --------------------------------------------------------------------------


@pytest.fixture
def pruned(monkeypatch) -> list:
    """Record every prune instead of running git, with the thread it ran on."""
    calls: list = []

    def fake_prune(repo, max_age_days=30.0, now=None, timeout=10.0):
        calls.append(
            {
                "repo": str(repo),
                "max_age_days": max_age_days,
                "now": now,
                "thread": threading.current_thread(),
            }
        )
        return 0

    monkeypatch.setattr(tools_module.snapshot_module, "prune_refs", fake_prune)
    return calls


def test_prune_runs_at_most_once_per_day_per_repo(plugin, pruned):
    start = 1_700_000_000.0
    one = "/tmp/repo-one"
    two = "/tmp/repo-two"

    assert tools_module.maybe_prune_refs(one, now=start) is True
    assert tools_module.maybe_prune_refs(one, now=start + 3600) is False
    assert tools_module.maybe_prune_refs(one, now=start + 23 * 3600) is False
    # A different repository has its own clock.
    assert tools_module.maybe_prune_refs(two, now=start + 60) is True
    # A day later the first one comes round again.
    assert tools_module.maybe_prune_refs(one, now=start + 86401) is True

    assert [(c["repo"], c["now"]) for c in pruned] == [
        (one, start),
        (two, start + 60),
        (one, start + 86401),
    ]
    assert {c["max_age_days"] for c in pruned} == {30.0}


def test_prune_disabled_when_retention_is_zero(make_plugin, repo, pruned):
    ctx = make_plugin(repo)
    ctx.settings["ref_retention_days"] = 0

    assert tools_module.maybe_prune_refs(str(repo), now=1_700_000_000.0) is False
    assert pruned == []

    ctx.start()
    edit(repo)
    ctx.end_turn()
    assert pruned == []


def test_prune_honours_a_configured_retention(make_plugin, repo, pruned):
    ctx = make_plugin(repo)
    ctx.settings["ref_retention_days"] = "7"

    assert tools_module.maybe_prune_refs(str(repo), now=1_700_000_000.0) is True
    assert pruned[0]["max_age_days"] == 7.0


def test_prune_never_runs_on_the_hook_thread(plugin, repo, pruned, fake_broker):
    plugin.start()
    edit(repo)
    plugin.end_turn()

    assert len(pruned) == 1, pruned
    assert pruned[0]["repo"] == toplevel(repo)
    assert pruned[0]["thread"] is not threading.current_thread()
    assert pruned[0]["thread"] is not threading.main_thread()
    assert snapshots(fake_broker), "the snapshot itself still posted"

    # The second turn in the same day does not prune again.
    edit(repo, "changed again\n")
    plugin.end_turn()
    assert len(pruned) == 1, pruned
