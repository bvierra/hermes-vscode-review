/**
 * Activation: the broker client, the sidebar, the diffs and the events.
 *
 * The window keeps one event socket open while it has a token. Tree-shaped
 * events refresh the sidebar; a review request opens its diffs here and now.
 * What Hermes asked for while the window was closed is opened once at
 * activation, from the last ten minutes only.
 */

import * as vscode from "vscode";

import { BrokerApi, type BrokerEvent, type ReviewRequest } from "./api";
import { ReviewComments } from "./comments";
import { connect, storedToken } from "./connect";
import { doneMarkFor, DoneSessions, sessionsOfRepo, snapshotIdsOf } from "./donesessions";
import { DisplayNames, labelOf, nameKeyOf } from "./names";
import {
  DiffBudget,
  decideRequest,
  openPendingRequests,
  openReviewRequest,
  SeenLedger,
  type OpenDeps,
  type SeenStore,
} from "./opener";
import { liveFileTarget, repoPathFor } from "./paths";
import { SnapshotContentProvider } from "./snapfs";
import {
  diffFor,
  parseSnapUri,
  SNAP_SCHEME,
  type SnapUriParts,
} from "./snapuri";
import { SessionsTree, VIEW_ID } from "./tree";
import type { TreeNode } from "./treemodel";

/** The setting that says where the broker is. */
const BROKER_URL = "hermesReview.brokerUrl";
/** Setting: open a review request's diffs at once instead of listing them. */
const OPEN_DIFFS_ON_REQUEST = "hermesReview.openDiffsOnRequest";
const DEFAULT_BROKER_URL = "http://127.0.0.1:47913";

/** Where this window remembers the snapshots it has already opened. */
const SEEN_KEY = "hermesReview.openedSnapshots";
/** Sessions signed off with "Looks good", by the snapshot time they were done at. */
const DONE_KEY = "hermesReview.doneSessions";
/** Global state: the names the user gave repo and session rows. */
const NAMES_KEY = "hermesReview.rowNames";

/** The events that mean the sidebar is out of date. */
const TREE_EVENTS = new Set(["snapshot.created", "session.updated", "resync"]);

/**
 * The repo paths of this window's workspace folders, for the socket hello.
 *
 * A WSL share maps to its WSL path; a local folder (macOS, Linux, native
 * Windows, Remote-WSL) is its own normalized path.
 */
export function wslFolders(): string[] {
  const folders = vscode.workspace.workspaceFolders ?? [];
  return folders
    .map((folder) => repoPathFor(folder.uri))
    .filter((path): path is string => path !== null);
}

/**
 * A client for the configured broker, connecting first if need be.
 *
 * Returns `undefined` when there is no token: every caller treats that as
 * "not connected" rather than an error, because an unconnected window is a
 * normal state, not a failure.
 */
export async function brokerFor(
  context: vscode.ExtensionContext,
  options: { prompt?: boolean; onUnauthorized?: () => void } = {},
): Promise<BrokerApi | undefined> {
  let token = await storedToken(context);
  if (token === undefined && options.prompt) {
    token = await connect(context);
  }
  if (token === undefined) {
    return undefined;
  }
  const url = vscode.workspace
    .getConfiguration()
    .get<string>(BROKER_URL, DEFAULT_BROKER_URL);
  return new BrokerApi(url || DEFAULT_BROKER_URL, token, {
    onUnauthorized: () => options.onUnauthorized?.(),
  });
}

/**
 * The prompt a window shows when the broker will not take its token.
 *
 * Shown once: a stale token refuses every request and every reconnect, and
 * The user needs to be asked for a new one once, not once per refusal. A
 * successful Connect arms it again for the next time.
 */
export function tokenPrompt(deps: {
  show: (message: string, action: string) => Thenable<string | undefined>;
  connect: () => void;
}): { prompt: () => void; rearm: () => void } {
  let shown = false;
  return {
    prompt: () => {
      if (shown) {
        return;
      }
      shown = true;
      void Promise.resolve(
        deps.show(
          'Hermes Review: broker rejected the token. Run "Hermes Review: Connect".',
          "Connect",
        ),
      ).then((chosen) => {
        if (chosen === "Connect") {
          deps.connect();
        }
      });
    },
    rearm: () => {
      shown = false;
    },
  };
}

