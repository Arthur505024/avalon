"""Review step: choose the reviewer, run the review, read the verdict, and ask the owner when it does not settle.
Runner names are written R.<name>, also between functions of this file, because tests patch them on quest_runner."""
import contextlib, os, re, time, importlib
import quest_runner as R
from steps.scope import scope_answer

# ---------- What the branch changed: names, line counts and the text for the review ----------
NAMES = ('--name-only', '--no-renames', '-z', '--ignore-submodules=none')
# Diff text that no git setting of the user and no attributes file changes; content that git takes for binary needs --text as well
SHOW = ('-M', '--no-ext-diff', '--no-textconv', '--no-color', '--src-prefix=a/', '--dst-prefix=b/', '--ignore-submodules=none',
        '--submodule=short', '--diff-algorithm=myers', '--inter-hunk-context=0')
# Source code and text by name; every other file that git takes for binary is named in the review, not shown
TEXT_NAME = re.compile(
    r'(?is)\.(?:py[iwx]?|ipynb|[cm]?[jt]sx?|vue|svelte|astro|x?html?|s?css|sass|less|json[c5l]?|ndjson|ya?ml|toml|ini|cfg|conf|cnf|config|env|properties'
    r'|xml|xslt?|xsd|svg|plist|mdx?|markdown|rst|adoc|te?xt?|tex|csv|tsv|log|lock|diff|patch|(?:ba|z|fi|k|c)?sh|ps[md]?1|bat|cmd|awk|sed|p[lm]|t|rb|erb|rake'
    r'|gemspec|php\d?|phtml|lua|tcl|r|jl|go|mod|sum|rs|[ch]|cc|cpp|cxx|hh|hpp|hxx|inc|mm?|cs|csproj|sln|java|kts?|groovy|gradle|scala|sbt|clj[cs]?|edn|exs?'
    r'|erl|hrl|hs|mli?|fs[ix]?|swift|dart|zig|nim|v|sv|vhdl?|asm|s|vbs?|pas|d|coffee|el|lisp|scm|rkt|sql|graphql|gql|proto|thrift|tf|tfvars|hcl|nix|bzl|cmake'
    r'|mk|mak|make|service|timer|socket|desktop|in|tmpl|tpl|template|j2|jinja2?|ejs|hbs|mustache|liquid|pug|haml|pot?|srt|vtt'
    r'|webmanifest|reg|strings|pbxproj|applescript|f\d\d|sol|glsl|vert|frag'
    r'|jspx?|aspx?|cshtml|razor|prisma|elm|cr|ino|bats|tcsh|jsonnet|rego|bicep|f|for|ad[abs]|cob|cbl|cls|hta|wsf|command|mdc|mdown|rmd|org|bib|geojson'
    r'|twig|njk|styl|slim|qml|xaml|resx|xib|storyboard|m4|ac|am|ld|dtsi?|bazel|build|podspec|cabal|vala|feature|rules|path|mount|target|ics|eml|vcf)\Z'
    r'|(?:^|/)(?:[^/]*(?:make|docker|container|jenkins|vagrant|proc|rake|gem|just|brew|pip|caddy|pod|tilt|snake|fast|guard)file(?:\.[^/]*)?|BUILD|WORKSPACE|CODEOWNERS|LICEN[CS]E|README'
    r'|NOTICE|AUTHORS|CHANGELOG|COPYING|TODO|VERSION|hosts|crontab|\.env[^/]*|\.ht(?:access|passwd)|\.mailmap|\.[^/]*versions?|\.git(?:ignore|attributes|modules|keep)|\.[^/]*(?:ignore|rc|profile|config))\Z')

def storable(f):
    """A file name or a diff for JSON files and for people: a byte that is not UTF-8 (0xFF) is written \ufffd[FF]. All else stays as it is, only a
    \ufffd[ that was there before becomes \ufffd[FFFD][ : two different texts never look the same."""
    return re.sub(r'[\udc80-\udcff]', lambda m: f'\ufffd[{ord(m[0]) - 0xDC00:X}]', f.replace('\ufffd[', '\ufffd[FFFD]['))

def one_line(s):
    """Text in a reason: line breaks of every kind and other invisible characters written out."""
    return ''.join(c if c.isprintable() else c.encode('unicode_escape').decode() for c in s)

def shown(f, real=True):
    """A file name in a reason or a prompt, on one line. A backslash in the name is written twice: \\n is a line break. real=False: a name from st['files']."""
    return one_line((storable(f) if real else f).replace('\\', '\\\\'))

def literal(f):
    """This one file, for git: * ? [ and a leading : in a name are no pattern."""
    return ':(top,literal)' + f

def name_status(out):
    """git diff --name-status -z, or --raw -z -> [[status, path] or, for a rename or copy, [status, old path, new path]]."""
    rows, left = [], iter((out or '').split('\0'))
    for s in left:
        if s:
            rows.append([s, *(next(left, '') for _ in range(2 if s.split(' ')[-1][0] in 'RC' else 1))])
    return rows

def _numstat(st, rng):
    """{new path: (([old path,] new path), added, removed)} from git diff --numstat -z; None added: git takes the file for binary. None: git failed."""
    out = R._rgit(st, 'diff', '--numstat', '-z', *SHOW, rng)
    if out is None:
        return None
    rows, left = {}, iter(out.split('\0'))
    for row in left:
        if row.count('\t') > 1:
            a, d, f = row.split('\t', 2)
            at = (f,) if f else (next(left, ''), next(left, ''))      # a rename: the two names follow
            rows[at[-1]] = (at, *((int(a), int(d)) if a.isdigit() else (None, None)))
        elif row:
            return None
    return rows

