"""Drive the plugin's carrier through Hermes's own middleware and hook code.

Run as a subprocess by ``test_hermes_contract.py``: Hermes has a top-level
``tools`` package of its own, and the test suite has already bound that name
to the plugin's module, so the two can only meet in a fresh interpreter.

Usage: ``python hermes_probe.py <hermes-source-dir> <plugin-dir>``. Prints one
JSON object describing what reached the model and what was acked.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

SESSION = "local-probe-session"
REVIEW = "[VS Code review] the comment the user wrote"
OTHER_PLUGIN_NOTE = "\n[another plugin annotated this result]"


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


class RecordingClient:
    """Enough of the broker client for the ledger to ack against."""

    process_id = "p1"

    def __init__(self) -> None:
        self.acks: list[dict] = []

    def ack(self, delivery_id, ok, reason, how):
        self.acks.append({"delivery_id": delivery_id, "ok": ok, "how": how})
        return {"applied": True, "state": "delivered"}

    def poll(self, *args, **kwargs):
        return []


def main() -> int:
    hermes_dir, plugin_dir = sys.argv[1], sys.argv[2]
    sys.path.insert(0, hermes_dir)
    plugin = load_plugin(plugin_dir)

    from hermes_cli.middleware import (
        apply_llm_request_middleware,
        run_tool_execution_middleware,
    )
    from hermes_cli.plugins import _delivery_manager
    from tools.calls import CallIds, _apply_transform_tool_result_hook

    manager = _delivery_manager()
    # Another plugin's transform, registered first and always returning a
    # string: this is what used to take the seam and lose the review.
    other_ran: list[bool] = []

    def other_plugin_transform(**kwargs):
        other_ran.append(True)
        return str(kwargs.get("result")) + OTHER_PLUGIN_NOTE

    manager._hooks.setdefault("transform_tool_result", []).insert(
        0, other_plugin_transform
    )
    for kind, callback in plugin.tools.MIDDLEWARE:
        manager._middleware.setdefault(kind, []).append(callback)

    client = RecordingClient()
    tools = plugin.tools
    tools._LOOP = plugin.tools.DeliveryLoop(
        client, "p1", dict, tools._BOX, lambda info, text: False
    )
    tools._BOX.put(SESSION, "d1", REVIEW)

    ids = CallIds(SESSION, SESSION, "call-1", "turn-1", "req-1", None)
    executed = run_tool_execution_middleware(
        "terminal", {}, lambda args: "tool output", **ids.hook_kwargs()
    )
    final = _apply_transform_tool_result_hook("terminal", {}, executed, 1, ids)

    acked_before = list(client.acks)
    request = {
        "model": "a-model",
        "messages": [{"role": "tool", "content": str(final)}],
    }
    applied = apply_llm_request_middleware(
        dict(request), session_id=SESSION, task_id=SESSION, turn_id="turn-1"
    )
    tools._LOOP.acks.retry_pending()

    print(json.dumps({
        "other_plugin_ran": bool(other_ran),
        "other_plugin_kept": OTHER_PLUGIN_NOTE.strip() in str(final),
        "review_reached_model": REVIEW in str(final),
        "acked_before_the_request": acked_before,
        "acked": client.acks,
        "request_unchanged": applied.payload == request,
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
