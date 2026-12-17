"""SQLite data layer for the review broker.

One :class:`Store` owns one SQLite connection in WAL mode. Every write runs
inside a transaction. The store holds sessions, their working-tree snapshots,
the comment threads left on those snapshots, the reviews that bundle comments
together, and the deliveries that carry a review to the Hermes side.

Identifiers handed out to callers are short opaque strings (``S1``, ``T4``,
``C9`` ...) so they read well inside an injected message.
"""

from __future__ import annotations

import functools
import json
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

__all__ = [
    "ROUTE_ABANDON_SECONDS",
    "Comment",
    "Delivery",
    "RepoNode",
    "Review",
    "SessionIn",
    "SessionNode",
    "Snapshot",
    "SnapshotIn",
    "SnapshotNode",
    "Store",
    "Thread",
]

Author = Literal["reviewer", "hermes"]
CommentState = Literal["draft", "queued", "delivered", "undelivered"]
ThreadStatus = Literal["open", "resolved", "outdated"]
SessionKind = Literal["desktop", "cli", "tui", "kanban"]
Liveness = Literal["live", "detached", "done"]

#: A session seen more recently than this many seconds ago counts as live.
LIVE_WINDOW_SECONDS = 60.0

#: Card states that make a kanban-backed session finished rather than detached.
FINISHED_CARD_STATUSES = frozenset({"done", "archived"})


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------


@dataclass(slots=True)
class SessionIn:
    """What a Hermes process reports about a session it is hosting."""

    session_id: str
    session_key: str
    kind: SessionKind
    title: str
    profile: str
    cwd: str
    repo_root: str
    base_commit: str | None = None
    process_id: str | None = None
    task_id: str | None = None
    board: str | None = None
    card_status: str | None = None


@dataclass(slots=True)
class SnapshotIn:
    """A working-tree snapshot posted by the plugin."""

    tree_oid: str
    base_commit: str | None = None
    created_at: float | None = None
    files: list[dict[str, Any]] = field(default_factory=list)
    prev_snapshot_id: str | None = None
    turn_id: str | None = None
    review_requested: bool = False
    note: str | None = None
    base_moved: bool = False
    paths: list[str] | None = None
    #: The plugin caps the file list it sends. ``truncated`` says the cap was
    #: hit and ``total_files`` how many files there really were, so the
    #: sidebar can say "showing 2000 of 9123" rather than quietly lie.
    truncated: bool = False
    total_files: int | None = None


@dataclass(slots=True)
class Snapshot:
    id: str
    session_id: str
    seq: int
    tree_oid: str
    base_commit: str | None
    prev_snapshot_id: str | None
    created_at: float
    turn_id: str | None
    files: list[dict[str, Any]]
    review_requested: bool
    note: str | None
    base_moved: bool
    paths: list[str] | None
    truncated: bool = False
    total_files: int = 0


@dataclass(slots=True)
class Thread:
    id: str
    session_id: str
    snapshot_id: str
    path: str
    side: str
    start_line: int
    end_line: int
    anchor_text: str
    context_before: str
    context_after: str
    status: ThreadStatus
    created_at: float


@dataclass(slots=True)
class Comment:
    id: str
    thread_id: str
    author: Author
    body: str
    state: CommentState
    reason: str | None
    created_at: float
    updated_at: float


@dataclass(slots=True)
class Review:
    id: str
    session_id: str
    verdict: str
    summary: str | None
    comment_ids: list[str]
    created_at: float


@dataclass(slots=True)
class Delivery:
    id: str
    session_id: str
    process_id: str | None
    kind: str
    content: str
    review_id: str | None
    comment_id: str | None
    state: str
    created_at: float
    acked_at: float | None
    ok: bool | None
    reason: str | None
    how: str | None
    claimed_by: str | None = None
    claim_expires: float | None = None
    #: When a kanban side effect was carried out for this delivery, and which
    #: one. A delivery that stays queued after a CLI call is marked here so a
    #: second route does not run the call again.
    routed_at: float | None = None
    route_how: str | None = None
    #: The delivery that took these comments over. A failed delivery whose
    #: comments have been bundled into a newer one must not go as well, so it
    #: is moved out of ``undelivered`` and named here instead of being left
    #: retriable.
    superseded_by: str | None = None


@dataclass(slots=True)
class SnapshotNode:
    id: str
    seq: int
    created_at: float
    files: list[dict[str, Any]]
    review_requested: bool
    note: str | None
    overlap_with: list[str]


@dataclass(slots=True)
class SessionNode:
    session_id: str
    title: str
    kind: SessionKind
    liveness: Liveness
    task_id: str | None
    board: str | None
    snapshots: list[SnapshotNode]


@dataclass(slots=True)
class RepoNode:
    repo_root: str
    sessions: list[SessionNode]


# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------

# Bumped whenever the shape below changes. The broker is pre-release and
# carries no migrations: a database written under a different version is
# refused by name so it can be deleted rather than silently half-read.
SCHEMA_VERSION = 6

#: How long a routing claim has to have been held before a retry may take it
#: back. A live route holds its claim for as long as its kanban call runs, and
#: the CLI gives that call 60 seconds; past this, with a margin on top, no
#: route that took the claim can still be in it.
ROUTE_ABANDON_SECONDS = 180.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id   TEXT PRIMARY KEY,
    session_key  TEXT NOT NULL,
    kind         TEXT NOT NULL,
    title        TEXT NOT NULL DEFAULT '',
    profile      TEXT,
    cwd          TEXT,
    repo_root    TEXT NOT NULL,
    base_commit  TEXT,
    process_id   TEXT,
    task_id      TEXT,
    board        TEXT,
    card_status  TEXT,
    created_at   REAL NOT NULL,
    last_seen    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshots (
    rid              INTEGER PRIMARY KEY AUTOINCREMENT,
    id               TEXT UNIQUE,
    session_id       TEXT NOT NULL REFERENCES sessions(session_id),
    seq              INTEGER NOT NULL,
    tree_oid         TEXT NOT NULL,
    base_commit      TEXT,
    prev_snapshot_id TEXT,
    created_at       REAL NOT NULL,
    turn_id          TEXT,
    files            TEXT NOT NULL DEFAULT '[]',
    review_requested INTEGER NOT NULL DEFAULT 0,
    note             TEXT,
    base_moved       INTEGER NOT NULL DEFAULT 0,
    paths            TEXT,
    truncated        INTEGER NOT NULL DEFAULT 0,
    total_files      INTEGER NOT NULL DEFAULT 0,
    UNIQUE (session_id, seq)
);

