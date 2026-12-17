# Hermes ⇄ VS Code Diff Review Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The user reviews Hermes's git working-tree snapshots as diffs in Windows VS Code, comments on lines
(drafts + Submit review, or Send now), and the comments reach the Hermes session or kanban card that did
the work. Hermes replies on and resolves the threads.

**Architecture:** There are three parts.
- **Broker:** a Python aiohttp service in WSL on `127.0.0.1:47913`, with SQLite. It owns sessions,
  snapshots, threads, reviews and deliveries, and it drives the kanban CLI.
- **Hermes plugin:** stdlib-only. It snapshots the tree at turn end, registers sessions, long-polls the
  broker for deliveries and injects them, and gives the model three tools.
- **VS Code extension:** TypeScript, running on the Windows side. It provides the sidebar, a
  read-only `hermes-snap:` diff, and comments.

**Tech Stack:**
- Broker: Python ≥3.12, `aiohttp`, `sqlite3`, `uv`, `pytest` + `pytest-aiohttp`.
- Plugin: Python stdlib only, because it runs inside Hermes's venv.
- Extension: TypeScript, VS Code API `^1.95`, `esbuild`, `vitest`, `@vscode/vsce`.

**Spec:** `docs/superpowers/specs/2026-12-15-vscode-review-design.md`. Read it before any task.
Section refs (§) point there.

## Global Constraints

- Broker binds `127.0.0.1` only, default port `47913`, overridable with `HERMES_REVIEW_PORT`.
- Data dir is `~/.hermes/plugin-data/vscode-review/`, overridable with `HERMES_REVIEW_HOME`. It holds
  `broker.db` and `token`.
- `token`: 32 random bytes, hex encoded, file mode `0600`, created on the broker's first start and
  never rotated automatically.
- Every HTTP and WebSocket request needs `Authorization: Bearer <token>`. Otherwise `401` with an empty
  body.
- Snapshot refs are `refs/hermes-review/<session_id>/<seq>`. Snapshots never touch the real index,
  HEAD or the branch.
- The `code` CLI path is a plugin setting, `code_path`, defaulting to
  `/mnt/c/Users/user/AppData/Local/Programs/Microsoft VS Code/bin/code`.
- The plugin uses the Python stdlib only. A broker outage never raises into a Hermes turn: tools
  return `{"success": false, "error": ...}` and hooks log and return.
- The message headers in §7.2 are fixed copy: `[VS Code review · session <id> · snapshot #<seq> · verdict: <changes requested|looks good>]`
  and `[VS Code comment · send now]`.
- Thread and comment state shown to the user is exactly: `draft`, `queued`, `delivered`, `undelivered`.
  Thread status is exactly: `open`, `resolved`, `outdated`.
- Commits are signed (repo has `commit.gpgsign=true`). `git add` names exact paths.
- **Cross-task wire values (pre-flight rulings, binding on every task):**
  - `verdict` on the wire is exactly `changes_requested` or `looks_good`. The extension maps its
    QuickPick labels to these.
  - `SessionIn` carries `title: str` (the kanban card title when there is one, otherwise the first
    user message of the session cut to 60 chars). It is updated by a later `POST /sessions` upsert.
  - `SnapshotIn` carries `base_moved: bool` and `paths: list[str] | None`, in addition to the
    §6 fields.
  - The `review.requested` event payload is
    `{snapshot_id, session_id, seq, repo_root, paths, files, created_at}`. The same objects are
    served by `GET /v1/review-requests?since=<epoch seconds>`.
  - `process_id` is `f"{os.getpid()}-{uuid.uuid4().hex[:8]}"`, made once per Hermes process.
  - The extension reads threads through `GET /v1/sessions/{sid}/threads?status=all`, the same
    route the plugin uses.
  - Plugin tests run with `uv run --with pytest python -m pytest ...` from `plugin/vscode-review`.
    No pyproject in the plugin dir.
  - The extension uses the `ws` npm package for its WebSocket, bundled by esbuild. VS Code's Node
    has no stable global WebSocket.
- **Delivery mechanism (Task 0 probe, `docs/superpowers/notes/surface-probe.md`):**
  - `inject_message` only reaches *idle* gateway sessions (desktop, TUI, CLI), and only with
    `allow_gateway_injection: true`. It is refused in kanban workers.
  - So a delivery to a session that is mid-turn, or to any kanban worker, is appended to that
    session's next tool result through the `transform_tool_result` hook. That is a genuine mid-turn
    steer on every surface.
  - Ack `how` values are exactly `steer` (mid-turn, via a tool result) and `next-turn` (injected
    into an idle session).
  - The extension labels them `Delivered (mid-turn)` and `Delivered (new turn)`.

## Review Focus

1. **Broker down or unreachable:** Hermes turns and tools must keep working. Tools return an error
   and snapshots are skipped and logged. Tests in Task 6 and Task 7.
2. **Huge repo or a big un-ignored dir** (for example `node_modules` with no `.gitignore`):
   snapshotting must not stall a turn. Hard timeout 20 s, then skip and log
   `snapshot skipped: timeout`. Test in Task 5.
3. **A comment on a file that a later snapshot renames or deletes:** the thread becomes `outdated`
   and the delivery still quotes the anchored code. Tests in Task 1 and Task 3.
4. **Send now on a comment, then Submit review:** the already-sent comment must not be sent twice.
   Test in Task 4.
5. **A session resumed in a new process (`hermes --resume`), or a lost ack:** queued deliveries
   reach the new process exactly once. Delivery ids are idempotent and the plugin dedupes. Tests in
   Task 4 and Task 6.

---

## File structure

