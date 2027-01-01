const inl = t => esc(t).replace(/\*\*(.+?)\*\*/g,'<b>$1</b>').replace(/`([^`]+)`/g,'<code>$1</code>').replace(/\[([^\]]+)\]\(([^)]+)\)/g,(_, a, u) => /^https?:/.test(u) && u !== a ? `${a} (${u})` : a);
function md(src){
  let fm = ''; const m = src.match(/^---\n([\s\S]*?)\n---\n?/);
  if(m){ src = src.slice(m[0].length); fm = `<div class="fm">${m[1].split('\n').filter(l => /^(type|updated|source):/.test(l)).map(esc).join(' · ')}</div>`; }
  const L = src.split('\n'); let out = fm, i = 0, para = [];
  const flush = () => { if(para.length){ out += `<p>${inl(para.join(' '))}</p>`; para = []; } };
  while(i < L.length){
    const l = L[i];
    if(l.startsWith('```')){ flush(); let c = []; i++; while(i < L.length && !L[i].startsWith('```')) c.push(L[i++]); i++; out += `<pre><code>${esc(c.join('\n'))}</code></pre>`; continue; }
    if(/^\|/.test(l)){ flush(); let rows = []; while(i < L.length && /^\|/.test(L[i])) rows.push(L[i++]);
      const cells = r => r.replace(/^\||\|$/g,'').split('|').map(c => inl(c.trim()));
      out += `<div class="tw"><table><tr>${cells(rows[0]).map(c => `<th>${c}</th>`).join('')}</tr>${rows.slice(2).map(r => `<tr>${cells(r).map(c => `<td>${c}</td>`).join('')}</tr>`).join('')}</table></div>`; continue; }
    const h = l.match(/^(#{1,3})\s+(.*)/); if(h){ flush(); out += `<h${h[1].length}>${inl(h[2])}</h${h[1].length}>`; i++; continue; }
    if(/^\s*([-*]|\d+\.)\s+/.test(l)){ flush(); const items = []; let k = 0, m;     // a number keeps the value the writer gave it: "do 2" must mean the writer's 2
      for(; i < L.length; i++){ if(m = L[i].match(/^(\s*)(?:[-*]|(\d+)\.)\s+(.*)/)) items.push({d: m[1].length, n: m[2], t: m[3]}); else if(/^\s{2,}\S/.test(L[i])) items[items.length-1].t += ' ' + L[i].trim(); else break; }
      const list = d => { let h = ''; while(k < items.length && items[k].d >= d){ const n = items[k].n != null; let v, last; h += n ? '<ol>' : '<ul>'; while(k < items.length && items[k].d >= d && (items[k].n != null) === n){ const x = items[k++]; if(n){ v = x.n === last ? v + 1 : +x.n; last = x.n; } h += (n ? `<li value="${v}">` : '<li>') + inl(x.t); while(k < items.length && items[k].d > x.d + 1) h += list(items[k].d); h += '</li>'; } h += n ? '</ol>' : '</ul>'; } return h; };
      out += list(0); continue; }
    if(!l.trim()){ flush(); i++; continue; }
    para.push(l.trim()); i++;
  }
  flush(); return out;
}
