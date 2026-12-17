import { describe, expect, it } from "vitest";

import type { RepoNode, SessionNode } from "../src/api";
import { sessionsOfRepo } from "../src/donesessions";
import { DisplayNames, labelOf, nameKeyOf, type NameStore } from "../src/names";
import type { TreeNode } from "../src/treemodel";

function session(session_id: string, created: number[]): SessionNode {
  return {
    session_id,
    title: session_id,
    kind: "cli",
    liveness: "live",
    task_id: null,
    board: null,
    snapshots: created.map((created_at, i) => ({
      id: `${session_id}-${i}`,
      seq: i + 1,
      created_at,
      files: [],
      review_requested: false,
      note: null,
      overlap_with: [],
    })),
  };
}

const tree: TreeNode[] = [
  {
    kind: "repo",
    id: "repo:/r1",
    label: "r1",
    description: "/r1",
    repoRoot: "/r1",
    children: [
      {
        kind: "session",
        id: "session:A",
        label: "first message",
        sessionId: "A",
        repoRoot: "/r1",
        children: [{ kind: "snapshot", id: "snapshot:A1", label: "#1", sessionId: "A" }],
      },
    ],
  },
];

describe("renaming sidebar rows", () => {
  it("keys a repo by its root and a session by its id; nothing else is renamable", () => {
    expect(nameKeyOf(tree[0])).toBe("repo:/r1");
    expect(nameKeyOf(tree[0].children![0])).toBe("session:A");
    expect(nameKeyOf(tree[0].children![0].children![0])).toBeUndefined();
  });

  it("shows a chosen name in place of the label, and leaves the rest alone", () => {
    const names = new Map([["repo:/r1", "Plugin"], ["session:A", "VS Code work"]]);
    const [repo] = tree;
    const [sess] = repo.children!;
    expect(labelOf(repo, names)).toBe("Plugin");
    expect(labelOf(sess, names)).toBe("VS Code work");
    expect(labelOf(sess.children![0], names)).toBe("#1");
    expect(labelOf(repo, new Map())).toBe("r1");
  });

  it("stores a name, and clears it with an empty one", async () => {
    let saved: Record<string, string> = {};
    const store: NameStore = {
      get: () => saved,
      update: async (value) => {
        saved = value;
      },
    };
    const names = new DisplayNames(store);
    await names.set("session:A", "  VS Code work  ");
    expect(names.all().get("session:A")).toBe("VS Code work");
    await names.set("session:A", "   ");
    expect(saved).toEqual({});
  });
});

describe("closing a repo", () => {
  it("closes every session in it, each at its own newest snapshot", () => {
    const repos: RepoNode[] = [
      { repo_root: "/r1", sessions: [session("A", [100, 300]), session("B", [200])] },
      { repo_root: "/r2", sessions: [session("C", [50])] },
    ];
    expect(sessionsOfRepo(repos, "/r1")).toEqual(new Map([["A", 300], ["B", 200]]));
    expect(sessionsOfRepo(repos, "/nope").size).toBe(0);
  });
});