```
broker/                                   Python package, uv project
  pyproject.toml
  src/hermes_review_broker/
    store.py        SQLite schema + data access, sidebar tree, overlap, outdated marking
    gitread.py      blob reads and line-change detection between trees (git subprocess)
    paths.py        UNC <-> WSL path mapping
    messages.py     §7.2 message formatting
    router.py       §7.3 delivery routing, kanban runner interface
    kanban.py       real kanban runner (`hermes kanban ...` subprocess)
    api.py          aiohttp app: auth, REST, WebSocket events, long-poll deliveries
    events.py       in-process pub/sub for WebSocket clients
    __main__.py     `python -m hermes_review_broker serve|token|install-unit`
  tests/            one test file per module above
  systemd/hermes-review-broker.service
plugin/vscode-review/                     Hermes plugin dir (symlinked into ~/.hermes/plugins/)
  plugin.yaml
  __init__.py       register(ctx): hooks + tools wiring only
  snapshot.py       temp-index snapshot, refs, base tracking
  client.py         stdlib HTTP client for the broker
  delivery.py       long-poll thread, dedupe, inject, ack
  session.py        session identity (surface, key, kanban env)
  tools.py          review_request / review_reply / review_threads handlers
  tests/
extension/                                VS Code extension
  package.json, tsconfig.json, esbuild.mjs
  src/extension.ts  activate(): wires everything
  src/api.ts        broker REST + WebSocket client
  src/paths.ts      workspace folder URI -> WSL path
  src/connect.ts    token connect command, SecretStorage
  src/tree.ts       Hermes Reviews sidebar TreeDataProvider
  src/snapfs.ts     hermes-snap: TextDocumentContentProvider + URI codec
  src/comments.ts   CommentController, drafts, send now, submit review, replies, states
  src/opener.ts     open diffs for a review request
  test/*.test.ts    vitest unit tests for api, paths, snapfs codec, comments state mapping
docs/superpowers/notes/surface-probe.md   Task 0 findings
```

---

### Task 0: Surface probe (spike, throwaway code)

Session identity and injection differ by surface, and the spec relies on them, so measure them
before building. The output is a notes file, not product code.

**Files:**
- Create: `docs/superpowers/notes/surface-probe.md`
- Temporary: `~/.hermes/plugins/vscode-review-probe/` (delete at the end of the task)

- [ ] **Step 1:** Write a throwaway plugin whose `register(ctx)` registers `on_session_open`,
  `on_session_start`, `post_llm_call` and `on_session_end`. Each one appends one JSON line to
  `~/.hermes/cache/scratch/probe.jsonl` with:
  - the hook name and its kwargs (drop `conversation_history`)
  - `ctx.session_surface()`, `ctx.session_cwd()`
  - `gateway.session_context.bound_session_key()`
  - `os.getpid()`
  - `os.environ.get("HERMES_KANBAN_TASK")`, `os.environ.get("HERMES_KANBAN_BOARD")`
  - `threading.current_thread().name`

  Add a tool `probe_inject(text)` that calls `ctx.inject_message(text)` with no key, then
  `ctx.inject_message(text, session_key=<bound key>)`, and records both return values.
- [ ] **Step 2:** `hermes plugins enable vscode-review-probe`, then run one turn on each surface:
  - a desktop app session
  - `hermes` (classic CLI)
  - `hermes --tui`
  - a kanban card assigned to `default` with workspace `dir:<a scratch git repo>`
  - the same card assigned to `assistant`

  Call `probe_inject` once in each.
- [ ] **Step 3:** In `surface-probe.md`, record a table per surface. Columns: does each hook fire,
  which process and thread, whether the session key is available and where it comes from, which
  `inject_message` form returned `True`, whether the injected text started a turn, the kanban env
  vars. Also record what `plugins.entries.vscode-review.allow_gateway_injection` must be.
- [ ] **Step 4:** Disable and delete the probe plugin. Commit only the notes file:
  `git commit -m "docs: surface probe findings" -- docs/superpowers/notes/surface-probe.md`.

Task 6's `session.py` takes the session key from whatever this table proves. If a surface offers no
working inject path, stop and report it to the user before Task 6.

---

### Task 1: Broker store

**Files:** Create `broker/pyproject.toml`, `broker/src/hermes_review_broker/{__init__,store}.py`,
`broker/tests/test_store.py`.

**Interfaces:**
- Produces: `Store(path: Path)` with:
  - `upsert_session(s: SessionIn) -> str`
  - `mark_process_seen(process_id: str, session_ids: list[str], now: float) -> None`
  - `add_snapshot(session_id: str, snap: SnapshotIn) -> Snapshot`
  - `sidebar_tree() -> list[RepoNode]`
  - `create_thread(snapshot_id, path, side, start_line, end_line, anchor_text, context_before, context_after, body) -> Thread`
  - `add_comment(thread_id, author: Literal["reviewer","hermes"], body, state="draft") -> Comment`
  - `edit_comment`, `delete_comment`
  - `drafts_for_session(session_id) -> list[Comment]`
  - `set_comment_state(comment_id, state, reason: str | None = None)`
  - `set_thread_status(thread_id, status)`
  - `threads_for_session(session_id, status: str | None) -> list[Thread]`
  - `mark_outdated(session_id: str, changed: Callable[[Thread], bool]) -> list[str]`
  - `create_review(session_id, verdict, summary, comment_ids) -> Review`
  - `enqueue_delivery(session_id, content, kind, review_id | comment_id) -> Delivery`
  - `pending_deliveries(process_id) -> list[Delivery]`
  - `ack_delivery(delivery_id, ok, reason, how)`
  - `review_requests_since(ts: float) -> list[dict]`
- Dataclasses `SessionIn`, `SnapshotIn`, `Snapshot`, `Thread`, `Comment`, `Review`, `Delivery`,
  `RepoNode`. Field names follow the spec §5.2, §6 and §7.1.
- Session `kind` is one of `desktop|cli|tui|kanban`. Session `liveness` is computed: `live` if seen
  within 60 s, otherwise `detached`, or `done` for kanban cards that are done.