def line_counts(st):
    """{path: (lines added, removed, None)}. For what git takes for binary: (added, removed, its paths) when name, first line or file mode say that it is
    text or a program, so that --text shows it; else (None, None, new blob), and the review only names the file. None: git failed."""
    rng = f'{R._base(st)}...avalon/{st["wt"]}'
    if (rows := _numstat(st, rng)) is None:
        return None
    blobs, heads = {}, set()
    if any(a is None for _, a, _ in rows.values()):
        for row in name_status(raw := R._rgit(st, 'diff', '--raw', '-z', '--no-abbrev', *SHOW, rng)):
            old, new, *sha, how = row[0][1:].split(' ')               # ":100644 100755 <sha> <sha> M"
            blobs[row[-1]] = ('100755' in (old, new), *(s if s.strip('0') else None for s in sha))
        if raw is None or any(a is None and f not in blobs for f, (_, a, _) in rows.items()):      # the branch moved between the two calls
            return None
        ask = sorted({s for f, (_, a, _) in rows.items() if a is None for s in blobs[f][1:] if s})
        for i in range(0, len(ask), 500):                             # "<sha>:1:#!": starts with a program line
            hits = R._rgit(st, 'grep', '-a', '-n', '-o', '--no-color', '--no-column', '-G', '-e', '^#!', *ask[i:i + 500]) or ''
            heads |= {h.split(':')[0] for h in hits.split('\n') if h.split(':')[1:2] == ['1']}
    out = {}
    for f, (at, a, d) in rows.items():
        if a is None:
            runs, *sha = blobs[f]
            if not (runs or heads & set(sha) or any(map(TEXT_NAME.search, at))):
                out.update({at[0]: (None, None, None), f: (None, None, sha[1])})      # of a rename also the old name, as deleted
                continue
            if not (text := R._rgit(st, 'diff', '--text', '-U0', *SHOW, rng, '--', *map(literal, at))):       # --numstat knows no --text
                return None
            hunks = re.findall(r'^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@', text, re.M)      # changed lines begin with + or -
            out[f] = (*(sum(int(h[i] or 1) for h in hunks) for i in (1, 0)), at)
        else:
            out[f] = (a, d, None)
    return out

_VISIBLE = {i: 0x2400 + i for i in range(32) if i not in (9, 10)} | {127: 0x2421}     # control characters as their pictures: a zero byte is ␀
_VISIBLE |= {i: f'\ufffd[{i:X}]' for i in _VISIBLE.values()}                           # and a picture that is in the file itself as its number

def _line_ends(diff):
    """Without the carriage returns of files that have one in every changed line; they stay where the change mixes both kinds of line ends."""
    files = re.split(r'(?m)^(?=diff --git )', diff)
    mixed = [len({l.endswith('\r') for l in f.partition('\n@@ ')[2].split('\n')[1:] if l[:1] in ('+', '-')}) > 1 for f in files]
    return ''.join(f if m else f.replace('\r\n', '\n') for f, m in zip(files, mixed))

def _review_diff(st, budget=None):
    """(diff, files left out [(file, added, removed)], or (file, None, size) for a binary file, size None when it was deleted). Content that git
    takes for binary is shown for programs and text (line_counts). Too large: whole files in order; what does not fit is named, not cut."""
    if st.get('kind') == 'report':              # a report has no branch: review its text
        return R.report_steps.draft(st), []
    budget = R.REVIEW_DIFF_BUDGET if budget is None else budget
    rng, files, nums = f'{R._base(st)}...avalon/{st["wt"]}', R._changed_names(st, True) or [], line_counts(st)
    show = lambda *a: _line_ends(R._rgit(st, '-c', 'core.quotePath=off', 'diff', '-U3', *SHOW, *a) or '').translate(_VISIBLE)  # noqa: E731
    size = lambda sha: sha and int(R._rgit(st, 'cat-file', '-s', sha) or 0)  # noqa: E731
    known, nums = nums is not None, nums or {}
    binary = [(f, None, size(nums[f][2])) for f in files if f in nums and nums[f][0] is None]
    rest = [f for f in files if f not in nums or nums[f][0] is not None]
    full = known and show(rng) + ''.join(show('--text', rng, '--', *map(literal, nums[f][2])) for f in rest if f in nums and nums[f][2])
    if full and len(full) <= budget:
        return full, binary
    parts, used, omitted = [], 0, []
    for f in rest:
        d = show('--text', rng, '--', literal(f))
        if d and used + len(d) <= budget:
            parts.append(d)
            used += len(d)
        else:
            omitted.append((f, *nums.get(f, (0, 0))[:2]))
    return ''.join(parts), omitted + binary

def _models_desc(vendor, cfg):
    """Models of a vendor, strongest first: by role from the model catalogue, else ladder.models reversed; all of those gone: what the
    vendor's own list still has."""
    try:
        import model_catalogue
        roles = (model_catalogue.resolve()['vendors'].get(vendor) or {}).get('roles') or {}
        order = [roles[r] for r in model_catalogue.ROLES if roles.get(r)]
    except Exception:
        order = []
    if order or not (old := list(reversed(R._ladder(cfg or {})['models'].get(vendor) or []))):
        return order
    import model_matrix
    return list(dict.fromkeys(m for _, m in (model_matrix.usable(vendor, m) for m in old) if m))

def _same_vendor_model(impl, model, cfg):
    """Model for a review by the same vendor: one level above the builder if there is one, else the same model (dispatch ask starts with an empty
    context). Builder model not in the list: use the same one. No model known: use the strongest, which cannot be weaker than the builder."""
    import model_matrix
    now = model_matrix.usable(impl, model)[1]
    order, model = R._models_desc(impl, cfg) or ([now] if now else []), model if now == model else None
    m = str(model or '').lower()
    rank = next((i for i, x in enumerate(order) if x.lower() in m or m in x.lower()), None) if m else None
    pick = order[max(rank - 1, 0)] if rank is not None else (model or (order[0] if order else None))
    return ['--model', pick] if pick else []

