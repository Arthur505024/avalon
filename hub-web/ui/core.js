// The helpers of every new page (docs/new-pages.md), taken over from the two trial pages so that each exists once. T holds the words
// of the page in one language; a sentence is one string with {places}, never glued from parts. No framework, no build step.
const $ = id => document.getElementById(id), LANG = document.documentElement.lang || 'en';
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, ch => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[ch]));

// ── words ──
const word = (k, o) => { const s = Object.hasOwn(T, k) ? T[k] : k; return Array.isArray(s) ? s[(o && o.n) === 1 ? 0 : 1] : s; };          // [one, many] is chosen by {n}
const fill = (s, o, put) => s.replace(/\{(\w+)\}/g, (m, x) => o && o[x] != null ? put(o[x]) : m);
const t = (k, o) => fill(word(k, o), o, String);                                                       // plain text
const th = (k, o) => fill(esc(word(k, o)), o, v => v.h != null ? v.h : esc(v));                        // HTML: a value is escaped unless it is {h: html}
const known = (k, raw) => Object.hasOwn(T, k) ? t(k) : raw == null ? '' : String(raw);                 // a code the table does not know is shown as it came
const dots = a => a.filter(Boolean).join(' · ');
const name = s => s ? String(s).charAt(0).toUpperCase() + String(s).slice(1) : '';                     // vendor names arrive in lower case
const sid = id => String(id).slice(0, 4).toUpperCase();
const usd = v => typeof v !== 'number' ? t('none.cost') : v > 0 && v < .01 ? '<$0.01' : '$' + v.toFixed(2);
function speak(root = document){                                                                       // the words written in the page itself
  for(const e of root.querySelectorAll('[data-t]')) e.textContent = t(e.dataset.t);
  for(const e of root.querySelectorAll('[data-t-label]')) e.setAttribute('aria-label', t(e.dataset.tLabel));
  for(const e of root.querySelectorAll('[data-t-hint]')) e.placeholder = t(e.dataset.tHint);
}
const tell = s => { $('told').textContent = ''; setTimeout(() => { $('told').textContent = s; }, 50); };        // read out by a screen reader, also when it is the same sentence again

// ── time: by the clock of the host, shown in the time zone of the person ──
let skew = 0;
const now = () => Date.now() / 1000 + skew;
const format = o => new Intl.DateTimeFormat(LANG, o), FORMAT = {time: format({hour: '2-digit', minute: '2-digit', hourCycle: 'h23'}), week: format({weekday: 'short'}), day: format({month: 'numeric', day: 'numeric'})};
const clock = s => FORMAT.time.format(s * 1000);
const midnight = () => new Date(now() * 1000).setHours(0, 0, 0, 0) / 1000;
const stamp = s => s == null ? t('none.time') : s >= midnight() && s < midnight() + 86400 ? clock(s) : FORMAT.day.format(s * 1000);     // for a narrow column
const when = s => s == null ? t('none.time') : s >= midnight() && s < midnight() + 86400 ? clock(s) : (Math.abs(now() - s) < 6.5 * 86400 ? FORMAT.week : FORMAT.day).format(s * 1000) + ' ' + clock(s);
const age = s => s < 90 ? t('time.sec', {n: Math.max(0, Math.round(s))}) : s < 7200 ? t('time.min', {n: Math.round(s / 60)}) : s < 172800 ? t('time.hour', {n: Math.round(s / 3600)}) : t('time.day', {n: Math.round(s / 86400)});
const timer = s => { s = Math.max(0, Math.floor(s)); const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, z = n => String(n).padStart(2, '0'); return (h ? h + ':' + z(m) : m) + ':' + z(s % 60); };
setInterval(() => { if(!document.hidden) for(const e of document.querySelectorAll('[data-t0]')) e.textContent = timer(now() - e.dataset.t0); }, 1000);     // <time data-t0="…"> counts by itself

