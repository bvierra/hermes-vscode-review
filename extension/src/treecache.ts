/**
 * A value fetched once and held until something says it is out of date.
 *
 * The sidebar refreshes on every snapshot, so a refresh routinely overtakes a
 * fetch that is still in flight. Each fetch carries the generation it started
 * in, and an answer from an older generation is dropped rather than cached:
 * otherwise the slower, older tree lands last and sticks until the next event.
 *
 * No `vscode` here, so the ordering is unit tested directly.
 */
export class TreeCache<T> {
  private value: T | undefined;
  private pending: Promise<T> | undefined;
  private generation = 0;

  /**
   * `accept` is run on a value the moment it becomes the current one, and
   * never on a stale one. Work that reads a fetched value *and* changes
   * something outside it — pruning what the window remembers about the
   * snapshots in a tree, say — belongs here rather than inside `fetch`,
   * where a slow older answer would still do it after a newer tree landed.
   */
  constructor(
    private readonly fetch: () => Promise<T>,
    private readonly accept?: (value: T) => void,
  ) {}

  /** Throw away what we have, and whatever is in flight for it. */
  invalidate(): void {
    this.generation += 1;
    this.value = undefined;
    this.pending = undefined;
  }

  async get(): Promise<T> {
    if (this.value !== undefined) {
      return this.value;
    }
    if (this.pending === undefined) {
      this.pending = this.load();
    }
    return await this.pending;
  }

  private async load(): Promise<T> {
    const generation = this.generation;
    let value: T;
    try {
      value = await this.fetch();
    } catch (error) {
      // A failed fetch must not become the cached answer: leaving the rejected
      // promise in place would make every later read fail the same way until
      // something invalidated it. The generation check keeps a late failure
      // from clearing a fetch that a refresh has already started.
      if (generation === this.generation) {
        this.pending = undefined;
      }
      throw error;
    }
    if (generation !== this.generation) {
      // Stale: a refresh happened while this was in flight. Whoever waited on
      // it gets the newer answer rather than the one that is already wrong.
      return await this.get();
    }
    this.value = value;
    this.pending = undefined;
    this.accept?.(value);
    return value;
  }
}