def _review_vendors(st, cfg):
    """Vendors in order, for reviews and for later second reviews."""
    return [v for v in (cfg or {}).get('review_vendors') or R._ladder(cfg or {})['vendors'] if R._can_work(v)]

def _family(vendor, cfg):
    """Vendors of one family count as the same vendor (vendor_family in scheduler.json, for example agclaude -> claude)."""
    return ((cfg or {}).get('vendor_family') or {}).get(vendor, vendor)

def _ranked(vendor, cfg, vetoed=None):
    """[(rank, model)], strongest first: rank in model_catalogue.ROLES, else the position in _models_desc.
    vetoed={}: ignore vetoes, so that a veto does not lift the next weaker model to the top."""
    try:
        import model_catalogue
        res = R._review_levels(model_catalogue) if vetoed == {} else model_catalogue.resolve(vetoed=vetoed)
        roles = (res['vendors'].get(vendor) or {}).get('roles') or {}
        out = [(i, roles[r]) for i, r in enumerate(model_catalogue.ROLES) if roles.get(r)]
    except Exception:
        out = []
    return out or list(enumerate(R._models_desc(vendor, cfg)))

def _review_levels(mc):
    """Levels for reviews. The hourly roster marks a model that policy vetoes as retired, and the next weaker one would then count as the
    strongest. So vetoed models are put back, and that vendor is sorted by price, as before the veto. Models that really retired stay out.
    Without a roster: the normal order."""
    import json, tempfile
    try:
        r = mc._roster(mc._host('ROSTER'))
        veto = mc._rules(None, None, {})[0]
        hit = False
        for a, x in (r.get('agents') or {}).items():
            back = [m for m in mc._lst(veto, a) if (x['models'].get(m) or {}).get('status') == 'retired']
            for m in back:
                x['models'][m] = dict(x['models'][m], status='listed')
            if back:
                x['tiers'], hit = [], True
        if not hit:
            return mc.resolve(vetoed={})
        with tempfile.NamedTemporaryFile('w', suffix='.json') as f:
            json.dump(r, f)
            f.flush()
            return mc.resolve(roster=f.name, vetoed={})
    except Exception:
        return mc.resolve(vetoed={})

def _rank_of(vendor, model, cfg, vetoed=None):
    m = str(model or '').lower()
    return next((i for i, x in R._ranked(vendor, cfg, vetoed) if x.lower() in m or m in x.lower()), None) if m else None

def review_basis(impl, model, cfg):
    """For the stage log: the level of the builder, and which review_pick setting made the choice."""
    from rules import review_pick
    lvl, p = review_pick.level_name(R._rank_of(impl, model, cfg, {})), review_pick.params(cfg)
    return lvl, f'review_pick (floor {lvl}, lowest model meeting it, raise_levels={p["raise_levels"]} from {p["source"]})'

def review_chain(impl, model, quota_ok, cfg):
    """Choose a reviewer -> (command, skipped). Used by normal and adopted cards and by the rules page. The first vendor in review_vendors that is
    of another family, has quota, can read the work copy and has a model of at least the builder's level. The rule review_pick takes the lowest
    model that is good enough; the matrix for builders is not used. None: the caller falls back to the same vendor. quota_ok=None gives only
    the order and the vendors skipped as "same vendor", for the rules page."""
    from rules import review_pick
    rank, skipped, p = R._rank_of(impl, model, cfg, {}), [], review_pick.params(cfg)
    roster = R._roster() if quota_ok and any(quota_ok.values()) else None
    for name in (cfg or {}).get('review_vendors') or R._ladder(cfg or {})['vendors']:   # the order is in scheduler.json only
        why = ('same vendor' if R._family(name, cfg) == R._family(impl, cfg) else None if quota_ok is None
               else 'no quota' if not quota_ok.get(name) else 'cannot read worktree' if not R._can_work(name) else None)
        if why is None and quota_ok is not None:
            ranked = R._ranked(name, cfg, {})
            veto = review_pick.vetoed(name)
            if not ranked:
                if not veto:  # old vendor settings without levels
                    return [name], skipped
                skipped.append((name, 'no ranked model to check against the veto list'))
                continue
            pick, why = review_pick.choose(ranked, rank, veto, p['raise_levels'],
                                           lambda m: review_pick.has_quota(name, m, cfg, roster))
            if pick:
                return [name, '--model', pick], skipped
            if why == 'weaker':
                why = f'no model at least as strong as {impl} {model}'
            elif why == 'vetoed':
                why = f'models at least as strong as {impl} {model} are vetoed ({", ".join(sorted(veto))})'
            else:
                why = f'no quota for available models at least as strong as {impl} {model}'
        skipped.append((name, why))
    return None, skipped

