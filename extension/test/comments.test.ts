import { describe, expect, it } from "vitest";

import type { Comment, RepoNode, Thread } from "../src/api";
import {
  CONTEXT_LINES,
  VERDICT_CHOICES,
  anchorFor,
  authorNameFor,
  commentablePaths,
  isCommentablePath,
  labelFor,
  newThreadFor,
  rememberDelivery,
  retryTargetFor,
  selectionLines,
  threadIsResolved,
  threadLabel,
  threadsForDocument,
  verdictFor,
  type DeliveryFacts,
  type DeliveryIndex,
} from "../src/commentmodel";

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
    session_id: "sess_1",
    snapshot_id: "snap_1",
    path: "src/a.ts",
    side: "snapshot",
    start_line: 2,
    end_line: 3,
    anchor_text: "two\nthree",
    context_before: "one",
    context_after: "four",
    status: "open",
    created_at: 1700000000,
    comments: [],
    ...overrides,
  };
}

describe("labelFor", () => {
  const rows: Array<[string, Comment, DeliveryFacts | undefined, string]> = [
    ["a draft", comment({ state: "draft" }), undefined, "Pending"],
    [
      "queued while the router decides",
      comment({ state: "queued" }),
      { route_how: "routing" },
      "Routing…",
    ],
    [
      "queued onto a card that was sent back",
      comment({ state: "queued" }),
      { route_how: "kanban:send-back" },
      "Queued (card sent back)",
    ],
    [
      "queued as a comment on a card",
      comment({ state: "queued" }),
      { route_how: "kanban:comment" },
      "Queued (for the card's next run)",
    ],
    ["queued with no route yet", comment({ state: "queued" }), undefined, "Queued"],
    [
      "queued with a route we do not know",
      comment({ state: "queued" }),
      { route_how: "carrier-pigeon" },
      "Queued",
    ],
    [
      "delivered mid-turn",
      comment({ state: "delivered" }),
      { how: "steer" },
      "Delivered (mid-turn)",
    ],
    [
      "delivered into a new turn",
      comment({ state: "delivered" }),
      { how: "next-turn" },
      "Delivered (new turn)",
    ],
    ["delivered, how unknown", comment({ state: "delivered" }), undefined, "Delivered"],
    [
      "delivered as a kanban follow-up",
      comment({ state: "delivered" }),
      { how: null, route_how: "kanban:comment" },
      "Delivered",
    ],
    [
      "delivered as a follow-up card, from the comment's own reason",
      comment({ state: "delivered", reason: "follow-up card t_1234" }),
      { how: null, route_how: "kanban:followup:t_1234" },
      "Delivered (follow-up card t_1234)",
    ],
    [
      "delivered as a follow-up card named only on the delivery",
      comment({ state: "delivered" }),
      { how: null, reason: "follow-up card t_99" },
      "Delivered (follow-up card t_99)",
    ],
    [
      "delivered mid-turn, whatever else the reason says",
      comment({ state: "delivered", reason: "follow-up card t_1234" }),
      { how: "steer" },
      "Delivered (mid-turn)",
    ],
    [
      "delivered with a reason that names no card",
      comment({ state: "delivered", reason: "sent along with the review" }),
      undefined,
      "Delivered",
    ],
    [
      "undelivered, reason from the delivery",
      comment({ state: "undelivered" }),
      { reason: "session is gone" },
      "Undelivered: session is gone",
    ],
    [
      "undelivered, reason from the comment after a reload",
      comment({ state: "undelivered", reason: "broker restarted" }),
      undefined,
      "Undelivered: broker restarted",
    ],
    [
      "undelivered, the comment's own reason over a remembered delivery",
      comment({ state: "undelivered", reason: "the session ended" }),
      { reason: "a reason from before the reconnect" },
      "Undelivered: the session ended",
    ],
    [
      "undelivered with no reason anywhere",
      comment({ state: "undelivered" }),
      undefined,
      "Undelivered: no reason given",
    ],
  ];

  for (const [name, subject, delivery, expected] of rows) {
    it(`labels ${name} as ${expected}`, () => {
      expect(labelFor(subject, delivery)).toBe(expected);
    });
  }

  it("falls back to the comment's own state when no delivery is known", () => {
    expect(labelFor(comment({ state: "queued" }))).toBe("Queued");
  });
});

