"""Golden cases for the choice of a vendor: all input is frozen and decide.pick(log=False) is compared; AVALON_REGEN_GOLDEN=1 records again."""
import contextlib, json, os, sys, unittest, unittest.mock as mock; sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # find _util
import _util  # noqa: F401  replaces HOME first
import decide
G, KEYS, FX = f'{_util.CORE}/tests/golden/pick-cases.json', ('agent', 'model', 'model_choice', 'reason', 'skipped'), {n: _util.fixture_config(n, load=True) for n in ('policy.json', 'capabilities.json')}
def run(s, args, strict=False, direct=None, extra=None):
    files, cap, orig, gi, done = dict(FX, **{'providers.json': s['providers'], 'roster.json': {'agents': s['roster']}, 'logins.json': s['logins']}), [], decide._pick, decide._pick_inputs, []
    fakes = {'rjson': lambda p, d=None: files.get(os.path.basename(p), d), 'stats': lambda: [], 'outlook': lambda now=None: s['outlook'], '_estimates': lambda: (None, {}), 'tripped': lambda a, now=None: a in s['tripped'], 'verified_ok': lambda a: a not in s['unverified'], 'verified_why': lambda a: 'not verified (fixture)', 'blind_reason': lambda a, k, now=None: s['blind'].get(a), 'planned_refill': lambda *a, **k: None, 'ledger': lambda: [], 'model_tiers': lambda pol: s['tiers'], '_pick': lambda *a, **k: (cap.append(a[5]), orig(*a, **k))[1], 'MATRIX_OFF': '/nonexistent/model-matrix.off', **(extra or {})}
    mods = {'tune.load': lambda now=None: [], 'model_matrix.matrix': lambda notes=None: s['matrix'], 'time.time': lambda: s['now']}
    if strict:  # after gather, scoring and the choice of a model may not read the roster, outlook, ledger, tune, matrix, clock or file existence
        guard = lambda f: lambda *a, **k: (_ for _ in ()).throw(AssertionError('read after gather')) if done else f(*a, **k)
        fakes = dict({n: guard(fakes[n]) for n in ('model_tiers', 'outlook', 'ledger', 'rjson')}, _pick_inputs=lambda *a, **k: (gi(*a, **k), done.append(1))[0], **{n: v for n, v in fakes.items() if n not in ('model_tiers', 'outlook', 'ledger', 'rjson')})
        mods = dict({n: guard(f) for n, f in mods.items()}, **{'os.path.exists': guard(os.path.exists)})
    with contextlib.ExitStack() as st:
        [st.enter_context(mock.patch.object(decide, n, v)) for n, v in fakes.items()] + [st.enter_context(mock.patch(n, v)) for n, v in mods.items()]
        if direct is not None:  # pass the inputs read by gather straight to choose: the result must equal pick
            seen, a = [], dict({'kind': 'chore', 'env': 'hub', 'exclude': (), 'busy': (), 'public': False, 'grade': None}, **args)
            st.enter_context(mock.patch.object(decide, '_pick_inputs', lambda *x, **k: (seen.append(gi(*x, **k)), seen[-1])[1]))
            out, c2 = decide.pick(log=False, **args), {'skipped': {}, 'top': None}
            direct.append((out, cap[0], decide.choose(seen[0], a['kind'], a['env'], a['exclude'], a['busy'], a['public'], a['grade'], seen[0]['now'], c2), c2, seen[0], a))
            return
        return json.loads(json.dumps({k: o.get(k) for o in [dict(decide.pick(log=False, **args), skipped=cap[0]['skipped'])] for k in KEYS}))
