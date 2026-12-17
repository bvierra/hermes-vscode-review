import { describe, expect, it } from "vitest";

import type { RepoNode, SessionNode, SnapshotNode } from "../src/api";
import {
  doneMarkFor,
  DoneSessions,
  hideDone,
  snapshotIdsOf,
  type DoneStore,
} from "../src/donesessions";

function snap(id: string, created_at: number): SnapshotNode {
  return {
    id,
    seq: 1,
    created_at,
    files: [{ status: "M", path: "a.ts", old_path: null }],
    review_requested: false,
    note: null,
    overlap_with: [],
  };
}

function session(session_id: string, snapshots: SnapshotNode[]): SessionNode {
  return {
    session_id,
    title: session_id,
    kind: "cli",
    liveness: "live",
    task_id: null,
    board: null,
    snapshots,
  };
}

const repos: RepoNode[] = [
  {
    repo_root: "/r1",
    sessions: [
      session("A", [snap("S1", 100), snap("S2", 200)]),
      session("B", [snap("S3", 150)]),
    ],
  },
  { repo_root: "/r2", sessions: [session("C", [snap("S4", 300)])] },
];

describe("sessions marked done", () => {
  it("marks a session done at its newest snapshot", () => {
    expect(doneMarkFor(repos, "A")).toBe(200);
    expect(doneMarkFor(repos, "nope")).toBeUndefined();
  });

  it("hides a done session, and a repo left with nothing to show", () => {
    const shown = hideDone(repos, new Map([["A", 200], ["C", 300]]));
    expect(shown.map((repo) => repo.repo_root)).toEqual(["/r1"]);
    expect(shown[0].sessions.map((s) => s.session_id)).toEqual(["B"]);
  });

  it("brings a done session back when Hermes takes a newer snapshot", () => {
    const later: RepoNode[] = [
      {
        repo_root: "/r1",
        sessions: [session("A", [snap("S1", 100), snap("S2", 200), snap("S9", 201)])],
      },
    ];
    const shown = hideDone(later, new Map([["A", 200]]));
    expect(shown[0].sessions.map((s) => s.session_id)).toEqual(["A"]);
  });

  it("leaves the tree alone when nothing is done", () => {
    expect(hideDone(repos, new Map())).toEqual(repos);
  });

  it("lists the snapshots that belong to one session", () => {
    expect([...snapshotIdsOf(repos, "A")].sort()).toEqual(["S1", "S2"]);
    expect(snapshotIdsOf(repos, "nope").size).toBe(0);
  });

  it("remembers what was marked, and forgets sessions the broker no longer has", async () => {
    let saved: Record<string, number> = {};
    const store: DoneStore = {
      get: () => saved,
      update: async (value) => {
        saved = value;
      },
    };
    const done = new DoneSessions(store);
    await done.mark("A", 200);
    await done.mark("Z", 50);
    expect(new DoneSessions(store).marks().get("A")).toBe(200);
    await done.forgetAllBut(new Set(["A", "B"]));
    expect(saved).toEqual({ A: 200 });
  });
});
