// ════════ Rules page module (design/proposals/rule-engine/prototypes/rules-engine-2026-12-08.html), mounted by the shell in quest.html from pages/index.json ════════
// One function expression: () => {render(root, strings[, lent dialog parts]), refresh(), hide()}. render draws into root's head and body slots (the shell's tab bar sits between them); refresh reloads.
// Data only from GET /api/rule-engine and /api/rule-proposals; every word from strings.json; colours and type sizes only through the design tokens (var(--…)).
(() => {     // $: its own markup under its root; part: the 'Who approves' sheet (K: lent by the shell, or its own)
let T = {}, root = null, K = null; const $ = id => root.querySelector('#' + id), part = s => K.sheet.querySelector(s); const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, ch => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[ch]));
const t = (k, o) => String(T[k] == null ? '' : T[k]).replace(/\{(\w+)\}/g, (_, x) => o[x]);     // parameters are escaped by the caller
const get = async url => { const r = await fetch(url, {cache: 'no-store'}); if(!r.ok){ const e = new Error(r.statusText); e.status = r.status; throw e; } return r.json(); }; let D = null, point = 'start', page = 0, per = 10, loading = false;
const ro = () => !(D && D.writable);       // no write endpoint yet: switches and Change buttons stay off until the engine takes over
const layer = l => T['layer.' + l] || T['layer.other']; const words = r => T['rule.' + r.id] || [r.name, r.what, []]; const val = (v, unit) => String(v).split(', ').map(x => T['value.' + x] || x).join(', ') + (unit && /^\d+(\.\d+)?$/.test(v) ? unit : '');
const mark = src => T['re.src.' + src] ? '<span class="src">' + (src === 'mine' ? '<span class="dot"></span>' : src === 'tuned' ? '<span class="dot hollow"></span>' : '') + esc(T['re.src.' + src]) + '</span>' : '';
function tele(){ const live = D.rules.filter(r => r.enabled).length, mm = (D.mismatch && D.mismatch.count) || 0; $('re-tele').innerHTML = [['re.tele.policy', esc(D.policy)], ['re.tele.live', t('re.tele.liveN', {n: live})], ['re.tele.gate', t('re.tele.gateN', {n: mm})]]
    .concat(P ? [['pr.tele', t('pr.teleN', {n: mine('needs_you', 'proposal').length})]] : []).map(([k, v]) => '<span>' + esc(T[k]) + '<b>' + v + '</b></span>').join(''); }
function points(){ $('re-pts').innerHTML = D.points.map(p => '<a role="tab" tabindex="0" data-p="' + esc(p.id) + '" class="' + (p.id === point ? 'on' : '') + '" aria-selected="' + (p.id === point) + '">' + esc((T['point.' + p.id] || [p.name])[0]) + '<i>' + +p.n + '</i></a>').join('');
  const p = D.points.find(x => x.id === point); $('re-ptnote').textContent = (T['point.' + p.id] || [, p.what])[1] + t(p.live ? 're.pt.live' : 're.pt.old', {n: +p.n}); }
