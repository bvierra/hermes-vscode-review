import logging
import os
import subprocess
import time

import pytest

import snapshot as snap

# Fixture commits need an identity of their own: this machine has no global one,
# and the global config is stubbed out for the tests anyway.
IDENT = [
    "-c",
    "user.email=t@t",
    "-c",
    "user.name=t",
    "-c",
    "commit.gpgsign=false",
]


def git(repo, *args):
    out = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


def commit(repo, message):
    return git(repo, *IDENT, "commit", "-m", message)


def new_repo(tmp_path, name="repo"):
    repo = tmp_path / name
    repo.mkdir()
    git(repo, "init", "-b", "main", ".")
    return repo


def seeded_repo(tmp_path, name="repo"):
    repo = new_repo(tmp_path, name)
    (repo / "a.txt").write_text("one\n")
    git(repo, "add", "a.txt")
    commit(repo, "first")
    return repo


def paths_of(result):
    return {f.path for f in result.files}


def test_includes_untracked_and_respects_gitignore(tmp_path):
    repo = seeded_repo(tmp_path)
    (repo / ".gitignore").write_text("ignored/\n")
    git(repo, "add", ".gitignore")
    commit(repo, "ignore rules")
    (repo / "new file.txt").write_text("fresh\n")
    (repo / "ignored").mkdir()
    (repo / "ignored" / "junk.txt").write_text("noise\n")

    result = snap.take_snapshot(str(repo), "sess", 1, snap.head(str(repo)))

    assert result is not None
    assert "new file.txt" in paths_of(result)
    assert not [p for p in paths_of(result) if p.startswith("ignored/")]


def test_real_index_and_head_untouched(tmp_path):
    repo = seeded_repo(tmp_path)
    (repo / "staged.txt").write_text("staged\n")
    git(repo, "add", "staged.txt")
    (repo / "untracked.txt").write_text("untracked\n")
    (repo / "a.txt").write_text("one\ntwo\n")

    status_before = git(repo, "status", "--porcelain")
    head_before = git(repo, "rev-parse", "HEAD")
    branch_before = git(repo, "rev-parse", "--abbrev-ref", "HEAD")

    result = snap.take_snapshot(str(repo), "sess", 1, head_before)

    assert result is not None
    assert git(repo, "status", "--porcelain") == status_before
    assert git(repo, "rev-parse", "HEAD") == head_before
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD") == branch_before


def test_ref_created_and_reachable(tmp_path):
    repo = seeded_repo(tmp_path)
    (repo / "b.txt").write_text("two\n")

    result = snap.take_snapshot(str(repo), "sess-x", 7, snap.head(str(repo)))

    assert result is not None
    ref = "refs/hermes-review/sess-x/7"
    assert git(repo, "rev-parse", ref) == result.ref_commit
    assert git(repo, "cat-file", "-t", result.ref_commit) == "commit"
    assert git(repo, "rev-parse", result.ref_commit + "^{tree}") == result.tree


def test_parse_name_status_handles_renames_copies_and_odd_paths():
    raw = (
        "R100\0old a.txt\0new\nb.txt\0"
        "C75\0src.txt\0copy.txt\0"
        "M\0plain.txt\0"
        "D\0gone.txt\0"
    )

    assert [
        (c.status, c.path, c.old_path) for c in snap.parse_name_status(raw)
    ] == [
        ("R", "new\nb.txt", "old a.txt"),
        ("C", "copy.txt", "src.txt"),
        ("M", "plain.txt", None),
        ("D", "gone.txt", None),
    ]


