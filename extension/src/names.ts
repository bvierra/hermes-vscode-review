/**
 * Names the user gives sidebar rows.
 *
 * A repo is keyed by its root and a session by its id, both stable for as
 * long as the broker knows them. The name lives in this window's global
 * state only: it is a label for the user, and Hermes never sees it.
 *
 * Nothing here imports `vscode`; the store is a slice of a `Memento`.
 */

import type { TreeNode } from "./treemodel";

/** The slice of `vscode.Memento` the names are kept in. */
export interface NameStore {
  get(): Record<string, string>;
  update(value: Record<string, string>): Promise<void>;
}

export class DisplayNames {
  constructor(private readonly store: NameStore) {}

  all(): ReadonlyMap<string, string> {
    return new Map(Object.entries(this.store.get() ?? {}));
  }

  /** Set a row's name; an empty or blank one puts the original back. */
  async set(key: string, name: string): Promise<void> {
    const next = { ...(this.store.get() ?? {}) };
    const trimmed = name.trim();
    if (trimmed) {
      next[key] = trimmed;
    } else {
      delete next[key];
    }
    await this.store.update(next);
  }
}

/** The key a row is named under, or undefined for a row that cannot be named. */
export function nameKeyOf(node: TreeNode): string | undefined {
  if (node.kind === "repo" && node.repoRoot) {
    return `repo:${node.repoRoot}`;
  }
  if (node.kind === "session" && node.sessionId) {
    return `session:${node.sessionId}`;
  }
  return undefined;
}

/** The label a row is shown with: its chosen name, or its own label. */
export function labelOf(node: TreeNode, names: ReadonlyMap<string, string>): string {
  const key = nameKeyOf(node);
  return (key === undefined ? undefined : names.get(key)) ?? node.label;
}
