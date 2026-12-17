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

# A machine that still has the systemd unit earlier versions installed, with
# stubs that succeed and write down how they were called, so the migration
# away from that unit can run for real. Its systemctl refuses `disable` while
# $MIGRATE_STUBS/refuse-disable exists, which is how a unit that will not stop
# is reproduced.
MIGRATE_HOME="$WORK/home-migrate"
MIGRATE_STUBS="$WORK/stubs-migrate"
MIGRATE_UNIT="$MIGRATE_HOME/.config/systemd/user/hermes-review-broker.service"

# A machine with Hermes installed and nothing else: see make_fixtures.
HERMESPY_HOME="$WORK/home-hermespy"
HERMESPY_STUBS="$WORK/stubs-hermespy"
HERMESPY_PYTHON="$WORK/hermes-venv/bin/python"
# A machine whose `hermes` is Hermes's shell launcher: see make_fixtures.
RUNTIME_HOME="$WORK/home-runtime"
RUNTIME_STUBS="$WORK/stubs-runtime"
RUNTIME_PYTHON="$WORK/hermes-store/bin/python3"

# A macOS-like machine: no systemctl anywhere on PATH. Its PATH is this one
# directory of links to the real tools the script needs, because the real
# /usr/bin of a Linux test runner does hold a systemctl.
MAC_HOME="$WORK/home-mac"
MAC_BIN="$WORK/bin-mac"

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

	# The machine with the old unit. Every stub logs its argv to a file in
	# the fake HOME; the unit file itself is written by each case that needs
	# it, because the migration deletes it.
	mkdir -p "$MIGRATE_HOME/.hermes/plugins" "$MIGRATE_HOME/.hermes/plugin-data/vscode-review" "$MIGRATE_STUBS"
	for tool in npm npx code node; do
		write_stub "$MIGRATE_STUBS/$tool"
	done
	cat >"$MIGRATE_STUBS/hermes" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
	cat >"$MIGRATE_STUBS/systemctl" <<'EOF'
#!/usr/bin/env bash
echo "$*" >>"$HOME/systemctl.log"
if [[ -e "$(dirname "$0")/refuse-disable" && " $* " == *" disable "* ]]; then
	echo "Job for hermes-review-broker.service failed" >&2
	exit 1
fi
exit 0
EOF
	chmod +x "$MIGRATE_STUBS/hermes" "$MIGRATE_STUBS/systemctl"
	# The broker's data, which no uninstall may delete.
	: >"$MIGRATE_HOME/.hermes/plugin-data/vscode-review/broker.db"

	# Two loud machines that differ only in their python3: one has aiohttp
	# (it answers the import probe), one does not. Anything else they are
	# asked to do is a failure.
	local flavour
	for flavour in aiohttp noaiohttp; do
		for tool in hermes npm npx systemctl code node; do
			write_stub "$WORK/stubs-$flavour/$tool"
		done
	done
	cat >"$WORK/stubs-aiohttp/python3" <<'EOF'
#!/usr/bin/env bash
if [[ " $* " == *"import aiohttp"* ]]; then exit 0; fi
echo "STUB EXECUTED: $0 $*" >&2
exit 97
EOF
	cat >"$WORK/stubs-noaiohttp/python3" <<'EOF'
#!/usr/bin/env bash
if [[ " $* " == *"import aiohttp"* ]]; then exit 1; fi
echo "STUB EXECUTED: $0 $*" >&2
exit 97
EOF
	chmod +x "$WORK/stubs-aiohttp/python3" "$WORK/stubs-noaiohttp/python3"

	# A machine set up the way the Quick start leaves it: no broker venv and
	# a python3 on PATH without aiohttp, but a `hermes` entry point whose
	# shebang is Hermes's own interpreter, which has aiohttp. That interpreter
	# writes every call down, both the ones it runs as `hermes` (its first
	# argument is then the entry-point script) and the broker's stop.
	mkdir -p "$HERMESPY_HOME/.hermes/plugins" "$HERMESPY_STUBS" "$(dirname "$HERMESPY_PYTHON")"
	cat >"$HERMESPY_PYTHON" <<'EOF'
