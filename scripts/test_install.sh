#!/usr/bin/env bash
# Tests for scripts/install.sh. Plain bash, no bats.
#
# Every run here is a --dry-run against a throwaway HOME and a PATH whose uv,
# hermes, npm, npx, systemctl and code are stubs that fail loudly if they are
# ever executed. So "the stubs were not executed" is itself an assertion: a
# dry-run that quietly did something real would exit non-zero.
set -euo pipefail

SRC_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
SRC_SCRIPT="$SRC_ROOT/scripts/install.sh"

WORK="$(mktemp -d "${TMPDIR:-/tmp}/install-test.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

FAKE_HOME="$WORK/home"
STUBS="$WORK/stubs"
MISE_UV="$FAKE_HOME/.local/share/mise/installs/uv/0.13.5/uv-x/uv"
OUT="$WORK/out.txt"
ERR="$WORK/err.txt"

# A second home/PATH pair with no uv at all, anywhere: used to prove the
# uninstall path never reaches for a tool it does not use.
NOUV_HOME="$WORK/home-nouv"
NOUV_STUBS="$WORK/stubs-nouv"

# A third fake machine whose stubs succeed instead of exiting 97, so one case
# can run an uninstall for real against it and watch what the script does with
# a non-zero exit status. Nothing outside $WORK is touched: HOME, the PATH and
# the repo are all throwaway, and the uninstall runs no uv, npm or npx.
LIVE_HOME="$WORK/home-live"
LIVE_STUBS="$WORK/stubs-live"

# A machine with no python3 anywhere: its PATH is this directory and nothing
# else, so the uninstall's `command -v python3` genuinely finds nothing. It
# holds a bash of its own because PATH has to be able to find the interpreter.
NOPY_HOME="$WORK/home-nopy"
NOPY_STUBS="$WORK/stubs-nopy"

# A machine whose unit is active and refuses to stop. Stopping is the one
# uninstall step that must stay fatal: deleting the unit file of a broker that
# is still running leaves it serving with nothing to stop it by.
STOPFAIL_HOME="$WORK/home-stopfail"
STOPFAIL_STUBS="$WORK/stubs-stopfail"

# A fake Windows mount. HERMES_REVIEW_MOUNT_ROOT exists for exactly this: the
# install has to behave differently for a CLI under /mnt/<drive>/, and a test
# may not write to the real /mnt/c. Everything below it mirrors the layout of a
# real Windows VS Code install, including the code.cmd beside the bash wrapper.
WIN_MOUNT="$WORK/mnt"
WIN_CODE_DIR="$WIN_MOUNT/c/Users/fake/AppData/Local/Programs/Microsoft VS Code/bin"
WIN_STAGING="$WIN_MOUNT/c/Users/fake/AppData/Local/Temp/hermes-review"

# A machine where the install runs for real (no --dry-run) with stubs that all
# succeed, so the step after the install — reading the CLI's extension list
# back — is actually executed. The code stub lists whatever $VERIFY_STUBS/listed
# holds, which is how a silent install failure is reproduced.
VERIFY_HOME="$WORK/home-verify"
VERIFY_STUBS="$WORK/stubs-verify"

# A real git repository and a real linked worktree of it. The install pins
# absolute paths into whatever checkout it runs from, so running it from a
# worktree — a directory whose whole point is to be removed — is the one
# layout it has to refuse.
WT_MAIN="$WORK/wt-main"
WT_LINKED="$WORK/wt-linked"
HAVE_GIT=0

FAILURES=0
CASE=""

CASE_FAILURES=0

fail() {
	printf 'FAIL [%s] %s\n' "$CASE" "$*" >&2
	FAILURES=$((FAILURES + 1))
	CASE_FAILURES=$((CASE_FAILURES + 1))
}

# Each case ends in pass(), so resetting the per-case counter here is enough:
# a case that logged a failure must not also print "ok".
pass() {
	if ((CASE_FAILURES > 0)); then
		CASE_FAILURES=0
		return 0
	fi
	printf 'ok   %s\n' "$1"
}

# --- fixtures --------------------------------------------------------------

write_stub() {
	local path="$1"
	mkdir -p "$(dirname "$path")"
	cat >"$path" <<'EOF'
#!/usr/bin/env bash
echo "STUB EXECUTED: $0 $*" >&2
exit 97
EOF
	chmod +x "$path"
}

