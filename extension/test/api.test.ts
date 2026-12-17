import { beforeEach, describe, expect, it } from "vitest";

import { BrokerApi, BrokerError, NotConnectedError } from "../src/api";

type Call = { url: string; init: RequestInit };

/** A `fetch` that records what it was asked and answers from a queue. */
function stubFetch(answers: Response[]): {
  fetch: typeof fetch;
  calls: Call[];
} {
  const calls: Call[] = [];
  const queue = [...answers];
  const fetchImpl = (async (input: any, init: any = {}) => {
    calls.push({ url: String(input), init });
    const next = queue.shift();
    if (next === undefined) {
      throw new Error(`unexpected request: ${String(input)}`);
    }
    return next;
  }) as unknown as typeof fetch;
  return { fetch: fetchImpl, calls };
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function api(answers: Response[]) {
  const stub = stubFetch(answers);
  return {
    broker: new BrokerApi("http://127.0.0.1:47913", "tok", {
      fetch: stub.fetch,
    }),
    calls: stub.calls,
  };
}

describe("BrokerApi requests", () => {
  let headers: Headers;

  beforeEach(() => {
    headers = new Headers();
  });

  /** Every request-making method, with a call that exercises it once. */
  const everyMethod: Array<[string, (broker: BrokerApi) => Promise<unknown>]> = [
    ["tree", (b) => b.tree()],
    ["reviewRequests", (b) => b.reviewRequests({ since: 1 })],
    ["snapshotContent", (b) => b.snapshotContent("SN1", "base", "a.py")],
    ["threads", (b) => b.threads("S1")],
    [
      "createThread",
      (b) =>
        b.createThread({
          snapshot_id: "SN1",
          path: "a.py",
          side: "snapshot",
          start_line: 1,
          end_line: 1,
          anchor_text: "x",
          context_before: "",
          context_after: "",
          body: "hm",
        }),
    ],
    ["addComment", (b) => b.addComment("T1", "more")],
    ["editComment", (b) => b.editComment("C1", "edited")],
    ["deleteComment", (b) => b.deleteComment("C1")],
    ["resolveThread", (b) => b.resolveThread("T1")],
    ["reopenThread", (b) => b.reopenThread("T1")],
    ["sendNow", (b) => b.sendNow("C1")],
    ["submitReview", (b) => b.submitReview("S1", "looks_good", "ok")],
    ["retryDelivery", (b) => b.retryDelivery("D1")],
  ];

  it.each(everyMethod)(
    "carries Authorization: Bearer <t> on %s",
    async (_name, invoke) => {
      const { broker, calls } = api([json({})]);
      await invoke(broker);
      expect(calls).toHaveLength(1);
      headers = new Headers(calls[0].init.headers as Record<string, string>);
      expect(headers.get("Authorization")).toBe("Bearer tok");
    },
  );

  it("puts every route under /v1 of the base URL", async () => {
    const { broker, calls } = api([json([])]);
    await broker.tree();
    expect(calls[0].url).toBe("http://127.0.0.1:47913/v1/tree");
  });

  it("tolerates a base URL with a trailing slash", async () => {
    const stub = stubFetch([json([])]);
    const broker = new BrokerApi("http://127.0.0.1:47913/", "tok", {
      fetch: stub.fetch,
    });
    await broker.tree();
    expect(stub.calls[0].url).toBe("http://127.0.0.1:47913/v1/tree");
  });
});

describe("BrokerApi failures", () => {
  it("throws NotConnectedError on a 401 with an empty body", async () => {
    const { broker } = api([new Response(null, { status: 401 })]);
    await expect(broker.tree()).rejects.toBeInstanceOf(NotConnectedError);
  });

  it("throws BrokerError carrying the broker's error text", async () => {
    const { broker } = api([json({ error: "unknown session: S1" }, 404)]);
    await expect(broker.threads("S1")).rejects.toThrowError(
      /unknown session: S1/,
    );
    const { broker: other } = api([json({ error: "nope" }, 409)]);
    await expect(other.sendNow("C1")).rejects.toBeInstanceOf(BrokerError);
  });

  it("tells its listener when a request is refused for the token", async () => {
    const stub = stubFetch([
      new Response(null, { status: 401 }),
      json({ error: "nope" }, 409),
    ]);
    const refusals: Array<string | undefined> = [];
    const broker = new BrokerApi("http://127.0.0.1:47913", "tok", {
      fetch: stub.fetch,
      onUnauthorized: (detail) => refusals.push(detail),
    });
    await expect(broker.tree()).rejects.toBeInstanceOf(NotConnectedError);
    expect(refusals).toHaveLength(1);
    await expect(broker.sendNow("C1")).rejects.toBeInstanceOf(BrokerError);
    expect(refusals).toHaveLength(1);
  });

  it("reports the status when a failure body is not JSON", async () => {
    const { broker } = api([new Response("boom", { status: 500 })]);
    await expect(broker.tree()).rejects.toThrowError(/500/);
  });
});

describe("BrokerApi routes", () => {
  it("posts {verdict, summary} to /v1/sessions/S1/reviews", async () => {
    const { broker, calls } = api([
      json({ review: { id: "R1" }, delivery: { id: "D1" } }),
    ]);
    const out = await broker.submitReview("S1", "changes_requested", "fix it");
    expect(calls[0].url).toBe(
      "http://127.0.0.1:47913/v1/sessions/S1/reviews",
    );
    expect(calls[0].init.method).toBe("POST");
    expect(JSON.parse(String(calls[0].init.body))).toEqual({
      verdict: "changes_requested",
      summary: "fix it",
    });
    expect(out.review.id).toBe("R1");
  });

  it("reads threads with status=all", async () => {
    const { broker, calls } = api([json([])]);
    await broker.threads("S1", "all");
    expect(calls[0].url).toBe(
      "http://127.0.0.1:47913/v1/sessions/S1/threads?status=all",
    );
  });

  it("reads snapshot content as text, with side and path", async () => {
    const { broker, calls } = api([
      new Response("hello\n", { headers: { "content-type": "text/plain" } }),
    ]);
    const text = await broker.snapshotContent("SN1", "base", "a b/c.py");
    expect(text).toBe("hello\n");
    expect(calls[0].url).toBe(
      "http://127.0.0.1:47913/v1/snapshots/SN1/content?side=base&path=a+b%2Fc.py",
    );
  });

  it("encodes path ids that are not URL-safe", async () => {
    const { broker, calls } = api([json({})]);
    await broker.resolveThread("T 1/2");
    expect(calls[0].url).toBe(
      "http://127.0.0.1:47913/v1/threads/T%201%2F2/resolve",
    );
  });

  it("pages review requests with since and after_id", async () => {
    const { broker, calls } = api([json([]), json([])]);
    await broker.reviewRequests();
    expect(calls[0].url).toBe("http://127.0.0.1:47913/v1/review-requests");
    await broker.reviewRequests({ since: 12.5, afterId: "SN1" });
    expect(calls[1].url).toBe(
      "http://127.0.0.1:47913/v1/review-requests?since=12.5&after_id=SN1",
    );
  });

  it("creates a thread, adds, edits and deletes comments", async () => {
    const { broker, calls } = api([
      json({ id: "T1" }),
      json({ id: "C2" }),
      json({ id: "C2" }),
      json({ deleted: "C2" }),
    ]);
    await broker.createThread({
      snapshot_id: "SN1",
      path: "a.py",
      side: "snapshot",
      start_line: 3,
      end_line: 4,
      anchor_text: "x",
      context_before: "",
      context_after: "",
      body: "hm",
    });
    expect(calls[0].url).toBe("http://127.0.0.1:47913/v1/threads");
    expect(JSON.parse(String(calls[0].init.body)).snapshot_id).toBe("SN1");

    await broker.addComment("T1", "more");
    expect(calls[1].url).toBe(
      "http://127.0.0.1:47913/v1/threads/T1/comments",
    );
    expect(JSON.parse(String(calls[1].init.body))).toEqual({ body: "more" });

    await broker.editComment("C2", "edited");
    expect(calls[2].init.method).toBe("PATCH");
    expect(calls[2].url).toBe("http://127.0.0.1:47913/v1/comments/C2");

    await broker.deleteComment("C2");
    expect(calls[3].init.method).toBe("DELETE");
  });

  it("sends one comment, reopens a thread and retries a delivery", async () => {
    const { broker, calls } = api([json({ id: "D1" }), json({}), json({})]);
    await broker.sendNow("C1");
    expect(calls[0].url).toBe(
      "http://127.0.0.1:47913/v1/comments/C1/send-now",
    );
    await broker.reopenThread("T1");
    expect(calls[1].url).toBe("http://127.0.0.1:47913/v1/threads/T1/reopen");
    await broker.retryDelivery("D1");
    expect(calls[2].url).toBe(
      "http://127.0.0.1:47913/v1/deliveries/D1/retry",
    );
    expect(calls[2].init.method).toBe("POST");
  });
});

describe("BrokerApi events", () => {
  it("says hello with its folders, then reports {type, data} events", async () => {
    const socket = new FakeSocket();
    const stub = stubFetch([]);
    const broker = new BrokerApi("http://127.0.0.1:47913", "tok", {
      fetch: stub.fetch,
      createSocket: (url, options) => {
        socket.url = url;
        socket.options = options;
        return socket;
      },
    });

    const seen: Array<{ type: string; data: unknown }> = [];
    const sub = broker.events((event) => seen.push(event), ["/home/b/x"]);

    expect(socket.url).toBe("ws://127.0.0.1:47913/v1/events");
    expect(socket.options?.headers?.Authorization).toBe("Bearer tok");

    socket.emit("open");
    expect(JSON.parse(socket.sent[0])).toEqual({
      type: "hello",
      folders: ["/home/b/x"],
    });

    socket.emit(
      "message",
      JSON.stringify({ type: "snapshot.created", data: { id: "SN1" } }),
    );
    expect(seen).toEqual([
      { type: "snapshot.created", data: { id: "SN1" } },
    ]);

    socket.emit("message", "not json");
    expect(seen).toHaveLength(1);

    sub.dispose();
    expect(socket.closed).toBe(true);
  });

  it("reconnects with a backoff that grows and is capped at 30 s", () => {
    const run = reconnectHarness();
    const sub = run.broker.events(() => undefined, []);

    for (let i = 0; i < 8; i += 1) {
      run.current().emit("close");
      run.fireTimer();
    }

    expect(run.delays[0]).toBe(1000);
    expect(run.delays[1]).toBeGreaterThan(run.delays[0]);
    expect(Math.max(...run.delays)).toBeLessThanOrEqual(30000);
    expect(run.delays[run.delays.length - 1]).toBe(30000);
    expect(run.sockets).toHaveLength(9);
    sub.dispose();
  });

  it("resets the backoff once a connection opens", () => {
    const run = reconnectHarness();
    const sub = run.broker.events(() => undefined, []);

    run.current().emit("close");
    run.fireTimer();
    run.current().emit("close");
    run.fireTimer();
    expect(run.delays).toEqual([1000, 2000]);

    run.current().emit("open");
    run.current().emit("close");
    expect(run.delays[run.delays.length - 1]).toBe(1000);
    sub.dispose();
  });
});

describe("BrokerApi socket state", () => {
  /** Run the events client with its state reported into an array. */
  function listen(run: ReturnType<typeof reconnectHarness>, folders: string[] = []) {
    const states: Array<[string, string | undefined]> = [];
    const sub = run.broker.events(
      () => undefined,
      folders,
      (state, detail) => states.push([state, detail]),
    );
    return { states, sub };
  }

  it("reports connecting, open, failure and close", () => {
    const run = reconnectHarness();
    const { states, sub } = listen(run);

    expect(states[0]).toEqual(["connecting", undefined]);
    run.current().emit("open");
    expect(states[1]).toEqual(["open", undefined]);
    run.current().emit("error", new Error("boom"));
    expect(states[2]).toEqual(["closed", "boom"]);
    run.current().emit("close");
    expect(states[3][0]).toBe("closed");
    run.fireTimer();
    expect(states[4]).toEqual(["connecting", undefined]);

    sub.dispose();
  });

  it("reports a socket that cannot be created, and retries", () => {
    const run = reconnectHarness();
    run.failNext("no route to host");
    const { states, sub } = listen(run);

    expect(states[0]).toEqual(["connecting", undefined]);
    expect(states[1]).toEqual(["closed", "no route to host"]);
    expect(run.delays).toEqual([1000]);

    sub.dispose();
  });

  it("stops for good when the broker refuses the token, reporting once", () => {
    const run = reconnectHarness();
    const { states, sub } = listen(run);

    run.current().emit("unexpected-response", {}, { statusCode: 401 });
    // `ws` follows a refused upgrade with a close once the socket is torn down.
    run.current().emit("close");
    run.current().emit("close");

    expect(states.filter(([state]) => state === "unauthorized")).toHaveLength(1);
    expect(run.delays).toEqual([]);
    expect(run.sockets).toHaveLength(1);
    expect(run.current().closed).toBe(true);

    sub.dispose();
  });

  it("keeps reconnecting when the upgrade fails for another reason", () => {
    const run = reconnectHarness();
    const { states, sub } = listen(run);

    run.current().emit("unexpected-response", {}, { statusCode: 503 });
    expect(states[1][0]).toBe("closed");
    expect(String(states[1][1])).toMatch(/503/);
    run.current().emit("close");
    expect(run.delays).toEqual([1000]);
    run.fireTimer();
    expect(run.sockets).toHaveLength(2);

    sub.dispose();
  });

  it("says hello with the current folders after every reconnect", () => {
    const run = reconnectHarness();
    const { sub } = listen(run, ["/home/b/x"]);

    run.current().emit("open");
    run.current().emit("close");
    run.fireTimer();
    run.current().emit("open");
    run.current().emit("close");
    run.fireTimer();
    run.current().emit("open");

    expect(run.sockets).toHaveLength(3);
    for (const socket of run.sockets) {
      expect(JSON.parse(socket.sent[0])).toEqual({
        type: "hello",
        folders: ["/home/b/x"],
      });
    }

    sub.dispose();
  });
});

/**
 * A client whose sockets and reconnect timer are driven by hand: every
 * connect hands out a fresh socket, and a scheduled retry only happens when
 * the test fires it.
 */
function reconnectHarness() {
  const sockets: FakeSocket[] = [];
  const delays: number[] = [];
  const pending: Array<() => void> = [];
  let failure: Error | null = null;
  const stub = stubFetch([]);
  const broker = new BrokerApi("http://127.0.0.1:47913", "tok", {
    fetch: stub.fetch,
    createSocket: () => {
      if (failure !== null) {
        const thrown = failure;
        failure = null;
        throw thrown;
      }
      const socket = new FakeSocket();
      sockets.push(socket);
      return socket;
    },
    setTimer: (fn, ms) => {
      delays.push(ms);
      pending.push(fn);
      return pending.length as unknown as ReturnType<typeof setTimeout>;
    },
    clearTimer: () => undefined,
  });
  return {
    broker,
    sockets,
    delays,
    current: () => sockets[sockets.length - 1],
    failNext: (message: string) => {
      failure = new Error(message);
    },
    fireTimer: () => {
      const next = pending.shift();
      if (next === undefined) {
        throw new Error("no reconnect was scheduled");
      }
      next();
    },
  };
}

/** The slice of the `ws` socket the client uses, driven by hand. */
class FakeSocket {
  url = "";
  options: { headers?: Record<string, string> } | undefined;
  sent: string[] = [];
  closed = false;
  private handlers = new Map<string, Array<(...args: any[]) => void>>();

  on(event: string, handler: (...args: any[]) => void): this {
    const existing = this.handlers.get(event) ?? [];
    existing.push(handler);
    this.handlers.set(event, existing);
    return this;
  }

  send(data: string): void {
    this.sent.push(data);
  }

  close(): void {
    this.closed = true;
  }

  emit(event: string, ...args: any[]): void {
    for (const handler of this.handlers.get(event) ?? []) {
      handler(...args);
    }
  }
}
