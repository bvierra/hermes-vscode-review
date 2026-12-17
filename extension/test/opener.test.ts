import { describe, expect, it } from "vitest";

import type { ReviewRequest } from "../src/api";
import {
  BURST_WINDOW_SECONDS,
  DiffBudget,
  MAX_AUTO_DIFFS,
  PENDING_WINDOW_SECONDS,
  SeenLedger,
  decideRequest,
  filesOf,
  openPendingRequests,
  openReviewRequest,
  requestTargetsFolders,
} from "../src/opener";
import { parseSnapUri, type SnapUriParts } from "../src/snapuri";

function request(overrides: Partial<ReviewRequest> = {}): ReviewRequest {
  return {
    snapshot_id: "snap_1",
    session_id: "sess_1",
    seq: 7,
    repo_root: "/home/user/p/w/projects/thing",
    paths: null,
    files: [
      { path: "a.ts", status: "M" },
      { path: "b.ts", status: "A" },
    ],
    created_at: 1700000000,
    ...overrides,
  };
}

/** A recorder for the two side effects the opener is allowed to have. */
function recorder(folders: string[]) {
  const diffs: { title: string; left: string; right: string }[] = [];
  const messages: string[] = [];
  return {
    diffs,
    messages,
    deps: {
      folders,
      openDiff: async (
        left: SnapUriParts,
        right: SnapUriParts,
        title: string,
      ) => {
        diffs.push({
          title,
          left: `${parseSnapUri(left).side}:${parseSnapUri(left).path}`,
          right: `${parseSnapUri(right).side}:${parseSnapUri(right).path}`,
        });
      },
      showMessage: (text: string) => {
        messages.push(text);
      },
    },
  };
}

describe("which window acts on a review request", () => {
  const root = "/home/user/p/w/projects/thing";

  it("acts when a folder is the repo root or holds it", () => {
    expect(requestTargetsFolders(request(), [root])).toBe(true);
    expect(
      requestTargetsFolders(request(), ["/home/user/p/w/projects"]),
    ).toBe(true);
    expect(requestTargetsFolders(request(), ["/other", root])).toBe(true);
  });

  it("does not act on a sibling whose name merely starts the same", () => {
    expect(
      requestTargetsFolders(request(), ["/home/user/p/w/projects/thing-2"]),
    ).toBe(false);
    expect(
      requestTargetsFolders(
        request({ repo_root: "/home/user/p/w/projects/thingy" }),
        [root],
      ),
    ).toBe(false);
  });

  it("is case-sensitive, as the WSL filesystem is", () => {
    expect(
      requestTargetsFolders(request(), ["/home/user/p/w/projects/Thing"]),
    ).toBe(false);
  });

  it("does not act when this window has no folders", () => {
    expect(requestTargetsFolders(request(), [])).toBe(false);
  });
});

describe("what a window does with a request that reaches it", () => {
  const root = "/home/user/p/w/projects/thing";

  it("neither opens nor remembers a request for a repo it does not hold", () => {
    const seen = new Set<string>();
    expect(decideRequest(request(), ["/home/user/p/w/projects/other"], seen)).toEqual({
      open: false,
      remember: false,
    });
  });

  it("opens a native Windows request in the window holding that folder", () => {
    const seen = new Set<string>();
    const winRequest = request({ repo_root: "C:/Users/u/repo" });
    expect(decideRequest(winRequest, ["C:/Users/u/repo"], seen)).toEqual({
      open: true,
      remember: true,
    });
    expect(decideRequest(winRequest, ["c:\\Users\\u"], seen)).toEqual({
      open: true,
      remember: true,
    });
    expect(decideRequest(winRequest, ["C:/Users/u/repo2"], seen)).toEqual({
      open: false,
      remember: false,
    });
  });

  it("opens and remembers a request for the repo it holds, once", () => {
    const seen = new Set<string>();
    const first = decideRequest(request(), [root], seen);
    expect(first).toEqual({ open: true, remember: true });
    seen.add("snap_1");
    expect(decideRequest(request(), [root], seen)).toEqual({
      open: false,
      remember: false,
    });
  });
});

