/**
 * Line comments on `hermes-snap:` diffs: drafts, Send now, Submit review,
 * and Hermes's replies.
 *
 * One `CommentController` serves every snapshot document this window opens.
 * A comment is a draft until something sends it — Send now sends one,
 * Submit review sends the lot with a verdict — and the label under it always
 * says where it has got to.
 *
 * The deciding lives elsewhere: `commentmodel` says what a comment reads as,
 * and `commentsync` runs the redraw loop against a view. This file is the
 * `vscode` dress for both — it draws threads, it collects the user's text, and
 * it turns a refusal into a sentence instead of a stack trace.
 */

import * as vscode from "vscode";

import {
  NotConnectedError,
  type BrokerApi,
  type BrokerEvent,
  type Comment,
  type Thread,
} from "./api";
import {
  VERDICT_CHOICES,
  authorNameFor,
  isCommentablePath,
  newThreadFor,
  retryTargetFor,
  selectionLines,
  verdictFor,
  type DeliveryFacts,
  type DocumentRef,
  type SnapshotFacts,
} from "./commentmodel";
import {
  CommentSync,
  InFlight,
  adviceFor,
  type DrawnComment,
  type DrawnThread,
} from "./commentsync";
import { SNAP_SCHEME, parseSnapUri } from "./snapuri";

/** How a window gets at its broker, or `undefined` when it has no token. */
export type BrokerSource = () => Promise<BrokerApi | undefined>;

/** A comment as VS Code draws it, still carrying the record it came from. */
class ReviewComment implements vscode.Comment {
  readonly author: vscode.CommentAuthorInformation;
  readonly mode = vscode.CommentMode.Preview;
  body: string | vscode.MarkdownString;
  label: string;
  contextValue: string;

  constructor(drawn: DrawnComment) {
    this.record = drawn.record;
    this.author = { name: authorNameFor(drawn.record.author) };
    this.body = new vscode.MarkdownString(drawn.record.body);
    this.label = drawn.label;
    this.contextValue = drawn.context;
  }

  readonly record: Comment;
}

/** Which held text an action on an unsent comment is about. */
interface PendingHandle {
  readonly threadId: string;
  readonly draftId: string;
}

/**
 * Text the broker would not take, left in front of the user.
 *
 * It is not a draft — the broker never heard of it — so the only thing that
 * can be run on it is Discard; it is there so that a refusal costs them the
 * send, not the words.
 *
 * A refusal on a thread the broker never heard of has no handle, because the
 * sync loop is not holding it: it sits on VS Code's own temporary thread and
 * goes when that thread does, so there is nothing for Discard to delete and
 * the menu is not offered on it.
 */
class UnsentComment implements vscode.Comment {
  readonly author: vscode.CommentAuthorInformation = { name: authorNameFor("reviewer") };
  readonly mode = vscode.CommentMode.Preview;
  readonly body: vscode.MarkdownString;
  readonly label = "Not sent";
  readonly contextValue: string;
  readonly handle: PendingHandle | undefined;

  constructor(text: string, handle?: PendingHandle) {
    this.body = new vscode.MarkdownString(text);
    this.handle = handle;
    this.contextValue = handle === undefined ? "unsent-local" : "unsent";
  }
}

export class ReviewComments {
  private readonly controller: vscode.CommentController;
  private readonly subscriptions: vscode.Disposable[] = [];
  private readonly sync: CommentSync;

  /** One send, retry, delete or review at a time, per comment or session. */
  private readonly inFlight = new InFlight();

  /** Called once a "Looks good" review for a session has been accepted. */
  onSessionDone?: (sessionId: string) => Promise<void>;

  /** Threads currently drawn, by broker thread id. */
  private readonly drawn = new Map<
    string,
    { ui: vscode.CommentThread; record: Thread }
  >();

