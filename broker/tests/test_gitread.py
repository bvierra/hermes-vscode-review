"""Tests for reading blobs and detecting changed lines between git trees."""

from __future__ import annotations

import os
import subprocess

from hermes_review_broker import gitread
from hermes_review_broker.gitread import (
    MAX_TEXT_BYTES,
    blob_size,
    blob_text_for_display,
    is_binary,
    lines_changed,
    read_blob,
    text_for_display,
)

NUMBERED = "".join(f"line {n}\n" for n in range(1, 21))


def test_test_repo_ignores_the_developer_git_config(repo):
    assert os.environ.get("GIT_CONFIG_GLOBAL") == "/dev/null"
    assert os.environ.get("GIT_CONFIG_NOSYSTEM") == "1"

    # A name a personal ignore rule would exclude still reaches the tree.
    tree = repo.write_tree({"build.log": "entry\n"})

    assert read_blob(repo.path, tree, "build.log") == b"entry\n"


def test_read_blob_returns_content(repo):
    tree = repo.write_tree({"src/a.py": "hello\n"})

    assert read_blob(repo.path, tree, "src/a.py") == b"hello\n"


def test_read_blob_absent_is_none(repo):
    tree = repo.write_tree({"src/a.py": "hello\n"})

    assert read_blob(repo.path, tree, "src/gone.py") is None
    assert read_blob(repo.path, tree, "src") is None
    assert read_blob(repo.path, "0" * 40, "src/a.py") is None
    assert read_blob(repo.path / "nope", tree, "src/a.py") is None


def test_binary_detection():
    assert is_binary(b"plain text\nwith lines\n") is False
    assert is_binary(b"") is False
    assert is_binary(b"PNG\x00\x01\x02") is True
    # A NUL past the first 8000 bytes does not make the file binary.
    assert is_binary(b"a" * 8000 + b"\x00") is False
    assert is_binary(b"a" * 7999 + b"\x00") is True


def test_text_for_display_replaces_oversized_content():
    big = b"x" * (MAX_TEXT_BYTES + 1)

    assert text_for_display(big) == f"(file too large to show: {len(big)} bytes)"
    assert text_for_display(b"x" * MAX_TEXT_BYTES) == "x" * MAX_TEXT_BYTES
    assert text_for_display(b"caf\xc3\xa9\n") == "café\n"


def test_blob_size_reports_bytes_without_reading(repo):
    tree = repo.write_tree({"src/a.py": "hello\n"})

    assert blob_size(repo.path, tree, "src/a.py") == 6
    assert blob_size(repo.path, tree, "src/gone.py") is None
    assert blob_size(repo.path, tree, "src") is None
    assert blob_size(repo.path, "0" * 40, "src/a.py") is None
    assert blob_size(repo.path / "nope", tree, "src/a.py") is None


def test_oversized_blob_is_never_read(repo, monkeypatch):
    oversized = MAX_TEXT_BYTES + 1
    tree = repo.write_tree({"big.txt": "x" * oversized})

    def explode(*args, **kwargs):
        raise AssertionError("read_blob called for an oversized blob")

    monkeypatch.setattr(gitread, "read_blob", explode)

    assert blob_text_for_display(repo.path, tree, "big.txt") == (
        f"(file too large to show: {oversized} bytes)"
    )


def test_blob_text_for_display_returns_text_and_none(repo):
    tree = repo.write_tree({"a.txt": "caf\u00e9\n"})

    assert blob_text_for_display(repo.path, tree, "a.txt") == "café\n"
    assert blob_text_for_display(repo.path, tree, "gone.txt") is None


def test_a_stalled_git_reads_as_absent(repo, monkeypatch):
    tree = repo.write_tree({"a.txt": NUMBERED})

    def stall(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=["git"], timeout=10)

    monkeypatch.setattr(gitread.subprocess, "run", stall)

    assert read_blob(repo.path, tree, "a.txt") is None
    assert blob_size(repo.path, tree, "a.txt") is None
    assert lines_changed(repo.path, tree, tree, "a.txt", 1, 2) is False


