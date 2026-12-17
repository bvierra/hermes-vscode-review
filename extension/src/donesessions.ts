/**
 * Sessions the user has signed off on.
 *
 * Submitting a "Looks good" review marks its session done: its diff tabs
 * close and the sidebar stops listing it. A session is marked done at its
 * newest snapshot's broker timestamp, not at the window's clock, so the mark
 * means "done up to this snapshot": a newer snapshot — Hermes kept working —
 * brings the session back, and nothing new is ever hidden.
 *
 * Nothing here imports `vscode`; the store is a slice of a `Memento`.
 */

import type { RepoNode } from "./api";

/** The slice of `vscode.Memento` the marks are kept in. */
export interface DoneStore {
  get(): Record<string, number>;
  update(value: Record<string, number>): Promise<void>;
}

export class DoneSessions {
  constructor(private readonly store: DoneStore) {}

  /** Session id → the newest snapshot time it was marked done at. */
  marks(): ReadonlyMap<string, number> {
    return new Map(Object.entries(this.store.get() ?? {}));
  }

  async mark(sessionId: string, at: number): Promise<void> {
    await this.store.update({ ...(this.store.get() ?? {}), [sessionId]: at });
  }

  /**
   * Drop the marks of sessions the broker no longer has, so the list cannot
   * grow for as long as the window lives.
   */
  async forgetAllBut(present: ReadonlySet<string>): Promise<void> {
    const current = this.store.get() ?? {};
    const kept = Object.fromEntries(
      Object.entries(current).filter(([id]) => present.has(id)),
    );
    if (Object.keys(kept).length !== Object.keys(current).length) {
      await this.store.update(kept);
    }
  }
}

/** The mark a session gets when it is done now: its newest snapshot's time. */
export function doneMarkFor(
  repos: readonly RepoNode[],
  sessionId: string,
): number | undefined {
  for (const repo of repos) {
    for (const session of repo.sessions) {
      if (session.session_id === sessionId) {
        return session.snapshots.reduce(
          (newest, snapshot) => Math.max(newest, snapshot.created_at),
          0,
        );
      }
    }
  }
  return undefined;
}

/**
 * Every session in one repo, with the mark each would be closed at: closing a
 * repo closes its sessions, so the repo comes back with the first one that
 * takes a newer snapshot.
 */
export function sessionsOfRepo(
  repos: readonly RepoNode[],
  repoRoot: string,
): Map<string, number> {
  const marks = new Map<string, number>();
  for (const repo of repos) {
    if (repo.repo_root !== repoRoot) {
      continue;
    }
    for (const session of repo.sessions) {
      marks.set(
        session.session_id,
        session.snapshots.reduce(
          (newest, snapshot) => Math.max(newest, snapshot.created_at),
          0,
        ),
      );
    }
  }
  return marks;
}

/** The tree without done sessions, and without repos left with none. */
export function hideDone(
  repos: RepoNode[],
  done: ReadonlyMap<string, number>,
): RepoNode[] {
  if (done.size === 0) {
    return repos;
  }
  return repos
    .map((repo) => ({
      ...repo,
      sessions: repo.sessions.filter((session) => {
        const mark = done.get(session.session_id);
        return (
          mark === undefined ||
          session.snapshots.some((snapshot) => snapshot.created_at > mark)
        );
      }),
    }))
    .filter((repo) => repo.sessions.length > 0);
}

/** Every snapshot id the session has, to find the tabs that show it. */
export function snapshotIdsOf(
  repos: readonly RepoNode[],
  sessionId: string,
): Set<string> {
  const ids = new Set<string>();
  for (const repo of repos) {
    for (const session of repo.sessions) {
      if (session.session_id === sessionId) {
        for (const snapshot of session.snapshots) {
          ids.add(snapshot.id);
        }
      }
    }
  }
  return ids;
}

/** Every session id in the tree. */
export function sessionIdsOf(repos: readonly RepoNode[]): Set<string> {
  return new Set(
    repos.flatMap((repo) => repo.sessions.map((session) => session.session_id)),
  );
}