- [ ] **Step 1: Write failing tests** in `test_store.py` (an in-memory or temp-file DB per test):
  - `test_snapshot_seq_increments_per_session`: two snapshots give `seq` 1 and 2. A second session
    starts at 1.
  - `test_sidebar_hides_sessions_without_changes`: a session whose only snapshot has
    `files == []` is absent from `sidebar_tree()` (§8).
  - `test_overlap_flag`: sessions A and B on the same `repo_root` both changed `src/a.py`, with
    activity windows that overlap, so A's snapshot node has `overlap_with == [B.id]`. With
    non-overlapping times or disjoint files, `[]`.
  - `test_mark_outdated_uses_predicate`: only threads where the predicate returns True become
    `outdated`. `resolved` threads are never changed.
  - `test_drafts_exclude_sent`: a comment set to `queued` is not in `drafts_for_session`.
  - `test_delivery_idempotent_ack`: acking the same delivery twice keeps the first result, and
    `pending_deliveries` no longer returns it.
  - `test_pending_follows_session_to_new_process`: re-registering a session under a new
    `process_id` moves its pending deliveries to the new process.
- [ ] **Step 2:** Run `cd broker && uv run pytest tests/test_store.py -q`. Expect FAIL (import error).
- [ ] **Step 3:** Implement `store.py`. Use the stdlib `sqlite3` with WAL mode, one connection per
  `Store`, and run all writes in a transaction. Overlap means: same `repo_root`, file intersection is
  non-empty, and the `[first_snapshot_at, last_snapshot_at]` ranges intersect.
- [ ] **Step 4:** Run the tests again. Expect PASS.
- [ ] **Step 5:** Commit `broker/pyproject.toml broker/src broker/tests/test_store.py`:
  `feat(broker): SQLite store for sessions, snapshots, threads and deliveries`.

---

### Task 2: Git reads and path mapping

**Files:** Create `broker/src/hermes_review_broker/{gitread,paths}.py`,
`broker/tests/{test_gitread,test_paths}.py`.

**Interfaces:**
- `read_blob(repo: Path, treeish: str, path: str) -> bytes | None` returns None when the path is
  absent.
- `is_binary(data: bytes) -> bool` is true when there is a NUL in the first 8000 bytes.
- `MAX_TEXT_BYTES = 1_000_000`. Above this, content is served as a placeholder line:
  `(file too large to show: <n> bytes)`.
- `lines_changed(repo: Path, old_tree: str, new_tree: str, path: str, start: int, end: int) -> bool`
  is true if any line in `[start, end]` of `path` in `old_tree` is modified or deleted in
  `new_tree`, or if the file was deleted or renamed away. Use `git diff -U0 --find-renames` hunk
  headers.
- `unc_to_wsl(uri_path: str) -> str | None` maps `\\wsl.localhost\<distro>\a\b` and
  `\\wsl$\<distro>\a\b` (any case, either slash style) to `/a/b`. Anything else returns None.

- [ ] **Step 1: Write failing tests.** Build a real temp git repo in a fixture and make trees with
  `git write-tree`.
  - `test_read_blob_absent_is_none`
  - `test_binary_detection`
  - `test_lines_changed_true_when_edited_inside_range`
  - `test_lines_changed_false_when_edit_outside_range`
  - `test_lines_changed_true_when_file_deleted`
  - `test_lines_changed_true_when_renamed`
  - `test_unc_variants`: `\\wsl.localhost\Arch\home\user\x`, `//wsl$/arch/home/user/x` and
    `\\WSL.LOCALHOST\Arch\home\user\x` all map to `/home/user/x`; `C:\x` maps to None.
- [ ] **Step 2:** Run `uv run pytest tests/test_gitread.py tests/test_paths.py -q`. Expect FAIL.
- [ ] **Step 3:** Implement both modules.
- [ ] **Step 4:** Run the tests again. Expect PASS.
- [ ] **Step 5:** Commit: `feat(broker): git blob reads, changed-line detection, UNC path mapping`.

---

### Task 3: Messages and delivery routing

**Files:** Create `broker/src/hermes_review_broker/{messages,router,kanban}.py`,
`broker/tests/{test_messages,test_router}.py`. Modify `broker/src/hermes_review_broker/store.py` and
`broker/tests/test_store.py` only to add `rebind_task_deliveries` and its test.

**Interfaces:**
- `format_review(session_id: str, snapshot_seq: int, verdict: Literal["changes_requested","looks_good"], summary: str, threads: list[ThreadForMessage]) -> str`
  produces the exact §7.2 format.
- `format_send_now(session_id: str, thread: ThreadForMessage) -> str`.
- `ThreadForMessage(thread_id, path, start_line, end_line, snapshot_seq, anchor_text, comments: list[tuple[str, str]])`,
  where each comment is an (author, body) pair.
- `class KanbanRunner(Protocol)` with:
  - `show(task_id) -> dict` (the `task` object of `show --json`)
  - `send_back(task_id, reason) -> None`
  - `complete(task_id, summary) -> None`
  - `create_followup(parent: dict, body: str) -> str`
  - `comment(task_id, text) -> None`

  Every method raises `KanbanError(message)` on a non-zero exit.
- `SubprocessKanbanRunner(hermes: str = "hermes", board: str | None = None, timeout=60)` in
  `kanban.py`. Verified CLI ground truth (Hermes v1.0.4):
  - `hermes [--board <slug>] kanban show <id> --json` prints `{"task": {...}, ...}`. The task keys
    used are `id`, `title`, `status` (`triage|todo|scheduled|ready|running|blocked|review|done|archived`),
    `assignee`, `workspace_kind` (`scratch|dir|worktree`) and `workspace_path`. `--board` is a
    `kanban`-level option: `hermes kanban --board <slug> show ...`.
  - `send_back` first tries `hermes kanban request-changes <id> <reason>`, which succeeds only while a
    reviewer run is active (otherwise it exits non-zero with "task is not in an active review run").
    On that failure it runs `hermes kanban reopen-review <id> --reason <reason>`, which moves an idle
    `review` card back to its implementer.
  - `complete <id> --summary <s>`.
  - `create <title> --body-file - --assignee <a> --parent <id> --workspace dir:<workspace_path>`.
    Use `scratch` when `workspace_kind == "scratch"`, and `worktree:<workspace_path>` for
    `worktree`. The body goes on stdin. The new id is parsed from stdout (`t_[0-9a-f]{8}`).
  - `comment <id> <text>`.
  - Every call: argv list, no shell, `capture_output`, `timeout`. A bare `hermes` invocation may print
    a `1Password: applied N secret` line first, so parse JSON from the first `{`.