def _reviewer(st, quota_ok, task=None, cfg=None, now=None):
    """The reviewer of a card, from review_chain; who was skipped and why goes into the stage log. The builder is whoever really wrote the code
    last; old cards without that record use the assigned tool or the defaults. Nobody else available: the same vendor reviews
    (st['review_fallback'] = 'same-vendor'). The summary says so, and another vendor reviews it later. None = wait; only for an adopted card
    whose own vendor has no quota either."""
    q = dict(quota_ok or {}, **{v: False for v in st.get('review_failed_by') or []})   # those that gave no verdict on this card are out
    import goals
    gid = goals.goal_of(task or {})
    no = goals.blocked_vendors(gid, [*q, *R._ladder(cfg or {})['vendors']]) if gid else []
    blocked = settings_blocked(st)
    q.update({v: False for v in blocked})
    q.update({v: False for v in no})                    # the goal does not allow these vendors to see its data
    cool = R.review_cooldown.cooling(now)                  # no verdict twice on another card: skip that vendor for a while
    st.pop('review_fallback', None)
    st.pop('review_skip', None)
    behind = {}
    if not st.get('blockers'):                             # the list pass keeps its order; full review: vendors often without verdict last
        names = list((cfg or {}).get('review_vendors') or R._ladder(cfg or {})['vendors'])
        behind = R.review_cooldown.behind_reasons(n for n in names if n not in cool)
        if behind:
            names = [n for n in names if n not in behind] + [n for n in names if n in behind]
            cfg = dict(cfg or {}, review_vendors=names)
    if fb := (st.get('refresh_fix_kept') or {}).get('review_fallback'):   # the first review was by the same vendor: the later one stays due
        st['review_fallback'] = fb
    if st.get('source') == 'adopted':
        impl, model = (st.get('built_by') or [st.get('agent'), st.get('model')])[:2]
    else:
        crew = st.get('built_by') or st.get('crew')
        if not crew and st.get('agent'):
            crew = (st['agent'], st.get('model'))
        impl, model = crew or R._crew_pick(task or {}, cfg or {}, {'grade': st.get('grade')}, use_matrix=False)
    impl = (impl or '').lower()
    level, by = R.review_basis(impl, model, cfg)
    who, skipped = R.review_chain(impl, model, dict(q, **{v: False for v in cool}), cfg)
    skipped = [(n, cool[n] if n in cool and w == 'no quota' and q.get(n) else w) for n, w in skipped]
    if who is None and impl in (st.get('review_failed_by') or []):   # the same vendor, but it already failed to give a verdict: wait
        skipped.append((impl, 'gave no verdict on this card'))
    elif who is None and impl in blocked:                           # agent settings changed and this vendor cannot ignore them: wait for another
        skipped.append((impl, 'branch changes agent settings'))
    elif who is None and (impl and q.get(impl) or st.get('source') != 'adopted'):   # nobody else is available: a review by the same vendor is enough
        st['review_fallback'] = 'same-vendor'
        who = [impl, *R._same_vendor_model(impl, model, cfg)]
        by = 'same-vendor fallback (no other vendor could review)'
    if who and len(who) == 1 and (m := __import__('model_matrix').usable(who[0], None)[1]):      # no model named, and the default of the tool is gone
        who = [*who, '--model', m]
    chosen = who[0] if who else None
    for n, w in behind.items():                            # only those put last and not reached are noted as skipped; a chosen one still reviews
        if n not in (chosen, impl) and all(s[0] != n for s in skipped):
            skipped.append((n, w))
    if noted := [f'{n} ({w})' for n, w in skipped if w.startswith('cooldown') or w.startswith('behind:')]:
        st['review_skip'] = ', '.join(noted)              # shown on the board and in the log
    if isinstance(st.get('history'), list):
        st['history'].append({'ts': int(time.time()), 'step': st.get('step'), 'round': st.get('round'), 'event': 'reviewer',
                              'detail': f'{" ".join(who) if who else "none (wait)"}; builder {impl} {model} '
                                        f'level {level}; chosen by {by}; skipped: '
                                        + (', '.join(f'{n} ({"goal_vendor_not_allowed" if n in no else "branch changes agent settings" if n in blocked and w == "no quota" else w})' for n, w in skipped) or 'none')})
    return who

def _vendors_config():
    return R.rjson(os.path.join(os.path.dirname(R.HERE), 'skills', 'dispatch', 'providers.json')) or {}

def settings_blocked(st):
    """Vendors that cannot load the user's settings only (no work_copy_args), when the branch changed agent settings files: dispatch refuses them,
    which would count as a reviewer failure. Files: from the scope check, else from git; dispatch asks git again."""
    ps = _vendors_config()
    names = {n.casefold() for n in ps.get('_agent_files') or []}      # some disks open .Claude when asked for .claude
    if not st.get('wt'):
        return set()
    files = st['files'] if st.get('files') is not None else R._changed_names(st)
    if not any(f.split('/')[0].casefold() in names for f in files or []):
        return set()
    return {v for v, p in ps.items() if isinstance(p, dict) and not p.get('work_copy_args')}

def planted_settings(st):
    """Agent settings files in the work copy that are in no commit (_agent_files in providers.json; hidden ones too, not *.lock). The scope check
    saw only commits, but the reviewer starts here. No work copy, or git not readable: [] (dispatch then refuses the job)."""
    if not st.get('wt') or not os.path.isdir(root := R._wt_path(st)) or os.path.realpath(root) == os.path.realpath(R._repo(st)):
        return []
    names = [':(top,icase)' + n for n in _vendors_config().get('_agent_files') or []]
    out = [R._git(*a, '--', *names, cwd=root) or '' for a in (('ls-files', '-o', '-z'), ('diff', '--name-only', '-z', 'HEAD'))]
    return sorted({shown(f) for o in out for f in o.split('\0') if f and not f.endswith('.lock')})

def _launch_review(st, task, cfg, quota_ok, now, strict=False):
    if planted_settings(st):                    # no review: stays in review without a process; _step_review parks it next tick, with the names
        st.update(step=R.next_step(st, 'ok') if st['step'] != 'review' else 'review', pid=None)
        R.save(st)
        return None
    diff, omitted = R._review_diff(st)
    who = R._reviewer(st, quota_ok, task, cfg, now)         # dispatch ask always starts with an empty context
    if who is None or (strict and not (quota_ok or {}).get(who[0])):   # strict: the same vendor needs quota too
        return None
    st['reviewed_by'], st['review_actor'] = who[0], ' '.join(w for w in who if not w.startswith('--'))
    st.pop('review_same_model_session', None)
    if st.get('review_fallback') == 'same-vendor' and st['review_actor'].split() == st.get('built_by'):
        import model_matrix
        connected, _ = model_matrix.connections()
        family = R._family(who[0], cfg)
        if who[0] in connected and not any(v in connected and R._family(v, cfg) != family for v in R._review_vendors(st, cfg)):
            st['review_same_model_session'] = True
    worktree = R._wt_path(st)
    cmd = [R.DISPATCH, 'ask', *who, '--from', 'scheduler', '--mode', 'read', '--kind', 'review', '--request', st['id'],
           *R.language.dispatch_language_args(task, worktree),
           '--dir', worktree, '--timeout', str(R.REVIEW_S - R.GRACE_S), '--title-stdin', '--', '-']
    if st['step'] != 'review':                  # from test; a restarted review is already in this step
        st['step'] = R.next_step(st, 'ok')
    if omitted:
        st['review_truncated'] = len(omitted)
        R._note(st, 'review-truncated', (f'diff over {R.REVIEW_DIFF_BUDGET} chars; ' if any(a is not None for _, a, _ in omitted) else 'binary; ')
                + f'{len(omitted)} file(s) left out of the review prompt: ' + ', '.join(shown(f) for f, _, _ in omitted), now)
    else:
        st.pop('review_truncated', None)
    R.launch(st, cmd, R.review_prompt(task, st, diff, omitted), now=now)
    return who[0]