make_fixtures() {
	mkdir -p "$FAKE_HOME/.hermes/plugins" "$FAKE_HOME/.hermes/profiles/assistant" "$STUBS"

	local tool
	for tool in hermes npm npx systemctl code node; do
		write_stub "$STUBS/$tool"
	done

	# The uv on PATH is the mise shim as it behaves on this machine: present,
	# and broken until a version is pinned.
	cat >"$STUBS/uv" <<'EOF'
#!/usr/bin/env bash
if [[ ${1:-} == --version ]]; then
	echo "mise ERROR No version is set for shim: uv" >&2
	exit 1
fi
echo "STUB EXECUTED: $0 $*" >&2
exit 97
EOF
	chmod +x "$STUBS/uv"

	# The fallback uv answers --version (that is how install.sh picks it) and
	# fails on anything else, so a dry-run `uv sync` would still be caught.
	mkdir -p "$(dirname "$MISE_UV")"
	cat >"$MISE_UV" <<'EOF'
#!/usr/bin/env bash
if [[ ${1:-} == --version ]]; then
	echo "uv 0.13.5"
	exit 0
fi
echo "STUB EXECUTED: $0 $*" >&2
exit 97
EOF
	chmod +x "$MISE_UV"

	# Same shape, minus every uv: no shim on PATH, no mise install.
	mkdir -p "$NOUV_HOME/.hermes/plugins" "$NOUV_HOME/.hermes/profiles/assistant" "$NOUV_STUBS"
	for tool in hermes npm npx systemctl code node; do
		write_stub "$NOUV_STUBS/$tool"
	done

	mkdir -p "$LIVE_HOME/.hermes/plugins" "$LIVE_HOME/.hermes/profiles/assistant" "$LIVE_STUBS"
	# Succeeding stubs, except the two steps that undo state which may be
	# gone, which answer the way the real CLI answers: a message and rc 1.
	cat >"$LIVE_STUBS/hermes" <<'EOF'
#!/usr/bin/env bash
if [[ ${1:-} == config && ${2:-} == unset ]]; then
	echo "Config key not set: ${3:-}" >&2
	exit 1
fi
if [[ ${1:-} == plugins && ${2:-} == disable ]]; then
	echo "No plugin named '${3:-}'. Run \`hermes plugins list\` to see the exact names" >&2
	exit 1
fi
exit 0
EOF
	cat >"$LIVE_STUBS/systemctl" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
	cat >"$LIVE_STUBS/code" <<'EOF'
#!/usr/bin/env bash
echo "code ran: $*"
exit 0
EOF
	chmod +x "$LIVE_STUBS/hermes" "$LIVE_STUBS/systemctl" "$LIVE_STUBS/code"
	# The symlink a previous install would have left behind.
	ln -sfn "$WORK/repo-ext/plugin/vscode-review" "$LIVE_HOME/.hermes/plugins/vscode-review"

	# No python3: PATH is this one directory, so the stubs here are the whole
	# machine. bash and dirname are links to the real ones — PATH has to find
	# the interpreter, and install.sh resolves its own repo root with dirname
	# before it does anything else.
	mkdir -p "$NOPY_HOME/.hermes/plugins" "$NOPY_STUBS"
	for tool in hermes npm npx systemctl code node; do
		write_stub "$NOPY_STUBS/$tool"
	done
	local real
	for real in bash dirname; do
		ln -sfn "$(command -v "$real")" "$NOPY_STUBS/$real"
	done

	# `is-active` succeeds and `stop` fails: an active unit that will not stop.
	mkdir -p "$STOPFAIL_HOME/.hermes/plugins" "$STOPFAIL_STUBS"
	for tool in hermes npm npx code node; do
		write_stub "$STOPFAIL_STUBS/$tool"
	done
	cat >"$STOPFAIL_STUBS/systemctl" <<'EOF'
#!/usr/bin/env bash
for arg in "$@"; do
	if [[ $arg == is-active ]]; then exit 0; fi
	if [[ $arg == stop ]]; then
		echo "Job for hermes-review-broker.service failed" >&2
		exit 1
	fi
done
exit 0
EOF
	chmod +x "$STOPFAIL_STUBS/systemctl"

	# The Windows VS Code layout: the bash wrapper `code` and the `code.cmd`
	# beside it that Windows actually runs. Both are loud stubs — every
	# Windows case is a dry-run, so neither may be executed.
	mkdir -p "$WIN_CODE_DIR"
	write_stub "$WIN_CODE_DIR/code"
	write_stub "$WIN_CODE_DIR/code.cmd"

	# The all-succeeding machine for the two real (non-dry-run) install
	# cases. Its `code` reports whatever `listed` holds.
	mkdir -p "$VERIFY_HOME/.hermes/plugins" "$VERIFY_HOME/.hermes/plugin-data/vscode-review" "$VERIFY_STUBS"
	for tool in hermes npm npx node systemctl; do
		cat >"$VERIFY_STUBS/$tool" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
		chmod +x "$VERIFY_STUBS/$tool"
	done
	cat >"$VERIFY_STUBS/uv" <<'EOF'
#!/usr/bin/env bash
if [[ ${1:-} == --version ]]; then echo "uv 9.9.9"; fi
exit 0
EOF
	cat >"$VERIFY_STUBS/code" <<'EOF'
#!/usr/bin/env bash
if [[ ${1:-} == --list-extensions ]]; then
	cat "$(dirname "$0")/listed"
	exit 0
fi
echo "code ran: $*"
exit 0
EOF
	chmod +x "$VERIFY_STUBS/uv" "$VERIFY_STUBS/code"
	# install_broker waits for this pair; the systemctl stub above says the
	# unit is active, so the token is all that is left to find.
	: >"$VERIFY_HOME/.hermes/plugin-data/vscode-review/token"

	# A canonical checkout and a linked worktree of it, both holding the
	# repo skeleton, so the only difference between them is the git layout.
	if command -v git >/dev/null 2>&1 && git --version >/dev/null 2>&1; then
		HAVE_GIT=1
		git init -q "$WT_MAIN"
		git -C "$WT_MAIN" -c user.email=t@example.invalid -c user.name=t \
			-c commit.gpgsign=false commit -q --allow-empty -m init
		git -C "$WT_MAIN" worktree add -q --detach "$WT_LINKED"
		make_repo "$WT_MAIN" without-extension
		make_repo "$WT_LINKED" without-extension
	fi

	# A directory whose contents would be matched by a profile name holding a
	# glob, if the profile loop expanded one.
	mkdir -p "$WORK/globdir"
	: >"$WORK/globdir/a1b"
	: >"$WORK/globdir/a2b"
}

