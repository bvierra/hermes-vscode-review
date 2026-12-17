"""The carrier against the real Hermes, not a hand-made stand-in.

The plugin's whole mid-turn route rests on what Hermes does with a tool
result. Hermes hands every ``transform_tool_result`` hook the same original
string and keeps the first one that answers, so a carrier living there loses
to any other plugin that transforms the same result — and the review would be
marked delivered having never reached the model. These tests drive the
plugin's middleware through Hermes's own ``run_tool_execution_middleware``,
``apply_llm_request_middleware`` and ``_apply_transform_tool_result_hook``,
with another plugin's transform registered first.

It runs in a subprocess: Hermes has a top-level ``tools`` package of its own
and this suite has already bound that name to the plugin's module, so the two
cannot share an interpreter. The whole module is skipped, saying so, when
Hermes's source is not on this machine.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERMES_SRC = Path(
    os.environ.get("HERMES_AGENT_SRC") or Path.home() / ".hermes" / "hermes-agent"
)
PROBE = Path(__file__).resolve().parent / "hermes_probe.py"
PLUGIN_DIR = PROBE.parent.parent

pytestmark = pytest.mark.skipif(
    not (HERMES_SRC / "hermes_cli" / "middleware.py").exists(),
    reason=(
        f"Hermes's own source is not at {HERMES_SRC}, so the real middleware"
        " and transform-hook code cannot be imported; set HERMES_AGENT_SRC to"
        " a checkout to run this"
    ),
)


def _hermes_runtime() -> tuple[str, dict[str, str]]:
    """The interpreter and environment Hermes's own modules import under.

    Hermes runs on a managed Python with its dependencies in an install
    environment rather than on whatever is running the tests.
    """
    home = Path.home() / ".hermes"
    pythons = sorted((home / "tools").glob("python-*/bin/python3"))
    interpreter = str(pythons[-1]) if pythons else sys.executable
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    packages = sorted(
        (home / "installs").glob("*/environments/*/venv/lib/python*/site-packages"),
        key=lambda path: path.stat().st_mtime,
    )
    if packages:
        env["PYTHONPATH"] = str(packages[-1])
    return interpreter, env


@pytest.fixture(scope="module")
def probed(tmp_path_factory) -> dict:
    """Run the probe once; every test here reads one run of real Hermes."""
    interpreter, env = _hermes_runtime()
    # Hermes reads and writes its home; point it at an empty one so the probe
    # can touch nothing of the real installation.
    env["HERMES_HOME"] = str(tmp_path_factory.mktemp("hermes-home"))
    done = subprocess.run(
        [interpreter, str(PROBE), str(HERMES_SRC), str(PLUGIN_DIR)],
        capture_output=True,
        text=True,
        timeout=300,
        env=env,
        cwd=str(PLUGIN_DIR),
    )
    assert done.returncode == 0, f"the probe failed:\n{done.stdout}\n{done.stderr}"
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_another_plugins_transform_no_longer_loses_the_review(probed):
    """The branch's anti-goal: a comment that silently never arrives."""
    assert probed["other_plugin_ran"], "the competing transform did not run"
    assert probed["other_plugin_kept"], "the other plugin's own change was lost"
    assert probed["review_reached_model"], (
        "the review is missing from what Hermes would send the model"
    )


def test_hermes_sends_the_request_the_plugin_was_given(probed):
    """The request middleware watches; it must not rewrite the payload."""
    assert probed["request_unchanged"]


def test_nothing_is_acked_until_hermes_builds_the_request(probed):
    assert probed["acked_before_the_request"] == []
    assert probed["acked"] == [{"delivery_id": "d1", "ok": True, "how": "steer"}]
