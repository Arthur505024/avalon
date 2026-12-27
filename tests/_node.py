"""One node process for the tests that evaluate pure functions cut out of a page: about 80 `node -e` starts became one.
Every call gets a fresh context (nothing carries over); a syntax or runtime error fails the calling test with node's own text."""
import atexit, json, subprocess, threading

SERVER = r'''
const vm = require('vm');
require('readline').createInterface({input: process.stdin}).on('line', line => {
  const out = []; let error = null;
  try { vm.runInNewContext(JSON.parse(line), {console: {log: (...a) => out.push(a.join(' '))}}, {timeout: 20000}); }
  catch (e) { error = String(e && e.stack || e); }
  process.stdout.write(JSON.stringify({out: out.join('\n'), error}) + '\n');
});
'''
_procs, _lock = {}, threading.Lock()


def _close(proc):
    proc.stdin.close()
    proc.wait(10)
    proc.stdout.close()


def evaluate(node, code):
    """What `node -e code` prints, parsed as JSON."""
    with _lock:
        proc = _procs.get(node)
        if proc is None or proc.poll() is not None:
            proc = _procs[node] = subprocess.Popen([node, '-e', SERVER], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            atexit.register(_close, proc)
        proc.stdin.write(json.dumps(code) + '\n')
        proc.stdin.flush()
        line = proc.stdout.readline()
    assert line, 'node exited'
    answer = json.loads(line)
    assert answer['error'] is None, answer['error']
    return json.loads(answer['out'])
