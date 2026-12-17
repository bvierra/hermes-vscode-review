"""The plugin's process handling and editor lookup on Linux, macOS and Windows.

Each platform branch is chosen by ``procutil.is_windows()`` /
``procutil.is_macos()``, so every branch is exercised on every CI runner by
patching those, and nothing here starts a real editor or a real broker.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

import procutil
import snapshot as snap
import tools as tools_module

CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000


class FakeProcess:
    pid = 4321

    def __init__(self) -> None:
        self.killed = 0
        self.returncode = 0

    def kill(self) -> None:
        self.killed += 1


class RecordingPopen:
    """Stands in for ``subprocess.Popen``: records argv and keywords, runs nothing."""

    made: list[tuple[list[str], dict]] = []

    def __init__(self, argv, **kwargs) -> None:
        RecordingPopen.made.append((list(argv), kwargs))
        self.args = argv
        self.pid = 4321
        self.returncode = 0

    def communicate(self, input=None, timeout=None):
        return b"", b""


@pytest.fixture
def recording_popen(monkeypatch):
    RecordingPopen.made = []
    monkeypatch.setattr(subprocess, "Popen", RecordingPopen)
    return RecordingPopen.made


def on(monkeypatch, platform: str) -> None:
    monkeypatch.setattr(procutil, "is_windows", lambda: platform == "windows")
    monkeypatch.setattr(procutil, "is_macos", lambda: platform == "macos")


# -- killing a stuck git ------------------------------------------------------


def test_kill_on_windows_uses_proc_kill(monkeypatch):
    on(monkeypatch, "windows")
    groups: list = []
    monkeypatch.setattr(os, "killpg", lambda *a: groups.append(a), raising=False)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid, raising=False)
    proc = FakeProcess()

    snap._kill_group(proc)

    assert proc.killed == 1
    assert groups == []


def test_kill_on_posix_kills_the_group(monkeypatch):
    on(monkeypatch, "linux")
    groups: list = []
    monkeypatch.setattr(os, "getpgid", lambda pid: pid + 1, raising=False)
    monkeypatch.setattr(os, "killpg", lambda pg, sig: groups.append((pg, sig)), raising=False)
    proc = FakeProcess()

    snap._kill_group(proc)

    # SIGKILL is 9 on Linux and macOS; the group, not just git, gets it.
    assert groups == [(4322, 9)]
    assert proc.killed == 0


def test_kill_on_posix_falls_back_to_the_process_when_the_group_is_gone(monkeypatch):
    on(monkeypatch, "linux")

    def gone(pid):
        raise ProcessLookupError(pid)

    groups: list = []
    monkeypatch.setattr(os, "getpgid", gone, raising=False)
    # Not defined on Windows, where this branch is still exercised.
    monkeypatch.setattr(os, "killpg", lambda *a: groups.append(a), raising=False)
    proc = FakeProcess()

    snap._kill_group(proc)

    assert proc.killed == 1
    assert groups == []


# -- starting git and the editor ----------------------------------------------


def test_spawn_flags_on_windows_create_a_new_process_group(tmp_path, monkeypatch, recording_popen):
    on(monkeypatch, "windows")
    monkeypatch.setattr(tools_module, "code_path", lambda: "code")

    snap._run(str(tmp_path), ["status"])
    assert tools_module._open_editor(str(tmp_path)) is None

    assert [argv[0] for argv, _ in recording_popen] == ["git", "code"]
    for _, kwargs in recording_popen:
        assert kwargs["creationflags"] & CREATE_NEW_PROCESS_GROUP
        assert "start_new_session" not in kwargs
        assert not kwargs.get("shell")


def test_git_on_windows_never_opens_a_console(tmp_path, monkeypatch, recording_popen):
    # Hermes often has no console (the desktop app, a background gateway), and
    # each console program it starts would then flash a window of its own. A
    # snapshot runs git several times per turn. The editor is a GUI and keeps
    # the plain flags.
    on(monkeypatch, "windows")
    monkeypatch.setattr(tools_module, "code_path", lambda: "code")

    snap._run(str(tmp_path), ["status"])
    assert tools_module._open_editor(str(tmp_path)) is None

    (_, git_kwargs), (_, code_kwargs) = recording_popen
    assert git_kwargs["creationflags"] == CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    assert code_kwargs["creationflags"] == CREATE_NEW_PROCESS_GROUP


def test_spawn_flags_on_posix_start_a_new_session(tmp_path, monkeypatch, recording_popen):
    on(monkeypatch, "linux")
    monkeypatch.setattr(tools_module, "code_path", lambda: "code")

    snap._run(str(tmp_path), ["status"])
    assert tools_module._open_editor(str(tmp_path)) is None

    assert len(recording_popen) == 2
    for _, kwargs in recording_popen:
        assert kwargs["start_new_session"] is True
        assert "creationflags" not in kwargs


@pytest.mark.parametrize(("platform", "device"), [("windows", "NUL"), ("linux", "/dev/null")])
def test_hooks_path_points_at_the_platform_null_device(
    platform, device, tmp_path, monkeypatch, recording_popen
):
    on(monkeypatch, platform)

    snap._run(str(tmp_path), ["status"])

    [(argv, _)] = recording_popen
    assert argv[:5] == ["git", "-C", str(tmp_path), "-c", f"core.hooksPath={device}"]
    assert "/dev/null" not in argv[5:]


def test_empty_tree_is_hashed_from_stdin_not_a_device_path(tmp_path, monkeypatch, recording_popen):
    on(monkeypatch, "windows")

    snap._empty_tree(str(tmp_path), timeout=5)

    [(argv, kwargs)] = recording_popen
    assert argv[5:] == ["hash-object", "-t", "tree", "--stdin"]
    assert kwargs["stdin"] is subprocess.PIPE


# -- finding VS Code ----------------------------------------------------------


def _launcher(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("@echo off\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def find(monkeypatch, tmp_path):
    tools_module.find_code.cache_clear()
    # A WSL-style install that matches, so a branch that wrongly consults the
    # WSL globs is caught on every platform.
    wsl = _launcher(tmp_path / "mnt" / "Users" / "u" / "bin" / "code")
    monkeypatch.setattr(tools_module, "WINDOWS_CODE_GLOBS", (str(wsl),))
    monkeypatch.setattr(tools_module.shutil, "which", lambda name: "/on/path/code" if name == "code" else None)
    yield tools_module.find_code
    tools_module.find_code.cache_clear()


def test_find_code_on_windows_prefers_the_user_install(tmp_path, monkeypatch, find):
    on(monkeypatch, "windows")
    local = tmp_path / "LocalAppData"
    programs = tmp_path / "ProgramFiles"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("ProgramFiles", str(programs))
    user = _launcher(local / "Programs" / "Microsoft VS Code" / "bin" / "code.cmd")
    machine = _launcher(programs / "Microsoft VS Code" / "bin" / "code.cmd")

    assert find() == str(user)

    user.unlink()
    find.cache_clear()
    assert find() == str(machine)

    machine.unlink()
    find.cache_clear()
    assert find() == "/on/path/code"


def test_find_code_on_macos_finds_the_app_bundle(tmp_path, monkeypatch, find):
    on(monkeypatch, "macos")
    bundle = "Visual Studio Code.app/Contents/Resources/app/bin/code"
    assert tools_module.MACOS_CODE_PATHS == (
        f"/Applications/{bundle}",
        f"~/Applications/{bundle}",
    )
    system = tmp_path / "Applications" / bundle
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    # expanduser reads USERPROFILE, not HOME, when the tests run on Windows.
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(
        tools_module, "MACOS_CODE_PATHS", (str(system), tools_module.MACOS_CODE_PATHS[1])
    )
    per_user = _launcher(home / "Applications" / bundle)

    # Compared as paths: on a Windows host expanduser joins with "/" after
    # the home directory's "\\" separators.
    assert find() == os.path.expanduser(f"~/Applications/{bundle}")
    assert Path(find()) == per_user

    _launcher(system)
    find.cache_clear()
    assert find() == str(system)

    system.unlink()
    per_user.unlink()
    find.cache_clear()
    assert find() == "/on/path/code"


def test_find_code_on_linux_without_windows_falls_back_to_path(tmp_path, monkeypatch, find):
    on(monkeypatch, "linux")
    monkeypatch.setattr(tools_module, "WINDOWS_CODE_GLOBS", (str(tmp_path / "nowhere/*/code"),))

    assert find() == "/on/path/code"

    monkeypatch.setattr(tools_module.shutil, "which", lambda name: None)
    find.cache_clear()
    assert find() == "code"


def test_find_code_on_linux_prefers_the_wsl_windows_install(tmp_path, monkeypatch, find):
    on(monkeypatch, "linux")

    assert find() == tools_module.WINDOWS_CODE_GLOBS[0]


# -- repository paths -------------------------------------------------------


def test_repo_root_keeps_git_output_unchanged(monkeypatch):
    seen: list = []

    def fake_run(cwd, args, **kwargs):
        seen.append((cwd, args))
        return subprocess.CompletedProcess(args, 0, "C:/Users/x/My Repo\n", "")

    monkeypatch.setattr(snap, "_run", fake_run)

    assert snap.repo_root("C:\\Users\\x\\My Repo\\sub") == "C:/Users/x/My Repo"
    assert seen == [("C:\\Users\\x\\My Repo\\sub", ["rev-parse", "--show-toplevel"])]