  constructor(private readonly broker: BrokerSource) {
    this.controller = vscode.comments.createCommentController(
      "hermesReview",
      "Hermes Review",
    );
    this.sync = new CommentSync({
      view: {
        create: (drawn) => this.createThread(drawn),
        update: (drawn) => this.updateThread(drawn),
        dispose: (threadId) => this.disposeThread(threadId),
      },
      tree: async () => {
        const api = await this.broker();
        return api === undefined ? [] : await api.tree();
      },
      threads: async (sessionId) => {
        const api = await this.broker();
        return api === undefined ? [] : await api.threads(sessionId, "all");
      },
      onFetchError: (error) => {
        if (!(error instanceof NotConnectedError)) {
          console.warn("Hermes Review: could not load comments", error);
        }
      },
    });
    this.controller.commentingRangeProvider = {
      provideCommentingRanges: (document) => this.rangesFor(document),
    };
    this.subscriptions.push(
      this.controller,
      vscode.workspace.onDidOpenTextDocument((document) => {
        void this.track(document.uri);
      }),
      vscode.window.onDidChangeVisibleTextEditors((editors) => {
        for (const editor of editors) {
          void this.track(editor.document.uri);
        }
      }),
      vscode.workspace.onDidCloseTextDocument((document) => {
        this.sync.forget(document.uri.toString());
      }),
    );
    for (const editor of vscode.window.visibleTextEditors) {
      void this.track(editor.document.uri);
    }
  }

  // ---- What the broker says changed --------------------------------------

  /** Fold an event into what is on screen. */
  async onEvent(event: BrokerEvent): Promise<void> {
    await this.sync.onEvent(event);
  }

  /** Draw the threads of every snapshot document this window has open. */
  async redrawAll(): Promise<void> {
    await this.sync.redrawAll();
  }

  // ---- The threads on screen ---------------------------------------------

  private createThread(drawn: DrawnThread): void {
    const ui = this.controller.createCommentThread(
      vscode.Uri.parse(drawn.uri),
      rangeOf(drawn.record),
      commentsOf(drawn),
    );
    this.drawn.set(drawn.record.id, { ui, record: drawn.record });
    dress(ui, drawn);
  }

  private updateThread(drawn: DrawnThread): void {
    const held = this.drawn.get(drawn.record.id);
    if (held === undefined) {
      return;
    }
    held.record = drawn.record;
    held.ui.range = rangeOf(drawn.record);
    held.ui.comments = commentsOf(drawn);
    dress(held.ui, drawn);
  }

  private disposeThread(threadId: string): void {
    const held = this.drawn.get(threadId);
    if (held === undefined) {
      return;
    }
    held.ui.dispose();
    this.drawn.delete(threadId);
  }

  // ---- the user's actions ---------------------------------------------------

  /** A new thread on a selection, or another draft on a thread. */
  async reply(reply: vscode.CommentReply): Promise<void> {
    const body = reply.text.trim();
    if (body === "") {
      return;
    }
    const existing = this.recordOf(reply.thread);
    const outcome = await this.sync.submitComment(
      body,
      async () => {
        const api = await this.broker();
        if (api === undefined) {
          throw new NotConnectedError();
        }
        if (existing !== undefined) {
          await api.addComment(existing.id, body);
          return { session_id: existing.session_id };
        }
        const uri = reply.thread.uri;
        const ref = refFor(uri);
        if (ref === undefined) {
          throw new Error("this document is not a Hermes snapshot");
        }
        const document = await vscode.workspace.openTextDocument(uri);
        const lines = document.getText().split(/\r?\n/);
        return await api.createThread(
          newThreadFor(ref, lines, selectionLines(reply.thread.range), body),
        );
      },
      existing?.id,
    );
    if (outcome.kind === "keep-pending") {
      if (existing === undefined) {
        // This thread is VS Code's own, made for the draft box and known to
        // nobody else, so the words go straight back on it; a reply to a
        // thread the broker knows is redrawn with them by the sync loop.
        reply.thread.comments = [
          ...reply.thread.comments,
          new UnsentComment(outcome.text),
        ];
      }
      this.say(outcome.error);
      return;
    }
    if (existing === undefined) {
      // VS Code made this thread for the draft input; the real one is
      // drawn from the broker's record, so this one goes away.
      reply.thread.dispose();
    }
  }

  /** Send one draft on its own, without waiting for a whole review. */
  async sendNow(comment: vscode.Comment): Promise<void> {
    const record = recordOf(comment);
    if (record === undefined) {
      return;
    }
    await this.inFlight.run(`comment:${record.id}`, async () => {
      await this.guard(async (api) => {
        await api.sendNow(record.id);
        this.sync.invalidateThreads(undefined);
        await this.redrawAll();
      });
    });
  }

