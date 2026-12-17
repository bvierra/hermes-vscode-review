/**
 * The redraw loop behind the line comments, with no `vscode` in it.
 *
 * It holds what the broker says — the snapshot index and a session's threads —
 * and what is drawn, and it turns one into the other: an event invalidates a
 * cache, a refetch says which threads belong on each open document, and the
 * difference against what is on screen becomes create, update and dispose
 * calls on a `CommentsView`.
 *
 * `comments.ts` implements that view with real `vscode` comment threads and
 * does nothing else, so the ordering rules here — a new snapshot becomes
 * commentable, a late fetch never re-seats a stale view — are unit tested
 * against a fake view instead of being invisible behind the editor.
 */

import { BrokerError, NotConnectedError } from "./api";
import type { BrokerEvent, Comment, RepoNode, Thread } from "./api";
import {
  commentablePaths,
  labelFor,
  rememberDelivery,
  threadIsResolved,
  threadLabel,
  threadsForDocument,
  type DeliveryFacts,
  type DeliveryIndex,
  type DocumentRef,
  type SnapshotFacts,
} from "./commentmodel";
import { TreeCache } from "./treecache";

/** The events that mean the comments on screen are out of date. */
const COMMENT_EVENTS = new Set([
  "thread.updated",
  "delivery.updated",
  "snapshot.created",
  "session.updated",
  "resync",
]);

/**
 * The events that change which snapshots exist.
 *
 * A review Hermes just asked for arrives as a brand new snapshot, so an index
 * that is only rebuilt on a resync leaves exactly that snapshot uncommentable.
 */
const INDEX_EVENTS = new Set(["snapshot.created", "session.updated", "resync"]);

/**
 * How long a delivery burst is gathered up before anything is refetched.
 *
 * One send moves through queued, routing and delivered in a few moments, and
 * every step is an event; redrawing on each one costs a threads fetch to show
 * a label that is already out of date by the time it arrives.
 */
const DELIVERY_DEBOUNCE_MS = 200;

/** A comment, with everything the view needs to draw it. */
export interface DrawnComment {
  readonly record: Comment;
  /** The line under the comment saying where it has got to. */
  readonly label: string;
  /** What the context menu may offer on it. */
  readonly context: string;
}

/**
 * Text the broker refused, with the handle that addresses it.
 *
 * Two refusals on one thread read the same to everything downstream, so the
 * id is what tells a resend which one it carried and a Discard which one to
 * drop; nothing but this module mints them.
 */
export interface PendingText {
  readonly id: string;
  readonly text: string;
}

/** A thread, as the view should show it right now. */
export interface DrawnThread {
  readonly uri: string;
  readonly record: Thread;
  readonly comments: DrawnComment[];
  /**
   * Text the broker refused, still waiting on this thread.
   *
   * It belongs to no record, so a redraw rebuilt from the broker's threads
   * would drop it; carrying it here is what keeps the user's words in front of
   * them until a resend takes them.
   */
  readonly pending: readonly PendingText[];
  /** A badge over the thread, when it has earned one. */
  readonly label: string | undefined;
  readonly resolved: boolean;
}

/** The threads on screen, as the sync loop addresses them. */
export interface CommentsView {
  create(thread: DrawnThread): void;
  update(thread: DrawnThread): void;
  dispose(threadId: string): void;
}

export interface SyncDeps {
  readonly view: CommentsView;
  /** The sidebar tree, which is where snapshots and their files come from. */
  tree(): Promise<RepoNode[]>;
  /** Every thread of a session, whatever its status. */
  threads(sessionId: string): Promise<Thread[]>;
  /** Where a fetch failure goes; by default, nowhere. */
  onFetchError?(error: unknown): void;
  /** How work is put off, so a debounce can be driven in a test. */
  schedule?(run: () => void, ms: number): void;
}

/**
 * What became of a comment the user tried to send.
 *
 * `keep-pending` carries their words back out, because the broker's refusal
 * lands after the editor has already emptied the box they typed them into.
 */
