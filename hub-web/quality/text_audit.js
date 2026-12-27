// Text audit for the 'text-contrast' and 'text-size' rules in rules.json (dim or small text is hard to read on a phone).
// textAudit(params) runs inside the page and returns facts plus the offending text nodes:
//   contrast: [{sel, text, ratio, fg, bg}]  every visible text node below params.min_ratio against its effective background
//   size:     [{sel, text, px, upper}]      below params.min_px, or below params.min_upper_px when the text reads as uppercase
// Skipped: hidden or zero-size text, opacity 0, anything inside params.skip (disabled, aria-hidden, switched off, dropped),
// and text whose background is an image or gradient (unknown colour; counted in `unknown`).
// Usage (Node / Playwright): const { source } = require('./text_audit.js'); await page.evaluate(`(${source})(${JSON.stringify(p)})`)
'use strict';
function textAudit(p) {
  p = Object.assign({ min_ratio: 4.5, min_px: 13.5, min_upper_px: 11, page_bg: [0, 0, 0],
    skip: ':disabled,[aria-disabled="true"],[aria-hidden="true"],[inert],.off,.dropped,.disabled' }, p || {});
  const rgba = (s) => { const m = /rgba?\(([^)]+)\)/.exec(s || ''); if (!m) return null;
    const v = m[1].split(/[ ,/]+/).filter(Boolean).map(Number); return [v[0], v[1], v[2], v.length > 3 ? v[3] : 1]; };
  const over = (top, under) => top.slice(0, 3).map((c, i) => c * top[3] + under[i] * (1 - top[3]));
  const lum = (c) => { const l = c.map((x) => { x /= 255; return x <= 0.03928 ? x / 12.92 : Math.pow((x + 0.055) / 1.055, 2.4); });
    return 0.2126 * l[0] + 0.7152 * l[1] + 0.0722 * l[2]; };
  const ratio = (a, b) => { const x = lum(a), y = lum(b); return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05); };
  const sel = (el) => { const out = []; for (let e = el; e && e !== document.body && out.length < 3; e = e.parentElement) {
    const c = String(e.getAttribute('class') || '').trim().split(/\s+/).filter(Boolean).slice(0, 2);
    out.unshift(e.tagName.toLowerCase() + (e.id ? '#' + e.id : '') + (c.length ? '.' + c.join('.') : '')); if (e.id) break; }
    return out.join(' > '); };
  const background = (el) => {      // composite the background-colour layers from the element up to the page
    const layers = [];
    for (let e = el; e; e = e.parentElement) {
      const cs = getComputedStyle(e);
      if (cs.backgroundImage && cs.backgroundImage !== 'none') return null;
      const c = rgba(cs.backgroundColor);
      if (c && c[3] > 0) { layers.push(c); if (c[3] >= 1) break; }
    }
    return layers.reverse().reduce((under, top) => over(top, under), p.page_bg);
  };
  const op = new Map(), opacity = (e) => { if (!e) return 1; if (!op.has(e)) op.set(e, Number(getComputedStyle(e).opacity) * opacity(e.parentElement)); return op.get(e); };
  const out = { checked: 0, unknown: 0, contrast: [], size: [] }, seen = new Set();
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let t;
  while ((t = walker.nextNode())) {
    const text = (t.nodeValue || '').replace(/\s+/g, ' ').trim();
    const el = t.parentElement;
    if (!text || !el || ['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE'].includes(el.tagName) || !el.getClientRects().length) continue;
    if (el.closest(p.skip)) continue;
    const cs = getComputedStyle(el);
    if (cs.visibility !== 'visible' || cs.display === 'none') continue;
    const alpha = opacity(el);
    if (alpha < 0.01) continue;
    const r = document.createRange(); r.selectNodeContents(t);
    const box = r.getBoundingClientRect(); if (box.width < 1 || box.height < 1) continue;
    out.checked++;
    const px = parseFloat(cs.fontSize), upper = cs.textTransform === 'uppercase' || (/[A-Z]/.test(text) && !/[a-z]/.test(text));
    const s = sel(el);
    if (px + 0.01 < (upper ? p.min_upper_px : p.min_px) && !seen.has('s' + s)) { seen.add('s' + s); out.size.push({ sel: s, text: text.slice(0, 40), px, upper }); }
    const bg = background(el);
    if (!bg) { out.unknown++; continue; }
    const fg0 = rgba(el instanceof SVGElement ? cs.fill : cs.color) || [255, 255, 255, 1];
    const fg = over([fg0[0], fg0[1], fg0[2], fg0[3] * alpha], bg);
    const k = ratio(fg, bg);
    if (k + 1e-6 < p.min_ratio && !seen.has('c' + s)) {
      seen.add('c' + s);
      out.contrast.push({ sel: s, text: text.slice(0, 40), ratio: Math.round(k * 100) / 100, fg: fg.map(Math.round), bg: bg.map(Math.round) });
    }
  }
  return out;
}
if (typeof module !== 'undefined') module.exports = { textAudit, source: textAudit.toString() };