function list(){ if(point !== 'start'){ $('list').innerHTML = ''; $('re-pager').innerHTML = ''; return; } const open = new Set([...root.querySelectorAll('#list details[open]')].map(d => d.dataset.id)); const fact = (dt, dd) => '<div><dt>' + esc(dt) + '</dt><dd>' + dd + '</dd></div>';
  const row = (r, i) => { const core = r.layer === 'core', on = core || r.enabled, [name, what, labels] = words(r), held = +r.held_24h || 0, lab = k => (labels[k] || [r.params[k].label])[0];
    const facts = fact(T['re.f.layer'], esc(layer(r.layer))) + fact(T['re.f.state'], esc(T[!on ? 're.state.off' : core ? 're.state.locked' : 're.state.live'])) +
      fact(T['re.f.held'], esc(t(held === 1 ? 're.cards1' : 're.cards', {n: held}))) + r.params.map((p, k) => fact(lab(k), esc(val(p.value, (labels[k] || [])[1])) + mark(p.source))).join('') +
      '<div class="tuned">' + esc(r.last_hold ? t('re.last', {card: String(r.last_hold.card || '').slice(0, 8), reason: r.last_hold.reason || ''}) : T['re.last0']) + '</div>';
    const edits = r.params.map((p, k) => p.allowed ? '<button class="btn" type="button"' + (ro() ? ' disabled' : '') + '>' + esc(t('re.change', {what: lab(k).charAt(0).toLowerCase() + lab(k).slice(1)})) + '</button>' : '').join('');
    return '<details data-id="' + esc(r.id) + '"' + (on ? '' : ' class="offr"') + (open.has(r.id) ? ' open' : '') + '><summary><span class="n">' + (i + 1) + '</span><b>' + esc(name) + '</b><span class="meta"><span class="ly' + (core ? ' core' : '') + '">' + esc(layer(r.layer)) + '</span>' +
      (held ? t('re.held', {n: '<span class="hit">' + held + '</span>'}) : esc(T['re.held0'])) + '</span>' +
      '<button class="switch" type="button" role="switch" aria-checked="' + on + '" aria-label="' + esc(core ? t('re.core.aria', {name}) : name) + '"' + (core || ro() ? ' disabled' : '') + '></button></summary>' +
      '<p class="what">' + esc(what) + '</p><dl class="facts">' + facts + '</dl>' + (edits ? '<div class="acts">' + edits + '</div>' : '') + '</details>'; }; const n = D.rules.length, size = per || n || 1, pages = Math.max(1, Math.ceil(n / size)); page = Math.max(0, Math.min(page, pages - 1));
  const from = page * size, to = Math.min(n, from + size); $('list').innerHTML = D.rules.slice(from, to).map((r, k) => row(r, from + k)).join('');
  $('re-pager').innerHTML = '<span class="where">' + t('re.pager', {ab: '<b>' + (n ? from + 1 : 0) + '–' + to + '</b>', n}) + (pages > 1 ? t('re.pager.page', {x: '<b>' + (page + 1) + '</b>', y: pages}) : '') + '</span>' +
    '<span class="nav"><button class="btn ghost" type="button" data-pg="-1"' + (page === 0 ? ' disabled' : '') + '>' + esc(T['re.prev']) + '</button><button class="btn" type="button" data-pg="1"' + (page >= pages - 1 ? ' disabled' : '') + '>' + esc(T['re.next']) + '</button></span>' +
    '<span class="size">' + esc(T['re.per']) + '<span class="seg">' + [10, 25, 0].map(v => '<a role="button" tabindex="0" data-per="' + v + '"' + (v === per ? ' class="on"' : '') + '>' + (v || esc(T['re.all'])) + '</a>').join('') + '</span></span>'; }
const when = s => { const d = new Date(s * 1000), z = x => String(x).padStart(2, '0'); return z(d.getMonth() + 1) + '-' + z(d.getDate()) + ' ' + z(d.getHours()) + ':' + z(d.getMinutes()); };
function hist(){ const c = D.changes || [];
  $('re-hist').innerHTML = c.length ? c.map(h => '<li><time>' + when(h.at) + '</time><span>' + esc(h.why) + (h.who ? '<small>' + esc(h.who) + '</small>' : '') + '</span></li>').join('') : '<li><time></time><span>' + esc(T['re.changes.none']) + '</span></li>'; }
async function load(){ if(loading) return; loading = true; try{ D = await get('/api/rule-engine'); if(!D.points.some(p => p.id === point)) point = D.points[0].id; $('re-ro').textContent = ro() ? T['re.ro'] : ''; tele(); points(); list(); hist(); }
  catch(e){ if(!D) $('re-ptnote').textContent = T[e.status === 403 ? 're.signin' : 're.down']; } if(!rejecting && !modeOpen) await loadP(); loading = false; }
// The owner posts decisions to /api/rule-proposals. The simulation table reads results.sim.scenarios, with lead time in seconds and parked as a rate.
let P = null, perr = '', rejecting = null, modeOpen = false, busy = false;
const STG = ['Proposed', 'Simulated', 'Shadow', 'Live', 'Checked'], MET = ['merged_per_day', 'lead_p50_s', 'parked_rate', 'quota_unused_pct'], U = {lead_p50_s: 1 / 60, parked_rate: 100};
const mine = (g, type) => ((P && P.groups && P.groups[g]) || []).filter(x => x.type === type); const human = c => String(c == null ? '' : c).replace(/_/g, ' ').replace(/^./, x => x.toUpperCase());     // a new rule's id has no entry yet
const ruleName = id => (T['rule.' + id] || [human(id)])[0], pointName = id => (T['point.' + id] || [human(id)])[0];
const toast = s => { const e = K.toast; e.textContent = s; e.classList.add('show'); clearTimeout(toast.t); toast.t = setTimeout(() => e.classList.remove('show'), 1800); };
const words2 = p => { const pm = T['param.' + p.param] || [human(p.param).toLowerCase()], v = x => x === true ? T['pr.on'] : x === false ? T['pr.off'] : x == null ? T['value.none'] : val(String(x), pm[1]);
  return {rule: esc(ruleName(p.rule_id)), param: esc(pm[0]), before: esc(v(p.before)), after: esc(v(p.after)), point: esc(pointName(p.point))}; }; const kind = p => ['value', 'switch', 'new_rule', 'retire'].includes(p.kind) ? p.kind : 'value';