class TestPickGolden(unittest.TestCase):
    def test_cases(self):
        g, regen = json.load(open(G)), os.environ.get('AVALON_REGEN_GOLDEN')
        for c in g['cases']:
            got = run(dict(g['base'], **c.get('over', {})), c['args'])
            c['out'] = got if regen else c.get('out')
            with self.subTest(c['name']): self.assertEqual(got, c['out'])
        if regen: json.dump(g, open(G, 'w'), ensure_ascii=False, separators=(',', ':'))
    def test_model_choice_uses_only_gathered_inputs(self):
        g = json.load(open(G))
        for c in g['cases']:
            with self.subTest(c['name']): self.assertEqual(run(dict(g['base'], **c.get('over', {})), c['args'], strict=True), c['out'])
    def test_choose_direct_matches_pick(self):
        g = json.load(open(G))
        for c in g['cases']:
            d = []; run(dict(g['base'], **c.get('over', {})), c['args'], direct=d); out, ctx, got, c2 = d[0][:4]
            with self.subTest(c['name']):
                self.assertEqual(got, {k: v for k, v in out.items() if k not in ('model_source', 'effort')}); self.assertEqual(c2, ctx)

class _NoEnv(dict):
    def _no(self, *a, **k): raise AssertionError('os.environ touched in choose')
    __getitem__ = __contains__ = __iter__ = __len__ = get = keys = items = values = _no
class TestChoosePure(unittest.TestCase):
    def cases(self):
        g = json.load(open(G)); self.assertGreaterEqual(len(g['cases']), 12)
        for c in g['cases']:
            d = []; run(dict(g['base'], **c.get('over', {})), c['args'], direct=d); yield c['name'], d[0]
    def choose(self, inp, a):
        ctx = {'skipped': {}, 'top': None}; return decide.choose(inp, a['kind'], a['env'], a['exclude'], a['busy'], a['public'], a['grade'], inp['now'], ctx), ctx
    def test_pure_and_deterministic(self):  # purity (I/O, clock, environment) and determinism are checked together
        boom = lambda *x, **k: (_ for _ in ()).throw(AssertionError('I/O or clock in choose'))
        for name, (_, _, want, wctx, inp, a) in self.cases():
            with mock.patch('builtins.open', boom), mock.patch('time.time', boom), mock.patch.object(os, 'environ', _NoEnv()):
                res = [self.choose(inp, a) for _ in range(2)]
            with self.subTest(name): self.assertEqual(res[0], res[1]); self.assertEqual(res[0], (want, wctx))
    def test_pure(self):  # gather is done: choose may not touch I/O, the environment, the clock or child processes
        boom = lambda *x, **k: (_ for _ in ()).throw(AssertionError('I/O, clock or subprocess in choose'))
        class _Dt(__import__('datetime').datetime):
            now = utcnow = today = classmethod(boom)
        bans = ('builtins.open', 'time.time', 'time.monotonic', 'os.getenv', 'subprocess.run', 'subprocess.Popen')
        for name, (_, _, want, wctx, inp, a) in self.cases():
            with contextlib.ExitStack() as st:
                [st.enter_context(mock.patch(n, boom)) for n in bans]
                st.enter_context(mock.patch('datetime.datetime', _Dt)); st.enter_context(mock.patch.object(os, 'environ', _NoEnv()))
                got = self.choose(inp, a)
            with self.subTest(name): self.assertEqual(got, (want, wctx))
    def test_deterministic(self):
        for name, (_, _, want, wctx, inp, a) in self.cases():
            with self.subTest(name): self.assertEqual(self.choose(inp, a), self.choose(inp, a))

class TestBreakerReadAtTurn(unittest.TestCase):
    """Codex's third failure is recorded while Claude's cost is estimated: it must count when Codex's turn comes, not the old value."""
    def setUp(self):
        g = json.load(open(G)); self.s = s = json.loads(json.dumps(g['base'])); now = s['now']
        cx = next(r for r in s['roster'] if r['agent'] == 'codex')
        cx['quota'] = {'checked_at': now, 'windows': [{'name': 'week', 'used_pct': 5, 'resets_at': now + 2 * 86400}, {'name': '5h', 'used_pct': 0, 'resets_at': now + 7200}]}
        self.args = {'kind': 'research', 'exclude': ['gemini', 'agclaude', 'aistudio']}
    def est(self, flip):
        s, calls = self.s, []
        class E:
            def week_reserve(self, *a, **k): raise RuntimeError('fixture: use policy reserve')
            def fit_check(self, a, *x):
                calls.append(a)
                if flip and a == 'claude': s['tripped'].append('codex')   # Codex's third failure is recorded while the cost of Claude is estimated
                return True, None
        return {'_estimates': lambda: (E(), {})}, calls
    def test_baseline_codex_wins(self):
        ex, calls = self.est(False)
        out = run(self.s, self.args, extra=ex)
        self.assertEqual(out['agent'], 'codex'); self.assertLess(calls.index('claude'), calls.index('codex'))
    def test_trip_during_claude_turn_is_seen(self):
        ex, _ = self.est(True)
        out = run(self.s, self.args, extra=ex)
        self.assertEqual(out['agent'], 'claude')
        self.assertEqual(out['skipped'].get('codex'), 'paused: last 3 jobs failed')