# make_repo DEST WITH_EXTENSION
make_repo() {
	local dest="$1" with_ext="$2"
	mkdir -p "$dest/scripts" "$dest/broker" "$dest/plugin/vscode-review"
	cp "$SRC_SCRIPT" "$dest/scripts/install.sh"
	chmod +x "$dest/scripts/install.sh"
	if [[ $with_ext == broken-extension ]]; then
		mkdir -p "$dest/extension"
		printf '{"name": "hermes-review",\n' >"$dest/extension/package.json"
		return 0
	fi
	if [[ $with_ext == with-extension ]]; then
		mkdir -p "$dest/extension"
		# publisher/name are the real extension's. The decoys are nested
		# "name" keys on their own lines, indented exactly like a top-level
		# one: a line-regex reader picks the wrong one as soon as a nested
		# key sorts above the real field.
		cat >"$dest/extension/package.json" <<'EOF'
{
  "contributes": {
    "views": {
      "hermesReviews": [
        {
          "id": "hermesReviews.sessions",
          "name": "Sessions"
        }
      ]
    }
  },
  "dependencies": {
    "name": "not-this-one",
    "publisher": "not-this-one-either"
  },
  "name": "hermes-review",
  "publisher": "hermes",
  "version": "0.1.0"
}
EOF
	fi
}

# --- running ---------------------------------------------------------------

RC=0
# TEST_HOME / TEST_STUBS / TEST_CWD let a case swap the fake machine out; they
# default to the ordinary one and are reset by run_install after every call.
TEST_HOME=""
TEST_STUBS=""
TEST_CWD=""
# TEST_PATH replaces the whole PATH, for the one case that needs /usr/bin gone.
TEST_PATH=""
# TEST_CODE points CODE somewhere other than the case's own stub directory —
# the Windows cases need a CLI whose path sits under the fake mount root.
TEST_CODE=""
# TEST_MOUNT_ROOT stands in for /mnt, so a case can own a whole fake drive.
TEST_MOUNT_ROOT=""
run_install() {
	local repo="$1"
	shift
	local home="${TEST_HOME:-$FAKE_HOME}"
	local stubs="${TEST_STUBS:-$STUBS}"
	local cwd="${TEST_CWD:-$WORK}"
	local path="${TEST_PATH:-$stubs:/usr/bin:/bin}"
	local code="${TEST_CODE:-$stubs/code}"
	local mount="${TEST_MOUNT_ROOT:-/mnt}"
	TEST_HOME=""
	TEST_STUBS=""
	TEST_CWD=""
	TEST_PATH=""
	TEST_CODE=""
	TEST_MOUNT_ROOT=""
	set +e
	(
		cd "$cwd" || exit 99
		env -u HERMES_REVIEW_HOME -u HERMES_REVIEW_PORT -u HERMES_REVIEW_PROFILES \
			HOME="$home" PATH="$path" CODE="$code" \
			HERMES_REVIEW_MOUNT_ROOT="$mount" \
			bash "$repo/scripts/install.sh" "$@"
	) >"$OUT" 2>"$ERR"
	RC=$?
	set -e
}

# --- assertions ------------------------------------------------------------

assert_rc_zero() {
	if ((RC != 0)); then
		fail "exit $RC; stderr: $(cat "$ERR")"
	fi
}

assert_no_stub_ran() {
	if grep -q 'STUB EXECUTED' "$ERR" "$OUT"; then
		fail "a stub was executed: $(grep -h 'STUB EXECUTED' "$ERR" "$OUT" | head -3)"
	fi
}

assert_contains() {
	if ! grep -qF -- "$1" "$OUT"; then
		fail "missing from output: $1"
	fi
}

assert_absent() {
	if grep -qF -- "$1" "$OUT"; then
		fail "unexpectedly present in output: $1"
	fi
}

assert_stderr_contains() {
	if ! grep -qF -- "$1" "$ERR"; then
		fail "missing from stderr: $1"
	fi
}

assert_stderr_absent() {
	if grep -qF -- "$1" "$ERR"; then
		fail "unexpectedly present in stderr: $1"
	fi
}

