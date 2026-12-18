import { describe, expect, it } from "vitest";

import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { snapUri } from "../src/snapuri";

const pkg = JSON.parse(
  // Vitest runs from the extension directory, which is where the manifest is.
  readFileSync(resolve(process.cwd(), "package.json"), "utf8"),
) as {
  contributes: {
    commands: { command: string; icon?: string }[];
    menus: Record<string, { command: string; when?: string }[]>;
    resourceLabelFormatters: {
      scheme: string;
      formatting: { label: string };
    }[];
  };
};

const extensionSource = readFileSync(
  resolve(process.cwd(), "src/extension.ts"),
  "utf8",
);

describe("what the extension contributes to the UI", () => {
  it("registers every command it contributes", () => {
    // A contributed command with no registration is only discoverable from
    // the palette, where picking it raises "command ... not found".
    const unregistered = pkg.contributes.commands
      .map((entry) => entry.command)
      .filter(
        (command) => !extensionSource.includes(`"${command}"`),
      );
    expect(unregistered).toEqual([]);
  });

  it("offers Open Live File where a snapshot path is on screen", () => {
    const onTitle = pkg.contributes.menus["editor/title"] ?? [];
    const title = onTitle.find(
      (entry) => entry.command === "hermesReview.openLiveFile",
    );
    expect(title?.when).toContain("resourceScheme == hermes-snap");
    const onRows = pkg.contributes.menus["view/item/context"] ?? [];
    const row = onRows.find(
      (entry) => entry.command === "hermesReview.openLiveFile",
    );
    expect(row?.when).toContain("viewItem == file");
  });

  it("offers revealing a file row in the OS file manager and the Explorer view", () => {
    const onRows = pkg.contributes.menus["view/item/context"] ?? [];
    for (const command of [
      "hermesReview.revealInOS",
      "hermesReview.revealInExplorer",
    ]) {
      const row = onRows.find((entry) => entry.command === command);
      expect(row?.when, command).toContain("viewItem == file");
      // Only meaningful with a file row, so hidden from the palette.
      const palette = pkg.contributes.menus["commandPalette"] ?? [];
      expect(palette.find((entry) => entry.command === command)?.when).toBe("false");
    }
  });

  it("gives Refresh an icon, so it sits in the view's title bar", () => {
    const refresh = pkg.contributes.commands.find(
      (command) => command.command === "hermesReview.refresh",
    );
    expect(refresh).toBeDefined();
    expect(refresh?.icon).toBe("$(refresh)");
  });

  it("offers Discard on the toolbar of an unsent comment, and nowhere else", () => {
    // A held text is always shown in preview mode, never in an edit form, so
    // the action has to sit on the toolbar of a comment being read.
    const onComments = pkg.contributes.menus["comments/comment/title"] ?? [];
    const discard = onComments.find(
      (entry) => entry.command === "hermesReview.discardUnsent",
    );
    // The context value is the one `UnsentComment` carries for held text.
    expect(discard?.when).toContain("comment == unsent");
    // It acts on a comment it is given, so the palette must not offer it.
    const palette = pkg.contributes.menus.commandPalette.find(
      (entry) => entry.command === "hermesReview.discardUnsent",
    );
    expect(palette?.when).toBe("false");
  });

  it("offers Submit Review on every comment thread's toolbar", () => {
    // Where the user is already looking when they have finished commenting; the
    // editor title and the sidebar row are easy to miss.
    const onThreads = pkg.contributes.menus["comments/commentThread/title"] ?? [];
    const submit = onThreads.find(
      (entry) => entry.command === "hermesReview.submitReview",
    );
    expect(submit?.when).toBe("commentController == hermesReview");
    // Resolved threads too: a review is about the session, not this thread.
    expect(submit?.when).not.toContain("commentThread");
    // The thread's own document names the session, not the active editor.
    expect(extensionSource).toContain("threadUriOf(node)");
  });

  it("labels a snapshot resource with the path as it was written", () => {
    const formatter = pkg.contributes.resourceLabelFormatters.find(
      (entry) => entry.scheme === "hermes-snap",
    );
    expect(formatter).toBeDefined();
    expect(formatter?.formatting.label).toBe("${query.label}");
    const path = "a b/c#d.ts";
    expect(JSON.parse(snapUri("s1", "base", path).query).label).toBe(path);
  });
});
