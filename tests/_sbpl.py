"""A small reader of Seatbelt profiles for tests on Linux. It is a MODEL, not macOS: it answers "what would this profile decide?" for the
filters mac_sandbox.py uses, and refuses anything it does not know. Two readings of the order rule are kept, because public sources describe
both: `last` = the last matching rule counts; `named` = a rule that names the exact operation beats any wildcard rule (file-write-unlink over
file-write*), and only then the last one counts. A decision the tests rely on must be the same in both. mac_selfcheck.py asks the real thing."""
import re

TOKEN = re.compile(r'\s+|;[^\n]*|(?P<raw>#"[^"]*")|(?P<str>"(?:[^"\\]|\\.)*")|(?P<open>\()|(?P<close>\))|(?P<sym>[^\s()";]+)')


class Str(str):
    pass


def parse(text):
    stack, at = [[]], 0
    while at < len(text):
        m = TOKEN.match(text, at)
        assert m, f'cannot read {text[at:at + 40]!r}'
        at = m.end()
        kind = m.lastgroup
        if kind == 'open':
            stack.append([])
        elif kind == 'close':
            done = stack.pop()
            stack[-1].append(done)
        elif kind == 'raw':
            stack[-1].append(Str(m.group()[2:-1]))
        elif kind == 'str':
            stack[-1].append(Str(re.sub(r'\\(.)', r'\1', m.group()[1:-1])))
        elif kind == 'sym':
            stack[-1].append(m.group())
    assert len(stack) == 1, 'unbalanced brackets'
    return stack[0]


class Profile:
    OPS = {'default', 'process-exec', 'process-fork', 'signal', 'process-info*', 'process-info-pidinfo', 'sysctl-read', 'ipc-posix-sem', 'ipc-posix-shm', 'pseudo-tty',
           'file-read*', 'file-read-data', 'file-read-metadata', 'file-write*', 'file-write-data', 'file-write-create', 'file-write-unlink',
           'file-ioctl', 'file-map-executable', 'system-socket', 'network-outbound', 'network-bind', 'network-inbound', 'mach-lookup',
           'appleevent-send', 'job-creation', 'lsopen'}

    def __init__(self, text, params=()):
        self.params, self.rules = dict(params), []
        forms = parse(text)
        assert forms[0] == ['version', '1']
        for verdict, *rest in forms[1:]:
            assert verdict in ('allow', 'deny'), verdict
            ops = [x for x in rest if isinstance(x, str)]
            filters = [x for x in rest if isinstance(x, list)]
            assert ops and not set(ops) - self.OPS, set(ops) - self.OPS
            for op in ops:
                self.rules.append((verdict, op, filters))

    def text(self, x):
        if isinstance(x, list):
            assert x[0] == 'param', x
            return self.params[x[1]]
        assert isinstance(x, Str), x
        return x

    def hit(self, f, q):
        name, args = f[0], f[1:]
        path = q.get('path')
        if name == 'require-all':
            return all(self.hit(x, q) for x in args)
        if name == 'literal':
            return path is not None and path == self.text(args[0])
        if name == 'subpath':
            root = self.text(args[0])
            assert root.startswith('/') and not root.endswith('/'), root
            return path is not None and (path == root or path.startswith(root + '/'))
        if name == 'regex':
            return path is not None and re.search(self.text(args[0]), path) is not None
        if name == 'target':
            return q.get('target') == args[0]
        if name == 'extension':
            return q.get('extension') == self.text(args[0])
        if name in ('global-name', 'sysctl-name'):
            return q.get('name') == self.text(args[0])
        if name in ('global-name-prefix', 'sysctl-name-prefix'):
            return (q.get('name') or '').startswith(self.text(args[0]))
        if name == 'sysctl-name-regex':
            return re.search(self.text(args[0]), q.get('name') or '') is not None
        if name in ('local', 'remote'):
            if args[0] == 'ip':
                host = self.text(args[1]).split(':')[0]
                assert host in ('*', 'localhost'), host
                return 'host' in q and (host == '*' or q['host'] == 'localhost')
            assert args[0] == 'unix-socket', args
            return q.get('unix') is True and self.hit(args[1], q)
        if name in ('socket-domain', 'socket-protocol'):
            return q.get(name) == args[0]
        raise AssertionError(f'unknown filter {name}')

    def decide(self, op, **q):
        """True = allowed. Both readings of the order rule must agree."""
        last = named = None
        exact = False
        for verdict, rule_op, filters in self.rules:
            same = rule_op == op
            if not (same or rule_op == 'default' or (rule_op.endswith('*') and op.startswith(rule_op[:-1]))):
                continue
            if filters and not any(self.hit(f, q) for f in filters):
                continue
            if rule_op == 'default' and last is not None:
                continue
            last = verdict
            if same or not exact:
                named, exact = verdict, exact or same
        assert last == named, f'the two readings differ for {op} {q}: last={last} named={named}'
        return last == 'allow'