def keep_findings(st):
    """Before an escalation clears the list: what the last review left goes to the next full review as earlier findings, not as the only thing to look at."""
    if st.get('blockers'):
        st['full_review'] = dict(st.get('full_review') or {}, findings=list(st['blockers']))

def _saw(st, findings):
    """A full pass ended with a verdict: the commit it saw and what it left (for since_full_review). The list pass and reports leave no trace."""
    if st.get('wt') and not st.get('blockers'):
        st['full_review'] = {'head': (R._rgit(st, 'rev-parse', '-q', '--verify', f'avalon/{st["wt"]}') or '').strip(), 'findings': findings}

def _changed_since(st, head):
    """Lines of the card's files that changed after commit `head`: '- path: 12-40, 88' per file, '' when none did; None when git cannot say."""
    if (files := R._changed_names(st, True)) is None:
        return None
    diff = R._rgit(st, '-c', 'core.quotePath=off', 'diff', '-U0', *SHOW, head, f'avalon/{st["wt"]}', '--', *map(literal, files)) if files else ''
    if diff is None:
        return None
    seen, path, top = {}, None, False
    name = lambda l: l[7:-1] if l[4:5] == '"' else l[6:].rstrip('\t')     # noqa: E731  git quotes some names, and ends one with spaces with a tab
    for line in diff.split('\n'):
        if line.startswith('diff --git '):
            top = True                                      # up to the first @@: a changed line may look like a header too
        elif top and line.startswith('--- '):
            old = name(line)
        elif top and line.startswith('+++ '):
            path = old + ' (deleted)' if line == '+++ /dev/null' else name(line)
            seen[path] = []
        elif top and line.startswith('Binary files '):
            seen[line[13:].removesuffix(' differ').rsplit(' and b/', 1)[-1]] = []
        elif path and (m := re.match(r'@@ -\S+ \+(\d+)(?:,(\d+))? @@', line)):
            a, n, top = int(m[1]), int(m[2] or 1), False
            seen[path].append([a, a + max(n, 1) - 1])       # n = 0: lines were taken out here
    rows = []
    for path, spans in seen.items():
        for gap in (3, 25, 10 ** 9):                        # close together = one span; at most 40 per file
            merged = []
            for a, b in spans:
                if merged and a - merged[-1][1] <= gap:
                    merged[-1][1] = max(b, merged[-1][1])
                else:
                    merged.append([a, b])
            if len(merged) <= 40:
                break
        rows.append(f'- {one_line(path)}' + (': ' + ', '.join(f'{a}-{b}' if b > a else str(a) for a, b in merged) if merged and not path.endswith(' (deleted)') else ''))
    return '\n'.join(rows)

def since_full_review(st, t):
    """For the prompt of a full review. An earlier full review whose commit is still in the branch: its findings, the lines changed since, and a higher
    bar for older lines. Otherwise (first one, or the branch was rebuilt): only the request to list everything now."""
    last = st.get('full_review') or {}
    head, br = last.get('head'), f'avalon/{st.get("wt")}'
    if not head or not st.get('wt') or R._rgit(st, 'merge-base', '--is-ancestor', head, br) is None or (lines := _changed_since(st, head)) is None:
        return t['full_first']
    return t['full_again'].format(head=head[:12], findings='\n'.join(last.get('findings') or []) or t['none'], lines=lines or t['none'])

