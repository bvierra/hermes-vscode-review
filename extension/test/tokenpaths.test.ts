import { describe, expect, it } from "vitest";

import { localTokenPath, tokenCandidates } from "../src/paths";

const WSL_TOKEN =
  "\\\\wsl.localhost\\Arch\\home\\b\\.hermes\\plugin-data\\vscode-review\\token";

describe("tokenCandidates", () => {
  it("Windows VS Code on a WSL share: the share first, then the Windows home", () => {
    expect(
      tokenCandidates({
        homeDir: "C:\\Users\\b",
        folders: [
          { fsPath: "C:\\code" },
          { fsPath: "\\\\wsl.localhost\\Arch\\home\\b\\p\\thing" },
        ],
      }),
    ).toEqual([
      WSL_TOKEN,
      "C:\\Users\\b\\.hermes\\plugin-data\\vscode-review\\token",
    ]);
  });

  it("native Windows: the Windows home", () => {
    expect(
      tokenCandidates({ homeDir: "C:\\Users\\u", folders: [{ fsPath: "c:\\Users\\u\\repo" }] }),
    ).toEqual(["C:\\Users\\u\\.hermes\\plugin-data\\vscode-review\\token"]);
  });

  it("macOS, Linux and Remote-WSL: the local home", () => {
    expect(
      tokenCandidates({ homeDir: "/Users/u", folders: [{ fsPath: "/Users/u/p/repo" }] }),
    ).toEqual(["/Users/u/.hermes/plugin-data/vscode-review/token"]);
    expect(tokenCandidates({ homeDir: "/home/u/", folders: [] })).toEqual([
      "/home/u/.hermes/plugin-data/vscode-review/token",
    ]);
  });

  it("puts HERMES_REVIEW_HOME before everything else", () => {
    expect(
      tokenCandidates({
        reviewHome: "/srv/review/",
        homeDir: "/home/u",
        folders: [{ fsPath: "//wsl$/Arch/home/b/x" }],
      }),
    ).toEqual([
      "/srv/review/token",
      "\\\\wsl$\\Arch\\home\\b\\.hermes\\plugin-data\\vscode-review\\token",
      "/home/u/.hermes/plugin-data/vscode-review/token",
    ]);
    expect(
      tokenCandidates({ reviewHome: "D:\\hermes", homeDir: "C:\\Users\\u", folders: [] })[0],
    ).toBe("D:\\hermes\\token");
  });

  it("expands ~ in HERMES_REVIEW_HOME, as the broker does, and skips a relative one", () => {
    expect(
      tokenCandidates({ reviewHome: "~/rv", homeDir: "/Users/u", folders: [] })[0],
    ).toBe("/Users/u/rv/token");
    expect(
      tokenCandidates({ reviewHome: "rv", homeDir: "/Users/u", folders: [] }),
    ).toEqual(["/Users/u/.hermes/plugin-data/vscode-review/token"]);
  });

  it("ignores an empty HERMES_REVIEW_HOME and an empty home", () => {
    expect(tokenCandidates({ reviewHome: "  ", homeDir: "", folders: [] })).toEqual([]);
  });
});

describe("localTokenPath", () => {
  it("names the token under this machine's home", () => {
    expect(localTokenPath("/Users/u")).toBe(
      "/Users/u/.hermes/plugin-data/vscode-review/token",
    );
    expect(localTokenPath("C:\\Users\\u")).toBe(
      "C:\\Users\\u\\.hermes\\plugin-data\\vscode-review\\token",
    );
  });
});