describe("rememberDelivery", () => {
  it("maps every comment the delivery carries to its latest facts", () => {
    const index: DeliveryIndex = new Map();
    const touched = rememberDelivery(index, {
      delivery_id: "d_1",
      session_id: "sess_1",
      state: "queued",
      how: null,
      reason: null,
      comment_ids: ["c_1", "c_2"],
      route_how: "routing",
      routed_at: 1700000001,
    });
    expect(touched).toEqual(["c_1", "c_2"]);
    expect(index.get("c_1")?.route_how).toBe("routing");
    expect(index.get("c_2")?.id).toBe("d_1");
  });

  it("overwrites older facts for the same comment", () => {
    const index: DeliveryIndex = new Map();
    rememberDelivery(index, {
      delivery_id: "d_1",
      state: "queued",
      comment_ids: ["c_1"],
      route_how: "routing",
    });
    rememberDelivery(index, {
      delivery_id: "d_1",
      state: "delivered",
      how: "steer",
      comment_ids: ["c_1"],
    });
    expect(labelFor(comment({ state: "delivered" }), index.get("c_1"))).toBe(
      "Delivered (mid-turn)",
    );
  });

  it("ignores a payload that names no comments", () => {
    const index: DeliveryIndex = new Map();
    expect(rememberDelivery(index, { delivery_id: "d_1" })).toEqual([]);
    expect(rememberDelivery(index, null)).toEqual([]);
    expect(index.size).toBe(0);
  });
});

describe("threadsForDocument", () => {
  const threads = [
    thread({ id: "th_here" }),
    thread({ id: "th_other_side", side: "base" }),
    thread({ id: "th_other_path", path: "src/b.ts" }),
    thread({ id: "th_other_snapshot", snapshot_id: "snap_2" }),
  ];

  it("keeps only the threads on this snapshot, side and path", () => {
    const shown = threadsForDocument(threads, {
      snapshotId: "snap_1",
      side: "snapshot",
      path: "src/a.ts",
    });
    expect(shown.map((item) => item.id)).toEqual(["th_here"]);
  });

  it("shows nothing on the empty side of an added or deleted file", () => {
    expect(
      threadsForDocument(threads, {
        snapshotId: "snap_1",
        side: "none",
        path: "src/a.ts",
      }),
    ).toEqual([]);
  });
});

describe("thread rendering", () => {
  it("calls a resolved thread resolved and nothing else", () => {
    expect(threadIsResolved(thread({ status: "resolved" }))).toBe(true);
    expect(threadIsResolved(thread({ status: "outdated" }))).toBe(false);
    expect(threadIsResolved(thread({ status: "open" }))).toBe(false);
  });

  it("labels an outdated thread Outdated and leaves the others unlabelled", () => {
    expect(threadLabel(thread({ status: "outdated" }))).toBe("Outdated");
    expect(threadLabel(thread({ status: "open" }))).toBeUndefined();
    expect(threadLabel(thread({ status: "resolved" }))).toBeUndefined();
  });

  it("names Hermes and the reviewer the way the threads show them", () => {
    expect(authorNameFor("hermes")).toBe("Hermes");
    expect(authorNameFor("reviewer")).toBe("You");
  });
});

describe("commentable paths", () => {
  const repos: RepoNode[] = [
    {
      repo_root: "/home/user/p/thing",
      sessions: [
        {
          session_id: "sess_1",
          title: "Make the thing",
          kind: "kanban",
          liveness: "live",
          task_id: null,
          board: null,
          snapshots: [
            {
              id: "snap_1",
              seq: 1,
              created_at: 1700000000,
              files: [{ path: "src/a.ts" }, { path: "src/b.ts" }],
              review_requested: true,
              note: null,
              overlap_with: [],
            },
          ],
        },
      ],
    },
  ];

  it("indexes each snapshot's session and file list", () => {
    const index = commentablePaths(repos);
    expect(index.get("snap_1")?.sessionId).toBe("sess_1");
    expect(index.get("snap_1")?.paths).toEqual(["src/a.ts", "src/b.ts"]);
  });

  it("only allows commenting on a path the snapshot lists", () => {
    const paths = ["src/a.ts", "src/b.ts"];
    expect(isCommentablePath(paths, "src/a.ts")).toBe(true);
    expect(isCommentablePath(paths, "src/nope.ts")).toBe(false);
    // The document's path arrives with the URI's leading slash.
    expect(isCommentablePath(paths, "/src/a.ts")).toBe(true);
    expect(isCommentablePath(undefined, "src/a.ts")).toBe(false);
  });
});