// ── asking the server: one shape for every answer, {state, data}. state: ok, signin, demo, refused, unavailable, offline ──
async function ask(url, o){
  let r; try{ r = await fetch(url, Object.assign({cache: 'no-store', redirect: 'manual', signal: AbortSignal.timeout?.(20000)}, o)); } catch(e){ return {state: 'offline', data: {}}; }
  const data = await r.json().catch(() => ({})), at = Date.parse(r.headers.get('date')) / 1000;
  if(at) skew = Math.abs(at - Date.now() / 1000) < 3 ? 0 : at - Date.now() / 1000;
  if(r.ok && data.ok !== false) return {state: 'ok', data};
  if(/^demo/.test(data.error)) return {state: 'demo', data};
  return {state: r.type === 'opaqueredirect' || r.status === 401 || r.status === 403 ? 'signin' : r.status >= 500 ? 'unavailable' : 'refused', data};        // a sign-in that ran out answers with a redirect
}
const get = url => ask(url);
const post = (url, body) => ask(url, {method: 'POST', keepalive: true, headers: {'Content-Type': 'application/json', 'X-Avalon': '1'}, body: JSON.stringify(body)});
function poll(fn, seconds){                                                                            // now, then again and again; never two at once, never while the tab is hidden. → call it to read at once
  let next = 0, busy = false, again = false;
  const run = async () => {
    clearTimeout(next); if(busy){ again = true; return; } busy = true;
    try{ await fn(); } finally{ busy = false; if(again){ again = false; run(); } else if(!document.hidden) next = setTimeout(run, seconds * 1000); }
  };
  document.addEventListener('visibilitychange', () => { if(document.hidden) clearTimeout(next); else run(); });
  run(); return run;
}

// ── writing a part of the page again without disturbing the person in it: focus, half-written text, caret and scroll stay. A control is
// found again by its id or its data-* attributes, so give every control one of them. Clear a field yourself once its text was sent. ──
const drawn = new WeakMap(), later = new Map(); let composing = null;
addEventListener('compositionstart', e => { composing = e.target; });
addEventListener('compositionend', () => { composing = null; setTimeout(() => { const all = [...later]; later.clear(); for(const [box, html] of all) draw(box, html); }); });
const mark = e => e.id ? '#' + CSS.escape(e.id) : [...e.attributes].filter(a => a.name.startsWith('data-')).map(a => '[' + a.name + '="' + CSS.escape(a.value) + '"]').join('');
function draw(box, html){
  if(composing && box.contains(composing)){ later.set(box, html); return; }                            // an input method is in the middle of a word
  if(drawn.get(box) === html) return; drawn.set(box, html);
  const on = box.contains(document.activeElement) && document.activeElement !== box ? document.activeElement : null, place = e => { const m = mark(e); return m && [m, [...box.querySelectorAll(m)].indexOf(e)]; };
  const find = p => p && box.querySelectorAll(p[0])[p[1]], at = on && place(on), caret = on && on.selectionStart != null ? [on.selectionStart, on.selectionEnd] : null;
  const typed = [...box.querySelectorAll('textarea,input:not([type=checkbox]):not([type=radio])')].filter(e => e.value !== e.defaultValue).map(e => [place(e), e.value]);
  const rolled = [box, ...box.querySelectorAll('[id],[data-scroll]')].filter(e => e.scrollTop || e.scrollLeft).map(e => [e === box ? null : place(e), e.scrollTop, e.scrollLeft]);
  box.innerHTML = html;
  for(const [p, v] of typed){ const e = find(p); if(e) e.value = v; }
  for(const [p, y, x] of rolled){ const e = p ? find(p) : box; if(e){ e.scrollTop = y; e.scrollLeft = x; } }
  if(!on) return;
  const e = find(at); if(!e || e.disabled){ box.tabIndex = -1; box.focus({preventScroll: true}); return; }         // the control is gone: stay in this part of the page
  e.focus({preventScroll: true}); if(caret) e.setSelectionRange(caret[0], caret[1]);
}
speak();
$('skip').addEventListener('click', () => { const e = $('main'); e.tabIndex = -1; e.focus(); });