def test_git_calls_carry_a_timeout(repo, monkeypatch):
    tree = repo.write_tree({"a.txt": NUMBERED})
    seen = []
    real_run = subprocess.run

    def record(*args, **kwargs):
        seen.append(kwargs.get("timeout"))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(gitread.subprocess, "run", record)

    read_blob(repo.path, tree, "a.txt")
    lines_changed(repo.path, tree, tree, "a.txt", 1, 2)

    assert seen and all(t is not None for t in seen)


def test_lines_changed_true_when_edited_inside_range(repo):
    old = repo.write_tree({"a.txt": NUMBERED})
    edited = NUMBERED.replace("line 5\n", "line 5 edited\n")
    new = repo.write_tree({"a.txt": edited})

    assert lines_changed(repo.path, old, new, "a.txt", 4, 6) is True


def test_lines_changed_false_when_edit_outside_range(repo):
    old = repo.write_tree({"a.txt": NUMBERED})
    edited = NUMBERED.replace("line 18\n", "line 18 edited\n")
    new = repo.write_tree({"a.txt": edited})

    assert lines_changed(repo.path, old, new, "a.txt", 4, 6) is False


def test_lines_changed_takes_the_path_literally(repo):
    edited = NUMBERED.replace("line 5\n", "line 5 edited\n")
    old = repo.write_tree({"a[1].txt": NUMBERED, "a1.txt": NUMBERED})
    new = repo.write_tree({"a[1].txt": NUMBERED, "a1.txt": edited})

    # Only the sibling that the glob would match was edited.
    assert lines_changed(repo.path, old, new, "a[1].txt", 4, 6) is False
    assert lines_changed(repo.path, old, new, "a1.txt", 4, 6) is True


def test_lines_changed_false_when_nothing_changed(repo):
    old = repo.write_tree({"a.txt": NUMBERED})
    new = repo.write_tree({"a.txt": NUMBERED, "b.txt": "other\n"})

    assert lines_changed(repo.path, old, new, "a.txt", 1, 20) is False


def test_lines_changed_false_for_pure_insertion_after_range(repo):
    old = repo.write_tree({"a.txt": NUMBERED})
    new = repo.write_tree({"a.txt": NUMBERED.replace("line 7\n", "line 7\ninserted\n")})

    assert lines_changed(repo.path, old, new, "a.txt", 2, 4) is False


def test_lines_changed_false_for_pure_insertion_inside_range(repo):
    old = repo.write_tree({"a.txt": NUMBERED})
    new = repo.write_tree({"a.txt": NUMBERED.replace("line 3\n", "line 3\ninserted\n")})

    # Nothing the comment anchored to was touched; a new line merely joined them.
    assert lines_changed(repo.path, old, new, "a.txt", 2, 4) is False


def test_lines_changed_true_when_file_deleted(repo):
    old = repo.write_tree({"a.txt": NUMBERED, "keep.txt": "k\n"})
    new = repo.write_tree({"keep.txt": "k\n"})

    assert lines_changed(repo.path, old, new, "a.txt", 1, 2) is True
    # Still true for a range nowhere near the start of the deleted file.
    assert lines_changed(repo.path, old, new, "a.txt", 19, 20) is True


def test_lines_changed_true_when_binary_modified(repo):
    old = repo.write_tree({"b.bin": b"\x00\x01\x02binary payload\n"})
    new = repo.write_tree({"b.bin": b"\x00\x01\x02binary payload changed\n"})

    # git prints "Binary files ... differ" and no hunk, so any anchored range
    # in the file has to be treated as no longer trustworthy.
    assert lines_changed(repo.path, old, new, "b.bin", 1, 1) is True
    assert lines_changed(repo.path, old, new, "b.bin", 900, 999) is True


def test_lines_changed_true_when_renamed(repo):
    old = repo.write_tree({"a.txt": NUMBERED})
    new = repo.write_tree({"moved/a.txt": NUMBERED})

    assert lines_changed(repo.path, old, new, "a.txt", 1, 2) is True


def test_lines_changed_false_on_git_failure(repo):
    tree = repo.write_tree({"a.txt": NUMBERED})

    assert lines_changed(repo.path, tree, "0" * 40, "a.txt", 1, 2) is False
    assert lines_changed(repo.path / "nope", tree, tree, "a.txt", 1, 2) is False
