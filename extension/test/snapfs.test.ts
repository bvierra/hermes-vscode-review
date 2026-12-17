import { describe, expect, it } from "vitest";

import {
  SNAP_SCHEME,
  diffFor,
  parseSnapUri,
  snapUri,
  type SnapUriParts,
} from "../src/snapuri";
import { BrokerError, type BrokerApi } from "../src/api";
import { SnapshotContentProvider } from "../src/snapfs";

describe("a snapshot whose content the broker has pruned", () => {
  it("says so in the pane, in words that are not a request failure", async () => {
    const provider = new SnapshotContentProvider(
      async () =>
        ({
          // Exactly what the broker answers once retention has taken the
          // snapshot's tree object away.
          snapshotContent: async () => {
            throw new BrokerError(
              "snapshot content is no longer available (pruned)",
              404,
            );
          },
        }) as unknown as BrokerApi,
    );

    const text = await provider.provideTextDocumentContent(
      snapUri("snap_1", "snapshot", "src/a.ts"),
    );

    expect(text).toBe(
      "(snapshot content is no longer available — it was pruned)",
    );
  });

  it("still reports any other failure as a failure", async () => {
    const provider = new SnapshotContentProvider(
      async () =>
        ({
          snapshotContent: async () => {
            throw new BrokerError("unknown path in this snapshot", 404);
          },
        }) as unknown as BrokerApi,
    );

    const text = await provider.provideTextDocumentContent(
      snapUri("snap_1", "snapshot", "src/a.ts"),
    );

    expect(text).toBe("(content not available: unknown path in this snapshot)");
  });
});

describe("the hermes-snap URI codec", () => {
  it("round trips a path with spaces, # and unicode", () => {
    const path = "src/a dir/wei#rd — ünïcode.ts";
    const uri = snapUri("snap_1", "snapshot", path);
    expect(uri.scheme).toBe(SNAP_SCHEME);
    expect(parseSnapUri(uri)).toEqual({
      snapshotId: "snap_1",
      side: "snapshot",
      path,
    });
  });

  it("keeps the path URI-encoded in the URI itself", () => {
    const uri = snapUri("snap_1", "base", "a b/c#d.ts");
    expect(uri.path).toBe("/snap_1/base/a%20b/c%23d.ts");
    expect(uri.path).not.toContain("#");
    expect(uri.path).not.toContain(" ");
  });

  it("carries the snapshot id and the side", () => {
    const uri = snapUri("snap_2", "base", "x.ts");
    expect(parseSnapUri(uri).snapshotId).toBe("snap_2");
    expect(parseSnapUri(uri).side).toBe("base");
    expect(parseSnapUri(snapUri("snap_2", "none", "x.ts")).side).toBe("none");
  });

  it("keeps the snapshot id's case when VS Code lowercases the authority", () => {
    // VS Code normalises a URI's authority to lowercase (it is a host name);
    // the broker's ids are case-sensitive, so `S1` must come back as `S1`.
    const uri = snapUri("S1", "snapshot", "README.md");
    const normalised = { ...uri, authority: uri.authority.toLowerCase() };
    expect(normalised.authority).toBe(uri.authority);
    expect(parseSnapUri(normalised).snapshotId).toBe("S1");
  });

  it("round trips a snapshot id that is not safe in a path segment", () => {
    const id = "snap/one two#x%y";
    const uri = snapUri(id, "base", "a.ts");
    const segment = uri.path.split("/")[1];
    expect(segment).not.toContain(" ");
    expect(segment).not.toContain("#");
    expect(parseSnapUri(uri).snapshotId).toBe(id);
    expect(parseSnapUri(uri).path).toBe("a.ts");
  });

  it("round trips a path with a leading slash-like segment untouched", () => {
    const path = "deep/nested/dir/file.name.with.dots.tsx";
    expect(parseSnapUri(snapUri("s", "base", path)).path).toBe(path);
  });

  it("refuses a URI that is not one of ours", () => {
    expect(() =>
      parseSnapUri({ scheme: "file", authority: "snap", path: "/s/base/x.ts" }),
    ).toThrow(/hermes-snap/);
    expect(() =>
      parseSnapUri({ scheme: SNAP_SCHEME, authority: "snap", path: "/s/sideways/x" }),
    ).toThrow(/side/);
    expect(() =>
      parseSnapUri({ scheme: SNAP_SCHEME, authority: "snap", path: "/base/x" }),
    ).toThrow(/snapshot/);
  });
});

