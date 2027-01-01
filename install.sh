#!/bin/sh
{
# Avalon one-line installer for macOS and Linux. Read it before you run it; docs/install.md explains every step.
#   curl -fsSL <release-url>/install.sh | sh                 install or update
#   sh install.sh --dry-run                                   print every action, change nothing
# A second run finds the folder (paths.json) and the port (the site service or site-port) of the first one: no need to repeat --dir, --port or --no-services.
# What it does, in order:
#   1. checks git and python3 >= 3.11; lists AI vendor CLIs it finds or misses (never installs them)
#   2. clones the public repository into <dir>/core, or fast-forwards it if it is already there
#   3. creates <dir>/venv if it does not exist (standard library only, nothing downloaded)
#   4. writes ~/.config/avalon/paths.json with neutral paths (kept as is if it already exists)
#   5. creates a local token readable only by you; the site listens on 127.0.0.1 only
#   6. links the avalon command into ~/.local/bin when that folder is on your PATH
#   7. installs user services for the scheduler, the quota refresh, the measuring job and the site (systemd --user on Linux, LaunchAgents on macOS);
#      without a systemd user session (containers, WSL without systemd) it prints how to start them by hand instead
# It never asks for administrator rights and only writes inside your home folder. Re-running it is safe.
set -eu
umask 077                        # code, settings, state and the task list: readable by you only

REPO="${AVALON_REPO:-}"          # public repository URL; set by the release that ships this script
# run as a file named install.sh inside a checkout (sh install.sh): default to where that checkout came from
HERE=""
case "$0" in install.sh|*/install.sh) [ -f "$0" ] && HERE="$(cd "$(dirname "$0")" 2>/dev/null && pwd || true)" ;; esac
if [ -z "$REPO" ] && [ -n "$HERE" ] && git -C "$HERE" rev-parse --git-dir >/dev/null 2>&1; then
  REPO="$(git -C "$HERE" remote get-url origin 2>/dev/null || printf '%s' "$HERE")"
fi
DIR="${AVALON_DIR:-}"                 # empty: the folder of the earlier install, else ~/.local/share/avalon
PORT="${AVALON_PORT:-}"               # empty: the port of the earlier install, else 8790
DRY=0
EDGE=0
SERVICES=""                   # empty: as in the earlier install, else yes

usage() {
  echo "usage: install.sh [--dry-run] [--edge] [--dir DIR] [--repo URL] [--port N] [--services|--no-services]"
}
say() { printf '%s\n' "$*"; }
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }
# value OPTION [VALUE]: stop with a plain line when the option has no value
value() { case "${2:-}" in ''|-*) printf 'install.sh: %s needs a value\n' "$1" >&2; usage >&2; exit 2 ;; esac; }
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --edge) EDGE=1 ;;
    --dir) value "$@"; DIR="$2"; shift ;;
    --repo) value "$@"; REPO="$2"; shift ;;
    --port) value "$@"; PORT="$2"; shift ;;
    --services) SERVICES=1 ;;
    --no-services) SERVICES=0 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done

# q TEXT: quote TEXT for a command the user will paste, only when it needs it
q() { case "$1" in *[!A-Za-z0-9_./:-]*) printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")" ;; *) printf '%s' "$1" ;; esac; }
# run CMD...: print the action, without the sign-in part of a URL; run it unless --dry-run
run() {
  say "+ $*" | sed 's#://[^/ ]*@#://#g'
  [ "$DRY" = 1 ] || "$@"
}
# put PATH MODE: write stdin to PATH only when the content differs (idempotent)
put() {
  tmp="$(mktemp)"; cat >"$tmp"
  if [ -f "$1" ] && cmp -s "$tmp" "$1"; then
    say "= unchanged $1"; rm -f "$tmp"; return 1
  fi
  say "+ write $1"
  if [ "$DRY" = 1 ]; then rm -f "$tmp"; return 0; fi
  mkdir -p "$(dirname "$1")"; mv "$tmp" "$1"; chmod "$2" "$1"
}

