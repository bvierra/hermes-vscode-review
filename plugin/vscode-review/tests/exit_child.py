"""A process that ends its last turn and exits, as a kanban worker does.

Run as a subprocess by ``test_tools.py``: a card's worker leaves right after
its final turn, and the question is whether the snapshot that turn asked for
ever reaches the broker. Nothing here is faked but the Hermes context - the
plugin's own hooks, worker and client do the work.

Usage: ``python exit_child.py <plugin-dir> <broker-url> <repo> <session-id>
[seconds-the-snapshot-takes]``.
"""

from __future__ import annotations

import importlib.util
import sys
import time
from pathlib import Path

#: Long enough that the job is still running when the interpreter starts to
#: shut down, short enough to stay well inside the drain budget.
SLOW = 0.6


def load_plugin(plugin_dir: str):
    spec = importlib.util.spec_from_file_location(
        "vscode_review",
        Path(plugin_dir) / "__init__.py",
        submodule_search_locations=[plugin_dir],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["vscode_review"] = module
    spec.loader.exec_module(module)
    return module


class Ctx:
    """The little of Hermes's plugin context the hooks actually use."""

    def __init__(self, cwd: str, broker_url: str) -> None:
        self.cwd = cwd
        self.broker_url = broker_url
        self.hooks: dict = {}

    def register_hook(self, name, callback):
        self.hooks[name] = callback

    def register_middleware(self, kind, callback):
        return None

    def register_tool(self, name, toolset, schema, handler, description=""):
        return None

    def get_config(self, key, default=None):
        return self.broker_url if key == "broker_url" else default

    def session_cwd(self):
        return self.cwd

    def session_surface(self):
        return "cli"

    def inject_message(self, text, session_key=""):
        return False


def main() -> int:
    plugin_dir, broker_url, repo, session_id = sys.argv[1:5]
    takes = float(sys.argv[5]) if len(sys.argv) > 5 else SLOW
    plugin = load_plugin(plugin_dir)
    tools = plugin.tools

    real = tools.end_of_turn_snapshot

    def slow(*args, **kwargs):
        time.sleep(takes)
        return real(*args, **kwargs)

    tools.end_of_turn_snapshot = slow

    ctx = Ctx(repo, broker_url)
    plugin.register(ctx)
    ctx.hooks["on_session_start"](
        session_id=session_id, platform="kanban", model="a-model"
    )
    ctx.hooks["post_llm_call"](
        session_id=session_id,
        task_id=session_id,
        turn_id="turn-1",
        user_message="do the thing",
        assistant_response="done",
        platform="kanban",
        model="a-model",
    )
    # And now the worker's work is over, exactly as a card's last turn ends.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