  /** Try a delivery that failed, by its id when we still know it. */
  async retry(comment: vscode.Comment): Promise<void> {
    const record = recordOf(comment);
    if (record === undefined) {
      return;
    }
    const target = retryTargetFor(record, this.deliveryOf(record.id));
    await this.inFlight.run(`comment:${record.id}`, async () => {
      await this.guard(async (api) => {
        if (target.kind === "delivery") {
          await api.retryDelivery(target.deliveryId);
        } else {
          // The broker requeues the comment's existing undelivered delivery
          // rather than making a second one, so this cannot double-send.
          await api.sendNow(target.commentId);
        }
        this.sync.invalidateThreads(undefined);
        await this.redrawAll();
      });
    });
  }

  /** Give up on text the broker refused, and take it off the thread. */
  async discardUnsent(comment: vscode.Comment): Promise<void> {
    const handle = comment instanceof UnsentComment ? comment.handle : undefined;
    if (handle === undefined) {
      return;
    }
    await this.sync.discardPending(handle.threadId, handle.draftId);
  }

  async deleteComment(comment: vscode.Comment): Promise<void> {
    const record = recordOf(comment);
    if (record === undefined) {
      return;
    }
    await this.inFlight.run(`comment:${record.id}`, async () => {
      await this.guard(async (api) => {
        await api.deleteComment(record.id);
        this.sync.invalidateThreads(undefined);
        await this.redrawAll();
      });
    });
  }

  async resolve(thread: vscode.CommentThread): Promise<void> {
    await this.setResolved(thread, true);
  }

  async reopen(thread: vscode.CommentThread): Promise<void> {
    await this.setResolved(thread, false);
  }

  private async setResolved(
    thread: vscode.CommentThread,
    resolved: boolean,
  ): Promise<void> {
    const record = this.recordOf(thread);
    if (record === undefined) {
      return;
    }
    await this.guard(async (api) => {
      if (resolved) {
        await api.resolveThread(record.id);
      } else {
        await api.reopenThread(record.id);
      }
      this.sync.invalidateThreads(record.session_id);
      await this.redrawAll();
    });
  }

  /**
   * Submit every unsent comment in a session as one review.
   *
   * The session is the one that owns the snapshot on screen, unless the
   * sidebar named one, which it does when the user submits from a session row.
   */
  async submitReview(sessionId?: string, threadUri?: string): Promise<void> {
    const owner =
      sessionId ??
      (threadUri !== undefined ? await this.sync.sessionOf([threadUri]) : undefined) ??
      (await this.activeSession());
    if (owner === undefined) {
      vscode.window.showInformationMessage(
        "Hermes Review: open a snapshot diff, or pick a session in the sidebar, to submit a review.",
      );
      return;
    }
    const choice = await vscode.window.showQuickPick([...VERDICT_CHOICES], {
      placeHolder: "Verdict",
    });
    const verdict = verdictFor(choice);
    if (verdict === undefined) {
      return;
    }
    const summary = await vscode.window.showInputBox({
      prompt: "Summary (optional)",
      placeHolder: "What should Hermes know about this review?",
    });
    if (summary === undefined) {
      // Escape in the summary box cancels the review, rather than sending
      // one the user only half asked for.
      return;
    }
    await this.inFlight.run(`session:${owner}`, async () => {
      await this.guard(async (api) => {
        await api.submitReview(owner, verdict, summary.trim() || null);
        this.sync.invalidateThreads(owner);
        await this.redrawAll();
        vscode.window.showInformationMessage("Hermes Review: review submitted.");
        if (verdict === "looks_good") {
          // Signed off: the session's tabs close and the sidebar lets it go,
          // until Hermes takes a newer snapshot for it.
          await this.onSessionDone?.(owner);
        }
      });
    });
  }

  dispose(): void {
    this.sync.clear();
    for (const subscription of this.subscriptions.splice(0)) {
      subscription.dispose();
    }
  }

  // ---- Plumbing ----------------------------------------------------------

  private async track(uri: vscode.Uri): Promise<void> {
    const ref = refFor(uri);
    if (ref === undefined) {
      return;
    }
    await this.sync.track(uri.toString(), ref);
  }

  /**
   * The real file behind a snapshot document: its repo root and its path.
   *
   * A `hermes-snap` URI names only the snapshot, so the repo it was taken in
   * comes from the sidebar tree — which is also the only thing that knows a
   * snapshot this window has never fetched.
   */
  async liveFileFor(
    uri: vscode.Uri,
  ): Promise<{ repoRoot: string; path: string } | undefined> {
    const ref = refFor(uri);
    if (ref === undefined || ref.side === "none") {
      return undefined;
    }
    let facts: SnapshotFacts | undefined;
    try {
      facts = await this.sync.factsFor(ref.snapshotId);
    } catch {
      return undefined;
    }
    if (!facts?.repoRoot) {
      return undefined;
    }
    return { repoRoot: facts.repoRoot, path: ref.path };
  }

