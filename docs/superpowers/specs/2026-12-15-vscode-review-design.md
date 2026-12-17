# Hermes ⇄ VS Code diff review — design

Status: draft for approval · 2026-12-15

## 1. Intent

Review Hermes's work in VS Code the way a pull request is reviewed, and have the review become
Hermes's next instructions, with no copy and paste into chat.

- Hermes snapshots its work and, when it judges the work ready (or is asked), opens the diff in
  VS Code.
- the user comments on diff lines whenever they like. Review is asynchronous, so Hermes may have moved
  on by the time a comment lands.
- Comments go back to the Hermes session that did the work: a live desktop app, TUI or CLI session,
  or a kanban card.
- Hermes replies on each thread and resolves the threads it fixed, so the next review starts from
  what is still open.

## 2. Goals, non-goals, anti-goals

**Goals**
- G1. Every Hermes surface the user uses: desktop app sessions, CLI and TUI sessions, kanban workers.
- G2. The diff shows every change in the working tree, including shell edits (`sed`, formatters,
  codegen, `git mv`), not just Hermes's edit-tool calls.
- G3. Comments are drafts by default and go out together on **Submit review** (with a verdict and an
  overall note). Each comment also has **Send now**, which delivers it immediately as a steer.
- G4. Two-way threads: Hermes replies on each thread and resolves the ones it fixed, and the reply
  shows in VS Code.
- G5. A review left on a kanban card whose worker has exited still reaches Hermes.

**Non-goals**
- Replacing GitHub PR review or posting to GitHub.
- Multi-user review. There is one reviewer: The user.
- Repos that aren't git repos.
- Editing code from the review UI and syncing it back. The user may edit files normally, and the next
  snapshot simply includes those edits.
- ACP integration.

**Anti-goals** (failure even if it technically works)
- A1. Losing a comment silently. Every comment ends up either *delivered* or visibly *undelivered*,
  with a reason, in VS Code.
- A2. Stealing focus. Nothing opens in VS Code unless Hermes calls `review_request` or the user clicks.
- A3. Comments Hermes can't act on. Each comment must arrive with enough anchoring (file, lines,
  the exact code commented on, the snapshot) to be located after the code has moved.
- A4. A localhost endpoint any Windows process can use to inject prompts into an agent with shell
  access.

## 3. Environment constraints (verified 2026-12-15)

- **VS Code runs on Windows** (`/mnt/c/Users/user/AppData/Local/Programs/Microsoft VS Code/bin/code`)
  **without the Remote-WSL extension.** `code <wsl path>` opens Windows VS Code on a
  `\\wsl.localhost\<distro>\...` path. The extension therefore runs in the **Windows** extension host
  and sees UNC paths.
- **Windows → WSL `127.0.0.1` works**: `.wslconfig` has `networkingMode=Consomme` and
  `localhostForwarding=true`, and a WSL server on 127.0.0.1 answered a PowerShell request with 200.
  Known quirk: a port just freed can report `EADDRINUSE` on 127.0.0.1 for about a minute.
- **Hermes runs as many processes**: the desktop/dashboard gateway (`hermes-dashboard.service`), each
  CLI or TUI REPL, and each kanban worker. Each one loads plugins on its own. Profiles are isolated:
  `default` and `assistant` both run kanban work today, so the plugin must be enabled in every
  profile whose work gets reviewed.
- **Hermes plugin APIs this relies on** (`~/.hermes/hermes-agent`):
  - `ctx.inject_message(content, session_key=...)` (`hermes_cli/plugins_injection.py`): delivers to a
    CLI REPL (queued as a mid-turn interrupt when the agent is running, as pending input when idle),
    to the TUI and desktop (by session key), or to the gateway. Gateway injection needs
    `plugins.entries.<id>.allow_gateway_injection: true`.
  - `ctx.register_hook` with `post_llm_call` (turn end), `on_session_open`, `on_session_start`,
    `on_session_end` and `kanban_task_*` (from `VALID_HOOKS` in `hermes_cli/plugins.py`).
  - `ctx.register_tool`, `ctx.session_cwd()`, `ctx.session_surface()`.
  - Kanban CLI: `hermes kanban request-changes | comment | create | complete | show`.