describe("the diff pair a file status asks for", () => {
  const snapshotId = "snap_9";

  it("diffs base against the snapshot for a modification", () => {
    const diff = diffFor(snapshotId, 3, { path: "a.ts", status: "M" });
    expect(parseSnapUri(diff.left)).toEqual({
      snapshotId,
      side: "base",
      path: "a.ts",
    });
    expect(parseSnapUri(diff.right)).toEqual({
      snapshotId,
      side: "snapshot",
      path: "a.ts",
    });
    expect(diff.title).toBe("a.ts (#3)");
  });

  it("diffs empty against the snapshot for an addition", () => {
    const diff = diffFor(snapshotId, 1, { path: "new.ts", status: "A" });
    expect(parseSnapUri(diff.left).side).toBe("none");
    expect(parseSnapUri(diff.right)).toEqual({
      snapshotId,
      side: "snapshot",
      path: "new.ts",
    });
  });

  it("diffs base against empty for a deletion", () => {
    const diff = diffFor(snapshotId, 2, { path: "gone.ts", status: "D" });
    expect(parseSnapUri(diff.left)).toEqual({
      snapshotId,
      side: "base",
      path: "gone.ts",
    });
    expect(parseSnapUri(diff.right).side).toBe("none");
  });

  it("diffs the old path against the new one for a rename", () => {
    const diff = diffFor(snapshotId, 4, {
      path: "new/name.ts",
      status: "R",
      old_path: "old/name.ts",
    });
    expect(parseSnapUri(diff.left)).toEqual({
      snapshotId,
      side: "base",
      path: "old/name.ts",
    });
    expect(parseSnapUri(diff.right)).toEqual({
      snapshotId,
      side: "snapshot",
      path: "new/name.ts",
    });
    expect(diff.title).toBe("new/name.ts (#4)");
  });

  it("falls back to the new path when a rename lost its old one", () => {
    const diff = diffFor(snapshotId, 5, { path: "n.ts", status: "R" });
    expect(parseSnapUri(diff.left).path).toBe("n.ts");
  });

  it("treats an unknown or missing status as a modification", () => {
    expect(parseSnapUri(diffFor(snapshotId, 6, { path: "u.ts" }).left).side).toBe(
      "base",
    );
    expect(
      parseSnapUri(diffFor(snapshotId, 6, { path: "u.ts", status: "T" }).left)
        .side,
    ).toBe("base");
  });
});

describe("the snapshot content provider", () => {
  const api = (impl: (id: string, side: string, path: string) => Promise<string>) =>
    ({ snapshotContent: impl }) as never;

  it("serves what the broker has", async () => {
    const provider = new SnapshotContentProvider(async () =>
      api(async (id, side, path) => `${id}:${side}:${path}`),
    );
    const text = await provider.provideTextDocumentContent(
      snapUri("s1", "base", "a b.ts"),
    );
    expect(text).toBe("s1:base:a b.ts");
  });

  it("serves the empty side without asking the broker", async () => {
    let asked = false;
    const provider = new SnapshotContentProvider(async () => {
      asked = true;
      return api(async () => "no");
    });
    expect(
      await provider.provideTextDocumentContent(snapUri("s1", "none", "a.ts")),
    ).toBe("");
    expect(asked).toBe(false);
  });

  it("shows a one-line placeholder instead of throwing on any error", async () => {
    const provider = new SnapshotContentProvider(async () =>
      api(async () => {
        throw new Error("unknown path: sub/repo");
      }),
    );
    expect(
      await provider.provideTextDocumentContent(snapUri("s1", "base", "sub/repo")),
    ).toBe("(content not available: unknown path: sub/repo)");
  });

  it("shows a placeholder when the window is not connected at all", async () => {
    const provider = new SnapshotContentProvider(async () => undefined);
    expect(
      await provider.provideTextDocumentContent(snapUri("s1", "base", "a.ts")),
    ).toBe("(content not available: not connected to the Hermes review broker)");
  });
});

/** A URI as VS Code addresses its document: every component, in order. */
function uriString(parts: SnapUriParts): string {
  const query = parts.query ? `?${parts.query}` : "";
  const fragment = parts.fragment ? `#${parts.fragment}` : "";
  return `${parts.scheme}://${parts.authority}${parts.path}${query}${fragment}`;
}

