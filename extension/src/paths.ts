/**
 * Mapping Windows UNC workspace paths onto the WSL paths the broker works in.
 *
 * This window runs on the Windows side with no Remote extension, so every
 * workspace folder the broker cares about reaches us as a UNC share. The
 * rules here mirror the broker's own mapper exactly: whatever it stores as a
 * repo root is what we have to produce from a folder.
 *
 * Nothing in this module imports `vscode`, so it stays unit-testable.
 */

/** `\\wsl.localhost\<distro>\...` or `\\wsl$\<distro>\...`, any case or slash. */
const UNC_RE = /^\/\/(wsl\.localhost|wsl\$)\/([^/]+)(\/.*)?$/i;

/** Just the member of `vscode.Uri` this module is allowed to read. */
export interface UriLike {
  /** The Windows-shaped path. On a WSL folder, `uri.path` is NOT this. */
  readonly fsPath: string;
}

/** Where a WSL workspace folder lives: which distro, and whose home. */
export interface WslHome {
  /** The UNC host the folder used: `wsl.localhost` or `wsl$`. */
  readonly host: string;
  readonly distro: string;
  readonly user: string;
}

/** A UNC share split into its host, its distro and the WSL path behind it. */
interface UncParts {
  readonly host: string;
  readonly distro: string;
  readonly path: string;
}

/**
 * The one place a UNC path is accepted or refused.
 *
 * Everything below reads this, so what counts as a WSL folder cannot drift
 * between the path a window maps and the home it reads a token from.
 */
function parseUnc(uncPath: string): UncParts | null {
  if (!uncPath) {
    return null;
  }
  const match = UNC_RE.exec(uncPath.replace(/\\/g, "/"));
  if (match === null) {
    return null;
  }
  const rest = match[3] ?? "/";
  if (rest.includes("//")) {
    // An empty path segment is not a path we can trust; refuse it.
    return null;
  }
  const trimmed = rest.replace(/\/+$/, "");
  return { host: match[1], distro: match[2], path: trimmed || "/" };
}

/**
 * The WSL path behind a UNC path, or `null` if it is not a WSL share.
 *
 * `\\wsl.localhost\Arch\home\b\x` and `//wsl$/arch/home/b/x` both map to
 * `/home/b/x`. A drive path, a plain POSIX path or another share is `null`.
 */
export function uncToWsl(uncPath: string): string | null {
  return parseUnc(uncPath)?.path ?? null;
}

/**
 * The WSL path for a workspace folder, or `null` if it is not in WSL.
 *
 * Read from `fsPath` and never from `path`: for a `file://wsl.localhost/...`
 * URI, `uri.path` is `/<distro>/...`, which looks like a WSL path, is not
 * one, and would silently map a folder onto the wrong repo.
 */
export function wslPathFor(folder: UriLike): string | null {
  return uncToWsl(folder.fsPath);
}

/**
 * Whether `child` is `parent` or lies inside it.
 *
 * Both sides are WSL paths, so the comparison is case-sensitive, and it only
 * matches on a separator: `/p/thing` does not hold `/p/thing-2`.
 */
export function pathContains(parent: string, child: string): boolean {
  if (!parent || !child) {
    return false;
  }
  const root = parent.replace(/\/+$/, "") || "/";
  const target = child.replace(/\/+$/, "") || "/";
  if (root === target) {
    return true;
  }
  const prefix = root === "/" ? "/" : `${root}/`;
  return target.startsWith(prefix);
}

/**
 * A WSL path written as the UNC path this window can open.
 *
 * `sample` is any UNC path the window already holds — a workspace folder —
 * and only its host and distro are used, so a window opened over `wsl$`
 * keeps `wsl$` rather than being handed a share its Windows build may not
 * resolve. A path that is not absolute, or that climbs, is refused: it would
 * address a file the snapshot never named.
 */
export function wslToUnc(sample: string, wslPath: string): string | null {
  const parts = parseUnc(sample);
  if (parts === null || !wslPath.startsWith("/")) {
    return null;
  }
  const segments = wslPath.split("/").filter((segment) => segment !== "");
  if (segments.some((segment) => segment === "." || segment === "..")) {
    return null;
  }
  const tail = segments.length === 0 ? "" : `\\${segments.join("\\")}`;
  return `\\\\${parts.host}\\${parts.distro}${tail}`;
}

/**
 * The UNC path of the real file behind a snapshot's path.
 *
 * The folder that holds the repo is preferred, because that is the share the
 * window is already reading that tree over. Failing that, any WSL folder's
 * share reaches the same filesystem — the user asked for this file by name, so
 * a repo this window does not hold is still worth opening, unlike a review
 * request, which must be left to the window that does hold it.
 */
export function liveFileUnc(
  folders: readonly UriLike[],
  repoRoot: string,
  path: string,
): string | null {
  const relative = path.replace(/^\/+/, "");
  if (!repoRoot.startsWith("/") || relative === "") {
    return null;
  }
  const full = `${repoRoot.replace(/\/+$/, "")}/${relative}`;
  const inWsl = folders.filter((folder) => wslPathFor(folder) !== null);
  const holder = inWsl.find((folder) =>
    pathContains(wslPathFor(folder) as string, full),
  );
  const sample = holder ?? inWsl[0];
  return sample === undefined ? null : wslToUnc(sample.fsPath, full);
}

/** `\\wsl.localhost\<distro>\home\<user>\...` split into its two names. */
export function wslHomeFor(uncPath: string): WslHome | null {
  const parts = parseUnc(uncPath);
  if (parts === null) {
    return null;
  }
  const segments = parts.path.split("/").filter((part) => part !== "");
  if (segments.length < 2 || segments[0] !== "home") {
    return null;
  }
  return { host: parts.host, distro: parts.distro, user: segments[1] };
}

/**
 * The UNC path of the broker's token file for a given home.
 *
 * The host is the one the folder itself arrived under: a window opened over
 * `\\wsl$\...` keeps `wsl$`, which is the share its Windows build resolves.
 */
export function tokenPathFor(home: WslHome): string {
  return `\\\\${home.host}\\${home.distro}\\home\\${home.user}\\.hermes\\plugin-data\\vscode-review\\token`;
}
