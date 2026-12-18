/**
 * The "Hermes Reviews" sidebar: repo → session → snapshot → changed file.
 *
 * All the shaping lives in `treemodel`; this is the `vscode` dress for it.
 * The tree is fetched whole, because `GET /v1/tree` is one call and the
 * sidebar is small — refreshing is just fetching it again.
 *
 * A window with no token is not an error: the view says so, and the Connect
 * command is what fills it in.
 */

import * as vscode from "vscode";

import type { BrokerApi } from "./api";
import { NotConnectedError } from "./api";
import { hideDone, sessionIdsOf, type DoneSessions } from "./donesessions";
import { labelOf, type DisplayNames } from "./names";
import { TreeCache } from "./treecache";
import {
  buildTree,
  findNode,
  parentIndex,
  pruneDetails,
  snapshotDetailOf,
  type SnapshotDetail,
  type TreeNode,
} from "./treemodel";

export const VIEW_ID = "hermesReviews.sessions";

/** How a window gets at its broker, or `undefined` when it has no token. */
export type BrokerSource = () => Promise<BrokerApi | undefined>;

export class SessionsTree implements vscode.TreeDataProvider<TreeNode> {
  private readonly changed = new vscode.EventEmitter<TreeNode | undefined>();
  readonly onDidChangeTreeData = this.changed.event;

  private readonly roots = new TreeCache<TreeNode[]>(
    () => this.load(),
    // What the events said about snapshots the tree has dropped is dead
    // weight: a window left open for days would hold every one of them. It
    // is pruned here rather than inside the fetch, because only a tree that
    // is still the current one may say which snapshots are gone — a slow
    // older answer would otherwise delete the details of a snapshot a newer
    // `snapshot.created` has just added, and nothing would bring them back.
    (nodes) => {
      pruneDetails(this.details, nodes);
      this.parents = parentIndex(nodes);
    },
  );
  /** Each row's parent in the current tree, for `reveal`. */
  private parents = new Map<string, TreeNode>();
  /** What the snapshot events said, which the tree route does not serve. */
  private readonly details = new Map<string, SnapshotDetail>();

  constructor(
    private readonly broker: BrokerSource,
    /** Sessions the user has signed off on; the tree leaves them out. */
    private readonly done?: DoneSessions,
    /** Names the user gave repo and session rows. */
    private readonly names?: DisplayNames,
  ) {}

  /** Redraw the rows without asking the broker again (a rename). */
  redraw(): void {
    this.changed.fire(undefined);
  }

  /**
   * Keep what a `snapshot.created` event says about a snapshot.
   *
   * The tree route serves neither the base move nor the file cap, so this is
   * the only place the sidebar can learn them.
   */
  note(snapshot: unknown): void {
    const detail = snapshotDetailOf(snapshot);
    if (detail !== undefined) {
      this.details.set(detail.id, detail);
    }
  }

  /** Drop what we have and ask the broker again. */
  refresh(): void {
    this.roots.invalidate();
    this.changed.fire(undefined);
  }

  getTreeItem(node: TreeNode): vscode.TreeItem {
    const collapsed =
      node.children && node.children.length > 0
        ? node.kind === "repo" || node.kind === "session"
          ? vscode.TreeItemCollapsibleState.Expanded
          : vscode.TreeItemCollapsibleState.Collapsed
        : vscode.TreeItemCollapsibleState.None;
    const label = this.names === undefined ? node.label : labelOf(node, this.names.all());
    const item = new vscode.TreeItem(label, collapsed);
    item.id = node.id;
    item.contextValue = node.kind;
    if (node.description) {
      item.description = node.description;
    }
    if (node.tooltip) {
      item.tooltip = node.tooltip;
    }
    item.iconPath = iconFor(node);
    if (node.kind === "file" && node.file && node.snapshotId !== undefined) {
      item.command = {
        command: "hermesReview.openDiff",
        title: "Open Diff",
        arguments: [node],
      };
    }
    return item;
  }

  async getChildren(node?: TreeNode): Promise<TreeNode[]> {
    if (node !== undefined) {
      return node.children ?? [];
    }
    return await this.roots.get();
  }

  getParent(node: TreeNode): TreeNode | undefined {
    return this.parents.get(node.id);
  }

  /** The row of a snapshot, read from a fresh tree; `undefined` if absent. */
  async findSnapshot(snapshotId: string): Promise<TreeNode | undefined> {
    this.refresh();
    return findNode(await this.roots.get(), `snapshot:${snapshotId}`);
  }

  private async load(): Promise<TreeNode[]> {
    try {
      const api = await this.broker();
      if (api === undefined) {
        return [];
      }
      // The details are pruned by the cache's accept callback above, once
      // this answer is known to be the current one.
      const repos = await api.tree();
      if (this.done === undefined) {
        return buildTree(repos, this.details);
      }
      await this.done.forgetAllBut(sessionIdsOf(repos));
      return buildTree(hideDone(repos, this.done.marks()), this.details);
    } catch (error) {
      // A tree that cannot be fetched is reported once, not thrown: VS Code
      // would otherwise log a stack and leave the view blank with no reason.
      if (!(error instanceof NotConnectedError)) {
        vscode.window.showErrorMessage(
          `Hermes Reviews: ${error instanceof Error ? error.message : String(error)}`,
        );
      }
      return [];
    }
  }

  dispose(): void {
    this.changed.dispose();
  }
}

function iconFor(node: TreeNode): vscode.ThemeIcon | undefined {
  switch (node.kind) {
    case "repo":
      return new vscode.ThemeIcon("repo");
    case "session":
      return new vscode.ThemeIcon("comment-discussion");
    case "snapshot":
      return new vscode.ThemeIcon("git-commit");
    case "file":
      return new vscode.ThemeIcon("file");
    default:
      return undefined;
  }
}