# The transcript is only half the claim: a dry-run must also leave no trace on
# disk. mkdir/ln/rm are /usr/bin, not stubs, so they would leak silently.
assert_path_absent() {
	if [[ -e $1 || -L $1 ]]; then
		fail "a dry-run created: $1"
	fi
}

# Every pattern must appear on a "+ " line, in the order given.
assert_order() {
	local pattern line prev=0 prev_pattern=""
	for pattern in "$@"; do
		# No match must report a failure, not end the suite: under pipefail a
		# bare grep miss would make this assignment fatal under set -e.
		line="$(grep -nF -- "$pattern" "$OUT" | grep -F ':+ ' | head -n 1 | cut -d: -f1 || true)"
		if [[ -z $line ]]; then
			fail "no '+ ' line contains: $pattern"
			return
		fi
		if ((line < prev)); then
			fail "out of order: '$pattern' (line $line) came before '$prev_pattern' (line $prev)"
			return
		fi
		prev="$line"
		prev_pattern="$pattern"
	done
}

# --- cases -----------------------------------------------------------------

DEFAULT_HOME="$FAKE_HOME/.hermes"
ASSISTANT_HOME="$FAKE_HOME/.hermes/profiles/assistant"

case_full_install() {
	CASE="full dry-run install"
	local repo="$WORK/repo-ext"
	run_install "$repo" --dry-run
	assert_rc_zero
	assert_no_stub_ran
	assert_order \
		"(cd $repo/broker && $MISE_UV sync)" \
		"$repo/broker/.venv/bin/python -m hermes_review_broker install-unit" \
		"systemctl --user daemon-reload" \
		"systemctl --user enable hermes-review-broker.service" \
		"systemctl --user restart hermes-review-broker.service" \
		"ln -sfn $repo/plugin/vscode-review $DEFAULT_HOME/plugins/vscode-review" \
		"env HERMES_HOME=$DEFAULT_HOME $STUBS/hermes plugins enable vscode-review" \
		"env HERMES_HOME=$DEFAULT_HOME $STUBS/hermes config set plugins.entries.vscode-review.allow_gateway_injection true" \
		"ln -sfn $repo/plugin/vscode-review $ASSISTANT_HOME/plugins/vscode-review" \
		"env HERMES_HOME=$ASSISTANT_HOME $STUBS/hermes plugins enable vscode-review" \
		"env HERMES_HOME=$ASSISTANT_HOME $STUBS/hermes config set plugins.entries.vscode-review.allow_gateway_injection true" \
		"(cd $repo/extension && npm ci)" \
		"(cd $repo/extension && npm run build)" \
		"(cd $repo/extension && npm run package)" \
		"$STUBS/code --install-extension $repo/.vsix/hermes-review.vsix --force"
	# enable alone, then one restart: `enable --now` plus a restart would
	# start the broker twice on a first install.
	assert_absent "enable --now"
	# A Linux code takes the vsix where it lies: no copy, no cmd.exe.
	assert_absent "cmd.exe"
	assert_absent "hermes-review/hermes-review.vsix"
	assert_contains "Hermes Review: Connect"
	assert_contains "http://127.0.0.1:47913/v1/tree"
	pass "$CASE"
}

case_full_install_touches_nothing() {
	CASE="the full dry-run leaves the filesystem alone"
	# Same run as above. Every path the install would create, asserted gone.
	local repo="$WORK/repo-ext"
	assert_path_absent "$DEFAULT_HOME/plugins/vscode-review"
	assert_path_absent "$ASSISTANT_HOME/plugins"
	assert_path_absent "$FAKE_HOME/.config/systemd"
	assert_path_absent "$FAKE_HOME/.hermes/plugin-data"
	assert_path_absent "$repo/broker/.venv"
	assert_path_absent "$repo/.vsix"
	assert_path_absent "$repo/extension/node_modules"
	pass "$CASE"
}

case_uv_fallback() {
	CASE="broken uv shim falls back to the newest mise install"
	# Same run as above; asserted separately because it is its own claim.
	assert_contains "$MISE_UV"
	assert_absent "$STUBS/uv sync"
	assert_stderr_contains "does not run; trying mise installs"
	pass "$CASE"
}

case_single_profile() {
	CASE="--profiles default touches only the default profile"
	local repo="$WORK/repo-ext"
	run_install "$repo" --dry-run --profiles default
	assert_rc_zero
	assert_no_stub_ran
	assert_contains "env HERMES_HOME=$DEFAULT_HOME $STUBS/hermes plugins enable vscode-review"
	assert_absent "$ASSISTANT_HOME"
	pass "$CASE"
}

case_missing_profile() {
	CASE="a profile with no directory is warned about and skipped"
	local repo="$WORK/repo-ext"
	run_install "$repo" --dry-run --profiles "default ghost"
	assert_rc_zero
	assert_no_stub_ran
	assert_stderr_contains "profile 'ghost' has no directory"
	assert_absent "$FAKE_HOME/.hermes/profiles/ghost/plugins"
	assert_contains "env HERMES_HOME=$DEFAULT_HOME $STUBS/hermes plugins enable vscode-review"
	pass "$CASE"
}

