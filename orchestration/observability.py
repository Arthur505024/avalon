"""Tracing and metrics (at the end of the file). Only this file imports OpenTelemetry, and only when observability.json says so (default: off).

Off, or packages missing: no import, no change of state files, same behaviour. On but missing: one warning in the action log.
One trace per card: its W3C traceparent is stored at the start (st['trace']), so that all ticks and processes use the same trace.
Steps become spans from their noted times. At the end the ledger gives a span per job (model, vendor, tokens, seconds, dollars) and the root span.
Names follow the GenAI conventions of OpenTelemetry (gen_ai.*), else avalon.*. Export: OTLP over HTTP.
"""
import json, os, re, secrets, sys, time

import paths

HERE = os.path.dirname(os.path.realpath(__file__))
CONFIG = os.path.join(HERE, 'observability.json')
MARKER = 'observability-missing.warned'          # on, but packages missing: warn once
TP_RE = re.compile(r'00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}')
_SDK = {}                                        # loaded once per process: {'tracer', 'ids', 'prop', 'otel'} or {'missing': reason}


def config():
    try:
        with open(CONFIG) as f:
            c = json.load(f)
        return c if isinstance(c, dict) else {}
    except (OSError, ValueError):
        return {}


def enabled():
    return config().get('enabled') is True


def _load():
    """Import only when it is switched on: the SDK objects or None. The venv goes into sys.path only then."""
    if _SDK:
        return None if 'missing' in _SDK else _SDK
    c = config()
    venv = os.path.expanduser(c.get('venv') or '')
    if venv:
        sys.path.extend(p for p in sorted(_glob_site(venv)) if p not in sys.path)
    try:
        from opentelemetry import trace as otel
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.trace.id_generator import RandomIdGenerator
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
    except Exception as e:                       # ImportError or broken packages: as if not installed
        _SDK['missing'] = f'{type(e).__name__}: {e}'[:300]
        return None

    class Ids(RandomIdGenerator):                # the root span needs the ids that were stored at the start
        fixed = None
        def generate_trace_id(self):
            return self.fixed[0] if self.fixed else super().generate_trace_id()
        def generate_span_id(self):
            v, self.fixed = (self.fixed[1] if self.fixed else None), None
            return v or super().generate_span_id()

    ids = Ids()
    prov = TracerProvider(resource=Resource.create({'service.name': c.get('service_name') or 'avalon-scheduler'}), id_generator=ids)
    prov.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=c.get('endpoint') or 'http://127.0.0.1:4318/v1/traces',
                                                                timeout=int(c.get('timeout_s') or 5))))
    _SDK.update(tracer=prov.get_tracer('avalon.quest_runner'), ids=ids, prop=TraceContextTextMapPropagator(), otel=otel, provider=prov)
    with_marker = os.path.join(paths.STATE, MARKER)
    if os.path.exists(with_marker):              # installed now: warn again if it breaks later
        os.remove(with_marker)
    return _SDK


def _glob_site(venv):
    import glob
    return glob.glob(os.path.join(venv, 'lib', 'python3*', 'site-packages'))


def warnings(now=None):
    """For the tick: one action when tracing is on but not installed, only once; else []."""
    if not enabled() or _load():
        return []
    mark = os.path.join(paths.STATE, MARKER)
    if os.path.exists(mark):
        return []
    os.makedirs(paths.STATE, exist_ok=True)
    with open(mark, 'w') as f:
        f.write(str(int(now or time.time())))
    return [{'id': None, 'action': 'warn', 'step': 'observability',
             'reason': f'tracing is enabled but the OpenTelemetry SDK is not available; no traces sent ({_SDK.get("missing")})'}]


def begin(st):
    """At the start of a card: store its traceparent (id of the root span), when tracing works."""
    if enabled() and _load() and not st.get('trace'):
        st['trace'] = {'traceparent': f'00-{secrets.token_hex(16)}-{secrets.token_hex(8)}-01', 'started': st.get('started')}


def traceparent(st):
    """TRACEPARENT for child processes, or None."""
    tp = (st.get('trace') or {}).get('traceparent')
    return tp if isinstance(tp, str) and TP_RE.fullmatch(tp) else None


def _ns(t):
    return int(float(t) * 1e9)


def _span(sdk, st, name, start, end, attrs, root=False):
    tp = traceparent(st)
    if not tp:
        return
    if root:
        tid, sid = TP_RE.fullmatch(tp).groups()
        sdk['ids'].fixed = (int(tid, 16), int(sid, 16))
        ctx = None
    else:
        ctx = sdk['prop'].extract({'traceparent': tp})
    span = sdk['tracer'].start_span(name, context=ctx, start_time=_ns(start), attributes={
        k: v for k, v in attrs.items() if isinstance(v, (str, bool, int, float)) and v is not None})
    span.end(end_time=_ns(max(float(end), float(start))))