def _step_review(st, task, cfg, quota_ok, now):
    if w := R._resume_or_wait_quota(st, quota_ok, now, task, cfg):
        return w
    if not st.get('pid'):
        if bad := planted_settings(st):
            return R.park(st, 'agent settings outside the commit in the work copy: ' + ', '.join(bad)[:400], now, cause='guard')
        who = R._launch_review(st, task, cfg, quota_ok, now)
        if who is None:
            return R._act(st, 'wait', f'waiting for a reviewer from a different vendor than {st.get("agent")}')
        R._note(st, 'review-relaunch', who, now)
        R.save(st)
        return R._act(st, 'advance', f'review relaunched by {who}' + R._skip_text(st))
    if (rc := R._poll_review(st, cfg, now)) is None:
        return None
    verdict = (r := R.review_findings.parse(text := R._review_text(st, cfg, rc), rc))['verdict']      # merge_on is the owner's setting
    st.pop('followups', None)                              # a new review replaces the earlier findings
    if verdict in (merge_on := ((cfg or {}).get('review') or {}).get('merge_on', ['ACCEPT', 'ACCEPT_WITH_FOLLOWUPS']) or []):
        kept = (st.get('refresh_fix_kept') or {}).get('followups') or []   # follow-ups of the first review still become cards
        fu = kept + [f for f in r['followups'] if f not in kept]
        st.update(step=R.next_step(st, 'accept'), pid=None, **({'followups': fu} if fu else {}))
        _saw(st, [f['text'] for f in r['followups']])
        R._note(st, 'accepted', '' if verdict == 'ACCEPT' else verdict, now)
        R.save(st)
        return R._act(st, 'advance', f'review {verdict}')
    if not verdict and R.gone_crew(st, rc, (st.get('review_actor') or '').split(), now):    # the model is gone: no round, and no reviewer without a verdict
        st['pid'] = None
        who = R._launch_review(st, task, cfg, quota_ok, now)
        R.save(st)
        return R._act(st, 'advance' if who else 'wait', f'model gone; review runs again with {st["review_actor"]}' if who else 'model gone; waiting for a reviewer')
    if rc not in ('timeout', 'silent') and not (rc == 0 and verdict) and R.is_quota_exhausted(text, st.get('reviewed_by'), now):
        gone = st.get('reviewed_by')
        q = dict(quota_ok or {}, **{gone: False})            # the reviewer ran out of quota: take the next one at once
        st['pid'] = None
        if who := R._launch_review(st, task, cfg, q, now, strict=True):
            R._note(st, 'review-switch', f'{gone} -> {who}', now, cause='quota')
            R.save(st)
            return R._act(st, 'advance', f'{gone} out of quota; review switched to {who}' +
                        (' (same vendor, recheck queue)' if st.get('review_fallback') else ''), cause='quota')
        return R._enter_waiting_quota(st, gone, text, now)
    if not verdict:                # no verdict line = the reviewer broke, not a rejection: another one, no round
        return R._reviewer_failed(st, task, cfg, quota_ok, text, now)
    st.pop('review_failed_by', None)
    _saw(st, [f['text'] for f in r['blockers'] + r['followups']])
    if verdict == 'ACCEPT':        # ACCEPT not in merge_on: the owner paused merging, so stop here
        return R.park(st, f'review ACCEPT but review.merge_on {merge_on} does not allow merging', now)
    blockers = [b['text'] for b in r['blockers']] + ['BLOCKER: ' + f['text'][len('FOLLOWUP:'):].strip() for f in r['followups']
                                                     if verdict == 'ACCEPT_WITH_FOLLOWUPS'] or [R.review_findings.PLACEHOLDER]   # not in merge_on
    st['review_plain'] = R._brief().parse_review_plain(text)
    cites = [R._cited_files(st, b['text']) for b in r['blockers']] if verdict == 'REJECT' else []
    scope = R._scope_paths(st, task)                      # a cited file outside the scope is evidence, no reason to widen
    cited = R.review_findings.cited_out_of_scope([{'files': R.review_findings.change_requests(b['text'], files, scope)}
                                                  for b, files in zip(r['blockers'], cites)], scope)
    quoted = R.review_findings.cited_out_of_scope([{'files': files} for files in cites], scope)      # also those next to a file of the scope
    closed = [p for p in quoted if scope_answer(st, task, p) != 'widen']    # evidence only: never added, and no reason to stop
    last = st.pop('closed_only', None)                    # the round whose rejection quoted nothing but closed files
    if closed and {p for c in cites for p in c} == set(closed):
        if last not in (None, st['round']):               # two rounds in a row: the fix may really be in there
            return R._widen_scope(st, task, [{'path': p, 'why': 'cited by review BLOCKER'} for p in closed], 'review cited files outside scope', now)
        st['closed_only'] = st['round']
    asks = [{'path': p, 'why': 'cited by review BLOCKER'} for p in cited if p not in closed]
    note = R._widen_scope(st, task, asks, 'review cited files outside scope', now) if asks else ''
    if isinstance(note, dict):
        return note
    # One more round, once per card, when every BLOCKER cites only files that were added to the scope.
    if again := bool(st.get('blockers') and not st.get('widen_round') and not st.get('refresh_fix') and cites
                     and all((real := set(c) - set(closed)) and real <= set(st.get('scope_widened') or []) for c in cites)):
        st['widen_round'], st['max_rounds'] = True, st['max_rounds'] + 1
        note = note or '範圍已含:' + ', '.join(dict.fromkeys(p for c in cites for p in c if p not in closed)) + '。'
    if st.get('blockers') and not again:
        st['still_open'] = {'of': list(st['blockers']), 'blockers': blockers}   # 'blockers' stays: the rescue compares it to see what is fixed
        items = r['blockers'] + [dict(f, could_be_followup=True) for f in r['followups'] if verdict == 'ACCEPT_WITH_FOLLOWUPS']
        if not st.get('owner_asked') and (why := R._owner_why(st, items)):   # second stop for the owner on one card: park
            st.update(owner_step='owner', pid=None, owner_asked=True, owner_since=now, owner_items=items, owner_question={'why': why, 'options': list(R.OWNER_CHOICES), 'blockers': [b['text'] for b in items]})
            R._note(st, 'owner-question', f'second review still REJECT ({why}); merge|round|park? round if no answer in time', now)
            R.save(st)
            return R._act(st, 'wait', f'second review still REJECT ({why}); waiting for owner: merge|round|park')
        return R.park(st, 'second review still REJECT: ' + ' | '.join(blockers)[:800], now)
    if verdict == 'REJECT' and not st.get('blockers') and (a := _sync_before_round2(st, blockers, now)):
        return a
    st['blockers'] = blockers
    evidence = [f'Quoted as evidence only; these files stay closed, do not change them: {", ".join(closed)}'] if closed else []
    return R._retry(st, task, cfg, '\n'.join(['review REJECT; fix these blockers:', *blockers, *evidence, note]).rstrip(), now, quota_ok)

