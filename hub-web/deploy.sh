#!/usr/bin/env bash
# Deploys changes of server.py or index.src.html. Do not restart the service by hand instead: a syntax check does not find an undefined name.
# So another process first loads the code and computes the state once; only then the site restarts, and must answer.
# Then the deploy checks run (../orchestration/deploy_guard.py). If the site is not back, or a check that passed before now fails,
# it goes back to the last good deploy by itself (git revert, never reset), deploys that and exits 4.
# Exit codes: 0 deployed · 1 not deployed, and going back failed or was not possible · 2 jobs are running, not restarted
#        3 unit tests or the rehearsal failed, not restarted · 4 the checks failed and the previous version is live again
# Environment: HUB_WEB_PORT (default 8790), HUB_WEB_RESTART (default ./restart-hub-web.sh; for test ports),
#          DEPLOY_ALLOW_PID (ignore only the conductor that started this), FORCE=1 (ignore running jobs), DEPLOY_NO_ROLLBACK=1 (do not go back),
#          DEPLOY_NO_REHEARSAL=1 (skip the rehearsal), DEPLOY_CHECKS / DEPLOY_STATE_FILE (see deploy_guard.py)
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
[ -d "$HOME/.local/node/bin" ] && export PATH="$HOME/.local/node/bin:$PATH"
cd "$(dirname "$0")"
PORT=${HUB_WEB_PORT:-8790}
RESTART=${HUB_WEB_RESTART:-./restart-hub-web.sh}
GUARD="python3 ../orchestration/deploy_guard.py"
local_token() {     # print the token only if this account listens on the port; otherwise only the reason, on stderr
  local t
  t=$(python3 ../orchestration/paths.py local-token 2>&1) && { printf '%s' "$t"; return 0; }
  echo "local read token not sent: ${t}" >&2
  return 1
}
get_state() {       # get_state TOKEN [curl options]: other accounts can read a command line, so curl gets the token through a pipe (printf is built in)
  local tok=$1; shift
  curl "$@" -H @<(printf 'X-Avalon-Local: %s\n' "$tok") "http://127.0.0.1:$PORT/api/state"
}
deploy_gate() {
  local dirty n tok
  if ! dirty=$(git --no-optional-locks status --porcelain --untracked-files=all -- .) || [ -n "$dirty" ]; then
    echo "NOT RESTARTED: hub-web has uncommitted changes or git status failed." >&2
    return 2
  fi
  if [ "${FORCE:-0}" = 1 ]; then
    return 0
  fi
  if ! tok=$(local_token) || ! n=$(get_state "$tok" -fsS -m 5 -H "X-Avalon-Deploy: 1" | python3 deploy_gate.py); then
    echo "NOT RESTARTED: could not verify running jobs." >&2
    return 2
  fi
  if [ "$n" != 0 ]; then
    echo "NOT RESTARTED: $n job(s) are running." >&2
    return 2
  fi
}

# The first deploy has no token file yet. Make it here: the gate reads it, and the rehearsal may not write in the state folder.
python3 ../orchestration/paths.py local-token create || { echo "NOT RESTARTED: could not create the local read token." >&2; exit 2; }
deploy_gate
python3 build.py
# Unit tests (../tests/run.sh, in the test sandbox) must pass. They are skipped if the code is still that of AVALON_PASSED_TREE (from the scheduler):
# that tree has passed the whole suite on main (../orchestration/test_loops.py deploy-skip).
# Every phase first prints "phase: …", so that after a timeout the end of the log says where it was stuck.
phase() { echo "phase: $* ($(date -u +%H:%M:%S) UTC)"; }
if skip=$(python3 ../orchestration/test_loops.py deploy-skip); then phase "tests skipped"; echo "$skip"
else
  phase "tests running (full suite in the test sandbox; it waits for the CPU slot with the deploy rank)"
  # fd 3 is this log: the line with the kind of isolation comes there before the tests start, whatever the result
  if ! { out=$(AVALON_CPU_RANK=deploy python3 ../orchestration/test_sandbox.py suite .. 3 2>&1); } 3>&1; then
    printf '%s\n' "$out" | tail -40 >&2
    echo "NOT DEPLOYED: unit tests failed or were not run (tests/run.sh). Nothing was restarted." >&2; exit 3
  fi
  phase "tests passed"; echo "tests ok: $(printf '%s\n' "$out" | grep -E '^Ran [0-9]+ tests?' | head -1)"
fi
preflight() {
python3 - <<'PY'
import importlib.util, sys
sys.path.insert(0, '.')
spec = importlib.util.spec_from_file_location('srv', 'server.py'); m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
st = m.build_state(); m.metrics_text(st)
print('preflight ok:', len(st['agents']), 'agents,', len(st['issues']), 'issues')
PY
}
phase "preflight"
preflight
phase "rehearsal"
# Rehearsal: a test site from this code on a free local port; restart only if every page answers. DEPLOY_NO_REHEARSAL=1 is for emergencies
if [ "${DEPLOY_NO_REHEARSAL:-0}" = 1 ]; then echo "rehearsal skipped (DEPLOY_NO_REHEARSAL=1): the new version was not test-run before restart."
elif rh=$(python3 rehearse.py 2>&1); then echo "$rh"
else echo "NOT DEPLOYED: rehearsal failed" >&2; printf '%s\n' "$rh" >&2; exit 3; fi
base=$($GUARD baseline 2>/dev/null || echo '[]')       # checks that already fail before the restart are not blamed on this deploy

restart_and_wait() {      # restart and wait for a 200; returns 0 = the site is back
  local tok
  $RESTART || return 1
  for i in 1 2 3 4 5 6 7 8 9 10; do
    sleep 1
    tok=$(local_token) || continue
    code=$(get_state "$tok" -s -o /dev/null -w '%{http_code}' || true)
    [ "$code" = 200 ] && return 0
  done
  return 1
}

deploy_gate
phase "restart"
if restart_and_wait; then site=1; echo "live: 200"; else site=0; fi
phase "checks"
if $GUARD verify "$base" "$site"; then
  $GUARD record
  [ "$PORT" = 8790 ] && { python3 ../orchestration/test_loops.py checks | tail -1 || true; }     # a test port must not write checks.json
  exit 0
fi
echo "DEPLOY FAILED its post-restart checks (last code: ${code:-none})." >&2
if [ "${DEPLOY_NO_ROLLBACK:-0}" = "1" ]; then
  echo "NOT ROLLED BACK (DEPLOY_NO_ROLLBACK=1). Check: journalctl --user -u hub-web -n 30" >&2; exit 1
fi
echo "Rolling back to the last good deploy: $($GUARD last)" >&2
if ! $GUARD rollback >&2; then
  echo "ROLLBACK NOT POSSIBLE (see above). The site may be down. Check: journalctl --user -u hub-web -n 30" >&2; exit 1
fi
python3 build.py
if restart_and_wait && DEPLOY_LIVE_CHECKS= $GUARD verify "$base" 1 >&2; then     # the old version cannot meet the contract's live checks
  $GUARD record
  echo "ROLLED BACK: the new version failed its checks, so the previous version is live again ($(git rev-parse --short HEAD)). The failed change is still in git history (reverted); see git log." >&2
  exit 4
fi
echo "ROLLBACK ALSO FAILED: the site is not healthy. Check: journalctl --user -u hub-web -n 30" >&2; exit 1