def step(st, row):
    """A step (row of stages) has ended: make a span from its times, and count its seconds when metrics are on. Errors do not stop the card."""
    record_step(row)
    if not traceparent(st) or not enabled() or not (sdk := _load()):
        return
    try:
        _span(sdk, st, f'step {row.get("step")}', row['started'], row['ended'], {
            'avalon.quest.id': st.get('id'), 'avalon.step': row.get('step'), 'avalon.round': row.get('round'),
            'avalon.actor': row.get('actor'), 'avalon.outcome': row.get('outcome'), 'avalon.seconds': row.get('seconds')})
    except Exception:
        pass


def call_attrs(s):
    """One job of the ledger -> attributes of its span (GenAI conventions and avalon.*)."""
    tok = s.get('tokens') or {}
    return {'gen_ai.operation.name': 'invoke_agent', 'gen_ai.provider.name': s.get('provider'),
            'gen_ai.request.model': s.get('model'), 'gen_ai.usage.input_tokens': tok.get('input'),
            'gen_ai.usage.output_tokens': tok.get('output'), 'avalon.usage.thinking_tokens': tok.get('thinking'),
            'avalon.usage.cache_read_tokens': tok.get('cache_read'), 'avalon.usage.cache_write_tokens': tok.get('cache_write'),
            'avalon.step': s.get('step'), 'avalon.round': s.get('round'), 'avalon.seconds': s.get('seconds'),
            'avalon.cost.equiv_usd': s.get('equiv_usd'), 'avalon.plan': s.get('plan'), 'avalon.exit': s.get('exit')}


def close(st, now=None):
    """End of a card: one span per job in the ledger, then the root span with the id stored at the start. An error does not stop the end.
    With metrics on, tokens and dollars of the ledger are added up too."""
    record_calls(st)
    if not traceparent(st) or not enabled() or not (sdk := _load()):
        return
    try:
        end = now or time.time()
        led = st.get('ledger') or {}
        for s in led.get('steps') or []:
            if isinstance(s.get('ts'), (int, float)):
                _span(sdk, st, f'{s.get("step")} {s.get("model") or s.get("provider") or ""}'.strip(), s['ts'],
                      s['ts'] + float(s.get('seconds') or 0), dict(call_attrs(s), **{'avalon.quest.id': st.get('id')}))
        _span(sdk, st, f'quest {st.get("id")}', st.get('started') or end, end, {
            'avalon.quest.id': st.get('id'), 'avalon.quest.grade': st.get('grade'), 'avalon.quest.final_step': st.get('step'),
            'avalon.round': st.get('round'), 'avalon.cost.equiv_usd': led.get('equiv_usd_total'),
            'avalon.seconds': int(end - (st.get('started') or end))}, root=True)
        sdk['provider'].force_flush(timeout_millis=int(config().get('timeout_s') or 5) * 1000)
    except Exception:
        pass


# ---------- Metrics for Prometheus, only with metrics=true in the same settings (default: off) ----------
# The scheduler is a short process every minute and cannot serve HTTP. So the counters are kept in <STATE>/metrics/counters.json (under a lock),
# and at the end of each tick <STATE>/metrics/avalon.prom is replaced; the textfile collector of the node exporter reads it.
STEP_BUCKETS = (30, 60, 300, 900, 1800, 3600, 7200, 14400)
TOKEN_KINDS = ('input', 'output', 'thinking', 'cache_read', 'cache_write')
SEP = '\x1f'                                     # joins label values into one JSON key


def metrics_enabled():
    return config().get('metrics') is True


def metrics_dir():
    return os.path.join(paths.STATE, 'metrics')


def _bump(fn):
    """With metrics on: lock the counters, let fn(dict) change them, write them. An error does not stop the caller."""
    if not metrics_enabled():
        return
    import fcntl
    try:
        d = metrics_dir()
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, 'counters.json')
        with open(path + '.lock', 'a') as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                with open(path) as f:
                    c = json.load(f)
            except (OSError, ValueError):
                c = {}
            c = c if isinstance(c, dict) else {}
            fn(c)
            with open(path + '.tmp', 'w') as f:
                json.dump(c, f)
            os.replace(path + '.tmp', path)
    except Exception as e:
        print(f'metrics update failed: {e}', file=sys.stderr)


def _add(c, family, key, v=1):
    fam = c.setdefault(family, {})
    fam[key] = fam.get(key, 0) + v


def record_step(row):
    """A step has ended: put its seconds into the histogram (buckets, sum and count per step)."""
    def fn(c):
        s, sec = str(row.get('step') or 'unknown'), float(row.get('seconds') or 0)
        h = c.setdefault('steps', {}).setdefault(s, {'b': [0] * len(STEP_BUCKETS), 'sum': 0, 'count': 0})
        for i, le in enumerate(STEP_BUCKETS):
            h['b'][i] += sec <= le
        h['sum'] += sec
        h['count'] += 1
    _bump(fn)


