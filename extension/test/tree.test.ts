import { describe, expect, it } from "vitest";

import type { RepoNode } from "../src/api";
import {
  buildTree,
  pruneDetails,
  snapshotDetailOf,
  type TreeNode,
} from "../src/treemodel";

function repo(overrides: Partial<RepoNode> = {}): RepoNode {
  return {
    repo_root: "/home/user/p/w/projects/thing",
    sessions: [],
    ...overrides,
  } as RepoNode;
}

function session(overrides: Record<string, unknown> = {}): never {
  return {
    session_id: "sess_1",
    title: "Make the thing",
    kind: "kanban",
    liveness: "live",
    task_id: "t_1",
    board: "default",
    snapshots: [],
    ...overrides,
  } as never;
}

function snapshot(overrides: Record<string, unknown> = {}): never {
  return {
    id: "snap_1",
    seq: 1,
    created_at: 1700000000,
    files: [{ path: "a.ts", status: "M" }],
    review_requested: false,
    note: null,
    overlap_with: [],
    ...overrides,
  } as never;
}

function kids(node: TreeNode | undefined): TreeNode[] {
  return node?.children ?? [];
}

describe("building sidebar nodes from the broker's tree", () => {
  it("nests repo → session → snapshot → file", () => {
    const nodes = buildTree([
      repo({ sessions: [session({ snapshots: [snapshot()] })] }),
    ]);
    expect(nodes).toHaveLength(1);
    expect(nodes[0].kind).toBe("repo");
    expect(nodes[0].label).toBe("thing");
    expect(nodes[0].description).toBe("/home/user/p/w/projects/thing");

    const sess = kids(nodes[0])[0];
    expect(sess.kind).toBe("session");
    expect(sess.label).toBe("Make the thing");
    expect(sess.description).toContain("kanban");
    expect(sess.description).toContain("live");

    const snap = kids(sess)[0];
    expect(snap.kind).toBe("snapshot");
    expect(snap.label).toBe("#1");

    const file = kids(snap)[0];
    expect(file.kind).toBe("file");
    expect(file.label).toBe("a.ts");
    expect(file.description).toBe("M");
    expect(file.file).toEqual({ path: "a.ts", status: "M" });
    expect(file.snapshotId).toBe("snap_1");
    expect(file.seq).toBe(1);
    expect(file.repoRoot).toBe("/home/user/p/w/projects/thing");
  });

  it("stars a snapshot whose turn asked for review and shows its note", () => {
    const nodes = buildTree([
      repo({
        sessions: [
          session({
            snapshots: [
              snapshot({ review_requested: true, note: "please look at the parser" }),
            ],
          }),
        ],
      }),
    ]);
    const snap = kids(kids(nodes[0])[0])[0];
    expect(snap.label).toBe("#1 ★");
    expect(snap.description).toContain("please look at the parser");
    expect(snap.description).toContain("1 file");
  });

  it("warns when another session changed the same tree, naming it", () => {
    const nodes = buildTree([
      repo({
        sessions: [
          session({ snapshots: [snapshot({ overlap_with: ["sess_2"] })] }),
          session({
            session_id: "sess_2",
            title: "The other one",
            snapshots: [snapshot({ id: "snap_2" })],
          }),
        ],
      }),
    ]);
    const snap = kids(kids(nodes[0])[0])[0];
    expect(snap.label).toBe(
      "#1 ⚠ another session changed this tree (The other one)",
    );
  });

  it("falls back to the session id when the overlapping session is unknown", () => {
    const nodes = buildTree([
      repo({ sessions: [session({ snapshots: [snapshot({ overlap_with: ["ghost"] })] })] }),
    ]);
    const snap = kids(kids(nodes[0])[0])[0];
    expect(snap.label).toContain("(ghost)");
  });

  it("gives every node an id of its own", () => {
    const nodes = buildTree([
      repo({
        sessions: [
          session({
            snapshots: [
              snapshot({
                files: [
                  { path: "a.ts", status: "M" },
                  { path: "a.ts", status: "D" },
                ],
              }),
            ],
          }),
        ],
      }),
    ]);
    const ids: string[] = [];
    const walk = (list: TreeNode[]): void => {
      for (const node of list) {
        ids.push(node.id);
        walk(node.children ?? []);
      }
    };
    walk(nodes);
    expect(new Set(ids).size).toBe(ids.length);
  });
});

