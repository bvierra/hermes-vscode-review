/**
 * Opening diffs when Hermes asks for a review.
 *
 * Only a window that actually holds the repo acts on a request, so a request
 * never opens diffs in an unrelated project. The side effects — opening a
 * diff, showing a message, remembering what was opened — are injected, which
 * keeps the rules here testable and keeps `vscode` out of this module.
 */

import type { BrokerApi, ReviewRequest, SnapshotFile } from "./api";
import { pathContains } from "./paths";
import { diffFor, type SnapUriParts } from "./snapuri";

/** How many diffs a burst may open before the rest become a message. */
export const MAX_AUTO_DIFFS = 10;

/** How long requests arriving together count as one burst, in seconds. */
export const BURST_WINDOW_SECONDS = 5;

/**
 * The diffs a burst of requests may still open.
 *
 * The cap is what stops the editor being buried in tabs, so it has to hold
 * over a whole burst — an activation sweep replaying three pending requests,
 * or a run of live ones — and not per request, which would open thirty.
 * Everything left out is counted up and said once.
 */
export class DiffBudget {
  private remaining: number;
  private skipped = 0;
  private startedAt: number;

  constructor(
    private readonly max: number = MAX_AUTO_DIFFS,
    private readonly now: () => number = () => Date.now() / 1000,
  ) {
    this.remaining = max;
    this.startedAt = this.now();
  }

  /** How many of `count` diffs may open now; the rest are counted as left out. */
  take(count: number): number {
    const now = this.now();
    if (now - this.startedAt > BURST_WINDOW_SECONDS) {
      this.remaining = this.max;
      this.skipped = 0;
      this.startedAt = now;
    }
    const allowed = Math.max(0, Math.min(count, this.remaining));
    this.remaining -= allowed;
    this.skipped += count - allowed;
    return allowed;
  }

  /** One message for everything left out since the last one, or silence. */
  flush(show: (text: string) => void): void {
    if (this.skipped <= 0) {
      return;
    }
    show(`+${this.skipped} more in Hermes Reviews`);
    this.skipped = 0;
  }
}

/** How far back activation looks for requests it slept through, in seconds. */
export const PENDING_WINDOW_SECONDS = 600;

/** How many opened snapshot ids a window remembers. */
const SEEN_LIMIT = 200;

export interface OpenDeps {
  /** This window's workspace folders, as WSL paths. */
  readonly folders: string[];
  readonly openDiff: (
    left: SnapUriParts,
    right: SnapUriParts,
    title: string,
  ) => Promise<void>;
  readonly showMessage: (text: string) => void;
  /** Shared by everything in one burst; a request on its own gets its own. */
  readonly budget?: DiffBudget;
  /**
   * Show the request's snapshot in the sidebar instead of opening its diffs.
   * When given, no diff opens until the reviewer picks a file.
   */
  readonly revealSnapshot?: (request: ReviewRequest) => Promise<void>;
}

/** Where a window remembers the snapshots it has already opened. */
export interface SeenStore {
  get(): string[];
  set(ids: string[]): Promise<void>;
}

export interface PendingDeps extends OpenDeps {
  readonly seen: SeenStore;
  /** Shared by the sweep and the live events; one is made when absent. */
  readonly ledger?: SeenLedger;
  readonly now?: () => number;
}

/**
 * What this window has opened, held in memory and written back after.
 *
 * Claiming a snapshot is synchronous, so a live event that lands while the
 * sweep is waiting on the broker cannot win the same snapshot twice: whoever
 * claims first opens it. The write back merges with what is on disk, because
 * the store is shared with every other window of the extension and a plain
 * overwrite would drop what they recorded in the meantime.
 */
export class SeenLedger implements SeenIds {
  private readonly ids: Set<string>;

  constructor(private readonly store: SeenStore) {
    this.ids = new Set(store.get());
  }

  has(snapshotId: string): boolean {
    return this.ids.has(snapshotId);
  }

  /** True for the one caller that took this snapshot; false after that. */
  claim(snapshotId: string): boolean {
    if (this.ids.has(snapshotId)) {
      return false;
    }
    this.ids.add(snapshotId);
    return true;
  }

  async persist(): Promise<void> {
    const merged = new Set([...this.store.get(), ...this.ids]);
    await this.store.set([...merged].slice(-SEEN_LIMIT));
  }
}

/** Whether this window holds the repo a request is about. */
export function requestTargetsFolders(
  request: ReviewRequest,
  folders: string[],
): boolean {
  return folders.some((folder) => pathContains(folder, request.repo_root));
}

/** What a window has already acted on, as the decision below reads it. */
export interface SeenIds {
  has(snapshotId: string): boolean;
}

/** Whether to open a request's diffs, and whether to record that we did. */
export interface RequestDecision {
  readonly open: boolean;
  readonly remember: boolean;
}

