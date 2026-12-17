/**
 * Getting this window the broker's token, and keeping it.
 *
 * The broker writes its token inside WSL, mode 0600, next to its database.
 * This window runs on the Windows side, where that file is readable over the
 * same UNC share the workspace folders come through — so the usual path is
 * silent: find the distro and user from a WSL workspace folder, read the
 * token, store it. Anything else (no WSL folder, a different distro, a
 * permission refusal) falls back to asking the user to paste it.
 */

import { promises as fs } from "fs";
import * as vscode from "vscode";

import { tokenPathFor, wslHomeFor, type WslHome } from "./paths";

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
    prompt:
      "Paste the broker token (~/.hermes/plugin-data/vscode-review/token in WSL)",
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

/** The token read over the UNC share, or `undefined` if it cannot be. */
async function readTokenFile(): Promise<string | undefined> {
  const home = firstWslHome();
  if (home === null) {
    return undefined;
  }
  try {
    const raw = await fs.readFile(tokenPathFor(home), "utf8");
    const token = raw.trim();
    return token || undefined;
  } catch {
    // No broker has ever run, or Windows cannot read the share: ask instead.
    return undefined;
  }
}

/** The distro and user of the first workspace folder that lives in WSL. */
function firstWslHome(): WslHome | null {
  for (const folder of vscode.workspace.workspaceFolders ?? []) {
    // `fsPath`, never `path`: on a `file://wsl.localhost/...` URI the latter
    // is `/<distro>/...`, which is not a path on either side.
    const home = wslHomeFor(folder.uri.fsPath);
    if (home !== null) {
      return home;
    }
  }
  return null;
}