describe("opening the diffs of a review request", () => {
  it("opens every changed file when the request named no paths", async () => {
    const rec = recorder(["/home/user/p/w/projects/thing"]);
    await openReviewRequest(request(), rec.deps);
    expect(rec.diffs.map((d) => d.title)).toEqual(["a.ts (#7)", "b.ts (#7)"]);
    expect(rec.diffs[1].left).toBe("none:b.ts");
    expect(rec.messages).toEqual([]);
  });

  it("opens only the named paths when the request named some", async () => {
    const rec = recorder(["/home/user/p/w/projects/thing"]);
    await openReviewRequest(request({ paths: ["b.ts"] }), rec.deps);
    expect(rec.diffs.map((d) => d.title)).toEqual(["b.ts (#7)"]);
  });

  it("ignores a request for another window's repo", async () => {
    const rec = recorder(["/home/user/p/w/projects/other"]);
    await openReviewRequest(request(), rec.deps);
    expect(rec.diffs).toEqual([]);
  });

  it("stops at ten diffs and says how many are left", async () => {
    const files = Array.from({ length: 13 }, (_, i) => ({
      path: `f${i}.ts`,
      status: "M",
    }));
    const rec = recorder(["/home/user/p/w/projects/thing"]);
    await openReviewRequest(request({ files }), rec.deps);
    expect(rec.diffs).toHaveLength(MAX_AUTO_DIFFS);
    expect(rec.messages).toEqual(["+3 more in Hermes Reviews"]);
  });
});

describe("the ten-diff cap over a burst of requests", () => {
  const folders = ["/home/user/p/w/projects/thing"];

  function manyFiles(count: number, prefix: string) {
    return Array.from({ length: count }, (_, i) => ({
      path: `${prefix}${i}.ts`,
      status: "M",
    }));
  }

  function store(initial: string[] = []) {
    let saved = initial;
    return {
      remembered: () => saved,
      get: () => saved,
      set: async (ids: string[]) => {
        saved = ids;
      },
    };
  }

  it("caps the whole activation sweep, not each request in it", async () => {
    const api = {
      reviewRequests: async () => [
        request({ snapshot_id: "snap_1", files: manyFiles(6, "a") }),
        request({ snapshot_id: "snap_2", files: manyFiles(6, "b") }),
        request({ snapshot_id: "snap_3", files: manyFiles(6, "c") }),
      ],
    } as never;
    const rec = recorder(folders);
    await openPendingRequests(api, {
      ...rec.deps,
      now: () => 2000,
      seen: store(),
    });
    expect(rec.diffs).toHaveLength(MAX_AUTO_DIFFS);
    expect(rec.messages).toEqual(["+8 more in Hermes Reviews"]);
  });

  it("counts a live request against the same burst as the sweep", async () => {
    const budget = new DiffBudget(MAX_AUTO_DIFFS, () => 1000);
    const api = {
      reviewRequests: async () => [request({ files: manyFiles(8, "a") })],
    } as never;
    const rec = recorder(folders);
    await openPendingRequests(api, {
      ...rec.deps,
      now: () => 2000,
      seen: store(),
      budget,
    });
    expect(rec.diffs).toHaveLength(8);

    await openReviewRequest(
      request({ snapshot_id: "snap_2", files: manyFiles(5, "b") }),
      { ...rec.deps, budget },
    );
    budget.flush(rec.deps.showMessage);
    expect(rec.diffs).toHaveLength(MAX_AUTO_DIFFS);
    expect(rec.messages).toEqual(["+3 more in Hermes Reviews"]);
  });

  it("starts a fresh budget once the burst is over", async () => {
    let now = 1000;
    const budget = new DiffBudget(MAX_AUTO_DIFFS, () => now);
    const rec = recorder(folders);
    await openReviewRequest(request({ files: manyFiles(10, "a") }), {
      ...rec.deps,
      budget,
    });
    expect(rec.diffs).toHaveLength(10);

    now += BURST_WINDOW_SECONDS + 1;
    await openReviewRequest(
      request({ snapshot_id: "snap_2", files: manyFiles(4, "b") }),
      { ...rec.deps, budget },
    );
    budget.flush(rec.deps.showMessage);
    expect(rec.diffs).toHaveLength(14);
    expect(rec.messages).toEqual([]);
  });
});

