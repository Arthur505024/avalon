// The page of parts (/next/kit): made-up data only. It asks the server for nothing.
const STEPS = ['build', 'test', 'review', 'deploy', 'confirm'], AT = 2;
const bar = how => '<div class="pbL" role="img" aria-label="' + esc(t('stage.at', {n: AT + 1, of: STEPS.length, step: t('stage.' + STEPS[AT])})) + '">' + STEPS.map((x, i) => '<div class="' + (i < AT ? 'done' : i === AT ? how : '') + '"><i></i><span>' + esc(t('stage.' + x)) + '</span></div>').join('') + '</div>';
const sample = (key, rank, look, more) => '<div class="card fixed ' + rank + ' ' + (look || '') + '" id="' + key + '" role="button" tabindex="0"><div class="f"><div class="i"><div class="t">' + esc(t('kit.' + key)) + '</div><div class="m">' + esc(t('kit.meta')) + '</div>' + (more || '') + '</div></div></div>';
const slabs = [8, 7, 6, 5, 4, 3, 2, 1].map(n => '<div class="slab s' + n + '"></div>').join('');
draw($('ranks'), ['gold', 'silver', 'iron', 'shadow'].map((rank, i) => sample('p' + i, rank)).join(''));
draw($('states'), sample('run', 'silver', 'run', bar('now')) + sample('wait', 'silver', '', bar('wait')) + sample('you', 'silver', 'warm held') + sample('stop', 'silver', 'err held') +
  '<div class="card mother gold flt c-amber p-pulse" id="mother" style="--c:#ffb340" role="button" tabindex="0">' + slabs + '<div class="f"><div class="i"><div class="t">' + esc(t('kit.mother')) + '</div><div class="m">' + esc(t('kit.fleet')) + '</div><div class="fleet" aria-hidden="true"><i class="done"></i><i class="done"></i><i class="done"></i><i class="out"></i><i></i></div></div></div></div>');
const day = 86400, rows = [['count', '<time data-t0="' + (now() - 754) + '">' + timer(754) + '</time>'], ['today', esc(clock(midnight() + 34200))], ['earlier', esc(when(midnight() - 3 * day + 34200))], ['cost', esc(usd(1.5))], ['nocost', esc(usd(null))]];
draw($('numbers'), rows.map(([k, v]) => '<span>' + esc(t('kit.' + k)) + '<b>' + v + '</b></span>').join(''));
let written = 0;
poll(async () => {
  written += 1;
  draw($('redraw'), '<p>' + esc(t('kit.times', {n: written})) + '</p><label for="words">' + esc(t('kit.label')) + '</label><textarea id="words" rows="2"></textarea><p class="lede">' + esc(t('kit.stays')) + '</p><button type="button" class="btn" id="clear">' + esc(t('kit.clear')) + '</button>');
}, 1);
document.addEventListener('click', e => { if(e.target.id === 'clear'){ $('words').value = ''; $('words').focus(); tell(t('kit.clear')); } });
