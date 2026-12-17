import { describe, expect, it } from "vitest";

import {
  liveFileTarget,
  normalizeRepoPath,
  pathContains,
  repoPathFor,
} from "../src/paths";

describe("liveFileTarget", () => {
  const unc = { fsPath: "\\\\wsl.localhost\\Arch\\home\\b\\p\\thing" };

  it("opens a file under a local POSIX folder by its own path", () => {
    expect(
      liveFileTarget([{ fsPath: "/Users/u/p/repo" }], "/Users/u/p/repo", "src/a.ts"),
    ).toEqual({ kind: "local", path: "/Users/u/p/repo/src/a.ts" });
  });

  it("opens a file under a native Windows folder by its own path", () => {
    expect(
      liveFileTarget([{ fsPath: "c:\\Users\\u\\repo" }], "C:/Users/u/repo", "src/a.ts"),
    ).toEqual({ kind: "local", path: "C:/Users/u/repo/src/a.ts" });
  });

  it("reaches a local repo this window does not hold on the same kind of path", () => {
    expect(
      liveFileTarget([{ fsPath: "/home/u/x" }], "/home/u/other", "a.ts"),
    ).toEqual({ kind: "local", path: "/home/u/other/a.ts" });
  });

  it("keeps a WSL share's UNC path, as before", () => {
    expect(liveFileTarget([unc], "/home/b/p/thing", "src/a.ts")).toEqual({
      kind: "unc",
      path: "\\\\wsl.localhost\\Arch\\home\\b\\p\\thing\\src\\a.ts",
    });
    expect(
      liveFileTarget([{ fsPath: "C:\\code" }, unc], "/home/b/p/other", "a.ts"),
    ).toEqual({
      kind: "unc",
      path: "\\\\wsl.localhost\\Arch\\home\\b\\p\\other\\a.ts",
    });
  });

  it("lets the folder that holds the repo decide over any WSL share", () => {
    expect(
      liveFileTarget([unc, { fsPath: "/home/u/repo" }], "/home/u/repo", "a.ts"),
    ).toEqual({ kind: "local", path: "/home/u/repo/a.ts" });
  });

  it("has nowhere to go when no folder can reach the repo", () => {
    expect(liveFileTarget([{ fsPath: "C:\\code" }], "/home/b/p/t", "a.ts")).toBeNull();
    expect(liveFileTarget([], "/home/b/p/t", "a.ts")).toBeNull();
  });

  it("refuses a repo root that climbs or is not absolute", () => {
    // The broker stores whatever repo_root it was given, so the root is no
    // more trusted than the path: a climbing root must not reach /etc.
    const local = [{ fsPath: "/home/u/repo" }];
    const windows = [{ fsPath: "c:\\Users\\u\\repo" }];
    for (const root of [
      "/home/u/repo/../../etc",
      "/home/u/repo/./x",
      "repo",
      "",
    ]) {
      expect(liveFileTarget(local, root, "passwd")).toBeNull();
    }
    expect(liveFileTarget(windows, "C:/Users/u/repo/../../Windows", "x")).toBeNull();
    expect(liveFileTarget(windows, "Users/u/repo", "x")).toBeNull();
  });

  it("refuses a path that climbs, is absolute or is empty", () => {
    const local = [{ fsPath: "/Users/u/p/repo" }];
    const refused = [
      "../../etc/passwd",
      "src/../../x",
      "src\\..\\..\\x",
      "./a.ts",
      "/etc/passwd",
      "\\etc\\passwd",
      "C:/Windows/x",
      "",
    ];
    for (const path of refused) {
      expect(liveFileTarget(local, "/Users/u/p/repo", path)).toBeNull();
      expect(liveFileTarget([unc], "/home/b/p/thing", path)).toBeNull();
    }
  });
});

