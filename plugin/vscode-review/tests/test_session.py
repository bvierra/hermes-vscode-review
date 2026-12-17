"""Session identity: what the plugin tells the broker about a Hermes session."""

from __future__ import annotations

import sys
import types

import pytest

from session import SessionInfo


class FakeCtx:
    """The slice of the plugin context session identity uses."""

    def __init__(self, cwd: str = "/repo", inject: bool = True) -> None:
        self._cwd = cwd
        self.injected: list[tuple[str, str]] = []
        self._inject = inject

    def session_cwd(self) -> str:
        return self._cwd

    def inject_message(self, text: str, session_key: str = "") -> bool:
        self.injected.append((text, session_key))
        return self._inject


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_BOARD", "HERMES_PROFILE"):
        monkeypatch.delenv(name, raising=False)


def test_session_info_kanban_from_env(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_1")
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "default")

    info = SessionInfo.from_hook(FakeCtx(), {"session_id": "s1", "platform": "cli"})

    assert info.kind == "kanban"
    assert info.task_id == "t_1"
    assert info.board == "default"


def test_kanban_platform_alone_makes_a_kanban_session():
    info = SessionInfo.from_hook(FakeCtx(), {"session_id": "s1", "platform": "kanban"})

    assert info.kind == "kanban"
    assert info.task_id is None


@pytest.mark.parametrize("platform", ["cli", "tui", "desktop"])
def test_known_platforms_pass_through_as_kind(platform):
    info = SessionInfo.from_hook(FakeCtx(), {"session_id": "s1", "platform": platform})

    assert info.kind == platform


@pytest.mark.parametrize("platform", ["gateway", "", None])
def test_unknown_platform_falls_back_to_desktop(platform):
    info = SessionInfo.from_hook(FakeCtx(), {"session_id": "s1", "platform": platform})

    assert info.kind == "desktop"


def gateway_module(monkeypatch, bound_session_key) -> None:
    """Put a gateway.session_context in the import cache, or None to kill it."""
    module = types.ModuleType("gateway.session_context")
    module.bound_session_key = bound_session_key
    monkeypatch.setitem(sys.modules, "gateway", types.ModuleType("gateway"))
    monkeypatch.setitem(sys.modules, "gateway.session_context", module)


def test_session_key_is_empty_when_the_gateway_module_is_missing(monkeypatch):
    """A kanban worker has no gateway; importing its session context fails."""
    monkeypatch.setitem(sys.modules, "gateway.session_context", None)

    info = SessionInfo.from_hook(FakeCtx(), {"session_id": "s1", "platform": "kanban"})

    assert info.session_key == ""


def test_session_key_comes_from_the_gateway_when_there_is_one(monkeypatch):
    gateway_module(monkeypatch, lambda: "agent:main:local:dm:s1")

    info = SessionInfo.from_hook(FakeCtx(), {"session_id": "s1", "platform": "desktop"})

    assert info.session_key == "agent:main:local:dm:s1"


def test_session_key_is_empty_when_the_gateway_raises(monkeypatch):
    def no_session():
        raise RuntimeError("no session is bound on this thread")

    gateway_module(monkeypatch, no_session)

    info = SessionInfo.from_hook(FakeCtx(), {"session_id": "s1", "platform": "desktop"})

    assert info.session_key == ""


def test_title_is_the_kanban_task_id(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_1")

    info = SessionInfo.from_hook(
        FakeCtx(), {"session_id": "s1", "platform": "kanban", "user_message": "ignore me"}
    )

    assert info.title == "t_1"


def test_title_is_the_first_user_message_cut_to_sixty_chars():
    info = SessionInfo.from_hook(
        FakeCtx(), {"session_id": "s1", "platform": "tui", "user_message": "x" * 200}
    )

    assert info.title == "x" * 60


def test_title_keeps_the_first_user_message_seen():
    first = SessionInfo.from_hook(
        FakeCtx(), {"session_id": "s1", "platform": "tui", "user_message": "first"}
    )

    later = SessionInfo.from_hook(
        FakeCtx(),
        {"session_id": "s1", "platform": "tui", "user_message": "second"},
        previous=first,
    )

    assert later.title == "first"


def test_cwd_comes_from_the_context_and_profile_from_the_env(monkeypatch):
    monkeypatch.setenv("HERMES_PROFILE", "worker")

    info = SessionInfo.from_hook(FakeCtx(cwd="/repo/sub"), {"session_id": "s1", "platform": "cli"})

    assert info.cwd == "/repo/sub"
    assert info.profile == "worker"


def test_profile_defaults_to_default():
    info = SessionInfo.from_hook(FakeCtx(), {"session_id": "s1", "platform": "cli"})

    assert info.profile == "default"


def test_a_context_without_a_cwd_does_not_raise():
    class Bare:
        pass

    info = SessionInfo.from_hook(Bare(), {"session_id": "s1", "platform": "cli"})

    assert info.cwd == ""


def test_payload_carries_the_session_in_fields(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_1")
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "default")

    info = SessionInfo.from_hook(
        FakeCtx(), {"session_id": "s1", "platform": "kanban"}, repo_root="/repo"
    )
    payload = info.to_payload("123-abcd", base_commit="abc")

    assert payload == {
        "session_id": "s1",
        "session_key": "",
        "kind": "kanban",
        "title": "t_1",
        "profile": "default",
        "cwd": "/repo",
        "repo_root": "/repo",
        "base_commit": "abc",
        "process_id": "123-abcd",
        "task_id": "t_1",
        "board": "default",
        "card_status": None,
    }


def test_a_hook_mid_turn_does_not_make_a_running_session_look_idle():
    """post_llm_call fires per turn; rebuilding there must not clear `running`.

    A session that looks idle takes the inject path, which queues behind the
    turn that is actually running and then starts a turn of its own.
    """
    first = SessionInfo.from_hook(FakeCtx(), {"session_id": "s1", "platform": "tui"})
    first.running = True

    later = SessionInfo.from_hook(
        FakeCtx(), {"session_id": "s1", "platform": "tui"}, previous=first
    )

    assert later.running is True


def test_running_defaults_to_false_and_can_be_set():
    info = SessionInfo.from_hook(FakeCtx(), {"session_id": "s1", "platform": "cli"})

    assert info.running is False

    info.running = True

    assert info.running is True
