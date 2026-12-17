#!/usr/bin/env bash
# Install (or remove) the VS Code review stack: the Hermes plugin (one
# symlink per profile) and the VS Code extension. The review broker is not
# installed: the plugin starts it on its own. What this script does about the
# broker is take out the systemd unit earlier versions installed, and, on
# uninstall, stop the broker the plugin started.
#
# Nothing here is clever: every mutating command goes through run(), which
# prints it prefixed "+ " and, under --dry-run, prints it instead of running
# it. So --dry-run is the honest preview of a real run, not a second code path.
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"

DRY_RUN=0
UNINSTALL=0
SKIP_EXTENSION=0
EXTENSION_ONLY=0
ALLOW_WORKTREE=0
PROFILES="${HERMES_REVIEW_PROFILES:-default assistant}"

PLUGIN_ID="vscode-review"
# The systemd user unit earlier versions installed; only ever removed now.
UNIT_NAME="hermes-review-broker.service"
UNIT_FILE="$HOME/.config/systemd/user/$UNIT_NAME"
BROKER_HOME="${HERMES_REVIEW_HOME:-$HOME/.hermes/plugin-data/vscode-review}"
BROKER_PORT="${HERMES_REVIEW_PORT:-47913}"
# The broker project's dev venv, if there is one: the uninstall prefers it
# for running the broker's own stop command.
BROKER_PYTHON="$REPO_ROOT/broker/.venv/bin/python"
# Written by the extension's "package" script, at the repo root — outside the
# directory vsce packages.
VSIX_REL=".vsix/hermes-review.vsix"
# Where WSL mounts the Windows drives. Only the tests override it: they need a
# fake drive they are allowed to write to, and the real /mnt/c is not that.
MOUNT_ROOT="${HERMES_REVIEW_MOUNT_ROOT:-/mnt}"
# A Windows VS Code's launcher seen from WSL: per-user installs, then a
# machine-wide one. Unmatched patterns stay literal and fail the -x test.
WINDOWS_CODE_GLOBS=(
	"$MOUNT_ROOT"/c/Users/*/AppData/Local/Programs/"Microsoft VS Code"/bin/code
	"$MOUNT_ROOT/c/Program Files/Microsoft VS Code/bin/code"
)

HERMES_BIN=""
CODE_BIN=""

usage() {
	cat <<'EOF'
usage: scripts/install.sh [--dry-run] [--profiles "default assistant"]
                          [--skip-extension | --extension-only] [--uninstall]

  --dry-run          print every command that would run, prefixed "+ ",
                     and change nothing
  --profiles LIST    space-separated Hermes profiles to install the plugin
                     into (default: "default assistant"). --profiles=LIST
                     works too, and HERMES_REVIEW_PROFILES sets the default.
  --skip-extension   do not build or install the VS Code extension
  --extension-only   only rebuild and reinstall the VS Code extension (the
                     development loop; the plugin is left alone)
  --allow-worktree   install from a linked git worktree anyway (see below)
  --uninstall        reverse every step and stop the running broker (its
                     data directory is kept)
  -h, --help         this text

The review broker is not installed by this script: the Hermes plugin starts
it on 127.0.0.1 the first time it needs it. Both install and uninstall remove
the hermes-review-broker.service systemd user unit earlier versions
installed, if it is there (skipped where there is no systemctl, e.g. macOS).

environment:
  HERMES_REVIEW_PROFILES  default profile list, overridden by --profiles
  HERMES_REVIEW_HOME      broker data directory the uninstall's stop uses
                          (default ~/.hermes/plugin-data/vscode-review)
  HERMES_REVIEW_PORT      broker port the uninstall stops and the next steps
                          print (default 47913)
  CODE                    path to the VS Code CLI

  HERMES_REVIEW_HOME and HERMES_REVIEW_PORT change only what this script
  looks at. The broker the plugin starts reads them from the environment of
  the Hermes process that starts it.

  Every profile's plugin symlink is an absolute path into the checkout this
  script is run from, so an install from a linked git worktree breaks the
  moment that worktree goes. Installing from one is refused unless
  --allow-worktree says you meant it; an uninstall is not, because it only
  removes what is under your home directory.
EOF
}

warn() { printf 'warning: %s\n' "$*" >&2; }

die() {
	printf 'error: %s\n' "$*" >&2
	exit 1
}

# A missing tool is fatal for a real run and only a warning for a preview:
# --dry-run is meant to be runnable on a machine that has nothing installed.
missing_tool() {
	if ((DRY_RUN)); then
		warn "$1 — dry-run continues with a placeholder"
	else
		die "$1"
	fi
}

note() { printf '  %s\n' "$*"; }

# The single gate every mutating command goes through. run_in() is the same
# thing in a directory: the printed line becomes "(cd DIR && CMD)".
RUN_CWD=""

run() {
	local display dir="$RUN_CWD"
	RUN_CWD=""
	display="$(printf '%q ' "$@")"
	display="${display% }"
	if [[ -n $dir ]]; then
		display="(cd ${dir} && ${display})"
	fi
	printf '+ %s\n' "$display"
	if ((DRY_RUN)); then
		return 0
	fi
	if [[ -n $dir ]]; then
		(cd "$dir" && "$@")
	else
		"$@"
	fi
}

run_in() {
	local dir="$1"
	shift
	RUN_CWD="$dir"
	run "$@"
}

# A few steps undo a state that may already be absent, and the tools say so
# with a non-zero exit: `hermes plugins disable` exits 1 for a plugin that is
# not there, `hermes config unset` exits 1 for a key that is not set,
# `systemctl --user disable` exits 1 for a unit that was never installed.
# Under set -e an ordinary run() there would stop the uninstall half-way, with
# the symlinks still in place and a re-run dying at the same step. These
# report and carry on; every other command still goes through run() and is
# still fatal.
#
# The warning says only what it knows — the exit status — because nothing here
# checks why the command failed; the command's own stderr is untouched and is
# printed immediately above this line, so the reason is already on screen.
# A section that tolerates failures still has to say so once at the end, or
# an uninstall that undid nothing looks exactly like one that worked.
TOLERATED=0

run_tolerant() {
	local rc=0
	run "$@" || rc=$?
	if ((rc != 0)); then
		TOLERATED=$((TOLERATED + 1))
		warn "exited $rc; continuing (its own message, if any, is above): $*"
	fi
	return 0
}

# A commentary line in the same "+ " stream, for the waits and the skips that
# are not commands but do belong in the transcript.
run_note() { printf '+ # %s\n' "$*"; }

parse_args() {
	while (($# > 0)); do
		case "$1" in
		--dry-run) DRY_RUN=1 ;;
		--skip-extension) SKIP_EXTENSION=1 ;;
		--extension-only) EXTENSION_ONLY=1 ;;
		--uninstall) UNINSTALL=1 ;;
		--profiles)
			(($# >= 2)) || die "--profiles needs a value"
			PROFILES="$2"
			shift
			;;
		--profiles=*) PROFILES="${1#--profiles=}" ;;
		--allow-worktree) ALLOW_WORKTREE=1 ;;
		-h | --help)
			usage
			exit 0
			;;
		*) die "unknown argument: $1" ;;
		esac
		shift
	done
	[[ -n ${PROFILES// /} ]] || die "--profiles is empty"
	if ((EXTENSION_ONLY && SKIP_EXTENSION)); then
		die "--extension-only cannot be combined with --skip-extension"
	fi
	if ((EXTENSION_ONLY && UNINSTALL)); then
		die "--extension-only cannot be combined with --uninstall"
	fi
}

# --- tool resolution -------------------------------------------------------

resolve_hermes() {
	local found
	found="$(command -v hermes 2>/dev/null || true)"
	if [[ -n $found ]]; then
		HERMES_BIN="$found"
		return 0
	fi
	HERMES_BIN="hermes"
	missing_tool "hermes not found on PATH"
}

resolve_code() {
	if [[ -n ${CODE:-} && -x ${CODE:-} ]]; then
		CODE_BIN="$CODE"
		return 0
	fi
	if [[ -n ${CODE:-} ]]; then
		warn "CODE is set but not executable: $CODE"
	fi
	# The Windows install comes before PATH: in a Remote-WSL terminal, `code`
	# on PATH is the remote shim, which installs into WSL, not Windows.
	local candidate
	for candidate in "${WINDOWS_CODE_GLOBS[@]}"; do
		if [[ -x $candidate ]]; then
			CODE_BIN="$candidate"
			return 0
		fi
	done
	local found
	found="$(command -v code 2>/dev/null || true)"
	if [[ -n $found ]]; then
		CODE_BIN="$found"
		return 0
	fi
	CODE_BIN="code"
	missing_tool "no VS Code CLI found (set CODE=/path/to/code)"
}

# Tools are resolved by the step that needs them, not up front: a step
# that is skipped must not fail for want of a tool it never runs.
need_hermes() {
	[[ -n $HERMES_BIN ]] && return 0
	resolve_hermes
	note "hermes: $HERMES_BIN"
}

need_code() {
	[[ -n $CODE_BIN ]] && return 0
	resolve_code
	note "code:   $CODE_BIN"
}

# --- profiles --------------------------------------------------------------

profile_home() {
	if [[ $1 == default ]]; then
		printf '%s\n' "$HOME/.hermes"
	else
		printf '%s\n' "$HOME/.hermes/profiles/$1"
	fi
}

# A plugin directory that is a real directory, not our symlink, is someone's
# earlier manual install. Linking into it would nest; removing it would throw
# away files we did not put there. Both callers refuse to touch it.
is_foreign_dir() { [[ -d $1 && ! -L $1 ]]; }

# --- install ---------------------------------------------------------------

# Everything this script installs points back at $REPO_ROOT by absolute
# path: each profile's plugin is a symlink to "$REPO_ROOT/plugin/vscode-review",
# and the broker the plugin starts is the copy inside that directory. A linked
# worktree is a directory that exists to be removed, and the day it is, the
# plugin stops loading in every profile and the broker stops starting —
# quietly, because both are written to skip rather than raise. So an install
# from one has to be asked for.
#
# `git rev-parse --git-dir` and `--git-common-dir` are the same directory in
# a canonical checkout and differ in a linked worktree. A directory that is
# no repository at all (a tarball, a copy) is not our business.
refuse_linked_worktree() {
	((ALLOW_WORKTREE)) && return 0
	command -v git >/dev/null 2>&1 || return 0
	local gitdir common canonical
	gitdir="$(cd "$REPO_ROOT" && git rev-parse --absolute-git-dir 2>/dev/null)" || return 0
	common="$(cd "$REPO_ROOT" && git rev-parse --git-common-dir 2>/dev/null)" || return 0
	common="$(cd "$REPO_ROOT" && cd "$common" && pwd)" || return 0
	[[ $gitdir == "$common" ]] && return 0
	canonical="${common%/.git}"
	die "$REPO_ROOT is a linked git worktree.
  Every profile's plugin symlink (and the broker the plugin starts from it)
  would be absolute paths into it, and they break — silently — the moment it is removed.
  Run this from the canonical checkout instead: $canonical
  Or pass --allow-worktree if you really mean to pin the install here."
}

# Pure inspection, run before the first mutating step: a refusal over one
# profile must not leave the earlier profiles linked.
preflight_plugin_dirs() {
	local profile home dest profiles
	read -ra profiles <<<"$PROFILES"
	for profile in "${profiles[@]}"; do
		home="$(profile_home "$profile")"
		[[ -d $home ]] || continue
		dest="$home/plugins/$PLUGIN_ID"
		if is_foreign_dir "$dest"; then
			die "$dest is a real directory, not a symlink — an earlier manual install. Move or delete it, then run this again."
		fi
	done
}

# Earlier versions ran the broker as this systemd user unit. The plugin now
# starts the broker itself, and an old unit left running would hold the port
# with a broker that predates the health check the plugin relies on, so the
# plugin could neither use it nor replace it. Install and uninstall both take
# it out.
#
# Warn-only, because the unit is leftover state, not something this install
# needs: every step is tolerated. The one thing that is not done after a
# failure is deleting the unit file, since a unit that did not stop is still
# serving and its file is the only handle left to stop it by.
#
# The old unit's drop-in directory (what `systemctl --user edit` writes, and
# how the old README moved the port and the data directory) goes with it. The
# broker the plugin starts never reads it, so whatever it set is lost; the
# drop-in's Environment= lines are printed first, so that is not silent. A
# drop-in an earlier migration left behind, with the unit already gone, is
# handled the same way.
remove_old_unit() {
	printf '\n== old broker service ==\n'
	if ! command -v systemctl >/dev/null 2>&1; then
		run_note "systemctl not found (no systemd here, e.g. macOS); nothing to migrate"
		return 0
	fi
	local dropin="$UNIT_FILE.d" have_unit=0 have_dropin=0
	[[ -e $UNIT_FILE || -L $UNIT_FILE ]] && have_unit=1
	[[ -d $dropin ]] && have_dropin=1
	if ((!have_unit && !have_dropin)); then
		run_note "no old $UNIT_NAME at $UNIT_FILE; nothing to migrate"
		return 0
	fi
	if ((!have_unit)); then
		run_note "no old $UNIT_NAME at $UNIT_FILE, but its drop-in is still there"
	fi
	if ((have_unit)); then
		local before="$TOLERATED"
		run_tolerant systemctl --user disable --now "$UNIT_NAME"
		if ((TOLERATED > before)); then
			warn "$UNIT_NAME did not stop; $UNIT_FILE is left in place. Stop it by hand: systemctl --user disable --now $UNIT_NAME"
			return 0
		fi
	fi
	if ((have_dropin)); then
		report_old_dropin "$dropin"
	fi
	if ((have_unit)); then
		run_tolerant rm -f "$UNIT_FILE"
	fi
	if ((have_dropin)); then
		run_tolerant rm -rf "$dropin"
	fi
	run_tolerant systemctl --user daemon-reload
}

# Warns about an old unit's drop-in and every Environment= line it set.
report_old_dropin() {
	local dropin="$1" conf line settings=""
	for conf in "$dropin"/*.conf; do
		[[ -f $conf ]] || continue
		while IFS= read -r line || [[ -n $line ]]; do
			line="${line%$'\r'}"
			line="${line#"${line%%[![:space:]]*}"}"
			if [[ $line == Environment=* ]]; then
				settings+="    $line"$'\n'
			fi
		done <"$conf"
	done
	if [[ -z $settings ]]; then
		settings=$'    (no Environment= lines)\n'
	fi
	warn "the old unit's drop-in $dropin is removed with it. The broker the plugin starts does not read it, so these settings no longer apply:
${settings}  To keep them, set them where the plugin starts the broker: see \"Moving the port or the data directory\" under Configuration in the README."
}

install_plugin() {
	printf '\n== plugin ==\n'
	need_hermes
	local profile home dest profiles
	# Splitting PROFILES is the point; read -ra splits on whitespace without
	# letting a name like "a*b" glob the current directory.
	read -ra profiles <<<"$PROFILES"
	for profile in "${profiles[@]}"; do
		home="$(profile_home "$profile")"
		if [[ ! -d $home ]]; then
			warn "profile '$profile' has no directory at $home; skipped"
			continue
		fi
		dest="$home/plugins/$PLUGIN_ID"
		if is_foreign_dir "$dest"; then
			die "$dest is a real directory, not a symlink — an earlier manual install. Move or delete it, then run this again."
		fi
		printf -- '-- profile %s (%s)\n' "$profile" "$home"
		run mkdir -p "$home/plugins"
		run ln -sfn "$REPO_ROOT/plugin/$PLUGIN_ID" "$dest"
		run env "HERMES_HOME=$home" "$HERMES_BIN" plugins enable "$PLUGIN_ID"
		# Without this, inject_message is refused and idle-session deliveries
		# never reach the model.
		run env "HERMES_HOME=$home" "$HERMES_BIN" config set \
			"plugins.entries.$PLUGIN_ID.allow_gateway_injection" true
	done
}

extension_dir() { printf '%s\n' "$REPO_ROOT/extension"; }

# "publisher.name" from the extension manifest, or a warning and a non-zero
# exit. Both the install (to check what it installed) and the uninstall (to
# say what to remove) need it. json_string_field is defined further down, in
# the uninstall section; bash resolves functions when they are called.
extension_id() {
	local manifest publisher name
	manifest="$(extension_dir)/package.json"
	# Not warned about here: each caller knows why it wanted the id.
	[[ -f $manifest ]] || return 1
	if ! command -v python3 >/dev/null 2>&1; then
		warn "python3 not found; cannot read the extension id out of $manifest"
		return 1
	fi
	if ! publisher="$(json_string_field publisher "$manifest")" ||
		! name="$(json_string_field name "$manifest")"; then
		warn "could not read $manifest (see the error above)"
		return 1
	fi
	if [[ -z $publisher || -z $name ]]; then
		warn "$manifest has no publisher/name pair"
		return 1
	fi
	printf '%s.%s\n' "$publisher" "$name"
}

# --- the VS Code CLI on the other side of /mnt ------------------------------
#
# On WSL, CODE may be the Windows VS Code CLI reached through /mnt/<drive>/.
# Two things about it are not interchangeable with a Linux one, and both were
# found the hard way on a real install:
#
#   1. It cannot read a vsix out of the Linux filesystem. Through the bash
#      wrapper the install exits 1 printing nothing; through code.cmd with a
#      \\wsl.localhost path it fails with "Failed Installing Extensions:
#      code: 'Extract'". The vsix has to be copied onto a Windows drive and
#      handed over as a Windows path.
#   2. The bash wrapper beside code.cmd does not drive the Windows extension
#      host at all — it talks to the WSL remote one, whose extension list on
#      this machine is empty even with the extension installed in Windows. So
#      the wrapper would both install into the wrong place and then "verify"
#      against the wrong list. Windows work goes through code.cmd under
#      cmd.exe, install and verification alike.
is_windows_code() { [[ $CODE_BIN == "$MOUNT_ROOT"/?/* ]]; }

# /mnt/c/Users/x -> C:\Users\x. wslpath does this too but is not always on
# PATH, and for a path we built ourselves under $MOUNT_ROOT the mapping is
# exactly this.
to_windows_path() {
	local rest="${1#"$MOUNT_ROOT"/}" drive
	drive="${rest%%/*}"
	rest="${rest#"$drive"}"
	printf '%s:%s\n' "${drive^^}" "${rest//\//\\}"
}

# Windows runs the .cmd, not the extensionless bash wrapper beside it.
windows_cli() {
	if [[ -f ${CODE_BIN}.cmd ]]; then
		printf '%s\n' "${CODE_BIN}.cmd"
	else
		printf '%s\n' "$CODE_BIN"
	fi
}

# A directory on the Windows side to copy the vsix into. The CLI's own path
# gives it away without running anything — ...\Users\<user>\AppData\Local\...
# — which also means a --dry-run can print the real destination on a machine
# where cmd.exe is not reachable. cmd.exe is the fallback for a VS Code
# installed somewhere else, e.g. under Program Files.
windows_staging_dir() {
	local base="" win
	if [[ $CODE_BIN =~ ^("$MOUNT_ROOT"/[A-Za-z]/[Uu]sers/[^/]+)/ ]]; then
		base="${BASH_REMATCH[1]}/AppData/Local/Temp"
	elif command -v cmd.exe >/dev/null 2>&1 && command -v wslpath >/dev/null 2>&1; then
		# cmd.exe warns about a UNC cwd and falls back to C:\Windows, which
		# is harmless for an echo; / is the shortest cwd that provokes it.
		win="$(cd / && cmd.exe /c 'echo %TEMP%' 2>/dev/null | tr -d '\r\n')" || win=""
		if [[ -n $win && $win != *%* ]]; then
			base="$(wslpath -u "$win" 2>/dev/null)" || base=""
		fi
	fi
	[[ -n $base ]] || return 1
	printf '%s\n' "$base/hermes-review"
}

# Copies the vsix to the Windows side and installs it from there.
install_extension_windows() {
	local staging vsix_name
	if ! staging="$(windows_staging_dir)"; then
		die "cannot work out a Windows temp directory for $CODE_BIN.
  The vsix has to be copied onto a Windows drive before VS Code can extract it.
  Point CODE at a Linux code, or make cmd.exe and wslpath reachable."
	fi
	vsix_name="$(basename "$VSIX_REL")"
	run mkdir -p "$staging"
	run cp -f "$REPO_ROOT/$VSIX_REL" "$staging/$vsix_name"
	# cmd.exe refuses a UNC working directory, and every path it is handed
	# here is a Windows one, so it runs from the staging directory itself.
	run_in "$staging" cmd.exe /c call "$(to_windows_path "$(windows_cli)")" \
		--install-extension "$(to_windows_path "$staging/$vsix_name")" --force
}

# The extension list, indented for the error message, or a word saying there
# was none — an empty list is the exact symptom this is reporting, so "" must
# not read as "the message ran out".
indented_or_nothing() {
	local line
	if [[ -z $1 ]]; then
		printf '    (nothing)\n'
		return 0
	fi
	while IFS= read -r line; do
		printf '    %s\n' "$line"
	done <<<"$1"
}

# The whole point of the exercise: an install that installed nothing exited 0
# and said "successfully" nowhere. The only thing that can tell a real install
# from that is asking the CLI what it has, through the same channel the
# install used.
verify_extension_installed() {
	local id="$1" listed=""
	if ((DRY_RUN)); then
		run_note "check $id is in: ${CODE_BIN##*/} --list-extensions"
		return 0
	fi
	run_note "checking $id is in --list-extensions"
	if is_windows_code; then
		listed="$(cd "$(dirname "$CODE_BIN")" &&
			cmd.exe /c call "$(to_windows_path "$(windows_cli)")" --list-extensions 2>/dev/null |
			tr -d '\r')" || listed=""
	else
		listed="$("$CODE_BIN" --list-extensions 2>/dev/null | tr -d '\r')" || listed=""
	fi
	# -i because the CLI's casing of an id is not ours to assume; -x because
	# "hermes.hermes-review" must not be satisfied by a longer neighbour.
	if ! grep -qix -- "$id" <<<"$listed"; then
		die "$CODE_BIN --list-extensions does not list $id after the install.
  The extension is not installed, whatever the step above printed.
  What it did list:
$(indented_or_nothing "$listed")"
	fi
	note "verified: $id is installed"
}

install_extension() {
	if ((SKIP_EXTENSION)); then
		printf '\n== extension (skipped) ==\n'
		return 0
	fi
	printf '\n== extension ==\n'
	local dir
	dir="$(extension_dir)"
	if [[ ! -d $dir ]]; then
		warn "no extension/ directory at $dir; skipping the extension"
		return 0
	fi
	need_code
	# Read before the first command: an id we cannot read is an install we
	# cannot check, and that is the state this whole section exists to end.
	# Failing here costs nothing; failing after npm has run costs a build.
	local id=""
	if ! id="$(extension_id)"; then
		missing_tool "cannot read the extension id out of $dir/package.json (see above); the install could not be checked"
	fi
	run_in "$dir" npm ci
	run_in "$dir" npm run build
	# The extension's own "package" script writes the vsix outside the tree it
	# packages, so a second install cannot bundle the first one's output.
	run_in "$dir" npm run package
	if is_windows_code; then
		install_extension_windows
	else
		run "$CODE_BIN" --install-extension "$REPO_ROOT/$VSIX_REL" --force
	fi
	if [[ -n $id ]]; then
		verify_extension_installed "$id"
	fi
}

next_steps() {
	cat <<EOF

== next steps ==
0. The plugin symlinks point into this checkout, and the plugin starts the
   broker from it:
     $REPO_ROOT
   Move it, delete it, or merge and remove the worktree, and both break —
   re-run this script from wherever the checkout then lives.
1. Restart the Hermes desktop app (and 'hermes gateway restart') so the plugin
   and its hooks load. The plugin starts the review broker on 127.0.0.1 as it
   loads; it keeps running in the background and logs to
   $BROKER_HOME/broker.log
2. In VS Code run the command "Hermes Review: Connect".
3. Check the broker answers (no token needed):
     curl -s http://127.0.0.1:$BROKER_PORT/v1/health
   Expect {"service": "hermes-review-broker", ...}.
EOF
}

