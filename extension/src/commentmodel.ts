/**
 * What a comment thread says, decided without `vscode`.
 *
 * Everything here is a pure function of the broker's records: the label under
 * a comment, which threads belong on a document, whether a document can be
 * commented on at all, the anchor and context a new thread carries, and the
 * verdict a QuickPick label means. `comments.ts` is the `vscode` dress for
 * it, the way `tree.ts` dresses `treemodel.ts`.
 *
 * The delivery facts are kept separately from the comments because they
 * arrive separately: a comment is refetched with its thread, while `how`,
 * `route_how` and the failure reason only ever come on a `delivery.updated`
 * event. The map is in memory, so after a reload a label says what the
 * comment's own state says and no more.
 */

import type { Author, Comment, RepoNode, Side, Thread, Verdict } from "./api";
import type { SnapRef, SnapSide } from "./snapuri";

/** How many lines of context travel either side of an anchor. */
export const CONTEXT_LINES = 3;

/** The verdict labels the user picks between, in the order they are offered. */
export const VERDICT_CHOICES = ["Changes requested", "Looks good"] as const;

export type VerdictChoice = (typeof VERDICT_CHOICES)[number];

const VERDICTS: Record<VerdictChoice, Verdict> = {
  "Changes requested": "changes_requested",
  "Looks good": "looks_good",
};

/**
 * The part of a delivery a label is made of.
 *
 * Deliberately loose: it is read straight off a `delivery.updated` payload,
 * and a broker that does not send `route_how` yet simply leaves it out.
 */
export interface DeliveryFacts {
  /** The delivery's own id, which is what a Retry addresses. */
  id?: string;
  state?: string;
  how?: string | null;
  reason?: string | null;
  route_how?: string | null;
}

/** `comment_id` → the last delivery seen for it. */
export type DeliveryIndex = Map<string, DeliveryFacts>;

// --------------------------------------------------------------------------
// Labels
// --------------------------------------------------------------------------

/**
 * The one line under a comment that says where it has got to.
 *
 * The comment's own state decides the row; the delivery only says which
 * flavour of that row it is. That ordering is what makes a reloaded window
 * honest: with no delivery remembered, `queued` still reads `Queued` rather
 * than claiming a route it cannot know.
 */
export function labelFor(comment: Comment, delivery?: DeliveryFacts): string {
  switch (comment.state) {
    case "draft":
      return "Pending";
    case "queued":
      return queuedLabel(delivery?.route_how);
    case "delivered":
      return deliveredLabel(delivery?.how, comment.reason ?? delivery?.reason);
    case "undelivered":
      // The comment is refetched from the broker and the delivery is only
      // remembered, so where they disagree the refetched one is the truth.
      return `Undelivered: ${
        comment.reason || delivery?.reason || "no reason given"
      }`;
    default:
      // A state this window has never heard of is shown as it came, rather
      // than hidden behind a guess.
      return String(comment.state);
  }
}

function queuedLabel(routeHow: string | null | undefined): string {
  switch (routeHow) {
    case "routing":
      return "Routing…";
    case "kanban:send-back":
      return "Queued (card sent back)";
    case "kanban:comment":
      return "Queued (for the card's next run)";
    default:
      return "Queued";
  }
}

/**
 * A reason that names the card a review was carried on, and nothing else.
 *
 * The router writes it when a finished card cannot be steered and a new one
 * is raised to carry the review instead; the card id is the only way the user
 * can follow what happened to their comment, so it is shown.
 */
const FOLLOW_UP_CARD = /^follow-up card \S+$/;

function deliveredLabel(
  how: string | null | undefined,
  reason: string | null | undefined,
): string {
  switch (how) {
    case "steer":
      return "Delivered (mid-turn)";
    case "next-turn":
      return "Delivered (new turn)";
    default:
      // A kanban delivery arrives through no door this window knows, so the
      // only thing it can add is where the comment went.
      if (reason && FOLLOW_UP_CARD.test(reason)) {
        return `Delivered (${reason})`;
      }
      return "Delivered";
  }
}

/** The name a comment is shown under. */
export function authorNameFor(author: Author | string): string {
  return author === "hermes" ? "Hermes" : "You";
}