def test_rename_reported_as_R(tmp_path):
    repo = new_repo(tmp_path)
    # Off, so the -M on the diff is what makes the rename a rename.
    git(repo, "config", "diff.renames", "false")
    (repo / "old.txt").write_text("".join(f"line {i}\n" for i in range(40)))
    git(repo, "add", "old.txt")
    commit(repo, "first")
    os.rename(repo / "old.txt", repo / "new.txt")

    result = snap.take_snapshot(str(repo), "sess", 1, snap.head(str(repo)))

    assert result is not None
    renames = [f for f in result.files if f.status == "R"]
    assert len(renames) == 1
    assert renames[0].path == "new.txt"
    assert renames[0].old_path == "old.txt"


def test_timeout_returns_none(tmp_path, monkeypatch, caplog):
    repo = seeded_repo(tmp_path)
    (repo / "b.txt").write_text("two\n")
    real_run = snap._run

    def slow_run(*args, **kwargs):
        time.sleep(0.2)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(snap, "_run", slow_run)

    with caplog.at_level(logging.WARNING, logger=snap.__name__):
        result = snap.take_snapshot(str(repo), "sess", 1, snap.head(str(repo)), timeout=0.1)

    assert result is None
    assert "snapshot skipped: timeout" in caplog.text


def test_base_moved_after_branch_switch(tmp_path):
    repo = seeded_repo(tmp_path)
    first = git(repo, "rev-parse", "HEAD")
    (repo / "a.txt").write_text("one\ntwo\n")
    git(repo, "add", "a.txt")
    commit(repo, "second")
    second = git(repo, "rev-parse", "HEAD")

    assert snap.effective_base(str(repo), second) == (second, False)

    git(repo, "checkout", "-b", "other", first)
    (repo / "c.txt").write_text("three\n")
    git(repo, "add", "c.txt")
    commit(repo, "third")

    assert snap.effective_base(str(repo), second) == (first, True)


def test_effective_base_fails_closed_on_timeout(tmp_path, monkeypatch):
    repo = seeded_repo(tmp_path)
    base = git(repo, "rev-parse", "HEAD")
    real_run = snap._run

    def slow_run(*args, **kwargs):
        time.sleep(0.2)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(snap, "_run", slow_run)

    # The check could not be made, so the answer must be the cautious one.
    assert snap.effective_base(str(repo), base, timeout=0.05) == (base, True)


