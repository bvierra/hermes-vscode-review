/**
 * The sidebar's shape: repo → session → snapshot → changed file.
 *
 * This module turns the broker's tree JSON into labelled nodes and nothing
 * else — no `vscode`, no I/O — so every label, badge and extra row is unit
 * tested directly. `tree.ts` dresses these nodes as `TreeItem`s.
 */

import type { RepoNode, SessionNode, SnapshotFile, SnapshotNode } from "./api";

/**
 * What a snapshot says about itself beyond what the tree route serves.
 *
 * `GET /v1/tree` serves a snapshot as `id, seq, created_at, files,
 * review_requested, note, overlap_with` and nothing else, so neither the base
 * move nor the file cap can be read there. The whole snapshot record — which
 * does carry them — arrives with the `snapshot.created` event, and that is
 * where these come from.
 */
export interface SnapshotDetail {
  readonly id: string;
  readonly base_moved: boolean;
  readonly truncated: boolean;
  readonly total_files: number;
}

/** What is known about snapshots beyond the tree, by snapshot id. */
export type SnapshotDetails = ReadonlyMap<string, SnapshotDetail>;

/** The snapshot record a `snapshot.created` event carries, if it is one. */
export function snapshotDetailOf(data: unknown): SnapshotDetail | undefined {
  if (typeof data !== "object" || data === null) {
    return undefined;
  }
  const record = data as Record<string, unknown>;
  if (typeof record.id !== "string" || record.id === "") {
    return undefined;
  }
  return {
    id: record.id,
    base_moved: record.base_moved === true,
    truncated: record.truncated === true,
    total_files:
      typeof record.total_files === "number" ? record.total_files : 0,
  };
}

/**
 * Drop what is known about snapshots the tree no longer shows.
 *
 * The details come from live events and would otherwise accumulate for the
 * whole life of the extension host, long after the broker has forgotten the
 * snapshots they describe. An empty tree is left alone: that is what a broker
 * that cannot be reached looks like, and the badges are still wanted when it
 * comes back.
 */
export function pruneDetails(
  details: Map<string, SnapshotDetail>,
  nodes: readonly TreeNode[],
): void {
  if (nodes.length === 0) {
    return;
  }
  const present = new Set<string>();
  const walk = (list: readonly TreeNode[]): void => {
    for (const node of list) {
      if (node.kind === "snapshot" && node.snapshotId !== undefined) {
        present.add(node.snapshotId);
      }
      walk(node.children ?? []);
    }
  };
  walk(nodes);
  for (const id of [...details.keys()]) {
    if (!present.has(id)) {
      details.delete(id);
    }
  }
}

export type TreeNodeKind = "repo" | "session" | "snapshot" | "file" | "more";

export interface TreeNode {
  readonly kind: TreeNodeKind;
  /** Stable and unique across the whole tree, for VS Code's node identity. */
  readonly id: string;
  readonly label: string;
  readonly description?: string;
  readonly tooltip?: string;
  readonly children?: TreeNode[];
  /** Set on `session` nodes and inherited by what hangs under them. */
  readonly sessionId?: string;
  /** Set on `snapshot` and `file` nodes. */
  readonly snapshotId?: string;
  readonly seq?: number;
  readonly repoRoot?: string;
  /** Set on `file` nodes: what to diff. */
  readonly file?: SnapshotFile;
}

/** The sidebar's roots, built from `GET /v1/tree`. */
export function buildTree(
  repos: RepoNode[],
  details: SnapshotDetails = new Map(),
): TreeNode[] {
  const titles = new Map<string, string>();
  for (const repo of repos) {
    for (const session of repo.sessions) {
      titles.set(session.session_id, session.title);
    }
  }
  return repos.map((repo) => ({
    kind: "repo" as const,
    id: `repo:${repo.repo_root}`,
    label: basename(repo.repo_root),
    description: repo.repo_root,
    tooltip: repo.repo_root,
    repoRoot: repo.repo_root,
    children: repo.sessions.map((session) =>
      sessionNode(repo.repo_root, session, titles, details),
    ),
  }));
}

function sessionNode(
  repoRoot: string,
  session: SessionNode,
  titles: Map<string, string>,
  details: SnapshotDetails,
): TreeNode {
  const where = session.task_id ? `${session.kind} ${session.task_id}` : session.kind;
  return {
    kind: "session",
    id: `session:${session.session_id}`,
    label: session.title,
    description: `${where} · ${session.liveness}`,
    tooltip: `${session.title}\n${session.session_id}\n${where} · ${session.liveness}`,
    sessionId: session.session_id,
    repoRoot,
    children: session.snapshots.map((snapshot) =>
      snapshotNode(
        repoRoot,
        session,
        snapshot,
        details.get(snapshot.id),
        titles,
      ),
    ),
  };
}

