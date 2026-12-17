/**
 * The broker's HTTP and WebSocket API, as this window speaks it.
 *
 * Every route lives under `/v1` and carries `Authorization: Bearer <token>`.
 * The broker answers a wrong token with `401` and an empty body — that is
 * `NotConnectedError`, the one failure the UI turns into "Connect" rather
 * than an error toast. Every other refusal is JSON `{"error": ...}`.
 *
 * `fetch` and the socket constructor are injected so the whole module is
 * unit-testable without `vscode` and without a broker.
 */

import WebSocket from "ws";

// --------------------------------------------------------------------------
// Wire types: these mirror the broker's records exactly.
// --------------------------------------------------------------------------

export type Author = "reviewer" | "hermes";
export type CommentState = "draft" | "queued" | "delivered" | "undelivered";
export type ThreadStatus = "open" | "resolved" | "outdated";
export type ThreadQuery = ThreadStatus | "all";
export type SessionKind = "desktop" | "cli" | "tui" | "kanban";
export type Liveness = "live" | "detached" | "done";
export type Verdict = "changes_requested" | "looks_good";
export type Side = "base" | "snapshot";
/** How a delivery reached the session; `null` until it has. */
export type DeliveryHow = "steer" | "next-turn" | null;

/** One file in a snapshot, as the plugin reported it. */
export interface SnapshotFile {
  path: string;
  status?: string;
  [key: string]: unknown;
}

export interface Comment {
  id: string;
  thread_id: string;
  author: Author;
  body: string;
  state: CommentState;
  reason: string | null;
  created_at: number;
  updated_at: number;
}

export interface Thread {
  id: string;
  session_id: string;
  snapshot_id: string;
  path: string;
  side: Side;
  start_line: number;
  end_line: number;
  anchor_text: string;
  context_before: string;
  context_after: string;
  status: ThreadStatus;
  created_at: number;
  /** Present on every thread the extension routes serve. */
  comments: Comment[];
}

export interface Snapshot {
  id: string;
  session_id: string;
  seq: number;
  tree_oid: string;
  base_commit: string | null;
  prev_snapshot_id: string | null;
  created_at: number;
  turn_id: string | null;
  files: SnapshotFile[];
  review_requested: boolean;
  note: string | null;
  base_moved: boolean;
  paths: string[] | null;
  /** Set when the plugin hit its file cap and left files out. */
  truncated: boolean;
  total_files: number;
}

export interface Review {
  id: string;
  session_id: string;
  verdict: Verdict;
  summary: string | null;
  comment_ids: string[];
  created_at: number;
}

export interface Delivery {
  id: string;
  session_id: string;
  process_id: string | null;
  kind: string;
  content: string;
  review_id: string | null;
  comment_id: string | null;
  state: string;
  created_at: number;
  acked_at: number | null;
  ok: boolean | null;
  reason: string | null;
  how: DeliveryHow;
  claimed_by?: string | null;
  claim_expires?: number | null;
  /** Written by the router; absent on a broker that predates it. */
  routed_at?: number | null;
  route_how?: string | null;
}

export interface SnapshotNode {
  id: string;
  seq: number;
  created_at: number;
  files: SnapshotFile[];
  review_requested: boolean;
  note: string | null;
  overlap_with: string[];
}

export interface SessionNode {
  session_id: string;
  title: string;
  kind: SessionKind;
  liveness: Liveness;
  task_id: string | null;
  board: string | null;
  snapshots: SnapshotNode[];
}

export interface RepoNode {
  repo_root: string;
  sessions: SessionNode[];
}

/** A snapshot whose turn asked for review, as the sidebar and opener use it. */
export interface ReviewRequest {
  snapshot_id: string;
  session_id: string;
  seq: number;
  repo_root: string;
  paths: string[] | null;
  files: SnapshotFile[];
  created_at: number;
}

export interface NewThread {
  snapshot_id: string;
  path: string;
  side: Side;
  start_line: number;
  end_line: number;
  anchor_text: string;
  context_before: string;
  context_after: string;
  body: string;
}

export interface SubmittedReview {
  review: Review;
  delivery: Delivery;
}

/** Everything the socket pushes: `{type, data}`, unfiltered by the broker. */
export interface BrokerEvent {
  type: string;
  data: unknown;
}