TEST_CITE = re.compile(r'(?<![\w/.-])tests/\S+|\btest_\w+')
def _sync_before_round2(st, blockers, now):
    """First REJECT, a BLOCKER names a test, and main has moved: merge main in and test again before the next round. Once per round, and it costs
    none. Conflict: park, since the merge would conflict too. Otherwise None: a normal second round."""
    if not st.get('wt') or st.get('synced_r2') == st['round'] or not any(TEST_CITE.search(b) or R.failed_tests(b) for b in blockers):
        return None
    head = R.main_head(st)
    if not (m := R.outside.merge_main(st, head, ' before round 2')):
        return None
    fork, n, ok, conflicts, mr = m
    st['synced_r2'] = st['round']
    if not ok:
        return R.park(st, f'merge failed: syncing main into the branch before round 2 conflicts in {", ".join(conflicts) or "unknown files"}'
                      + ('' if conflicts else f' (git: {R._git_why(mr)})'), now)
    why = f'synced main before round 2 ({n} commits)'
    R._record(st, 'reject', why, now)               # log it as a rejection: advance would log 'ok' because of cpu_wait
    t0 = int(now or time.time())
    st['stages'].append({'step': 'refresh', 'round': st.get('round'), 'actor': 'scheduler', 'started': t0, 'ended': t0, 'seconds': 0,
                         'outcome': 'ok', 'fork_before': fork[:12], 'fork_after': head[:12], 'commits': n, 'summary': why, 'log': None})
    st.update(step='test', pid=None, cpu_wait=int(now or time.time()))      # tests run when a slot is free, then the review
    R._note(st, 'sync-main', f'{why}: {fork[:12]} -> {head[:12]}', now)
    R.save(st)
    return R._act(st, 'refresh', f'review REJECT names a test and the branch was {n} commit(s) behind main; {why}, tests rerun before review')

# Rejected twice with small points left, or others wait: the owner chooses. No answer in owner_default_h: round
OWNER_CHOICES = ('merge', 'round', 'park')
OWNER_WHY = {'followups': 'every remaining blocker could be a follow-up', 'chain': 'root fix: chain followers wait on it',     # code -> owner_question.why
             'named': 'root fix: a waiting card names it in its paused reason'}
def owner_file(qid, base=None):
    return os.path.join(base or R.paths.STATE, 'quest-runs', 'owner', f'{qid}.json')

def _owner_default_hours(cfg):
    return float(((cfg or {}).get('review') or {}).get('owner_default_h', 2))

def _owner_answer(qid, base=None):
    ans = R.rjson(R.owner_file(qid, base))
    return ans if isinstance(ans, dict) and ans.get('answer') in R.OWNER_CHOICES else None

def answer_owner(qid, choice, who, reason='', base=None):  # writes the answer file; the caller holds scheduler.lock
    """Accept the first answer while the question is open and before its deadline."""
    if choice not in R.OWNER_CHOICES:
        raise ValueError('choice must be merge, round or park')
    run = R.rjson(os.path.join(base or R.paths.STATE, 'quest-runs', f'{qid}.json'))
    if not isinstance(run, dict) or run.get('id') != qid or R.owner_wait.pending_step(run, 'running') != 'owner' or _owner_answer(qid, base):
        return False
    import scheduler
    hours = _owner_default_hours(scheduler.load_config(check=False))
    now, since = time.time(), run.get('owner_since')
    if not isinstance(since, (int, float)) or now - since >= hours * 3600:
        return False
    R.wjson(R.owner_file(qid, base), {'answer': choice, 'who': str(who or '?')[:60], 'reason': ' '.join(str(reason or '').split())[:300], 'ts': now})
    return True

def drop_owner(st):                               # parked by something else: drop the question, so a resume goes to the step it was given
    if st.get('owner_step') == 'owner':
        for k in ('owner_step', 'owner_items', 'owner_since', 'owner_question', 'owner_decision'):
            st.pop(k, None)
        os.path.exists(R.owner_file(st['id'])) and os.remove(R.owner_file(st['id']))

def _owner_why(st, items):                        # why to ask the owner: only follow-ups are left, a chain waits, or another card names this one
    tasks = {t.get('id'): t for t in (R.rjson(R.BACKLOG or importlib.import_module('nightly').BACKLOG) or {}).get('tasks', []) if isinstance(t, dict)}
    return (OWNER_WHY['followups'] if items and all(b.get('could_be_followup') for b in items) else
            OWNER_WHY['chain'] if any(t.get('status', 'todo') != 'done' for t in R._descendants(st['id'], tasks).values()) else
            OWNER_WHY['named'] if any(i != st['id'] and t.get('status', 'todo') in ('paused', 'todo')
                                                                             and st['id'] in str(t.get('paused_reason') or '') for i, t in tasks.items()) else None)

def live_full(st, task, cfg, by):
    """Before a step that needs a slot: 'used/cap' when all are taken by other cards, None when one is free. Same count as the scheduler."""
    import scheduler
    steps = {q: scheduler.slot_step(o) for q in R.active() if q != st['id'] and (o := R.load(q))}
    jobs = [j for j in scheduler.dispatch_running(by) if j['id'] != st['id']]
    used = scheduler.live_slots(jobs, steps, by, joining=task)
    cap = scheduler.slot_cap(cfg, task.get('priority') or 'P2', 'wip_live')
    return f'{used}/{cap}' if used >= cap else None

def _owner_slot_full(st, task, cfg, choice):
    import scheduler
    if (R.next_step(st, 'accept') if choice == 'merge' else 'build') in scheduler.FREE_STEPS:
        return None
    by = {t.get('id'): t for t in (R.rjson(R.BACKLOG or importlib.import_module('nightly').BACKLOG) or {}).get('tasks', []) if isinstance(t, dict)}
    return live_full(st, task or {'id': st['id']}, cfg or {}, by)