function snapshotNode(
  repoRoot: string,
  session: SessionNode,
  snapshot: SnapshotNode,
  detail: SnapshotDetail | undefined,
  titles: Map<string, string>,
): TreeNode {
  return {
    kind: "snapshot",
    id: `snapshot:${snapshot.id}`,
    label: snapshotLabel(snapshot, detail, titles),
    description: snapshotDescription(snapshot, detail),
    tooltip: snapshot.note ?? undefined,
    sessionId: session.session_id,
    snapshotId: snapshot.id,
    seq: snapshot.seq,
    repoRoot,
    children: snapshotRows(repoRoot, session, snapshot, detail),
  };
}

/** `#seq`, then review, overlap and base-moved badges, in that order. */
function snapshotLabel(
  snapshot: SnapshotNode,
  detail: SnapshotDetail | undefined,
  titles: Map<string, string>,
): string {
  const parts = [`#${snapshot.seq}`];
  if (snapshot.review_requested) {
    parts.push("★");
  }
  const overlap = snapshot.overlap_with ?? [];
  if (overlap.length > 0) {
    const names = overlap.map((sid) => titles.get(sid) ?? sid).join(", ");
    parts.push(`⚠ another session changed this tree (${names})`);
  }
  if (detail?.base_moved) {
    parts.push("base moved");
  }
  return parts.join(" ");
}

function snapshotDescription(
  snapshot: SnapshotNode,
  detail: SnapshotDetail | undefined,
): string {
  const count = detail?.truncated ? detail.total_files : snapshot.files.length;
  const parts = [timeOf(snapshot.created_at), `${count} file${count === 1 ? "" : "s"}`];
  if (snapshot.note) {
    parts.push(snapshot.note);
  }
  return parts.join(" · ");
}

/** The file rows, plus a last row for the files the plugin left out. */
function snapshotRows(
  repoRoot: string,
  session: SessionNode,
  snapshot: SnapshotNode,
  detail: SnapshotDetail | undefined,
): TreeNode[] {
  const rows: TreeNode[] = snapshot.files.map((file, index) => ({
    kind: "file" as const,
    id: `file:${snapshot.id}:${index}:${file.path}`,
    label: file.path,
    description: file.status ?? "",
    tooltip: file.path,
    sessionId: session.session_id,
    snapshotId: snapshot.id,
    seq: snapshot.seq,
    repoRoot,
    file,
  }));
  const hidden = detail?.truncated
    ? detail.total_files - snapshot.files.length
    : 0;
  if (hidden > 0) {
    rows.push({
      kind: "more",
      id: `more:${snapshot.id}`,
      label: `+${hidden} more files (not listed)`,
      snapshotId: snapshot.id,
      repoRoot,
    });
  }
  return rows;
}

function basename(path: string): string {
  const trimmed = path.replace(/\/+$/, "");
  const cut = trimmed.lastIndexOf("/");
  return cut === -1 ? trimmed : trimmed.slice(cut + 1) || trimmed;
}

/** The snapshot's clock time, which is what the user recognises it by. */
function timeOf(createdAt: number): string {
  const when = new Date(createdAt * 1000);
  if (Number.isNaN(when.getTime())) {
    return "";
  }
  const pad = (value: number): string => String(value).padStart(2, "0");
  return `${pad(when.getHours())}:${pad(when.getMinutes())}`;
}

/** The node with this id anywhere in the tree, or `undefined`. */
export function findNode(
  nodes: readonly TreeNode[],
  id: string,
): TreeNode | undefined {
  for (const node of nodes) {
    if (node.id === id) {
      return node;
    }
    const found = findNode(node.children ?? [], id);
    if (found !== undefined) {
      return found;
    }
  }
  return undefined;
}

/**
 * Each node's parent, by the child's id. Top-level nodes have none.
 *
 * VS Code needs a node's parent to reveal it in a tree it has not expanded.
 */
export function parentIndex(
  nodes: readonly TreeNode[],
  parent?: TreeNode,
  index: Map<string, TreeNode> = new Map(),
): Map<string, TreeNode> {
  for (const node of nodes) {
    if (parent !== undefined) {
      index.set(node.id, parent);
    }
    parentIndex(node.children ?? [], node, index);
  }
  return index;
}
