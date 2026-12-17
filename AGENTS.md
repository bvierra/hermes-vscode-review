# AGENTS.md

Guidance for coding agents working in this repository. Read `README.md` for what the project is
and how a user installs it; this file is what you need to change it safely.

<!-- omh:agent-instructions:begin -->

## Layout

| Path | What | Runs in |
|---|---|---|
| `plugin/vscode-review/` | The Hermes plugin: hooks, tools, delivery loop, broker supervisor | Hermes's own Python, in every Hermes process |
| `plugin/vscode-review/hermes_review_broker/` | The review broker (aiohttp + SQLite) | A separate process the plugin starts |
| `broker/` | Dev project for the broker: `pyproject.toml`, `uv.lock`, `tests/` (no package of its own) | Dev only |
| `extension/` | The VS Code extension (TypeScript, bundled with esbuild) | VS Code's extension host |
| `scripts/install.sh` | Links the plugin into Hermes profiles and installs the extension; `scripts/test_install.sh` tests it with stubs | Bash |
| `mise.toml` | Toolchain and every dev task | Dev |

The broker ships inside the plugin directory on purpose: a Hermes plugin-catalog install fetches
only `plugin/vscode-review/`.

## Commands

Set up once: `mise install && mise run setup`. Each command below was run and passed:

| Command | Checks |
|---|---|
| `mise run test:broker` | Broker suite (pytest, from `broker/`) |
| `mise run test:plugin` | Plugin suite (pytest in a throwaway uv env with only pytest and aiohttp) |
| `mise run test:extension` | Extension suite (vitest) |
| `mise run typecheck` | `tsc --noEmit` for the extension |
| `mise run test:install` | Installer tests (stubbed; never touches the machine) |
| `mise run lint` | shellcheck |
| `mise run check` | All of the above |

Run TypeScript checks through the package scripts (`npm run typecheck`), not `npx tsc`: PATH can
resolve a different TypeScript and report errors the project doesn't have.

CI (`.github/workflows/ci.yml`) runs the suites on Ubuntu, macOS and Windows. A change that touches
processes, paths, pipes or signals is not done until it passes there.

## Invariants

- **The plugin is standard library only.** It runs inside Hermes's interpreter; it never imports
  `hermes_review_broker`, it only spawns it (`supervisor.py`). Hermes bundles aiohttp, which is
  what the spawned broker uses.
- **Hooks never block or raise into a turn.** Git and network work runs on the background worker,
  every wait is bounded, and failures become `{"success": false, "error": ...}` tool results.
- **Retry a broker call only when nothing was sent** (connection refused, then the supervisor
  brought a broker back). Never on a 5xx or a timeout: the write may have landed, and a retry
  posts a duplicate reply or snapshot.
- **`repo_root` is exactly what `git rev-parse --show-toplevel` prints** (`C:/Users/...` on
  Windows). The extension normalizes both sides when it compares; the plugin and broker never
  rewrite it.
- **Text sent into a session is read literally by the model.** Make every instruction conditional
  on the content it refers to (no "reply on each thread" when there are none), and name people by
  role ("the reviewer", "the user"), never by name.
- **Nothing personal in the repo.** It is public: no personal names, usernames, home paths,
  employer names or private URLs in code, tests, docs or commit messages. Test fixtures use
  `/home/user`, `C:\Users\user`.
- **Every change to stored data or the wire format bumps the schema/protocol version** and keeps
  the plugin, broker and extension in step. The broker refuses a database from another schema.

## Pitfalls that already cost time

- **Text-mode pipes on Windows add `\r`.** Git input written through `text=True` stdin was
  rejected line by line, so snapshot-ref pruning silently deleted nothing on Windows. Hand git
  bytes; decode its output as UTF-8.
- **On Windows a venv's `python.exe` is a launcher**, so `Popen.pid` is not the broker's pid. Ask
  the broker (`GET /v1/health` reports its pid).
- **Windows refuses a connection to a closed loopback port only after about 2 s.** Size waits and
  test timeouts for it.
- **VS Code lowercases a URI's authority.** An id placed there (`hermes-snap://S1/...`) comes back
  as `s1`. Ids go in the path.
- **VS Code keeps a build it already has.** Bump `"version"` in `extension/package.json` (then
  `npm install --package-lock-only`) for every build someone must see, and reload the window.
- **Hermes in WSL, VS Code on Windows:** the WSL `code` wrapper cannot install a `.vsix` and a
  `\\wsl.localhost` path fails to extract; `scripts/install.sh` copies it to a Windows temp dir
  and runs `code.cmd`. Never hard-code a user's path to the VS Code CLI; discover it.
- **Plugin changes load only after a Hermes restart** (`hermes gateway restart`, and restarting
  the desktop app). A session started earlier keeps the old code.

## Tests and the live machine

- Tests that start a broker use a free port and a temporary `HERMES_REVIEW_HOME`. Never talk to,
  stop or replace the broker on the default port 47913: it may be someone's real one.
- Run `scripts/install.sh` only through `mise run test:install` or with `--dry-run`.
- A test that must be POSIX-only is skipped with `@pytest.mark.skipif(os.name == "nt", reason=...)`
  and a one-line reason. No other skips.
- Write the failing test first, then the fix, then break the fix once to see the test fail.

## Working notes

`.superpowers/` holds local plans and reviews. It is git-ignored; never commit it.

<!-- omh:agent-instructions:end -->