def record_calls(st):
    """End of a card: add up tokens and API-equivalent dollars of its jobs by vendor and model.
    Each ledger counts once: when a parked card ends a second time, it brings back the same ledger (same id, start and end)."""
    led = st.get('ledger') or {}
    rows = [s for s in led.get('steps') or [] if isinstance(s, dict)]
    mark = f'{led.get("id") or st.get("id")}{SEP}{led.get("since")}{SEP}{led.get("until")}'
    def fn(c):
        seen = c.setdefault('counted', [])
        if mark in seen:
            return
        seen.append(mark)
        del seen[:-5000]                         # the newest only, or the file would grow for ever
        for s in rows:
            pm = f'{s.get("provider") or "unknown"}{SEP}{s.get("model") or "unknown"}'
            for k, v in (s.get('tokens') or {}).items():
                if k in TOKEN_KINDS and isinstance(v, (int, float)) and v > 0:
                    _add(c, 'tokens', f'{pm}{SEP}{k}', v)
            if isinstance(s.get('equiv_usd'), (int, float)):
                _add(c, 'usd', pm, s['equiv_usd'])
    if rows:
        _bump(fn)


def record_tick(acts):
    """Actions of this tick: starts (start, adopt), merges, parks by cause."""
    def fn(c):
        for a in acts:
            act = a.get('action')
            if act in ('start', 'adopt'):
                _add(c, 'starts', act)
            elif act == 'merge':
                _add(c, 'merges', 'merge')
            elif act == 'park':
                _add(c, 'parks', str(a.get('cause') or 'other'))
    _bump(fn)


def _esc(v):
    return str(v).replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n')


def _labels(names, key, extra=()):
    vals = key.split(SEP) if names else []
    pairs = list(zip(names, vals)) + list(extra)
    return '{' + ','.join(f'{n}="{_esc(v)}"' for n, v in pairs) + '}' if pairs else ''


def _num(v):
    return repr(float(v)) if isinstance(v, float) else str(int(v))


def render(c, gauges):
    out = []
    def fam(name, typ, help_, labels, data):
        out.extend([f'# HELP {name} {help_}', f'# TYPE {name} {typ}'])
        for k in sorted(data or {}):
            out.append(f'{name}{_labels(labels, k)} {_num(data[k])}')
    fam('avalon_quest_starts_total', 'counter', 'Quests started by the scheduler (kind=start or adopt).', ('kind',), c.get('starts'))
    fam('avalon_quest_merges_total', 'counter', 'Quest branches merged.', (), {'': (c.get('merges') or {}).get('merge', 0)})
    fam('avalon_quest_parks_total', 'counter', 'Quests parked, by failure cause.', ('cause',), c.get('parks'))
    out.extend(['# HELP avalon_step_duration_seconds Seconds each quest step took.', '# TYPE avalon_step_duration_seconds histogram'])
    for s in sorted(c.get('steps') or {}):
        h = c['steps'][s]
        for le, n in zip(STEP_BUCKETS, h['b']):
            out.append(f'avalon_step_duration_seconds_bucket{_labels(("step",), s, [("le", le)])} {n}')
        out.append(f'avalon_step_duration_seconds_bucket{_labels(("step",), s, [("le", "+Inf")])} {h["count"]}')
        out.append(f'avalon_step_duration_seconds_sum{_labels(("step",), s)} {_num(float(h["sum"]))}')
        out.append(f'avalon_step_duration_seconds_count{_labels(("step",), s)} {h["count"]}')
    fam('avalon_tokens_total', 'counter', 'Model tokens used by dispatched work, by vendor, model and token type.',
        ('provider', 'model', 'type'), c.get('tokens'))
    fam('avalon_api_equivalent_usd_total', 'counter', 'API-equivalent cost in US dollars, by vendor and model.',
        ('provider', 'model'), {k: float(v) for k, v in (c.get('usd') or {}).items()})
    for name, help_ in (('avalon_slots_used', 'Live work slots in use.'), ('avalon_slots_limit', 'Live work slot limit.'),
                        ('avalon_queue_length', 'Quests waiting in the queue.'),
                        ('avalon_last_tick_timestamp_seconds', 'Unix time of the last scheduler tick.')):
        if gauges.get(name) is not None:
            fam(name, 'gauge', help_, (), {'': gauges[name]})
    return '\n'.join(out) + '\n'


def write_metrics(gauges):
    """End of a tick: replace <STATE>/metrics/avalon.prom in one step, so that the collector never reads half a file. Writes nothing when off."""
    if not metrics_enabled():
        return None
    d = metrics_dir()
    os.makedirs(d, exist_ok=True)
    try:
        with open(os.path.join(d, 'counters.json')) as f:
            c = json.load(f)
    except (OSError, ValueError):
        c = {}
    path = os.path.join(d, 'avalon.prom')
    tmp = os.path.join(d, f'.avalon.prom.{os.getpid()}.tmp')    # does not end in .prom: the collector ignores it
    with open(tmp, 'w') as f:
        f.write(render(c if isinstance(c, dict) else {}, gauges))
    os.replace(tmp, path)
    return path
