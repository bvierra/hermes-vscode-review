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

/** A drive-letter path once its separators are forward slashes. */
const DRIVE_RE = /^([A-Za-z]):(\/|$)/;

/**
 * A repo path in the one shape both sides are compared in.
 *
 * Backslashes become `/`, a trailing separator goes, and a drive letter is
 * written upper-case, as `git rev-parse --show-toplevel` prints it on Windows
 * (`C:/Users/x/repo`). A drive root keeps its slash (`C:/`), the POSIX root
 * stays `/`. Nothing else changes case: that is for the comparison to decide.
 */
export function normalizeRepoPath(path: string): string {
  const slashed = path.replace(/\\/g, "/");
  const drive = DRIVE_RE.exec(slashed);
  if (drive !== null) {
    const rest = slashed.slice(2).replace(/\/+$/, "");
    return `${drive[1].toUpperCase()}:${rest || "/"}`;
  }
  return slashed.replace(/\/+$/, "") || (slashed.startsWith("/") ? "/" : "");
}

/**
 * The repo path the broker would report for a workspace folder.
 *
 * A WSL share is mapped to the WSL path behind it, because that is where
 * Hermes runs. Any other folder shares its filesystem with Hermes, so its own
 * `fsPath`, normalized, is the path. Read from `fsPath`, never `path`.
 */
export function repoPathFor(folder: UriLike): string | null {
  const wsl = wslPathFor(folder);
  if (wsl !== null) {
    return wsl;
  }
  const local = normalizeRepoPath(folder.fsPath);
  return local === "" ? null : local;
}

/**
 * The form two repo paths are compared in.
 *
 * Windows drive paths are case-insensitive, as the filesystem under them is;
 * POSIX paths are compared exactly.
 */
function comparable(path: string): string {
  const normal = normalizeRepoPath(path);
  return DRIVE_RE.test(normal) ? normal.toLowerCase() : normal;
}

/**
 * Whether `child` is `parent` or lies inside it.
 *
 * Both sides are normalized first, so `c:\Users\u\repo` holds
 * `C:/Users/u/repo/x`. Drive paths compare case-insensitively, POSIX paths
 * case-sensitively, and a match is only ever on a separator: `/p/thing`
 * does not hold `/p/thing-2`.
 */
