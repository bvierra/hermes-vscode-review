import { describe, expect, it } from "vitest";

import { TreeCache } from "../src/treecache";

/** A fetch whose answers are handed out in whatever order the test wants. */
function deferredFetches() {
  const pending: { resolve: (value: string) => void }[] = [];
  const fetch = (): Promise<string> =>
    new Promise<string>((resolve) => {
      pending.push({ resolve });
    });
  return { pending, fetch };
}

describe("the cached tree", () => {
  it("fetches once and serves the answer from then on", async () => {
    let calls = 0;
    const cache = new TreeCache(async () => {
      calls += 1;
      return `answer ${calls}`;
    });
    expect(await cache.get()).toBe("answer 1");
    expect(await cache.get()).toBe("answer 1");
    expect(calls).toBe(1);
  });

  it("does not let a slow old fetch overwrite a newer one", async () => {
    const { pending, fetch } = deferredFetches();
    const cache = new TreeCache(fetch);

    const first = cache.get();
    cache.invalidate();
    const second = cache.get();
    expect(pending).toHaveLength(2);

    // The newer fetch answers first, then the older one lands late.
    pending[1].resolve("new");
    expect(await second).toBe("new");
    pending[0].resolve("old");
    await first;

    expect(await cache.get()).toBe("new");
  });

  it("asks again after it is invalidated", async () => {
    let calls = 0;
    const cache = new TreeCache(async () => {
      calls += 1;
      return `answer ${calls}`;
    });
    expect(await cache.get()).toBe("answer 1");
    cache.invalidate();
    expect(await cache.get()).toBe("answer 2");
    expect(calls).toBe(2);
  });

  it("tries again after a fetch rejects, instead of latching the failure", async () => {
    let calls = 0;
    const cache = new TreeCache(async () => {
      calls += 1;
      if (calls === 1) {
        throw new Error("broker is down");
      }
      return "answer";
    });

    await expect(cache.get()).rejects.toThrow("broker is down");
    // No invalidate in between: the next read is a plain retry.
    expect(await cache.get()).toBe("answer");
    expect(calls).toBe(2);
  });

  it("lets a stale rejection alone when a refresh has moved on", async () => {
    const pending: { reject: (error: Error) => void; resolve: (value: string) => void }[] =
      [];
    const cache = new TreeCache<string>(
      () =>
        new Promise<string>((resolve, reject) => {
          pending.push({ resolve, reject });
        }),
    );

    const first = cache.get();
    cache.invalidate();
    const second = cache.get();

    pending[0].reject(new Error("stale failure"));
    await expect(first).rejects.toThrow("stale failure");
    // The newer fetch is still the pending one, so it still answers.
    pending[1].resolve("new");
    expect(await second).toBe("new");
    expect(pending).toHaveLength(2);
  });

  it("gives a caller that waited on the stale fetch the newer answer", async () => {
    const { pending, fetch } = deferredFetches();
    const cache = new TreeCache(fetch);

    const first = cache.get();
    cache.invalidate();
    const second = cache.get();

    // The stale fetch answers first; its caller must not be told "old".
    pending[0].resolve("old");
    pending[1].resolve("new");
    expect(await second).toBe("new");
    expect(await first).toBe("new");
  });

  it("hands a value to accept only while it is still the current one", async () => {
    // What accepts a tree also prunes what the window remembers about the
    // snapshots in it, so a stale answer reaching it would delete details a
    // newer tree has just earned.
    const { pending, fetch } = deferredFetches();
    const accepted: string[] = [];
    const cache = new TreeCache(fetch, (value) => accepted.push(value));

    const first = cache.get();
    cache.invalidate();
    const second = cache.get();
    pending[0].resolve("stale");
    pending[1].resolve("new");

    expect(await second).toBe("new");
    expect(await first).toBe("new");
    expect(accepted).toEqual(["new"]);
  });

  it("accepts each value a plain sequence of fetches produces", async () => {
    let calls = 0;
    const accepted: string[] = [];
    const cache = new TreeCache(
      async () => {
        calls += 1;
        return `answer ${calls}`;
      },
      (value) => accepted.push(value),
    );
    await cache.get();
    await cache.get();
    cache.invalidate();
    await cache.get();
    expect(accepted).toEqual(["answer 1", "answer 2"]);
  });
});