case "$PORT" in *[!0-9]*) die "--port must be a number" ;; esac
# services need absolute paths (systemd rejects a relative ExecStart): resolve --dir ./x against the current folder
case "$DIR" in ''|/*) ;; *) DIR="$(pwd)/${DIR#./}" ;; esac
case "$(uname -s)" in
  Darwin) OS=macos ;;
  Linux) OS=linux ;;
  *) die "unsupported system $(uname -s); use macOS, Linux or WSL2" ;;
esac
[ "$DRY" = 1 ] && say "dry run: nothing will be changed"
# 1. prerequisites
command -v git >/dev/null 2>&1 || die "git is missing; install it with your package manager, then re-run"
command -v python3 >/dev/null 2>&1 || die "python3 is missing; install Python 3.11 or newer, then re-run"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
  || die "python3 $(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])') is too old; Avalon needs 3.11 or newer"

# an earlier install: settings, cards and the avalon command belong to the folder in paths.json. Update that one, never start a second beside it
CONF="$HOME/.config/avalon"
OLD_DIR=""; OLD_STATE=""
if [ -f "$CONF/paths.json" ]; then
  OLD="$(python3 -c 'import json, os, sys
d = json.load(open(sys.argv[1], encoding="utf-8")); r = d.get("ROOT") or ""
x = os.path.expanduser
if r and (d.get("CORE") or r + "/core") == r + "/core": print(x(r)); print(x(d.get("STATE") or ""))' "$CONF/paths.json" 2>/dev/null)" \
    || die "$CONF/paths.json cannot be read. It says where your cards and settings are: correct it, then re-run"
  OLD_DIR="$(printf '%s\n' "$OLD" | sed -n 1p)"; OLD_STATE="$(printf '%s\n' "$OLD" | sed -n 2p)"
fi
# the same folder written another way (slash at the end, a link) is the same install: go on with the name in paths.json
if [ -n "$DIR" ] && [ -n "$OLD_DIR" ] && { [ "${DIR%/}" = "${OLD_DIR%/}" ] || [ "$DIR" -ef "$OLD_DIR" ]; }; then
  DIR="$OLD_DIR"
elif [ -n "$DIR" ] && [ -n "$OLD_DIR" ]; then
  [ "$SERVICES" = 0 ] || [ "$DRY" = 1 ] || die "Avalon is already set up in $OLD_DIR ($CONF/paths.json); nothing was changed.
To update it, run this again without --dir. To use $DIR instead, correct or remove that file first; your cards stay in $OLD_DIR."
  say "! $CONF/paths.json points to $OLD_DIR: a copy in $DIR uses the settings and state of that one, and only --no-services installs it"
fi
DIR="${DIR:-${OLD_DIR:-$HOME/.local/share/avalon}}"
if [ -z "$PORT" ]; then
  # the same places in the same order as SITE_UNITS in orchestration/doctor.py
  for f in "$CONF/site-port" "$HOME/.config/systemd/user/avalon-site.service" "$HOME/Library/LaunchAgents/dev.avalon.site.plist"; do
    [ ! -f "$f" ] || PORT="$(sed -n -e 's/^\(Environment=\)*HUB_WEB_PORT=\([0-9][0-9]*\)$/\2/p' -e 's/.*<key>HUB_WEB_PORT<\/key><string>\([0-9][0-9]*\)<.*/\1/p' "$f" | sed -n 1p)"
    # a plist that was changed by hand: PlistBuddy writes a line for each key, plutil and defaults can write it in binary form
    case "$PORT$f" in
      /*.plist) [ ! -f "$f" ] || PORT="$(python3 -c 'import plistlib, sys
print(int(plistlib.load(open(sys.argv[1], "rb"))["EnvironmentVariables"]["HUB_WEB_PORT"]))' "$f" 2>/dev/null || true)" ;;
    esac
    [ -z "$PORT" ] || break
  done
  PORT="${PORT:-8790}"
fi
# site-port and no site service: installed without services. An update does not start any
if [ -z "$SERVICES" ]; then
  SERVICES=1
  [ ! -f "$CONF/site-port" ] || [ -f "$HOME/.config/systemd/user/avalon-site.service" ] || [ -f "$HOME/Library/LaunchAgents/dev.avalon.site.plist" ] || SERVICES=0
fi
say "system: $OS, install folder: $DIR, port: $PORT"

for cli in claude codex agy; do             # agy = Gemini through Antigravity, the same names avalon setup checks
  if command -v "$cli" >/dev/null 2>&1; then say "found AI CLI: $cli"; else say "missing AI CLI: $cli (optional; avalon setup shows the official install)"; fi
done
# services get a short PATH: keep the folders where the AI CLIs are now
SVC_PATH=""; TOOLS="claude codex agy"
# macOS: the python3 checked above first, because a project's tests need the packages it has; Codex starts through `env node`
[ "$OS" = linux ] || TOOLS="python3 $TOOLS node"
SYS_PATH="/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
SYS_MORE="/usr/local/sbin:/usr/games:/usr/local/games:/snap/bin"      # Linux: the rest of what a user service has by default
# in WSL the disks of Windows are in /mnt/c and the like, or where wsl.conf puts them; a program there is the Windows version
WIN_DISKS=""; LAST=""
if [ "$OS" = linux ]; then
  LAST="$SYS_PATH:$SYS_MORE"                 # not repeated in front: the folders of the system stay behind those of the user
  WIN_DISKS="$(mount 2>/dev/null | sed -n -e 's/^.* on \(\/.*\) type drvfs .*/\1/p' -e 's/^.* on \(\/.*\) type [^ ]* (.*aname=drvfs.*/\1/p' \
    -e 's/^[A-Za-z]:.* on \(\/.*\) type .*/\1/p' -e 's/^drvfs.* on \(\/.*\) type .*/\1/p' || true)"
fi
on_windows() {
  case "$1/" in /mnt/[a-z]/*) return 0 ;; esac
  while IFS= read -r disk; do
    [ -z "$disk" ] || case "$1/" in "${disk%/}"/*) return 0 ;; esac
  done <<EOF
$WIN_DISKS
EOF
  return 1
}
for cli in $TOOLS; do
  p="$(command -v "$cli" || true)"
  # macOS: found through a relative folder in PATH (.venv/bin): the services run elsewhere, so write that folder in full
  case "$OS$p" in linux*|macos/*|macos) ;; macos*) case "$p" in */*) ;; *) p="./$p" ;; esac
    [ ! -x "$p" ] || p="$(CDPATH= cd -- "${p%/*}" && pwd)/$cli" ;; esac
  case "$p" in /*) p="${p%/*}"; on_windows "$p" || case ":$SVC_PATH$LAST:" in *":$p:"*) ;; *) SVC_PATH="$SVC_PATH$p:" ;; esac ;; esac
done
# Homebrew on Apple Silicon: node installed after this script, or missing from the PATH it was started with
[ "$OS" = linux ] || case ":$SVC_PATH" in *":/opt/homebrew/bin:"*) ;; *) SVC_PATH="${SVC_PATH}/opt/homebrew/bin:" ;; esac
SVC_PATH="$SVC_PATH$SYS_PATH"

CORE="$DIR/core"
VENV="$DIR/venv"
STATE="${OLD_STATE:-${AVALON_STATE:-$DIR/state}}"      # run state and the local token; the same as the STATE in paths.json
case "$STATE" in /*) ;; *) STATE="$(pwd)/${STATE#./}" ;; esac

newest_tag() {
  python3 -c 'import re,sys; v=lambda t:(m:=re.fullmatch(r"v?(\d+)\.(\d+)(?:\.(\d+))?",t)) and (tuple(int(x or 0) for x in m.groups()),t[:1]=="v"); ts=[t for l in sys.stdin if (t:=l.strip().split("refs/tags/")[-1]) and v(t)]; print(max(ts,key=v) if ts else "")'
}
check_diverged() {
  MINE="$(git -C "$CORE" rev-list --count "$1..HEAD")"; NEW="$(git -C "$CORE" rev-list --count "HEAD..$1")"
  [ "$MINE" != 0 ] && [ "$NEW" != 0 ] || return 0
  G="git -C $(q "$CORE")"
  die "not updated: $CORE has $MINE commit(s) that are not in the public version, and $NEW new one(s) to get.
Your commits were left alone and nothing was changed. See them with:
  $G log --oneline $1..HEAD
Then choose one, and run this script again:
  $G merge $1
      keeps your commits in use and adds the update
  $G branch my-changes && $G reset --keep $1
      goes back to the public version; your commits stay on the branch my-changes"
}

# 2. code
TAG=""; OFFLINE=0
if [ "$DRY" = 0 ] && [ -d "$CORE/.git" ]; then
  # a git that was killed, or a full disk: a copy without a version, or with files cut off (git writes its index last)
  # --git-dir: ask this folder only, never a repository above it
  if ! git --git-dir="$CORE/.git" rev-parse -q --verify 'HEAD^{commit}' >/dev/null 2>&1; then
    say "! $CORE is not complete (an earlier run was stopped): set aside, getting the code again"
    [ -n "$REPO" ] || REPO="$(git --git-dir="$CORE/.git" remote get-url origin 2>/dev/null || true)"
    BROKEN="$CORE.broken-$(date +%Y%m%d%H%M%S)"
    run mv "$CORE" "$BROKEN"
    [ ! -f "$BROKEN/backlog/tasks.json" ] || say "! your cards are in $BROKEN/backlog/tasks.json: copy that file to $CORE/backlog when this is done"
  elif [ ! -f "$CORE/.git/index" ]; then
    say "! the files in $CORE are not complete (an earlier run was stopped): writing them again"
    run rm -f "$CORE/.git/index.lock"           # a killed git leaves it, and git refuses to work while it is there
    run git -C "$CORE" reset -q --hard
  fi
fi
if [ -d "$CORE/.git" ]; then
  # commits made in the install folder and new public ones: no fast-forward. Say so and stop; never touch those commits
  [ "$DRY" = 1 ] || git -C "$CORE" fetch --tags -q origin 2>/dev/null \
    || { OFFLINE=1; say "! could not ask the repository for a newer version: staying on the one that is here"; }
  [ "$EDGE" = 1 ] || [ "$OFFLINE" = 1 ] || TAG="$(git -C "$CORE" tag -l | newest_tag)"
  if [ "$OFFLINE" = 1 ]; then :            # not even to a release fetched earlier: with --edge the code here can be newer
  elif [ -n "$TAG" ]; then
    [ "$DRY" = 1 ] || check_diverged "$TAG"
    if [ "$DRY" = 0 ] && [ "${NEW:-0}" = 0 ] && [ "$(git -C "$CORE" rev-list --count "origin/main..HEAD" 2>/dev/null || echo 1)" != 0 ]; then
      say "= keeping local commits on top of $TAG"
    elif [ "$DRY" = 0 ] && [ "$(git -C "$CORE" rev-parse HEAD)" = "$(git -C "$CORE" rev-parse "$TAG^{commit}")" ]; then
      say "= version $TAG"
    else
      run git -C "$CORE" -c advice.detachedHead=false checkout -q "$TAG" || die "$CORE could not be moved to $TAG, see git's message above.
If you changed files there, keep your changes with: git -C $(q "$CORE") stash
If an earlier update was cut off: rm -f $(q "$CORE/.git/index.lock"); git -C $(q "$CORE") reset --hard   (drops changes in that folder)
Then run this again."
    fi
  elif [ -z "$(git -C "$CORE" symbolic-ref -q --short HEAD || true)" ]; then
    UP="$(git -C "$CORE" symbolic-ref -q --short refs/remotes/origin/HEAD 2>/dev/null || printf 'origin/main')"
    [ "$DRY" = 1 ] || check_diverged "$UP"
    run git -C "$CORE" checkout -q -B "${UP#origin/}" --track "$UP"
  else
    if [ "$DRY" = 0 ] && UP="$(git -C "$CORE" rev-parse --abbrev-ref '@{u}' 2>/dev/null)"; then check_diverged "$UP"; fi
    run git -C "$CORE" pull --ff-only
  fi
else
  if [ -z "$REPO" ]; then
    [ "$DRY" = 1 ] || die "no repository URL; pass --repo URL or set AVALON_REPO"
    say "! no repository URL yet; a real run needs --repo URL or AVALON_REPO"
    REPO="<repository-url>"
  fi
  [ ! -e "$CORE" ] || die "$CORE exists but is not a git checkout; move it away, then re-run"
  [ "$EDGE" = 1 ] || [ "$REPO" = "<repository-url>" ] || TAG="$(git ls-remote --tags "$REPO" 2>/dev/null | newest_tag)"
  run mkdir -p "$DIR"
  # clone beside it and move it when it is whole: the next run must not take half a copy for an install
  # a folder of its own for each run (two can overlap); remove those of runs that are gone
  NEWCORE="$CORE.new.$$"
  [ "$DRY" = 1 ] || for d in "$CORE".new.*; do [ "$d" != "$NEWCORE" ] && kill -0 "${d##*.}" 2>/dev/null || rm -rf "$d"; done
  run git clone ${TAG:+-c advice.detachedHead=false --branch "$TAG"} "$REPO" "$NEWCORE" || { rm -rf "$NEWCORE"; die "the code could not be fetched, see git's message above; nothing was installed. Correct that, then re-run"; }
  say "+ mv $NEWCORE $CORE"
  # not mv: it would put this copy inside a core that another run made in the meantime
  [ "$DRY" = 1 ] || python3 -c 'import os, sys; os.rename(*sys.argv[1:])' "$NEWCORE" "$CORE" 2>/dev/null \
    || { rm -rf "$NEWCORE"; die "$CORE could not be put in place; another run of this script may have just made it. Wait for that one, then re-run"; }
fi

# the public export leaves out the task list; the scheduler needs one to read, so start with an empty list
if [ -f "$CORE/backlog/tasks.json" ]; then
  say "= task list exists $CORE/backlog/tasks.json"
else
  printf '{\n "tasks": []\n}\n' | put "$CORE/backlog/tasks.json" 600 || true
fi

# 3. virtual environment
# started, not only looked at: after a Python upgrade the link in it can point nowhere, and the services with it
if "$VENV/bin/python3" -c '' 2>/dev/null; then say "= venv exists $VENV"; else run python3 -m venv --clear --without-pip "$VENV"; fi
PY="$VENV/bin/python3"
if [ "$OS" = macos ]; then
  # macOS has no timeout(1), which claude-usage.sh calls: that script finds this stand-in by itself, whoever starts it
  # (the usage service, avalon setup, a terminal), so it is written with --no-services too
  put "$VENV/bin/timeout" 755 <<'EOF' || true
#!/bin/sh
exec "${0%/*}/python3" -c 'import subprocess as s, sys
try: sys.exit(s.run(sys.argv[2:], timeout=float(sys.argv[1])).returncode)
except s.TimeoutExpired: sys.exit(124)' "$@"
EOF
fi

# 4. paths
if [ -f "$CONF/paths.json" ]; then
  say "= keeping $CONF/paths.json"
else
  python3 -c 'import json, sys; r, c, s = sys.argv[1:]
print(json.dumps({"ROOT": r, "CORE": c, "STATE": s, "WORKTREES": r + "/worktrees", "EDITION": "public"}, indent=2, ensure_ascii=False))' \
    "$DIR" "$CORE" "$STATE" | put "$CONF/paths.json" 600 || true
  [ "$DRY" = 1 ] || chmod 700 "$CONF"       # it may have been there with wider rights
fi

# 5. local token (only you can read it; the site checks it on direct local calls)
if [ -f "$STATE/local-token" ]; then
  say "= local token exists $STATE/local-token"
else
  say "+ create $STATE/local-token (mode 600)"
  if [ "$DRY" = 0 ]; then
    (umask 077; mkdir -p "$STATE"; python3 -c 'import secrets; print(secrets.token_hex(32))' >"$STATE/local-token")
    chmod 700 "$STATE"
  fi
fi

# 6. the avalon command
BIN="$HOME/.local/bin"
AVALON="$(q "$CORE/bin/avalon")"            # what the next steps tell you to type
case ":$PATH:" in
  *":$BIN:"*)
    if [ "$(readlink "$BIN/avalon" 2>/dev/null || true)" = "$CORE/bin/avalon" ]; then
      say "= avalon command exists $BIN/avalon"; AVALON=avalon
    elif [ -e "$BIN/avalon" ]; then
      say "! $BIN/avalon is something else; left alone, use the full path below"
    else
      [ -d "$BIN" ] || run mkdir -p "$BIN"
      run ln -sf "$CORE/bin/avalon" "$BIN/avalon"; AVALON=avalon
    fi ;;
  *) say "$BIN is not on your PATH: no avalon command was linked, use the full path below" ;;
esac

# 7. user services
BY_HAND=0
if [ "$SERVICES" = 0 ]; then
  say "skipping services (--no-services, now or in the earlier install; --services installs them); docs/install.md shows how to start by hand"
elif [ "$OS" = linux ] && [ "$DRY" = 0 ] && ! systemctl --user show-environment >/dev/null 2>&1; then
  say "! no systemd user session here (common in containers and WSL without systemd): services skipped"
  BY_HAND=1
elif [ "$OS" = linux ]; then
  U="$HOME/.config/systemd/user"
  CH=0
  # systemd: "%" starts a specifier; quote paths so spaces survive
  sd() { printf '%s' "$1" | sed 's/%/%%/g'; }
  sq() { sd "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'; }      # inside "...": escape \ and " as well
  SPY="\"$(sq "$PY")\""; SCORE="$(sd "$CORE")"; QCORE="$(sq "$CORE")"     # WorkingDirectory is read as it is, without quotes
  # A PATH in a unit replaces the one of the user session: keep the folders of that one too, before those of the system.
  # A dry run does not ask systemd, so it can miss a folder that only this session has
  UPATH="${SVC_PATH%"$SYS_PATH"}"; WAS=""
  # systemd prints a value with a space or another odd character as $'...' with \ before some: undo that, leave out a folder with a control character
  [ "$DRY" = 1 ] || WAS="$(systemctl --user show-environment 2>/dev/null | python3 -c '
import re, sys
s = b"".join(re.findall(rb"^PATH=(.*)", sys.stdin.buffer.read(), re.M)[:1])
if s[:2] == b"$\x27":
    s = re.sub(rb"\\([0-7]{3}|.)", lambda m: bytes([int(m[1], 8) & 255]) if len(m[1]) == 3 else b"\n" if m[1] in b"abfnrtv" else m[1], s[2:-1])
sys.stdout.buffer.write(b":".join(p for p in s.split(b":") if not re.search(rb"[\0-\x1f\x7f]", p)))' || true)"
  while [ -n "$WAS" ]; do
    p="${WAS%%:*}"; case "$WAS" in *:*) WAS="${WAS#*:}" ;; *) WAS="" ;; esac
    case "$p" in /*) on_windows "$p" || case ":$UPATH$LAST:" in *":$p:"*) ;; *) UPATH="$UPATH$p:" ;; esac ;; esac
  done
  UPATH="$(sq "$UPATH$SYS_PATH:$SYS_MORE")"
  # systemd refuses a program whose own path has a quote or a \ in it, also when escaped: let env start it
  case "$PY" in *[\"\'\\]*) SPY="/usr/bin/env $SPY" ;; esac
  put "$U/avalon-scheduler.service" 644 <<EOF && CH=1
[Unit]
Description=Avalon scheduler tick
[Service]
Type=oneshot
WorkingDirectory=$SCORE
Environment=HUB_WEB_PORT=$PORT
Environment="PATH=$UPATH"
ExecStart=$SPY "$QCORE/orchestration/scheduler.py" tick
UMask=0077
KillMode=process
EOF
  put "$U/avalon-scheduler.timer" 644 <<EOF && CH=1
[Unit]
Description=Run the Avalon scheduler tick every minute
[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
[Install]
WantedBy=timers.target
EOF
  put "$U/avalon-usage.service" 644 <<EOF && CH=1
[Unit]
Description=Refresh the Avalon roster and quota readings
[Service]
Type=oneshot
WorkingDirectory=$SCORE
Environment=AVALON_AUTOMATION=usage
Environment="PATH=$UPATH"
ExecStart=$SPY "$QCORE/skills/dispatch/dispatch" who --due
UMask=0077
EOF
  put "$U/avalon-usage.timer" 644 <<EOF && CH=1
[Unit]
Description=Refresh Avalon quota readings every 10 minutes
[Timer]
OnBootSec=1min
OnUnitActiveSec=10min
[Install]
WantedBy=timers.target
EOF
  put "$U/avalon-quest-events.service" 644 <<EOF && CH=1
[Unit]
Description=Avalon measurements and quest event log
[Service]
Type=oneshot
WorkingDirectory=$SCORE
ExecStart=$SPY "$QCORE/orchestration/quest_events.py" sync
UMask=0077
KillMode=process
EOF
  put "$U/avalon-quest-events.timer" 644 <<EOF && CH=1
[Unit]
Description=Run Avalon measurements every 2 minutes
[Timer]
OnBootSec=1min
OnUnitActiveSec=2min
[Install]
WantedBy=timers.target
EOF
  [ -f "$U/avalon-site.service" ] && SITE_OLD=1 || SITE_OLD=0
  put "$U/avalon-site.service" 644 <<EOF && CH=1
[Unit]
Description=Avalon site on 127.0.0.1:$PORT
[Service]
Environment=HUB_WEB_PORT=$PORT
WorkingDirectory=$SCORE
ExecStart=$SPY "$QCORE/hub-web/server.py"
UMask=0027
Restart=on-failure
RestartSec=5
[Install]
WantedBy=default.target
EOF
  [ "$CH" = 0 ] || run systemctl --user daemon-reload
  # enable --now does not restart a running service, and a running site keeps its old code and port: restart it first
  [ "$SITE_OLD" = 0 ] || run systemctl --user try-restart avalon-site.service
  run systemctl --user enable --now avalon-scheduler.timer avalon-usage.timer avalon-quest-events.timer avalon-site.service
else
  A="$HOME/Library/LaunchAgents"
  LOGS="$HOME/Library/Logs/avalon"
  [ -d "$LOGS" ] || run mkdir -p "$LOGS"
  # plist is XML: escape & < > in every path that goes into it
  xe() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
  XPY="$(xe "$PY")"; XCORE="$(xe "$CORE")"; XLOGS="$(xe "$LOGS")"
  XPATH="$(xe "$SVC_PATH:$VENV/bin")"          # the venv last: it has no packages, but always a python3 that is new enough
  refused() { BY_HAND=1; say "! launchd did not take $1. launchctl said: ${SAID:-nothing}. Usual over ssh: it needs someone logged in on the screen. It starts by itself at the next login"; }
  # ctl TRIES ARGS...: launchctl ARGS, up to TRIES times with a second between them; SAID is what it said last
  ctl() {
    tries="$1"; shift
    say "+ launchctl $*"
    [ "$DRY" = 0 ] || return 0
    while ! SAID="$(launchctl "$@" 2>&1)"; do
      SAID="$(printf '%s' "$SAID" | tr '\n' ' ')"; tries=$((tries - 1))
      [ "$tries" -gt 0 ] || return 1
      sleep 1
    done
  }
  # net_env CORE PLIST...: launchd gives a service nothing of the terminal, so its proxy and certificate settings go into the plists.
  # Prints one line of plist keys for each PLIST, then what to tell the user: names only, never a value
  net_env() {
    python3 -c 'import os, sys
core, plists = os.fsencode(sys.argv[1]), sys.argv[2:]
proxies = ["HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY"]
proxies += [n.lower() for n in proxies]
files = ["NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"]
names = proxies + files + ["CLAUDE_CODE_CERT_STORE"]
told = {}
def tell(what, name):
    if name not in told.setdefault(what, []): told[what].append(name)
def usable(name, value, folder=None):     # bytes -> the text for the plist, "" when it cannot be used; folder: value is from the earlier plist
    if name in files and not os.path.isabs(value): value = os.path.join(folder or os.getcwdb(), value)     # the services run in another folder
    text = value.decode("utf-8", "replace")
    if not text.isprintable() or "\ufffd" in text:
        tell("! not given to the services, it has characters that a plist cannot hold: ", name); return ""
    if name in files and not os.path.exists(value) and folder:     # on a disk that is not mounted now, for example
        tell("! kept from the earlier install, but the file is not there now: ", name)
    elif name in files and not os.path.exists(value):
        tell("! not given to the services, the file does not exist: ", name); return ""
    return text
new = {}
for n in names:
    v = os.environb.get(n.encode(), b"")
    if n in proxies and b"@" in v: tell("! not given to the services, it has a user name or password in it: ", n)
    elif v: new[n] = usable(n, v)
for p in plists:
    old = {}
    if os.path.exists(p):
        try:
            import plistlib
            with open(p, "rb") as f: old = dict(plistlib.load(f).get("EnvironmentVariables") or {})
        except Exception: tell("! cannot be read, so no earlier settings were kept from it: ", os.path.basename(p))
    vals = {}
    for n in names:
        v, was = new.get(n), old.get(n)
        if v and not (n in proxies and isinstance(was, str) and "@" in was):     # this script never writes such an address: the owner did
            tell("= proxy and certificate settings of this terminal, given to the scheduler, usage and site services: ", n)
        elif isinstance(was, str) and was:
            why = "you put it in by hand, with a user name or password in it: " if v else "this terminal has no value to give: "
            v = usable(n, was.encode(), core)
            if v: tell("= kept from the earlier install, because " + why, n)
        if v: vals[n] = v
    # the services call the site on this Mac with the local token: that must never go to a proxy
    if any(n in vals for n in proxies if n.lower() != "no_proxy"):
        for n in [n for n in ("NO_PROXY", "no_proxy") if n in vals] or ["NO_PROXY"]:
            have = [h.strip() for h in vals.get(n, "").split(",") if h.strip()]
            lack = [h for h in ("127.0.0.1", "localhost") if h not in have]
            if lack and vals.get(n) != "*":     # a * alone already means every address
                vals[n] = ",".join(have + lack)
                tell("= 127.0.0.1 and localhost added, so that calls inside this Mac do not go to the proxy: ", n)
    line = ""
    for n in names:
        if n in vals:
            v = vals[n].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").encode("ascii", "xmlcharrefreplace").decode()
            line += "<key>%s</key><string>%s</string>" % (n, v)
    print(line)
for what, which in told.items(): print(what + ", ".join(which))' "$@"
  }
  NET="$(net_env "$CORE" "$A/dev.avalon.scheduler.plist" "$A/dev.avalon.usage.plist" "$A/dev.avalon.site.plist")"
  net() { printf '%s\n' "$NET" | sed -n "$1"; }
  net '4,$p'
  agent() { # agent LABEL SCRIPT EXTRA_ARG KEYS EXTRA_ENV
    JOB="gui/$(id -u)/$1"
    # there from before the plist is written until launchd has taken it: a run that is cut off in between leaves it, and the next one restarts the service
    MARK="$CONF/restart-$1"; RESTART=0
    if [ -f "$MARK" ]; then RESTART=1; elif [ "$DRY" = 0 ]; then : >"$MARK"; fi
    if put "$A/$1.plist" 600 <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$1</string>
  <key>ProgramArguments</key><array><string>$XPY</string><string>$XCORE/$2</string>$3</array>
  <key>WorkingDirectory</key><string>$XCORE</string>
  <key>EnvironmentVariables</key><dict><key>HUB_WEB_PORT</key><string>$PORT</string>${5:-}</dict>
  <key>StandardOutPath</key><string>$XLOGS/$1.log</string>
  <key>StandardErrorPath</key><string>$XLOGS/$1.log</string>
  $4
</dict></plist>
EOF
    then RESTART=1; fi
    [ "$DRY" = 1 ] || chmod 600 "$A/$1.plist"      # written by an earlier version: readable by others
    if [ "$RESTART" = 1 ]; then
      run launchctl bootout "$JOB" || true
      # bootout returns before the service is gone, and until then launchd refuses the new one (error 5)
      [ "$DRY" = 1 ] || for s in 1 2 3 4 5 6 7 8 9 10; do launchctl print "$JOB" >/dev/null 2>&1 || break; sleep 1; done
    elif [ "$DRY" = 0 ] && launchctl print "$JOB" >/dev/null 2>&1; then
      say "= running $1"; rm -f "$MARK"
      # a running site keeps its old code; the other jobs start anew each time
      [ "$1" != dev.avalon.site ] || ctl 1 kickstart -k "$JOB" || refused "$1"
      return 0
    fi
    if ctl 3 bootstrap "gui/$(id -u)" "$A/$1.plist"; then [ "$DRY" = 1 ] || rm -f "$MARK"; return 0; fi
    # not known to launchd: the next login loads the new plist. Still known: it runs with the old one, so the next run must restart it
    launchctl print "$JOB" >/dev/null 2>&1 || rm -f "$MARK"
    refused "$1"
  }
  # launchd gives a bare PATH: the cards and goal talks these services start need the AI CLIs and a python3 newer than the one in macOS
  SVC_ENV="<key>PATH</key><string>$XPATH</string>"
  agent dev.avalon.scheduler orchestration/scheduler.py '<string>tick</string>' '<key>StartInterval</key><integer>60</integer>' "$SVC_ENV$(net 1p)"
  agent dev.avalon.usage skills/dispatch/dispatch '<string>who</string><string>--due</string>' '<key>RunAtLoad</key><true/><key>StartInterval</key><integer>600</integer>' \
    "<key>AVALON_AUTOMATION</key><string>usage</string>$SVC_ENV$(net 2p)"
  agent dev.avalon.quest-events orchestration/quest_events.py '<string>sync</string>' '<key>RunAtLoad</key><true/><key>StartInterval</key><integer>120</integer>' "$SVC_ENV"
  agent dev.avalon.site hub-web/server.py '' '<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>' "$SVC_ENV$(net 3p)"
fi

# without services no unit file names the port: write it down for avalon open and avalon doctor (orchestration/doctor.py SITE_UNITS)
if [ "$SERVICES" = 0 ] || [ "$BY_HAND" = 1 ]; then
  echo "HUB_WEB_PORT=$PORT" | put "$CONF/site-port" 600 || true
elif [ -f "$CONF/site-port" ]; then
  run rm -f "$CONF/site-port"
fi

VER="${TAG:-main}"
if [ -d "$CORE/.git" ]; then
  [ "$DRY" = 1 ] && [ -n "$TAG" ] && VER="$TAG" || VER="$( [ "$EDGE" = 0 ] && git -C "$CORE" tag --points-at HEAD | newest_tag || true )"
  [ -n "$VER" ] || VER="$(git -C "$CORE" symbolic-ref -q --short HEAD || printf 'HEAD') ($(git -C "$CORE" rev-parse --short HEAD))"
fi
say ""
say "Avalon is installed in $DIR (version: $VER)."
OPT=""; ENVP=""
[ "$SERVICES" = 1 ] || [ "$PORT" = 8790 ] || OPT=" --port $PORT"      # an older unit file may name another port
if [ "$BY_HAND" = 1 ]; then
  # no unit file remembers the port: name it when it is not the default
  [ "$PORT" = 8790 ] || { OPT=" --port $PORT"; ENVP="HUB_WEB_PORT=$PORT "; }
  QPY="$(q "$PY")"
  say "Start it by hand, each line in its own terminal (or run this script again with --services once user services work here):"
  say "  HUB_WEB_PORT=$PORT $QPY $(q "$CORE/hub-web/server.py")"
  say "  while :; do AVALON_AUTOMATION=usage $QPY $(q "$CORE/skills/dispatch/dispatch") who --due; sleep 600; done"
  say "  while :; do HUB_WEB_PORT=$PORT $QPY $(q "$CORE/orchestration/scheduler.py") tick; sleep 60; done"
  say "  while :; do $QPY $(q "$CORE/orchestration/quest_events.py") sync; sleep 120; done"
fi
say "Next steps:"
say "  $ENVP$AVALON setup     check your AI tools and how to sign in, choose languages, see what protects this machine, offer a first card"
say "  $AVALON doctor$OPT    check that everything is ready"
say "  $AVALON open$OPT      open the board in your browser (http://127.0.0.1:$PORT, only from this machine)"
}