// --------------------------------------------------------------------------
// Delivery facts
// --------------------------------------------------------------------------

/**
 * Record a `delivery.updated` payload against every comment it carries.
 *
 * Returns those comment ids, so the caller knows exactly which threads need
 * redrawing and can leave the rest alone.
 */
export function rememberDelivery(index: DeliveryIndex, data: unknown): string[] {
  if (typeof data !== "object" || data === null) {
    return [];
  }
  const payload = data as {
    delivery_id?: unknown;
    state?: unknown;
    how?: unknown;
    reason?: unknown;
    route_how?: unknown;
    comment_ids?: unknown;
  };
  const ids = Array.isArray(payload.comment_ids)
    ? payload.comment_ids.filter((id): id is string => typeof id === "string")
    : [];
  if (ids.length === 0) {
    return [];
  }
  const facts: DeliveryFacts = {
    id: typeof payload.delivery_id === "string" ? payload.delivery_id : undefined,
    state: typeof payload.state === "string" ? payload.state : undefined,
    how: typeof payload.how === "string" ? payload.how : null,
    reason: typeof payload.reason === "string" ? payload.reason : null,
    route_how: typeof payload.route_how === "string" ? payload.route_how : null,
  };
  for (const id of ids) {
    index.set(id, facts);
  }
  return ids;
}

/** What a Retry on an undelivered comment should actually call. */
export type RetryTarget =
  | { kind: "delivery"; deliveryId: string }
  | { kind: "send-now"; commentId: string };

/**
 * Retry the delivery when this window still remembers its id, and otherwise
 * send the comment again — which the broker turns into a requeue of the same
 * undelivered delivery, so nothing is sent twice either way.
 */
export function retryTargetFor(
  comment: Comment,
  delivery: DeliveryFacts | undefined,
): RetryTarget {
  if (delivery?.id) {
    return { kind: "delivery", deliveryId: delivery.id };
  }
  return { kind: "send-now", commentId: comment.id };
}

// --------------------------------------------------------------------------
// Which threads belong where
// --------------------------------------------------------------------------

/** A document, as the threads filter reads it. */
export interface DocumentRef {
  readonly snapshotId: string;
  readonly side: SnapSide;
  readonly path: string;
}

/**
 * The threads a `hermes-snap` document shows: same snapshot, same side, same
 * file. The empty side of an added or deleted file matches nothing, because
 * no thread was ever anchored to a file that is not there.
 */
export function threadsForDocument(
  threads: Thread[],
  ref: DocumentRef,
): Thread[] {
  if (ref.side === "none") {
    return [];
  }
  const path = normalizePath(ref.path);
  return threads.filter(
    (thread) =>
      thread.snapshot_id === ref.snapshotId &&
      thread.side === (ref.side as Side) &&
      normalizePath(thread.path) === path,
  );
}

/** A resolved thread is shown resolved; outdated and open are not. */
export function threadIsResolved(thread: Thread): boolean {
  return thread.status === "resolved";
}

/**
 * The badge over a thread.
 *
 * Only an outdated thread carries one: it stays open and answerable, but
 * The user should know the file moved under it.
 */
export function threadLabel(thread: Thread): string | undefined {
  return thread.status === "outdated" ? "Outdated" : undefined;
}

// --------------------------------------------------------------------------
// Where commenting is allowed
// --------------------------------------------------------------------------

/** What a snapshot id tells us: whose session it is, and what is in it. */
export interface SnapshotFacts {
  readonly sessionId: string;
  /** Where the snapshot's tree lives, which is what a live file hangs off. */
  readonly repoRoot: string;
  readonly paths: string[];
}

/**
 * Every snapshot in the sidebar tree, by id.
 *
 * This is how a document finds the session to submit a review to, and the
 * file list that says whether it may be commented on at all.
 */
export function commentablePaths(repos: RepoNode[]): Map<string, SnapshotFacts> {
  const index = new Map<string, SnapshotFacts>();
  for (const repo of repos) {
    for (const session of repo.sessions ?? []) {
      for (const snapshot of session.snapshots ?? []) {
        index.set(snapshot.id, {
          sessionId: session.session_id,
          repoRoot: repo.repo_root,
          paths: (snapshot.files ?? []).map((file) => file.path),
        });
      }
    }
  }
  return index;
}