const title = p => { const o = words2(p), s = t('pr.title.' + kind(p), o); return s.charAt(0).toUpperCase() + s.slice(1); };
const dirTag = p => T['dir.' + p.direction] ? '<span class="ly' + (p.direction === 'looser' ? ' core' : '') + '">' + esc(T['dir.' + p.direction]) + '</span>' : ''; const day = s => s ? String(s).slice(5, 10) : '';
const btn = (a, id, ghost) => '<button class="btn' + (ghost ? ' ghost' : '') + '" type="button" data-act="' + a + '" data-id="' + esc(id) + '">' + esc(T[a === 'promote' ? 'cd.promote' : 'pr.' + a]) + '</button>';
function line(p){ const R = p.results || {}, sh = R.shadow || {}; if(p.needs) return t('line.' + p.needs, {days: +sh.days || 0}); if(p.stage === 'Simulated' && (R.sim || {}).state === 'running') return T['line.simulating']; return t('line.' + p.stage, {day: +sh.day || 0, days: +sh.days || 0}); }
function simBlock(p){ const s = (p.results || {}).sim, H = T['sim.h']; const sc = s && s.scenarios && typeof s.scenarios === 'object' ? Object.entries(s.scenarios) : [], r1 = (m, x) => Math.round(x * (U[m] || 1) * 10) / 10;
  if(sc.length) return '<div class="simw"><div class="cap">' + esc(T['sim.cap']) + '</div><div class="cmp">' + H.map((x, i) => '<div class="h' + (i > 2 ? ' x' : '') + '">' + esc(x) + '</div>').join('') +
    sc.map(([id, r]) => { const n = T['scn.' + id] || [human(id), '']; return '<div>' + esc(n[0]) + '<small>' + esc(n[1]) + '</small></div>' + MET.map((m, i) => { const v = (r || {})[m] || {};
      return '<div class="' + (v.outcome === 'better' ? 'up' : v.outcome === 'worse' ? 'down' : 'same') + (i > 1 ? ' x' : '') + '">' + (v.before == null || v.after == null ? '—' : esc(t('fmt.' + m, {b: r1(m, v.before), a: r1(m, v.after)}))) + '</div>'; }).join(''); }).join('') + '</div></div>';
  const k = !s ? 'sim.none' : s.cannot ? 'sim.' + s.cannot.code : s.error ? 'sim.error' : s.state === 'running' ? 'sim.running' : s.passed ? 'sim.pass' : 'sim.fail'; return '<p class="what">' + esc(t(T[k] ? k : 'sim.cannot_simulate', {point: pointName(s && s.cannot && s.cannot.point)})) + '</p>'; }
function row(p){ if(p.type === 'plan') return planRow(p); const R = p.results || {}, sh = R.shadow, st = STG.indexOf(p.stage), o = words2(p), fact = (k, v) => '<div><dt>' + esc(T[k]) + '</dt><dd>' + esc(v) + '</dd></div>';
  const acts = p.needs ? (rejecting === p.id ? '<input class="why" maxlength="200" aria-label="' + esc(T['pr.ask']) + '" placeholder="' + esc(T['pr.ask']) + '">' + btn('reject', p.id) + btn('cancel', p.id, 1)
    : p.needs === 'approve' ? btn('approve', p.id) + btn('reject', p.id, 1) + btn('keep_shadow', p.id, 1) : btn('reject', p.id, 1)) : p.stage === 'Live' || p.stage === 'Checked' ? btn('undo', p.id, 1) : '';
  return '<details data-id="' + esc(p.id) + '"><summary><b>' + title(p) + '</b><span class="meta">' + dirTag(p) + esc(line(p)) + '</span></summary>' +
    '<p class="what">' + (p.reason ? esc(t('pr.reason', {r: p.reason})) : t('pr.why.' + kind(p), o)) + '</p><div class="pbL">' + STG.map((x, i) => '<div class="' + (st < 0 ? '' : i < st ? 'done' : i === st ? 'now' : '') + '"><i></i><span>' + esc(T['stage.' + x]) + '</span></div>').join('') + '</div>' +
    '<dl class="facts">' + fact('pr.f.from', human(p.proposed_by)) + fact('pr.f.changes', pointName(p.point) + ' · ' + ruleName(p.rule_id)) + fact('pr.f.seen', t('pr.seen', {date: day(p.created_at)})) +
    (sh ? '<div class="tuned">' + esc(t('pr.shadow', {day: +sh.day || 0, days: +sh.days || 0, n: +((sh.gate || {}).decisions) || 0, div: +sh.divergences || 0})) + '</div>' : '') + '</dl>' + simBlock(p) + (acts ? '<div class="acts">' + acts + '</div>' : '') + '</details>'; }
