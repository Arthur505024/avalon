#!/bin/sh
{
# Avalon one-line installer for macOS and Linux. Read it before you run it; docs/install.md explains every step.
#   curl -fsSL <release-url>/install.sh | sh                 install or update
#   sh install.sh --dry-run                                   print every action, change nothing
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
DIR="${AVALON_DIR:-$HOME/.local/share/avalon}"
PORT="${AVALON_PORT:-8790}"
DRY=0
EDGE=0
SERVICES=1

usage() {
  echo "usage: install.sh [--dry-run] [--edge] [--dir DIR] [--repo URL] [--port N] [--no-services]"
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
    --no-services) SERVICES=0 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
  shift
done

# q TEXT: quote TEXT for a command the user will paste, only when it needs it
q() { case "$1" in *[!A-Za-z0-9_./:-]*) printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")" ;; *) printf '%s' "$1" ;; esac; }
# run CMD...: print the action; run it unless --dry-run
run() {
  say "+ $*"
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

case "$PORT" in ''|*[!0-9]*) die "--port must be a number" ;; esac
# services need absolute paths (systemd rejects a relative ExecStart): resolve --dir ./x against the current folder
case "$DIR" in /*) ;; *) DIR="$(pwd)/${DIR#./}" ;; esac
case "$(uname -s)" in
  Darwin) OS=macos ;;
  Linux) OS=linux ;;
  *) die "unsupported system $(uname -s); use macOS, Linux or WSL2" ;;
esac
[ "$DRY" = 1 ] && say "dry run: nothing will be changed"
say "system: $OS, install folder: $DIR"

# 1. prerequisites
command -v git >/dev/null 2>&1 || die "git is missing; install it with your package manager, then re-run"
command -v python3 >/dev/null 2>&1 || die "python3 is missing; install Python 3.11 or newer, then re-run"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
  || die "python3 $(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])') is too old; Avalon needs 3.11 or newer"
for cli in claude codex agy; do             # agy = Gemini through Antigravity, the same names avalon setup checks
  if command -v "$cli" >/dev/null 2>&1; then say "found AI CLI: $cli"; else say "missing AI CLI: $cli (optional; avalon setup shows the official install)"; fi
done
# services get a short PATH: keep the folders where the AI CLIs are now
SVC_PATH=""; TOOLS="claude codex agy"
[ "$OS" = linux ] || TOOLS="$TOOLS node"     # Codex starts through `env node`, which can live in another folder
for cli in $TOOLS; do
  p="$(command -v "$cli" || true)"
  case "$p" in /*) p="${p%/*}"; case ":$SVC_PATH" in *":$p:"*) ;; *) SVC_PATH="$SVC_PATH$p:" ;; esac ;; esac
done
# Homebrew on Apple Silicon: node installed after this script, or missing from the PATH it was started with
[ "$OS" = linux ] || case ":$SVC_PATH" in *":/opt/homebrew/bin:"*) ;; *) SVC_PATH="${SVC_PATH}/opt/homebrew/bin:" ;; esac
SVC_PATH="${SVC_PATH}/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

CORE="$DIR/core"
VENV="$DIR/venv"
STATE="${AVALON_STATE:-$DIR/state}"      # run state and the local token; same default as the STATE written to paths.json
case "$STATE" in /*) ;; *) STATE="$(pwd)/${STATE#./}" ;; esac
CONF="$HOME/.config/avalon"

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
TAG=""
if [ -d "$CORE/.git" ]; then
  # commits made in the install folder and new public ones: no fast-forward. Say so and stop; never touch those commits
  [ "$DRY" = 1 ] || git -C "$CORE" fetch --tags -q origin 2>/dev/null || true
  [ "$EDGE" = 1 ] || TAG="$(git -C "$CORE" tag -l | newest_tag)"
  if [ -n "$TAG" ]; then
    [ "$DRY" = 1 ] || check_diverged "$TAG"
    if [ "$DRY" = 0 ] && [ "${NEW:-0}" = 0 ] && [ "$(git -C "$CORE" rev-list --count "origin/main..HEAD" 2>/dev/null || echo 1)" != 0 ]; then
      say "= keeping local commits on top of $TAG"
    elif [ "$DRY" = 0 ] && [ "$(git -C "$CORE" rev-parse HEAD)" = "$(git -C "$CORE" rev-parse "$TAG^{commit}")" ]; then
      say "= version $TAG"
    else
      run git -C "$CORE" -c advice.detachedHead=false checkout -q "$TAG"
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
  run git clone ${TAG:+-c advice.detachedHead=false --branch "$TAG"} "$REPO" "$CORE"
fi

# the public export leaves out the task list; the scheduler needs one to read, so start with an empty list
if [ -f "$CORE/backlog/tasks.json" ]; then
  say "= task list exists $CORE/backlog/tasks.json"
else
  printf '{\n "tasks": []\n}\n' | put "$CORE/backlog/tasks.json" 600 || true
fi

# 3. virtual environment
if [ -x "$VENV/bin/python3" ]; then say "= venv exists $VENV"; else run python3 -m venv --without-pip "$VENV"; fi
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
  say "skipping services (--no-services); docs/install.md shows how to start by hand"
elif [ "$OS" = linux ] && [ "$DRY" = 0 ] && ! systemctl --user show-environment >/dev/null 2>&1; then
  say "! no systemd user session here (common in containers and WSL without systemd): services skipped"
  BY_HAND=1
elif [ "$OS" = linux ]; then
  U="$HOME/.config/systemd/user"
  CH=0; SITE_CH=0
  # systemd: "%" starts a specifier; quote paths so spaces survive
  sd() { printf '%s' "$1" | sed 's/%/%%/g'; }
  SPY="\"$(sd "$PY")\""; SCORE="$(sd "$CORE")"
  put "$U/avalon-scheduler.service" 644 <<EOF && CH=1
[Unit]
Description=Avalon scheduler tick
[Service]
Type=oneshot
WorkingDirectory=$SCORE
Environment=HUB_WEB_PORT=$PORT
ExecStart=$SPY "$SCORE/orchestration/scheduler.py" tick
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
Environment="PATH=$(sd "$SVC_PATH" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g')"
ExecStart=$SPY "$SCORE/skills/dispatch/dispatch" who --due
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
ExecStart=$SPY "$SCORE/orchestration/quest_events.py" sync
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
  put "$U/avalon-site.service" 644 <<EOF && SITE_CH=1
[Unit]
Description=Avalon site on 127.0.0.1:$PORT
[Service]
Environment=HUB_WEB_PORT=$PORT
WorkingDirectory=$SCORE
ExecStart=$SPY "$SCORE/hub-web/server.py"
UMask=0027
Restart=on-failure
RestartSec=5
[Install]
WantedBy=default.target
EOF
  [ "$SITE_CH" = 0 ] || CH=1
  [ "$CH" = 0 ] || run systemctl --user daemon-reload
  # enable --now does not restart a running service: restart the site first when its unit changed (e.g. a new --port)
  [ "$SITE_CH$SITE_OLD" != 11 ] || run systemctl --user try-restart avalon-site.service
  run systemctl --user enable --now avalon-scheduler.timer avalon-usage.timer avalon-quest-events.timer avalon-site.service
else
  A="$HOME/Library/LaunchAgents"
  LOGS="$HOME/Library/Logs/avalon"
  [ -d "$LOGS" ] || run mkdir -p "$LOGS"
  # plist is XML: escape & < > in every path that goes into it
  xe() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
  XPY="$(xe "$PY")"; XCORE="$(xe "$CORE")"; XLOGS="$(xe "$LOGS")"
  agent() { # agent LABEL SCRIPT EXTRA_ARG KEYS EXTRA_ENV
    put "$A/$1.plist" 644 <<EOF && { run launchctl bootout "gui/$(id -u)/$1" || true; }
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
    if [ "$DRY" = 1 ] || ! launchctl print "gui/$(id -u)/$1" >/dev/null 2>&1; then
      run launchctl bootstrap "gui/$(id -u)" "$A/$1.plist"
    else
      say "= running $1"
    fi
  }
  # launchd gives a bare PATH: the cards this service starts need the AI CLIs and a python3 newer than the one in macOS
  agent dev.avalon.scheduler orchestration/scheduler.py '<string>tick</string>' '<key>StartInterval</key><integer>60</integer>' \
    "<key>PATH</key><string>$(xe "$VENV/bin:$SVC_PATH")</string>"
  agent dev.avalon.usage skills/dispatch/dispatch '<string>who</string><string>--due</string>' '<key>RunAtLoad</key><true/><key>StartInterval</key><integer>600</integer>' \
    "<key>AVALON_AUTOMATION</key><string>usage</string><key>PATH</key><string>$(xe "$SVC_PATH:$VENV/bin")</string>"
  agent dev.avalon.quest-events orchestration/quest_events.py '<string>sync</string>' '<key>RunAtLoad</key><true/><key>StartInterval</key><integer>120</integer>'
  agent dev.avalon.site hub-web/server.py '' '<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>'
fi

VER="${TAG:-main}"
if [ -d "$CORE/.git" ]; then
  [ "$DRY" = 1 ] && [ -n "$TAG" ] && VER="$TAG" || VER="$( [ "$EDGE" = 0 ] && git -C "$CORE" tag --points-at HEAD | newest_tag || true )"
  [ -n "$VER" ] || VER="$(git -C "$CORE" symbolic-ref -q --short HEAD || printf 'HEAD') ($(git -C "$CORE" rev-parse --short HEAD))"
fi
say ""
say "Avalon is installed in $DIR (version: $VER)."
OPT=""; ENVP=""
if [ "$BY_HAND" = 1 ]; then
  # no unit file remembers the port: name it when it is not the default
  [ "$PORT" = 8790 ] || { OPT=" --port $PORT"; ENVP="HUB_WEB_PORT=$PORT "; }
  QPY="$(q "$PY")"
  say "Start it by hand, each line in its own terminal (or run this script again once systemctl --user works):"
  say "  HUB_WEB_PORT=$PORT $QPY $(q "$CORE/hub-web/server.py")"
  say "  while :; do AVALON_AUTOMATION=usage $QPY $(q "$CORE/skills/dispatch/dispatch") who --due; sleep 600; done"
  say "  while :; do HUB_WEB_PORT=$PORT $QPY $(q "$CORE/orchestration/scheduler.py") tick; sleep 60; done"
  say "  while :; do $QPY $(q "$CORE/orchestration/quest_events.py") sync; sleep 120; done"
fi
say "Next steps:"
say "  $ENVP$AVALON setup     check your AI tools and how to sign in, choose languages, see what protects this machine, offer a first card"
say "  $AVALON doctor$OPT    check that everything is ready"
say "  http://127.0.0.1:$PORT    the board (local only; browser sign-in for local installs is not ready yet, see docs/install.md)"
}