export type ReplyOutcome =
  | { kind: "sent" }
  | { kind: "keep-pending"; text: string; error: unknown };

/** What to tell the user about a refusal, and how loudly. */
export interface Advice {
  readonly kind: "info" | "error";
  readonly text: string;
}

/**
 * Turn a failure into the sentence every action shows for it.
 *
 * A missing token is the one failure with something to do about it, so it
 * names the command that fixes it — and it has to say that whether the user hit
 * it from Send now or from typing a reply.
 */
export function adviceFor(error: unknown): Advice {
  if (error instanceof NotConnectedError) {
    return { kind: "info", text: 'not connected. Run "Hermes Review: Connect".' };
  }
  if (error instanceof BrokerError) {
    // A 400 or a 409 is the broker saying no for a reason the user can act on.
    return { kind: "info", text: error.message };
  }
  return {
    kind: "error",
    text: error instanceof Error ? error.message : String(error),
  };
}

/**
 * One operation at a time per key.
 *
 * A second click on Send now while the first is still in the air sends the
 * comment twice; the broker answers the second with a 409, so the data stays
 * right, but the user is told their own double click was an error. The second
 * invocation is dropped instead.
 */
export class InFlight {
  private readonly busy = new Set<string>();

  async run(key: string, work: () => Promise<void>): Promise<void> {
    if (this.busy.has(key)) {
      return;
    }
    this.busy.add(key);
    try {
      await work();
    } finally {
      this.busy.delete(key);
    }
  }
}

/** What a comment's context menu may offer. */
export function contextFor(record: Comment): string {
  if (record.author !== "reviewer") {
    return "hermes";
  }
  if (record.state === "draft") {
    return "draft";
  }
  if (record.state === "undelivered") {
    return "undelivered";
  }
  return "sent";
}

export class CommentSync {
  /** Every open snapshot document, by URI string. */
  private readonly documents = new Map<string, DocumentRef>();

  /** Which document each drawn thread is on, by broker thread id. */
  private readonly drawn = new Map<string, string>();

  /** The last delivery seen for a comment, rebuilt from events only. */
  private readonly deliveries: DeliveryIndex = new Map();

  private readonly index: TreeCache<Map<string, SnapshotFacts>>;

  /** One fetch per session, deduped and generation-fenced. */
  private readonly threadsBySession = new Map<string, TreeCache<Thread[]>>();

  /**
   * Text the broker refused, by the thread it was meant for.
   *
   * A redraw rebuilds a thread's comments from the broker's records, so text
   * put back on the thread itself lasts until the next event. It lives here
   * instead, and every redraw puts it back, until a resend carries it.
   */
  private readonly pending = new Map<string, PendingText[]>();

  /** Where a held text's handle comes from; unique within this window. */
  private heldSoFar = 0;

  /** Set while a delivery burst is still being gathered up. */
  private gathering = false;

  constructor(private readonly deps: SyncDeps) {
    this.index = new TreeCache(async () => commentablePaths(await deps.tree()));
  }

  // ---- What the window has open ------------------------------------------

  /** Start drawing comments on a document, and draw them now. */
  async track(uri: string, ref: DocumentRef): Promise<void> {
    if (this.documents.has(uri)) {
      return;
    }
    this.documents.set(uri, ref);
    await this.redraw(uri);
  }

  /** A closed document keeps nothing on screen. */
  forget(uri: string): void {
    if (!this.documents.delete(uri)) {
      return;
    }
    for (const [threadId, on] of [...this.drawn]) {
      if (on === uri) {
        this.deps.view.dispose(threadId);
        this.drawn.delete(threadId);
      }
    }
  }

  /** Everything this window drew, gone. */
  clear(): void {
    for (const threadId of [...this.drawn.keys()]) {
      this.deps.view.dispose(threadId);
    }
    this.drawn.clear();
    this.documents.clear();
    this.pending.clear();
  }