#!/usr/bin/env bash
if [[ " $* " == *"import aiohttp"* ]]; then exit 0; fi
if [[ ${1:-} == -m ]]; then
	echo "$0 $* PYTHONPATH=${PYTHONPATH:-}" >>"$HOME/calls.log"
	exit 0
fi
shift
echo "hermes $*" >>"$HOME/calls.log"
exit 0
EOF
	printf '#!%s\n# the entry point Hermes installs; its interpreter runs it\n' \
		"$HERMESPY_PYTHON" >"$HERMESPY_STUBS/hermes"
	cp "$WORK/stubs-noaiohttp/python3" "$HERMESPY_STUBS/python3"
	for tool in npm npx systemctl code node; do
		write_stub "$HERMESPY_STUBS/$tool"
	done
	chmod +x "$HERMESPY_PYTHON" "$HERMESPY_STUBS/hermes" "$HERMESPY_STUBS/python3"

	# A machine whose `hermes` is Hermes's own shell launcher: a #!/bin/sh
	# script around a bare interpreter that has no aiohttp of its own (its
	# dependencies are added at start-up), and which prints the command that
	# starts that runtime when asked with --print-runtime-command. The
	# runtime "python" hands the uninstall's rewrite of that command to a
	# real python3, and writes down the command it is finally exec'd with.
	mkdir -p "$RUNTIME_HOME/.hermes/plugins" "$RUNTIME_STUBS" "$(dirname "$RUNTIME_PYTHON")"
	local real_python3
	# The interpreter itself, not a shim (a mise shim on the developer's
	# PATH would not work under the cases' PATH).
	real_python3="$(python3 -c 'import sys; print(sys.executable)')"
	cat >"$RUNTIME_PYTHON" <<EOF