// --------------------------------------------------------------------------
// Failures
// --------------------------------------------------------------------------

/** Any refusal the broker made, carrying the sentence it gave. */
export class BrokerError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
    this.name = "BrokerError";
  }
}

/** A `401`: the token is missing or wrong, so the window is not connected. */
export class NotConnectedError extends BrokerError {
  constructor(message = "not connected to the Hermes review broker") {
    super(message, 401);
    this.name = "NotConnectedError";
  }
}

// --------------------------------------------------------------------------
// Injection seams
// --------------------------------------------------------------------------

/** The slice of a `ws` socket this client uses. */
export interface SocketLike {
  on(event: "open", handler: () => void): unknown;
  on(event: "message", handler: (data: unknown) => void): unknown;
  on(event: "close", handler: () => void): unknown;
  on(event: "error", handler: (error: unknown) => void): unknown;
  /**
   * The upgrade was answered with an ordinary HTTP response.
   *
   * Listening for this is what makes the status readable: with no listener
   * `ws` aborts the handshake itself and the status is gone by the time the
   * error arrives. With one, tearing the socket down is ours to do.
   */
  on(
    event: "unexpected-response",
    handler: (request: unknown, response: { statusCode?: number }) => void,
  ): unknown;
  send(data: string): void;
  close(): void;
}

/**
 * Where the event socket stands.
 *
 * `unauthorized` is terminal: the broker refused the token, so retrying with
 * the same one would only repeat the refusal.
 */
export type SocketState = "connecting" | "open" | "closed" | "unauthorized";

/** Told what the socket is doing, with a reason when there is one. */
export type SocketStateListener = (
  state: SocketState,
  detail?: string,
) => void;

export interface SocketOptions {
  headers?: Record<string, string>;
}

export interface Disposable {
  dispose(): void;
}

export interface BrokerApiOptions {
  /** Told when a request is refused for the token, before the error throws. */
  onUnauthorized?: (detail?: string) => void;
  fetch?: typeof fetch;
  createSocket?: (url: string, options: SocketOptions) => SocketLike;
  setTimer?: (fn: () => void, ms: number) => ReturnType<typeof setTimeout>;
  clearTimer?: (handle: ReturnType<typeof setTimeout>) => void;
}

/** First reconnect delay, in ms. */
const BACKOFF_MIN_MS = 1000;
/** Longest reconnect delay, in ms. */
const BACKOFF_MAX_MS = 30000;

function defaultSocket(url: string, options: SocketOptions): SocketLike {
  return new WebSocket(url, { headers: options.headers }) as unknown as SocketLike;
}

// --------------------------------------------------------------------------
// The client
// --------------------------------------------------------------------------

export class BrokerApi {
  private readonly root: string;
  private readonly fetchImpl: typeof fetch;
  private readonly createSocket: (
    url: string,
    options: SocketOptions,
  ) => SocketLike;
  private readonly setTimer: (
    fn: () => void,
    ms: number,
  ) => ReturnType<typeof setTimeout>;
  private readonly clearTimer: (
    handle: ReturnType<typeof setTimeout>,
  ) => void;
  private readonly onUnauthorized: (detail?: string) => void;

  constructor(
    baseUrl: string,
    private readonly token: string,
    options: BrokerApiOptions = {},
  ) {
    this.root = baseUrl.replace(/\/+$/, "");
    this.fetchImpl = options.fetch ?? ((...args) => fetch(...args));
    this.createSocket = options.createSocket ?? defaultSocket;
    this.setTimer = options.setTimer ?? ((fn, ms) => setTimeout(fn, ms));
    this.clearTimer = options.clearTimer ?? ((handle) => clearTimeout(handle));
    this.onUnauthorized = options.onUnauthorized ?? (() => undefined);
  }

  // ---- REST ------------------------------------------------------------

  /** The repo → session → snapshot tree the sidebar renders. */
  tree(): Promise<RepoNode[]> {
    return this.json<RepoNode[]>("GET", "/tree");
  }

  /** Review requests since a cursor, for a window that was closed or asleep. */
  reviewRequests(
    cursor: { since?: number; afterId?: string } = {},
  ): Promise<ReviewRequest[]> {
    const query = new URLSearchParams();
    if (cursor.since !== undefined) {
      query.set("since", String(cursor.since));
    }
    if (cursor.afterId) {
      query.set("after_id", cursor.afterId);
    }
    const suffix = query.size > 0 ? `?${query.toString()}` : "";
    return this.json<ReviewRequest[]>("GET", `/review-requests${suffix}`);
  }