export function activate(context: vscode.ExtensionContext): void {
  const rejected = tokenPrompt({
    show: (message, action) =>
      vscode.window.showWarningMessage(message, action),
    connect: () => {
      void vscode.commands.executeCommand("hermesReview.connect");
    },
  });
  const brokerSource = (): Promise<BrokerApi | undefined> =>
    brokerFor(context, { onUnauthorized: rejected.prompt });

  // The snapshot documents: immutable, so VS Code caches them — which is why
  // the provider needs a way to say "that one was a placeholder, ask again".
  const snapChanged = new vscode.EventEmitter<vscode.Uri>();
  const snapshots = new SnapshotContentProvider(brokerSource, {
    changed: (parts) => snapChanged.fire(vscode.Uri.from(parts)),
  });
  context.subscriptions.push(
    snapChanged,
    vscode.workspace.registerTextDocumentContentProvider(SNAP_SCHEME, {
      onDidChange: snapChanged.event,
      provideTextDocumentContent: (uri) =>
        snapshots.provideTextDocumentContent(uri),
    }),
  );

  const done = new DoneSessions({
    get: () =>
      context.globalState.get<Record<string, number>>(DONE_KEY, {}),
    update: async (value) => {
      await context.globalState.update(DONE_KEY, value);
    },
  });
  const names = new DisplayNames({
    get: () => context.globalState.get<Record<string, string>>(NAMES_KEY, {}),
    update: async (value) => {
      await context.globalState.update(NAMES_KEY, value);
    },
  });
  const tree = new SessionsTree(brokerSource, done, names);
  context.subscriptions.push(
    tree,
    (treeView = vscode.window.createTreeView(VIEW_ID, { treeDataProvider: tree })),
  );
  sessionsTree = tree;

  const comments = new ReviewComments(brokerSource);
  context.subscriptions.push(comments);
  comments.onSessionDone = async (sessionId) => {
    const api = await brokerSource();
    if (api === undefined) {
      return;
    }
    const repos = await api.tree();
    const mark = doneMarkFor(repos, sessionId);
    if (mark !== undefined) {
      await done.mark(sessionId, mark);
    }
    await closeSnapshotTabs(snapshotIdsOf(repos, sessionId));
    tree.refresh();
  };

  /** The live socket, replaced whenever the window (re)connects. */
  let events: vscode.Disposable | undefined;
  /** Which Connect is the current one: an older one must not leave a socket. */
  let listening = 0;
  const listen = async (): Promise<void> => {
    const attempt = ++listening;
    events?.dispose();
    events = undefined;
    const api = await brokerSource();
    if (api === undefined || attempt !== listening) {
      return;
    }
    const handle = api.events(
      (event) => void onEvent(context, api, tree, comments, snapshots, event),
      wslFolders(),
      (state) => {
        // A socket that came back is the moment to re-read the placeholders;
        // one that is down or refused is the moment to stop trying.
        snapshots.noteState(state);
        if (state === "unauthorized") {
          // The socket has given up; asking for a token is the only way back.
          rejected.prompt();
        }
      },
    );
    if (attempt !== listening) {
      // A newer Connect started while this one was opening its socket.
      handle.dispose();
      return;
    }
    events = new vscode.Disposable(() => handle.dispose());
    await openPendingRequests(api, pendingDeps(context));
  };
  context.subscriptions.push(new vscode.Disposable(() => events?.dispose()));

  context.subscriptions.push(
    vscode.commands.registerCommand("hermesReview.connect", async () => {
      const token = await connect(context);
      if (token === undefined) {
        return;
      }
      const broker = await brokerFor(context);
      if (broker === undefined) {
        return;
      }
      // A new token deserves a fresh hearing: whatever the last one was
      // refused for, this one has not been refused yet.
      rejected.rearm();
      try {
        // The cheapest authenticated route there is: it proves the token
        // before the user finds out at their first click.
        await broker.tree();
        vscode.window.showInformationMessage(
          "Connected to the Hermes review broker.",
        );
      } catch (error) {
        vscode.window.showErrorMessage(
          `Could not reach the Hermes review broker: ${messageOf(error)}`,
        );
        return;
      }
      tree.refresh();
      // Anything that failed to load without a token can be read now.
      snapshots.retryFailed();
      await listen();
      // The comments were drawn (or not drawn) under the old token.
      await comments.onEvent({ type: "resync", data: null });
    }),
    vscode.commands.registerCommand("hermesReview.refresh", () => {
      tree.refresh();
    }),
    vscode.commands.registerCommand(
      "hermesReview.closeRow",
      async (node?: TreeNode) => {
        if (node?.kind === "session" && node.sessionId) {
          await comments.onSessionDone?.(node.sessionId);
          return;
        }
        if (node?.kind !== "repo" || !node.repoRoot) {
          return;
        }
        // A repo closes all of its sessions; it comes back with the first one
        // that takes a newer snapshot.
        const api = await brokerSource();
        if (api === undefined) {
          return;
        }
        const repos = await api.tree();
        const marks = sessionsOfRepo(repos, node.repoRoot);
        const snapshotIds = new Set<string>();
        for (const [sessionId, mark] of marks) {
          await done.mark(sessionId, mark);
          for (const id of snapshotIdsOf(repos, sessionId)) {
            snapshotIds.add(id);
          }
        }
        await closeSnapshotTabs(snapshotIds);
        tree.refresh();
      },
    ),
    vscode.commands.registerCommand(
      "hermesReview.renameRow",
      async (node?: TreeNode) => {
        const key = node === undefined ? undefined : nameKeyOf(node);
        if (node === undefined || key === undefined) {
          return;
        }
        const name = await vscode.window.showInputBox({
          title: node.kind === "repo" ? "Rename repository" : "Rename session",
          value: labelOf(node, names.all()),
          prompt: `Shown in Hermes Reviews only. Leave empty to go back to "${node.label}".`,
        });
        if (name === undefined) {
          return;
        }
        await names.set(key, name);
        tree.redraw();
      },
    ),
    vscode.commands.registerCommand(
      "hermesReview.openDiff",
      async (node: TreeNode) => {
        if (node?.file === undefined || node.snapshotId === undefined) {
          return;
        }
        const diff = diffFor(node.snapshotId, node.seq ?? 0, node.file);
        await openDiff(diff.left, diff.right, diff.title);
      },
    ),
    vscode.commands.registerCommand(
      "hermesReview.openLiveFile",
      // From a file row in the sidebar, from the title of a snapshot diff,
      // or from the palette with that diff in front of the user.
      (target?: unknown) => openLiveFile(target, comments),
    ),
    vscode.commands.registerCommand(
      "hermesReview.revealInOS",
      (target?: unknown) => revealLiveFile(target, comments, "revealFileInOS"),
    ),
    vscode.commands.registerCommand(
      "hermesReview.revealInExplorer",
      (target?: unknown) => revealLiveFile(target, comments, "revealInExplorer"),
    ),
    vscode.commands.registerCommand(
      "hermesReview.replyComment",
      (reply: vscode.CommentReply) => comments.reply(reply),
    ),
    vscode.commands.registerCommand(
      "hermesReview.sendNow",
      (comment: vscode.Comment) => comments.sendNow(comment),
    ),
    vscode.commands.registerCommand(
      "hermesReview.deleteComment",
      (comment: vscode.Comment) => comments.deleteComment(comment),
    ),
    vscode.commands.registerCommand(
      "hermesReview.discardUnsent",
      (comment: vscode.Comment) => comments.discardUnsent(comment),
    ),
    vscode.commands.registerCommand(
      "hermesReview.retryComment",
      (comment: vscode.Comment) => comments.retry(comment),
    ),
    vscode.commands.registerCommand(
      "hermesReview.resolveThread",
      (thread: vscode.CommentThread) => comments.resolve(thread),
    ),
    vscode.commands.registerCommand(
      "hermesReview.reopenThread",
      (thread: vscode.CommentThread) => comments.reopen(thread),
    ),
    vscode.commands.registerCommand(
      "hermesReview.submitReview",
      // From the sidebar this carries the session row; from the editor title
      // it carries the document's URI, which names no session, so the
      // snapshot on screen is asked for one instead.
      (node?: unknown) =>
        comments.submitReview(sessionIdOf(node), threadUriOf(node)),
    ),
  );

  void listen();
}

