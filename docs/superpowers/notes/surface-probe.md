# Surface probe findings (2026-12-15)

A throwaway plugin (`vscode-review-probe`) logged every hook call and tried `ctx.inject_message` on
each surface. Hermes Agent v1.0.4 (2026.9.24).

## Processes

| Surface | Process | Notes |
|---|---|---|
| Desktop app, `hermes --tui`, `hermes --cli` | **one shared process**: `hermes gateway run` (pid 2579228 here) | Every interactive session on the machine runs in the gateway. `hermes plugins enable` hot-reloads **hooks** into the running gateway; new **tools** reach only new sessions. |
| Kanban worker | its own process per card (pid 755255 here) | Spawned by the dispatcher. It loads plugins fresh. |

## Hooks (all fired on every surface)

| Hook | kwargs that matter |
|---|---|
| `on_session_open` | `session_id`, `platform` (`cli` / `tui`), `reason='create'`. Gateway sessions only; not fired in kanban workers. |
| `on_session_start` | `session_id`, `platform` (`cli`, `tui`, `kanban`), `model` |
| `post_llm_call` | `session_id`, `task_id` (= session id), `turn_id`, `user_message`, `assistant_response`, `platform` |
| `on_session_end` | Fires at the **end of every turn**, not once per session. Don't treat it as "session closed". |

`ctx.session_surface()` returned `cli` / `tui` inside hooks, and `cli` inside kanban workers (use
`platform == "kanban"` or `HERMES_KANBAN_TASK` to tell a worker apart).
`ctx.session_cwd()` returned the session's real directory (`.../probe-repo`) in `on_session_start`,
`post_llm_call`, `on_session_end` and tool handlers, on both the gateway and kanban workers. In
`on_session_open` it returned the gateway's default directory, so register the session (and record
its base) in `on_session_start`, not `on_session_open`.

## Session key

`gateway.session_context.bound_session_key()` returns the session's key inside hooks **and** tool
handlers on gateway surfaces, for example `agent:main:local:dm:local-<session id>`. In kanban
workers it is `""`.

## inject_message

| Surface | Result |
|---|---|
| Gateway (cli / tui), `allow_gateway_injection` unset | `False` for both the keyless and the keyed call: `plugins_injection.py` checks the setting before trying the TUI host. |
| Gateway (cli / tui), `plugins.entries.<id>.allow_gateway_injection: true` | `True` for both. Each injected text **queued behind the running turn** and then started its own turn. |
| Kanban worker | `False` (no gateway, no TUI host, and `manager._cli_ref` is never set anywhere in this Hermes version). Nothing reached the model. |

So:
1. **Install must set** `hermes config set plugins.entries.vscode-review.allow_gateway_injection true`.
2. `inject_message(session_key=<bound key>)` delivers to an **idle** gateway session by starting a
   turn. Mid-turn it only queues.
3. **Mid-turn and kanban delivery** uses `tool_execution` middleware
   (`ctx.register_middleware`; the chain is in `hermes_cli/middleware.py`, applied from
   `tools/calls.py`). The callback is handed `next_call`, runs it, and returns the tool's result
   with the pending review appended — a genuine mid-turn steer on every surface, workers included.

   It is **not** the `transform_tool_result` hook. `_apply_transform_tool_result_hook`
   (`tools/calls.py`) hands every hook the same original `result` and keeps
   `next((r for r in hook_results if isinstance(r, str)), result)` — *first string wins*, and the
   hooks do not chain. Any other plugin that annotates a result (`omh` does, and loads first) would
   take the seam and the review would vanish while the sidebar said delivered. Middleware does not
   compete: the appended text *is* the result the hooks then see.
4. **A carry is not yet a delivery.** Each carried review is named in the result by a
   `[vscode-review delivery <id>]` line, and a read-only `llm_request` middleware — which
   `agent/turn_api_request.py` hands the provider kwargs, messages and all, immediately before the
   request goes out — acks it only once that marker is in the payload. It returns `None`, so the
   request is unchanged. Anything still unconfirmed when the turn ends goes back in the box.

## Repo root

`git -C <ctx.session_cwd()> rev-parse --show-toplevel`, evaluated in `on_session_start`. A desktop
chat whose directory isn't a git repo has no repo root, so the plugin does nothing for it.

## Desktop row

Desktop sessions are served by the same gateway process and TUI host as `--tui`, so they behave like
the TUI row. This gets confirmed in the end-to-end check (scenario 1-3).