export function pathContains(parent: string, child: string): boolean {
  if (!parent || !child) {
    return false;
  }
  const root = comparable(parent);
  const target = comparable(child);
  if (!root || !target) {
    return false;
  }
  if (root === target) {
    return true;
  }
  // A root (`/` or `C:/`) already ends on its separator.
  const prefix = root.endsWith("/") ? root : `${root}/`;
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

/** Where the live file behind a snapshot path is opened from. */
export type LiveFileTarget =
  | { readonly kind: "unc"; readonly path: string }
  | { readonly kind: "local"; readonly path: string };

/**
 * A snapshot's file path, as the `/`-joined relative path it must be.
 *
 * Empty, absolute (`/x`, `\x`, `C:/x`) and climbing (`..`, `.`) paths are
 * refused: none of them is a file inside the repo the snapshot named.
 */
function relativeRepoFile(path: string): string | null {
  if (path === "" || /^[\\/]/.test(path) || /^[A-Za-z]:/.test(path)) {
    return null;
  }
  const segments = path.split(/[\\/]/).filter((segment) => segment !== "");
  if (
    segments.length === 0 ||
    segments.some((segment) => segment === "." || segment === "..")
  ) {
    return null;
  }
  return segments.join("/");
}

/**
 * Whether a normalized repo root is absolute (`/…` or a drive path) with no
 * `.` or `..` segment. The broker stores the root it was given, so it is
 * checked like the path: a climbing root would open a file outside any repo.
 */
function isPlainAbsolute(root: string): boolean {
  if (!root.startsWith("/") && !DRIVE_RE.test(root)) {
    return false;
  }
  return !root.split("/").some((segment) => segment === "." || segment === "..");
}

/**
 * The real file behind a snapshot's path, from wherever this window reaches it.
 *
 * A folder that holds the repo decides: a WSL share opens it over UNC (as
 * {@link liveFileUnc} does), a local folder opens `<repoRoot>/<path>`
 * directly. With no holder, a WSL share still reaches any WSL path, and a
 * local folder reaches a repo on the same kind of path (drive or POSIX) —
 * the user asked for this file by name.
 */
export function liveFileTarget(
  folders: readonly UriLike[],
  repoRoot: string,
  path: string,
): LiveFileTarget | null {
  const relative = relativeRepoFile(path);
  const root = normalizeRepoPath(repoRoot);
  if (relative === null || !isPlainAbsolute(root)) {
    return null;
  }
  const local = { kind: "local", path: `${root.replace(/\/$/, "")}/${relative}` } as const;
  const holder = folders.find((folder) => {
    const repo = repoPathFor(folder);
    return repo !== null && pathContains(repo, local.path);
  });
  if (holder !== undefined && wslPathFor(holder) === null) {
    return local;
  }
  const unc = liveFileUnc(folders, repoRoot, relative);
  if (unc !== null) {
    return { kind: "unc", path: unc };
  }
  const isDrive = (p: string) => DRIVE_RE.test(p);
  const sameKind = folders.some((folder) => {
    const repo = repoPathFor(folder);
    return (
      wslPathFor(folder) === null &&
      repo !== null &&
      isDrive(repo) === isDrive(root)
    );
  });
  return sameKind ? local : null;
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

/** What the token lookup reads from the machine this window runs on. */
export interface TokenLookup {
  /** `$HERMES_REVIEW_HOME`, when it is set. */
  readonly reviewHome?: string;
  /** `os.homedir()`. */
  readonly homeDir: string;
  /** This window's workspace folders. */
  readonly folders: readonly UriLike[];
}

/** `<dir>/<names...>`, with the separator `dir` itself is written in. */
function joinUnder(dir: string, ...names: string[]): string {
  const sep = dir.includes("\\") ? "\\" : "/";
  const base = dir.replace(/[\\/]+$/, "");
  return [base, ...names].join(sep);
}

/** The broker's token file under this machine's own home directory. */
export function localTokenPath(homeDir: string): string {
  return joinUnder(homeDir, ".hermes", "plugin-data", "vscode-review", "token");
}

/**
 * `$HERMES_REVIEW_HOME` as the broker reads it: a leading `~` is the home
 * directory. A relative value would resolve against the extension host's
 * working directory, which is not where the broker looked, so it is skipped.
 */
function expandReviewHome(raw: string | undefined, homeDir: string): string | null {
  const value = raw?.trim();
  if (!value) {
    return null;
  }
  if (value === "~" || value.startsWith("~/") || value.startsWith("~\\")) {
    return homeDir ? joinUnder(homeDir, value.slice(2)).replace(/[\\/]+$/, "") : null;
  }
  const absolute = value.startsWith("/") || /^[A-Za-z]:[\\/]/.test(value) || value.startsWith("\\\\");
  return absolute ? value : null;
}

/**
 * Every place the broker's token may be, in the order to try them.
 *
 * `$HERMES_REVIEW_HOME/token` first (the broker's own override), then the
 * WSL home behind the first WSL workspace folder (Hermes in WSL, this window
 * on Windows), then this machine's own home (Hermes on the same machine).
 */
export function tokenCandidates(lookup: TokenLookup): string[] {
  const candidates: string[] = [];
  const reviewHome = expandReviewHome(lookup.reviewHome, lookup.homeDir);
  if (reviewHome) {
    candidates.push(joinUnder(reviewHome, "token"));
  }
  for (const folder of lookup.folders) {
    // `fsPath`, never `path`: see `wslPathFor`.
    const home = wslHomeFor(folder.fsPath);
    if (home !== null) {
      candidates.push(tokenPathFor(home));
      break;
    }
  }
  if (lookup.homeDir.trim()) {
    candidates.push(localTokenPath(lookup.homeDir));
  }
  return candidates;
}