  /** One file as it stood on one side of a snapshot's diff, as text. */
  async snapshotContent(
    snapshotId: string,
    side: Side,
    path: string,
  ): Promise<string> {
    const query = new URLSearchParams({ side, path });
    const response = await this.request(
      "GET",
      `/snapshots/${encodeURIComponent(snapshotId)}/content?${query.toString()}`,
    );
    return await response.text();
  }

  /** A session's threads, each with its whole comment history. */
  threads(sessionId: string, status: ThreadQuery = "all"): Promise<Thread[]> {
    return this.json<Thread[]>(
      "GET",
      `/sessions/${encodeURIComponent(sessionId)}/threads?status=${status}`,
    );
  }

  /** the user's first comment on a line range, as a thread with one draft. */
  createThread(thread: NewThread): Promise<Thread> {
    return this.json<Thread>("POST", "/threads", thread);
  }

  /** Another draft on a thread that is already open. */
  addComment(threadId: string, body: string): Promise<Comment> {
    return this.json<Comment>(
      "POST",
      `/threads/${encodeURIComponent(threadId)}/comments`,
      { body },
    );
  }

  /** Edit a draft. The broker refuses anything already sent with a 409. */
  editComment(commentId: string, body: string): Promise<Comment> {
    return this.json<Comment>(
      "PATCH",
      `/comments/${encodeURIComponent(commentId)}`,
      { body },
    );
  }

  deleteComment(commentId: string): Promise<{ deleted: string }> {
    return this.json<{ deleted: string }>(
      "DELETE",
      `/comments/${encodeURIComponent(commentId)}`,
    );
  }

  resolveThread(threadId: string): Promise<Thread> {
    return this.json<Thread>(
      "POST",
      `/threads/${encodeURIComponent(threadId)}/resolve`,
    );
  }

  reopenThread(threadId: string): Promise<Thread> {
    return this.json<Thread>(
      "POST",
      `/threads/${encodeURIComponent(threadId)}/reopen`,
    );
  }

  /** Send one comment on its own, without waiting for a whole review. */
  sendNow(commentId: string): Promise<Delivery> {
    return this.json<Delivery>(
      "POST",
      `/comments/${encodeURIComponent(commentId)}/send-now`,
    );
  }

  /** Submit every unsent comment in a session as one review. */
  submitReview(
    sessionId: string,
    verdict: Verdict,
    summary: string | null = null,
  ): Promise<SubmittedReview> {
    return this.json<SubmittedReview>(
      "POST",
      `/sessions/${encodeURIComponent(sessionId)}/reviews`,
      { verdict, summary },
    );
  }

  /** Try a delivery that failed again, from the beginning. */
  retryDelivery(deliveryId: string): Promise<Delivery> {
    return this.json<Delivery>(
      "POST",
      `/deliveries/${encodeURIComponent(deliveryId)}/retry`,
    );
  }

  // ---- The event socket -------------------------------------------------