## 4. Approaches considered

| | Approach | Verdict |
|---|---|---|
| **A** | **A review broker daemon** in WSL owns the state and serves the extension; plugins in every Hermes process connect to it. | **Chosen.** A single source of truth that doesn't depend on which Hermes process is up. Async review of an exited kanban card works. Survives gateway restarts. Cost: one more service. |
| B | A server inside the Hermes gateway (plugin web routes). | Rejected. Reviews stop when the gateway is down, and a gateway restart drops an open review. |
| C | Shared files under `~/.hermes/plugin-data`, read and written by the extension over `\\wsl.localhost`. | Rejected. Windows file-watching over the WSL share is slow and misses events, and SQLite over it risks corruption. |

Other decisions the user made during the design conversation:
- Review timing: **async**. Comments can land at any time.
- What counts as the diff: **git working-tree snapshots**, which include the user's own edits in that tree.
- Delivery: **batch on Submit review**, plus **Send now** on each comment.
- Opening: **Hermes requests review** (a tool); the **sidebar lists every snapshot**.
- Threads: **two-way**. Hermes replies and resolves.
- Concurrent sessions in one checkout: **accept the overlap and flag it in the sidebar** (§6), rather
  than splitting hunks by session through edit-tool tracking.

## 5. Architecture

```
 Windows                                   WSL
┌───────────────────────┐   HTTP+WS    ┌──────────────────────────┐   WS    ┌──────────────────────────┐
│ VS Code extension (TS)│◄────────────►│ hermes-review-broker      │◄──────►│ Hermes plugin (each      │
│ sidebar, diff, comments│ 127.0.0.1    │ systemd --user, SQLite    │        │ process: desktop gateway,│
└───────────────────────┘  +token      │ git snapshots, kanban CLI │        │ CLI/TUI, kanban worker)  │
                                       └──────────────────────────┘        └──────────────────────────┘
```

### 5.1 Broker (`hermes-review-broker`)
- A Python service, run as a systemd user unit, binding `127.0.0.1:<port>` (default 47913,
  configurable), with `Restart=on-failure` and a restart delay longer than the Consomme port-reuse
  window.
- Owns SQLite at `~/.hermes/plugin-data/vscode-review/broker.db` (not under a profile; one broker per
  machine). It records the profile on every session.
- **Auth (A4):** on first start it creates a random token at
  `~/.hermes/plugin-data/vscode-review/token` (mode 0600). Every extension and plugin request carries
  it. The extension gets it once with the command *Hermes Review: Connect*, which reads it through
  `\\wsl.localhost\...` or takes a paste, and keeps it in VS Code SecretStorage.
- Serves the extension (sessions, snapshots, file contents, threads, comments, submit, send-now, an
  event stream) and the plugins (register session, post snapshot, receive deliveries, ack, reply,
  resolve).
- Translates paths: the extension sends its workspace folder URIs, and the broker maps
  `\\wsl.localhost\<distro>\…` and `\\wsl$\<distro>\…` to `/…`.
- Delivers to kanban directly (§7.3), so it works with no Hermes process alive.

### 5.2 Hermes plugin (`vscode-review`)
- **Session registration** (`on_session_open` / `on_session_start`): reports session id and key,
  surface (`ctx.session_surface()`), profile, cwd, repo root (`git rev-parse --show-toplevel`; skip
  silently if not a repo) and, for kanban workers, the task id and board (from `HERMES_KANBAN_TASK`
  and board env). Records the **base**, which is `HEAD` at session start, or the card's start commit
  for kanban.
- **Snapshot** at turn end (`post_llm_call`), and on `review_request`: only when the tree differs from
  the previous snapshot (§6).