/**
 * The tree route serves exactly these fields — `id, seq, created_at, files,
 * review_requested, note, overlap_with` — while the snapshot event serves the
 * whole snapshot record. Both fixtures are written out by hand, field for
 * field, from what the broker's dataclasses hold.
 */
const TREE_JSON: unknown = [
  {
    repo_root: "/home/user/p/w/projects/thing",
    sessions: [
      {
        session_id: "sess_1",
        title: "Make the thing",
        kind: "kanban",
        liveness: "live",
        task_id: "t_1",
        board: "default",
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
            note: null,
            overlap_with: [],
          },
        ],
      },
    ],
  },
];

const SNAPSHOT_EVENT_JSON: unknown = {
  id: "snap_1",
  session_id: "sess_1",
  seq: 1,
  tree_oid: "0".repeat(40),
  base_commit: "1".repeat(40),
  prev_snapshot_id: null,
  created_at: 1700000000,
  turn_id: "turn_1",
  files: [
    { path: "a.ts", status: "M" },
    { path: "b.ts", status: "A" },
  ],
  review_requested: true,
  note: null,
  base_moved: true,
  paths: null,
  truncated: true,
  total_files: 42,
};

describe("the badges that need more than the tree route serves", () => {
  it("shows no badge and no overflow row from the tree alone", () => {
    const nodes = buildTree(TREE_JSON as RepoNode[]);
    const snap = kids(kids(nodes[0])[0])[0];
    expect(snap.label).toBe("#1 ★");
    expect(snap.description).toContain("2 files");
    const rows = kids(snap);
    expect(rows).toHaveLength(2);
    expect(rows.every((row) => row.kind === "file")).toBe(true);
  });

  it("reads the base move and the left-out files off the snapshot record", () => {
    const detail = snapshotDetailOf(SNAPSHOT_EVENT_JSON);
    expect(detail).toEqual({
      id: "snap_1",
      base_moved: true,
      truncated: true,
      total_files: 42,
    });
    const nodes = buildTree(TREE_JSON as RepoNode[], new Map([[detail!.id, detail!]]));
    const snap = kids(kids(nodes[0])[0])[0];
    expect(snap.label).toBe("#1 ★ base moved");
    expect(snap.description).toContain("42 files");
    const rows = kids(snap);
    expect(rows).toHaveLength(3);
    expect(rows[2].kind).toBe("more");
    expect(rows[2].label).toBe("+40 more files (not listed)");
  });

  it("leaves out the extra row when nothing was actually left out", () => {
    const detail = {
      id: "snap_1",
      base_moved: false,
      truncated: true,
      total_files: 2,
    };
    const nodes = buildTree(TREE_JSON as RepoNode[], new Map([[detail.id, detail]]));
    const rows = kids(kids(kids(nodes[0])[0])[0]);
    expect(rows).toHaveLength(2);
    expect(rows.every((row) => row.kind === "file")).toBe(true);
  });

  it("keeps only the details of snapshots the tree still shows", () => {
    const details = new Map([
      ["snap_1", { id: "snap_1", base_moved: true, truncated: false, total_files: 2 }],
      ["gone", { id: "gone", base_moved: true, truncated: false, total_files: 9 }],
    ]);
    const nodes = buildTree(TREE_JSON as RepoNode[], details);

    pruneDetails(details, nodes);

    expect([...details.keys()]).toEqual(["snap_1"]);
  });

  it("keeps everything when the tree could not be read", () => {
    const details = new Map([
      ["snap_1", { id: "snap_1", base_moved: true, truncated: false, total_files: 2 }],
    ]);
    // An empty tree is what a broker that is down looks like; dropping the
    // details then would lose the badges the next refresh needs.
    pruneDetails(details, []);
    expect([...details.keys()]).toEqual(["snap_1"]);
  });

  it("ignores anything that is not a snapshot record", () => {
    expect(snapshotDetailOf(null)).toBeUndefined();
    expect(snapshotDetailOf({ seq: 1 })).toBeUndefined();
    expect(snapshotDetailOf({ id: "snap_2" })).toEqual({
      id: "snap_2",
      base_moved: false,
      truncated: false,
      total_files: 0,
    });
  });
});