- `Router(store: Store, kanban: KanbanRunner, now: Callable[[], float])` has
  `route(delivery: Delivery) -> RouteResult(state, how, reason)`, where `state` is `queued`,
  `delivered` or `undelivered`.
- Kanban deliveries **stay queued for the card's next worker**: add
  `Store.rebind_task_deliveries(task_id: str, new_session_id: str) -> int` (in `store.py`, under
  the store lock). It moves every `queued` delivery whose session has that `task_id` to the new
  session. The API calls it when a kanban session registers.

- [ ] **Step 1: Write failing tests:**
  - `test_format_review_exact`: one thread, verdict `changes_requested`. Assert the full string
    equals the §7.2 example, filled in with `session S1`, `snapshot #7`, `T12`, `src/foo.py L40-44`,
    the quoted code, `Reviewer: rename this`, and the two closing instruction lines verbatim.
  - `test_format_send_now_header`: starts with `[VS Code comment · send now]`.
  - One router test per §7.3 row, using a fake `KanbanRunner` that records calls:
    - `test_live_interactive_queues_for_process`: state `queued`, how `process:<pid>`.
    - `test_detached_interactive_stays_queued_with_reason`: reason `session not running`.
    - `test_kanban_running_with_live_worker_goes_to_process`.
    - `test_kanban_review_changes_requested_sends_back`: `send_back` is called with the full
      message, and the delivery stays `queued`, with how `kanban:send-back`.
    - `test_rebind_task_deliveries_moves_queue_to_next_worker`: a queued delivery on the old
      session S1 (task t_1) moves to the new session S2 (task t_1), and is then claimed by S2's
      process exactly once.
    - `test_kanban_review_looks_good_no_open_threads_completes`.
    - `test_kanban_review_looks_good_with_open_threads_requests_changes`: open threads win over the
      verdict.
    - `test_kanban_done_creates_followup`: the parent is the original, the body is the full message,
      and `how` contains the new id.
    - `test_kanban_blocked_comments`: `comment` called, state stays `queued`, reason
      `queued for the card's next run`.
    - `test_kanban_error_marks_undelivered`: the fake raises `KanbanError("boom")`, giving
      `undelivered` with reason containing `boom`.
  - `test_outdated_thread_still_quotes_anchor` (Review Focus 3): format a thread whose status is
    `outdated`. The quoted anchor is present.
- [ ] **Step 2:** Run `uv run pytest tests/test_messages.py tests/test_router.py -q`. Expect FAIL.
- [ ] **Step 3:** Implement the three modules. `SubprocessKanbanRunner` is not unit-tested here.
  Task 11 covers it live.
- [ ] **Step 4:** Run the tests again. Expect PASS.
- [ ] **Step 5:** Commit: `feat(broker): review message format and delivery routing`.

---

### Task 4: Broker HTTP API, events and service entry point

**Files:** Create `broker/src/hermes_review_broker/{api,events,__main__}.py`,
`broker/systemd/hermes-review-broker.service`, `broker/tests/test_api.py`.

**Interfaces:** `make_app(store, router, gitread, token: str) -> web.Application`. All routes are
under `/v1`.

| Caller | Method + path | Body / query → response |
|---|---|---|
| plugin | `POST /sessions` | `SessionIn` + `process_id` → `{session_id}` |
| plugin | `POST /processes/{pid}/heartbeat` | `{session_ids}` → `{}` |
| plugin | `POST /sessions/{sid}/snapshots` | `SnapshotIn` (`tree`, `ref_commit`, `base`, `files`, `turn_id`, `review_requested`, `note`, `paths`) → `Snapshot`. Also runs `mark_outdated` with `gitread.lines_changed` against the previous snapshot, and emits `snapshot.created` (plus `review.requested` when flagged). |
| plugin | `GET /processes/{pid}/deliveries?wait=25` | long-poll → `[{delivery_id, session_id, content}]` |
| plugin | `POST /deliveries/{id}/ack` | `{process_id, ok, reason, how}` |
| plugin | `GET /sessions/{sid}/threads?status=open\|all` | → threads with comments |
| plugin | `POST /threads/{tid}/replies` | `{body, resolve}` → comment (author `hermes`); emits `thread.updated` |
| ext | `GET /tree` | → `sidebar_tree()` |
| ext | `GET /review-requests?since=&after_id=` | → review-request objects (Global Constraints), oldest first (forward cursor) |
| ext | `GET /snapshots/{id}/content?side=base\|snapshot&path=` | → `text/plain` |
| ext | `POST /threads` | → thread with one draft |
| ext | `POST /threads/{tid}/comments` | → draft |
| ext | `PATCH` / `DELETE /comments/{cid}` | edit or delete a draft only, otherwise `409` |
| ext | `POST /comments/{cid}/send-now` | → delivery |
| ext | `POST /sessions/{sid}/reviews` | `{verdict, summary}` → review + delivery |
| ext | `POST /threads/{tid}/resolve` and `/reopen` | → thread |
| ext | `GET /events` (WebSocket) | client sends `{"type":"hello","folders":[...]}`; server pushes `snapshot.created`, `review.requested`, `thread.updated`, `delivery.updated`, `session.updated` |

**Built by earlier tasks; the API must use these exactly (controller notes):**
- `Store` holds an `RLock`, so call it from `run_in_executor`, not on the loop. Wire names: `SessionIn`,
  `SnapshotIn` (its field is `tree_oid`, plus `base_commit`, `created_at`, `files`,
  `prev_snapshot_id`, `turn_id`, `review_requested`, `note`, `base_moved`, `paths`; the plugin's
  JSON `tree` maps to `tree_oid`). `SessionIn` also has `card_status` (a kanban status; `done` and
  `archived` count as done).