/**
 * What this window does about a request, decided before anything happens.
 *
 * A window that does not hold the repo does nothing at all — in particular it
 * does not record the snapshot, because the record is shared by every window
 * of the extension and would then suppress the window that does hold it.
 * A window that does hold it acts exactly once, however the request arrives.
 */
export function decideRequest(
  request: ReviewRequest,
  folders: string[],
  seen: SeenIds,
): RequestDecision {
  if (!requestTargetsFolders(request, folders)) {
    return { open: false, remember: false };
  }
  if (seen.has(request.snapshot_id)) {
    return { open: false, remember: false };
  }
  return { open: true, remember: true };
}

/**
 * Act on a review request, if it is this window's.
 *
 * With `revealSnapshot` the snapshot is shown in the sidebar with its changed
 * files, and nothing opens until the reviewer picks one. Otherwise its diffs
 * open: the request's `paths` win when it named any, as that is the subset
 * Hermes asked about, and past `MAX_AUTO_DIFFS` the rest stay in the sidebar
 * rather than burying the editor in tabs.
 */
export async function openReviewRequest(
  request: ReviewRequest,
  deps: OpenDeps,
): Promise<void> {
  if (!requestTargetsFolders(request, deps.folders)) {
    return;
  }
  const files = filesOf(request);
  const absent = missingPaths(request);
  if (absent.length > 0) {
    // Hermes named a file the snapshot does not hold — the plugin's file cap
    // cut it, most often. Saying so beats opening nothing and leaving the
    // reason in a console nobody has open.
    deps.showMessage(
      `${absent.join(", ")} is not in the snapshot's listed files`,
    );
  }
  if (deps.revealSnapshot !== undefined) {
    await deps.revealSnapshot(request);
    return;
  }
  const budget = deps.budget ?? new DiffBudget();
  const allowed = budget.take(files.length);
  for (const file of files.slice(0, allowed)) {
    const diff = diffFor(request.snapshot_id, request.seq, file);
    await deps.openDiff(diff.left, diff.right, diff.title);
  }
  if (deps.budget === undefined) {
    // Nobody else is counting, so this request says its own total.
    budget.flush(deps.showMessage);
  }
}

/**
 * Open what Hermes asked for while this window was closed or asleep.
 *
 * Only the last ten minutes count — anything older is history, not a request
 * The user is still waiting on — and a snapshot this window already opened is
 * never opened twice, even across restarts.
 *
 * A broker that cannot be reached at activation is silent on purpose: the
 * window is simply not connected yet, which is a normal state.
 */
export async function openPendingRequests(
  api: BrokerApi,
  deps: PendingDeps,
): Promise<void> {
  const now = deps.now ? deps.now() : Date.now() / 1000;
  let requests: ReviewRequest[];
  try {
    requests = await api.reviewRequests({ since: now - PENDING_WINDOW_SECONDS });
  } catch {
    return;
  }
  // Read after the await, not before it: a live event may have claimed one of
  // these while the broker was answering, and the claim is what decides.
  const ledger = deps.ledger ?? new SeenLedger(deps.seen);
  let claimed = false;
  // One budget for the whole sweep, shared with the live events around it
  // when the window passed one in: three pending requests are one burst.
  const budget = deps.budget ?? new DiffBudget();
  const sweepDeps = { ...deps, budget };
  for (const request of requests) {
    const decision = decideRequest(request, deps.folders, ledger);
    if (decision.remember && ledger.claim(request.snapshot_id)) {
      claimed = true;
    }
    if (!decision.open) {
      continue;
    }
    await openReviewRequest(request, sweepDeps);
  }
  // One message for the whole sweep, however many requests it replayed.
  budget.flush(deps.showMessage);
  if (claimed) {
    await ledger.persist();
  }
}

/**
 * The files a request asks about: its named paths, or everything it changed.
 *
 * A named path the snapshot does not list is skipped, not invented as a
 * modification: guessing opens a diff whose base does not exist and shows the
 * left pane as an error where the file is really an addition.
 */
export function filesOf(
  request: ReviewRequest,
  log: (message: string) => void = (message) => console.warn(message),
): SnapshotFile[] {
  const files = request.files ?? [];
  if (!request.paths || request.paths.length === 0) {
    return files;
  }
  const wanted = new Set(request.paths);
  const known = files.filter((file) => wanted.has(file.path));
  const missing = missingPaths(request);
  if (missing.length > 0) {
    log(
      `Hermes Review: ${request.snapshot_id} does not list ${missing.join(", ")}`,
    );
  }
  return known;
}

/**
 * The paths a request named that its snapshot does not list.
 *
 * Normally none: the plugin sends `files` alongside `paths`. One that is
 * missing fell outside the snapshot's file cap, and the window has nothing to
 * diff for it.
 */
export function missingPaths(request: ReviewRequest): string[] {
  const files = request.files ?? [];
  if (!request.paths || request.paths.length === 0) {
    return [];
  }
  return request.paths.filter(
    (path) => !files.some((file) => file.path === path),
  );
}
