function repeatLabel(t){
  if(t.repeat !== 'daily' && t.repeat !== 'weekly') return '';
  const h = Number.isInteger(t.repeat_hour) && t.repeat_hour >= 0 && t.repeat_hour <= 23 ? t.repeat_hour : 4;
  const auto = ((((D.brain || {}).policy || {}).kinds || {})[t.kind || 'chore'] || {}).autonomy === 'auto';
  return 'REPEATS ' + t.repeat.toUpperCase() + ' ' + String(h).padStart(2, '0') + ':00' + (auto ? '' : ' (needs you to press run)');
}
const taskWaiting = t => t.status === 'review' ||
  (!t.running && t.status !== 'done' && (t.blocked_owner === 'arthur' || (!t.blocked_owner && !!t.blocked_on)));
const taskElapsed = s => s == null || !Number.isFinite(Number(s)) ? '' :
  s < 90 ? Math.max(0, Math.round(s)) + ' s' : Math.floor(s / 60) + ' min';
const taskTitle = title => String(title || 'Untitled task').replace(/^Backlog task(?: \(auto\))?: /, '');
function setTask(b){ return act({action:'backlog.set', id:b.dataset.id, status:b.dataset.status}); }
function runTask(b, extra){
  return act({action:'backlog.run', id:b.dataset.id, agent:b.dataset.agent, mode:'read', extra});
}