- **Delivery handout is claim-based:** the long-poll calls `store.claim_deliveries(process_id, now, lease=60)`
  and never `pending_deliveries`. The ack route calls
  `store.ack_delivery(id, ok, reason, how, claimed_by=<the pid in the ack body>)`, and the plugin's ack
  body carries `process_id`.
- When `POST /sessions` registers a session with a `task_id`, call
  `store.rebind_task_deliveries(task_id, session_id)`, then wake that process's long-poll.
- `Router.route(delivery)` is called **exactly once** per delivery, right after `enqueue_delivery`
  (review submit / send now), in the executor. Never re-route an acked delivery. It writes the ack and
  comment states itself, so emit `delivery.updated` after it returns.
- Content route: `gitread.blob_text_for_display(repo, treeish, path)` (it does the size check before
  reading). Return `404` when it returns None. `side=base` reads `snapshot.base_commit`;
  `side=snapshot` reads `snapshot.tree_oid`. The repo is the session's `repo_root`.
- Outdated marking: `store.mark_outdated(session_id, lambda t: gitread.lines_changed(repo, prev_tree, new_tree, t.path, t.start_line, t.end_line))`
  against the previous snapshot's tree. Skip it on the first snapshot.
- Liveness: `mark_process_seen(process_id, session_ids, now)` on heartbeat and on every long-poll.

**Split into two cards (task sizing):**
- **4a, plugin side:** `events.py`, auth middleware, every `plugin` route above, `__main__.py`
  (`serve`/`token`/`install-unit`), the systemd unit, and the smoke step. Tests:
  `test_missing_or_wrong_token_401` (plugin route), `test_snapshot_marks_previous_threads_outdated`,
  `test_longpoll_returns_on_enqueue`, `test_longpoll_times_out_empty`, `test_ack_twice_is_noop`,
  `test_resumed_session_gets_queue_once`, `test_kanban_session_registration_rebinds_queue`,
  `test_token_file_mode_0600`.
- **4b, extension side:** every `ext` route and `GET /events`. Tests:
  `test_missing_or_wrong_token_401` (ext route, add a case), `test_review_sends_only_drafts`,
  `test_edit_sent_comment_409`, `test_ws_receives_review_requested`,
  `test_content_binary_placeholder`, `test_content_too_large_placeholder`,
  `test_review_requests_since_pages_with_after_id`.

`python -m hermes_review_broker serve` creates the data dir and token, then runs the app.
`token` prints the token. `install-unit` writes `~/.config/systemd/user/hermes-review-broker.service`
from the template. The unit has `Restart=on-failure` and `RestartSec=90` (longer than the Consomme
port-reuse window).

- [ ] **Step 1: Write failing tests** (`aiohttp_client` fixture, real `Store` on a temp file, fake
  router or kanban, temp git repo):
  - `test_missing_or_wrong_token_401` on one plugin route and one extension route.
  - `test_snapshot_marks_previous_threads_outdated`
  - `test_review_sends_only_drafts` (Review Focus 4): send-now comment A, keep draft B, submit a
    review. The review message contains B, not A, and A is delivered exactly once.
  - `test_longpoll_returns_on_enqueue`: start the long-poll, enqueue, and it returns in under 1 s.
  - `test_longpoll_times_out_empty`: with `wait=1` it returns `[]`.
  - `test_ack_twice_is_noop` and `test_resumed_session_gets_queue_once` (Review Focus 5).
  - `test_edit_sent_comment_409`
  - `test_ws_receives_review_requested`
  - `test_content_binary_placeholder`: returns `(binary file)`.
  - `test_token_file_mode_0600`: `serve` setup helper on a temp `HERMES_REVIEW_HOME`.
- [ ] **Step 2:** Run `uv run pytest tests/test_api.py -q`. Expect FAIL.
- [ ] **Step 3:** Implement `events.py` (an asyncio fan-out of queues), `api.py` and `__main__.py`.
  Kanban routing calls the subprocess runner in `run_in_executor`.
- [ ] **Step 4:** Run `uv run pytest -q` (the whole broker suite). Expect PASS.
- [ ] **Step 5:** Smoke test. `HERMES_REVIEW_HOME=$TMPDIR/rv uv run python -m hermes_review_broker serve`
  in the background, then from Windows:
  `powershell.exe -NoProfile -Command "(Invoke-WebRequest -UseBasicParsing http://127.0.0.1:47913/v1/tree -Headers @{Authorization='Bearer <token>'}).StatusCode"`.
  Expect `200`. Stop it by pid.
- [ ] **Step 6:** Commit: `feat(broker): HTTP/WebSocket API, long-poll deliveries, systemd unit`.

---

### Task 5: Plugin snapshots

**Files:** Create `plugin/vscode-review/snapshot.py`, `plugin/vscode-review/tests/test_snapshot.py`.

**Interfaces:**
- `repo_root(cwd: str) -> str | None`
- `head(repo) -> str`
- `take_snapshot(repo: str, session_id: str, seq: int, base: str, timeout: float = 20.0) -> SnapshotResult | None`
  - `SnapshotResult(tree, ref_commit, files: list[FileChange])`
  - `FileChange(status, path, old_path)`
  - Returns None on timeout and logs `snapshot skipped: timeout`.
- `effective_base(repo, base) -> tuple[str, bool]` returns `(merge-base(base, HEAD), moved)` when
  `base` is not an ancestor of HEAD (§8).

Algorithm: use a temp `GIT_INDEX_FILE` under `$TMPDIR`, then:
1. `git read-tree HEAD`
2. `git add -A`
3. `git write-tree`
4. `git commit-tree <tree> -p <base> -m "hermes-review <session> #<seq>"`
5. `git update-ref refs/hermes-review/<session>/<seq> <commit>`
6. `git diff --name-status -M <base> <tree>`

Remove the temp index in `finally`.

