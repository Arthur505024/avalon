#!/usr/bin/env bash
# Run all unit tests (tests/test_*.py, standard library unittest). Exit code is not 0 on failure.
# HOME becomes a temporary folder that is deleted at the end: tests never touch real state, settings or data (see orchestration/paths.py).
#   tests/run.sh                 everything
#   tests/run.sh -k vault        only tests whose name contains "vault"
#   tests/run.sh tests/test_a.py orchestration/tests/test_b.py
#                                only these files (paths from the repository root; an argument that ends in .py is a file).
#                                A side with no listed file is skipped, not failed; a missing file is an error. Works with -k
set -uo pipefail
# Take a test slot first (see docs/test-slot.md): wait when busy, later run only the selected tests; a call that already has a slot goes on.
W="$(dirname "$0")/../orchestration/test_select.py"
[ "${AVALON_TEST_SLOT_PID:-}" = "$$" ] || [ ! -f "$W" ] || exec python3 "$W" run "$0" "$@"
cd "$(dirname "$0")"
# RUN is this run's temporary folder. HOME and TMPDIR are inside it, so everything from tempfile lands there and goes away at the end.
# Without it, tests fill /tmp with leftovers. Only RUN is deleted, nothing outside it.
RUN=$(mktemp -d -t avalon-tests-XXXXXX) || exit 1
T="$RUN/home"
mkdir -p "$T" "$RUN/tmp"
trap 'rm -rf "$RUN"' EXIT
trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM   # run the EXIT clean-up on these signals too
# SIGKILL (scheduler timeout) skips the trap, so a watcher outside the process tree waits for this bash to end and then deletes RUN.
python3 - "$$" "$RUN" <<'PY' || true
import os, select, shutil, sys
pid, run = int(sys.argv[1]), sys.argv[2]
try:
    fd = os.pidfd_open(pid)
except OSError:
    fd = None                                   # already gone: delete at once
if os.fork():
    os._exit(0)                                 # the first level returns at once; the second is adopted by init, outside the tests
os.setsid()
if os.fork():
    os._exit(0)
null = os.open(os.devnull, os.O_RDWR)
for i in (0, 1, 2):
    os.dup2(null, i)
os.closerange(3, 65536) if fd is None else (os.closerange(3, fd), os.closerange(fd + 1, 65536))  # release the lock of the test slot and the output
if fd is not None:
    select.select([fd], [], [])
shutil.rmtree(run, ignore_errors=True)
PY
export TMPDIR="$RUN/tmp"
export AVALON_TESTS_RUNNING=1          # "Unit tests" in checks.py sees this and does not run the tests inside the tests
rc=0
LIM="${AVALON_TEST_TIMEOUT_S:-900}"
case "$LIM" in ''|*[!0-9]*) LIM=900;; esac
END=$(( $(date +%s) + LIM ))           # one deadline for the whole call: with several files, each part gets only the time that is left
FILES=(); PASS=()
for a in "$@"; do
  case "$a" in *.py|*.py::*) FILES+=("$a");; *) PASS+=("$a");; esac
done
for f in "${FILES[@]}"; do
  p="${f%%::*}"
  [ -f "../$p" ] || { echo "找不到測試檔: $p" >&2; exit 2; }
  case "$p" in tests/*|orchestration/tests/*) ;; *) echo "不在 tests/ 或 orchestration/tests/: $p" >&2; exit 2;; esac
  [ "$p" = "$f" ] || [ -n "${f#*::}" ] || { echo "空的測試類別: $f" >&2; exit 2; }
done

# run.sh is also copied and run alone. A Linux subreaper adopts the descendants that outlive the leading process,
# also when the unittest watchdog exits first or a child has opened its own session.
test_batch() {
  python3 -c '
import ctypes, os, signal, subprocess, sys
from pathlib import Path

prctl = ctypes.CDLL(None, use_errno=True).prctl
if prctl(36, 1, 0, 0, 0):                     # Linux PR_SET_CHILD_SUBREAPER
    err = ctypes.get_errno()
    raise OSError(err, os.strerror(err))

def terminate(sig, _):
    raise SystemExit(128 + sig)

def reap_children():
    parent = os.getpid()
    while True:
        try:
            if os.waitpid(-1, os.WNOHANG)[0]:
                continue
        except ChildProcessError:
            return
        for path in Path("/proc").glob("[0-9]*/stat"):
            try:
                fields = path.read_bytes().rsplit(b")", 1)[1].split()
                if int(fields[1]) != parent:
                    continue
            except (OSError, IndexError):
                continue
            pid = int(path.parent.name)
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)

signal.signal(signal.SIGTERM, terminate)
signal.signal(signal.SIGINT, terminate)
try:
    proc = subprocess.Popen(sys.argv[1:])
    # Reap adopted children while unittest is still running. A test may need
    # to verify that a killed grandchild has already disappeared from /proc.
    while True:
        pid, status = os.waitpid(-1, 0)
        if pid == proc.pid:
            proc.returncode = rc = os.waitstatus_to_exitcode(status)
            break
finally:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    reap_children()
sys.exit(rc if rc >= 0 else 128 - rc)
' "$@"
}

run_one() {
  local py_dir="$1"; shift
  local -a pyenv=()
  [ -n "$py_dir" ] && pyenv=(env "PYTHONPATH=$py_dir${PYTHONPATH:+:$PYTHONPATH}")
  left=$(( END - $(date +%s) ))
  [ "$left" -gt 0 ] || { echo "Timeout: test limit ${LIM} s used up; skipped the rest" >&2; rc=124; return 1; }
  # The watchdog may end unittest first. The outer process adopts and cleans up what is left, whatever timeout's exit code is.
  HOME="$T" AVALON_TEST_TIMEOUT_S="$left" test_batch \
    timeout -k 10 "$left" ${pyenv[@]+"${pyenv[@]}"} python3 -W ignore::ResourceWarning -m unittest "$@" ${PASS[@]+"${PASS[@]}"}
  r=$?
  [ "$r" -eq 5 ] && [ "${#PASS[@]}" -gt 0 ] && r=0
  [ "$r" -ne 0 ] && rc=$r
  return 0
}

# The limit: AVALON_TEST_TIMEOUT_S, or 900 seconds, about 4 normal runs (orchestration/test_duration.py reads this number).
if [ "${#FILES[@]}" -gt 0 ]; then
  for f in "${FILES[@]}"; do
    p="${f%%::*}"
    case "$p" in tests/*) d=.;; *) d="../$(dirname "$p")";; esac
    if [ "$p" != "$f" ]; then
      mod="$(basename "$p" .py)"
      targets=()
      IFS=, read -ra parts <<< "${f#*::}"
      for c in "${parts[@]}"; do
        [ -n "$c" ] && targets+=("${mod}.${c}")
      done
      [ "${#targets[@]}" -gt 0 ] || { echo "空的測試類別: $f" >&2; exit 2; }
      run_one "$d" "${targets[@]}" || break
    else
      run_one "" discover -s "$d" -t "$d" -p "$(basename "$p")" || break
    fi
  done
else
  for d in . ../orchestration/tests; do
    [ -d "$d" ] || continue
    run_one "" discover -s "$d" -t "$d" -p 'test_*.py' || break
  done
fi
exit $rc