function planRow(p){ const acts = rejecting === p.id ? '<input class="why" maxlength="200" aria-label="' + esc(T['pr.ask']) + '" placeholder="' + esc(T['pr.ask']) + '">' + btn('reject', p.id) + btn('cancel', p.id, 1) : btn('approve', p.id) + btn('reject', p.id, 1);
  return '<details data-id="' + esc(p.id) + '"><summary><b>' + esc((p.cards || []).join(' · ')) + '</b><span class="meta">' + esc(human(p.proposed_by)) + '</span></summary><div class="acts">' + acts + '</div></details>'; }
function draw(){ const keep = new Set([...root.querySelectorAll('#props details[open],#cands details[open]')].map(d => d.dataset.id)), m = P && P.approval_mode && T['mode.' + P.approval_mode.value];
  $('approve-row').hidden = !m; if(m){ $('mode-btn').textContent = m[0]; $('mode-what').textContent = m[1]; } $('props').innerHTML = !P ? (perr ? '<p class="none">' + esc(perr) + '</p>' : '') : ['needs_you', 'running', 'recently_closed'].map(g => { const ps = mine(g, 'proposal').concat(mine(g, 'plan'));
    return '<div class="grp' + (g === 'needs_you' ? ' core' : '') + '">' + esc(T['pr.g.' + g]) + '<i>' + ps.length + '</i></div>' + (ps.length ? ps.map(row).join('') : '<p class="none">' + esc(T['pr.none']) + '</p>'); }).join('');
  const cs = mine('needs_you', 'candidate'); $('cands').innerHTML = !P ? '' : cs.length ? cs.map(c => '<details data-id="' + esc(c.id) + '"><summary><b>' + title(c) + '</b><span class="meta">' + esc(t('cd.meta', {point: pointName(c.point), by: human(c.proposed_by)})) + '</span></summary>' +
    '<p class="what">' + t('pr.why.' + kind(c), words2(c)) + '</p><div class="acts">' + btn('promote', c.id, 1) + '</div></details>').join('') : '<p class="none">' + esc(T['cd.none']) + '</p>'; root.querySelectorAll('#props details,#cands details').forEach(d => d.open = keep.has(d.dataset.id));
  if(D) tele(); }