case_skip_extension() {
	CASE="--skip-extension builds and installs nothing for VS Code"
	local repo="$WORK/repo-ext"
	run_install "$repo" --dry-run --skip-extension
	assert_rc_zero
	assert_no_stub_ran
	assert_contains "install-unit"
	assert_absent "npm ci"
	assert_absent "--install-extension"
	pass "$CASE"
}

case_extension_only() {
	CASE="--extension-only rebuilds and installs the extension and nothing else"
	local repo="$WORK/repo-ext"
	run_install "$repo" --dry-run --extension-only
	assert_rc_zero
	assert_no_stub_ran
	assert_order \
		"(cd $repo/extension && npm ci)" \
		"(cd $repo/extension && npm run build)" \
		"(cd $repo/extension && npm run package)" \
		"$STUBS/code --install-extension $repo/.vsix/hermes-review.vsix --force"
	assert_absent "install-unit"
	assert_absent "systemctl"
	assert_absent "ln -sfn"
	assert_absent "plugins enable"
	assert_contains "Developer: Reload Window"
	pass "$CASE"
}

case_extension_only_conflicts() {
	CASE="--extension-only refuses --skip-extension and --uninstall"
	local repo="$WORK/repo-ext" flag
	for flag in --skip-extension --uninstall; do
		run_install "$repo" --dry-run --extension-only "$flag"
		if ((RC == 0)); then
			fail "--extension-only $flag exited 0"
		fi
		assert_stderr_contains "--extension-only cannot be combined with $flag"
	done
	pass "$CASE"
}

case_no_extension_dir() {
	CASE="a missing extension/ directory warns and carries on"
	local repo="$WORK/repo-noext"
	run_install "$repo" --dry-run
	assert_rc_zero
	assert_no_stub_ran
	assert_stderr_contains "no extension/ directory"
	assert_absent "npm ci"
	assert_contains "env HERMES_HOME=$DEFAULT_HOME $STUBS/hermes plugins enable vscode-review"
	pass "$CASE"
}

case_uninstall() {
	CASE="--uninstall reverses the steps and keeps the data directory"
	local repo="$WORK/repo-ext"
	run_install "$repo" --dry-run --uninstall
	assert_rc_zero
	assert_no_stub_ran
	assert_order \
		"systemctl --user stop hermes-review-broker.service" \
		"systemctl --user disable hermes-review-broker.service" \
		"rm -f $FAKE_HOME/.config/systemd/user/hermes-review-broker.service" \
		"systemctl --user daemon-reload" \
		"env HERMES_HOME=$DEFAULT_HOME $STUBS/hermes plugins disable vscode-review" \
		"env HERMES_HOME=$DEFAULT_HOME $STUBS/hermes config unset plugins.entries.vscode-review.allow_gateway_injection" \
		"rm -f $DEFAULT_HOME/plugins/vscode-review" \
		"env HERMES_HOME=$ASSISTANT_HOME $STUBS/hermes plugins disable vscode-review" \
		"env HERMES_HOME=$ASSISTANT_HOME $STUBS/hermes config unset plugins.entries.vscode-review.allow_gateway_injection" \
		"rm -f $ASSISTANT_HOME/plugins/vscode-review" \
		"$STUBS/code --uninstall-extension hermes.hermes-review"
	assert_contains "$FAKE_HOME/.hermes/plugin-data/vscode-review"
	assert_absent "plugins enable"
	pass "$CASE"
}

case_uninstall_without_uv() {
	CASE="--uninstall works on a machine with no uv at all"
	local repo="$WORK/repo-ext"
	TEST_HOME="$NOUV_HOME"
	TEST_STUBS="$NOUV_STUBS"
	run_install "$repo" --dry-run --uninstall
	assert_rc_zero
	assert_no_stub_ran
	# Not merely non-fatal: uninstall must never look for uv in the first place.
	assert_stderr_absent "no working uv found"
	assert_absent "uv:"
	assert_contains "$NOUV_STUBS/code --uninstall-extension hermes.hermes-review"
	pass "$CASE"
}

case_real_directory_install() {
	CASE="a real plugin directory stops the install instead of nesting a link"
	local repo="$WORK/repo-ext" dest="$DEFAULT_HOME/plugins/vscode-review"
	mkdir -p "$dest"
	run_install "$repo" --dry-run --profiles default
	local rc_seen=$RC
	rm -rf "$dest"
	if ((rc_seen == 0)); then
		fail "exit 0 with a real directory at $dest"
	fi
	assert_stderr_contains "$dest"
	assert_stderr_contains "not a symlink"
	assert_path_absent "$dest/vscode-review"
	# The refusal has to come before anything is touched, so a user with an
	# old copied directory is not left with a half-applied install.
	assert_absent "install-unit"
	assert_absent "systemctl --user"
	pass "$CASE"
}

