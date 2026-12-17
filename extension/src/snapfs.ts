/**
 * Read-only `hermes-snap:` documents, served out of the broker.
 *
 * This is a `TextDocumentContentProvider` in everything but its import list:
 * VS Code only ever calls `provideTextDocumentContent`, and a `vscode.Uri`
 * already satisfies the components the codec reads. Keeping `vscode` out
 * keeps the whole thing unit-testable.
 *
 * A side of `none` is the empty document an added or deleted file is diffed
 * against, and never reaches the broker.
 *
 * Any failure — an unknown path, a nested repo's gitlink, a broker that is
 * down, a window that is not connected — becomes a one-line placeholder.
 * Throwing here would leave VS Code showing an empty diff pane with the error
 * only in the log, which reads as "Hermes changed nothing".
 */

import type { BrokerApi, Side, SocketState } from "./api";
import { parseSnapUri, type SnapUriParts, type UriComponents } from "./snapuri";

/** How a window gets at its broker, or `undefined` when it has no token. */
export type BrokerSource = () => Promise<BrokerApi | undefined>;

/**
 * How long a placeholder stands before the document is asked for again.
 *
 * Three tries, spread out, and then the document is left alone: a broker that
 * is down stays down, and polling it every few seconds for the rest of the
 * window's life buys nothing. What comes back after that is a reconnect or a
 * resync, which is when there is actually something new to read.
 */
export const RETRY_DELAYS_MS: readonly number[] = [2000, 5000, 15000];

export interface ProviderOptions {
  /** Tells VS Code this URI's document is out of date, so it re-reads it. */
  readonly changed?: (uri: SnapUriParts) => void;
  /** Runs `run` after `ms`; the timer, injected so it can be driven in tests. */
  readonly schedule?: (run: () => void, ms: number) => void;
  readonly retryDelaysMs?: readonly number[];
}

/** One document showing a placeholder, and how often we have asked again. */
interface FailedDoc {
  /** Exactly the components VS Code asked for, so the event finds it again. */
  readonly parts: SnapUriParts;
  attempts: number;
  scheduled: boolean;
}

export class SnapshotContentProvider {
  /** The URIs currently showing a placeholder, by their full URI string. */
  private readonly failed = new Map<string, FailedDoc>();
  /** What the event socket last said; a dead socket is not worth retrying. */
  private socketState: SocketState | undefined;

  constructor(
    private readonly broker: BrokerSource,
    private readonly options: ProviderOptions = {},
  ) {}

  /**
   * Told what the event socket is doing.
   *
   * A socket that just came back is the one moment a document that failed is
   * worth reading again straight away; one that is closed or refused is the
   * one state in which retrying can only fail.
   */
  noteState(state: SocketState): void {
    this.socketState = state;
    if (state === "open") {
      this.retryFailed();
    }
  }

  async provideTextDocumentContent(uri: UriComponents): Promise<string> {
    let ref;
    try {
      ref = parseSnapUri(uri);
    } catch (error) {
      return placeholder(error);
    }
    if (ref.side === "none") {
      return "";
    }
    try {
      const api = await this.broker();
      if (api === undefined) {
        throw new Error("not connected to the Hermes review broker");
      }
      const text = await api.snapshotContent(
        ref.snapshotId,
        ref.side as Side,
        ref.path,
      );
      this.failed.delete(keyOf(uri));
      return text;
    } catch (error) {
      // Snapshot content never changes, so VS Code is right to cache it — but
      // it would cache this placeholder on the same terms, and a broker that
      // was merely restarting would then look like a snapshot with no content
      // until the window is reloaded. So the URI is remembered and asked for
      // again, here on a timer and again on the next resync or reconnect.
      this.remember(uri);
      return placeholder(error);
    }
  }

  /**
   * Re-read every document that is showing a placeholder, from the top.
   *
   * This is what a resync or a reconnect means: the reason the reads failed
   * may be gone, so the backoff starts over rather than carrying on from
   * wherever it had got to.
   */
  retryFailed(): void {
    const changed = this.options.changed;
    for (const doc of this.failed.values()) {
      doc.attempts = 0;
      // The entry stays until the document loads: a re-read that fails again
      // must find its own attempt count, not start a fresh unbounded one.
      changed?.(doc.parts);
    }
  }

  private remember(uri: UriComponents): void {
    const key = keyOf(uri);
    const doc = this.failed.get(key) ?? {
      parts: {
        scheme: uri.scheme,
        authority: uri.authority,
        path: uri.path,
        // VS Code resolves an event's URI to a model by the whole string, so
        // the document that is on screen is only reached by its own query.
        query: uri.query ?? "",
        fragment: uri.fragment ?? "",
      },
      attempts: 0,
      scheduled: false,
    };
    this.failed.set(key, doc);
    this.scheduleRetry(doc);
  }

  private scheduleRetry(doc: FailedDoc): void {
    const changed = this.options.changed;
    if (changed === undefined || doc.scheduled) {
      return;
    }
    if (this.socketState === "unauthorized" || this.socketState === "closed") {
      // Nothing to read through: Connect or the next reconnect is the way back.
      return;
    }
    const delays = this.options.retryDelaysMs ?? RETRY_DELAYS_MS;
    const delay = delays[doc.attempts];
    if (delay === undefined) {
      return;
    }
    doc.attempts += 1;
    doc.scheduled = true;
    const schedule =
      this.options.schedule ??
      ((run: () => void, ms: number) => {
        setTimeout(run, ms).unref?.();
      });
    schedule(() => {
      doc.scheduled = false;
      changed(doc.parts);
    }, delay);
  }
}

function keyOf(uri: UriComponents): string {
  const query = uri.query ? `?${uri.query}` : "";
  const fragment = uri.fragment ? `#${uri.fragment}` : "";
  return `${uri.scheme}://${uri.authority}${uri.path}${query}${fragment}`;
}

/**
 * What the broker says when retention has taken a snapshot's tree away.
 *
 * It is a 404 like any other, but it is the one failure that is final:
 * nothing will bring that content back, so the pane says what happened
 * rather than reading as a request that might work next time.
 */
const PRUNED = "snapshot content is no longer available (pruned)";

function placeholder(error: unknown): string {
  const message = error instanceof Error ? error.message : String(error);
  if (message.includes(PRUNED)) {
    return "(snapshot content is no longer available — it was pruned)";
  }
  return `(content not available: ${message})`;
}
