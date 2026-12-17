"""Snapshot a repository's working tree without disturbing the user's checkout.

Every snapshot is written through a throwaway index under ``$TMPDIR``, so the
real index, HEAD and branch are never touched. The resulting tree is kept alive
by a commit under ``refs/hermes-review/<session_id>/<seq>``.

Stdlib only: this runs inside Hermes's own interpreter.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field

from . import procutil

log = logging.getLogger(__name__)

REF_PREFIX = "refs/hermes-review"
DEFAULT_TIMEOUT = 20.0
# rev-parse and merge-base are cheap everywhere; anything slower than this is a
# stalled filesystem, and waiting on it would just eat the snapshot's budget.
QUERY_TIMEOUT = 3.0
# An un-ignored node_modules produces tens of thousands of changes well inside
# the budget, and all of them would be sent and drawn. Past this many the list
# stops being something a person reads, so it is cut and the count kept.
MAX_FILES = 2000
# How long a snapshot ref is kept after it was taken, and the budget the
# pruning gets. Listing and deleting refs is local and index-free; past this
# the repository is unwell and the prune is not worth waiting on.
DEFAULT_RETENTION_DAYS = 30.0
PRUNE_TIMEOUT = 10.0
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

# `git commit-tree` needs an identity and would otherwise honour the user's
# `commit.gpgsign`, popping a signing prompt on every turn. Both are pinned.
_IDENTITY = {
    "GIT_AUTHOR_NAME": "Hermes Review",
    "GIT_AUTHOR_EMAIL": "hermes-review@localhost",
    "GIT_COMMITTER_NAME": "Hermes Review",
    "GIT_COMMITTER_EMAIL": "hermes-review@localhost",
}


@dataclass(frozen=True)
class FileChange:
    """One path changed between the base commit and the snapshot tree."""

    status: str
    path: str
    old_path: str | None = None


@dataclass(frozen=True)
class SnapshotResult:
    tree: str
    ref_commit: str
    files: list[FileChange] = field(default_factory=list)
    truncated: bool = False
    total_files: int = 0


class _Budget:
    """A single deadline shared by every git call of one snapshot."""

    def __init__(self, timeout: float) -> None:
        self.timeout = timeout
        self._deadline = time.monotonic() + max(0.0, timeout)

    def remaining(self) -> float:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired("git", self.timeout)
        return left


def _kill_group(proc: subprocess.Popen) -> None:
    """Kill the whole process group, not just git itself.

    A clean/smudge filter (git-lfs is the common one) is a grandchild: killing
    only the direct child leaves it running forever. The child was started in
    its own session, so the group id is its pid and nothing else is in it.
    Windows has no group kill, so there only git itself is killed.
    """
    procutil.kill_group(proc)


def _run(
    repo: str,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    check: bool = True,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess:
    """Run one git command in ``repo``. No shell, argv only.

    ``core.hooksPath`` is pointed at the null device (``/dev/null``, ``NUL``
    on Windows) so none of the user's hooks run: a snapshot fires
    ``post-index-change`` three times and ``reference-transaction`` once per
    turn otherwise, and a hook that rejects or stalls would take the snapshot
    with it.
    """
    full_env = None
    if env:
        full_env = dict(os.environ)
        full_env.update(env)
    proc = subprocess.Popen(
        ["git", "-C", repo, "-c", f"core.hooksPath={procutil.null_device()}", *args],
        # Never inherited: a filter or a credential helper that asks a
        # question would be answered with whatever the user is typing to
        # Hermes, and would wait for it.
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        # Bytes, not text: a text-mode pipe on Windows writes each "\n" as
        # "\r\n", and ``update-ref --stdin`` rejects every such line.
        env=full_env,
        **procutil.own_group_kwargs(no_window=True),
    )
    try:
        raw_out, raw_err = proc.communicate(
            input=None if stdin_text is None else stdin_text.encode("utf-8"),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        try:
            proc.communicate(timeout=5)  # reap, pipes are closed by the kill
        except subprocess.TimeoutExpired:
            pass
        raise
    out, err = _text(raw_out), _text(raw_err)
    if check and proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, proc.args, out, err)
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def _text(raw: bytes | None) -> str:
    """git's output as text: UTF-8, whatever the locale says, and newlines
    left as git wrote them (``\\n`` on every platform)."""
    return (raw or b"").decode("utf-8", errors="replace")


def repo_root(cwd: str, timeout: float = QUERY_TIMEOUT) -> str | None:
    """The top level of the repository containing ``cwd``, or None."""
    try:
        out = _run(cwd, ["rev-parse", "--show-toplevel"], timeout=timeout)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return None
    root = out.stdout.strip()
    return root or None


def _head(repo: str, timeout: float | None) -> str:
    out = _run(
        repo,
        ["rev-parse", "--verify", "--quiet", "HEAD"],
        timeout=timeout,
        check=False,
    )
    return out.stdout.strip() if out.returncode == 0 else ""


def head(repo: str, timeout: float = QUERY_TIMEOUT) -> str:
    """The current commit, or "" when HEAD is unborn or unreadable."""
    try:
        return _head(repo, timeout)
    except (subprocess.TimeoutExpired, OSError):
        return ""


def merge_base(repo: str, ref: str, timeout: float = QUERY_TIMEOUT) -> str:
    """Where ``ref`` and HEAD meet, or "" when ``ref`` is unknown or unrelated."""
    try:
        out = _run(repo, ["merge-base", ref, "HEAD"], timeout=timeout, check=False)
    except (subprocess.TimeoutExpired, OSError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def effective_base(
    repo: str, base: str, timeout: float = QUERY_TIMEOUT
) -> tuple[str, bool]:
    """Resolve ``base`` against the current HEAD.

    Returns ``(base, False)`` while ``base`` is still an ancestor of HEAD, and
    ``(merge-base(base, HEAD), True)`` once it is not — a branch switch, a reset
    or a rebase under the session. The second element is the ``base_moved`` flag.

    ``timeout`` is the total budget across the two or three calls this makes.
    When the check cannot be completed the answer is unknown, so it fails
    closed with ``base_moved`` True rather than claiming the base held.
    """
    if not base:
        return "", False
    budget = _Budget(timeout)
    try:
        current = _head(repo, budget.remaining())
        if not current:
            return "", True
        ancestor = _run(
            repo,
            ["merge-base", "--is-ancestor", base, "HEAD"],
            timeout=budget.remaining(),
            check=False,
        )
        if ancestor.returncode == 0:
            return base, False
        merged = _run(
            repo,
            ["merge-base", base, "HEAD"],
            timeout=budget.remaining(),
            check=False,
        )
        if merged.returncode != 0:
            # No common history at all: fall back to the empty tree.
            return "", True
        return merged.stdout.strip(), True
    except (subprocess.TimeoutExpired, OSError):
        return base, True


def _empty_tree(repo: str, timeout: float | None) -> str:
    """The empty tree object id, asked of git so the hash algorithm matches.

    The empty content comes from stdin rather than a device path, which is
    spelled differently on every platform.
    """
    out = _run(
        repo,
        ["hash-object", "-t", "tree", "--stdin"],
        timeout=timeout,
        stdin_text="",
    )
    return out.stdout.strip()


def parse_name_status(raw: str) -> list[FileChange]:
    """Parse ``git diff --name-status -M -z`` output.

    Fields are NUL separated: ``<status>\\0<path>\\0`` and, for renames and
    copies, ``<status><score>\\0<old>\\0<new>\\0``.
    """
    fields = [f for f in raw.split("\0") if f != ""]
    changes: list[FileChange] = []
    i = 0
    while i < len(fields):
        raw_status = fields[i]
        status = raw_status[:1]
        i += 1
        if i >= len(fields):
            break
        if status in ("R", "C"):
            if i + 1 >= len(fields):
                break
            changes.append(FileChange(status, fields[i + 1], fields[i]))
            i += 2
        else:
            changes.append(FileChange(status, fields[i]))
            i += 1
    return changes


def _check_session_id(session_id: str) -> None:
    """A session id becomes a ref component, so it has to look like one.

    An id with a space, a slash or ``..`` makes ``update-ref`` exit 128 and
    every snapshot of that session disappears behind one warning line. That is
    a caller's bug, so it is raised rather than swallowed.
    """
    if (
        not _SESSION_ID_RE.match(session_id)
        or ".." in session_id
        or session_id[0] in ".-"
    ):
        raise ValueError(f"session_id is not a valid ref component: {session_id!r}")


def take_snapshot(
    repo: str,
    session_id: str,
    seq: int,
    base: str,
    timeout: float = DEFAULT_TIMEOUT,
) -> SnapshotResult | None:
    """Capture the working tree of ``repo`` as a tree object plus a hidden ref.

    ``timeout`` is the total budget across every git call, so a huge or
    pathological repository can never stall the turn that calls this. On
    timeout the snapshot is skipped: nothing is raised, None is returned.

    A ``session_id`` that cannot be a ref component raises ValueError.
    """
    _check_session_id(session_id)
    budget = _Budget(timeout)
    fd, index_path = tempfile.mkstemp(prefix="hermes-review-index-", dir=None)
    os.close(fd)
    os.unlink(index_path)  # git writes the index itself; an empty file is not one
    index_env = {"GIT_INDEX_FILE": index_path}
    try:
        current = _head(repo, budget.remaining())
        read_tree = ["read-tree", "HEAD"] if current else ["read-tree", "--empty"]
        _run(repo, read_tree, env=index_env, timeout=budget.remaining())
        _run(repo, ["add", "-A"], env=index_env, timeout=budget.remaining())
        tree = _run(
            repo, ["write-tree"], env=index_env, timeout=budget.remaining()
        ).stdout.strip()

        commit_args = ["commit-tree", "--no-gpg-sign", tree]
        if base:
            commit_args += ["-p", base]
        commit_args += ["-m", f"hermes-review {session_id} #{seq}"]
        ref_commit = _run(
            repo, commit_args, env=_IDENTITY, timeout=budget.remaining()
        ).stdout.strip()

        ref = f"{REF_PREFIX}/{session_id}/{seq}"
        _run(repo, ["update-ref", ref, ref_commit], timeout=budget.remaining())

        diff_base = base or _empty_tree(repo, budget.remaining())
        raw = _run(
            repo,
            ["diff", "--name-status", "-M", "-z", diff_base, tree],
            timeout=budget.remaining(),
        ).stdout
        changes = parse_name_status(raw)
        return SnapshotResult(
            tree=tree,
            ref_commit=ref_commit,
            files=changes[:MAX_FILES],
            truncated=len(changes) > MAX_FILES,
            total_files=len(changes),
        )
    except subprocess.TimeoutExpired:
        log.warning("snapshot skipped: timeout")
        return None
    except (subprocess.CalledProcessError, OSError) as exc:
        log.warning("snapshot skipped: %s", exc)
        return None
    finally:
        for path in (index_path, index_path + ".lock"):
            try:
                os.unlink(path)
            except OSError:
                pass


def prune_refs(
    repo: str,
    max_age_days: float = DEFAULT_RETENTION_DAYS,
    now: float | None = None,
    timeout: float = PRUNE_TIMEOUT,
) -> int:
    """Delete the snapshot refs of ``repo`` that are past their retention.

    Every turn that changes the tree leaves one ref behind, and nothing else
    ever removes them: without this a repository Hermes works in daily grows a
    ref a turn for ever, and each one holds its whole tree against ``git gc``.

    A ref's age is read from its own name — the last segment is the
    millisecond stamp the snapshot was taken at — rather than from the commit
    date, which is the one thing a caller cannot forge in a test and git will
    happily rewrite. A last segment that is not an integer belongs to someone
    else or to an older format, and is left exactly where it is.

    Retention is a *session's*, not a ref's: the refs between the prefix and
    the stamp name the session, and a session goes only when its newest
    snapshot is past the retention, taking all of its refs with it. A session
    Hermes is still working in would otherwise lose the early snapshots of
    the very work being reviewed, while the broker went on offering them.

    Returns how many refs were deleted. ``max_age_days`` of 0 or less disables
    pruning entirely and runs no git at all. Nothing is ever raised: this runs
    for its own sake, behind work that matters, and a repository that cannot
    be pruned is a log line and a 0.
    """
    if max_age_days <= 0:
        return 0
    budget = _Budget(timeout)
    moment = time.time() if now is None else now
    cutoff_ms = (moment - max_age_days * 86400.0) * 1000.0
    try:
        listed = _run(
            repo,
            ["for-each-ref", "--format=%(refname)", f"{REF_PREFIX}/"],
            timeout=budget.remaining(),
        )
        by_session: dict[str, list[tuple[int, str]]] = {}
        for line in listed.stdout.splitlines():
            ref = line.strip()
            if not ref.startswith(f"{REF_PREFIX}/"):
                continue
            session, _, last = ref[len(REF_PREFIX) + 1 :].rpartition("/")
            try:
                stamp = int(last)
            except ValueError:
                continue
            by_session.setdefault(session, []).append((stamp, ref))
        stale: list[str] = [
            ref
            for snapshots in by_session.values()
            if max(stamp for stamp, _ in snapshots) < cutoff_ms
            for _, ref in snapshots
        ]
        if not stale:
            return 0
        # One batch, not one process per ref: a repository left alone for a
        # year has thousands, and a fork each would cost more than the turn
        # that triggered this.
        _run(
            repo,
            ["update-ref", "--stdin"],
            timeout=budget.remaining(),
            stdin_text="".join(f"delete {ref}\n" for ref in stale),
        )
        log.debug("vscode-review pruned %d snapshot refs from %s", len(stale), repo)
        return len(stale)
    except subprocess.TimeoutExpired:
        log.warning("vscode-review: pruning snapshot refs in %s timed out", repo)
        return 0
    except (subprocess.CalledProcessError, OSError) as exc:
        log.warning("vscode-review: snapshot refs in %s could not be pruned: %s", repo, exc)
        return 0


def end_of_turn_snapshot(
    cwd: str,
    session_id: str,
    seq: int,
    base: str,
    timeout: float = DEFAULT_TIMEOUT,
) -> tuple[SnapshotResult | None, str | None, bool]:
    """Resolve the repository, the base and the snapshot under one deadline.

    This is the single entry point for the end of a turn. ``timeout`` covers
    every git call it makes, so the worst case is the budget and not the sum of
    three independent ones. Returns ``(result, effective_base, base_moved)``;
    ``result`` is None when there is no repository or the budget ran out, and
    ``effective_base`` is None only when ``cwd`` is not in a repository.
    """
    budget = _Budget(timeout)
    resolved = base or None
    try:
        root = repo_root(cwd, timeout=budget.remaining())
        if root is None:
            return None, None, False
        effective, moved = effective_base(root, base, timeout=budget.remaining())
        resolved = effective
        result = take_snapshot(
            root, session_id, seq, effective, timeout=budget.remaining()
        )
    except subprocess.TimeoutExpired:
        log.warning("snapshot skipped: timeout")
        return None, resolved, True
    return result, resolved, moved