  // ---- What the broker says changed --------------------------------------

  /** Fold an event into what is on screen. */
  async onEvent(event: BrokerEvent): Promise<void> {
    if (!COMMENT_EVENTS.has(event.type)) {
      return;
    }
    if (event.type === "delivery.updated") {
      rememberDelivery(this.deliveries, event.data);
    }
    if (INDEX_EVENTS.has(event.type)) {
      // Which snapshots exist, and which files they hold, has moved.
      this.index.invalidate();
    }
    if (event.type === "resync") {
      // The window missed events, so everything it holds is a guess.
      this.deliveries.clear();
      this.invalidateThreads(undefined);
    } else {
      // Both a thread change and a delivery change move comment states, and
      // the states live on the threads route, so it has to be fetched again.
      this.invalidateThreads(sessionIdOf(event.data));
    }
    if (event.type === "delivery.updated") {
      // The rest of the burst is moments away, so the fetch waits for it.
      this.gatherThenRedraw();
      return;
    }
    await this.redrawAll();
  }

  /** Draw the threads of every snapshot document this window has open. */
  async redrawAll(): Promise<void> {
    for (const uri of [...this.documents.keys()]) {
      await this.redraw(uri);
    }
  }

  /** Redraw once the current burst of events has died down. */
  private gatherThenRedraw(): void {
    if (this.gathering) {
      return;
    }
    this.gathering = true;
    const schedule =
      this.deps.schedule ??
      ((run: () => void, ms: number) => {
        setTimeout(run, ms);
      });
    schedule(() => {
      this.gathering = false;
      // Nobody is awaiting this one, so a drawing failure here would be an
      // unhandled rejection, where the same failure on the immediate path is
      // logged by the caller's try/catch.
      void this.redrawAll().catch((error: unknown) => {
        this.deps.onFetchError?.(error);
      });
    }, DELIVERY_DEBOUNCE_MS);
  }

  /** Forget a session's threads, or every session's when none is named. */
  invalidateThreads(sessionId: string | undefined): void {
    if (sessionId === undefined) {
      for (const cache of this.threadsBySession.values()) {
        cache.invalidate();
      }
      return;
    }
    this.threadsBySession.get(sessionId)?.invalidate();
  }

  /** The last delivery this window saw for a comment, if it saw one. */
  deliveryOf(commentId: string): DeliveryFacts | undefined {
    return this.deliveries.get(commentId);
  }

  /** What a snapshot id tells us, as last fetched. */
  async factsFor(snapshotId: string): Promise<SnapshotFacts | undefined> {
    return (await this.index.get()).get(snapshotId);
  }

  /** The session behind the first of these documents we know a snapshot for. */
  async sessionOf(uris: Iterable<string>): Promise<string | undefined> {
    for (const uri of uris) {
      const ref = this.documents.get(uri);
      if (ref === undefined) {
        continue;
      }
      const facts = await this.factsFor(ref.snapshotId);
      if (facts !== undefined) {
        return facts.sessionId;
      }
    }
    return undefined;
  }

  // ---- Sending the user's text ----------------------------------------------

  /**
   * Send a comment, and say what to do with the text if it does not land.
   *
   * The broker refuses a thread whose anchor no longer matches, and that
   * refusal arrives after VS Code has already cleared the input box — so a
   * rejection comes back as `keep-pending`, carrying the words the user typed
   * for the caller to put back in front of them.
   *
   * When the reply was to a thread the broker already knows, naming it holds
   * those words here, so every later redraw of that thread shows them again
   * instead of rebuilding it from records that never had them.
   */
  async submitComment(
    text: string,
    send: () => Promise<{ session_id?: string }>,
    threadId?: string,
  ): Promise<ReplyOutcome> {
    let landed: { session_id?: string };
    try {
      landed = await send();
    } catch (error) {
      if (threadId !== undefined) {
        this.heldSoFar += 1;
        const held: PendingText = { id: `held_${this.heldSoFar}`, text };
        this.pending.set(threadId, [...(this.pending.get(threadId) ?? []), held]);
        await this.redrawAll();
      }
      return { kind: "keep-pending", text, error };
    }
    if (threadId !== undefined) {
      // It landed this time, so those words are the broker's now — but only
      // those: anything else refused on this thread is still unsaid, and
      // dropping it here would lose it exactly where it was being kept.
      this.dropPending(threadId, (held) => held.text === text);
    }
    this.invalidateThreads(landed.session_id);
    await this.redrawAll();
    return { kind: "sent" };
  }