- **Delivery listener:** one WebSocket per process to the broker. On a delivery for a session this
  process hosts, it calls `ctx.inject_message(...)` and acks with the result. On reconnect (or
  `hermes --resume`, which fires `on_session_open`), it drains queued deliveries for that session.
- **Tools** given to the model:
  - `review_request(note?: str, paths?: list[str])`: take a snapshot, mark it review-requested, run
    `code <repo root>`, and ask the extension to open the changed files' diffs.
  - `review_reply(thread_id: str, body: str, resolve: bool = false)`: post a Hermes reply on a
    thread, optionally resolving it.
  - `review_threads(status?: "open"|"all")`: list threads for the current session, so Hermes can
    check what is still open.
- Must not break a session when the broker is down. Tools return a clear error and snapshots are
  skipped with a log line, never an exception in the turn.

### 5.3 VS Code extension (Windows, TypeScript)
- **Sidebar, "Hermes Reviews":** Repo → Session (title, surface badge desktop/cli/tui/kanban,
  live/detached/done) → Snapshot (`#seq`, time, file count, ★ if review was
  requested, Hermes's note) → changed files (A/M/D/R). An unread-replies indicator is deferred
  to a later release; Hermes's replies show in the open diff's threads.
- **Diff:** `vscode.diff` between `hermes-snap:` URIs, base → snapshot by default. The URIs are
  served by a `TextDocumentContentProvider` backed by the broker, and are read-only. There is also an
  "Open live file" action.
- **Comments:** `CommentController` with a commenting-range provider on `hermes-snap:` documents.
  - New comments are **drafts** (marked "Pending") until Submit review.
  - Each comment has two actions: **Send now** and **Delete**.
  - **Submit review** (sidebar title and editor title) asks for a verdict, *Changes requested* or
    *Looks good*, and an optional summary. It sends all drafts for that session as one review.
  - Hermes's replies show as comments by "Hermes". Resolved threads collapse. Threads on code
    changed by a later snapshot are labelled **Outdated**, as on GitHub, and stay open.
  - Every sent comment shows its delivery state: *queued → delivered* (with how), or *undelivered*
    with the reason.
- **Opening on request:** when the broker announces a review request, the extension window whose
  workspace contains that repo opens the diffs. If no window has it open, the plugin's `code <repo>`
  starts one, and the new window opens the pending request when it activates. Plain toast otherwise.
- Installed as a `.vsix` via `code --install-extension`. No Marketplace.

## 6. Snapshots

- Mechanism: use a temporary index (`GIT_INDEX_FILE=<tmp>`), run `git read-tree HEAD` then
  `git add -A`, then `git write-tree`. This includes untracked files that aren't ignored and respects
  `.gitignore`. It never touches the real index, HEAD or branch.
- Keep each tree reachable with `git commit-tree` under `refs/hermes-review/<session>/<seq>`, so
  `git gc` won't prune it. Delete those refs when a session is purged (retention: builder's call,
  default 30 days after last activity).
- A snapshot records: session, `seq`, tree oid, the base commit, the previous snapshot, the time, the
  turn id if known, the changed-file list (`git diff --name-status <base> <tree>`), and the
  review-requested flag and note.
- Diff shown = base → snapshot. The extension can also show "since snapshot N", that is snapshot N →
  snapshot M, for re-review.