- [ ] **Step 1: Write failing tests** (temp repos):
  - `test_includes_untracked_and_respects_gitignore`
  - `test_real_index_and_head_untouched`: compare `git status --porcelain` and `rev-parse HEAD`
    before and after.
  - `test_ref_created_and_reachable`
  - `test_rename_reported_as_R`
  - `test_timeout_returns_none` (Review Focus 2): patch the subprocess runner to sleep past a 0.1 s
    timeout.
  - `test_base_moved_after_branch_switch`
  - `test_not_a_repo_returns_none`
- [ ] **Step 2:** Run `cd plugin/vscode-review && uv run --with pytest python -m pytest tests/test_snapshot.py -q`.
  Expect FAIL.
- [ ] **Step 3:** Implement `snapshot.py`.
- [ ] **Step 4:** Run the tests again. Expect PASS.
- [ ] **Step 5:** Commit: `feat(plugin): working-tree snapshots via a temp index and hidden refs`.

---

### Task 6: Plugin client, sessions and delivery

**Files:** Create `plugin/vscode-review/{client,session,delivery}.py` and
`tests/{test_client,test_delivery}.py`.

**Interfaces:**
- `BrokerClient(base_url, token, timeout=5)` with:
  - `register_session(info: dict) -> str`
  - `heartbeat(process_id, session_ids)`
  - `post_snapshot(session_id, payload) -> dict`
  - `poll(process_id, wait=25) -> list[dict]`
  - `ack(delivery_id, ok, reason, how)`
  - `threads(session_id, status) -> list[dict]`
  - `reply(thread_id, body, resolve) -> dict`

  Every method raises `BrokerUnavailable` on a connection error, timeout or 5xx. Nothing else
  escapes.
- `load_token(home: Path) -> str | None` reads `<home>/token`.
Ground truth: `docs/superpowers/notes/surface-probe.md`. Read it first.

- `SessionInfo.from_hook(ctx, hook_kwargs) -> SessionInfo` with fields `session_id`
  (`hook_kwargs["session_id"]`), `session_key` (`gateway.session_context.bound_session_key()`, or
  `""` in a worker or on import failure), `kind` (`kanban` when `hook_kwargs["platform"] == "kanban"`
  or `HERMES_KANBAN_TASK` is set; otherwise `hook_kwargs["platform"]` when it is
  `cli`/`tui`/`desktop`, else `desktop`), `profile` (`HERMES_PROFILE` env or `default`), `cwd`
  (`ctx.session_cwd()`), `repo_root`, `task_id`/`board` (`HERMES_KANBAN_TASK` /
  `HERMES_KANBAN_BOARD`), and `running: bool`.
- `PendingBox` is a thread-safe per-session store of delivery texts awaiting a mid-turn carrier:
  `put(session_id, delivery_id, text)`,
  `take(session_id) -> list[tuple[delivery_id, text]]` (removes them).
