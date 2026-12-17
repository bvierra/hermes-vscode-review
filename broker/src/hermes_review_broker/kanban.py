"""The real :class:`~.router.KanbanRunner`: the ``hermes kanban`` CLI.

Every call is an argv list run without a shell and with a timeout, so a hung
CLI cannot wedge the broker. A bare ``hermes`` invocation may print a
``1Password: applied N secret`` line before its own output, so JSON is parsed
from the first ``{``. Free-text positionals go after ``--`` so that text
beginning with a dash reaches the card instead of being read as a flag.
"""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any

from .router import KanbanError

__all__ = ["SubprocessKanbanRunner"]

#: The id the CLI prints when it creates a card.
_TASK_ID = re.compile(r"\bt_[0-9a-f]{8}\b")


class SubprocessKanbanRunner:
    """Drives ``hermes kanban`` for the router."""

    def __init__(
        self, hermes: str = "hermes", board: str | None = None, timeout: float = 60
    ) -> None:
        self._hermes = hermes
        self._board = board
        self._timeout = timeout

    # -- the KanbanRunner protocol ----------------------------------------

    def show(self, task_id: str) -> dict[str, Any]:
        out = self._run(["show", task_id, "--json"])
        payload = _json_object(out)
        task = payload.get("task")
        if not isinstance(task, dict):
            raise KanbanError(f"show {task_id}: no task object in output")
        return task

    def send_back(self, task_id: str, reason: str) -> None:
        """Return a reviewed card to its implementer.

        ``request-changes`` is the right verb while a reviewer run is active;
        once that run has ended it exits non-zero (``not in an active review
        run``), and ``reopen-review`` is what moves an idle card in review back
        to its implementer. Any failure of the first verb falls through to the
        second rather than being matched on the CLI's wording; if the card
        genuinely cannot be sent back, both failures are reported, since the
        first verb's message is usually the one that says why.
        """
        try:
            self._run(["request-changes", task_id, "--", reason])
        except KanbanError as first:
            try:
                self._run(["reopen-review", task_id, "--reason", reason])
            except KanbanError as second:
                raise KanbanError(
                    f"request-changes: {first}; reopen-review: {second}"
                ) from first

    def complete(self, task_id: str, summary: str) -> None:
        self._run(["complete", task_id, "--summary", summary])

    def create_followup(self, parent: dict[str, Any], body: str) -> str:
        """Create a child of ``parent`` with the same assignee and workspace."""
        argv = [
            "create",
            f"Review follow-up: {parent.get('title') or parent.get('id')}",
            "--body-file",
            "-",
            "--assignee",
            str(parent.get("assignee") or "default"),
            "--parent",
            str(parent["id"]),
            "--workspace",
            _workspace(parent),
        ]
        out = self._run(argv, stdin=body)
        match = _TASK_ID.search(out)
        if not match:
            raise KanbanError(f"create: no task id in output: {out.strip()[:200]}")
        return match.group(0)

    def comment(self, task_id: str, text: str) -> None:
        self._run(["comment", task_id, "--", text])

    # -- plumbing ----------------------------------------------------------

    def _argv(self, args: list[str]) -> list[str]:
        board = ["--board", self._board] if self._board else []
        return [self._hermes, "kanban", *board, *args]

    def _run(self, args: list[str], stdin: str | None = None) -> str:
        argv = self._argv(args)
        try:
            proc = subprocess.run(  # noqa: S603 - argv list, no shell
                argv,
                capture_output=True,
                text=True,
                timeout=self._timeout,
                input=stdin,
            )
        except subprocess.TimeoutExpired as exc:
            raise KanbanError(
                f"{' '.join(args[:2])}: timed out after {self._timeout}s"
            ) from exc
        except OSError as exc:
            raise KanbanError(f"{' '.join(args[:2])}: {exc}") from exc
        if proc.returncode != 0:
            detail = ((proc.stderr or "") + (proc.stdout or "")).strip()
            raise KanbanError(
                f"{' '.join(args[:2])} exited {proc.returncode}: {detail[:400]}"
            )
        return proc.stdout or ""


def _workspace(parent: dict[str, Any]) -> str:
    kind = parent.get("workspace_kind") or "scratch"
    path = parent.get("workspace_path")
    if kind == "scratch":
        return "scratch"
    if not path:
        # Falling back to scratch would put the follow-up in a throwaway
        # directory instead of the repo the card works in, with no sign.
        raise KanbanError(
            f"card {parent.get('id')}: workspace kind {kind!r} has no path"
        )
    return f"{kind}:{path}"


def _json_object(out: str) -> dict[str, Any]:
    start = out.find("{")
    if start < 0:
        raise KanbanError(f"no JSON in output: {out.strip()[:200]}")
    try:
        payload = json.loads(out[start:])
    except json.JSONDecodeError as exc:
        raise KanbanError(f"bad JSON in output: {exc}") from exc
    if not isinstance(payload, dict):
        raise KanbanError("JSON output was not an object")
    return payload