async function loadP(){ try{ P = await get('/api/rule-proposals'); perr = ''; } catch(e){ if(!P) perr = T[e.status === 403 ? 'pr.signin' : 'pr.down']; } draw(); }
async function act(body, done){ if(busy) return; busy = true; try{ const r = await fetch('/api/rule-proposals', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Avalon': '1'}, body: JSON.stringify(body)}), out = await r.json().catch(() => ({}));
    if(!r.ok || !out.ok){ toast(T['err.' + out.error] || T['err.other']); if(out.error === 'reason_required'){ busy = false; return; } } else toast(done); rejecting = null; await loadP(); } catch(e){ toast(T['err.other']); } busy = false; }
function drawModes(){ const cur = P.approval_mode.value; part('h3').textContent = T['pr.sheet']; part('.ctx').textContent = T['pr.sheet.ctx']; part('.hint').textContent = T['pr.sheet.hint'];
  part('.ctx + div').innerHTML = P.approval_mode.choices.filter(m => T['mode.' + m]).map(m => '<button class="opt' + (m === cur ? ' sel' : '') + '" type="button" data-mode="' + esc(m) + '" aria-pressed="' + (m === cur) + '" style="flex-direction:column;align-items:flex-start;gap:2px"><b>' +
    esc(T['mode.' + m][0]) + '</b><span style="text-align:left">' + esc(T['mode.' + m][1]) + '</span></button>').join(''); }
function closeModes(quiet){ if(!modeOpen) return; modeOpen = false; K.veil.classList.remove('show'); K.sheet.classList.remove('show'); if(!quiet) $('mode-btn').focus({preventScroll: true}); }
// the 'Who approves' sheet, its veil and the toast: the shell lends its shared ones; mounted alone, the page builds them at the end of its root
const kit = (el, k) => k && k.sheet && k.veil && k.toast ? k : (el.insertAdjacentHTML('beforeend', '<div class="veil"></div><div class="sheet" role="dialog" aria-modal="true"><h3></h3><div class="ctx"></div><div></div><p class="hint"></p>' +
  '<button class="done" type="button">' + esc(T['pr.sheet.done']) + '</button></div><div class="toast" role="status"></div>'), {veil: el.querySelector(':scope > .veil'), sheet: el.querySelector(':scope > .sheet'), toast: el.querySelector(':scope > .toast')});
function render(el, strings, lent){
  T = strings; root = el; const w = k => esc(T[k]);
  el.querySelector('[data-slot=head]').innerHTML = '<h1>' + w('re.h1') + '</h1><p class="lede">' + w('re.lede') + '</p>';
  el.querySelector('[data-slot=body]').innerHTML = '<div class="tele" id="re-tele"></div><div class="seg pts" id="re-pts" role="tablist" aria-label="' + w('re.points') + '"></div><p class="ptnote" id="re-ptnote"></p><p class="sub" id="re-ro"></p><div id="list"></div><div class="pager" id="re-pager"></div>' +
    '<div class="legend"><span><span class="dot"></span><span>' + w('re.legend.mine') + '</span></span><span><span class="dot hollow"></span><span>' + w('re.legend.tuned') + '</span></span><span style="color:var(--warm)">' + w('re.legend.core') + '</span><span>' + w('re.legend.order') + '</span></div>' +
    '<p class="how"><b>' + w('re.how.b') + '</b> <span>' + w('re.how') + '</span></p><h2>' + w('pr.h2') + '</h2><p class="sub">' + w('pr.sub') + '</p>' +
    '<div class="autorow" id="approve-row" hidden><button class="btn" id="mode-btn" type="button"></button><div><b>' + w('pr.who') + '</b><p id="mode-what"></p></div></div><div id="props"></div>' +
    '<h2>' + w('cd.h2') + '</h2><p class="sub">' + w('cd.sub') + '</p><div id="cands"></div><h2>' + w('re.changes') + '</h2><p class="sub">' + w('re.changes.sub') + '</p><ul class="hist" id="re-hist"></ul>';
  K = kit(el, lent); $('mode-btn').addEventListener('click', () => { if(!P) return; modeOpen = true; drawModes(); K.veil.classList.add('show'); K.sheet.classList.add('show'); part('.done').focus({preventScroll: true}); });
  part('.ctx + div').addEventListener('click', async e => { const x = modeOpen && e.target.closest('[data-mode]'); if(!x) return; await act({action: 'approval_mode.set', value: x.dataset.mode}, t('done.mode', {m: T['mode.' + x.dataset.mode][0]})); if(modeOpen) drawModes(); });
  part('.done').addEventListener('click', () => closeModes()); K.veil.addEventListener('click', () => closeModes());
  document.addEventListener('keydown', e => { if(e.key === 'Escape') closeModes(); if(e.key === 'Enter' && e.target.matches('#props input.why')) e.target.parentNode.querySelector('[data-act="reject"]').click(); });
  root.addEventListener('keydown', e => { if(e.key === 'Enter' && e.target.matches('[data-p],[data-per]')) e.target.click(); });     // the points and page sizes are links: Enter works as on a button
  root.addEventListener('click', e => { const x = e.target.closest('[data-act]'); if(!x || busy) return;
    const a = x.dataset.act, id = x.dataset.id, why = root.querySelector('#props input.why');
    if(a === 'cancel' || (a === 'reject' && rejecting !== id)){ rejecting = a === 'cancel' ? null : id; draw(); const i = root.querySelector('#props input.why'); if(i) i.focus(); return; }
    if(a === 'reject' && !why.value.trim()){ toast(T['err.reason_required']); why.focus(); return; }
    const plan = mine('needs_you', 'plan').find(x => x.id === id);     // a plan's approval names the drafts it was shown
    act(Object.assign({action: 'proposals.' + a, id}, a === 'reject' ? {reason: why.value.trim()} : {}, plan ? {drafts: plan.drafts} : {}), T['done.' + a]); });
  root.addEventListener('click', e => { const x = e.target.closest('[data-p],[data-pg],[data-per]'); if(!x || x.disabled) return;
    if(x.dataset.p){ point = x.dataset.p; page = 0; points(); list(); } else if(x.dataset.pg){ page += +x.dataset.pg; list(); $('re-pts').scrollIntoView({block: 'start', behavior: 'smooth'}); }
    else { per = +x.dataset.per; page = 0; list(); } });
}
return {render, refresh: () => load(), hide: () => closeModes(true)};     // hide: the shell is showing another page
})
