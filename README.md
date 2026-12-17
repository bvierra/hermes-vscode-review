# Hermes ⇄ VS Code Review

**Review what Hermes wrote as a diff in VS Code, comment on the lines, and the comments go back to
the session that wrote the code.** Hermes replies on each thread and resolves the threads it acted on.

<a href="https://raw.githubusercontent.com/bvierra/hermes-vscode-review/main/docs/demo.gif"><img src="docs/demo.gif" width="900" alt="Hermes edits a file and asks for review; a line comment with &quot;Changes requested&quot; goes back to Hermes, which fixes the code and replies on the thread"></a>

<sub>Click the animation to open it full size.</sub>

- **Diffs of real work.** At the end of every turn Hermes snapshots the git working tree, uncommitted
  changes included. It never touches your index, `HEAD` or branch.
- **Review the way you review a PR.** Draft comments on any line, then submit them all with a verdict,
  or send one comment straight away.
- **Comments reach the right session.** That works whether the session is mid-turn, idle, or a kanban
  card, and every comment shows how it was delivered.
- **Two-way.** Hermes answers in the thread; resolved threads close and outdated ones are marked.

---

## Contents

- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Reviewing](#reviewing)
- [What Hermes sees](#what-hermes-sees)
- [Development](#development)
- [Configuration](#configuration)
- [Troubleshooting](#troubleshooting)
- [Uninstall](#uninstall)

## How it works

```mermaid
flowchart LR
    subgraph WSL
        H["Hermes session<br/>+ vscode-review plugin"]
        B[("Broker<br/>127.0.0.1:47913<br/>SQLite")]
        G[("git repo<br/>refs/hermes-review/*")]
    end
    subgraph Windows
        V["VS Code<br/>Hermes Reviews extension"]
    end
    H -- "turn end: snapshot" --> G
    H -- "POST snapshot · review_request" --> B
    B -- "deliveries (long-poll)" --> H
    V <-- "HTTP + WebSocket" --> B
    B -. "kanban CLI" .-> K["kanban cards"]
```

| Part | Where | What it does |
|---|---|---|
| **Broker** | `broker/` · Python, aiohttp, SQLite · systemd user service | Owns sessions, snapshots, threads, reviews and deliveries. Routes each review to the right place, and drives the kanban CLI for cards. |
| **Hermes plugin** | `plugin/vscode-review/` · Python stdlib only | Snapshots the tree at turn end, registers the session, and long-polls for deliveries. Adds the tools `review_request`, `review_reply` and `review_threads`. |
| **VS Code extension** | `extension/` · TypeScript, Windows side | The **Hermes Reviews** sidebar, read-only `hermes-snap:` diffs, and comment threads. |

**The loop:**
1. Hermes finishes a turn, and the plugin snapshots the working tree.
2. Hermes calls `review_request`, or you open the snapshot from the sidebar.
3. You comment and submit.
4. The broker delivers the review into the session:
   - a running turn gets it appended to its next tool result;
   - an idle session gets it as a new turn;
   - a kanban card is driven through the kanban CLI.
5. Hermes edits the code, replies, and resolves the threads it fixed.

## Requirements

- **WSL** (developed on Arch under WSL2), with **Hermes** installed.
- **VS Code on Windows.** Repos open over `\\wsl.localhost\...`, and Remote-WSL is not needed.
- **[mise](https://mise.jdx.dev).** It provides every other tool at the versions pinned in
  `mise.toml`: Python 3.12, Node 24, uv and shellcheck.

## Quick start

```sh
mise install                  # toolchain from mise.toml
mise run setup                # broker venv + extension node_modules
mise run install:dry-run      # see exactly what the install will change
mise run install              # broker service + Hermes plugin + VS Code extension
```

Then:

1. Restart Hermes so the plugin loads: `hermes gateway restart`, and restart the desktop app.
2. In VS Code, run **Developer: Reload Window**, then **Hermes Review: Connect**. Connect reads the
   broker's token and keeps it in VS Code's secret storage.
3. In a Hermes session inside a git repo, ask for a change, then say *"request a review"*. VS Code
   opens the repo and the snapshot appears under **Hermes Reviews**.

> [!IMPORTANT]
> Run the install from the main checkout, not a linked git worktree. The broker service and the
> plugin symlinks point at the directory you install from, so the installer refuses a worktree unless
> you pass `--allow-worktree`. See [Installer details](#installer-details).

## Reviewing

### The sidebar

**Hermes Reviews** lists **repo → session → snapshot → changed file**:
- a session shows its kind (desktop, cli, tui or kanban) and whether it is live, detached or done;
- a ★ marks a snapshot Hermes asked you to review, with its note.

Click a file to open its diff. Right-click a repo or session row for:
- **Close**: hides it and closes its diff tabs. Closing a repo closes every session in it. It comes
  back when Hermes takes a newer snapshot.
- **Rename…**: shows it under a name of your choice. Leave the name empty to go back to the
  original. Names are kept in VS Code only.

### Commenting

In a diff, hover the gutter of the **right-hand** pane and click **`+`**. Drag down the gutter first to
comment on a range of lines. Type the comment, then click **Comment**. It is saved as a **draft**.

| Action | Where | Effect |
|---|---|---|
| **Submit Review** | the thread toolbar, the diff's title bar, or the session row in the sidebar | Sends every draft in the session, with a verdict (*Changes requested* or *Looks good*) and an optional summary. |
| **Send Comment Now** | on a draft | Sends that one comment immediately. |
| **Delete Comment** | on a draft | Removes it. |
| **Retry Delivery** / **Discard** | on a comment that failed to send | Tries again, or drops the text. |
| **Resolve / Reopen Thread** | the thread toolbar | Closes or reopens the thread yourself. |
| **Open Live File** | the diff's title bar, or a file row in the sidebar | Opens the file as it is on disk now. The diff is a frozen snapshot. |

**Looks good** signs the session off: its diff tabs close and the sidebar hides it. If Hermes later
takes a newer snapshot for that session, the session comes back.

### Delivery states

Every comment shows where it is:

| Label | Meaning |
|---|---|
| `Pending` | Draft, not sent yet. |
| `Routing…` / `Queued (…)` | On its way. Kanban cards show what was done to the card. |
| `Delivered (mid-turn)` | Appended to a running turn's next tool result. |
| `Delivered (new turn)` | Started a new turn in an idle session. |
| `Delivered (follow-up card <id>)` | A finished kanban card got a follow-up card that carries the review. |
| `Undelivered: <reason>` | Failed to send. Retry it, or discard it. |

Threads are `open`, `resolved` or `outdated`. A thread is outdated when a newer snapshot changed the
lines it was anchored to.

**Kanban cards** can't take a message mid-run, so the broker drives the card itself:
- a `running` card's worker reads the review on its next tool result;
- a card in `review` is sent back with the review as its reason, or completed on a clean *Looks good*;
- a finished card gets a follow-up card that carries the review;
- any other card gets the review as a comment, for its next run.

## What Hermes sees

One message per review:

```text
[VS Code review · session <id> · snapshot #<seq> · verdict: changes requested]
```

Each thread is listed with its code quoted. A single comment sent with **Send now** arrives as
`[VS Code comment · send now]`. Hermes answers with its tools:

| Tool | Purpose |
|---|---|
| `review_request(note, paths, repo, base)` | Snapshot now, flag it for review (★), and open VS Code on the repo. `repo` points the session at a repository or worktree other than its working directory, and later turns keep snapshotting it. `base` (e.g. `origin/main`) diffs from where the branch forked, so committed work shows too. |
| `review_reply(thread_id, body, resolve)` | Reply on a thread, and resolve it if the code was changed. |
| `review_threads()` | List the threads still open for this session. |

## Development

Every common job is a mise task. Run `mise tasks` for the full list.

| Task | What it does |
|---|---|
| `mise run setup` | Creates `broker/.venv` (`uv sync`) and the extension's `node_modules` (`npm ci`). |
| `mise run check` | shellcheck, typecheck, and **every** test suite, in parallel. |
| `mise run test` | All four test suites: broker, plugin, extension and installer. |
| `mise run test:broker` · `test:plugin` · `test:extension` · `test:install` | One suite. |
| `mise run test:watch` | The extension's vitest in watch mode. |
| `mise run typecheck` · `lint` | `tsc --noEmit` · shellcheck plus typecheck. |
| `mise run ext:build` · `ext:package` | Bundle into `extension/dist` · build `.vsix/hermes-review.vsix`. |
| `mise run ext:install` | Rebuild the extension and install it into VS Code, Windows VS Code from WSL included. Then reload the window. |
| `mise run broker:dev` | A throwaway broker in the foreground on `:47914`, with its data in `.dev/`. The installed one is untouched. |
| `mise run broker:restart` · `broker:status` · `broker:logs` · `broker:token` | Manage the installed broker service. |
| `mise run install` · `install:dry-run` · `uninstall` | The installer. |
| `mise run clean` | Remove `extension/dist`, `.vsix` and `.dev`. Venvs and `node_modules` are kept. |

### The edit loop

| You changed | To see it |
|---|---|
| `extension/` | `mise run ext:install`, then **Developer: Reload Window** in VS Code. |
| `broker/` | `mise run broker:restart`. The service runs from `broker/.venv`, which installs the broker editable. |
| `plugin/vscode-review/` | `hermes gateway restart`, and restart the desktop app. Each profile's plugin is a symlink into this checkout. |

When you change the extension, bump `"version"` in `extension/package.json` too. VS Code reliably
loads a new build only when the version changes. Bumping it also needs
`npm install --package-lock-only` so the lockfile matches.

### Layout

```text
broker/                 the broker: src/hermes_review_broker/, tests/, systemd unit
plugin/vscode-review/   the Hermes plugin (stdlib only) and its tests
extension/              the VS Code extension: src/, test/, esbuild bundle
scripts/                install.sh and its dry-run test suite
docs/superpowers/       design spec, implementation plan, Hermes surface notes
mise.toml               toolchain and tasks
```

The plugin runs inside Hermes's own Python, so it uses the **standard library only**. Its tests run in a
throwaway uv environment that adds pytest alone.

## Configuration

**Plugin** (`plugins.entries.vscode-review.settings.*`, per Hermes profile; defaults in
`plugin/vscode-review/plugin.yaml`):

| Setting | Default | |
|---|---|---|
| `code_path` | *(found)* | The `code` launcher `review_request` opens the repo with. Empty looks for the Windows VS Code under `/mnt/c` (per-user install, then machine-wide), then `code` on PATH. |
| `broker_url` | `http://127.0.0.1:47913` | |
| `ref_retention_days` | `30` | How long the hidden snapshot refs are kept after a session's last snapshot. `0` keeps them for ever. |

`plugins.entries.vscode-review.allow_gateway_injection` must be `true`; the installer sets it. Without
it, a review sent to an idle session can't start a turn.

**Broker** (environment; for the installed service, set these in the unit, see below):

| Variable | Default | |
|---|---|---|
| `HERMES_REVIEW_HOME` | `~/.hermes/plugin-data/vscode-review` | Holds `broker.db` and `token`. |
| `HERMES_REVIEW_PORT` | `47913` | |
| `HERMES_REVIEW_RETENTION_DAYS` | `30` | Sessions idle this long are purged, except a session that still has an unsent draft. `0` turns purging off. |

**Extension** (VS Code settings): `hermesReview.brokerUrl`, default `http://127.0.0.1:47913`.

**Snapshots** live in `refs/hermes-review/<session>/<seq>` inside your repo, one per turn that changed
the tree. They're pruned after `ref_retention_days`. To clear them all by hand:

```sh
git for-each-ref --format='delete %(refname)' refs/hermes-review/ | git update-ref --stdin
```

<details>
<summary><b>Moving the port or the data directory</b></summary>

The installed unit doesn't inherit your shell. Moving either takes all four of these steps:

1. Add a drop-in for the unit: `systemctl --user edit hermes-review-broker.service`
   ```ini
   [Service]
   Environment=HERMES_REVIEW_PORT=49000
   Environment=HERMES_REVIEW_HOME=%h/somewhere/else
   ```
   then run `systemctl --user daemon-reload && systemctl --user restart hermes-review-broker.service`.
   Use a drop-in rather than editing the unit file, because `install-unit` rewrites that file.
2. Set the plugin's `broker_url` in each profile.
3. Set the extension's `hermesReview.brokerUrl`.
4. Export the same variables in any shell where you run the installer or `broker:token`.

A new data directory also means a new token, so run **Hermes Review: Connect** again.
</details>

<a id="installer-details"></a>
<details>
<summary><b>Installer details</b></summary>

`scripts/install.sh` (`--help` for every flag) does these steps:

1. `uv sync` in `broker/`.
2. `install-unit` writes `~/.config/systemd/user/hermes-review-broker.service`. The installer then
   enables and restarts it, and waits until the unit is active and its token exists.
3. For each profile in `--profiles` (default `default assistant`):
   - symlinks `plugin/vscode-review` into `$HERMES_HOME/plugins/`;
   - runs `hermes plugins enable vscode-review`;
   - sets `allow_gateway_injection`.

   If a profile's `plugins/vscode-review` is already a real directory, the install stops before
   changing anything.
4. Builds the extension and installs it. If the `code` CLI is the **Windows** one, the vsix is first
   copied to `%LOCALAPPDATA%\Temp\hermes-review` and installed through `code.cmd`, because VS Code
   can't extract a vsix from `\\wsl.localhost`. Afterwards it checks the extension is listed by
   `--list-extensions`, and fails loudly if it isn't.

| Flag | |
|---|---|
| `--dry-run` | Print every command and run none of them. |
| `--profiles "a b"` | Which Hermes profiles get the plugin. |
| `--skip-extension` · `--extension-only` | Leave VS Code alone · do *only* the extension (`mise run ext:install`). |
| `--allow-worktree` | Install from a linked git worktree anyway. |
| `--uninstall` | Reverse every step. |

The unit's `ExecStart` and the plugin symlinks are absolute paths into the checkout you installed
from. If you move or delete that checkout, run the install again from the new location.
</details>

## Troubleshooting

**The sidebar is empty.**
- Run **Hermes Review: Connect** if you haven't yet.
- A session only appears once it has a snapshot that differs from its base. Sessions outside a git
  repo, such as a chat in a scratch directory, are never listed.

**A diff says `content not available`.**
- Run **Developer: Reload Window**: the running extension is probably an older build.
- Close and reopen any diff tabs that were open before the reload.
- `snapshot content is no longer available — it was pruned` means retention has removed that tree,
  and it can't be brought back.

**No diff opens on `review_request`.** It opens the *repository* through `code_path`, and a snapshot's
files are only reachable while that repo is the folder open in VS Code. Open the repo folder, then
click the snapshot in the sidebar.

**`Undelivered` comments.** The reason is shown on the comment. Fix the cause, for example the broker
or Hermes being down, then use **Retry Delivery**.

**The extension isn't in VS Code after an install.** Check from the Windows side. From WSL, the bash
wrapper reports the WSL remote extension host, not the Windows one:

```sh
cmd.exe /c call 'C:\Users\<you>\AppData\Local\Programs\Microsoft VS Code\bin\code.cmd' --list-extensions
```

**The broker.** `mise run broker:status` should print `200`. Otherwise run `mise run broker:logs`.
The unit restarts 90 s after a failure; WSL won't let it re-bind the port any sooner.

**`401` from the broker.** The extension's token is from another data directory. Run
`mise run broker:token`, then **Hermes Review: Connect** again.

**Hermes keeps working when the broker is down.** The tools return `{"success": false, "error": …}`
and snapshots are skipped and logged. Nothing is ever raised into a turn.

## Uninstall

```sh
mise run uninstall            # or: scripts/install.sh --uninstall --dry-run
```

This stops and removes the broker service. In every profile it disables the plugin, unsets
`allow_gateway_injection` and removes the symlink. It also uninstalls the VS Code extension. Steps that
undo something already gone only warn, so the uninstall can be run twice.

The broker's data in `~/.hermes/plugin-data/vscode-review/` is **kept**. Delete it by hand if you want
it gone.
