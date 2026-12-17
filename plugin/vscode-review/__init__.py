"""The review plugin's entry point.

Hermes imports a plugin by path and calls ``register(ctx)`` once. The modules
in here reach each other relatively rather than through ``sys.path``, so
another plugin shipping its own ``client.py`` or ``session.py`` cannot be
picked up instead of ours.

Everything this wires lives in ``tools``: the hooks, the two middleware that
carry a review into a running turn, and the three tools the model calls.
Registration itself is deliberately dull, so that a change to the plugin's
behaviour is a change to one module and not to two.
"""

from __future__ import annotations

import logging
from typing import Any

from . import tools

log = logging.getLogger("vscode_review")


def register(ctx: Any) -> None:
    """Wire the hooks and the tools. Called once per Hermes process."""
    tools.setup(ctx)

    for name, callback in tools.HOOKS:
        ctx.register_hook(name, callback)

    for kind, callback in tools.MIDDLEWARE:
        ctx.register_middleware(kind, callback)

    for spec in tools.TOOLS:
        ctx.register_tool(
            name=spec["name"],
            toolset=tools.TOOLSET,
            schema={
                "name": spec["name"],
                "description": spec["description"],
                "parameters": spec["parameters"],
            },
            handler=spec["handler"],
            description=spec["description"],
        )

    log.debug("vscode-review registered %d tools", len(tools.TOOLS))

    # Started, not awaited: a broker that is slow to come up (or cannot) must
    # never hold up Hermes's own start.
    tools.start_broker_in_background()