class TestEstimatesMissingStaysPure(unittest.TestCase):
    """estimates.json does not exist yet and Claude is ready at 40% of the week with a reset in 4 days: the estimate for the weekly reserve looks
    up the quota pool. choose may not open providers / logins for that; gather must have looked it up."""
    def test_no_file_read_in_choose(self):
        import estimate
        g = json.load(open(G)); s = json.loads(json.dumps(g['base'])); now = s['now']
        cl = next(r for r in s['roster'] if r['agent'] == 'claude')
        self.assertEqual(cl['quota']['windows'][0], {'name': 'week', 'used_pct': 40, 'resets_at': now + 4 * 86400})
        files = {'providers.json': s['providers'], 'logins.json': s['logins']}
        reads = []
        def fake_rjson(p, d=None):
            reads.append(os.path.basename(p)); return files.get(os.path.basename(p), d)
        d = []
        with mock.patch.object(estimate, 'rjson', fake_rjson):
            run(s, {'kind': 'chore'}, direct=d, extra={'_estimates': lambda: (estimate, {})})
            inp, a = d[0][4], d[0][5]
            self.assertIn('providers.json', reads)            # gather looked up the quota pool
            reads.clear()
            boom = lambda *x, **k: (_ for _ in ()).throw(AssertionError('I/O in choose'))
            with mock.patch('builtins.open', boom), mock.patch('time.time', boom):
                ctx = {'skipped': {}, 'top': None}
                got = decide.choose(inp, a['kind'], a['env'], a['exclude'], a['busy'], a['public'], a['grade'], inp['now'], ctx)
        self.assertEqual(reads, [])
        self.assertEqual(got, d[0][2])
        self.assertTrue(all(inp['est']['agents'].get(x['agent']) for x in s['roster']))


class TestRealEstimatesStayPure(unittest.TestCase):
    """Every golden case with real estimates: with files, clock and environment blocked, choose gives the same result and hides no AssertionError."""
    def test_all_cases_real_estimate_no_swallowed_errors(self):
        import estimate
        g = json.load(open(G)); caught = []
        boom = lambda *x, **k: (_ for _ in ()).throw(AssertionError('I/O or clock in choose'))
        real_fit = estimate.fit_check
        def spy(*a, **k):
            try: return real_fit(*a, **k)
            except AssertionError as e: caught.append(str(e)); raise
        for c in g['cases']:
            s, d = dict(g['base'], **c.get('over', {})), []
            files = {'providers.json': s['providers'], 'logins.json': s['logins']}
            with mock.patch.object(estimate, 'rjson', lambda p, d=None: files.get(os.path.basename(p), d)):
                run(s, c['args'], direct=d, extra={'_estimates': lambda: (estimate, {})})
                inp, a = d[0][4], d[0][5]
                with mock.patch.object(estimate, 'fit_check', spy), mock.patch('builtins.open', boom), mock.patch('time.time', boom), mock.patch.object(os, 'environ', _NoEnv()):
                    got = decide.choose(inp, a['kind'], a['env'], a['exclude'], a['busy'], a['public'], a['grade'], inp['now'], {'skipped': {}, 'top': None})
            with self.subTest(c['name']): self.assertEqual(got, d[0][2])
        self.assertEqual(caught, [])
