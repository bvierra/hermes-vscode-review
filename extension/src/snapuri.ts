/**
 * The `hermes-snap:` URI codec, and the diff a changed file asks for.
 *
 * A snapshot side is addressed as
 * `hermes-snap://snap/<snapshot id>/<side>/<URI-encoded path>`. The path stays
 * encoded inside the URI so a space or a `#` cannot end the path component
 * early, and `parseSnapUri` is its exact inverse.
 *
 * The snapshot id lives in the path, never the authority: VS Code lowercases
 * a URI's authority (it is a host name), and snapshot ids are case-sensitive
 * (`S1` is not `s1`). The authority is a fixed lowercase word.
 *
 * Nothing here imports `vscode`: the functions speak in plain URI
 * components, which `vscode.Uri.from` builds from and `vscode.Uri` already
 * satisfies when read.
 */

import type { SnapshotFile } from "./api";

export const SNAP_SCHEME = "hermes-snap";

/** The authority every `hermes-snap:` URI carries; lowercase, so VS Code leaves it be. */
export const SNAP_AUTHORITY = "snap";

/**
 * Which side of the diff a document holds.
 *
 * `none` is the empty side an added or deleted file is diffed against; it is
 * never fetched from the broker.
 */
export type SnapSide = "base" | "snapshot" | "none";

const SIDES: readonly string[] = ["base", "snapshot", "none"];

/** The components of a URI, as `vscode.Uri.from` takes them. */
export interface SnapUriParts {
  readonly scheme: string;
  readonly authority: string;
  readonly path: string;
  readonly query: string;
  readonly fragment: string;
}

/** What a `hermes-snap:` URI says. */
export interface SnapRef {
  readonly snapshotId: string;
  readonly side: SnapSide;
  readonly path: string;
}

/**
 * The slice of a URI this codec reads back.
 *
 * The query and the fragment say nothing about what a URI addresses, so they
 * are optional here — but VS Code finds a document by the whole URI string,
 * so anything that fires an event for an open document has to carry them.
 */
export interface UriComponents {
  readonly scheme: string;
  readonly authority: string;
  readonly path: string;
  readonly query?: string;
  readonly fragment?: string;
}

/** The two documents a diff shows, and the title above them. */
export interface DiffPair {
  readonly left: SnapUriParts;
  readonly right: SnapUriParts;
  readonly title: string;
}

/** The URI of one file on one side of one snapshot. */
export function snapUri(
  snapshotId: string,
  side: SnapSide,
  path: string,
): SnapUriParts {
  return {
    scheme: SNAP_SCHEME,
    authority: SNAP_AUTHORITY,
    path: `/${encodeURIComponent(snapshotId)}/${side}/${encodePath(path)}`,
    // The path is encoded in the URI, which is what breadcrumbs and hovers
    // would otherwise show; the label formatter reads the plain one here.
    query: JSON.stringify({ label: path }),
    fragment: "",
  };
}

/** What a `hermes-snap:` URI addresses, or an error if it addresses nothing. */
export function parseSnapUri(uri: UriComponents): SnapRef {
  if (uri.scheme !== SNAP_SCHEME) {
    return fail(`not a ${SNAP_SCHEME} URI: ${uri.scheme}:`);
  }
  const match = /^\/([^/]+)\/([^/]+)\/(.+)$/.exec(uri.path);
  if (match === null) {
    return fail(`no snapshot, side and path in the URI: ${uri.path}`);
  }
  const side = match[2];
  if (!SIDES.includes(side)) {
    return fail(`unknown side in the URI: ${side}`);
  }
  return {
    snapshotId: decodeURIComponent(match[1]),
    side: side as SnapSide,
    path: decodePath(match[3]),
  };
}

/**
 * The diff a changed file asks for.
 *
 * An addition has nothing on the left and a deletion nothing on the right; a
 * rename reads its left side at the path it had before. Anything else — a
 * modification, a status the plugin did not set, a status we do not know — is
 * base against snapshot, which is the honest view of a file that exists on
 * both sides.
 */
export function diffFor(
  snapshotId: string,
  seq: number,
  file: SnapshotFile,
): DiffPair {
  const status = (file.status ?? "M").toUpperCase().charAt(0);
  const oldPath =
    typeof file.old_path === "string" && file.old_path ? file.old_path : file.path;
  const left =
    status === "A"
      ? snapUri(snapshotId, "none", file.path)
      : snapUri(snapshotId, "base", status === "R" ? oldPath : file.path);
  const right =
    status === "D"
      ? snapUri(snapshotId, "none", file.path)
      : snapUri(snapshotId, "snapshot", file.path);
  return { left, right, title: `${file.path} (#${seq})` };
}

/** Percent-encode a path, keeping its separators as separators. */
function encodePath(path: string): string {
  return path
    .split("/")
    .map((segment) => encodeURIComponent(segment))
    .join("/");
}

function decodePath(encoded: string): string {
  return encoded
    .split("/")
    .map((segment) => decodeURIComponent(segment))
    .join("/");
}

function fail(message: string): never {
  throw new Error(message);
}
