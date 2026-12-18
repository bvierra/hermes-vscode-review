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
- [Platforms](#platforms)
- [Reviewing](#reviewing)
- [What Hermes sees](#what-hermes-sees)
- [Development](#development)
- [Configuration](#configuration)
- [Troubleshooting](#troubleshooting)
- [Uninstall](#uninstall)

## How it works

```mermaid
flowchart LR
    subgraph Hermes["Hermes machine (Linux, WSL, macOS or Windows)"]
        H["Hermes session<br/>+ vscode-review plugin"]
        B[("Broker<br/>127.0.0.1:47913<br/>SQLite")]
        G[("git repo<br/>refs/hermes-review/*")]
    end
    subgraph Editor["VS Code (same machine, or Windows for Hermes in WSL)"]
        V["Hermes Reviews extension"]
    end
    H -- "starts and watches" --> B
    H -- "turn end: snapshot" --> G
    H -- "POST snapshot · review_request" --> B
    B -- "deliveries (long-poll)" --> H
    V <-- "HTTP + WebSocket" --> B
    B -. "kanban CLI" .-> K["kanban cards"]
```

| Part | Where | What it does |
|---|---|---|
| **Broker** | `plugin/vscode-review/hermes_review_broker/` · Python, aiohttp, SQLite | Owns sessions, snapshots, threads, reviews and deliveries. Routes each review to the right place, and drives the kanban CLI for cards. The plugin starts it; there is no service to install. |
| **Hermes plugin** | `plugin/vscode-review/` · Python stdlib only | Starts the broker and keeps it up, snapshots the tree at turn end, registers the session, and long-polls for deliveries. Adds the tools `review_request`, `review_reply` and `review_threads`. |
| **VS Code extension** | `extension/` · TypeScript | The **Hermes Reviews** sidebar, read-only `hermes-snap:` diffs, and comment threads. |

**The broker is a long-lived local process.** The first Hermes process that loads the plugin (the
gateway, a CLI or TUI session, a kanban worker) starts the broker with Hermes's own Python, which
already has aiohttp. The broker listens on **127.0.0.1 only**, port 47913, and keeps running in the
background after that Hermes process exits, so every session and VS Code share one broker. Its
output goes to `broker.log` in its data directory (`~/.hermes/plugin-data/vscode-review/` by
default). When a plugin update ships a newer broker, the next Hermes process stops the old one and
starts the new one. To run the broker yourself instead, turn the plugin setting `manage_broker` off.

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

- **Hermes**, on Linux, WSL, macOS or Windows. See [Platforms](#platforms) for what is tested where.
- **VS Code** that can open the repos Hermes works in: on the same machine, through Remote-WSL, or,
  with Hermes in WSL, Windows VS Code opening `\\wsl.localhost\...` folders.
- **git** and **bash**, for the installer.
- **[mise](https://mise.jdx.dev).** It provides every other tool at the versions pinned in
  `mise.toml`: Python 3.12, Node 24, uv and shellcheck.

## Quick start

```sh
mise install                  # toolchain from mise.toml
mise run install:dry-run      # see exactly what the install will change
mise run install              # Hermes plugin + VS Code extension
```

Then:

1. Restart Hermes so the plugin loads: `hermes gateway restart`, and restart the desktop app. The
   plugin starts the broker as it loads; `mise run broker:status` shows it answering.
2. In VS Code, run **Developer: Reload Window**, then **Hermes Review: Connect**. Connect reads the
   broker's token and keeps it in VS Code's secret storage.
3. In a Hermes session inside a git repo, ask for a change, then say *"request a review"*. VS Code
   opens the repo and the snapshot appears under **Hermes Reviews**.

> [!IMPORTANT]
> Run the install from the main checkout, not a linked git worktree. The plugin symlinks point at the
> directory you install from, and the plugin starts the broker from there, so the installer refuses a
> worktree unless you pass `--allow-worktree`. See [Installer details](#installer-details).

## Platforms

| Setup | How VS Code finds the repo and the token | Verified |
|---|---|---|
| **Hermes in WSL, Windows VS Code** | Repos open as `\\wsl.localhost\<distro>\...` folders; the token is read through the same UNC path. The installer installs the extension into Windows VS Code from WSL. | Tests in CI. The full loop run by hand, so far with the earlier separately-installed broker. |
| **VS Code Remote-WSL** | The extension runs in WSL, next to Hermes; plain Linux paths. | Tests in CI. Not run end to end. |
| **Linux** | Same machine, plain paths. | Tests in CI (Ubuntu). Not run end to end. |
| **macOS** | Same machine, plain paths. No systemd: the installer skips the old-service step with a note. | Tests in CI (macOS). Not run end to end. |
| **Windows (native)** | Same machine, drive-letter paths, compared case-insensitively. | Tests in CI (Windows), and the broker and plugin suites run natively on Windows with Hermes's own Python. Not run end to end. |

CI (`.github/workflows/ci.yml`) runs the broker and plugin tests on Ubuntu, macOS and Windows with
Python 3.12 and 3.14 (the version Hermes ships), the extension tests on all three, and the installer
tests and shellcheck on Ubuntu. "Not run end to end" means no one has yet driven a real Hermes and a
real VS Code through a review on that setup; reports welcome. `scripts/install.sh` is bash; on
native Windows run it from Git Bash, or install the plugin and the extension by hand.

On Windows, a repo path containing `&`, `^` or `%` may be misread when `review_request` opens VS Code
through `code.cmd`.

## Reviewing

### The sidebar

**Hermes Reviews** lists **repo → session → snapshot → changed file**:
- a session shows its kind (desktop, cli, tui or kanban) and whether it is live, detached or done;
- a ★ marks a snapshot Hermes asked you to review, with its note.

When Hermes asks for a review, the sidebar opens with that snapshot expanded to its changed files,
and nothing else opens: click a file to open its diff. (To have the diffs open at once instead, turn
on `hermesReview.openDiffsOnRequest`.) Right-click a file row to open the live file, or to reveal it
in File Explorer (Finder on a Mac) or in VS Code's Explorer view. Right-click a repo or session row for:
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

Each thread is listed with its code quoted. A single comment sent with **Send Comment Now** arrives as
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
| `mise run setup` | Creates `broker/.venv` (`uv sync`, for the broker's tests and the `broker:*` tasks) and the extension's `node_modules` (`npm ci`). |
| `mise run check` | shellcheck, typecheck, and **every** test suite, in parallel. |
| `mise run test` | All four test suites: broker, plugin, extension and installer. |
| `mise run test:broker` · `test:plugin` · `test:extension` · `test:install` | One suite. |
| `mise run test:watch` | The extension's vitest in watch mode. |
| `mise run typecheck` · `lint` | `tsc --noEmit` · shellcheck plus typecheck. |
| `mise run ext:build` · `ext:package` | Bundle into `extension/dist` · build `.vsix/hermes-review.vsix`. |
| `mise run ext:install` | Rebuild the extension and install it into VS Code, Windows VS Code from WSL included. Then reload the window. |
| `mise run broker:dev` | A throwaway broker in the foreground on `:47914`, with its data in `.dev/`. The running one is untouched. |
| `mise run broker:status` | Asks the running broker's `/v1/health` (no token needed). |
| `mise run broker:restart` | Stops the running broker. The plugin starts it again, from the current code, on the next Hermes session or review tool call. |
| `mise run broker:logs` | Follows `<data dir>/broker.log`. |
| `mise run broker:token` | Prints the token the extension connects with. |
| `mise run install` · `install:dry-run` · `uninstall` | The installer. |
| `mise run clean` | Remove `extension/dist`, `.vsix` and `.dev`. Venvs and `node_modules` are kept. |

`broker:status`, `broker:restart`, `broker:logs` and `broker:token` read `HERMES_REVIEW_HOME` and
`HERMES_REVIEW_PORT` like the broker does. `broker:restart`, `broker:token` and `broker:dev` run from
`broker/.venv`, so they need `mise run setup:broker` first.

### The edit loop

| You changed | To see it |
|---|---|
| `extension/` | `mise run ext:install`, then **Developer: Reload Window** in VS Code. |
| `plugin/vscode-review/hermes_review_broker/` | `mise run broker:restart`. The next Hermes call starts the broker from the checkout's current code. |
| the rest of `plugin/vscode-review/` | `hermes gateway restart`, and restart the desktop app. Each profile's plugin is a symlink into this checkout. |

When you change the extension, bump `"version"` in `extension/package.json` too. VS Code reliably
loads a new build only when the version changes. Bumping it also needs
`npm install --package-lock-only` so the lockfile matches.

When you change the broker in a way older plugins should pick up on their own, bump `__version__` in
`plugin/vscode-review/hermes_review_broker/__init__.py`: a running Hermes replaces a broker only when
the one it ships is strictly newer.

### Layout

```text
plugin/vscode-review/                       the Hermes plugin (stdlib only) and its tests
plugin/vscode-review/hermes_review_broker/  the broker, shipped inside the plugin
broker/                                     the broker's dev project: pyproject, tests
extension/                                  the VS Code extension: src/, test/, esbuild bundle
scripts/                                    install.sh and its test suite
docs/superpowers/                           design spec, implementation plan, Hermes surface notes
mise.toml                                   toolchain and tasks
```

The plugin runs inside Hermes's own Python, so it uses the **standard library only**; it never
imports the broker, it starts it as a separate process. The plugin's tests run in a throwaway uv
environment with pytest and aiohttp.

## Configuration

**Plugin** (`plugins.entries.vscode-review.settings.*`, per Hermes profile; defaults in
`plugin/vscode-review/plugin.yaml`):

| Setting | Default | |
|---|---|---|
| `code_path` | *(found)* | The `code` launcher `review_request` opens the repo with. Empty looks, per-user install first: on Windows for `code.cmd` under `%LOCALAPPDATA%` then `%ProgramFiles%`; on macOS for the app in `/Applications` then `~/Applications`; on Linux/WSL for the Windows VS Code under `/mnt/c`. Then `code` on PATH. |
| `broker_url` | `http://127.0.0.1:47913` | Where the plugin finds the broker, and the port it starts it on. |
| `manage_broker` | `true` | Start the broker when it is not running, and replace it when this plugin ships a newer one. Only for a `broker_url` on 127.0.0.1 or localhost. Off: the plugin only connects, and you run the broker yourself. |
| `ref_retention_days` | `30` | How long the hidden snapshot refs are kept after a session's last snapshot. `0` keeps them for ever. |

`plugins.entries.vscode-review.allow_gateway_injection` must be `true`; the installer sets it. Without
it, a review sent to an idle session can't start a turn.

**Broker** (environment). The plugin starts the broker with the environment of the Hermes process
that starts it, so set these where Hermes runs:

| Variable | Default | |
|---|---|---|
| `HERMES_REVIEW_HOME` | `~/.hermes/plugin-data/vscode-review` | Holds `broker.db`, `token` and `broker.log` (kept as `broker.log.1` once it passes 1 MiB). The plugin reads the token from here too. |
| `HERMES_REVIEW_PORT` | `47913` | Only for a broker you start yourself. One the plugin starts listens on `broker_url`'s port. |
| `HERMES_REVIEW_RETENTION_DAYS` | `30` | Sessions idle this long are purged, except a session that still has an unsent draft. `0` turns purging off. |

**Extension** (VS Code settings): `hermesReview.brokerUrl`, default `http://127.0.0.1:47913`;
`hermesReview.openDiffsOnRequest`, default off (a review request lists its files in the sidebar
rather than opening up to 10 diffs). The
token is looked up in `$HERMES_REVIEW_HOME/token`, then in the WSL home over `\\wsl.localhost`, then in
`~/.hermes/plugin-data/vscode-review/token` on the machine VS Code runs on; failing all three,
**Hermes Review: Connect** asks you to paste it (`mise run broker:token` prints it).

**Snapshots** live in `refs/hermes-review/<session>/<seq>` inside your repo, one per turn that changed
the tree. They're pruned after `ref_retention_days`. To clear them all by hand:

```sh
git for-each-ref --format='delete %(refname)' refs/hermes-review/ | git update-ref --stdin
```

<details>
<summary><b>Moving the port or the data directory</b></summary>

- **Port:** set the plugin's `broker_url` in each profile (the plugin starts the broker on that port),
  and the extension's `hermesReview.brokerUrl` to the same URL. Then `mise run broker:restart` with the
  old port still in effect (`HERMES_REVIEW_PORT=<old>` if you had moved it before), so the broker on the
  old port stops; the next Hermes call starts one on the new port.
- **Data directory:** set `HERMES_REVIEW_HOME` in the environment Hermes runs in, and restart Hermes
  after `mise run broker:restart`. A new data directory means a new token, so run **Hermes Review:
  Connect** again; if VS Code doesn't see that variable, paste the token from `mise run broker:token`
  (run with the same `HERMES_REVIEW_HOME`).
- Export the same variables in any shell where you run the `broker:*` tasks or the uninstall.
</details>

<a id="installer-details"></a>
<details>
<summary><b>Installer details</b></summary>

`scripts/install.sh` (`--help` for every flag) does these steps:

1. Removes the `hermes-review-broker.service` systemd user unit that earlier versions installed, if
   `~/.config/systemd/user/hermes-review-broker.service` exists: `systemctl --user disable --now`,
   deletes the file, `daemon-reload`. Failures only warn; a unit that won't stop keeps its file so you
   can stop it by hand. Without `systemctl` (macOS) the step is skipped with a note.
2. For each profile in `--profiles` (default `default assistant`):
   - symlinks `plugin/vscode-review` into `$HERMES_HOME/plugins/`;
   - runs `hermes plugins enable vscode-review`;
   - sets `allow_gateway_injection`.

   If a profile's `plugins/vscode-review` is already a real directory, the install stops before
   changing anything.
3. Builds the extension and installs it. If the `code` CLI is the **Windows** one, the vsix is first
   copied to `%LOCALAPPDATA%\Temp\hermes-review` and installed through `code.cmd`, because VS Code
   can't extract a vsix from `\\wsl.localhost`. Afterwards it checks the extension is listed by
   `--list-extensions`, and fails loudly if it isn't.

It installs no broker: the plugin starts it.

| Flag | |
|---|---|
| `--dry-run` | Print every command and run none of them. |
| `--profiles "a b"` | Which Hermes profiles get the plugin. |
| `--skip-extension` · `--extension-only` | Leave VS Code alone · do *only* the extension (`mise run ext:install`). |
| `--allow-worktree` | Install from a linked git worktree anyway. |
| `--uninstall` | Reverse every step and stop the broker. |

The plugin symlinks are absolute paths into the checkout you installed from, and the plugin starts the
broker from there. If you move or delete that checkout, run the install again from the new location.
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

**The extension isn't in VS Code after an install.** With Hermes in WSL, check from the Windows side:
from WSL, the bash wrapper reports the WSL remote extension host, not the Windows one.

```sh
cmd.exe /c call 'C:\Users\<you>\AppData\Local\Programs\Microsoft VS Code\bin\code.cmd' --list-extensions
```

**The broker.** `mise run broker:status` should print `up: {"service": "hermes-review-broker", …}`.
- *not running*: nothing has started it yet. Any Hermes session or review tool call starts it; if
  none does, read `mise run broker:logs` (`<data dir>/broker.log`) for why it exited.
- *HTTP 401 or 404*: the port is held by a broker from before the plugin managed it, usually the old
  systemd unit. The plugin will not replace that one. Run the installer again, which removes the unit
  (or `systemctl --user disable --now hermes-review-broker.service` yourself).
- Hermes's log says `vscode-review: the review broker needs aiohttp in Hermes's Python`: the Python
  Hermes runs on lacks aiohttp (Hermes bundles it, so this points at an unusual Hermes install).
  Install it there, or start the broker yourself and turn `manage_broker` off. Hermes's log also
  names any other reason the plugin could not start the broker.
- A broker started by a kanban worker can end with that worker. The next Hermes call starts it again;
  its data is in SQLite, and VS Code reconnects.

**`401` from the broker in VS Code.** The extension's token is from another data directory. Run
`mise run broker:token`, then **Hermes Review: Connect** again.

**Hermes keeps working when the broker is down.** The tools return `{"success": false, "error": …}`
and snapshots are skipped and logged. Nothing is ever raised into a turn.

## Uninstall

```sh
mise run uninstall            # or: scripts/install.sh --uninstall --dry-run
```

This removes the old broker service if it is still there, along with its `systemctl --user edit`
drop-in; any `Environment=` lines the drop-in set are printed first, since the plugin-started broker
doesn't read them (see **Moving the port or the data directory** under [Configuration](#configuration)).
In every profile it disables the plugin, unsets `allow_gateway_injection` and removes the symlink.
Then it stops the running broker with the broker's own `stop` command. That needs a Python with
aiohttp: `broker/.venv` if you ran `mise run setup:broker`, else Hermes's own Python (the interpreter
on the `#!` line of the `hermes` command), else a `python3` that has it, else Hermes's runtime as
`hermes --print-runtime-command` reports it (Hermes's own launcher); with none it warns. It also
uninstalls the VS Code extension. Steps that undo something already gone only warn, so the uninstall
can be run twice.

Then restart Hermes: `hermes gateway restart`, and restart the desktop app. A Hermes that is still
running keeps the plugin loaded, and its next review tool call would start the broker again.

The broker's data in `~/.hermes/plugin-data/vscode-review/` is **kept**. Delete it by hand if you want
it gone.