- `DeliveryLoop(client, process_id, sessions: Callable[[], dict[str, SessionInfo]], box: PendingBox, inject_idle: Callable[[SessionInfo, str], bool], clock=time)`
  has `start()` and `stop()`. It runs on a daemon thread and polls. It skips any delivery id it has
  already seen (an LRU of 1000). It then decides on the session's state when the delivery arrives:
  - `running` → `box.put(...)`. The ack is sent later by whoever carries it (below).
  - idle and `session_key` set → `inject_idle(info, text)`. On True, ack `ok, how="next-turn"`. On
    False, ack `not ok, reason="inject refused"`.
  - idle and no `session_key` (a worker between turns, which shouldn't happen) → `box.put`, so it
    rides the next tool result.
  Backoff is 1, 2, 4 … 60 s while the broker is unavailable.
- `carry_mid_turn(box, client, session_id, result: str) -> str`: if the box holds deliveries for
  the session, return `result + "\n\n" + "\n\n".join(texts)` and ack each one `ok, how="steer"`.
  Otherwise return `result` unchanged, and return `None` from the hook so other plugins' transforms
  still win.
- `flush_at_turn_end(box, client, info, inject_idle)`: when a turn ends with deliveries still boxed
  (no tool call came after they arrived), inject them as one message if `session_key` is set (ack
  `how="next-turn"`). Otherwise keep them boxed for the next turn.
- `inject_idle(info, text)` calls `ctx.inject_message(text, session_key=info.session_key)` and
  returns its bool. It needs `plugins.entries.vscode-review.allow_gateway_injection: true`.

- [ ] **Step 1: Write failing tests** with a fake broker (`http.server` on an ephemeral port in a
  thread):
  - `test_client_raises_broker_unavailable_on_refused` (Review Focus 1)
  - `test_client_raises_on_500`
  - `test_loop_dedupes_redelivered_id` (Review Focus 5): the fake returns the same delivery twice,
    and inject is called once.
  - `test_loop_acks_failure_reason_when_inject_false`
  - `test_running_session_boxes_then_steers`: a delivery for a `running` session is boxed, not
    injected. `carry_mid_turn` appends it to the tool result and acks `how="steer"`. A second call
    returns the result unchanged.
  - `test_turn_end_flush_injects_leftovers`: boxed delivery plus a session with a key, then
    `flush_at_turn_end` gives one inject and an ack with `how="next-turn"`.
  - `test_worker_without_key_keeps_box`: no key gives no inject, and the delivery stays boxed.
  - `test_loop_backs_off_when_unavailable`: inject a clock, assert the sleep sequence starts 1, 2, 4.
  - `test_session_info_kanban_from_env`: `HERMES_KANBAN_TASK=t_1` gives `kind == "kanban"` and
    `task_id == "t_1"`.
- [ ] **Step 2:** Run `uv run --with pytest python -m pytest tests/test_client.py tests/test_delivery.py -q`. Expect FAIL.
- [ ] **Step 3:** Implement the three modules with `urllib.request` and `json` only.
- [ ] **Step 4:** Run the tests again. Expect PASS.
- [ ] **Step 5:** Commit: `feat(plugin): broker client, session identity, delivery loop`.

---

### Task 7: Plugin tools and wiring

**Files:** Create `plugin/vscode-review/{plugin.yaml,__init__.py,tools.py}` and `tests/test_tools.py`.

**Interfaces:**
- `plugin.yaml`: `manifest_version: 1`, `name: vscode-review`, `provides_tools`
  `[review_request, review_reply, review_threads]`, config `code_path` (string, default above),
  `broker_url` (default `http://127.0.0.1:47913`).
- `register(ctx)`:
  - hooks (per `docs/superpowers/notes/surface-probe.md`):
    - `on_session_start`: register the session (only when the cwd is in a git repo), record the base
      the first time, and set `running = True`. It fires every turn, so registration is an
      idempotent upsert.
    - `pre_llm_call`: set `running = True`, return None.
    - `transform_tool_result`: `carry_mid_turn` for `session_id`.
    - `post_llm_call`: set `running = False`, snapshot if the tree changed since the last snapshot
      and post it, then `flush_at_turn_end`.
    - **Not** `on_session_end` (it fires every turn) and not `on_session_open` (wrong cwd).
    - The heartbeat covers every session seen in the last 24 h in this process.
  - Starts one `DeliveryLoop` per process, lazily, on the first registered session.
  - Registers the tools under toolset `vscode-review`.
- Tool handlers return JSON strings `{"success": bool, ...}`:
  - `review_request(note: str = "", paths: list[str] | None = None)` snapshots with
    `review_requested=True`, runs `[code_path, repo_root]` (non-blocking `Popen`, output discarded),
    and returns `{success, snapshot_seq, files}`.
  - `review_reply(thread_id: str, body: str, resolve: bool = False)` returns
    `{success, thread_status}`.
  - `review_threads(status: str = "open")` returns `{success, threads: [...]}`.
- Tool descriptions tell the model:
  - call `review_request` when the work is ready for the user or they ask to see the diff;
  - reply on every thread in an incoming review;
  - resolve only what it changed.

- [ ] **Step 1: Write failing tests** with a fake `ctx` that records `register_hook`, `register_tool`
  and `inject_message` calls, plus the fake broker from Task 6:
  - `test_register_wires_hooks_and_tools`: exactly `on_session_start`, `pre_llm_call`,
    `transform_tool_result`, `post_llm_call`, and the 3 tools.
  - `test_session_outside_git_is_ignored`: no broker call.
  - `test_transform_tool_result_returns_none_when_nothing_boxed`
  - `test_post_llm_call_skips_unchanged_tree`: two calls with no edit give one snapshot posted.
  - `test_post_llm_call_broker_down_does_not_raise` (Review Focus 1)
  - `test_review_request_launches_code_with_repo_root`: patch `subprocess.Popen` and assert the argv.
  - `test_review_request_broker_down_returns_error_json`
  - `test_review_reply_passes_resolve`
- [ ] **Step 2:** Run `uv run --with pytest python -m pytest tests -q`. Expect FAIL for the new tests.
- [ ] **Step 3:** Implement `tools.py`, `__init__.py` and `plugin.yaml`.
- [ ] **Step 4:** Run `uv run --with pytest python -m pytest tests -q`. Expect all plugin tests to PASS.
- [ ] **Step 5:** Commit: `feat(plugin): review tools and hook wiring`.

---

### Task 8: Extension core (API client, paths, connect)

**Files:** Create `extension/{package.json,tsconfig.json,esbuild.mjs}`,
`extension/src/{api,paths,connect,extension}.ts`, `extension/test/{api,paths}.test.ts`.

**Interfaces:**
- `package.json`:
  - `engines.vscode ^1.95.0`, `main: dist/extension.js`, `activationEvents: ["onStartupFinished"]`
  - view container `hermesReviews` with view `hermesReviews.sessions`
  - commands `hermesReview.connect`, `hermesReview.refresh`, `hermesReview.submitReview`,
    `hermesReview.sendNow`, `hermesReview.deleteComment`, `hermesReview.openLiveFile`
  - setting `hermesReview.brokerUrl` (default `http://127.0.0.1:47913`)
- `wslPathFor(folder: vscode.Uri): string | null` maps a UNC path to a WSL path, mirroring the
  broker's `unc_to_wsl`.
- `class BrokerApi(baseUrl, token)` has typed methods for every extension route in Task 4, plus
  `events(onEvent, folders): Disposable`, a WebSocket with reconnect and backoff 1–30 s that sends
  `hello` on open.
- `connect(context)` tries reading `\\wsl.localhost\<distro>\home\<user>\.hermes\plugin-data\vscode-review\token`
  for the first WSL workspace folder's distro and user. Otherwise it shows an input box for a paste.
  It stores the token in `context.secrets` under `hermesReview.token`.

- [ ] **Step 1: Write failing vitest tests:**
  - `paths.test.ts`: the same cases as the broker's `test_unc_variants`.
  - `api.test.ts`: against a stub `fetch`, every request carries `Authorization: Bearer <t>`, a 401
    throws `NotConnectedError`, and `submitReview` posts `{verdict, summary}` to
    `/v1/sessions/S1/reviews`.
- [ ] **Step 2:** Run `cd extension && npm test`. Expect FAIL.
- [ ] **Step 3:** Implement the modules. `extension.ts` only wires the connect command and the API
  for now.
- [ ] **Step 4:** Run `npm test && npm run build`. Expect PASS, with `dist/extension.js` built.
- [ ] **Step 5:** Commit: `feat(extension): broker API client, WSL path mapping, connect command`.

---

### Task 9: Sidebar, snapshot diffs, open on request

**Files:** Create `extension/src/{tree,snapfs,opener}.ts`, `extension/test/snapfs.test.ts`. Modify
`extension/src/extension.ts`.

**Interfaces:**
- `snapUri(snapshotId, side: "base"|"snapshot", path): vscode.Uri` with scheme `hermes-snap`, and
  `parseSnapUri(uri)` as its inverse. The path is kept URI-encoded, so spaces and `#` survive.
- `SnapshotContentProvider` implements `TextDocumentContentProvider` through
  `BrokerApi.content(...)`.
- `SessionsTree` implements `TreeDataProvider`: Repo → Session → Snapshot → File, per spec §5.3.
  - Session labels carry a surface badge and liveness.
  - Snapshot labels are `#seq`, plus `★` when review was requested, plus `⚠ another session changed this tree (<other title>)`
    when `overlap_with` is non-empty, plus `base moved` when set.
  - A file click runs `vscode.diff(snapUri(base), snapUri(snapshot), "<path> (#<seq>)")`.
- `openReviewRequest(api, event)` runs when a `review.requested` event's `repo_root` is inside one
  of this window's folders (via `wslPathFor`). It opens the diffs of `paths` if given, otherwise all
  changed files (at most 10, then a toast says `+N more in Hermes Reviews`). On activation it also
  opens any pending request for its folders from the last 10 minutes.

- [ ] **Step 1: Write failing tests:** `snapfs.test.ts` checks the round trip
  `parseSnapUri(snapUri(...))` for a path with spaces, `#` and unicode.
- [ ] **Step 2:** Run `npm test`. Expect FAIL.
- [ ] **Step 3:** Implement and wire into `extension.ts`. Refresh the tree on `snapshot.created`
  and `session.updated` events.
- [ ] **Step 4:** Run `npm test && npm run build`. Expect PASS.
- [ ] **Step 5:** Commit: `feat(extension): Hermes Reviews sidebar, snapshot diffs, open on review request`.

---

### Task 10: Comments

**Files:** Create `extension/src/comments.ts`, `extension/test/comments.test.ts`. Modify
`extension/package.json` (menus for `comments/comment/title` and `comments/commentThread/context`)
and `extension/src/extension.ts`.

**Interfaces:**
- One `CommentController('hermesReview', 'Hermes Review')`. Its `commentingRangeProvider` allows
  any line of a `hermes-snap` document.
- Creating a comment calls `POST /v1/threads` with the selection range, `anchor_text` (the selected
  lines) and 3 lines of context each side. The comment shows label `Pending`.
- Comment context actions are `Send now` and `Delete`, on drafts only.
- `Submit review` asks for a verdict with QuickPick, offering exactly `Changes requested` and
  `Looks good`, then an optional summary with InputBox, then calls `/reviews` for the session that
  owns the active snapshot.
- On `thread.updated` and `delivery.updated` events, threads are re-rendered:
  - Hermes comments use the author name `Hermes`.
  - Resolved threads get `CommentThreadState.Resolved` and are collapsed.
  - An outdated thread's label is `Outdated`.
  - Each the user comment's label is its delivery state, exactly `Pending`, `Queued`, `Delivered`,
    `Delivered (mid-turn)`, `Delivered (new turn)`, or `Undelivered: <reason>`.
- Pure function `labelFor(comment): string`, unit-tested.

- [ ] **Step 1: Write failing tests:** `comments.test.ts` table-tests `labelFor` for each state,
  including `how == "steer"`, `how == "next-turn"` and an undelivered reason.
- [ ] **Step 2:** Run `npm test`. Expect FAIL.
- [ ] **Step 3:** Implement and wire.
- [ ] **Step 4:** Run `npm test && npm run build`. Expect PASS.
- [ ] **Step 5:** Commit: `feat(extension): line comments with drafts, send now, submit review, replies`.

---

### Task 11: Install and end-to-end check

**Files:** Create `README.md` (install steps and the troubleshooting lines below) and
`scripts/install.sh`. The script runs:
1. `uv sync` in `broker/`
2. `python -m hermes_review_broker install-unit`
3. `systemctl --user daemon-reload && systemctl --user enable --now hermes-review-broker`
4. `ln -sfn <repo>/plugin/vscode-review ~/.hermes/plugins/vscode-review`
5. `hermes plugins enable vscode-review` for each profile in `$HERMES_REVIEW_PROFILES`
   (default `default assistant`), with `HERMES_HOME` set per profile
6. `hermes config set plugins.entries.vscode-review.allow_gateway_injection true` (required, see
   the probe notes)
7. `cd extension && npm ci && npx vsce package -o dist/hermes-review.vsix`
8. `"$CODE" --install-extension dist/hermes-review.vsix`

- [ ] **Step 1:** Run `scripts/install.sh`, then restart the Hermes desktop app and the gateway
  (`hermes gateway restart`).
- [ ] **Step 2:** Run the manual E2E in a scratch git repo. Record each result in
  `docs/superpowers/notes/e2e.md`.
  1. Desktop session edits a file with `sed` through the terminal tool, then calls `review_request`.
     VS Code opens the diff, and the `sed` change shows.
  2. Leave 2 draft comments, then Submit review as Changes requested. The session receives one
     message in the §7.2 format, Hermes replies on both threads and resolves one, and VS Code shows
     the replies and the resolved state.
  3. Send now on a third comment while Hermes is mid-turn (running a long `sleep 60` in the
     terminal). The comment arrives appended to that tool's result, and the label reads
     `Delivered (mid-turn)`.
  4. The same flow in a classic CLI session and a TUI session. While idle, Send now starts a new
     turn and the label reads `Delivered (new turn)`.
  5. A kanban card in `review` gets Changes requested and goes back to ready with the review as its
     reason. A `done` card gets a follow-up card whose parent is the original.
  6. Two sessions edit the same file in one tree. The sidebar shows the ⚠ overlap flag.
  7. `systemctl --user stop hermes-review-broker`, then run a desktop turn. It completes normally,
     and `review_request` returns the error JSON.
- [ ] **Step 3:** Commit the README, the script and the notes: `docs: install and end-to-end results`.

---

## Self-review notes

- **Spec coverage:**

  | Spec | Task |
  |---|---|
  | G1 | 0, 6, 11 |
  | G2 | 5 |
  | G3 | 4, 10 |
  | G4 | 4, 7, 10 |
  | G5 | 3 |
  | A1 (delivery states) | 3, 4, 10 |
  | A2 (opens only on request) | 9 |
  | A3 (anchoring) | 1, 3 |
  | A4 (token) | 4, 8 |
  | §6 overlap | 1, 9 |
  | §8 base moved | 5, 9 |
  | §8 hidden sessions | 1 |

