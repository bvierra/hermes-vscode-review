import { describe, expect, it } from "vitest";

import {
  liveFileUnc,
  pathContains,
  tokenPathFor,
  uncToWsl,
  wslHomeFor,
  wslPathFor,
  wslToUnc,
} from "../src/paths";

describe("wslToUnc", () => {
  it("puts a WSL path back on the share the folder came in over", () => {
    expect(
      wslToUnc("\\\\wsl.localhost\\Arch\\home\\user\\p", "/home/user/p/a b/c.ts"),
    ).toBe("\\\\wsl.localhost\\Arch\\home\\user\\p\\a b\\c.ts");
  });

  it("keeps the host and the distro the folder itself used", () => {
    expect(wslToUnc("//wsl$/arch/home/b/p", "/home/b/x")).toBe(
      "\\\\wsl$\\arch\\home\\b\\x",
    );
  });

  it("refuses anything it cannot address", () => {
    // Not a WSL share, so there is no host or distro to build from.
    expect(wslToUnc("C:\\code", "/home/b/x")).toBeNull();
    // A relative path would land wherever the share happens to start.
    expect(wslToUnc("//wsl$/arch/home/b", "home/b/x")).toBeNull();
    // A path that climbs is not the file the snapshot named.
    expect(wslToUnc("//wsl$/arch/home/b", "/home/b/../../etc/passwd")).toBeNull();
  });
});

describe("liveFileUnc", () => {
  const folders = [
    { fsPath: "C:\\code" },
    { fsPath: "\\\\wsl.localhost\\Arch\\home\\b\\p\\thing" },
  ];

  it("maps the snapshot's path onto the folder that holds its repo", () => {
    expect(liveFileUnc(folders, "/home/b/p/thing", "src/a.ts")).toBe(
      "\\\\wsl.localhost\\Arch\\home\\b\\p\\thing\\src\\a.ts",
    );
  });

  it("falls back to any WSL folder's share when none holds the repo", () => {
    expect(liveFileUnc(folders, "/home/b/p/other", "src/a.ts")).toBe(
      "\\\\wsl.localhost\\Arch\\home\\b\\p\\other\\src\\a.ts",
    );
  });

  it("has nowhere to map to when no WSL folder is open", () => {
    expect(liveFileUnc([{ fsPath: "C:\\code" }], "/home/b/p/t", "a.ts")).toBeNull();
    expect(liveFileUnc([], "/home/b/p/t", "a.ts")).toBeNull();
  });

  it("refuses a path that climbs out of the repo", () => {
    expect(liveFileUnc(folders, "/home/b/p/thing", "../../etc/passwd")).toBeNull();
  });
});

describe("uncToWsl", () => {
  it("maps the UNC variants the broker accepts", () => {
    expect(uncToWsl("\\\\wsl.localhost\\Arch\\home\\user\\x")).toBe(
      "/home/user/x",
    );
    expect(uncToWsl("//wsl$/arch/home/user/x")).toBe("/home/user/x");
    expect(uncToWsl("\\\\WSL.LOCALHOST\\Arch\\home\\user\\x")).toBe(
      "/home/user/x",
    );
    expect(uncToWsl("C:\\x")).toBeNull();
  });

  it("takes mixed slashes and a trailing separator", () => {
    expect(uncToWsl("\\\\wsl.localhost\\Arch/home\\user/x/")).toBe(
      "/home/user/x",
    );
    expect(uncToWsl("\\\\wsl$\\Ubuntu-22.04\\srv\\app")).toBe("/srv/app");
  });

  it("maps a bare distro to the distro root", () => {
    expect(uncToWsl("\\\\wsl.localhost\\Arch")).toBe("/");
    expect(uncToWsl("//wsl$/Arch/")).toBe("/");
  });

  it("refuses anything that is not a WSL share", () => {
    expect(uncToWsl("")).toBeNull();
    expect(uncToWsl("/home/user/x")).toBeNull();
    expect(uncToWsl("\\\\server\\share\\x")).toBeNull();
    expect(uncToWsl("\\\\wsl.localhost")).toBeNull();
    expect(uncToWsl("//wsl.localhost//home/x")).toBeNull();
  });
});

describe("wslPathFor", () => {
  it("maps from fsPath, which is the only UNC-shaped member of a Uri", () => {
    const folder = {
      fsPath: "\\\\wsl.localhost\\archlinux\\home\\user\\p\\w",
      // `path` on such a Uri is `/archlinux/...`: it must not be used.
      path: "/archlinux/home/user/p/w",
    };
    expect(wslPathFor(folder)).toBe("/home/user/p/w");
  });

  it("returns null for a Windows drive folder", () => {
    expect(wslPathFor({ fsPath: "c:\\Users\\user\\repo" })).toBeNull();
  });
});

describe("wslHomeFor", () => {
  it("reads the distro and user out of a WSL workspace folder", () => {
    expect(
      wslHomeFor("\\\\wsl.localhost\\archlinux\\home\\user\\p\\w"),
    ).toEqual({ host: "wsl.localhost", distro: "archlinux", user: "user" });
    expect(wslHomeFor("//wsl$/Ubuntu-22.04/home/user")).toEqual({
      host: "wsl$",
      distro: "Ubuntu-22.04",
      user: "user",
    });
  });

  it("returns null when the folder is not under /home/<user>", () => {
    expect(wslHomeFor("\\\\wsl.localhost\\archlinux\\srv\\app")).toBeNull();
    expect(wslHomeFor("C:\\Users\\user")).toBeNull();
  });

  it("refuses exactly what uncToWsl refuses", () => {
    const refused = [
      "//wsl.localhost/Arch//home/b",
      "//wsl.localhost//home/b",
      "C:\\Users\\user",
      "//other-share/Arch/home/b",
      "",
    ];
    for (const path of refused) {
      expect(uncToWsl(path)).toBeNull();
      expect(wslHomeFor(path)).toBeNull();
    }
  });
});

describe("tokenPathFor", () => {
  it("keeps the UNC host the folder itself used", () => {
    const localhost = wslHomeFor("\\\\wsl.localhost\\archlinux\\home\\user");
    expect(tokenPathFor(localhost!)).toBe(
      "\\\\wsl.localhost\\archlinux\\home\\user\\.hermes\\plugin-data\\vscode-review\\token",
    );
    const dollar = wslHomeFor("\\\\wsl$\\archlinux\\home\\user");
    expect(tokenPathFor(dollar!)).toBe(
      "\\\\wsl$\\archlinux\\home\\user\\.hermes\\plugin-data\\vscode-review\\token",
    );
  });
});

describe("pathContains", () => {
  it("holds a folder itself and anything under it", () => {
    expect(pathContains("/home/b/p/thing", "/home/b/p/thing")).toBe(true);
    expect(pathContains("/home/b/p", "/home/b/p/thing")).toBe(true);
    expect(pathContains("/home/b/p/", "/home/b/p/thing/")).toBe(true);
    expect(pathContains("/", "/home/b")).toBe(true);
  });

  it("only matches on a path separator", () => {
    expect(pathContains("/home/b/p/thing", "/home/b/p/thing-2")).toBe(false);
    expect(pathContains("/home/b/p/thing", "/home/b/p/thingy/x")).toBe(false);
  });

  it("is case-sensitive and refuses an empty side", () => {
    expect(pathContains("/home/B/p", "/home/b/p/x")).toBe(false);
    expect(pathContains("", "/home/b")).toBe(false);
    expect(pathContains("/home/b", "")).toBe(false);
  });
});