describe("the pending requests opened at activation", () => {
  const folders = ["/home/user/p/w/projects/thing"];

  function store(initial: string[] = []) {
    let saved = initial;
    return {
      remembered: () => saved,
      get: () => saved,
      set: async (ids: string[]) => {
        saved = ids;
      },
    };
  }

  it("asks only for the last ten minutes and opens what it finds", async () => {
    const asked: { since?: number }[] = [];
    const api = {
      reviewRequests: async (cursor: { since?: number }) => {
        asked.push(cursor);
        return [request()];
      },
    } as never;
    const rec = recorder(folders);
    const seen = store();
    await openPendingRequests(api, {
      ...rec.deps,
      now: () => 2000,
      seen,
    });
    expect(asked).toEqual([{ since: 2000 - PENDING_WINDOW_SECONDS }]);
    expect(rec.diffs).toHaveLength(2);
    expect(seen.remembered()).toEqual(["snap_1"]);
  });

  it("does not open a snapshot this window already opened", async () => {
    const api = {
      reviewRequests: async () => [request(), request({ snapshot_id: "snap_2" })],
    } as never;
    const rec = recorder(folders);
    await openPendingRequests(api, {
      ...rec.deps,
      now: () => 2000,
      seen: store(["snap_1"]),
    });
    expect(rec.diffs.map((d) => d.title)).toEqual(["a.ts (#7)", "b.ts (#7)"]);
  });

  it("skips requests for repos this window does not hold", async () => {
    const api = {
      reviewRequests: async () => [request({ repo_root: "/elsewhere" })],
    } as never;
    const rec = recorder(folders);
    const seen = store();
    await openPendingRequests(api, { ...rec.deps, now: () => 2000, seen });
    expect(rec.diffs).toEqual([]);
    expect(seen.remembered()).toEqual([]);
  });

  it("stays quiet when the broker cannot be reached", async () => {
    const api = {
      reviewRequests: async () => {
        throw new Error("broker down");
      },
    } as never;
    const rec = recorder(folders);
    await expect(
      openPendingRequests(api, { ...rec.deps, now: () => 2000, seen: store() }),
    ).resolves.toBeUndefined();
    expect(rec.diffs).toEqual([]);
  });
});

describe("the ledger of what this window has opened", () => {
  function store(initial: string[] = []) {
    let saved = initial;
    return {
      remembered: () => saved,
      get: () => saved,
      set: async (ids: string[]) => {
        saved = ids;
      },
    };
  }

  it("lets exactly one caller claim a snapshot", () => {
    const ledger = new SeenLedger(store());
    expect(ledger.claim("snap_1")).toBe(true);
    expect(ledger.claim("snap_1")).toBe(false);
    expect(ledger.has("snap_1")).toBe(true);
  });

  it("keeps what another window recorded while this one was working", async () => {
    const saved = store(["snap_0"]);
    const ledger = new SeenLedger(saved);
    ledger.claim("snap_1");
    await saved.set(["snap_0", "snap_other"]);
    await ledger.persist();
    expect([...saved.remembered()].sort()).toEqual([
      "snap_0",
      "snap_1",
      "snap_other",
    ]);
  });

  it("does not replay a request a live event claimed mid-sweep", async () => {
    const ledger = new SeenLedger(store());
    const rec = recorder(["/home/user/p/w/projects/thing"]);
    const api = {
      reviewRequests: async () => {
        // The live event lands while the sweep is waiting on the broker.
        ledger.claim("snap_1");
        return [request()];
      },
    } as never;
    await openPendingRequests(api, {
      ...rec.deps,
      now: () => 2000,
      seen: store(),
      ledger,
    });
    expect(rec.diffs).toEqual([]);
  });
});

describe("a request whose named paths the snapshot does not hold", () => {
  const root = "/home/user/p/w/projects/thing";

  it("says so on screen instead of opening nothing in silence", async () => {
    const rec = recorder([root]);
    await openReviewRequest(
      request({ paths: ["capped.ts"] }),
      rec.deps,
    );
    expect(rec.diffs).toEqual([]);
    expect(rec.messages).toEqual([
      "capped.ts is not in the snapshot's listed files",
    ]);
  });

  it("still opens the paths it does hold, and names the one it does not", async () => {
    const rec = recorder([root]);
    await openReviewRequest(
      request({ paths: ["a.ts", "capped.ts"] }),
      rec.deps,
    );
    expect(rec.diffs).toHaveLength(1);
    expect(rec.messages).toEqual([
      "capped.ts is not in the snapshot's listed files",
    ]);
  });

  it("says nothing when every named path is there", async () => {
    const rec = recorder([root]);
    await openReviewRequest(request({ paths: ["a.ts", "b.ts"] }), rec.deps);
    expect(rec.diffs).toHaveLength(2);
    expect(rec.messages).toEqual([]);
  });
});

describe("the files a request asks about", () => {
  it("skips named paths the snapshot does not list, and says so once", () => {
    const logs: string[] = [];
    const files = filesOf(
      request({ paths: ["a.ts", "gone.ts", "also-gone.ts"] }),
      (message) => logs.push(message),
    );
    expect(files.map((file) => file.path)).toEqual(["a.ts"]);
    expect(logs).toHaveLength(1);
    expect(logs[0]).toContain("gone.ts");
    expect(logs[0]).toContain("also-gone.ts");
  });

  it("says nothing when every named path is listed", () => {
    const logs: string[] = [];
    const files = filesOf(request({ paths: ["b.ts"] }), (message) =>
      logs.push(message),
    );
    expect(files.map((file) => file.path)).toEqual(["b.ts"]);
    expect(logs).toEqual([]);
  });
});