  /**
   * Throw away a refused text the user has given up on.
   *
   * Without this the only exits are a resend that lands or the thread going
   * away, so text the broker will never take sits in front of them for the
   * life of the window.
   */
  async discardPending(threadId: string, id: string): Promise<void> {
    if (!this.dropPending(threadId, (held) => held.id === id)) {
      return;
    }
    await this.redrawAll();
  }

  /** Drop the first held text on a thread that answers to `matches`. */
  private dropPending(
    threadId: string,
    matches: (held: PendingText) => boolean,
  ): boolean {
    const held = this.pending.get(threadId);
    if (held === undefined) {
      return false;
    }
    const at = held.findIndex(matches);
    if (at === -1) {
      return false;
    }
    held.splice(at, 1);
    if (held.length === 0) {
      this.pending.delete(threadId);
    }
    return true;
  }

  // ---- Drawing -----------------------------------------------------------

  private async redraw(uri: string): Promise<void> {
    const ref = this.documents.get(uri);
    if (ref === undefined) {
      return;
    }
    let threads: Thread[];
    try {
      const facts = await this.factsFor(ref.snapshotId);
      // A snapshot that is no longer in the tree has no threads to show, so
      // whatever was drawn from it is swept below rather than left behind.
      threads =
        facts === undefined
          ? []
          : threadsForDocument(await this.sessionThreads(facts.sessionId), ref);
    } catch (error) {
      // A window that cannot reach the broker shows the diff without its
      // comments, which is better than an error on every keystroke.
      this.deps.onFetchError?.(error);
      return;
    }
    const wanted = new Set(threads.map((thread) => thread.id));
    for (const [threadId, on] of [...this.drawn]) {
      if (on === uri && !wanted.has(threadId)) {
        this.deps.view.dispose(threadId);
        this.drawn.delete(threadId);
        // The thread this text was meant for is gone, so there is nowhere
        // left to send it and nowhere left to draw it; holding on to it only
        // means it reappears if that id ever comes back into view.
        this.pending.delete(threadId);
      }
    }
    for (const record of threads) {
      const drawn: DrawnThread = {
        uri,
        record,
        comments: record.comments.map((comment) => ({
          record: comment,
          label: labelFor(comment, this.deliveries.get(comment.id)),
          context: contextFor(comment),
        })),
        // A copy, because the loop keeps splicing its own array as texts
        // land; the view is free to hold on to what it was handed.
        pending: [...(this.pending.get(record.id) ?? [])],
        label: threadLabel(record),
        resolved: threadIsResolved(record),
      };
      if (this.drawn.has(record.id)) {
        this.deps.view.update(drawn);
      } else {
        this.drawn.set(record.id, uri);
        this.deps.view.create(drawn);
      }
    }
  }

  private async sessionThreads(sessionId: string): Promise<Thread[]> {
    let cache = this.threadsBySession.get(sessionId);
    if (cache === undefined) {
      cache = new TreeCache(() => this.deps.threads(sessionId));
      this.threadsBySession.set(sessionId, cache);
    }
    return await cache.get();
  }
}

/** The session an event payload belongs to, when it names one. */
export function sessionIdOf(data: unknown): string | undefined {
  if (typeof data !== "object" || data === null) {
    return undefined;
  }
  const id = (data as { session_id?: unknown }).session_id;
  return typeof id === "string" ? id : undefined;
}
