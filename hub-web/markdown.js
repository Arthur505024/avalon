const inl = t => esc(t).replace(/\*\*(.+?)\*\*/g,'<b>$1</b>').replace(/`([^`]+)`/g,'<code>$1</code>').replace(/\[([^\]]+)\]\([^)]+\)/g,'$1');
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
    if(/^\s*([-*]|\d+\.)\s+/.test(l)){ flush(); const ol = /^\s*\d+\./.test(l); let items = [];
      while(i < L.length && (/^\s*([-*]|\d+\.)\s+/.test(L[i]) || (/^\s{2,}\S/.test(L[i]) && items.length))){
        if(/^\s*([-*]|\d+\.)\s+/.test(L[i])) items.push(L[i].replace(/^\s*([-*]|\d+\.)\s+/,'')); else items[items.length-1] += ' ' + L[i].trim(); i++; }
      out += `<${ol?'ol':'ul'}>${items.map(x => `<li>${inl(x)}</li>`).join('')}</${ol?'ol':'ul'}>`; continue; }
    if(!l.trim()){ flush(); i++; continue; }
    para.push(l.trim()); i++;
  }
  flush(); return out;
}