def _step_owner(st, task, cfg, quota_ok, now):
    ans = st.get('owner_decision')
    if not ans:
        ans = _owner_answer(st['id'])
        if not ans:
            h = _owner_default_hours(cfg)
            if now - st['owner_since'] < h * 3600:
                return None
            ans = {'answer': 'round', 'who': 'default', 'reason': f'no answer within {h:g} h'}
        st['owner_decision'] = ans
        R.save(st)  # Close the question before checking capacity. A later tick applies the same decision.
    if ans['answer'] != 'park' and (full := _owner_slot_full(st, task, cfg, ans['answer'])):   # no free slot: keep the answer for the next tick
        return R._act(st, 'wait', f'owner chose {ans["answer"]}; waiting for a live slot ({full} in use)')
    choice, who, why, items = ans['answer'], {'arthur': 'owner'}.get(ans.get('who'), ans.get('who')) or '?', ans.get('reason') or 'no reason given', st.get('owner_items', [])
    by = 'the owner' if who == 'owner' else f'owner ({who})'         # an answer that waits since before 2026-12-25 says 'arthur'
    R.drop_owner(st)
    R._note(st, 'owner-choice', f'{choice} by {who}: {why}', now)
    if choice == 'park':
        return R.park(st, f'{by} chose park after second review REJECT: {why}', now)
    if choice == 'merge':                                  # the rest becomes follow-up cards after the merge
        kept = (st.get('refresh_fix_kept') or {}).get('followups') or []   # with the follow-ups of the first review
        st.update(step=R.next_step(st, 'accept'), pid=None, followups=kept + [{'text': 'FOLLOWUP: ' + re.sub(r'^(BLOCKER|FOLLOWUP):\s*', '', b['text']).strip(), 'files': b.get('files') or [],
                                                                                    'kind': b.get('kind') or 'blocker'} for b in items])
        return R._act(st, 'advance', f'{by} chose merge; {len(items)} blocker(s) become follow-ups')
    st['round'], st['blockers'] = st['round'] + 1, [b['text'] for b in items] or [R.review_findings.PLACEHOLDER]   # outside the round limit
    st['fail'] = ('owner chose one more round; fix these blockers:\n' + '\n'.join(st['blockers']))[-4000:]
    R._note(st, 'retry', st['fail'], now)
    return R._launch_build(st, task, cfg, now) or R._act(st, 'retry', f'round {st["round"]}: {by} chose one more round', st['fail'])

def _skip_text(st):
    return f' (skipped {st["review_skip"]})' if st.get('review_skip') else ''

def _pass(st):
    return 'list' if st.get('blockers') else 'full'   # list pass / full review

def _silent_limit(st, cfg):
    if st.get('step') != 'review':                     # the final check of a mothership keeps one default, not the full-review time of a vendor
        return R.review_cooldown.params(cfg)['silent_min']
    return R.review_cooldown.silent_for(cfg, st.get('reviewed_by'), _pass(st))

def _full_end(st):
    return st.get('step') == 'review' and _pass(st) == 'full'   # the list pass and the final check do not count in the last 10

def _poll_review(st, cfg, now):
    """poll, but 'silent' when the log has not grown for silent_min minutes. The vendor's process is killed too, long before the full time limit."""
    rc = R.poll(st, R.REVIEW_S, now)
    if rc is None and R._review_silent(st, cfg, now):
        R._kill_tree(R.run_pid(st))
        rc = 'silent'
    if rc is not None:
        st.pop('review_seen', None)
    return rc

def _review_text(st, cfg, rc):
    """Output of the review. A verdict ends the vendor's cooldown. A pass does not count if the review did not end normally; the log says so."""
    text = R._tail(st['log'], 400) + (f'\nno output for {_silent_limit(st, cfg)} min' if rc == 'silent' else '')
    if rc != 0 and R.review_findings.parse(text)['verdict'] in R.review_findings.ACCEPTS:
        text += (line := f'\nreview did not finish ({rc if isinstance(rc, str) else f"exit {rc}"}); its accept does not count\n')
        with contextlib.suppress(OSError), open(st['log'], 'a') as f:
            f.write(line)
    R.review_findings.parse(text, rc)['verdict'] and R.review_cooldown.record_verdict(st.get('reviewed_by'), full=_full_end(st))
    return text

def _review_silent(st, cfg, now):
    """True when the log has not grown for silent_min minutes. dispatch writes the reply only at its end, so this limits the length of a review."""
    log = st.get('log') or ''
    size = os.path.getsize(log) if os.path.exists(log) else 0
    now = int(now or time.time())
    seen = st.get('review_seen') or [0, int(st.get('step_started') or now)]
    if size != seen[0]:
        st['review_seen'] = [size, now]
        R.save(st)
        return False
    return now - seen[1] >= _silent_limit(st, cfg) * 60

def _reviewer_failed(st, task, cfg, quota_ok, text, now):
    gone = st.get('reviewed_by') or '?'
    err = next((l.strip() for l in reversed(text.splitlines()) if l.strip()), '(empty output)')[:200]
    if (c := R.review_cooldown.record_no_verdict(gone, cfg, now, full=_full_end(st))):
        R._note(st, 'review-cooldown', f'{gone} {c}', now, cause='reviewer_failure')
    fails = st.setdefault('review_failed_by', [])
    fails.append(gone)
    st['pid'] = None
    if len(fails) >= 2:            # two reviews in a row without a verdict: park. Nothing merges without ACCEPT
        return R.park(st, f'reviewer failed twice: {err}', now, cause='reviewer_failure')
    who = R._launch_review(st, task, cfg, quota_ok, now)
    R._note(st, 'review-switch', f'{gone} gave no verdict ({err}) -> {who or "waiting"}', now, cause='reviewer_failure')
    R.save(st)
    if who is None:
        return R._act(st, 'wait', f'{gone} gave no verdict; waiting for another reviewer', cause='reviewer_failure')
    return R._act(st, 'advance', f'{gone} gave no verdict; review switched to {who}' + R._skip_text(st), cause='reviewer_failure')