export function deactivate(): void {
  // Everything this extension owns is disposed through `subscriptions`.
}

/** What the broker pushed, and what this window does about it. */
async function onEvent(
  context: vscode.ExtensionContext,
  api: BrokerApi,
  tree: SessionsTree,
  comments: ReviewComments,
  snapshots: SnapshotContentProvider,
  event: BrokerEvent,
): Promise<void> {
  // The comments redraw themselves from the same events, and a failure there
  // must not stop the sidebar or a review request from being handled.
  try {
    await comments.onEvent(event);
  } catch (error) {
    console.warn("Hermes Review: could not redraw comments", error);
  }
  if (event.type === "snapshot.created") {
    // The whole snapshot record, which is where the sidebar learns the things
    // the tree route leaves out.
    tree.note(event.data);
  }
  if (TREE_EVENTS.has(event.type)) {
    tree.refresh();
  }
  if (event.type === "resync") {
    // Whatever the window missed, it may also have missed the broker being
    // there at all: anything showing a placeholder is worth another try.
    snapshots.retryFailed();
    // The window missed events, so a request may have gone with them.
    await openPendingRequests(api, pendingDeps(context));
    return;
  }
  if (event.type !== "review.requested") {
    return;
  }
  const request = event.data as ReviewRequest | undefined;
  if (!request || typeof request.snapshot_id !== "string") {
    return;
  }
  const deps = pendingDeps(context);
  // Decided before anything happens, because the record of what was opened is
  // shared by every window: a window that does not hold the repo must leave it
  // alone, or the window that does would never open the request.
  const decision = decideRequest(request, deps.folders, deps.ledger);
  // Claimed before opening, in one step the activation sweep cannot interleave
  // with: whoever claims it opens it, and only once.
  if (decision.remember && deps.ledger.claim(request.snapshot_id)) {
    await deps.ledger.persist();
  }
  if (decision.open) {
    await openReviewRequest(request, deps);
    // The budget is the window's, so the count of what was left out is said
    // here rather than inside the request.
    burst.flush(deps.showMessage);
  }
}

