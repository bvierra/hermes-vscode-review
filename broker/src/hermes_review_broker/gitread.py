"""Read file contents out of git trees and tell whether commented lines moved.

Every git call goes through ``subprocess.run`` with an argv list, never a shell,
and never raises: a missing repo, tree or path is reported as absent instead,
as is a git call that runs past its timeout.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

__all__ = [
    "MAX_TEXT_BYTES",
    "blob_size",
    "blob_text_for_display",
    "is_binary",
    "lines_changed",
    "read_blob",
    "text_for_display",
    "tree_exists",
]

#: Content larger than this is served as a placeholder line instead of text.
MAX_TEXT_BYTES = 1_000_000

_NUL_SNIFF_BYTES = 8000

#: No single git call may hold a request thread longer than this.
_GIT_TIMEOUT_SECONDS = 10

_HUNK_RE = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+")


def _git(
    repo: Path | str,
    *args: str,
    stdin: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run a git command in ``repo``, capturing bytes and swallowing failures."""
    try:
        return subprocess.run(
            # --literal-pathspecs: a file name is a name, never a glob.
            ["git", "-C", str(repo), "--no-pager", "--literal-pathspecs", *args],
            input=stdin,
            capture_output=True,
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:  # stalled mount, held lock
        return subprocess.CompletedProcess(args=[], returncode=124, stdout=b"", stderr=str(exc).encode())
    except OSError as exc:  # git missing, repo path unusable
        return subprocess.CompletedProcess(args=[], returncode=127, stdout=b"", stderr=str(exc).encode())


def read_blob(repo: Path | str, treeish: str, path: str) -> bytes | None:
    """Return the bytes of ``path`` in ``treeish``, or None when it is absent.

    A directory, a missing path, an unknown tree and an unusable repo all read
    as absent.
    """
    proc = _git(repo, "cat-file", "blob", f"{treeish}:{path}")
    if proc.returncode != 0:
        return None
    return proc.stdout


def tree_exists(repo: Path | str, treeish: str) -> bool:
    """True when ``treeish`` still resolves to a tree git can read.

    A snapshot's tree lives only as long as the hidden ref the plugin wrote it
    against: once retention deletes that ref and git collects the objects, the
    tree is gone. :func:`read_blob` cannot tell that from a file the snapshot
    never carried — both are "no such object" — so the two are told apart by
    asking after the tree itself.
    """
    proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{treeish}^{{tree}}")
    return proc.returncode == 0


def blob_size(repo: Path | str, treeish: str, path: str) -> int | None:
    """Return the byte size of ``path`` in ``treeish`` without reading it.

    None whenever the blob is absent or unreadable, on the same terms as
    :func:`read_blob`.
    """
    proc = _git(
        repo,
        "cat-file",
        "--batch-check=%(objecttype) %(objectsize)",
        stdin=f"{treeish}:{path}\n".encode(),
    )
    if proc.returncode != 0:
        return None
    fields = proc.stdout.split()
    # A tree, a tag or a missing object is absent as far as content goes.
    if len(fields) != 2 or fields[0] != b"blob":
        return None
    try:
        return int(fields[1])
    except ValueError:
        return None


def is_binary(data: bytes) -> bool:
    """True when there is a NUL byte in the first 8000 bytes."""
    return b"\x00" in data[:_NUL_SNIFF_BYTES]


def text_for_display(data: bytes) -> str:
    """Decode ``data`` for display, replacing oversized content with a placeholder."""
    if len(data) > MAX_TEXT_BYTES:
        return f"(file too large to show: {len(data)} bytes)"
    return data.decode("utf-8", errors="replace")


def blob_text_for_display(repo: Path | str, treeish: str, path: str) -> str | None:
    """Return displayable text for ``path`` in ``treeish``, or None when absent.

    The size is asked of git first, so content over ``MAX_TEXT_BYTES`` becomes
    the placeholder without ever being pulled into memory.
    """
    size = blob_size(repo, treeish, path)
    if size is None:
        return None
    if size > MAX_TEXT_BYTES:
        return f"(file too large to show: {size} bytes)"
    data = read_blob(repo, treeish, path)
    if data is None:
        return None
    return text_for_display(data)


def lines_changed(
    repo: Path | str,
    old_tree: str,
    new_tree: str,
    path: str,
    start: int,
    end: int,
) -> bool:
    """True when lines ``[start, end]`` of ``path`` no longer stand as they were.

    That means any of those old lines is modified or deleted in ``new_tree``, or
    the file itself was deleted or renamed away. A binary file that changed at
    all counts, whatever the range, because git reports no lines for it. Pure
    insertions elsewhere in the file do not count. A git failure reads as "no
    detectable change".
    """
    if start > end:
        start, end = end, start
    proc = _git(
        repo,
        "diff",
        "-U0",
        "--find-renames",
        "--no-ext-diff",
        old_tree,
        new_tree,
        "--",
        path,
    )
    if proc.returncode != 0:
        return False

    for line in proc.stdout.splitlines():
        if line.startswith(b"deleted file mode") or line.startswith(b"rename from "):
            # The anchored file is gone from the new tree entirely. The rename
            # arm only fires if the old-path pathspec on the diff is dropped:
            # with it, git reports a rename away as a plain deletion.
            return True
        if line.startswith(b"Binary files "):
            # No hunks are printed for a binary, so no range survives the edit.
            return True
        match = _HUNK_RE.match(line)
        if match is None:
            continue
        old_start = int(match.group(1))
        old_count = 1 if match.group(2) is None else int(match.group(2))
        if old_count == 0:
            # A pure insertion: no old line was touched.
            continue
        old_end = old_start + old_count - 1
        if old_start <= end and start <= old_end:
            return True
    return False