- Binary files appear in the file list but get no text diff. Files over a size cap (builder's call)
  get the same treatment.
- the user's own edits in the same tree are included, by choice. That is a known limit of the git
  approach.
- **Shared-tree overlap (the user's decision): accepted, flagged.** Two sessions working in the same
  checkout at once each see the other's edits in their snapshots. Comments still route to the
  session whose snapshot they were left on. When another session has a snapshot in the same repo root
  whose changed files intersect this snapshot's changed files, and the two sessions were active at
  overlapping times, the sidebar marks the snapshot "⚠ another session changed this tree" and names
  that session. Hunks are not split by session.

## 7. Comments, reviews and delivery

### 7.1 What a thread anchors to
A thread stores the snapshot id, path, side (base or snapshot), line range, the exact anchored text,
and 3 lines of context on each side. A thread is **outdated** when a newer snapshot of the session
changes the anchored lines.

### 7.2 Message Hermes receives
One injected user message per review, or per Send-now comment:

```
[VS Code review · session <id> · snapshot #7 · verdict: changes requested]
<summary, if any>

1. thread T12 — src/foo.py L40-44 (snapshot #7)
   > <anchored code, quoted>
   Reviewer: <comment>
2. ...

Reply on each thread with review_reply(thread_id, body, resolve). Resolve only what you changed.
The code may have moved since snapshot #7; locate it by the quoted code.
```

Send now uses the same format with one thread and the header `[VS Code comment · send now]`.

### 7.3 Routing (broker)

| Session state | Delivery |
|---|---|
| Live desktop / TUI / CLI session | Push to the plugin in the owning process (the shared `hermes gateway run`). When idle, `inject_message(session_key=…)` starts the next turn (needs `allow_gateway_injection: true`). Mid-turn, the plugin appends it to that session's next tool result through `transform_tool_result`, which is a genuine steer. Verified by probe; see `docs/superpowers/notes/surface-probe.md`. |
| Interactive session not live (process gone) | Queued, shown as *queued: session not running*. Delivered when the session is resumed. |
| Kanban card **running** | Live inject into the worker's session, as above. |
| Kanban card in **review** | *Changes requested*: `hermes kanban reopen-review <id> --reason <full review text>` sends the card back to its implementer. If a reviewer run is active on the card, `hermes kanban request-changes <id> <full review text>` is used instead. The delivery also stays queued and is claimed by the card's next worker session (same task id), which gets it on its first tool result. *Looks good* with no open threads runs `hermes kanban complete <id>`. |
| Kanban card **done** or archived | `hermes kanban create` a follow-up card: same assignee, same workspace, parent = the original card, body = the full review text. The new card id is shown on the session in VS Code. |
| Kanban card todo, ready or blocked | `hermes kanban comment` and the delivery stays queued for the card's next worker session, with a visible *queued for the card's next run* note. |

The review text always goes in the card body or reason, never only in a comment, because a retried
kanban worker may not read new comments.

### 7.4 Replies and resolution
`review_reply` posts a comment authored "Hermes" to the broker, which pushes it to the extension.
`resolve=true` resolves the thread. The user can reopen any thread. A kanban follow-up card's worker is
registered with the review session, so it can reply on the original threads.

## 8. Decided by the user vs. left to the builder

Decided by Reviewer: everything in §4's list, and the broker architecture (A).

My calls, which the user can override:
- Opening VS Code with the `code` CLI.
- Default port 47913 and the token scheme.
- The broker in Python, so it shares tooling with the plugin.
- The routing table in §7.3, including *Looks good* completing a card in review.
- The base is `HEAD` at session start.
- Snapshots are taken only at turn end and on `review_request`.
- The `code` path is a plugin setting, defaulting to
  `/mnt/c/Users/user/AppData/Local/Programs/Microsoft VS Code/bin/code`. The desktop gateway runs
  under systemd with a minimal PATH, so it won't find `code` on its own.
- A session appears in the sidebar only once one of its snapshots differs from its base. A chat that
  happens to start in a repo but changes nothing stays hidden.
- If the base commit stops being an ancestor of the current `HEAD` (the user switches branches or
  rebases under the session), the base moves to the merge-base and the session shows a "base moved"
  note.
- Kanban cards in scratch workspaces usually aren't git repos, so they have no snapshots. That is
  expected.

Left to the builder: the web framework, the SQLite schema details, the WebSocket message schema,
snapshot retention, the size cap for binaries, the repo layout (suggested: `broker/`, `plugin/`,
`extension/` in this repo), and the test strategy.