  /**
   * Subscribe to the broker's events until the returned handle is disposed.
   *
   * The socket says `hello` with this window's folders on every open, and
   * reconnects on any close with a backoff from 1 s to 30 s that resets as
   * soon as a connection comes up.
   */
  events(
    onEvent: (event: BrokerEvent) => void,
    folders: string[],
    onState: SocketStateListener = () => undefined,
  ): Disposable {
    let socket: SocketLike | null = null;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let delay = BACKOFF_MIN_MS;
    let disposed = false;
    // Set once the broker refuses the token: this socket is finished, and
    // only a new token (a fresh `events()` call) can start another.
    let refused = false;

    const report = (state: SocketState, detail?: string): void => {
      try {
        onState(state, detail);
      } catch {
        // A listener that throws must not take the socket down with it.
      }
    };

    const reconnect = (): void => {
      if (disposed || refused || timer !== null) {
        return;
      }
      const wait = delay;
      delay = Math.min(delay * 2, BACKOFF_MAX_MS);
      timer = this.setTimer(() => {
        timer = null;
        connect();
      }, wait);
    };

    const connect = (): void => {
      if (disposed || refused) {
        return;
      }
      const url = `${this.root.replace(/^http/, "ws")}/v1/events`;
      report("connecting");
      let opened: SocketLike;
      try {
        opened = this.createSocket(url, {
          headers: { Authorization: `Bearer ${this.token}` },
        });
      } catch (error) {
        report("closed", messageOf(error));
        reconnect();
        return;
      }
      socket = opened;
      opened.on("open", () => {
        delay = BACKOFF_MIN_MS;
        report("open");
        try {
          // Said on every connect, not just the first: the broker keeps no
          // memory of a socket that went away, so a reconnected window has
          // to name its folders again or it hears about none of them.
          opened.send(JSON.stringify({ type: "hello", folders }));
        } catch {
          // A socket that died between open and hello closes itself; the
          // close handler is what reconnects.
        }
      });
      opened.on("message", (data: unknown) => {
        let parsed: unknown;
        try {
          parsed = JSON.parse(String(data));
        } catch {
          return; // Not our protocol: there is nothing to report.
        }
        if (
          typeof parsed === "object" &&
          parsed !== null &&
          typeof (parsed as BrokerEvent).type === "string"
        ) {
          onEvent({
            type: (parsed as BrokerEvent).type,
            data: (parsed as BrokerEvent).data,
          });
        }
      });
      opened.on("unexpected-response", (_request, response) => {
        const status = response?.statusCode;
        if (status === 401) {
          // Retrying a token the broker has rejected only repeats the
          // rejection, so this socket stops here and the window is told.
          refused = true;
          report("unauthorized", "the broker rejected the token");
        } else {
          report("closed", `the broker refused the event socket: HTTP ${status}`);
        }
        // `ws` leaves the teardown to us once this event has a listener;
        // closing it here is what produces the `close` below.
        try {
          opened.close();
        } catch {
          // Already gone: the close handler still runs.
        }
      });
      // An error is reported but not retried on: a close always follows, and
      // that is where the retry lives. Retrying here too would schedule two
      // reconnects for one failure and halve the backoff.
      opened.on("error", (error) => {
        if (!refused) {
          // After a refusal the only error left is our own teardown, and
          // `unauthorized` is already the last word on this socket.
          report("closed", messageOf(error));
        }
      });
      opened.on("close", () => {
        if (socket === opened) {
          socket = null;
        }
        if (!refused) {
          report("closed");
        }
        reconnect();
      });
    };

    connect();

    return {
      dispose: () => {
        disposed = true;
        if (timer !== null) {
          this.clearTimer(timer);
          timer = null;
        }
        const open = socket;
        socket = null;
        if (open !== null) {
          try {
            open.close();
          } catch {
            // Already gone: nothing to close.
          }
        }
      },
    };
  }

  // ---- Plumbing ---------------------------------------------------------

  private async json<T>(
    method: string,
    path: string,
    body?: unknown,
  ): Promise<T> {
    const response = await this.request(method, path, body);
    if (response.status === 204) {
      return undefined as T;
    }
    return (await response.json()) as T;
  }

  private async request(
    method: string,
    path: string,
    body?: unknown,
  ): Promise<Response> {
    const headers: Record<string, string> = {
      Authorization: `Bearer ${this.token}`,
      Accept: "application/json",
    };
    const init: RequestInit = { method, headers };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(body);
    }
    const response = await this.fetchImpl(`${this.root}/v1${path}`, init);
    if (response.ok) {
      return response;
    }
    if (response.status === 401) {
      // The same refusal the socket gets, on the REST side: the window needs
      // a new token, and only one place has to decide how to ask for it.
      try {
        this.onUnauthorized("the broker rejected the token");
      } catch {
        // A listener that throws must not replace the broker's own error.
      }
    }
    throw await failureFor(response);
  }
}

/** Whatever a thrown value can say for itself. */
function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** Turn a refusal into the error the UI should see. */
async function failureFor(response: Response): Promise<BrokerError> {
  if (response.status === 401) {
    // A 401 has an empty body on purpose: there is nothing to read.
    return new NotConnectedError();
  }
  let message = `broker request failed: HTTP ${response.status}`;
  try {
    const body = (await response.json()) as { error?: unknown };
    if (body && typeof body.error === "string" && body.error) {
      message = body.error;
    }
  } catch {
    // Not JSON — the status is all we can say.
  }
  return new BrokerError(message, response.status);
}