def test_not_a_repo_returns_none(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()

    assert snap.repo_root(str(plain)) is None
    assert snap.repo_root(str(seeded_repo(tmp_path))) is not None


def test_unborn_head_snapshots_from_the_empty_tree(tmp_path):
    repo = new_repo(tmp_path)
    (repo / "a.txt").write_text("one\n")

    assert snap.head(str(repo)) == ""

    result = snap.take_snapshot(str(repo), "sess", 1, "")

    assert result is not None
    assert [(f.status, f.path) for f in result.files] == [("A", "a.txt")]
    assert git(repo, "rev-parse", "refs/hermes-review/sess/1") == result.ref_commit
    assert snap.head(str(repo)) == ""  # HEAD is still unborn: nothing was committed
    assert git(repo, "status", "--porcelain") == "?? a.txt"


def test_signing_enabled_repo_still_snapshots(tmp_path):
    repo = seeded_repo(tmp_path)
    gpg = tmp_path / "gpg-fail.sh"
    gpg.write_text("#!/bin/sh\nexit 1\n")
    gpg.chmod(0o755)
    git(repo, "config", "commit.gpgsign", "true")
    git(repo, "config", "gpg.program", str(gpg))
    (repo / "b.txt").write_text("two\n")

    result = snap.take_snapshot(str(repo), "sess", 1, snap.head(str(repo)))

    assert result is not None
    assert "b.txt" in paths_of(result)
    raw_commit = git(repo, "cat-file", "commit", result.ref_commit)
    assert "gpgsig" not in raw_commit
    assert "Hermes Review <hermes-review@localhost>" in raw_commit


def test_end_of_turn_snapshot_happy_path(tmp_path):
    repo = seeded_repo(tmp_path)
    base = git(repo, "rev-parse", "HEAD")
    (repo / "b.txt").write_text("two\n")
    inner = repo / "sub"
    inner.mkdir()

    result, resolved, moved = snap.end_of_turn_snapshot(str(inner), "sess", 3, base)

    assert result is not None
    assert resolved == base
    assert moved is False
    assert "b.txt" in paths_of(result)
    assert git(repo, "rev-parse", "refs/hermes-review/sess/3") == result.ref_commit


def test_end_of_turn_snapshot_outside_a_repo(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()

    assert snap.end_of_turn_snapshot(str(plain), "sess", 1, "") == (None, None, False)


def test_end_of_turn_snapshot_spends_one_budget(tmp_path, monkeypatch):
    repo = seeded_repo(tmp_path)
    base = git(repo, "rev-parse", "HEAD")
    (repo / "b.txt").write_text("two\n")
    real_run = snap._run

    def slow_run(*args, **kwargs):
        time.sleep(0.4)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(snap, "_run", slow_run)

    started = time.monotonic()
    result, _resolved, moved = snap.end_of_turn_snapshot(
        str(repo), "sess", 1, base, timeout=0.5
    )
    elapsed = time.monotonic() - started

    # The first steps ate the budget, so the snapshot never got to run.
    assert result is None
    assert moved is True
    assert elapsed < 2.0
    assert git(repo, "for-each-ref", "--format=%(refname)", "refs/hermes-review") == ""


def test_file_list_is_capped(tmp_path):
    repo = seeded_repo(tmp_path)
    many = repo / "many"
    many.mkdir()
    total = snap.MAX_FILES + 500
    for i in range(total):
        (many / f"f{i:05d}.txt").write_text("x\n")

    result = snap.take_snapshot(str(repo), "sess", 1, snap.head(str(repo)))

    assert result is not None
    assert len(result.files) == snap.MAX_FILES
    assert result.truncated is True
    assert result.total_files == total
    # git's own order is kept, not a re-sorted or sampled one.
    assert result.files[0].path == "many/f00000.txt"
    assert result.files[-1].path == f"many/f{snap.MAX_FILES - 1:05d}.txt"


def test_small_file_list_is_not_truncated(tmp_path):
    repo = seeded_repo(tmp_path)
    (repo / "b.txt").write_text("two\n")

    result = snap.take_snapshot(str(repo), "sess", 1, snap.head(str(repo)))

    assert result is not None
    assert result.truncated is False
    assert result.total_files == len(result.files) == 1


def test_core_excludes_file_is_honoured(tmp_path):
    repo = seeded_repo(tmp_path)
    excludes = tmp_path / "excludes"
    excludes.write_text("secret.txt\n")
    # Local, so the tests' global-config isolation stays in place.
    git(repo, "config", "core.excludesFile", str(excludes))
    (repo / "secret.txt").write_text("shh\n")
    (repo / "b.txt").write_text("two\n")

    result = snap.take_snapshot(str(repo), "sess", 1, snap.head(str(repo)))

    assert result is not None
    assert paths_of(result) == {"b.txt"}


@pytest.mark.parametrize(
    "session_id",
    ["", "has space", "a..b", ".hidden", "-lead", "sl/ash", "x" * 129, "tilde~1"],
)
def test_bad_session_id_is_rejected(tmp_path, session_id):
    repo = seeded_repo(tmp_path)

    with pytest.raises(ValueError):
        snap.take_snapshot(str(repo), session_id, 1, snap.head(str(repo)))


def test_good_session_id_is_accepted(tmp_path):
    repo = seeded_repo(tmp_path)
    (repo / "b.txt").write_text("two\n")

    result = snap.take_snapshot(str(repo), "local-A.9_x-7", 1, snap.head(str(repo)))

    assert result is not None
    assert git(repo, "rev-parse", "refs/hermes-review/local-A.9_x-7/1") == result.ref_commit


def test_user_hooks_do_not_run(tmp_path):
    repo = seeded_repo(tmp_path)
    hooks = repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    for name in ("post-index-change", "reference-transaction"):
        sentinel = tmp_path / f"ran-{name}"
        hook = hooks / name
        hook.write_text(f'#!/bin/sh\necho ran >> "{sentinel}"\nexit 0\n')
        hook.chmod(0o755)
    (repo / "b.txt").write_text("two\n")

    result = snap.take_snapshot(str(repo), "sess", 1, snap.head(str(repo)))

    assert result is not None
    assert "b.txt" in paths_of(result)
    assert not (tmp_path / "ran-post-index-change").exists()
    assert not (tmp_path / "ran-reference-transaction").exists()


def _alive_with(needle):
    """PIDs whose command line mentions ``needle``. Read-only ``ps``, never pkill.

    ``ps -A -o pid=,args=`` reads the same on Linux and macOS (macOS has no
    /proc). Our own ``ps`` never matches: the needle is not in its argv.
    """
    listing = subprocess.run(
        ["ps", "-A", "-o", "pid=,args="], capture_output=True, text=True, check=True
    ).stdout
    return [line.split(None, 1)[0] for line in listing.splitlines() if needle in line]


@pytest.mark.skipif(
    os.name == "nt",
    reason="Windows has no process-group kill: only git itself is killed, a filter grandchild survives",
)
def test_slow_git_is_killed_with_its_children(tmp_path, monkeypatch):
    repo = seeded_repo(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(snap.tempfile, "tempdir", str(scratch))
    slow = tmp_path / "slow-clean.sh"
    slow.write_text("#!/bin/sh\nsleep 30\ncat\n")
    slow.chmod(0o755)
    git(repo, "config", "filter.slow.clean", str(slow))
    (repo / ".gitattributes").write_text("* filter=slow\n")
    (repo / "b.txt").write_text("two\n")

    started = time.monotonic()
    result = snap.take_snapshot(str(repo), "sess", 1, snap.head(str(repo)), timeout=2.0)
    elapsed = time.monotonic() - started

    assert result is None
    assert elapsed < 4.0
    time.sleep(0.3)
    assert _alive_with(str(slow)) == []
    assert list(scratch.iterdir()) == []


def test_temp_index_is_removed(tmp_path, monkeypatch):
    repo = seeded_repo(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    # tempfile caches gettempdir() on first use, so pin the module's own hook
    # rather than TMPDIR, which may already have been resolved.
    monkeypatch.setattr(snap.tempfile, "tempdir", str(scratch))
    (repo / "b.txt").write_text("two\n")

    result = snap.take_snapshot(str(repo), "sess", 1, snap.head(str(repo)))

    assert result is not None
    assert list(scratch.iterdir()) == []


# ---------------------------------------------------------------------------
# Retention: the hidden refs do not accumulate for ever
# ---------------------------------------------------------------------------

DAY = 86400.0


def make_ref(repo, session, stamp):
    """Point a hidden snapshot ref at HEAD, exactly as a snapshot would."""
    commit_oid = git(repo, "rev-parse", "HEAD")
    ref = f"{snap.REF_PREFIX}/{session}/{stamp}"
    git(repo, "update-ref", ref, commit_oid)
    return ref


def hidden_refs(repo):
    listed = git(repo, "for-each-ref", "--format=%(refname)", f"{snap.REF_PREFIX}/")
    return {line.strip() for line in listed.splitlines() if line.strip()}


def every_ref(repo):
    listed = git(repo, "for-each-ref", "--format=%(refname)")
    return {line.strip() for line in listed.splitlines() if line.strip()}


def test_prune_never_deletes_a_ref_outside_the_snapshot_namespace(tmp_path):
    """Branches and tags live in the same repository; none of them are ours.

    Their names can parse as old millisecond stamps just as ours do, so what
    keeps them is the namespace and nothing else.
    """
    repo = seeded_repo(tmp_path)
    now = 1_700_000_000.0
    commit = git(repo, "rev-parse", "HEAD")
    bystanders = (
        "refs/heads/release/1700000000000",
        "refs/tags/12345",
        # A sibling prefix, which a startswith() that lost its trailing / takes.
        "refs/hermes-review-other/12345",
    )
    for ref in bystanders:
        git(repo, "update-ref", ref, commit)
    make_ref(repo, "sess", int((now - 400 * DAY) * 1000))

    deleted = snap.prune_refs(str(repo), max_age_days=30.0, now=now)

    assert deleted == 1
    assert hidden_refs(repo) == set()
    assert every_ref(repo) == {"refs/heads/main", *bystanders}


def test_prune_removes_only_the_refs_of_sessions_past_their_retention(tmp_path):
    repo = seeded_repo(tmp_path)
    now = 1_700_000_000.0
    old = make_ref(repo, "done", int((now - 31 * DAY) * 1000))
    ancient = make_ref(repo, "other", int((now - 400 * DAY) * 1000))
    fresh = make_ref(repo, "sess", int((now - 2 * DAY) * 1000))
    just_inside = make_ref(repo, "nearly", int((now - 29.5 * DAY) * 1000))

    deleted = snap.prune_refs(str(repo), max_age_days=30.0, now=now)

    assert deleted == 2
    assert hidden_refs(repo) == {fresh, just_inside}
    assert old not in hidden_refs(repo)
    assert ancient not in hidden_refs(repo)
    # The repository itself is untouched: only the hidden refs went.
    assert git(repo, "status", "--porcelain") == ""


def test_prune_keeps_the_old_refs_of_a_session_that_is_still_going(tmp_path):
    """Retention runs from a session's last activity, not from each snapshot.

    A session Hermes has worked in for weeks would otherwise lose the early
    snapshots of the very work being reviewed, while the broker went on
    offering them.
    """
    repo = seeded_repo(tmp_path)
    now = 1_700_000_000.0
    oldest = make_ref(repo, "busy", int((now - 40 * DAY) * 1000))
    newest = make_ref(repo, "busy", int((now - 1 * DAY) * 1000))
    make_ref(repo, "finished", int((now - 31 * DAY) * 1000))
    make_ref(repo, "finished", int((now - 99 * DAY) * 1000))

    deleted = snap.prune_refs(str(repo), max_age_days=30.0, now=now)

    assert deleted == 2, "the finished session goes, all of it"
    assert hidden_refs(repo) == {oldest, newest}


def test_prune_ignores_non_timestamp_refs(tmp_path):
    repo = seeded_repo(tmp_path)
    now = 1_700_000_000.0
    foreign = make_ref(repo, "sess", "not-a-stamp")
    # An int, but seconds-era: tiny. Its own session, so the fresh one below
    # is not what keeps it.
    old_format = make_ref(repo, "older-format", "7")
    recent = make_ref(repo, "sess", int(now * 1000))

    deleted = snap.prune_refs(str(repo), max_age_days=30.0, now=now)

    assert deleted == 1
    assert hidden_refs(repo) == {foreign, recent}
    assert old_format not in hidden_refs(repo)


def test_prune_runs_in_one_update_ref_batch(tmp_path, monkeypatch):
    repo = seeded_repo(tmp_path)
    now = 1_700_000_000.0
    for n in range(5):
        make_ref(repo, "sess", int((now - (40 + n) * DAY) * 1000))

    calls = []
    real_run = snap._run

    def counting_run(repo_arg, args, **kwargs):
        calls.append(list(args))
        return real_run(repo_arg, args, **kwargs)

    monkeypatch.setattr(snap, "_run", counting_run)

    deleted = snap.prune_refs(str(repo), max_age_days=30.0, now=now)

    assert deleted == 5
    assert hidden_refs(repo) == set()
    update_refs = [args for args in calls if args and args[0] == "update-ref"]
    assert len(update_refs) == 1, update_refs
    assert "--stdin" in update_refs[0]


def test_prune_without_matching_refs_touches_nothing(tmp_path, monkeypatch):
    repo = seeded_repo(tmp_path)
    calls = []
    real_run = snap._run
    monkeypatch.setattr(
        snap,
        "_run",
        lambda repo_arg, args, **kw: (calls.append(list(args)), real_run(repo_arg, args, **kw))[1],
    )

    assert snap.prune_refs(str(repo), max_age_days=30.0, now=1_700_000_000.0) == 0
    assert [args for args in calls if args and args[0] == "update-ref"] == []


def test_prune_never_raises_on_git_failure(tmp_path, monkeypatch, caplog):
    missing = tmp_path / "not-a-repo"
    missing.mkdir()

    with caplog.at_level(logging.WARNING):
        assert snap.prune_refs(str(missing)) == 0

    repo = seeded_repo(tmp_path)
    make_ref(repo, "sess", 1000)

    def listing_then_failing(repo_arg, args, **kwargs):
        if args and args[0] == "update-ref":
            raise subprocess.CalledProcessError(1, "git", "", "refused")
        return real_run(repo_arg, args, **kwargs)

    real_run = snap._run
    monkeypatch.setattr(snap, "_run", listing_then_failing)
    assert snap.prune_refs(str(repo), max_age_days=30.0, now=1_700_000_000.0) == 0

    def timing_out(repo_arg, args, **kwargs):
        raise subprocess.TimeoutExpired("git", 1.0)

    monkeypatch.setattr(snap, "_run", timing_out)
    assert snap.prune_refs(str(repo), max_age_days=30.0, now=1_700_000_000.0) == 0

    def oserror(repo_arg, args, **kwargs):
        raise OSError("no git here")

    monkeypatch.setattr(snap, "_run", oserror)
    assert snap.prune_refs(str(repo), max_age_days=30.0, now=1_700_000_000.0) == 0


def test_prune_is_disabled_by_a_zero_retention(tmp_path, monkeypatch):
    repo = seeded_repo(tmp_path)
    make_ref(repo, "sess", 1000)
    monkeypatch.setattr(
        snap, "_run", lambda *a, **kw: pytest.fail("a disabled prune ran git")
    )

    assert snap.prune_refs(str(repo), max_age_days=0.0, now=1_700_000_000.0) == 0


def test_git_never_inherits_the_caller_s_stdin(tmp_path):
    """A filter or credential helper that prompts would read the user's terminal.

    Hermes runs where a person is typing, and git children are started from
    that process, so anything git asks for would be answered with whatever
    is on the way in - the next thing the user types, or the chat itself.
    """
    repo = seeded_repo(tmp_path)
    empty = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
    reader, writer = os.pipe()
    os.write(writer, b"the user was typing this\n")
    os.close(writer)
    saved = os.dup(0)
    try:
        os.dup2(reader, 0)
        hashed = snap._run(str(repo), ["hash-object", "--stdin"], timeout=10).stdout
    finally:
        os.dup2(saved, 0)
        os.close(saved)
        os.close(reader)

    assert hashed.strip() == empty, "git read what was meant for Hermes"


def test_git_gets_stdin_byte_for_byte(tmp_path):
    """``update-ref --stdin`` rejects a line that ends in ``\\r\\n``.

    A text-mode pipe on Windows writes every ``\\n`` as ``\\r\\n``, and git
    then refuses the whole batch, so what git is handed must be exactly the
    bytes of the string, on every platform.
    """
    repo = seeded_repo(tmp_path)

    hashed = snap._run(
        str(repo), ["hash-object", "--stdin"], timeout=10, stdin_text="delete a\nb\n"
    ).stdout

    assert hashed.strip() == "c726def899eea1dfdeffaf230247fed263d28d05"