/**
 * The diffs this window may still open.
 *
 * One budget for the whole window, so an activation sweep and the live
 * requests that land in the same few seconds share the ten-diff cap instead
 * of each getting their own.
 */
const burst = new DiffBudget();

/**
 * What this window has opened, read once and shared from then on.
 *
 * The sweep and the live events claim from the same set, so a request landing
 * while the sweep waits on the broker is opened by exactly one of them.
 */
let ledger: SeenLedger | undefined;

function pendingDeps(
  context: vscode.ExtensionContext,
): OpenDeps & { seen: SeenStore; ledger: SeenLedger } {
  const seen = seenStore(context);
  ledger ??= new SeenLedger(seen);
  const openDiffs = vscode.workspace
    .getConfiguration()
    .get<boolean>(OPEN_DIFFS_ON_REQUEST, false);
  return {
    budget: burst,
    ledger,
    folders: wslFolders(),
    openDiff,
    ...(openDiffs ? {} : { revealSnapshot }),
    showMessage: (text: string) => {
      vscode.window.showInformationMessage(text);
    },
    seen: seenStore(context),
  };
}

/** The sidebar and its view, set on activation. */
let sessionsTree: SessionsTree | undefined;
let treeView: vscode.TreeView<TreeNode> | undefined;

/**
 * Show a review request's snapshot in the sidebar, expanded to its changed
 * files, without opening any of them: a diff opens when the reviewer picks a
 * file.
 */
async function revealSnapshot(request: ReviewRequest): Promise<void> {
  if (sessionsTree === undefined || treeView === undefined) {
    return;
  }
  await vscode.commands.executeCommand(`${VIEW_ID}.focus`);
  const node = await sessionsTree.findSnapshot(request.snapshot_id);
  if (node !== undefined) {
    await treeView.reveal(node, { select: true, focus: false, expand: true });
  }
  const count = (request.files ?? []).length;
  vscode.window.showInformationMessage(
    `Hermes asked for a review of snapshot #${request.seq}: ` +
      `${count} changed file${count === 1 ? "" : "s"} in Hermes Reviews.`,
  );
}

function seenStore(context: vscode.ExtensionContext): SeenStore {
  return {
    get: () => context.globalState.get<string[]>(SEEN_KEY, []),
    set: async (ids: string[]) => {
      await context.globalState.update(SEEN_KEY, ids);
    },
  };
}

async function openDiff(
  left: SnapUriParts,
  right: SnapUriParts,
  title: string,
): Promise<void> {
  await vscode.commands.executeCommand(
    "vscode.diff",
    vscode.Uri.from(left),
    vscode.Uri.from(right),
    title,
    { preview: false } satisfies vscode.TextDocumentShowOptions,
  );
}

/**
 * Open the file on disk behind a snapshot row or a snapshot diff.
 *
 * A snapshot is a frozen tree, so this is the only way across to the file as
 * it is right now. It opens in this window even when the repo belongs to
 * another one: The user asked for this file by name, where a review request is
 * only ever offered to the window that holds its repo.
 */
async function openLiveFile(
  target: unknown,
  comments: ReviewComments,
): Promise<void> {
  const uri = await liveFileUri(target, comments);
  if (uri === undefined) {
    return;
  }
  try {
    const document = await vscode.workspace.openTextDocument(uri);
    await vscode.window.showTextDocument(document, { preview: false });
  } catch (error) {
    vscode.window.showErrorMessage(
      `Hermes Review: could not open ${uri.fsPath}: ${messageOf(error)}`,
    );
  }
}