describe("repoPathFor", () => {
  const cases: [string, string, string][] = [
    ["macOS folder", "/Users/u/p/repo", "/Users/u/p/repo"],
    ["Linux or Remote-WSL folder", "/home/u/repo", "/home/u/repo"],
    ["trailing separator", "/home/u/repo/", "/home/u/repo"],
    ["native Windows folder", "c:\\Users\\u\\repo", "C:/Users/u/repo"],
    ["Windows drive root", "d:\\", "D:/"],
    [
      "WSL share over wsl.localhost",
      "\\\\wsl.localhost\\Arch\\home\\u\\repo",
      "/home/u/repo",
    ],
    ["WSL share over wsl$", "//wsl$/arch/home/u/repo/", "/home/u/repo"],
  ];
  for (const [name, fsPath, expected] of cases) {
    it(`maps a ${name}`, () => {
      expect(repoPathFor({ fsPath })).toBe(expected);
    });
  }

  it("reads fsPath, never path", () => {
    const folder = {
      fsPath: "\\\\wsl.localhost\\archlinux\\home\\user\\p\\w",
      path: "/archlinux/home/user/p/w",
    };
    expect(repoPathFor(folder)).toBe("/home/user/p/w");
  });

  it("has no repo path for an empty folder path", () => {
    expect(repoPathFor({ fsPath: "" })).toBeNull();
  });
});

describe("normalizeRepoPath", () => {
  it("uses forward slashes and drops a trailing separator", () => {
    expect(normalizeRepoPath("C:\\Users\\u\\repo\\")).toBe("C:/Users/u/repo");
    expect(normalizeRepoPath("/home/u/repo//")).toBe("/home/u/repo");
    expect(normalizeRepoPath("/")).toBe("/");
  });

  it("writes the drive letter as git prints it and keeps the rest", () => {
    expect(normalizeRepoPath("c:/Users/u/Repo")).toBe("C:/Users/u/Repo");
    expect(normalizeRepoPath("c:")).toBe("C:/");
  });

  it("leaves POSIX case alone", () => {
    expect(normalizeRepoPath("/Users/U/Repo")).toBe("/Users/U/Repo");
  });
});

describe("pathContains across platforms", () => {
  const cases: [string, string, string, boolean][] = [
    ["macOS repo itself", "/Users/u/p/repo", "/Users/u/p/repo", true],
    ["macOS subfolder", "/Users/u/p", "/Users/u/p/repo", true],
    ["Linux repo itself", "/home/u/repo", "/home/u/repo", true],
    ["Windows folder vs git root", "c:\\Users\\u\\repo", "C:/Users/u/repo", true],
    ["Windows git root vs folder", "C:/Users/u/repo", "c:\\Users\\u\\repo", true],
    ["Windows subfolder of the folder", "c:\\Users\\u\\repo", "C:/Users/u/repo/sub", true],
    ["Windows parent folder", "c:\\Users\\u", "C:/Users/u/repo", true],
    ["Windows case differs", "c:\\users\\U\\REPO", "C:/Users/u/repo", true],
    ["Windows sibling prefix", "C:/Users/u/repo", "C:/Users/u/repo2", false],
    ["Windows sibling prefix, mixed", "c:\\Users\\u\\repo", "C:/Users/u/repo2/x", false],
    ["other drive", "d:\\Users\\u\\repo", "C:/Users/u/repo", false],
    ["POSIX case differs", "/home/u/Repo", "/home/u/repo", false],
    ["macOS case differs", "/Users/u/p/Repo", "/Users/u/p/repo", false],
    ["drive path vs POSIX path", "C:/home/u/repo", "/home/u/repo", false],
    ["Windows drive root", "c:\\", "C:/Users/u/repo", true],
    ["POSIX root", "/", "/Users/u/repo", true],
  ];
  for (const [name, parent, child, expected] of cases) {
    it(`${name}: ${expected}`, () => {
      expect(pathContains(parent, child)).toBe(expected);
    });
  }
});
