import { describe, expect, it } from "vitest";

import { BrokerError, NotConnectedError } from "../src/api";
import type { Comment, RepoNode, Thread } from "../src/api";
import {
  CommentSync,
  InFlight,
  adviceFor,
  type DrawnComment,
  type DrawnThread,
  type PendingText,
} from "../src/commentsync";

function comment(overrides: Partial<Comment> = {}): Comment {
  return {
    id: "c_1",
    thread_id: "th_1",
    author: "reviewer",
    body: "this reads backwards",
    state: "draft",
    reason: null,
    created_at: 1700000000,
    updated_at: 1700000000,
    ...overrides,
  };
}

function thread(overrides: Partial<Thread> = {}): Thread {
  return {
    id: "th_1",
    session_id: "s_1",
    snapshot_id: "snap_1",
    path: "src/a.ts",
    side: "snapshot",
    start_line: 5,
    end_line: 7,
    anchor_text: "a",
    context_before: "",
    context_after: "",
    status: "open",
    created_at: 1700000000,
    comments: [comment()],
    ...overrides,
  };
}

function tree(snapshots: { id: string; paths: string[] }[]): RepoNode[] {
  return [
    {
      root: "/repo",
      name: "repo",
      sessions: [
        {
          session_id: "s_1",
          title: "a session",
          kind: "cli",
          liveness: "live",
          task_id: null,
          snapshots: snapshots.map((snapshot, index) => ({
            id: snapshot.id,
            seq: index + 1,
            created_at: 1700000000,
            files: snapshot.paths.map((path) => ({ path })),
            review_requested: true,
            note: null,
            overlap_with: [],
          })),
        },
      ],
    },
  ] as unknown as RepoNode[];
}

/** A `CommentsView` that records every call, so the loop can be read back. */
class FakeView {
  readonly calls: string[] = [];
  readonly threads = new Map<string, DrawnThread>();

  create(drawn: DrawnThread): void {
    this.calls.push(`create ${drawn.record.id}`);
    this.threads.set(drawn.record.id, drawn);
  }

  update(drawn: DrawnThread): void {
    this.calls.push(`update ${drawn.record.id}`);
    this.threads.set(drawn.record.id, drawn);
  }

  dispose(threadId: string): void {
    this.calls.push(`dispose ${threadId}`);
    this.threads.delete(threadId);
  }

  labels(threadId: string): string[] {
    return (this.threads.get(threadId)?.comments ?? []).map(
      (one: DrawnComment) => one.label,
    );
  }

  /** The refused texts drawn on a thread, in the order they are shown. */
  pending(threadId: string): string[] {
    return (this.threads.get(threadId)?.pending ?? []).map((one) => one.text);
  }

  /** The handles the view would hang a Discard action off. */
  pendingIds(threadId: string): string[] {
    return (this.threads.get(threadId)?.pending ?? []).map((one) => one.id);
  }
}

/** Let every pending fetch in the loop get as far as it can. */
async function settle(): Promise<void> {
  await new Promise((resolve) => setTimeout(resolve, 0));
}

const URI = "hermes-snap://snap_1/snapshot/src/a.ts";
const REF = { snapshotId: "snap_1", side: "snapshot", path: "src/a.ts" } as const;

describe("adviceFor", () => {
  it("says how to connect, whichever action hit the missing token", () => {
    expect(adviceFor(new NotConnectedError())).toEqual({
      kind: "info",
      text: 'not connected. Run "Hermes Review: Connect".',
    });
  });

  it("passes a refusal on as information and anything else as an error", () => {
    expect(adviceFor(new BrokerError("the lines moved", 400))).toEqual({
      kind: "info",
      text: "the lines moved",
    });
    expect(adviceFor(new Error("socket hang up"))).toEqual({
      kind: "error",
      text: "socket hang up",
    });
    expect(adviceFor("odd")).toEqual({ kind: "error", text: "odd" });
  });
});