case_real_directory_uninstall() {
	CASE="a real plugin directory is warned about, not rm -f'd, on uninstall"
	local repo="$WORK/repo-ext" dest="$DEFAULT_HOME/plugins/vscode-review"
	mkdir -p "$dest"
	run_install "$repo" --dry-run --uninstall
	rm -rf "$dest"
	assert_rc_zero
	assert_no_stub_ran
	assert_stderr_contains "not a symlink"
	assert_absent "rm -f $dest"
	# The run carries on: the other profile and the extension are still done.
	assert_contains "env HERMES_HOME=$ASSISTANT_HOME $STUBS/hermes plugins disable vscode-review"
	assert_contains "--uninstall-extension hermes.hermes-review"
	pass "$CASE"
}

case_profile_glob() {
	CASE="a profile name containing * is not expanded against the cwd"
	local repo="$WORK/repo-ext"
	# $WORK/globdir holds a1b and a2b, which 'a*b' would match if the profile
	# loop let the shell glob.
	TEST_CWD="$WORK/globdir"
	run_install "$repo" --dry-run --profiles "default a*b"
	assert_rc_zero
	assert_no_stub_ran
	assert_stderr_contains "profile 'a*b' has no directory"
	assert_stderr_absent "profile 'a1b'"
	assert_stderr_absent "profile 'a2b'"
	pass "$CASE"
}

case_uninstall_without_manifest() {
	CASE="--uninstall with no extension manifest skips the extension"
	local repo="$WORK/repo-noext"
	run_install "$repo" --dry-run --uninstall
	assert_rc_zero
	assert_no_stub_ran
	assert_stderr_contains "cannot tell which extension id to remove"
	assert_absent "--uninstall-extension"
	pass "$CASE"
}

# The only case that really executes the commands, against the throwaway
# machine above: every other case is a dry-run, so no exit status of a stub is
# ever seen, and that is exactly where this bug lived.
case_uninstall_tolerates_unset_failure() {
	CASE="an unset of a key that is not set does not stop the uninstall"
	local repo="$WORK/repo-ext" link="$LIVE_HOME/.hermes/plugins/vscode-review"
	TEST_HOME="$LIVE_HOME"
	TEST_STUBS="$LIVE_STUBS"
	run_install "$repo" --uninstall
	assert_rc_zero
	# The CLI's own message is not swallowed, and the script says what it did
	# with it — without claiming a cause it never checked.
	assert_stderr_contains "Config key not set"
	assert_stderr_contains "exited 1; continuing"
	assert_stderr_absent "already undone"
	# Everything after the failing step still ran.
	assert_contains "plugins disable vscode-review"
	assert_contains "--uninstall-extension hermes.hermes-review"
	assert_contains "$LIVE_HOME/.hermes/plugin-data/vscode-review"
	if [[ -e $link || -L $link ]]; then
		fail "the symlink was left behind: $link"
	fi
	pass "$CASE"
}

# Asserted on the run above: `plugins disable` exits 1 for a plugin that is not
# there, which is exactly the state a second --uninstall is in.
case_uninstall_tolerates_disable_failure() {
	CASE="a disable of a plugin that is not installed does not stop the uninstall"
	assert_stderr_contains "No plugin named"
	# Both tolerated steps, in both profiles: the plugin section's own
	# summary has to count every one of them, not just the last.
	assert_stderr_contains "4 hermes step(s) failed"
	assert_stderr_contains "may still be enabled in config"
	# The steps after it, in the same profile and in the next one, still ran.
	assert_contains "config unset plugins.entries.vscode-review.allow_gateway_injection"
	assert_contains "env HERMES_HOME=$LIVE_HOME/.hermes/profiles/assistant"
	assert_contains "--uninstall-extension hermes.hermes-review"
	pass "$CASE"
}

case_uninstall_failed_stop_is_fatal() {
	CASE="a unit that is active and will not stop stops the uninstall"
	local repo="$WORK/repo-ext"
	TEST_HOME="$STOPFAIL_HOME"
	TEST_STUBS="$STOPFAIL_STUBS"
	run_install "$repo" --uninstall
	if ((RC == 0)); then
		fail "exit 0 after the stop failed"
	fi
	assert_stderr_contains "Job for hermes-review-broker.service failed"
	assert_stderr_absent "continuing"
	# The unit file must not be deleted out from under a running broker, and
	# nothing past the broker section may run.
	assert_absent "rm -f $STOPFAIL_HOME/.config/systemd/user/hermes-review-broker.service"
	assert_absent "plugins disable"
	pass "$CASE"
}

case_uninstall_without_python3() {
	CASE="--uninstall without python3 warns and skips the extension"
	local repo="$WORK/repo-ext"
	TEST_HOME="$NOPY_HOME"
	TEST_STUBS="$NOPY_STUBS"
	TEST_PATH="$NOPY_STUBS"
	run_install "$repo" --dry-run --uninstall --profiles default
	assert_rc_zero
	assert_no_stub_ran
	assert_stderr_contains "python3 not found"
	assert_absent "--uninstall-extension"
	# The rest of the uninstall is unaffected.
	assert_contains "plugins disable vscode-review"
	pass "$CASE"
}