/**
 * Whether a path is one the snapshot holds.
 *
 * The broker refuses a thread on anything else with a 400, so offering a
 * commenting range there would only produce an error at the worst moment.
 */
export function isCommentablePath(
  paths: Iterable<string> | undefined,
  path: string,
): boolean {
  if (paths === undefined) {
    return false;
  }
  const wanted = normalizePath(path);
  for (const candidate of paths) {
    if (normalizePath(candidate) === wanted) {
      return true;
    }
  }
  return false;
}

// --------------------------------------------------------------------------
// Anchors
// --------------------------------------------------------------------------

export interface Anchor {
  anchor_text: string;
  context_before: string;
  context_after: string;
}

/**
 * The selected lines and the lines around them, all 1-based and inclusive.
 *
 * A range that runs past the end of the document is clamped rather than
 * refused: VS Code will happily hand us the line after the last one when a
 * selection ends at a trailing newline.
 */
export function anchorFor(
  lines: string[],
  startLine: number,
  endLine: number,
): Anchor {
  if (!Number.isInteger(startLine) || !Number.isInteger(endLine)) {
    return fail(`line numbers must be whole: ${startLine}–${endLine}`);
  }
  if (startLine < 1 || endLine < startLine) {
    return fail(`line range runs backwards or off the top: ${startLine}–${endLine}`);
  }
  const last = Math.min(endLine, lines.length);
  if (startLine > lines.length) {
    return fail("the selection has no text in it");
  }
  const anchor = lines.slice(startLine - 1, last);
  return {
    anchor_text: anchor.join("\n"),
    context_before: lines
      .slice(Math.max(0, startLine - 1 - CONTEXT_LINES), startLine - 1)
      .join("\n"),
    context_after: lines.slice(last, last + CONTEXT_LINES).join("\n"),
  };
}

/** A selection, as the editor describes it: 0-based lines and columns. */
export interface SelectionRange {
  readonly start: { readonly line: number; readonly character: number };
  readonly end: { readonly line: number; readonly character: number };
}

/**
 * The 1-based inclusive lines a selection covers.
 *
 * Dragging through a line and into the start of the next one selects no text
 * on that next line, so it is not part of the anchor: a selection that ends
 * at column 0 below where it started gives the line above back.
 */
export function selectionLines(range: SelectionRange): {
  startLine: number;
  endLine: number;
} {
  const startLine = range.start.line + 1;
  const endsAtLineStart =
    range.end.character === 0 && range.end.line > range.start.line;
  return {
    startLine,
    endLine: Math.max(startLine, range.end.line + (endsAtLineStart ? 0 : 1)),
  };
}

/** The `POST /v1/threads` body for a selection on a snapshot document. */
export function newThreadFor(
  ref: DocumentRef | SnapRef,
  lines: string[],
  range: { startLine: number; endLine: number },
  body: string,
): {
  snapshot_id: string;
  path: string;
  side: Side;
  start_line: number;
  end_line: number;
  anchor_text: string;
  context_before: string;
  context_after: string;
  body: string;
} {
  if (ref.side === "none") {
    return fail("there is no side of the snapshot to comment on here");
  }
  const anchor = anchorFor(lines, range.startLine, range.endLine);
  return {
    snapshot_id: ref.snapshotId,
    path: normalizePath(ref.path),
    side: ref.side as Side,
    start_line: range.startLine,
    end_line: Math.min(range.endLine, lines.length),
    ...anchor,
    body,
  };
}

// --------------------------------------------------------------------------
// Verdicts
// --------------------------------------------------------------------------

/** The wire value behind a QuickPick label, or nothing if the user cancelled. */
export function verdictFor(label: string | undefined): Verdict | undefined {
  if (label === undefined) {
    return undefined;
  }
  return VERDICTS[label as VerdictChoice];
}

// --------------------------------------------------------------------------

/** A URI path arrives with a leading slash; the broker's paths never do. */
function normalizePath(path: string): string {
  return path.replace(/^\/+/, "");
}

function fail(message: string): never {
  throw new Error(message);
}