CREATE TABLE IF NOT EXISTS threads (
    rid            INTEGER PRIMARY KEY AUTOINCREMENT,
    id             TEXT UNIQUE,
    session_id     TEXT NOT NULL REFERENCES sessions(session_id),
    snapshot_id    TEXT NOT NULL REFERENCES snapshots(id),
    path           TEXT NOT NULL,
    side           TEXT NOT NULL,
    start_line     INTEGER NOT NULL,
    end_line       INTEGER NOT NULL,
    anchor_text    TEXT NOT NULL DEFAULT '',
    context_before TEXT NOT NULL DEFAULT '',
    context_after  TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'open',
    created_at     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS comments (
    rid        INTEGER PRIMARY KEY AUTOINCREMENT,
    id         TEXT UNIQUE,
    thread_id  TEXT NOT NULL REFERENCES threads(id),
    author     TEXT NOT NULL,
    body       TEXT NOT NULL,
    state      TEXT NOT NULL DEFAULT 'draft',
    reason     TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS reviews (
    rid         INTEGER PRIMARY KEY AUTOINCREMENT,
    id          TEXT UNIQUE,
    session_id  TEXT NOT NULL REFERENCES sessions(session_id),
    verdict     TEXT NOT NULL,
    summary     TEXT,
    comment_ids TEXT NOT NULL DEFAULT '[]',
    created_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS deliveries (
    rid        INTEGER PRIMARY KEY AUTOINCREMENT,
    id         TEXT UNIQUE,
    session_id TEXT NOT NULL REFERENCES sessions(session_id),
    kind       TEXT NOT NULL,
    content    TEXT NOT NULL,
    review_id  TEXT,
    comment_id TEXT,
    state         TEXT NOT NULL DEFAULT 'queued',
    created_at    REAL NOT NULL,
    acked_at      REAL,
    ok            INTEGER,
    reason        TEXT,
    how           TEXT,
    claimed_by    TEXT,
    claim_expires REAL,
    routed_at     REAL,
    route_how     TEXT,
    route_token   TEXT,
    superseded_by TEXT
);

CREATE INDEX IF NOT EXISTS idx_snapshots_session ON snapshots(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_threads_session ON threads(session_id);
CREATE INDEX IF NOT EXISTS idx_comments_thread ON comments(thread_id);
CREATE INDEX IF NOT EXISTS idx_deliveries_session ON deliveries(session_id, state);
"""


def _locked(method):
    """Serialise a store method on the store's own lock.

    One connection is shared by every caller, so two interleaved transactions
    on it would corrupt each other: the second ``BEGIN IMMEDIATE`` fails, and a
    ``COMMIT`` from one caller would publish another caller's half-written work.
    The lock is reentrant, so a method may call another one.
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


class Store:
    """SQLite-backed storage for sessions, snapshots, threads and deliveries.

    Safe to share between threads: the connection allows cross-thread use and
    every public method runs under one reentrant lock, so each transaction
    completes before another begins.
    """

    def __init__(
        self, path: Path | str, now: Callable[[], float] = time.time
    ) -> None:
        self.path = Path(path)
        self._now = now
        self._lock = threading.RLock()
        if self.path.parent and str(self.path.parent) not in ("", "."):
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(
            str(self.path), isolation_level=None, check_same_thread=False
        )
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._open_schema()

    def _open_schema(self) -> None:
        """Create the schema on an empty file, or refuse a foreign one.

        There are no migrations: a file that already holds tables is only
        usable if it was stamped with this exact ``SCHEMA_VERSION``. Anything
        else is a database from another shape of the broker, and reading it
        would fail later on a missing column, so it is rejected here with the
        path to delete.
        """
        has_tables = (
            self._db.execute(
                "SELECT 1 FROM sqlite_master"
                " WHERE type = 'table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
            ).fetchone()
            is not None
        )
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if has_tables and version != SCHEMA_VERSION:
            self._db.close()
            raise RuntimeError(
                f"broker database {self.path} has schema version {version}, "
                f"expected {SCHEMA_VERSION}; delete it and restart the broker"
            )
        # executescript runs its own transaction, so it stays outside _write().
        self._db.executescript(SCHEMA)
        if not has_tables:
            self._db.execute(f"PRAGMA user_version = {SCHEMA_VERSION:d}")

    # -- plumbing ----------------------------------------------------------

    @_locked
    def close(self) -> None:
        self._db.close()

    @_locked
    def __enter__(self) -> Store:
        return self

    @_locked
    def __exit__(self, *exc: object) -> None:
        self.close()

    class _Txn:
        def __init__(self, db: sqlite3.Connection) -> None:
            self._db = db

        def __enter__(self) -> sqlite3.Connection:
            self._db.execute("BEGIN IMMEDIATE")
            return self._db

        def __exit__(self, exc_type, exc, tb) -> None:
            if exc_type is None:
                self._db.execute("COMMIT")
            else:
                self._db.execute("ROLLBACK")

    def _write(self) -> "Store._Txn":
        return Store._Txn(self._db)

    @_locked
    def _assign_id(self, table: str, prefix: str, rowid: int | None) -> str:
        if rowid is None:  # pragma: no cover - sqlite always reports one
            raise RuntimeError(f"insert into {table} returned no row id")
        new_id = f"{prefix}{rowid}"
        self._db.execute(
            f"UPDATE {table} SET id = ? WHERE rowid = ?", (new_id, rowid)  # noqa: S608
        )
        return new_id

    # -- sessions ----------------------------------------------------------

    @_locked
    def upsert_session(self, s: SessionIn) -> str:
        """Register or refresh a session; returns its id.

        Re-registering an existing session under a new process id is how a
        resumed Hermes process takes ownership: pending deliveries follow the
        session, so they are handed to whichever process currently hosts it.
        """
        now = self._now()
        with self._write() as db:
            db.execute(
                """
                INSERT INTO sessions (
                    session_id, session_key, kind, title, profile, cwd,
                    repo_root, base_commit, process_id, task_id, board,
                    card_status, created_at, last_seen
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(session_id) DO UPDATE SET
                    session_key = excluded.session_key,
                    kind        = excluded.kind,
                    title       = excluded.title,
                    profile     = excluded.profile,
                    cwd         = excluded.cwd,
                    repo_root   = excluded.repo_root,
                    base_commit = COALESCE(excluded.base_commit, sessions.base_commit),
                    process_id  = COALESCE(excluded.process_id, sessions.process_id),
                    task_id     = COALESCE(excluded.task_id, sessions.task_id),
                    board       = COALESCE(excluded.board, sessions.board),
                    card_status = COALESCE(excluded.card_status, sessions.card_status),
                    last_seen   = excluded.last_seen
                """,
                (
                    s.session_id,
                    s.session_key,
                    s.kind,
                    s.title,
                    s.profile,
                    s.cwd,
                    s.repo_root,
                    s.base_commit,
                    s.process_id,
                    s.task_id,
                    s.board,
                    s.card_status,
                    now,
                    now,
                ),
            )
        return s.session_id

    @_locked
    def purge_expired_sessions(
        self, now: float, retention_days: float
    ) -> list[str]:
        """Drop every session idle for ``retention_days``, and all it holds.

        The plugin deletes the hidden refs an old session's snapshots were
        written against, so git stops being able to produce their content;
        keeping the rows after that leaves the sidebar offering snapshots
        nothing can open, and every tree read re-decodes them. Retention is
        counted from the session's *last activity* — the last time its process
        was seen, the newest snapshot it posted, the newest comment written on
        it — not from when it started, so a session someone is still working
        in is never taken.

        A session still holding an unsent ``draft`` comment is never taken,
        however old it is: that comment is work nobody else has a copy of,
        and expiring it would delete something typed and never sent without
        anyone being told. Sending it makes the session ordinary again.

        Everything under a purged session goes with it in one transaction:
        half a purge would leave threads pointing at snapshots that are gone.
        ``retention_days`` of zero or less turns retention off.

        Returns the session ids that were purged.
        """
        if retention_days <= 0:
            return []
        cutoff = now - retention_days * 86400.0
        rows = self._db.execute(
            """
            SELECT s.session_id FROM sessions s
             WHERE MAX(
                     s.last_seen,
                     s.created_at,
                     COALESCE((SELECT MAX(sn.created_at) FROM snapshots sn
                                WHERE sn.session_id = s.session_id), 0),
                     COALESCE((SELECT MAX(c.updated_at) FROM comments c
                                 JOIN threads t ON t.id = c.thread_id
                                WHERE t.session_id = s.session_id), 0)
                   ) < ?
               AND NOT EXISTS (SELECT 1 FROM comments c2
                                 JOIN threads t2 ON t2.id = c2.thread_id
                                WHERE t2.session_id = s.session_id
                                  AND c2.state = 'draft')
             ORDER BY s.rowid
            """,
            (cutoff,),
        ).fetchall()
        ids = [row["session_id"] for row in rows]
        if not ids:
            return []
        placeholders = ",".join("?" * len(ids))
        with self._write() as db:
            # Children first: the foreign keys are on, so a session cannot go
            # while anything still references it.
            db.execute(
                f"DELETE FROM comments WHERE thread_id IN ("  # noqa: S608
                f"SELECT id FROM threads WHERE session_id IN ({placeholders}))",
                ids,
            )
            for table in ("threads", "deliveries", "reviews", "snapshots"):
                db.execute(
                    f"DELETE FROM {table} WHERE session_id IN ({placeholders})",  # noqa: S608
                    ids,
                )
            db.execute(
                f"DELETE FROM sessions WHERE session_id IN ({placeholders})",  # noqa: S608
                ids,
            )
        return ids

    @_locked
    def mark_process_seen(
        self, process_id: str, session_ids: list[str], now: float
    ) -> None:
        """Record a heartbeat from a process for the sessions it still hosts."""
        if not session_ids:
            return
        placeholders = ",".join("?" * len(session_ids))
        with self._write() as db:
            db.execute(
                f"UPDATE sessions SET process_id = ?, last_seen = ? "  # noqa: S608
                f"WHERE session_id IN ({placeholders})",
                (process_id, now, *session_ids),
            )

    @_locked
    def get_session(self, session_id: str) -> dict[str, Any] | None:
        row = self._db.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        return dict(row) if row else None

    # -- snapshots ---------------------------------------------------------

    @_locked
    def add_snapshot(self, session_id: str, snap: SnapshotIn) -> Snapshot:
        created_at = snap.created_at if snap.created_at is not None else self._now()
        with self._write() as db:
            seq = (
                db.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 FROM snapshots WHERE session_id = ?",
                    (session_id,),
                ).fetchone()[0]
                or 1
            )
            cur = db.execute(
                """
                INSERT INTO snapshots (
                    id, session_id, seq, tree_oid, base_commit, prev_snapshot_id,
                    created_at, turn_id, files, review_requested, note,
                    base_moved, paths, truncated, total_files
                ) VALUES (NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    session_id,
                    seq,
                    snap.tree_oid,
                    snap.base_commit,
                    snap.prev_snapshot_id,
                    created_at,
                    snap.turn_id,
                    json.dumps(snap.files or []),
                    int(bool(snap.review_requested)),
                    snap.note,
                    int(bool(snap.base_moved)),
                    json.dumps(snap.paths) if snap.paths is not None else None,
                    int(bool(snap.truncated)),
                    # An older plugin sends no count: what it sent is all there was.
                    len(snap.files or [])
                    if snap.total_files is None
                    else int(snap.total_files),
                ),
            )
            snapshot_id = self._assign_id("snapshots", "S", cur.lastrowid)
        return self.get_snapshot(snapshot_id)  # type: ignore[return-value]

    @_locked
    def get_snapshot(self, snapshot_id: str) -> Snapshot | None:
        row = self._db.execute(
            "SELECT * FROM snapshots WHERE id = ?", (snapshot_id,)
        ).fetchone()
        return _snapshot(row) if row else None

    @_locked
    def snapshots_for_session(self, session_id: str) -> list[Snapshot]:
        rows = self._db.execute(
            "SELECT * FROM snapshots WHERE session_id = ? ORDER BY seq", (session_id,)
        ).fetchall()
        return [_snapshot(r) for r in rows]

    @_locked
    def review_requests_since(
        self, ts: float, after_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Review requests created after ``ts``, oldest first.

        ``created_at`` is caller-supplied and two requests can carry the same
        one, so a caller that has already handled a request at exactly ``ts``
        passes its ``snapshot_id`` as ``after_id``: the cursor is the pair, and
        the request that shares the instant is still returned.
        """
        where = "sn.created_at > ?"
        args: list[Any] = [ts]
        if after_id is not None:
            cursor = self._db.execute(
                "SELECT rid FROM snapshots WHERE id = ?", (after_id,)
            ).fetchone()
            if cursor is None:
                raise KeyError(f"unknown snapshot: {after_id}")
            where = "(sn.created_at > ? OR (sn.created_at = ? AND sn.rid > ?))"
            args = [ts, ts, cursor["rid"]]
        rows = self._db.execute(
            f"""
            SELECT sn.*, se.repo_root AS repo_root
              FROM snapshots sn
              JOIN sessions se ON se.session_id = sn.session_id
             WHERE sn.review_requested = 1 AND {where}
             ORDER BY sn.created_at, sn.rid
            """,  # noqa: S608 - the branch is a literal, values are bound
            args,
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            snap = _snapshot(row)
            out.append(
                {
                    "snapshot_id": snap.id,
                    "session_id": snap.session_id,
                    "seq": snap.seq,
                    "repo_root": row["repo_root"],
                    "paths": snap.paths,
                    "files": snap.files,
                    "created_at": snap.created_at,
                }
            )
        return out

    # -- sidebar -----------------------------------------------------------

    @_locked
    def sidebar_tree(self) -> list[RepoNode]:
        """The repo → session → snapshot tree the extension renders.

        Snapshots that changed nothing are dropped, and so are sessions and
        repos left with nothing to show.
        """
        now = self._now()
        sessions = [dict(r) for r in self._db.execute("SELECT * FROM sessions")]
        snaps_by_session: dict[str, list[Snapshot]] = {}
        for row in self._db.execute("SELECT * FROM snapshots ORDER BY seq, rowid"):
            snaps_by_session.setdefault(row["session_id"], []).append(_snapshot(row))

        windows = {
            sid: (snaps[0].created_at, snaps[-1].created_at)
            for sid, snaps in snaps_by_session.items()
            if snaps
        }

        repos: dict[str, list[SessionNode]] = {}
        for sess in sorted(sessions, key=lambda s: s["session_id"]):
            sid = sess["session_id"]
            visible = [s for s in snaps_by_session.get(sid, []) if s.files]
            if not visible:
                continue
            nodes = [
                SnapshotNode(
                    id=snap.id,
                    seq=snap.seq,
                    created_at=snap.created_at,
                    files=snap.files,
                    review_requested=snap.review_requested,
                    note=snap.note,
                    overlap_with=self._overlap_with(
                        sess, snap, sessions, snaps_by_session, windows
                    ),
                )
                for snap in visible
            ]
            repos.setdefault(sess["repo_root"], []).append(
                SessionNode(
                    session_id=sid,
                    title=sess["title"],
                    kind=sess["kind"],
                    liveness=self._liveness(sess, now),
                    task_id=sess["task_id"],
                    board=sess["board"],
                    snapshots=nodes,
                )
            )
        return [
            RepoNode(repo_root=root, sessions=repos[root]) for root in sorted(repos)
        ]

    @_locked
    def _liveness(self, sess: dict[str, Any], now: float) -> Liveness:
        if sess["kind"] == "kanban" and (sess["card_status"] or "") in (
            FINISHED_CARD_STATUSES
        ):
            return "done"
        last_seen = sess["last_seen"] or 0.0
        if now - last_seen <= LIVE_WINDOW_SECONDS:
            return "live"
        return "detached"

    @_locked
    def _overlap_with(
        self,
        sess: dict[str, Any],
        snap: Snapshot,
        sessions: list[dict[str, Any]],
        snaps_by_session: dict[str, list[Snapshot]],
        windows: dict[str, tuple[float, float]],
    ) -> list[str]:
        """Other sessions that touched the same files in the same repo, at the
        same time: same ``repo_root``, intersecting changed files, and
        intersecting [first snapshot, last snapshot] activity windows."""
        mine = _paths_of(snap.files)
        if not mine:
            return []
        my_window = windows.get(sess["session_id"])
        if my_window is None:
            return []
        out: list[str] = []
        for other in sessions:
            osid = other["session_id"]
            if osid == sess["session_id"]:
                continue
            if other["repo_root"] != sess["repo_root"]:
                continue
            other_window = windows.get(osid)
            if other_window is None or not _windows_intersect(my_window, other_window):
                continue
            if any(
                mine & _paths_of(other_snap.files)
                for other_snap in snaps_by_session.get(osid, [])
            ):
                out.append(osid)
        return sorted(out)

    # -- threads and comments ---------------------------------------------

    @_locked
    def create_thread(
        self,
        snapshot_id: str,
        path: str,
        side: str,
        start_line: int,
        end_line: int,
        anchor_text: str,
        context_before: str,
        context_after: str,
        body: str,
    ) -> Thread:
        """Open a thread anchored on a snapshot line range, with the user's first
        comment on it as a draft."""
        snap = self.get_snapshot(snapshot_id)
        if snap is None:
            raise KeyError(f"unknown snapshot: {snapshot_id}")
        now = self._now()
        with self._write() as db:
            cur = db.execute(
                """
                INSERT INTO threads (
                    id, session_id, snapshot_id, path, side, start_line,
                    end_line, anchor_text, context_before, context_after,
                    status, created_at
                ) VALUES (NULL,?,?,?,?,?,?,?,?,?,'open',?)
                """,
                (
                    snap.session_id,
                    snapshot_id,
                    path,
                    side,
                    start_line,
                    end_line,
                    anchor_text,
                    context_before,
                    context_after,
                    now,
                ),
            )
            thread_id = self._assign_id("threads", "T", cur.lastrowid)
            self._insert_comment(db, thread_id, "reviewer", body, "draft", now)
        return self.get_thread(thread_id)  # type: ignore[return-value]

    @_locked
    def get_thread(self, thread_id: str) -> Thread | None:
        row = self._db.execute(
            "SELECT * FROM threads WHERE id = ?", (thread_id,)
        ).fetchone()
        return _thread(row) if row else None

    @_locked
    def threads_for_session(
        self, session_id: str, status: str | None = None
    ) -> list[Thread]:
        sql = "SELECT * FROM threads WHERE session_id = ?"
        args: list[Any] = [session_id]
        if status is not None and status != "all":
            sql += " AND status = ?"
            args.append(status)
        sql += " ORDER BY rowid"
        return [_thread(r) for r in self._db.execute(sql, args)]

    @_locked
    def set_thread_status(self, thread_id: str, status: ThreadStatus) -> Thread:
        with self._write() as db:
            db.execute(
                "UPDATE threads SET status = ? WHERE id = ?", (status, thread_id)
            )
        return self.get_thread(thread_id)  # type: ignore[return-value]

    def mark_outdated(
        self, session_id: str, changed: Callable[[Thread], bool]
    ) -> list[str]:
        """Mark every open thread the predicate selects as ``outdated``.

        Resolved threads are left alone, and an outdated thread keeps its
        anchored text so a delivery can still quote the code it was left on.

        Deliberately not locked as a whole: the predicate is a git subprocess
        per open thread, on the path a turn ends on, and the store's lock is
        the one every caller in the process shares. Held across those calls, a
        slow git — a stalled mount, a held index lock — stops every HTTP
        request and every plugin poll for as long as it takes. So the threads
        are read under the lock, the predicate runs outside it, and the status
        is applied under it again.

        Letting the world move in between costs nothing: the update is a
        compare-and-set on ``open``, so a thread resolved while the predicate
        ran keeps its resolution, and only the threads this call really moved
        are returned — nothing announces a change it did not make.
        """
        selected = [
            thread.id
            for thread in self.threads_for_session(session_id, status="open")
            if changed(thread)
        ]
        if not selected:
            return []
        placeholders = ",".join("?" * len(selected))
        with self._lock, self._write() as db:
            rows = db.execute(
                f"UPDATE threads SET status = 'outdated' "  # noqa: S608
                f"WHERE id IN ({placeholders}) AND status = 'open'"
                f" RETURNING id",
                selected,
            ).fetchall()
        marked = {row["id"] for row in rows}
        return [thread_id for thread_id in selected if thread_id in marked]

    @_locked
    def _insert_comment(
        self,
        db: sqlite3.Connection,
        thread_id: str,
        author: Author,
        body: str,
        state: CommentState,
        now: float,
    ) -> str:
        cur = db.execute(
            """
            INSERT INTO comments (
                id, thread_id, author, body, state, reason, created_at, updated_at
            ) VALUES (NULL,?,?,?,?,NULL,?,?)
            """,
            (thread_id, author, body, state, now, now),
        )
        return self._assign_id("comments", "C", cur.lastrowid)

    @_locked
    def add_comment(
        self,
        thread_id: str,
        author: Author,
        body: str,
        state: CommentState = "draft",
    ) -> Comment:
        now = self._now()
        with self._write() as db:
            comment_id = self._insert_comment(db, thread_id, author, body, state, now)
        return self.get_comment(comment_id)  # type: ignore[return-value]

    @_locked
    def get_comment(self, comment_id: str) -> Comment | None:
        row = self._db.execute(
            "SELECT * FROM comments WHERE id = ?", (comment_id,)
        ).fetchone()
        return _comment(row) if row else None

    @_locked
    def edit_comment(self, comment_id: str, body: str) -> Comment:
        with self._write() as db:
            db.execute(
                "UPDATE comments SET body = ?, updated_at = ? WHERE id = ?",
                (body, self._now(), comment_id),
            )
        return self.get_comment(comment_id)  # type: ignore[return-value]

    @_locked
    def delete_comment(self, comment_id: str) -> None:
        with self._write() as db:
            db.execute("DELETE FROM comments WHERE id = ?", (comment_id,))

    @_locked
    def comments_for_thread(self, thread_id: str) -> list[Comment]:
        rows = self._db.execute(
            "SELECT * FROM comments WHERE thread_id = ? ORDER BY rowid", (thread_id,)
        ).fetchall()
        return [_comment(r) for r in rows]

    @_locked
    def drafts_for_session(self, session_id: str) -> list[Comment]:
        """the user's unsent comments, the ones a Submit review would bundle.

        A comment whose delivery failed counts as unsent again, so the next
        submit or send picks it back up instead of leaving it stranded in a
        state nothing reads. Queued and delivered comments stay out.
        """
        rows = self._db.execute(
            """
            SELECT c.* FROM comments c
              JOIN threads t ON t.id = c.thread_id
             WHERE t.session_id = ?
               AND c.state IN ('draft', 'undelivered')
               AND c.author = 'reviewer'
             ORDER BY c.rowid
            """,
            (session_id,),
        ).fetchall()
        return [_comment(r) for r in rows]

    @_locked
    def claim_drafts(self, session_id: str) -> list[Comment]:
        """Take every unsent comment in a session, in one step.

        Reading the unsent comments and marking them sent has to be a single
        call, not two: between a read and a write a second submit — another
        window, or one double click — sees the same comments still unsent and
        bundles them into a delivery of its own, and the session is told the
        same thing twice. Claiming them under the lock means the second
        caller gets an empty list and knows it has nothing to send.

        Returns the comments this caller moved, in the order they were
        written, each as it now stands.
        """
        claimed = self.drafts_for_session(session_id)
        if not claimed:
            return []
        ids = [c.id for c in claimed]
        placeholders = ",".join("?" * len(ids))
        now = self._now()
        with self._write() as db:
            db.execute(
                "UPDATE comments SET state = 'queued', reason = NULL,"  # noqa: S608
                f" updated_at = ? WHERE id IN ({placeholders})",
                [now, *ids],
            )
        return [c for c in (self.get_comment(i) for i in ids) if c is not None]

    @_locked
    def claim_drafts_with_prior(
        self, session_id: str
    ) -> tuple[list[Comment], dict[str, str]]:
        """Claim a session's unsent comments and say what each one was.

        A claim is only half of sending: whatever queues the comments is a
        separate write, and if that never happens the claim has to be given
        back exactly as it was found. Reading the states and taking them is
        one lock hold, so nothing moves in between.
        """
        before = {c.id: c.state for c in self.drafts_for_session(session_id)}
        claimed = self.claim_drafts(session_id)
        return claimed, {c.id: before[c.id] for c in claimed if c.id in before}

    @_locked
    def restore_comment_states(self, states: dict[str, str]) -> None:
        """Put claimed comments back in the states they were claimed from.

        A comment left queued with nothing carrying it is reachable from no
        route at all: it is out of the drafts a submit bundles, out of what a
        send may claim, and out of what an edit or a delete will touch.
        """
        if not states:
            return
        now = self._now()
        with self._write() as db:
            db.executemany(
                "UPDATE comments SET state = ?, updated_at = ? WHERE id = ?",
                [(state, now, cid) for cid, state in states.items()],
            )

    @_locked
    def claim_comment_for_send(self, comment_id: str) -> Comment | None:
        """Take one unsent comment, in one step.

        A draft has never gone and an undelivered one went nowhere: both are
        the user's to send. ``None`` says it was not this caller's to take —
        already queued, already delivered, or gone — and refusing those is
        what stops one comment reaching a session twice.
        """
        now = self._now()
        with self._write() as db:
            moved = db.execute(
                "UPDATE comments SET state = 'queued', reason = NULL,"
                " updated_at = ? WHERE id = ? AND state IN ('draft', 'undelivered')",
                (now, comment_id),
            ).rowcount
        return self.get_comment(comment_id) if moved else None

    @_locked
    def set_comment_state(
        self, comment_id: str, state: CommentState, reason: str | None = None
    ) -> Comment:
        with self._write() as db:
            db.execute(
                "UPDATE comments SET state = ?, reason = ?, updated_at = ? WHERE id = ?",
                (state, reason, self._now(), comment_id),
            )
        return self.get_comment(comment_id)  # type: ignore[return-value]

    # -- reviews and deliveries -------------------------------------------

    @_locked
    def create_review(
        self,
        session_id: str,
        verdict: str,
        summary: str | None,
        comment_ids: Sequence[str],
    ) -> Review:
        now = self._now()
        with self._write() as db:
            cur = db.execute(
                """
                INSERT INTO reviews (id, session_id, verdict, summary, comment_ids, created_at)
                VALUES (NULL,?,?,?,?,?)
                """,
                (session_id, verdict, summary, json.dumps(list(comment_ids)), now),
            )
            review_id = self._assign_id("reviews", "R", cur.lastrowid)
        return self.get_review(review_id)  # type: ignore[return-value]

    @_locked
    def reviews_for_session(self, session_id: str, since: float) -> list[Review]:
        """The reviews this session took at or after ``since``, newest last.

        A submit that claimed nothing has no other way to tell a fresh verdict
        from the same one arriving twice, so the recent ones are readable.
        """
        rows = self._db.execute(
            "SELECT * FROM reviews WHERE session_id = ? AND created_at >= ?"
            " ORDER BY rowid",
            (session_id, since),
        ).fetchall()
        return [_review(r) for r in rows]

    @_locked
    def get_review(self, review_id: str) -> Review | None:
        row = self._db.execute(
            "SELECT * FROM reviews WHERE id = ?", (review_id,)
        ).fetchone()
        return _review(row) if row else None

    @_locked
    def enqueue_delivery(
        self,
        session_id: str,
        content: str,
        kind: str,
        review_id: str | None = None,
        comment_id: str | None = None,
    ) -> Delivery:
        now = self._now()
        with self._write() as db:
            cur = db.execute(
                """
                INSERT INTO deliveries (
                    id, session_id, kind, content, review_id, comment_id,
                    state, created_at
                ) VALUES (NULL,?,?,?,?,?,'queued',?)
                """,
                (session_id, kind, content, review_id, comment_id, now),
            )
            delivery_id = self._assign_id("deliveries", "D", cur.lastrowid)
        return self.get_delivery(delivery_id)  # type: ignore[return-value]

    @_locked
    def rebind_task_deliveries(
        self, task_id: str, new_session_id: str, now: float
    ) -> int:
        """Hand a kanban card's queued deliveries to the session now doing it.

        A card outlives the worker session that was running when the user
        submitted their review: the run ends, the card is retried or sent back,
        and a new session picks it up. Queued deliveries follow the card, not
        the dead session, so the next worker gets the review on its first tool
        result. Any stale claim is dropped so the new process can take them.

        A delivery whose claim has not yet expired at ``now`` is left where it
        is: its holder may still be between the claim and the ack, and moving
        it would let the new session inject the same text a second time. It
        moves on a later rebind, once the lease has run out.

        Returns how many deliveries moved.
        """
        with self._write() as db:
            cur = db.execute(
                """
                UPDATE deliveries
                   SET session_id = ?, claimed_by = NULL, claim_expires = NULL
                 WHERE state = 'queued'
                   AND session_id != ?
                   AND (claim_expires IS NULL OR claim_expires <= ?)
                   AND session_id IN (
                         SELECT session_id FROM sessions WHERE task_id = ?
                       )
                """,
                (new_session_id, new_session_id, now, task_id),
            )
            return cur.rowcount

    @_locked
    def get_delivery(self, delivery_id: str) -> Delivery | None:
        row = self._db.execute(
            """
            SELECT d.*, s.process_id AS process_id FROM deliveries d
              LEFT JOIN sessions s ON s.session_id = d.session_id
             WHERE d.id = ?
            """,
            (delivery_id,),
        ).fetchone()
        return _delivery(row) if row else None

    @_locked
    def deliveries_for_comment(self, comment_id: str) -> list[Delivery]:
        """Every delivery made for one comment, oldest first."""
        rows = self._db.execute(
            """
            SELECT d.*, s.process_id AS process_id FROM deliveries d
              LEFT JOIN sessions s ON s.session_id = d.session_id
             WHERE d.comment_id = ?
             ORDER BY d.rowid
            """,
            (comment_id,),
        ).fetchall()
        return [_delivery(r) for r in rows]

    @_locked
    def live_carriers(
        self, session_id: str, comment_ids: Sequence[str]
    ) -> list[Delivery]:
        """Every delivery that could still carry one of these comments again.

        A comment reaches a session two ways — a delivery of its own, or a
        review that lists it — so looking only at the ``comment_id`` column
        misses the review a send-now has to de-duplicate against. Both are
        asked here, through the same mapping an ack and a retry use.

        Only ``undelivered`` deliveries are returned: a queued one is already
        on its way with nothing to decide, and a delivered one is history.
        """
        wanted = set(comment_ids)
        if not wanted:
            return []
        rows = self._db.execute(
            """
            SELECT d.*, s.process_id AS process_id FROM deliveries d
              LEFT JOIN sessions s ON s.session_id = d.session_id
             WHERE d.session_id = ? AND d.state = 'undelivered'
             ORDER BY d.rowid
            """,
            (session_id,),
        ).fetchall()
        carriers = [_delivery(row) for row in rows]
        return [
            d for d in carriers if wanted & set(self._delivery_comment_ids(d))
        ]

    @_locked
    def supersede_deliveries(
        self, delivery_ids: Sequence[str], superseded_by: str
    ) -> list[str]:
        """Take a failed delivery's comments away from it, and say so.

        The comments of a failed delivery go back into the unsent pool, so the
        next submit or send bundles them into a delivery of its own. The old
        one must then stop being retriable, or the same remarks reach the
        session twice — and, when the session is a card, act on it twice.

        Terminal and fenced on ``undelivered``: a delivery that has since been
        retried, or that was delivered after all, is left exactly as it is.
        Returns the ids that moved.
        """
        ids = [d for d in delivery_ids if d != superseded_by]
        if not ids:
            return []
        placeholders = ",".join("?" * len(ids))
        with self._write() as db:
            rows = db.execute(
                f"""
                UPDATE deliveries
                   SET state = 'superseded', superseded_by = ?,
                       claimed_by = NULL, claim_expires = NULL
                 WHERE id IN ({placeholders}) AND state = 'undelivered'
                RETURNING id
                """,  # noqa: S608 - placeholders are generated, values are bound
                (superseded_by, *ids),
            ).fetchall()
        return [row["id"] for row in rows]

    @_locked
    def pending_deliveries(self, process_id: str) -> list[Delivery]:
        """Queued deliveries for the sessions this process currently hosts."""
        rows = self._db.execute(
            """
            SELECT d.*, s.process_id AS process_id FROM deliveries d
              JOIN sessions s ON s.session_id = d.session_id
             WHERE d.state = 'queued' AND s.process_id = ?
             ORDER BY d.rowid
            """,
            (process_id,),
        ).fetchall()
        return [_delivery(r) for r in rows]

    @_locked
    def claim_deliveries(
        self, process_id: str, now: float, lease: float = 60.0
    ) -> list[Delivery]:
        """Take ownership of the queued deliveries this process should inject.

        A claim is exclusive for ``lease`` seconds: a second poll by the same
        process, or a poll by the process that has since taken over the
        session, gets nothing until the lease runs out. If the holder dies
        before acking, the lease expires and the row returns to the queue, so
        a delivery is injected once per successful round and never lost.
        """
        with self._write() as db:
            claimed = db.execute(
                """
                UPDATE deliveries
                   SET claimed_by = ?, claim_expires = ?
                 WHERE id IN (
                       SELECT d.id FROM deliveries d
                         JOIN sessions s ON s.session_id = d.session_id
                        WHERE d.state = 'queued'
                          AND s.process_id = ?
                          AND (d.claimed_by IS NULL OR d.claim_expires <= ?)
                       )
                RETURNING id
                """,
                (process_id, now + lease, process_id, now),
            ).fetchall()
        ids = [row["id"] for row in claimed]
        if not ids:
            return []
        placeholders = ",".join("?" * len(ids))
        rows = self._db.execute(
            f"""
            SELECT d.*, s.process_id AS process_id FROM deliveries d
              JOIN sessions s ON s.session_id = d.session_id
             WHERE d.id IN ({placeholders})
             ORDER BY d.rowid
            """,  # noqa: S608 - placeholders are generated, values are bound
            ids,
        ).fetchall()
        return [_delivery(r) for r in rows]

    @_locked
    def release_claims(self, delivery_ids: Sequence[str], claimed_by: str) -> int:
        """Give claimed deliveries back to the queue, and say how many moved.

        The lease exists for a holder that died silently. A holder that knows
        it failed — a long-poll whose client hung up before it could hand the
        rows over — should not make the next poll wait that lease out, so it
        gives its claim up by hand.

        Fenced on the claim, exactly as the ack is: a row is only released
        where ``claimed_by`` still matches and the delivery is still queued,
        so a release arriving after the lease ran out and another process
        claimed the row cannot take that row away from it, and one that
        arrives after an ack cannot resurrect a settled delivery.
        """
        ids = list(delivery_ids)
        if not ids:
            return 0
        placeholders = ",".join("?" * len(ids))
        with self._write() as db:
            cur = db.execute(
                f"""
                UPDATE deliveries
                   SET claimed_by = NULL, claim_expires = NULL
                 WHERE id IN ({placeholders})
                   AND state = 'queued'
                   AND claimed_by = ?
                """,  # noqa: S608 - placeholders are generated, values are bound
                (*ids, claimed_by),
            )
            return cur.rowcount

    @_locked
    def begin_route(self, delivery_id: str, now: float) -> str | None:
        """Claim the right to carry out a delivery's side effect.

        A send-back or a card comment leaves the delivery queued — the card's
        next worker still has to read it — so the terminal state that stops a
        repeat is not available. This mark is, and it is taken *before* the
        side effect runs: the check and the write are one statement under one
        transaction, so of two callers arriving together exactly one is told
        it won and the other does nothing. The loser reads the winner's
        outcome off the delivery instead.

        Returns the claim's token, which every later write about this route
        has to carry, or ``None`` when another caller holds the claim. The
        token is what makes a claim this caller's own rather than just
        "whoever holds the row": a claim released by age can be taken by a
        second route while the first is still alive, and the first must not
        be able to report onto it.
        """
        token = secrets.token_hex(8)
        with self._write() as db:
            cur = db.execute(
                """
                UPDATE deliveries SET routed_at = ?, route_token = ?
                 WHERE id = ? AND routed_at IS NULL AND state = 'queued'
                """,
                (now, token, delivery_id),
            )
            return token if cur.rowcount > 0 else None

    @_locked
    def record_route_how(self, delivery_id: str, how: str, token: str | None) -> bool:
        """Name the side effect this claim carried out.

        Fenced on the claim's token: a route whose claim was released by age
        and taken by another writes nothing. Returns whether it wrote.
        """
        with self._write() as db:
            cur = db.execute(
                "UPDATE deliveries SET route_how = ?"
                " WHERE id = ? AND route_token = ?",
                (how, delivery_id, token),
            )
            return cur.rowcount > 0

    @_locked
    def clear_route(self, delivery_id: str, token: str | None) -> bool:
        """Give this claim back, for a route that ran no side effect at all.

        A delivery that was only pointed at a live process, or left for the
        card's next run, has nothing that must not happen twice; holding the
        claim would stop a later route from deciding again on a board or a
        session that has since moved on.

        Fenced on the token for the sharper reason: releasing a claim that is
        no longer this route's would hand a live route's right to act to a
        third caller. Returns whether it wrote.
        """
        with self._write() as db:
            cur = db.execute(
                "UPDATE deliveries SET routed_at = NULL, route_how = NULL,"
                " route_token = NULL"
                " WHERE id = ? AND state = 'queued' AND route_token = ?",
                (delivery_id, token),
            )
            return cur.rowcount > 0

    @_locked
    def requeue_delivery(self, delivery_id: str, now: float) -> Delivery:
        """Put a delivery that failed back in the queue for another attempt.

        An ``undelivered`` outcome is a failure of the attempt, not a verdict
        on the review: a kanban call that timed out or hit a busy board can
        be made again. Requeueing drops everything the failed attempt left —
        the outcome, the reason and the routing claim — so the next route
        starts from scratch, and puts the delivery's comments back to
        ``queued`` so the user sees them waiting rather than failed.

        An abandoned claim is the other retriable state: a delivery still
        queued, with ``routed_at`` set and no ``route_how``, is one whose
        router took the right to act and never reported back — a crash, a
        kill, or a store error while the outcome was being written. No later
        route will ever finish it, so the claim is the retry's to take.
        Anything else — delivered, or queued with the call it ran named
        against it — is a caller mistake rather than a retry, because the
        side effect would run a second time.

        That signature is also, byte for byte, what a *live* route looks like
        between taking the claim and reporting its outcome: the router writes
        nothing in between, on purpose. Only ``now`` tells the two apart, so
        a claim is abandoned to this method solely once it has been held for
        ``ROUTE_ABANDON_SECONDS``; a younger one is refused, because taking
        it would run a kanban call that is still in flight a second time.
        """
        delivery = self.get_delivery(delivery_id)
        if delivery is None:
            raise KeyError(f"unknown delivery: {delivery_id}")
        claimed = (
            delivery.state == "queued"
            and delivery.routed_at is not None
            and delivery.route_how is None
        )
        if claimed and now - delivery.routed_at < ROUTE_ABANDON_SECONDS:
            raise ValueError(
                f"delivery {delivery_id} is routing still in progress; "
                f"retry in {ROUTE_ABANDON_SECONDS - (now - delivery.routed_at):.0f}s"
            )
        if delivery.state == "superseded":
            raise ValueError(
                f"delivery {delivery_id} was superseded by "
                f"{delivery.superseded_by}, which carries its comments now"
            )
        if delivery.state != "undelivered" and not claimed:
            raise ValueError(
                f"delivery {delivery_id} is {delivery.state}, not undelivered"
            )
        comment_ids = self._delivery_comment_ids(delivery)
        with self._write() as db:
            db.execute(
                """
                UPDATE deliveries
                   SET state = 'queued', ok = NULL, reason = NULL, how = NULL,
                       acked_at = NULL, routed_at = NULL, route_how = NULL,
                       route_token = NULL,
                       claimed_by = NULL, claim_expires = NULL
                 WHERE id = ?
                """,
                (delivery_id,),
            )
            for comment_id in comment_ids:
                db.execute(
                    "UPDATE comments SET state = 'queued', reason = NULL,"
                    " updated_at = ? WHERE id = ?",
                    (now, comment_id),
                )
        return self.get_delivery(delivery_id)  # type: ignore[return-value]

    def delivery_comment_ids(self, delivery: Delivery) -> list[str]:
        """The comments whose state follows this delivery's.

        A caller deciding whether one delivery can stand in for another needs
        to compare what each of them carries, so the mapping is public as well
        as internal.
        """
        return self._delivery_comment_ids(delivery)

    @_locked
    def _delivery_comment_ids(self, delivery: Delivery) -> list[str]:
        """The comments whose state follows this delivery's."""
        if delivery.comment_id:
            return [delivery.comment_id]
        if not delivery.review_id:
            return []
        review = self.get_review(delivery.review_id)
        return list(review.comment_ids) if review else []

    @_locked
    def ack_delivery(
        self,
        delivery_id: str,
        ok: bool,
        reason: str | None = None,
        how: str | None = None,
        claimed_by: str | None = None,
        route_token: str | None = None,
    ) -> Delivery | None:
        """Record the outcome of a delivery. The first ack wins: a repeat ack,
        from a retry or a duplicate listener, leaves the result untouched.

        Pass the ``claimed_by`` token the delivery was claimed under to fence
        the ack on that claim. A holder whose lease expired and whose row was
        reclaimed by another process then acks nothing: the update matches no
        row and this returns ``None``, so the process that actually delivered
        still owns the outcome. ``None`` likewise reports a repeat ack that
        changed nothing. Without a token the ack is unfenced — the kanban
        routes ack deliveries they never claimed — and the delivery's current
        state is returned whether or not this call is the one that set it.

        A routing caller passes ``route_token`` instead, the token its
        ``begin_route`` returned, and is fenced the same way: a route whose
        claim was released by age and taken by another settles nothing and
        gets ``None`` back, so the outcome belongs to whoever holds the claim
        now.
        """
        sql = """
            UPDATE deliveries
               SET state = ?, ok = ?, reason = ?, how = ?, acked_at = ?,
                   claimed_by = NULL, claim_expires = NULL
             WHERE id = ? AND state = 'queued'
        """
        params: list[Any] = [
            "delivered" if ok else "undelivered",
            int(bool(ok)),
            reason,
            how,
            self._now(),
            delivery_id,
        ]
        if claimed_by is not None:
            sql += " AND claimed_by = ?"
            params.append(claimed_by)
        if route_token is not None:
            sql += " AND route_token = ?"
            params.append(route_token)
        with self._write() as db:
            cur = db.execute(sql, params)
            applied = cur.rowcount
        if (claimed_by is not None or route_token is not None) and applied == 0:
            return None
        return self.get_delivery(delivery_id)


# --------------------------------------------------------------------------
# Row mapping
# --------------------------------------------------------------------------


def _paths_of(files: Iterable[dict[str, Any]]) -> set[str]:
    out: set[str] = set()
    for entry in files:
        for key in ("path", "old_path"):
            value = entry.get(key)
            if value:
                out.add(value)
    return out


def _windows_intersect(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return a[0] <= b[1] and b[0] <= a[1]


def _snapshot(row: sqlite3.Row) -> Snapshot:
    return Snapshot(
        id=row["id"],
        session_id=row["session_id"],
        seq=row["seq"],
        tree_oid=row["tree_oid"],
        base_commit=row["base_commit"],
        prev_snapshot_id=row["prev_snapshot_id"],
        created_at=row["created_at"],
        turn_id=row["turn_id"],
        files=json.loads(row["files"] or "[]"),
        review_requested=bool(row["review_requested"]),
        note=row["note"],
        base_moved=bool(row["base_moved"]),
        paths=json.loads(row["paths"]) if row["paths"] is not None else None,
        truncated=bool(row["truncated"]),
        total_files=row["total_files"],
    )


def _thread(row: sqlite3.Row) -> Thread:
    return Thread(
        id=row["id"],
        session_id=row["session_id"],
        snapshot_id=row["snapshot_id"],
        path=row["path"],
        side=row["side"],
        start_line=row["start_line"],
        end_line=row["end_line"],
        anchor_text=row["anchor_text"],
        context_before=row["context_before"],
        context_after=row["context_after"],
        status=row["status"],
        created_at=row["created_at"],
    )


def _comment(row: sqlite3.Row) -> Comment:
    return Comment(
        id=row["id"],
        thread_id=row["thread_id"],
        author=row["author"],
        body=row["body"],
        state=row["state"],
        reason=row["reason"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _review(row: sqlite3.Row) -> Review:
    return Review(
        id=row["id"],
        session_id=row["session_id"],
        verdict=row["verdict"],
        summary=row["summary"],
        comment_ids=json.loads(row["comment_ids"] or "[]"),
        created_at=row["created_at"],
    )


def _delivery(row: sqlite3.Row) -> Delivery:
    return Delivery(
        id=row["id"],
        session_id=row["session_id"],
        process_id=row["process_id"],
        kind=row["kind"],
        content=row["content"],
        review_id=row["review_id"],
        comment_id=row["comment_id"],
        state=row["state"],
        created_at=row["created_at"],
        acked_at=row["acked_at"],
        ok=None if row["ok"] is None else bool(row["ok"]),
        reason=row["reason"],
        how=row["how"],
        claimed_by=row["claimed_by"],
        claim_expires=row["claim_expires"],
        routed_at=row["routed_at"],
        route_how=row["route_how"],
        superseded_by=row["superseded_by"],
    )