# The other cases build their own manifest; this one runs against the repo's
# real extension/package.json, so the printed package step and the extension id
# are the ones a real install would use.
case_real_extension_manifest() {
	CASE="the real extension manifest drives the package step and the id"
	# --allow-worktree because this repo may itself be checked out as one,
	# and this case is about the manifest, not about where it is.
	run_install "$SRC_ROOT" --dry-run --allow-worktree
	assert_rc_zero
	assert_no_stub_ran
	assert_order \
		"(cd $SRC_ROOT/extension && npm ci)" \
		"(cd $SRC_ROOT/extension && npm run build)" \
		"(cd $SRC_ROOT/extension && npm run package)" \
		"$STUBS/code --install-extension $SRC_ROOT/.vsix/hermes-review.vsix --force"
	# No assert_path_absent on $SRC_ROOT/.vsix: a real package run may have
	# left one there, so its absence is not this dry-run's to claim. The
	# "no stub ran" assertion above is what holds the repo untouched.
	run_install "$SRC_ROOT" --dry-run --uninstall
	assert_rc_zero
	assert_contains "--uninstall-extension hermes.hermes-review"
	pass "$CASE"
}

case_uninstall_unreadable_manifest() {
	CASE="--uninstall with a malformed extension manifest says so and carries on"
	local repo="$WORK/repo-badjson"
	run_install "$repo" --dry-run --uninstall
	assert_rc_zero
	assert_stderr_contains "could not read"
	# The real parse error is shown, not hidden behind our own warning.
	assert_stderr_contains "JSONDecodeError"
	assert_absent "--uninstall-extension"
	pass "$CASE"
}

case_worktree_refused() {
	CASE="an install from a linked git worktree is refused"
	if ((HAVE_GIT == 0)); then
		printf 'skip %s: no git\n' "$CASE"
		return 0
	fi
	run_install "$WT_LINKED" --dry-run
	if ((RC == 0)); then
		fail "exit 0 from a linked worktree at $WT_LINKED"
	fi
	assert_stderr_contains "linked git worktree"
	# It has to say where to run it instead, and how to override.
	assert_stderr_contains "$WT_MAIN"
	assert_stderr_contains "--allow-worktree"
	# Nothing may be previewed, let alone done, after the refusal.
	assert_absent "install-unit"
	assert_absent "plugins enable"
	pass "$CASE"
}

case_worktree_allowed() {
	CASE="--allow-worktree installs from a linked worktree anyway"
	if ((HAVE_GIT == 0)); then
		printf 'skip %s: no git\n' "$CASE"
		return 0
	fi
	run_install "$WT_LINKED" --dry-run --allow-worktree
	assert_rc_zero
	assert_no_stub_ran
	assert_contains "install-unit"
	assert_contains "ln -sfn $WT_LINKED/plugin/vscode-review"
	pass "$CASE"
}

case_canonical_checkout_runs() {
	CASE="the canonical checkout of the same repo is not refused"
	if ((HAVE_GIT == 0)); then
		printf 'skip %s: no git\n' "$CASE"
		return 0
	fi
	run_install "$WT_MAIN" --dry-run
	assert_rc_zero
	assert_no_stub_ran
	assert_stderr_absent "linked git worktree"
	assert_contains "ln -sfn $WT_MAIN/plugin/vscode-review"
	pass "$CASE"
}

case_uninstall_from_worktree_still_works() {
	CASE="--uninstall from a linked worktree is not refused"
	if ((HAVE_GIT == 0)); then
		printf 'skip %s: no git\n' "$CASE"
		return 0
	fi
	# Removing what is in $HOME does not depend on which checkout asks for
	# it, and someone whose canonical checkout is gone still needs this.
	run_install "$WT_LINKED" --dry-run --uninstall
	assert_rc_zero
	assert_stderr_absent "linked git worktree"
	assert_contains "plugins disable vscode-review"
	pass "$CASE"
}

# The Windows CLI cannot read a vsix out of the Linux filesystem: through the
# bash wrapper the install exits 1 doing nothing, and a \\wsl.localhost path
# fails to extract. The vsix has to be copied onto the Windows side first and
# handed over as a Windows path.
case_windows_code_stages_the_vsix() {
	CASE="a Windows VS Code CLI gets the vsix copied to the Windows side"
	local repo="$WORK/repo-ext"
	TEST_CODE="$WIN_CODE_DIR/code"
	TEST_MOUNT_ROOT="$WIN_MOUNT"
	run_install "$repo" --dry-run --profiles default
	assert_rc_zero
	assert_no_stub_ran
	assert_order \
		"(cd $repo/extension && npm run package)" \
		"mkdir -p $WIN_STAGING" \
		"cp -f $repo/.vsix/hermes-review.vsix $WIN_STAGING/hermes-review.vsix" \
		'--install-extension C:\\Users\\fake\\AppData\\Local\\Temp\\hermes-review\\hermes-review.vsix --force'
	# Windows runs code.cmd, not the bash wrapper beside it: the wrapper
	# talks to the WSL remote extension host, which is not where this is
	# being installed.
	assert_contains 'cmd.exe /c call'
	assert_contains 'code.cmd'
	# The Linux path must not reach the CLI in any form.
	assert_absent "--install-extension $repo/.vsix"
	pass "$CASE"
}

