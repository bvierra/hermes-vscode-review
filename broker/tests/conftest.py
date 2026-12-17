"""Shared fixtures for the broker test suite."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from hermes_review_broker.store import SessionIn, SnapshotIn, Store


class TempRepo:
    """A throwaway git repo whose trees are built straight from a dict of files."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def git(self, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(self.path), "--literal-pathspecs", *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout

    def write_tree(self, files: dict[str, str | bytes]) -> str:
        """Stage exactly ``files`` (nothing else) and return the written tree oid."""
        self.git("read-tree", "--empty")
        for rel, content in files.items():
            target = self.path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            data = content.encode() if isinstance(content, str) else content
            target.write_bytes(data)
            # -f: stage the file whatever any ignore rule says about the name.
            self.git("add", "-f", "--", rel)
        return self.git("write-tree").strip()


@pytest.fixture
def repo(tmp_path, monkeypatch) -> TempRepo:
    # Neutralise the developer's global and system git config for the fixture
    # and for the code under test: an inherited core.autocrlf, excludesFile or
    # init.templateDir would otherwise change the staged blobs and the hunks.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(root)],
        capture_output=True,
        text=True,
        check=True,
    )
    return TempRepo(root)


class FakeClock:
    """A hand-wound clock, so liveness windows are deterministic in tests."""

    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(tmp_path, clock) -> Store:
    s = Store(tmp_path / "broker.db", now=clock)
    yield s
    s.close()


def make_session(
    session_id: str = "sess-a",
    *,
    kind: str = "desktop",
    title: str = "A session",
    repo_root: str = "/home/b/repo",
    process_id: str = "111-aaaaaaaa",
    **overrides,
) -> SessionIn:
    fields = dict(
        session_id=session_id,
        session_key=f"key-{session_id}",
        kind=kind,
        title=title,
        profile="default",
        cwd=repo_root,
        repo_root=repo_root,
        base_commit="base0",
        process_id=process_id,
    )
    fields.update(overrides)
    return SessionIn(**fields)


def make_snapshot(
    *,
    created_at: float,
    files: list[dict] | None = None,
    tree_oid: str = "tree0",
    **overrides,
) -> SnapshotIn:
    fields = dict(
        tree_oid=tree_oid,
        base_commit="base0",
        created_at=created_at,
        files=[{"status": "M", "path": "src/a.py"}] if files is None else files,
        base_moved=False,
        paths=None,
    )
    fields.update(overrides)
    return SnapshotIn(**fields)