describe("CommentSync", () => {
  it("draws the threads of a tracked document", async () => {
    const view = new FakeView();
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () => [thread()],
    });

    await sync.track(URI, REF);

    expect(view.calls).toEqual(["create th_1"]);
    expect(view.threads.get("th_1")?.uri).toBe(URI);
  });

  it("updates a changed thread in place rather than drawing a second one", async () => {
    const view = new FakeView();
    let status: Thread["status"] = "open";
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () => [thread({ status })],
    });
    await sync.track(URI, REF);

    status = "resolved";
    await sync.onEvent({ type: "thread.updated", data: { session_id: "s_1" } });

    expect(view.calls).toEqual(["create th_1", "update th_1"]);
    expect(view.threads.size).toBe(1);
    expect(view.threads.get("th_1")?.resolved).toBe(true);
  });

  it("converges the labels on a resync to the refetched comments", async () => {
    const view = new FakeView();
    let state: Comment["state"] = "draft";
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () => [thread({ comments: [comment({ state })] })],
    });
    await sync.track(URI, REF);
    expect(view.labels("th_1")).toEqual(["Pending"]);

    state = "delivered";
    await sync.onEvent({ type: "resync", data: null });

    expect(view.labels("th_1")).toEqual(["Delivered"]);
  });

  it("disposes the threads of a document that was closed", async () => {
    const view = new FakeView();
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () => [thread()],
    });
    await sync.track(URI, REF);

    sync.forget(URI);

    expect(view.calls).toEqual(["create th_1", "dispose th_1"]);
  });

  it("draws the threads of a snapshot that only exists after the event", async () => {
    const view = new FakeView();
    let snapshots = [{ id: "snap_1", paths: ["src/a.ts"] }];
    const sync = new CommentSync({
      view,
      tree: async () => tree(snapshots),
      threads: async () => [thread(), thread({ id: "th_2", snapshot_id: "snap_2" })],
    });
    const laterUri = "hermes-snap://snap_2/snapshot/src/a.ts";
    await sync.track(laterUri, { ...REF, snapshotId: "snap_2" });
    expect(view.calls).toEqual([]);

    snapshots = [
      { id: "snap_1", paths: ["src/a.ts"] },
      { id: "snap_2", paths: ["src/a.ts"] },
    ];
    await sync.onEvent({ type: "snapshot.created", data: { session_id: "s_1" } });

    expect(view.calls).toEqual(["create th_2"]);
    expect(await sync.factsFor("snap_2")).toEqual({
      sessionId: "s_1",
      paths: ["src/a.ts"],
    });
  });

  it("disposes threads whose snapshot dropped out of the tree", async () => {
    const view = new FakeView();
    let snapshots = [{ id: "snap_1", paths: ["src/a.ts"] }];
    const sync = new CommentSync({
      view,
      tree: async () => tree(snapshots),
      threads: async () => [thread()],
    });
    await sync.track(URI, REF);

    snapshots = [];
    await sync.onEvent({ type: "session.updated", data: { session_id: "s_1" } });

    expect(view.calls).toEqual(["create th_1", "dispose th_1"]);
  });

  it("asks for a session's threads once while a fetch is in flight", async () => {
    const view = new FakeView();
    let asked = 0;
    let release: (threads: Thread[]) => void = () => undefined;
    const sync = new CommentSync({
      view,
      tree: async () =>
        tree([{ id: "snap_1", paths: ["src/a.ts", "src/b.ts"] }]),
      threads: async () => {
        asked += 1;
        return await new Promise<Thread[]>((resolve) => {
          release = resolve;
        });
      },
    });

    const first = sync.track(URI, REF);
    const second = sync.track("hermes-snap://snap_1/snapshot/src/b.ts", {
      ...REF,
      path: "src/b.ts",
    });
    await settle();
    release([thread()]);
    await Promise.all([first, second]);

    expect(asked).toBe(1);
  });

  it("drops a fetch that started before the threads were invalidated", async () => {
    const view = new FakeView();
    const pending: ((threads: Thread[]) => void)[] = [];
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () =>
        await new Promise<Thread[]>((resolve) => {
          pending.push(resolve);
        }),
    });

    const stale = sync.track(URI, REF);
    await settle();
    sync.invalidateThreads("s_1");
    const fresh = sync.redrawAll();
    await settle();
    expect(pending).toHaveLength(2);

    // The pre-invalidation fetch lands last, and must not win.
    pending[1]([thread({ comments: [comment({ state: "delivered" })] })]);
    pending[0]([thread({ comments: [comment({ state: "draft" })] })]);
    await Promise.all([stale, fresh]);

    expect(view.labels("th_1")).toEqual(["Delivered"]);
  });

  it("fetches a session once for a burst of delivery events", async () => {
    const view = new FakeView();
    let asked = 0;
    const scheduled: { run: () => void; ms: number }[] = [];
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () => {
        asked += 1;
        return [thread()];
      },
      schedule: (run, ms) => scheduled.push({ run, ms }),
    });
    await sync.track(URI, REF);
    expect(asked).toBe(1);

    for (const commentId of ["c_1", "c_2", "c_3"]) {
      await sync.onEvent({
        type: "delivery.updated",
        data: { session_id: "s_1", comment_ids: [commentId], state: "queued" },
      });
    }

    expect(asked).toBe(1);
    expect(scheduled).toHaveLength(1);
    expect(scheduled[0].ms).toBeGreaterThan(0);

    scheduled[0].run();
    await settle();
    expect(asked).toBe(2);
  });

  // The payload below is the field set `post_ack` publishes, copied from the
  // broker: it is the only announcement that knows *how* a delivery arrived,
  // and the labels are unreachable unless it also names the comments.
  for (const [how, label] of [
    ["steer", "Delivered (mid-turn)"],
    ["next-turn", "Delivered (new turn)"],
  ] as const) {
    it(`says a delivery acked ${how} reads ${label}`, async () => {
      const view = new FakeView();
      let state: Comment["state"] = "queued";
      const sync = new CommentSync({
        view,
        tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
        threads: async () => [thread({ comments: [comment({ state })] })],
        schedule: (run) => run(),
      });
      await sync.track(URI, REF);
      expect(view.labels("th_1")).toEqual(["Queued"]);

      state = "delivered";
      await sync.onEvent({
        type: "delivery.updated",
        data: {
          delivery_id: "d_1",
          session_id: "s_1",
          state: "delivered",
          how,
          reason: null,
          route_how: null,
          routed_at: null,
          comment_ids: ["c_1"],
        },
      });
      await settle();

      expect(view.labels("th_1")).toEqual([label]);
    });
  }

  it("forgets the deliveries it remembered on a resync", async () => {
    const view = new FakeView();
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () => [thread()],
      schedule: (run) => run(),
    });
    await sync.track(URI, REF);
    await sync.onEvent({
      type: "delivery.updated",
      data: { session_id: "s_1", comment_ids: ["c_1"], state: "failed" },
    });
    expect(sync.deliveryOf("c_1")).toBeDefined();

    await sync.onEvent({ type: "resync", data: null });

    expect(sync.deliveryOf("c_1")).toBeUndefined();
  });

  it("keeps the text when the broker refuses a new comment", async () => {
    const view = new FakeView();
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () => [thread()],
    });

    const outcome = await sync.submitComment("the lines moved", async () => {
      throw new BrokerError("anchor no longer matches", 400);
    });

    expect(outcome.kind).toBe("keep-pending");
    expect(outcome).toMatchObject({ text: "the lines moved" });
    if (outcome.kind === "keep-pending") {
      // The caller shows this the way every other action shows a refusal.
      expect(adviceFor(outcome.error).text).toBe("anchor no longer matches");
    }
  });

  it("logs a drawing failure from the debounced redraw rather than losing it", async () => {
    const unhandled: unknown[] = [];
    const onUnhandled = (reason: unknown): void => {
      unhandled.push(reason);
    };
    process.on("unhandledRejection", onUnhandled);
    const errors: unknown[] = [];
    const view = new FakeView();
    let scheduled: (() => void) | undefined;
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () => [thread()],
      onFetchError: (error) => errors.push(error),
      schedule: (run) => {
        scheduled = run;
      },
    });
    await sync.track(URI, REF);
    view.update = () => {
      throw new Error("the thread is gone");
    };

    await sync.onEvent({
      type: "delivery.updated",
      data: { session_id: "s_1", comment_ids: ["c_1"], state: "queued" },
    });
    scheduled?.();
    await settle();
    await settle();

    try {
      expect(errors).toHaveLength(1);
      expect(unhandled).toEqual([]);
    } finally {
      process.off("unhandledRejection", onUnhandled);
    }
  });

  it("keeps refused text on an existing thread through every later redraw", async () => {
    const view = new FakeView();
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () => [thread()],
      schedule: (run) => run(),
    });
    await sync.track(URI, REF);

    const outcome = await sync.submitComment(
      "the lines moved",
      async () => {
        throw new BrokerError("anchor no longer matches", 400);
      },
      "th_1",
    );
    expect(outcome.kind).toBe("keep-pending");
    expect(view.pending("th_1")).toEqual(["the lines moved"]);

    await sync.onEvent({ type: "thread.updated", data: { session_id: "s_1" } });
    expect(view.pending("th_1")).toEqual(["the lines moved"]);

    await sync.onEvent({ type: "resync", data: null });
    expect(view.pending("th_1")).toEqual(["the lines moved"]);

    await sync.submitComment("the lines moved", async () => ({ session_id: "s_1" }), "th_1");
    expect(view.pending("th_1")).toEqual([]);
  });

  it("hands the view held text it can keep, not the loop's own array", async () => {
    const view = new FakeView();
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () => [thread()],
      schedule: (run) => run(),
    });
    await sync.track(URI, REF);

    await sync.submitComment(
      "the lines moved",
      async () => {
        throw new BrokerError("anchor no longer matches", 400);
      },
      "th_1",
    );
    const handed = view.threads.get("th_1")?.pending as PendingText[];
    expect(handed.map((one) => one.text)).toEqual(["the lines moved"]);

    // A view that holds on to what it was given and edits it must not be
    // editing the words the loop is still holding for the user.
    handed.splice(0, handed.length);
    await sync.onEvent({ type: "resync", data: null });
    expect(view.pending("th_1")).toEqual(["the lines moved"]);
  });

  it("clears only the refused text a resend carried, not the rest", async () => {
    const view = new FakeView();
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () => [thread()],
    });
    await sync.track(URI, REF);

    const refuse = async (): Promise<never> => {
      throw new BrokerError("anchor no longer matches", 400);
    };
    await sync.submitComment("the lines moved", refuse, "th_1");
    await sync.submitComment("and this one too", refuse, "th_1");
    expect(view.pending("th_1")).toEqual(["the lines moved", "and this one too"]);

    // The user retypes the first one and the broker takes it this time. The
    // second is still unsaid, so it has to still be on screen.
    await sync.submitComment(
      "the lines moved",
      async () => ({ session_id: "s_1" }),
      "th_1",
    );
    expect(view.pending("th_1")).toEqual(["and this one too"]);
  });

  it("drops a refused text the user discards, for good", async () => {
    const view = new FakeView();
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () => [thread()],
    });
    await sync.track(URI, REF);

    const refuse = async (): Promise<never> => {
      throw new BrokerError("anchor no longer matches", 400);
    };
    await sync.submitComment("the lines moved", refuse, "th_1");
    await sync.submitComment("and this one too", refuse, "th_1");
    const [first] = view.pendingIds("th_1");

    await sync.discardPending("th_1", first);
    expect(view.pending("th_1")).toEqual(["and this one too"]);

    // Gone from the next redraw too, not just from the one discard drove.
    await sync.onEvent({ type: "thread.updated", data: { session_id: "s_1" } });
    expect(view.pending("th_1")).toEqual(["and this one too"]);
  });

  it("forgets refused text for a thread the broker no longer returns", async () => {
    const view = new FakeView();
    let threads: Thread[] = [thread()];
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () => threads,
    });
    await sync.track(URI, REF);

    await sync.submitComment(
      "the lines moved",
      async () => {
        throw new BrokerError("anchor no longer matches", 400);
      },
      "th_1",
    );
    expect(view.pending("th_1")).toEqual(["the lines moved"]);

    // The thread is deleted at the other end, so the next fetch drops it.
    threads = [];
    await sync.onEvent({ type: "thread.updated", data: { session_id: "s_1" } });
    expect(view.threads.has("th_1")).toBe(false);

    // The same id coming back into view must not bring the old text with it.
    threads = [thread()];
    await sync.onEvent({ type: "thread.updated", data: { session_id: "s_1" } });
    expect(view.pending("th_1")).toEqual([]);
  });

  it("refetches the session a sent comment landed in", async () => {
    const view = new FakeView();
    let asked = 0;
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () => {
        asked += 1;
        return [thread()];
      },
    });
    await sync.track(URI, REF);
    expect(asked).toBe(1);

    const outcome = await sync.submitComment("looks wrong", async () => ({
      session_id: "s_1",
    }));

    expect(outcome).toEqual({ kind: "sent" });
    expect(asked).toBe(2);
  });

  it("leaves what is drawn alone when the broker cannot be reached", async () => {
    const view = new FakeView();
    let reachable = true;
    const sync = new CommentSync({
      view,
      tree: async () => tree([{ id: "snap_1", paths: ["src/a.ts"] }]),
      threads: async () => {
        if (!reachable) {
          throw new Error("offline");
        }
        return [thread()];
      },
    });
    await sync.track(URI, REF);

    reachable = false;
    await sync.onEvent({ type: "thread.updated", data: { session_id: "s_1" } });

    expect(view.calls).toEqual(["create th_1"]);
  });
});

describe("InFlight", () => {
  it("runs one operation per key while the first is still going", async () => {
    const inFlight = new InFlight();
    let runs = 0;
    let release: () => void = () => undefined;
    const work = async () => {
      runs += 1;
      await new Promise<void>((resolve) => {
        release = resolve;
      });
    };

    const first = inFlight.run("c_1", work);
    const second = inFlight.run("c_1", work);
    release();
    await Promise.all([first, second]);

    expect(runs).toBe(1);
  });

  it("lets the key go again once the operation has finished", async () => {
    const inFlight = new InFlight();
    let runs = 0;
    const work = async () => {
      runs += 1;
    };

    await inFlight.run("c_1", work);
    await inFlight.run("c_1", work);
    await inFlight.run("c_2", work);

    expect(runs).toBe(3);
  });

  it("frees the key when the operation throws", async () => {
    const inFlight = new InFlight();
    let runs = 0;

    await expect(
      inFlight.run("c_1", async () => {
        runs += 1;
        throw new Error("no");
      }),
    ).rejects.toThrow("no");
    await inFlight.run("c_1", async () => {
      runs += 1;
    });

    expect(runs).toBe(2);
  });
});