case_windows_code_verifies_and_uninstalls() {
	CASE="the Windows CLI is checked for the id, and --uninstall is unchanged"
	local repo="$WORK/repo-ext"
	# Asserted on the run above: the install says it will read the list back.
	assert_contains "--list-extensions"
	assert_contains "hermes.hermes-review"
	TEST_CODE="$WIN_CODE_DIR/code"
	TEST_MOUNT_ROOT="$WIN_MOUNT"
	run_install "$repo" --dry-run --uninstall --profiles default
	assert_rc_zero
	assert_no_stub_ran
	# Removing an extension takes an id, not a path, so nothing is staged.
	assert_contains "--uninstall-extension hermes.hermes-review"
	assert_absent "$WIN_STAGING"
	pass "$CASE"
}

# The real defect: the install step exited 0 having installed nothing. Reading
# the list back is the only thing that can tell those two apart.
case_install_fails_when_the_id_is_not_listed() {
	CASE="an install the CLI does not list afterwards fails loudly"
	local repo="$WORK/repo-verify"
	printf 'someone.else\nanother.one\n' >"$VERIFY_STUBS/listed"
	TEST_HOME="$VERIFY_HOME"
	TEST_STUBS="$VERIFY_STUBS"
	run_install "$repo" --profiles default
	if ((RC == 0)); then
		fail "exit 0 although hermes.hermes-review was never listed"
	fi
	assert_stderr_contains "hermes.hermes-review"
	assert_stderr_contains "--list-extensions"
	# A failed install must not be followed by the "you are done" text.
	assert_absent "Hermes Review: Connect"
	pass "$CASE"
}

case_install_passes_when_the_id_is_listed() {
	CASE="an install the CLI does list afterwards succeeds"
	local repo="$WORK/repo-verify"
	printf 'someone.else\nhermes.hermes-review\n' >"$VERIFY_STUBS/listed"
	TEST_HOME="$VERIFY_HOME"
	TEST_STUBS="$VERIFY_STUBS"
	run_install "$repo" --profiles default
	assert_rc_zero
	assert_contains "hermes.hermes-review"
	assert_contains "Hermes Review: Connect"
	pass "$CASE"
}

case_shellcheck() {
	CASE="shellcheck"
	if ! command -v shellcheck >/dev/null 2>&1 || ! shellcheck --version >/dev/null 2>&1; then
		printf 'skip shellcheck: not available\n'
		return 0
	fi
	if ! shellcheck "$SRC_ROOT/scripts/install.sh" "$SRC_ROOT/scripts/test_install.sh"; then
		fail "shellcheck reported problems"
		return 0
	fi
	pass "$CASE"
}

main() {
	make_fixtures
	make_repo "$WORK/repo-ext" with-extension
	make_repo "$WORK/repo-noext" without-extension
	make_repo "$WORK/repo-badjson" broken-extension
	# The repo the two real install runs use: it needs the broker python the
	# install executes and a vsix file the install can really copy.
	make_repo "$WORK/repo-verify" with-extension
	mkdir -p "$WORK/repo-verify/broker/.venv/bin" "$WORK/repo-verify/.vsix"
	cat >"$WORK/repo-verify/broker/.venv/bin/python" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
	chmod +x "$WORK/repo-verify/broker/.venv/bin/python"
	printf 'not really a zip\n' >"$WORK/repo-verify/.vsix/hermes-review.vsix"

	case_full_install
	case_full_install_touches_nothing
	case_uv_fallback
	case_single_profile
	case_missing_profile
	case_profile_glob
	case_skip_extension
	case_extension_only
	case_extension_only_conflicts
	case_no_extension_dir
	case_real_directory_install
	case_uninstall
	case_real_directory_uninstall
	case_uninstall_without_uv
	case_uninstall_without_manifest
	case_uninstall_unreadable_manifest
	case_uninstall_without_python3
	case_uninstall_tolerates_unset_failure
	case_uninstall_tolerates_disable_failure
	case_uninstall_failed_stop_is_fatal
	case_worktree_refused
	case_worktree_allowed
	case_canonical_checkout_runs
	case_uninstall_from_worktree_still_works
	case_real_extension_manifest
	case_windows_code_stages_the_vsix
	case_windows_code_verifies_and_uninstalls
	case_install_fails_when_the_id_is_not_listed
	case_install_passes_when_the_id_is_listed
	case_shellcheck

	if ((FAILURES > 0)); then
		printf '\n%d failure(s)\n' "$FAILURES" >&2
		return 1
	fi
	printf '\nall tests passed\n'
}

main "$@"