  /** The session behind the snapshot the active editor is showing. */
  private async activeSession(): Promise<string | undefined> {
    const uris: string[] = [];
    for (const editor of [
      vscode.window.activeTextEditor,
      ...vscode.window.visibleTextEditors,
    ]) {
      if (editor !== undefined) {
        uris.push(editor.document.uri.toString());
      }
    }
    return await this.sync.sessionOf(uris);
  }

  /**
   * The lines a document may be commented on.
   *
   * Nothing is offered on a file the snapshot does not list: the broker
   * refuses a thread there with a 400, and an offer that always fails is
   * worse than no offer.
   */
  private async rangesFor(
    document: vscode.TextDocument,
  ): Promise<vscode.Range[]> {
    const ref = refFor(document.uri);
    if (ref === undefined || ref.side === "none" || document.lineCount === 0) {
      return [];
    }
    let facts: SnapshotFacts | undefined;
    try {
      facts = await this.sync.factsFor(ref.snapshotId);
    } catch {
      return [];
    }
    if (!isCommentablePath(facts?.paths, ref.path)) {
      return [];
    }
    return [new vscode.Range(0, 0, Math.max(0, document.lineCount - 1), 0)];
  }

  private recordOf(thread: vscode.CommentThread): Thread | undefined {
    for (const held of this.drawn.values()) {
      if (held.ui === thread) {
        return held.record;
      }
    }
    return undefined;
  }

  private deliveryOf(commentId: string): DeliveryFacts | undefined {
    return this.sync.deliveryOf(commentId);
  }

  /**
   * Run something against the broker, turning its refusals into sentences.
   *
   * A 400 or a 409 is the broker saying no for a reason the user can act on —
   * the lines moved, the comment is already sent, there is nothing to send —
   * so it is shown as information, never as an exception.
   */
  private async guard(
    work: (api: BrokerApi) => Promise<void>,
  ): Promise<void> {
    try {
      const api = await this.broker();
      if (api === undefined) {
        throw new NotConnectedError();
      }
      await work(api);
    } catch (error) {
      this.say(error);
    }
  }

  /** Put a failure in front of the user, in the words every action uses. */
  private say(error: unknown): void {
    const advice = adviceFor(error);
    const sentence = `Hermes Review: ${advice.text}`;
    if (advice.kind === "info") {
      vscode.window.showInformationMessage(sentence);
    } else {
      vscode.window.showErrorMessage(sentence);
    }
  }
}

/** Where a thread sits in its document, in VS Code's 0-based lines. */
function rangeOf(record: Thread): vscode.Range {
  return new vscode.Range(
    Math.max(0, record.start_line - 1),
    0,
    Math.max(0, record.end_line - 1),
    0,
  );
}

function commentsOf(drawn: DrawnThread): vscode.Comment[] {
  return [
    ...drawn.comments.map((comment) => new ReviewComment(comment)),
    // Text the broker would not take is in no record, so every redraw has to
    // put it back or it goes with the thread it was rebuilt from.
    ...drawn.pending.map(
      (held) =>
        new UnsentComment(held.text, {
          threadId: drawn.record.id,
          draftId: held.id,
        }),
    ),
  ];
}

/** The badge, the state and the fold, as this thread's record asks for. */
function dress(ui: vscode.CommentThread, drawn: DrawnThread): void {
  ui.contextValue = drawn.record.status;
  ui.label = drawn.label;
  ui.state = drawn.resolved
    ? vscode.CommentThreadState.Resolved
    : vscode.CommentThreadState.Unresolved;
  ui.collapsibleState = drawn.resolved
    ? vscode.CommentThreadCollapsibleState.Collapsed
    : vscode.CommentThreadCollapsibleState.Expanded;
}

/** The record behind a drawn comment, if it is one of ours. */
function recordOf(comment: vscode.Comment): Comment | undefined {
  return comment instanceof ReviewComment ? comment.record : undefined;
}

/** What a `hermes-snap` URI says about the document, if it is one. */
function refFor(uri: vscode.Uri): DocumentRef | undefined {
  if (uri.scheme !== SNAP_SCHEME) {
    return undefined;
  }
  try {
    return parseSnapUri(uri);
  } catch {
    return undefined;
  }
}
