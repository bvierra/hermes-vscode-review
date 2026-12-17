"""Who the session is, as the broker needs to know it.

A Hermes process hosts more than one kind of session: the gateway runs the
desktop, TUI and CLI sessions together, while each kanban card gets a process
of its own. They differ in the two things delivery depends on - whether there
is a session key to inject into, and whether a card stands behind the session -
so both are settled here, once, from a hook's kwargs.

Stdlib only.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

# The surfaces Hermes names in `platform`. Anything else (a new surface, or a
# hook that passes nothing) is treated as a desktop session, which is the
# least surprising default: it is injectable and not card-bound.
KNOWN_KINDS = ("cli", "tui", "desktop")
KANBAN = "kanban"
TITLE_LIMIT = 60


@dataclass
class SessionInfo:
    """One Hermes session, as this process sees it."""

    session_id: str
    session_key: str = ""
    kind: str = "desktop"
    title: str = ""
    profile: str = "default"
    cwd: str = ""
    repo_root: str | None = None
    task_id: str | None = None
    board: str | None = None
    card_status: str | None = None
    running: bool = False

    @classmethod
    def from_hook(
        cls,
        ctx: Any,
        hook_kwargs: dict[str, Any],
        previous: "SessionInfo | None" = None,
        repo_root: str | None = None,
        session_key: str | None = None,
        cwd: str | None = None,
    ) -> "SessionInfo":
        """Build the session, reading what the caller has not already read.

        ``session_key`` and ``cwd`` are bound to the thread Hermes called the
        hook on, so a caller that has left that thread - the background
        worker a hook handed its registration to - reads them where they
        still mean something and passes them in here.
        """
        task_id = os.environ.get("HERMES_KANBAN_TASK") or None
        platform = hook_kwargs.get("platform")
        kind = _kind(platform, task_id)
        return cls(
            session_id=str(hook_kwargs.get("session_id") or ""),
            session_key=bound_session_key() if session_key is None else session_key,
            kind=kind,
            title=_title(kind, task_id, hook_kwargs.get("user_message"), previous),
            profile=os.environ.get("HERMES_PROFILE") or "default",
            cwd=_cwd(ctx) if cwd is None else cwd,
            repo_root=repo_root if repo_root is not None else _previous(previous, "repo_root"),
            task_id=task_id,
            board=os.environ.get("HERMES_KANBAN_BOARD") or None,
            card_status=_previous(previous, "card_status"),
            # A hook can fire while a turn is running, and the kwargs say
            # nothing about that. Only what this process already knew does.
            running=bool(_previous(previous, "running")),
        )

    def to_payload(self, process_id: str, base_commit: str | None = None) -> dict[str, Any]:
        """The `SessionIn` body for `POST /v1/sessions`."""
        return {
            "session_id": self.session_id,
            "session_key": self.session_key,
            "kind": self.kind,
            "title": self.title,
            "profile": self.profile,
            "cwd": self.cwd,
            "repo_root": self.repo_root,
            "base_commit": base_commit,
            "process_id": process_id,
            "task_id": self.task_id,
            "board": self.board,
            "card_status": self.card_status,
        }


def bound_session_key() -> str:
    """The gateway's key for the running session, or "" when there is none.

    A kanban worker has no gateway at all, so the import itself fails there.
    That is the normal case, not an error: a keyless session simply cannot be
    injected into, and its deliveries ride a tool result instead.
    """
    try:
        from gateway.session_context import bound_session_key as _bound
    except Exception:
        return ""
    try:
        return _bound() or ""
    except Exception:
        return ""


def _kind(platform: Any, task_id: str | None) -> str:
    if platform == KANBAN or task_id:
        return KANBAN
    if platform in KNOWN_KINDS:
        return str(platform)
    return "desktop"


def _title(
    kind: str, task_id: str | None, user_message: Any, previous: "SessionInfo | None"
) -> str:
    if kind == KANBAN:
        # The card's own title is not in the worker's environment; its id is
        # what this process can actually say about itself.
        return task_id or ""
    kept = _previous(previous, "title")
    if kept:
        return str(kept)
    if not user_message:
        return ""
    return str(user_message)[:TITLE_LIMIT]


def _cwd(ctx: Any) -> str:
    getter = getattr(ctx, "session_cwd", None)
    if getter is None:
        return ""
    try:
        return str(getter() or "")
    except Exception:
        return ""


def _previous(previous: "SessionInfo | None", field: str) -> Any:
    return getattr(previous, field, None) if previous is not None else None