# --- uninstall -------------------------------------------------------------

# Reads a top-level string field out of extension/package.json. A line regex
# cannot tell a top-level "name" from the one inside contributes.views, so
# parse the JSON. Errors are not swallowed: a malformed manifest must not look
# like one that merely lacks the field, so python's own message goes to stderr
# and the non-zero exit reaches the caller.
json_string_field() {
	python3 -I -c '
import json, sys
with open(sys.argv[2], encoding="utf-8") as fh:
    value = json.load(fh).get(sys.argv[1])
print(value if isinstance(value, str) else "")
' "$1" "$2"
}

# True when $1 is an executable python that can import aiohttp.
python_has_aiohttp() {
	[[ -n $1 && -x $1 ]] && "$1" -I -c 'import aiohttp' >/dev/null 2>&1
}

# The interpreter named in the `hermes` entry point's shebang: Hermes's own
# Python, the one the plugin starts the broker with, so it has aiohttp. An
# `env` shebang names no particular interpreter and is passed over (the
# python3 on PATH is tried next anyway); so is anything that is not a script.
hermes_shebang_python() {
	local bin line interp
	bin="$(hermes_entry_point)" || return 1
	# Bounded, so a binary entry point is not read whole.
	IFS= read -r -n 512 line <"$bin" 2>/dev/null || [[ -n ${line:-} ]] || return 1
	line="${line%$'\r'}"
	[[ $line == '#!'* ]] || return 1
	read -r interp _ <<<"${line#\#!}"
	# Only a python: `env` names no particular interpreter, and a shell is
	# Hermes's own launcher, which hermes_runtime_command handles.
	[[ -n $interp && ${interp##*/} == python* ]] || return 1
	printf '%s\n' "$interp"
}

# The `hermes` file to look inside: the one already resolved, else PATH's.
hermes_entry_point() {
	local bin="${HERMES_BIN:-}"
	if [[ -z $bin || $bin != */* ]]; then
		bin="$(command -v hermes 2>/dev/null || true)"
	fi
	[[ -n $bin && -f $bin ]] || return 1
	printf '%s\n' "$bin"
}

# Hermes's own launcher is a shell script around a bare interpreter whose
# dependencies, aiohttp among them, are only added as Hermes starts, so its
# #! line names no usable python. It does say how it starts that runtime:
# `hermes --print-runtime-command` prints the command as a JSON list,
# [python, "-I", "-c", code, args...]. This prints that list for the broker's
# stop, or fails when the launcher does not offer it (asked only of a
# launcher whose text mentions the option, so nothing else is run).
RUNTIME_JSON_RE='^\["(/[^"\\]+)", "-I", "-c", '

hermes_runtime_command() {
	local bin content="" json
	bin="$(hermes_entry_point)" || return 1
	IFS= read -r -d '' -n 65536 content <"$bin" 2>/dev/null || true
	[[ $content == *--print-runtime-command* ]] || return 1
	json="$("$bin" --print-runtime-command --module hermes_review_broker -- stop 2>/dev/null)" || return 1
	[[ $json =~ $RUNTIME_JSON_RE && -x ${BASH_REMATCH[1]} ]] || return 1
	printf '%s\n' "$json"
}

# Runs Hermes's runtime command (argv[1], the JSON list) with one change:
# the plugin directory (argv[2]) goes on sys.path first, which is where the
# broker package is. The command itself pops PYTHONPATH, so the environment
# cannot carry it.
RUNTIME_STOP='import json, os, sys
cmd = json.loads(sys.argv[1])
cmd[3] = "import sys; sys.path.insert(0, %r); " % sys.argv[2] + cmd[3]
os.execv(cmd[0], cmd)'

# A python that can run the broker's own CLI, which imports aiohttp: the
# broker project's dev venv when there is one, then Hermes's own Python (what
# a machine set up by the Quick start has), then any python3 on PATH that has
# aiohttp.
broker_cli_python() {
	if [[ -x $BROKER_PYTHON ]]; then
		printf '%s\n' "$BROKER_PYTHON"
		return 0
	fi
	local found
	if found="$(hermes_shebang_python)" && python_has_aiohttp "$found"; then
		printf '%s\n' "$found"
		return 0
	fi
	found="$(command -v python3 2>/dev/null || true)"
	if python_has_aiohttp "$found"; then
		printf '%s\n' "$found"
		return 0
	fi
	return 1
}

# The broker the plugin started keeps running after the plugin is gone, so
# the uninstall asks it to stop. Its CLI finds the broker and its token through
# the same two variables the plugin passed it. A broker that is not running is
# fine (the CLI exits 0); one that will not stop is warned about, because
# nothing else in the uninstall depends on it. It runs after the plugin is
# disabled and unlinked; a Hermes still running with the plugin loaded can
# start it again until it is restarted, which the closing message says.
stop_broker() {
	printf '\n== broker ==\n'
	local py json
	if py="$(broker_cli_python)"; then
		run_tolerant env "PYTHONPATH=$REPO_ROOT/plugin/$PLUGIN_ID" \
			"HERMES_REVIEW_HOME=$BROKER_HOME" "HERMES_REVIEW_PORT=$BROKER_PORT" \
			"$py" -m hermes_review_broker stop
		return 0
	fi
	if json="$(hermes_runtime_command)" && [[ $json =~ $RUNTIME_JSON_RE ]]; then
		run_note "no python with aiohttp of its own; running the stop in Hermes's runtime (hermes --print-runtime-command)"
		run_tolerant env "HERMES_REVIEW_HOME=$BROKER_HOME" "HERMES_REVIEW_PORT=$BROKER_PORT" \
			"${BASH_REMATCH[1]}" -I -c "$RUNTIME_STOP" "$json" "$REPO_ROOT/plugin/$PLUGIN_ID"
		return 0
	fi
	warn "cannot stop a running broker: no python with aiohttp found (tried broker/.venv, the python in the hermes entry point's #! line, python3, and hermes --print-runtime-command). If one is running, end its process (python -m hermes_review_broker serve) by hand."
}

uninstall_plugin() {
	printf '\n== plugin ==\n'
	need_hermes
	local profile home dest profiles before failed
	before="$TOLERATED"
	read -ra profiles <<<"$PROFILES"
	for profile in "${profiles[@]}"; do
		home="$(profile_home "$profile")"
		if [[ ! -d $home ]]; then
			warn "profile '$profile' has no directory at $home; skipped"
			continue
		fi
		printf -- '-- profile %s (%s)\n' "$profile" "$home"
		# Exits 1 when the plugin directory is not there — a second
		# --uninstall, or a profile it was never installed into.
		run_tolerant env "HERMES_HOME=$home" "$HERMES_BIN" plugins disable "$PLUGIN_ID"
		# Install set this; leaving it behind is a standing permission for a
		# plugin that is no longer there.
		run_tolerant env "HERMES_HOME=$home" "$HERMES_BIN" config unset \
			"plugins.entries.$PLUGIN_ID.allow_gateway_injection"
		dest="$home/plugins/$PLUGIN_ID"
		if is_foreign_dir "$dest"; then
			warn "$dest is a real directory, not a symlink we made; left alone"
			continue
		fi
		run rm -f "$dest"
	done
	# The symlink has gone either way, so without this an uninstall whose
	# every `hermes` call failed reads as a clean one, and the plugin stays
	# enabled in config for a directory that is no longer there.
	failed=$((TOLERATED - before))
	if ((failed > 0)); then
		warn "$failed hermes step(s) failed above; the plugin may still be enabled in config. Check: hermes config get plugins.entries.$PLUGIN_ID.enabled"
	fi
}

uninstall_extension() {
	if ((SKIP_EXTENSION)); then
		printf '\n== extension (skipped) ==\n'
		return 0
	fi
	printf '\n== extension ==\n'
	local manifest id
	manifest="$(extension_dir)/package.json"
	if [[ ! -f $manifest ]]; then
		warn "no $manifest; cannot tell which extension id to remove, skipping"
		return 0
	fi
	# extension_id says why it could not read the id (it needs python3 for
	# the JSON); this only has to say what that costs.
	if ! id="$(extension_id)"; then
		warn "skipping the extension"
		return 0
	fi
	need_code
	# No path and nothing to stage: removing an extension takes an id, and
	# the Windows CLI accepts one through the bash wrapper just as it does
	# through code.cmd.
	run "$CODE_BIN" --uninstall-extension "$id"
}

# --- main ------------------------------------------------------------------

main() {
	parse_args "$@"
	if ((DRY_RUN)); then
		printf 'dry run: nothing below is executed\n'
	fi
	printf 'repo:     %s\n' "$REPO_ROOT"
	printf 'profiles: %s\n' "$PROFILES"

	if ((UNINSTALL)); then
		remove_old_unit
		# The plugin goes before the broker: the broker is stopped only
		# once no profile has the plugin enabled.
		uninstall_plugin
		stop_broker
		uninstall_extension
		printf '\nThe broker data directory is left alone: %s\n' "$BROKER_HOME"
		printf 'It holds broker.db, token and broker.log. Remove it by hand if you want it gone.\n'
		printf '\nRestart Hermes: run "hermes gateway restart" and restart the Hermes desktop app.\n'
		printf 'A Hermes that is still running keeps the plugin loaded, and its next review\n'
		printf 'tool call would start the broker again.\n'
		return 0
	fi

	if ((EXTENSION_ONLY)); then
		# The development loop: rebuild and reinstall the extension. Nothing
		# it installs points back into this checkout (the vsix is copied), so
		# the worktree refusal, the old-unit removal and the plugin steps do
		# not apply.
		install_extension
		printf '\nRun "Developer: Reload Window" in VS Code to load the new build.\n'
		return 0
	fi

	refuse_linked_worktree
	preflight_plugin_dirs
	remove_old_unit
	install_plugin
	install_extension
	next_steps
}

main "$@"