/**
 * Show the file on disk behind a snapshot row in the OS file manager
 * (Explorer, Finder) or in VS Code's own Explorer view, through VS Code's
 * built-in reveal commands.
 */
async function revealLiveFile(
  target: unknown,
  comments: ReviewComments,
  how: "revealFileInOS" | "revealInExplorer",
): Promise<void> {
  const uri = await liveFileUri(target, comments);
  if (uri === undefined) {
    return;
  }
  try {
    await vscode.commands.executeCommand(how, uri);
  } catch (error) {
    vscode.window.showErrorMessage(
      `Hermes Review: could not reveal ${uri.fsPath}: ${messageOf(error)}`,
    );
  }
}

/**
 * The real file behind a snapshot row or diff, as a URI this window can use.
 * Says why when there is none, and returns `undefined`.
 */
async function liveFileUri(
  target: unknown,
  comments: ReviewComments,
): Promise<vscode.Uri | undefined> {
  const live = await liveFileOf(target, comments);
  if (live === undefined) {
    vscode.window.showInformationMessage(
      "Hermes Review: open a snapshot diff, or pick a file under a snapshot, to reach the live file.",
    );
    return undefined;
  }
  const file = liveFileTarget(
    (vscode.workspace.workspaceFolders ?? []).map((folder) => folder.uri),
    live.repoRoot,
    live.path,
  );
  if (file === null) {
    vscode.window.showInformationMessage(
      `Hermes Review: no open folder can reach ${live.repoRoot}/${live.path}.`,
    );
    return undefined;
  }
  // A UNC path and a local path both go through Uri.file: the first is a
  // Windows share, the second this machine's own filesystem.
  return vscode.Uri.file(file.path);
}

/** The repo root and path a command argument names, if it names one. */
async function liveFileOf(
  target: unknown,
  comments: ReviewComments,
): Promise<{ repoRoot: string; path: string } | undefined> {
  if (target instanceof vscode.Uri) {
    return await comments.liveFileFor(target);
  }
  if (typeof target === "object" && target !== null) {
    const node = target as TreeNode;
    if (node.kind === "file" && node.file && node.repoRoot) {
      return { repoRoot: node.repoRoot, path: node.file.path };
    }
  }
  // The palette hands over nothing at all, so the diff on screen is the
  // document it must have meant.
  const active = vscode.window.activeTextEditor?.document.uri;
  if (active !== undefined && active.scheme === SNAP_SCHEME) {
    return await comments.liveFileFor(active);
  }
  return undefined;
}

/**
 * Close every tab showing one of these snapshots: a diff with either side on
 * one, or a single snapshot document. Tabs on anything else are left alone.
 */
async function closeSnapshotTabs(snapshotIds: ReadonlySet<string>): Promise<void> {
  if (snapshotIds.size === 0) {
    return;
  }
  const shows = (uri: vscode.Uri): boolean => {
    if (uri.scheme !== SNAP_SCHEME) {
      return false;
    }
    try {
      return snapshotIds.has(parseSnapUri(uri).snapshotId);
    } catch {
      return false;
    }
  };
  const tabs = vscode.window.tabGroups.all
    .flatMap((group) => group.tabs)
    .filter((tab) => {
      const input = tab.input;
      if (input instanceof vscode.TabInputTextDiff) {
        return shows(input.original) || shows(input.modified);
      }
      if (input instanceof vscode.TabInputText) {
        return shows(input.uri);
      }
      return false;
    });
  if (tabs.length > 0) {
    await vscode.window.tabGroups.close(tabs);
  }
}

/**
 * The document a comment thread sits on, when a thread's toolbar invoked the
 * command: VS Code hands over the `CommentThread`, whose `uri` says which
 * snapshot (and so which session) the click was about.
 */
function threadUriOf(node: unknown): string | undefined {
  if (typeof node !== "object" || node === null) {
    return undefined;
  }
  const uri = (node as { uri?: unknown }).uri;
  return uri instanceof vscode.Uri ? uri.toString() : undefined;
}

/** The session a command argument names, when it is a sidebar node. */
function sessionIdOf(node: unknown): string | undefined {
  if (typeof node !== "object" || node === null) {
    return undefined;
  }
  const sessionId = (node as TreeNode).sessionId;
  return typeof sessionId === "string" ? sessionId : undefined;
}

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}
