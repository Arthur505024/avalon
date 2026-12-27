#!/usr/bin/env bash
# Claude quota: how much of each window (5 hours, 7 days; the Fable week when probed with Fable) the signed-in account has used, and when it resets.
# Runs `claude -p /usage` (calls no model, free); only if that cannot be parsed, sends a tiny haiku request and reads its rate_limit_event.
# Usage:
#   claude-usage.sh                 print a one-line summary for people
#   claude-usage.sh --json          print JSON
#   claude-usage.sh --write F       also merge the reading into file F (per window the newer reading wins; may be repeated)
#   claude-usage.sh --gate N        exit 3 when the 5-hour window is at N% or more (a gate before long jobs)
#   claude-usage.sh --model fable   skip /usage and probe with this model (about 15k tokens of the Fable quota);
#                                   the timer does this only when /usage repeatedly gave no fable_week
# Exit codes: 0 ok; 2 no reading (not signed in, no network, or refused by the spend gate); 3 over the --gate limit
set -u
here=$(cd "$(dirname "$0")" && pwd)
# macOS has no timeout command: install.sh puts a stand-in at <install folder>/venv/bin/timeout, used by services, setup and manual runs.
# It goes first on PATH: the python3 next to it is also newer than the one in macOS. On Linux the file does not exist and nothing changes.
venv="$here/../../../venv/bin"; [ -x "$venv/timeout" ] && PATH="$(cd "$venv" && pwd):$PATH"
command -v timeout >/dev/null || { echo "no timeout command here: run install.sh again, it adds a stand-in" >&2; exit 2; }
args=(); model=haiku; probe_only=      # ${args[@]+…}: with set -u, bash 3.2 on macOS treats an empty array as unset
while [ $# -gt 0 ]; do case "$1" in
  --json) args+=(--json);; --write) args+=(--write "$2"); shift;; --gate) args+=(--gate "$2"); shift;;
  --model) model="$2"; probe_only=1; shift;;
  *) echo "unknown arg: $1" >&2; exit 64;; esac; shift; done
case "$model" in *[!A-Za-z0-9._-]*|'') echo "bad model: $model" >&2; exit 64;; esac
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
if [ -z "$probe_only" ]; then
  # TZ=UTC: the CLI prints reset times in the local time zone; with UTC we do not need this machine's time zone data
  ( cd "$tmp" && TZ=UTC timeout 60 claude -p "/usage" > usage.txt 2> uerr.txt )
  python3 "$here/claude_usage.py" parse-usage "$tmp/usage.txt" ${args[@]+"${args[@]}"}; rc=$?; [ "$rc" = 2 ] || exit "$rc"
fi
# The haiku fallback and an explicit --model pass the same gate, as the usage timer or as a conversation. Refused = nothing is sent, exit 2.
[ "${CLAUDECODE:-}" = 1 ] && frm=claude || frm=usage
python3 "$here/../../orchestration/spend_origin.py" gate "$frm" claude || exit 2
( cd "$tmp" && timeout 120 claude -p "reply with the single word ok" --model "$model" \
    --output-format stream-json --verbose > raw.jsonl 2> err.txt )
python3 "$here/claude_usage.py" parse "$tmp/raw.jsonl" --model "$model" ${args[@]+"${args[@]}"}