describe("anchorFor", () => {
  const lines = ["one", "two", "three", "four", "five", "six", "seven", "eight"];

  it("takes the selected lines as the anchor, with three lines each side", () => {
    expect(CONTEXT_LINES).toBe(3);
    expect(anchorFor(lines, 5, 6)).toEqual({
      anchor_text: "five\nsix",
      context_before: "two\nthree\nfour",
      context_after: "seven\neight",
    });
  });

  it("takes what context there is at the top and the bottom of a file", () => {
    expect(anchorFor(lines, 1, 1)).toEqual({
      anchor_text: "one",
      context_before: "",
      context_after: "two\nthree\nfour",
    });
    expect(anchorFor(lines, 8, 8)).toEqual({
      anchor_text: "eight",
      context_before: "five\nsix\nseven",
      context_after: "",
    });
  });

  it("clamps a range that runs past the end of the document", () => {
    expect(anchorFor(lines, 8, 99).anchor_text).toBe("eight");
  });

  it("refuses a range with no text in it", () => {
    expect(() => anchorFor([], 1, 1)).toThrow(/no text/i);
    expect(() => anchorFor(lines, 0, 1)).toThrow(/line/i);
    expect(() => anchorFor(lines, 3, 2)).toThrow(/line/i);
  });
});

describe("newThreadFor", () => {
  const lines = ["one", "two", "three", "four", "five"];

  it("builds the request the broker takes, from the document and the range", () => {
    expect(
      newThreadFor(
        { snapshotId: "snap_1", side: "snapshot", path: "src/a.ts" },
        lines,
        { startLine: 2, endLine: 3 },
        "this reads backwards",
      ),
    ).toEqual({
      snapshot_id: "snap_1",
      path: "src/a.ts",
      side: "snapshot",
      start_line: 2,
      end_line: 3,
      anchor_text: "two\nthree",
      context_before: "one",
      context_after: "four\nfive",
      body: "this reads backwards",
    });
  });

  it("strips the URI's leading slash from the path it sends", () => {
    expect(
      newThreadFor(
        { snapshotId: "snap_1", side: "base", path: "/src/a.ts" },
        lines,
        { startLine: 1, endLine: 1 },
        "hm",
      ).path,
    ).toBe("src/a.ts");
  });

  it("refuses the empty side, which is not in any snapshot", () => {
    expect(() =>
      newThreadFor(
        { snapshotId: "snap_1", side: "none", path: "src/a.ts" },
        lines,
        { startLine: 1, endLine: 1 },
        "hm",
      ),
    ).toThrow(/side/i);
  });
});

describe("verdicts", () => {
  it("offers exactly the two verdicts, in order", () => {
    expect([...VERDICT_CHOICES]).toEqual(["Changes requested", "Looks good"]);
  });

  it("maps each label to its wire value", () => {
    expect(verdictFor("Changes requested")).toBe("changes_requested");
    expect(verdictFor("Looks good")).toBe("looks_good");
    expect(verdictFor("Ship it")).toBeUndefined();
    expect(verdictFor(undefined)).toBeUndefined();
  });
});

describe("retryTargetFor", () => {
  it("retries the delivery when its id is known", () => {
    expect(
      retryTargetFor(comment({ state: "undelivered" }), { id: "d_1" }),
    ).toEqual({ kind: "delivery", deliveryId: "d_1" });
  });

  it("sends the comment again when no delivery id survived the reload", () => {
    expect(retryTargetFor(comment({ state: "undelivered" }), undefined)).toEqual({
      kind: "send-now",
      commentId: "c_1",
    });
  });
});

describe("selectionLines", () => {
  it("counts the lines a selection covers, 1-based", () => {
    expect(
      selectionLines({
        start: { line: 4, character: 2 },
        end: { line: 6, character: 9 },
      }),
    ).toEqual({ startLine: 5, endLine: 7 });
  });

  it("leaves out a line the selection only reaches the start of", () => {
    expect(
      selectionLines({
        start: { line: 4, character: 0 },
        end: { line: 7, character: 0 },
      }),
    ).toEqual({ startLine: 5, endLine: 7 });
  });

  it("keeps a single line selected from its very start", () => {
    expect(
      selectionLines({
        start: { line: 4, character: 0 },
        end: { line: 4, character: 0 },
      }),
    ).toEqual({ startLine: 5, endLine: 5 });
  });
});