#!/usr/bin/env bash
if [[ " \$* " == *"import aiohttp"* ]]; then exit 1; fi
if ((\$# == 5)); then exec "$real_python3" "\$@"; fi
echo "PORT=\${HERMES_REVIEW_PORT:-} \$*" >>"\$HOME/calls.log"
exit 0
EOF
	cat >"$RUNTIME_STUBS/hermes" <<EOF
#!/bin/sh
# Hermes's launcher; it answers --print-runtime-command.
if [ "\$1" = --print-runtime-command ]; then
	printf '["%s", "-I", "-c", "import runpy; runpy.run_module(%s)", "stop"]\n' \\
		"$RUNTIME_PYTHON" "'hermes_review_broker'"
	exit 0
fi
echo "hermes \$*" >>"\$HOME/calls.log"
exit 0
EOF
	cp "$WORK/stubs-noaiohttp/python3" "$RUNTIME_STUBS/python3"
	for tool in npm npx systemctl code node; do
		write_stub "$RUNTIME_STUBS/$tool"
	done
	chmod +x "$RUNTIME_PYTHON" "$RUNTIME_STUBS/hermes" "$RUNTIME_STUBS/python3"

	# The macOS-like machine: links to the real tools, and no systemctl.
	mkdir -p "$MAC_HOME/.hermes/plugins" "$MAC_BIN"
	for tool in hermes npm npx code node; do
		write_stub "$MAC_BIN/$tool"
	done
	for real in bash dirname basename cat grep tr env python3 git; do
		if command -v "$real" >/dev/null 2>&1; then
			ln -sfn "$(command -v "$real")" "$MAC_BIN/$real"
		fi
	done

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
	# The plugin starts the broker, so the install neither installs a
	# service nor builds a venv for one.
	assert_absent "install-unit"
	assert_absent "uv sync"
	assert_absent "systemctl --user enable"
	assert_absent "systemctl --user restart"
	# A Linux code takes the vsix where it lies: no copy, no cmd.exe.
	assert_absent "cmd.exe"
	assert_absent "hermes-review/hermes-review.vsix"
	assert_contains "Hermes Review: Connect"
	assert_contains "http://127.0.0.1:47913/v1/health"
	pass "$CASE"
}

# Nothing in the script may still call the subcommand the broker no longer
# has, not even on a path no other case reaches.
case_no_install_unit_anywhere() {
	CASE="install.sh never calls install-unit"
	if grep -n 'install-unit' "$SRC_SCRIPT" >"$OUT"; then
		fail "install.sh still mentions install-unit: $(head -3 "$OUT")"
	fi
	pass "$CASE"
}

# The unit earlier versions installed would keep an old broker on the port the
# plugin's broker needs, so install and uninstall both take it out.
case_migration_install_removes_the_old_unit() {
	CASE="install disables and removes an old broker unit"
	local repo="$WORK/repo-stop"
	mkdir -p "$(dirname "$MIGRATE_UNIT")"
	: >"$MIGRATE_UNIT"
	rm -f "$MIGRATE_HOME/systemctl.log"
	TEST_HOME="$MIGRATE_HOME"
	TEST_STUBS="$MIGRATE_STUBS"
	run_install "$repo" --profiles default --skip-extension
	assert_rc_zero
	assert_order \
		"systemctl --user disable --now hermes-review-broker.service" \
		"rm -f $MIGRATE_UNIT" \
		"systemctl --user daemon-reload" \
		"plugins enable vscode-review"
	if [[ -e $MIGRATE_UNIT ]]; then
		fail "the old unit file is still there: $MIGRATE_UNIT"
	fi
	if ! grep -qx -- "--user disable --now hermes-review-broker.service" "$MIGRATE_HOME/systemctl.log"; then
		fail "systemctl was not asked to disable the unit: $(cat "$MIGRATE_HOME/systemctl.log" 2>/dev/null)"
	fi
	if ! grep -qx -- "--user daemon-reload" "$MIGRATE_HOME/systemctl.log"; then
		fail "systemctl was not asked to daemon-reload"
	fi
	# No drop-in: nothing about one, and nothing else removed.
	assert_stderr_absent "drop-in"
	assert_absent "rm -rf"
	pass "$CASE"
}

# The old README moved the port and the data directory with
# `systemctl --user edit`, which writes a drop-in beside the unit. The broker
# the plugin starts never reads it, so those settings are lost: the
# migration says which ones, and removes the drop-in with the unit.
case_migration_reports_and_removes_the_drop_in() {
	CASE="an old unit's drop-in is reported and removed with the unit"
	local repo="$WORK/repo-stop" dropin="$MIGRATE_UNIT.d"
	mkdir -p "$dropin"
	: >"$MIGRATE_UNIT"
	printf '[Service]\nEnvironment=HERMES_REVIEW_PORT=49000\n' >"$dropin/override.conf"
	TEST_HOME="$MIGRATE_HOME"
	TEST_STUBS="$MIGRATE_STUBS"
	run_install "$repo" --uninstall --profiles default --skip-extension
	assert_rc_zero
	assert_stderr_contains "$dropin"
	assert_stderr_contains "Environment=HERMES_REVIEW_PORT=49000"
	assert_stderr_contains "Moving the port or the data directory"
	assert_order \
		"systemctl --user disable --now hermes-review-broker.service" \
		"rm -f $MIGRATE_UNIT" \
		"rm -rf $dropin" \
		"systemctl --user daemon-reload"
	if [[ -e $dropin ]]; then
		fail "the drop-in directory is still there: $dropin"
	fi
	# A drop-in left behind by an earlier migration, with the unit file
	# already gone, is reported and removed all the same.
	mkdir -p "$dropin"
	printf '[Service]\nEnvironment=HERMES_REVIEW_HOME=/srv/review\nRestart=always\n' >"$dropin/override.conf"
	TEST_HOME="$MIGRATE_HOME"
	TEST_STUBS="$MIGRATE_STUBS"
	run_install "$repo" --uninstall --profiles default --skip-extension
	assert_rc_zero
	assert_stderr_contains "Environment=HERMES_REVIEW_HOME=/srv/review"
	assert_contains "rm -rf $dropin"
	if [[ -e $dropin ]]; then
		fail "the leftover drop-in directory is still there: $dropin"
	fi
	rm -rf "$dropin" "$MIGRATE_UNIT"
	pass "$CASE"
}

case_migration_uninstall_removes_the_old_unit() {
	CASE="uninstall disables and removes an old broker unit"
	local repo="$WORK/repo-stop"
	mkdir -p "$(dirname "$MIGRATE_UNIT")"
	: >"$MIGRATE_UNIT"
	TEST_HOME="$MIGRATE_HOME"
	TEST_STUBS="$MIGRATE_STUBS"
	run_install "$repo" --dry-run --uninstall --profiles default --skip-extension
	assert_rc_zero
	assert_order \
		"systemctl --user disable --now hermes-review-broker.service" \
		"rm -f $MIGRATE_UNIT" \
		"systemctl --user daemon-reload" \
		"plugins disable vscode-review"
	rm -f "$MIGRATE_UNIT"
	pass "$CASE"
}

case_migration_absent_is_a_no_op() {
	CASE="no old unit: install and uninstall leave systemd alone"
	local repo="$WORK/repo-ext" flags
	# The ordinary fake machine has no unit file, and its systemctl is a
	# loud stub, so any call at all would also fail assert_no_stub_ran.
	for flags in "" "--uninstall"; do
		# shellcheck disable=SC2086 # empty or one flag, split on purpose
		run_install "$repo" --dry-run $flags
		assert_rc_zero
		assert_no_stub_ran
		assert_absent "systemctl"
		assert_contains "no old hermes-review-broker.service"
	done
	pass "$CASE"
}

# Warn-only: a unit that will not stop must not abort the install or the
# uninstall, and its file stays so it can still be stopped by hand.
case_migration_refused_stop_only_warns() {
	CASE="an old unit that will not stop is warned about and kept"
	local repo="$WORK/repo-stop"
	mkdir -p "$(dirname "$MIGRATE_UNIT")"
	: >"$MIGRATE_UNIT"
	: >"$MIGRATE_STUBS/refuse-disable"
	TEST_HOME="$MIGRATE_HOME"
	TEST_STUBS="$MIGRATE_STUBS"
	run_install "$repo" --uninstall --profiles default --skip-extension
	rm -f "$MIGRATE_STUBS/refuse-disable"
	assert_rc_zero
	assert_stderr_contains "Job for hermes-review-broker.service failed"
	assert_stderr_contains "systemctl --user disable --now hermes-review-broker.service"
	assert_absent "rm -f $MIGRATE_UNIT"
	if [[ ! -e $MIGRATE_UNIT ]]; then
		fail "the unit file of a unit that did not stop was deleted"
	fi
	# Everything after it still ran.
	assert_contains "plugins disable vscode-review"
	rm -f "$MIGRATE_UNIT"
	pass "$CASE"
}

# The broker the plugin started is stopped through its own CLI, with the
# plugin directory on PYTHONPATH, and its data stays.
case_uninstall_stops_the_broker() {
	CASE="uninstall stops a running broker and keeps its data"
	local repo="$WORK/repo-stop"
	rm -f "$MIGRATE_HOME/stop.log"
	TEST_HOME="$MIGRATE_HOME"
	TEST_STUBS="$MIGRATE_STUBS"
	run_install "$repo" --uninstall --profiles default --skip-extension
	assert_rc_zero
	# The plugin goes first: a stop before it would leave a loaded plugin
	# free to start the broker again.
	assert_order \
		"plugins disable vscode-review" \
		"rm -f $MIGRATE_HOME/.hermes/plugins/vscode-review" \
		"env PYTHONPATH=$repo/plugin/vscode-review HERMES_REVIEW_HOME=$MIGRATE_HOME/.hermes/plugin-data/vscode-review HERMES_REVIEW_PORT=47913 $repo/broker/.venv/bin/python -m hermes_review_broker stop"
	# A Hermes that is still running keeps the plugin in memory until it is
	# restarted, so the closing words say to restart it.
	assert_contains "hermes gateway restart"
	assert_contains "desktop app"
	if ! grep -qx -- "-m hermes_review_broker stop PYTHONPATH=$repo/plugin/vscode-review" "$MIGRATE_HOME/stop.log"; then
		fail "the broker's stop command did not run: $(cat "$MIGRATE_HOME/stop.log" 2>/dev/null)"
	fi
	if [[ ! -e $MIGRATE_HOME/.hermes/plugin-data/vscode-review/broker.db ]]; then
		fail "the uninstall deleted the broker's data"
	fi
	pass "$CASE"
}

# Without the broker project's venv, any python3 that has aiohttp will do.
case_uninstall_stops_the_broker_with_python3() {
	CASE="uninstall without the broker venv stops it with a python3 that has aiohttp"
	local repo="$WORK/repo-ext"
	TEST_HOME="$MIGRATE_HOME"
	TEST_STUBS="$WORK/stubs-aiohttp"
	run_install "$repo" --dry-run --uninstall --profiles default --skip-extension
	assert_rc_zero
	assert_no_stub_ran
	assert_contains "HERMES_REVIEW_PORT=47913 $WORK/stubs-aiohttp/python3 -m hermes_review_broker stop"
	pass "$CASE"
}

# The Quick start never builds the broker venv, so on an ordinary machine the
# Python that can run the stop is the one Hermes itself runs on: the
# interpreter in the `hermes` entry point's shebang. It comes before a
# python3 on PATH, which here has no aiohttp.
case_uninstall_stops_the_broker_with_hermes_python() {
	CASE="uninstall without the broker venv stops it with Hermes's own python"
	local repo="$WORK/repo-ext"
	rm -f "$HERMESPY_HOME/calls.log"
	TEST_HOME="$HERMESPY_HOME"
	TEST_STUBS="$HERMESPY_STUBS"
	run_install "$repo" --uninstall --profiles default --skip-extension
	assert_rc_zero
	assert_no_stub_ran
	assert_stderr_absent "cannot stop a running broker"
	assert_contains "HERMES_REVIEW_PORT=47913 $HERMESPY_PYTHON -m hermes_review_broker stop"
	if ! grep -qx -- "$HERMESPY_PYTHON -m hermes_review_broker stop PYTHONPATH=$repo/plugin/vscode-review" \
		"$HERMESPY_HOME/calls.log" 2>/dev/null; then
		fail "Hermes's python did not run the broker's stop: $(cat "$HERMESPY_HOME/calls.log" 2>/dev/null)"
	fi
	# What actually ran, in the order it ran: the disable, then the stop.
	local disabled stopped
	disabled="$(grep -n -m1 -- "^hermes plugins disable vscode-review" "$HERMESPY_HOME/calls.log" | cut -d: -f1 || true)"
	stopped="$(grep -n -m1 -- "-m hermes_review_broker stop" "$HERMESPY_HOME/calls.log" | cut -d: -f1 || true)"
	if [[ -z $disabled || -z $stopped ]] || ((stopped < disabled)); then
		fail "the stop did not run after the disable: $(cat "$HERMESPY_HOME/calls.log" 2>/dev/null)"
	fi
	pass "$CASE"
}

# Hermes's own shell launcher names no python on its #! line, and its bare
# interpreter has no aiohttp until Hermes's start-up adds its dependencies.
# The launcher says how it starts that runtime, and the uninstall runs the
# broker's stop in it, with the plugin directory on sys.path.
case_uninstall_stops_the_broker_through_the_hermes_runtime() {
	CASE="uninstall stops the broker through Hermes's runtime command"
	local repo="$WORK/repo-ext"
	rm -f "$RUNTIME_HOME/calls.log"
	TEST_HOME="$RUNTIME_HOME"
	TEST_STUBS="$RUNTIME_STUBS"
	run_install "$repo" --uninstall --profiles default --skip-extension
	assert_rc_zero
	assert_no_stub_ran
	assert_stderr_absent "cannot stop a running broker"
	assert_contains "--print-runtime-command"
	assert_stderr_absent "continuing (its own message"
	local want="PORT=47913 -I -c import sys; sys.path.insert(0, '$repo/plugin/vscode-review'); import runpy; runpy.run_module('hermes_review_broker') stop"
	if ! grep -qxF -- "$want" "$RUNTIME_HOME/calls.log" 2>/dev/null; then
		fail "the stop did not run in Hermes's runtime: $(cat "$RUNTIME_HOME/calls.log" 2>/dev/null)"
	fi
	pass "$CASE"
}

# A `hermes` whose shebang names an interpreter without aiohttp (or an env
# lookup) is passed over: the stop needs aiohttp, not just a python.
case_uninstall_skips_a_hermes_python_without_aiohttp() {
	CASE="a hermes shebang python without aiohttp is not used for the stop"
	local repo="$WORK/repo-ext" stubs="$WORK/stubs-hermespy-noaiohttp"
	mkdir -p "$stubs"
	cp "$HERMESPY_STUBS"/* "$stubs/"
	printf '#!%s\n' "$WORK/stubs-noaiohttp/python3" >"$stubs/hermes"
	TEST_HOME="$HERMESPY_HOME"
	TEST_STUBS="$stubs"
	run_install "$repo" --dry-run --uninstall --profiles default --skip-extension
	assert_rc_zero
	assert_no_stub_ran
	assert_stderr_contains "cannot stop a running broker"
	assert_absent "hermes_review_broker stop"
	pass "$CASE"
}

case_uninstall_without_aiohttp_warns() {
	CASE="uninstall with no python that has aiohttp says it cannot stop the broker"
	local repo="$WORK/repo-ext"
	TEST_STUBS="$WORK/stubs-noaiohttp"
	run_install "$repo" --dry-run --uninstall --profiles default --skip-extension
	assert_rc_zero
	assert_no_stub_ran
	assert_stderr_contains "cannot stop a running broker"
	assert_absent "hermes_review_broker stop"
	assert_contains "plugins disable vscode-review"
	pass "$CASE"
}

# macOS has no systemd: the old-unit step is skipped with a note, and nothing
# else changes.
case_macos_without_systemctl() {
	CASE="a PATH without systemctl skips the systemd step with a note"
	local repo="$WORK/repo-ext" flags
	for flags in "" "--uninstall"; do
		TEST_HOME="$MAC_HOME"
		TEST_STUBS="$MAC_BIN"
		TEST_PATH="$MAC_BIN"
		# shellcheck disable=SC2086 # empty or one flag, split on purpose
		run_install "$repo" --dry-run --profiles default $flags
		assert_rc_zero
		assert_no_stub_ran
		assert_contains "systemctl not found"
		assert_absent "+ systemctl"
		assert_contains "plugins"
	done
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
	assert_contains "plugins enable vscode-review"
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
	# The repo the migration and stop cases use: its broker venv python only
	# writes down how it was called, so a real uninstall can run it.
	make_repo "$WORK/repo-stop" without-extension
	mkdir -p "$WORK/repo-stop/broker/.venv/bin"
	cat >"$WORK/repo-stop/broker/.venv/bin/python" <<'EOF'
#!/usr/bin/env bash
echo "$* PYTHONPATH=${PYTHONPATH:-}" >>"$HOME/stop.log"
exit 0
EOF
	chmod +x "$WORK/repo-stop/broker/.venv/bin/python"

	case_full_install
	case_full_install_touches_nothing
	case_no_install_unit_anywhere
	case_migration_install_removes_the_old_unit
	case_migration_uninstall_removes_the_old_unit
	case_migration_absent_is_a_no_op
	case_migration_refused_stop_only_warns
	case_migration_reports_and_removes_the_drop_in
	case_uninstall_stops_the_broker
	case_uninstall_stops_the_broker_with_python3
	case_uninstall_stops_the_broker_with_hermes_python
	case_uninstall_skips_a_hermes_python_without_aiohttp
	case_uninstall_stops_the_broker_through_the_hermes_runtime
	case_uninstall_without_aiohttp_warns
	case_macos_without_systemctl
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