describe("a placeholder is not the document forever", () => {
  /** A provider whose broker fails until `working` is set. */
  function failing() {
    const fired: string[] = [];
    const firedUris: string[] = [];
    const timers: { run: () => void; ms: number }[] = [];
    const state = { working: false };
    const provider = new SnapshotContentProvider(
      async () =>
        ({
          snapshotContent: async (id: string, side: string, path: string) => {
            if (!state.working) {
              throw new Error("broker is restarting");
            }
            return `${id}:${side}:${path}`;
          },
        }) as never,
      {
        changed: (uri) => {
          const ref = parseSnapUri(uri);
          fired.push(`${ref.snapshotId}:${ref.side}:${ref.path}`);
          firedUris.push(uriString(uri));
        },
        schedule: (run, ms) => {
          timers.push({ run, ms });
        },
      },
    );
    return { provider, fired, firedUris, timers, state };
  }

  it("asks for the exact URI the open document has, label and all", async () => {
    const { provider, firedUris, timers } = failing();
    const uri = snapUri("s1", "base", "a b/c#d.ts");
    expect(uri.query).not.toBe("");

    await provider.provideTextDocumentContent(uri);
    timers[0].run();

    // VS Code finds the document by the whole URI string: an event fired for
    // the same path without the query addresses no open document at all.
    expect(firedUris).toEqual([uriString(uri)]);
  });

  it("backs off and then gives up while the broker stays down", async () => {
    const { provider, fired, timers } = failing();
    const uri = snapUri("s1", "base", "a.ts");

    await provider.provideTextDocumentContent(uri);
    for (let attempt = 0; attempt < 3; attempt += 1) {
      expect(timers).toHaveLength(attempt + 1);
      timers[attempt].run();
      await provider.provideTextDocumentContent(uri);
    }

    expect(timers.map((timer) => timer.ms)).toEqual([2000, 5000, 15000]);
    expect(fired).toHaveLength(3);
  });

  it("starts the backoff over when the socket comes back", async () => {
    const { provider, timers } = failing();
    const uri = snapUri("s1", "base", "a.ts");

    await provider.provideTextDocumentContent(uri);
    for (let attempt = 0; attempt < 3; attempt += 1) {
      timers[attempt].run();
      await provider.provideTextDocumentContent(uri);
    }
    expect(timers).toHaveLength(3);

    provider.noteState("open");
    await provider.provideTextDocumentContent(uri);
    expect(timers.map((timer) => timer.ms)).toEqual([2000, 5000, 15000, 2000]);
  });

  it("starts the backoff over once the document loads", async () => {
    const { provider, timers, state } = failing();
    const uri = snapUri("s1", "base", "a.ts");

    await provider.provideTextDocumentContent(uri);
    timers[0].run();
    state.working = true;
    await provider.provideTextDocumentContent(uri);

    state.working = false;
    await provider.provideTextDocumentContent(uri);
    expect(timers.map((timer) => timer.ms)).toEqual([2000, 2000]);
  });

  it("does not retry while the token is refused or the socket is down", async () => {
    const { provider, timers } = failing();

    provider.noteState("unauthorized");
    await provider.provideTextDocumentContent(snapUri("s1", "base", "a.ts"));
    expect(timers).toEqual([]);

    provider.noteState("closed");
    await provider.provideTextDocumentContent(snapUri("s1", "base", "b.ts"));
    expect(timers).toEqual([]);
  });

  it("asks for the failed document again a moment later", async () => {
    const { provider, fired, timers, state } = failing();
    expect(
      await provider.provideTextDocumentContent(snapUri("s1", "base", "a b.ts")),
    ).toContain("content not available");
    expect(timers).toHaveLength(1);
    expect(timers[0].ms).toBeGreaterThan(0);

    state.working = true;
    timers[0].run();
    expect(fired).toEqual(["s1:base:a b.ts"]);
    expect(
      await provider.provideTextDocumentContent(snapUri("s1", "base", "a b.ts")),
    ).toBe("s1:base:a b.ts");
  });

  it("asks again on a resync, and only for what actually failed", async () => {
    const { provider, fired, state } = failing();
    await provider.provideTextDocumentContent(snapUri("s1", "base", "a.ts"));
    state.working = true;
    await provider.provideTextDocumentContent(snapUri("s1", "snapshot", "b.ts"));

    provider.retryFailed();
    expect(fired).toEqual(["s1:base:a.ts"]);

    // The fired document is re-read and loads this time, so a second resync
    // has nothing outstanding to ask for.
    await provider.provideTextDocumentContent(snapUri("s1", "base", "a.ts"));
    provider.retryFailed();
    expect(fired).toEqual(["s1:base:a.ts"]);
  });

  it("schedules nothing while the broker is answering", async () => {
    const { provider, timers, fired, state } = failing();
    state.working = true;
    await provider.provideTextDocumentContent(snapUri("s1", "base", "a.ts"));
    expect(timers).toEqual([]);
    expect(fired).toEqual([]);
  });
});
