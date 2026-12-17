/**
 * Getting this window the broker's token, and keeping it.
 *
 * The broker writes its token, mode 0600, next to its database. The usual
 * path is silent: try `$HERMES_REVIEW_HOME/token`, then the WSL home behind a
 * `\\wsl.localhost` workspace folder (Hermes in WSL, this window on Windows),
 * then this machine's own home (Hermes on the same machine), and store the
 * first token found. Anything else (a different distro, a permission
 * refusal) falls back to asking the user to paste it.
 */

import { promises as fs } from "fs";
import * as os from "os";
import * as vscode from "vscode";

import { localTokenPath, tokenCandidates } from "./paths";

/** Where the token is kept between windows. */
export const TOKEN_KEY = "hermesReview.token";

/** The token this window already has, or `undefined` if it has none. */
export async function storedToken(
  context: vscode.ExtensionContext,
): Promise<string | undefined> {
  return await context.secrets.get(TOKEN_KEY);
}

/**
 * Find the broker's token and store it, returning it.
 *
 * Returns `undefined` only if the user dismissed the input box.
 */
export async function connect(
  context: vscode.ExtensionContext,
): Promise<string | undefined> {
  const fromFile = await readTokenFile();
  if (fromFile !== undefined) {
    await context.secrets.store(TOKEN_KEY, fromFile);
    return fromFile;
  }

  const pasted = await vscode.window.showInputBox({
    title: "Connect to the Hermes review broker",
    prompt: `Paste the broker token (${localTokenPath(os.homedir())}, or ~/.hermes/plugin-data/vscode-review/token in WSL)`,
    password: true,
    ignoreFocusOut: true,
    validateInput: (value) =>
      value.trim() ? undefined : "The token cannot be empty",
  });
  const token = pasted?.trim();
  if (!token) {
    return undefined;
  }
  await context.secrets.store(TOKEN_KEY, token);
  return token;
}

/** Forget the stored token, so the next call has to connect again. */
export async function disconnect(
  context: vscode.ExtensionContext,
): Promise<void> {
  await context.secrets.delete(TOKEN_KEY);
}

/** The first token found where the broker keeps it, or `undefined`. */
async function readTokenFile(): Promise<string | undefined> {
  const candidates = tokenCandidates({
    reviewHome: process.env.HERMES_REVIEW_HOME,
    homeDir: os.homedir(),
    folders: (vscode.workspace.workspaceFolders ?? []).map(
      (folder) => folder.uri,
    ),
  });
  for (const path of candidates) {
    try {
      const token = (await fs.readFile(path, "utf8")).trim();
      if (token) {
        return token;
      }
    } catch {
      // Not there, or not readable from here (a share Windows cannot reach):
      // try the next place, and ask once none is left.
    }
  }
  return undefined;
}
