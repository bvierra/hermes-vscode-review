import { describe, expect, it } from "vitest";

import type { RepoNode, ReviewRequest } from "../src/api";
import { openReviewRequest } from "../src/opener";
import { buildTree, findNode, parentIndex } from "../src/treemodel";

const ROOT = "/home/user/p/thing";

const repos = [
  {
    repo_root: ROOT,
    sessions: [
      {
        session_id: "sess_1",
        title: "Make the thing",
        kind: "cli",
        liveness: "live",
        task_id: null,
        board: null,
        snapshots: [
          {
            id: "snap_1",
            seq: 1,
            created_at: 1700000000,
            files: [
              { path: "a.ts", status: "M" },
              { path: "b.ts", status: "A" },
            ],
            review_requested: true,
            note: "ready",
            overlap_with: [],
          },
        ],
      },
    ],
  },
] as unknown as RepoNode[];

function request(overrides: Partial<ReviewRequest> = {}): ReviewRequest {
  return {
    snapshot_id: "snap_1",
    session_id: "sess_1",
    seq: 1,
    repo_root: ROOT,
    paths: null,
    files: [
      { path: "a.ts", status: "M" },
      { path: "b.ts", status: "A" },
    ],
    created_at: 1700000000,
    ...overrides,
  };
}

describe("finding a snapshot in the sidebar", () => {
  it("finds a snapshot row by id and walks back up to its repo", () => {
    const nodes = buildTree(repos);
    const snap = findNode(nodes, "snapshot:snap_1");
    expect(snap?.kind).toBe("snapshot");
    // Its children are the changed files, which is what the reviewer picks from.
    expect(snap?.children?.map((c) => c.file?.path)).toEqual(["a.ts", "b.ts"]);

    const parents = parentIndex(nodes);
    const session = parents.get(snap!.id);
    expect(session?.kind).toBe("session");
    expect(parents.get(session!.id)?.kind).toBe("repo");
    expect(parents.get(nodes[0].id)).toBeUndefined();
  });

  it("finds nothing for a snapshot the tree does not hold", () => {
    expect(findNode(buildTree(repos), "snapshot:nope")).toBeUndefined();
  });
});

describe("a review request shown in the sidebar", () => {
  it("reveals the snapshot and opens no diff", async () => {
    const revealed: string[] = [];
    const opened: string[] = [];
    await openReviewRequest(request(), {
      folders: [ROOT],
      openDiff: async (_l, _r, title) => {
        opened.push(title);
      },
      showMessage: () => {},
      revealSnapshot: async (req) => {
        revealed.push(req.snapshot_id);
      },
    });
    expect(revealed).toEqual(["snap_1"]);
    expect(opened).toEqual([]);
  });

  it("still says when a named path is not in the snapshot", async () => {
    const messages: string[] = [];
    await openReviewRequest(request({ paths: ["gone.ts"] }), {
      folders: [ROOT],
      openDiff: async () => {},
      showMessage: (text) => {
        messages.push(text);
      },
      revealSnapshot: async () => {},
    });
    expect(messages.some((m) => m.includes("gone.ts"))).toBe(true);
  });

  it("leaves a request for another window's repo alone", async () => {
    const revealed: string[] = [];
    await openReviewRequest(request(), {
      folders: ["/home/user/p/other"],
      openDiff: async () => {},
      showMessage: () => {},
      revealSnapshot: async (req) => {
        revealed.push(req.snapshot_id);
      },
    });
    expect(revealed).toEqual([]);
  });
});
