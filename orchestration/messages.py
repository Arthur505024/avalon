"""Events with codes -> one sentence for people. cause, reason_code and state only choose the sentence; no code or empty field is ever shown.
A single event with a summary by a model shows that. now comes from the caller (tests fix it), else the present."""
import re, time
from datetime import datetime, timedelta, timezone
LANGS = ('en', 'zh-TW', 'zh-CN', 'ja')
HOST_TZ = timezone(timedelta(hours=8))  # this machine; callers may pass another one
_N = {'en': 'one two three four five six seven eight nine ten'.split(),
      'zh': '一 兩 三 四 五 六 七 八 九 十'.split(), 'ja': '一 二 三 四 五 六 七 八 九 十'.split()}
_STEP = {
    'en': {'build': 'building', 'scope': 'the scope check', 'test': 'testing', 'review': 'review', 'merge': 'merging', 'verify': 'the second test', 'post': 'follow-up', 'confirm': 'confirmation', 'deploy': 'the release', 'done': 'the finish', 'children': 'child cards', 'final': 'the last check'},
    'zh-TW': {'build': '建置', 'scope': '範圍檢查', 'test': '測試', 'review': '審查', 'merge': '合併', 'verify': '合併後測試', 'post': '收尾', 'confirm': '確認', 'deploy': '上線', 'done': '完成', 'children': '子卡', 'final': '最後檢查'},
    'zh-CN': {'build': '构建', 'scope': '范围检查', 'test': '测试', 'review': '审查', 'merge': '合并', 'verify': '合并后测试', 'post': '收尾', 'confirm': '确认', 'deploy': '上线', 'done': '完成', 'children': '子卡', 'final': '最后检查'},
    'ja': {'build': 'ビルド', 'scope': '範囲の確認', 'test': 'テスト', 'review': 'レビュー', 'merge': 'マージ', 'verify': 'マージ後のテスト', 'post': '後始末', 'confirm': '確認', 'deploy': 'リリース', 'done': '完了', 'children': '子カード', 'final': '最終確認'}}
_ACT = {
    'en': {'review_reject': 'was sent back', 'reviewer_failure': 'did not get a finished review', 'test_fail': 'failed its tests', 'test_timeout': 'ran out of time in testing', 'build_timeout': 'ran out of time while building', 'guard': 'stopped because a change fell outside what it may touch', 'merge_conflict': 'could not be merged', 'timeout': 'ran out of time', 'crash': 'stopped unexpectedly', 'flapping': 'keeps starting and stopping', 'other': 'needs another look'},
    'zh-TW': {'review_reject': '被退回來了', 'reviewer_failure': '審查沒有做完', 'test_fail': '測試沒有過', 'test_timeout': '測試時間不夠', 'build_timeout': '建置時間不夠', 'guard': '改到了允許範圍以外,先停下來', 'merge_conflict': '合併時撞到衝突', 'timeout': '時間不夠', 'crash': '中途停掉了', 'flapping': '一直反覆啟動又停下', 'other': '需要再看一次'},
    'ja': {'review_reject': '差し戻されました', 'reviewer_failure': 'レビューが終わりませんでした', 'test_fail': 'テストが通りませんでした', 'test_timeout': 'テストの時間が足りませんでした', 'build_timeout': 'ビルドの時間が足りませんでした', 'guard': '触ってよい範囲の外を変えたので止まりました', 'merge_conflict': 'マージで衝突しました', 'timeout': '時間が足りませんでした', 'crash': '途中で止まりました', 'flapping': '起動と停止を繰り返しています', 'other': 'もう一度見る必要があります'}}
_REASON = {
    'en': {'awaiting_confirmation': 'is waiting for you to confirm', 'awaiting_approval': 'is waiting for your approval', 'goal_off': 'is held because its goal is switched off', 'slots': 'is waiting for a free slot', '': 'is waiting for you'},
    'zh-TW': {'awaiting_confirmation': '在等你確認', 'awaiting_approval': '在等你批准', 'goal_off': '因為目標關著,先停著', 'slots': '在等空的名額', '': '在等你'},
    'ja': {'awaiting_confirmation': '確認を待っています', 'awaiting_approval': '承認を待っています', 'goal_off': '目標がオフなので止まっています', 'slots': '実行枠が空くまで待っています', '': 'あなたを待っています'}}
_STATE = {
    'en': {'queued': 'is in the queue', 'running': 'is underway', 'parked': 'is paused', 'done': 'is finished', 'closed': 'is closed',
           'live': 'is live', 'awaiting_confirmation': 'is waiting for you to confirm before it goes live'},
    'zh-TW': {'queued': '在排隊', 'running': '正在進行', 'parked': '先停著', 'done': '做完了', 'closed': '已結案',
              'live': '已經上線', 'awaiting_confirmation': '在等你確認後才上線'},
    'ja': {'queued': '並んでいます', 'running': '進んでいます', 'parked': '止まっています', 'done': '終わりました', 'closed': '閉じました',
           'live': '公開されています', 'awaiting_confirmation': '確認を待ってから公開します'}}
_SIMP = str.maketrans('為從後來審沒測試過夠許範圍併衝復啟動額還約鐘會這張當時標關著認隊進結確經線腦現開處負擔憶體滿',
                       '为从后来审没测试过够许范围并冲复启动额还约钟会这张当时标关着认队进结确经线脑现开处负担忆体满')
# Status lines of the scheduler itself, not summaries by a model: taken as a summary, they would be shown word for word and never be joined
_SYS_QUOTA = re.compile(r'waiting for (?P<vendor>\S+) quota until (?P<md>\d{2}/\d{2}) (?P<hm>\d{2}:\d{2}) Taipei')
_SYS_CPU = re.compile(r'CPU pressure (?P<hi>\d+(?:\.\d+)?) >= (?P<lim>\d+(?:\.\d+)?)')
_SYS_MEM = re.compile(r'memory pressure (?P<hi>\d+(?:\.\d+)?) >= (?P<lim>\d+(?:\.\d+)?)')
_VENDOR = re.compile(r'\b(gemini|claude|codex|grok|cursor|antigravity)\b', re.I)
_FALL = {'en': 'needs another look', 'ja': 'もう一度見る必要があります', 'zh-TW': '需要再看一次'}
def _lang(lang):
    return lang if lang in LANGS else 'en'
def _clean(v):
    s = ' '.join(v.split()) if isinstance(v, str) else ''
    return '' if s.lower() in ('none', 'null', 'undefined') else s
def _epoch(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
def _pack(lang):
    return 'zh-TW' if lang == 'zh-CN' else lang if lang in _ACT else 'en'
def _han(text, lang):
    return text.translate(_SIMP) if lang == 'zh-CN' else text
def _num(n, lang):
    words = _N['zh'] if str(lang).startswith('zh') else _N.get(lang, _N['en'])
    return words[n - 1] if 1 <= n <= 10 else str(n)
def _times(n, lang):
    w = _num(n, lang)
    return (f'{w} time' if n == 1 else f'{w} times') if lang == 'en' else f'{w}回' if lang == 'ja' else f'{w}次'
def _step(code, lang):
    table = _STEP.get(_lang(lang), _STEP['en'])
    return table.get(code) or _STEP['en'].get(code, '') if _clean(code if isinstance(code, str) else '') else ''
def _since(ts, now, tz, lang):
    ts = _epoch(ts)
    if ts is None or ts > now:
        return ''
    then, cur = datetime.fromtimestamp(ts, tz), datetime.fromtimestamp(now, tz)
    clock = then.strftime('%H:%M')
    same = then.date() == cur.date()
    days = (cur.date() - then.date()).days
    if lang == 'en':
        return f'since {clock}' if same else 'since yesterday' if days <= 1 else f'since {_num(days, lang)} days ago'
    if lang == 'ja':
        return f'{clock} から' if same else '昨日から' if days <= 1 else f'{_num(days, lang)}日前から'
    return _han(f'從 {clock} 起' if same else '從昨天起' if days <= 1 else f'從{_num(days, lang)}天前起', lang)
def _back(until, now, lang):
    until = _epoch(until)
    if until is None:
        return ''
    delta = until - now
    if delta <= 90:
        return {'en': 'back any moment', 'ja': 'すぐ戻る'}.get(lang, _han('隨時會回來', lang))
    n, unit = (int(round(delta / 60)), 'm') if int(round(delta / 60)) < 90 else (max(1, int(round(delta / 3600))), 'h')
    if lang == 'en':
        word = 'minute' if unit == 'm' else 'hour'
        return f'back in about {n} {word}' if n == 1 else f'back in about {n} {word}s'
    if lang == 'ja':
        return f'およそ{n}{"分" if unit == "m" else "時間"}後に戻る'
    return _han(f'大約 {n} {"分鐘" if unit == "m" else "小時"}後會回來', lang)
def _who(card, lang):
    if lang == 'en':
        return card or 'The card'
    if lang == 'ja':
        return (card or 'このカード') + 'は'
    return _han(card or '這張卡', lang)
def _shown_num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return ''
    return str(int(v)) if float(v).is_integer() else str(v)
def _param(ev, *keys):
    bag = ev.get('params') if isinstance(ev.get('params'), dict) else {}
    for k in keys:
        if (got := ev.get(k)) is not None:
            return got
        if (got := bag.get(k)) is not None:
            return got
    return None
def _clock_until(m, now, tz):
    """The scheduler writes a deadline as "month/day hh:mm Taipei"; the year comes from now."""
    cur = datetime.fromtimestamp(now, tz)
    month, day = (int(x) for x in m.group('md').split('/'))
    hour, minute = (int(x) for x in m.group('hm').split(':'))
    try:
        then = datetime(cur.year, month, day, hour, minute, tzinfo=tz)
    except ValueError:
        return None
    gap = (then - cur).total_seconds()
    try:
        if gap > 200 * 86400:
            then = then.replace(year=cur.year - 1)
        elif gap < -200 * 86400:
            then = then.replace(year=cur.year + 1)
    except ValueError:
        return None
    return then.timestamp()
def _status_line(ev):
    return next((s for k in ('detail', 'reason', 'summary') if (s := _clean(ev.get(k)))), '')
def _quota_line(text):
    low = text.lower()
    return low.startswith('waiting for ') and 'quota' in low
def _card_name(ev):
    return _clean(ev.get('card') or ev.get('title')) if isinstance(ev, dict) else ''
def _enrich(ev, now, tz):
    """Take vendor, deadline and load out of a status line. Fields that are there stay, and so does the owner's reason code."""
    ev, owner = dict(ev), set(_REASON['en']) - {''}
    text = _status_line(ev)

    def take(code):
        if ev.get('reason_code') not in owner:
            ev['reason_code'] = code
    if (m := _SYS_QUOTA.search(text)):
        ev['vendor'] = _clean(ev.get('vendor')) or m.group('vendor')
        if _epoch(ev.get('until')) is None and (until := _clock_until(m, now, tz)) is not None:
            ev['until'] = until
        if ev.get('cause') in (None, '', 'other'):
            ev['cause'] = 'quota'
    elif (m := _SYS_CPU.search(text)):
        take('cpu')
        ev.setdefault('pressure', float(m.group('hi')))
        ev.setdefault('limit', float(m.group('lim')))
    elif (m := _SYS_MEM.search(text)):
        take('memory')
        ev.setdefault('pressure', float(m.group('hi')))
        ev.setdefault('limit', float(m.group('lim')))
    elif text == 'host pressure unknown':
        take('pressure_unknown')
    elif _quota_line(text):
        if ev.get('cause') in (None, '', 'other'):
            ev['cause'] = 'quota'
        if not _clean(ev.get('vendor')) and (found := _VENDOR.search(text)):
            ev['vendor'] = found.group(1)[:1].upper() + found.group(1)[1:]
    if ev.get('reason_code') in ('cpu', 'memory', 'pressure_unknown'):
        ev['summary'] = None
    return ev
def _busy(card, kind, hi, limit, lang):
    """The machine is too busy, or we do not know how busy: this does not wait for the owner."""
    n, lim, who = _shown_num(hi), _shown_num(limit), _clean(card)
    if kind == 'pressure_unknown':
        if lang == 'en':
            return (f'{who} is not starting yet, because the computer\'s load is still unknown.' if who
                    else 'New work is not starting yet, because the computer\'s load is still unknown.')
        if lang == 'ja':
            return (f'{who}は、コンピュータの負荷がまだ分からないので始めていません。' if who
                    else 'コンピュータの負荷がまだ分からないので、新しい仕事は始めていません。')
        return _han((f'還不知道電腦有多忙，{who}先不開始。' if who else '還不知道電腦有多忙，先不開始新的工作。'), lang)
    load = {'cpu': ('processor load', '處理器負擔', 'プロセッサの負荷'),
            'memory': ('memory load', '記憶體負擔', 'メモリの負荷')}[kind if kind in ('cpu', 'memory') else 'cpu']
    if lang == 'en':
        head = f'{who} is not starting' if who else 'New work is not starting'
        tail = f': {load[0]} is {n} and the limit is {lim}' if n and lim else ''
        return f'{head}, because the computer is too busy{tail}.'
    if lang == 'ja':
        tail = f'{load[2]}は{n}で、上限は{lim}です' if n and lim else f'{load[2]}が上限を超えています'
        return (f'{who}は、コンピュータが忙しすぎてまだ始めません。{tail}。' if who
                else f'コンピュータが忙しすぎて、新しい仕事はまだ始めません。{tail}。')
    tail = f'{load[1]}已經到 {n}，上限是 {lim}' if n and lim else f'{load[1]}超過上限'
    head = f'{who}先不開始' if who else '先不開始新的工作'
    return _han(f'{head}，因為電腦太忙：{tail}。', lang)
def _quota(card, vendor, step, since, back, lang):
    if lang == 'en':
        head = ' '.join(p for p in (card or 'Work', 'has been waiting' if since else 'is waiting',
                                    f'on {vendor}' if vendor else 'on a full allowance', f'during {step}' if step else '') if p)
        tail = f' {since}, and should be {back}' if since and back else f' {since}' if since else f', and should be {back}' if back else ''
        return head + tail + '.'
    if lang == 'ja':
        bits = [f'{card}は{step}の途中' if card and step else f'{card}は作業の途中' if card else '作業の途中',
                f'{vendor} の枠が足りない' if vendor else '枠が足りない']
        bits += [p for p in (f'{since}待っている' if since else '', back) if p]
        return '、'.join(bits) + '。'
    bits = [f'{card}還在{step}' if card and step else f'{card}還在進行' if card else '工作還在進行',
            f'{vendor} 的額度不夠' if vendor else '額度不夠']
    bits += [p for p in (f'{since}就在等' if since else '', back) if p]
    return _han('，'.join(bits) + '。', lang)
def _act(card, vendor, step, cause, lang):
    pack = _pack(lang)
    act = _ACT[pack][cause]
    if lang == 'en':
        return ' '.join(p for p in (f'{_who(card, lang)} {act}', f'by {vendor}' if vendor else '', f'during {step}' if step else '') if p) + '.'
    if lang == 'ja':
        return f'{_who(card, lang)}{act}' + (f'（{vendor}）' if vendor else '') + (f'、{step}のとき' if step else '') + '。'
    return _han(f'{_who(card, lang)}{act}' + (f'，{vendor} 那邊' if vendor else '') + (f'，當時在{step}' if step else '') + '。', lang)
def _named(card, act, lang):
    if lang == 'en':
        return f'{_who(card, lang)} {act}.'
    if lang == 'ja':
        return f'{_who(card, lang)}{act}。'
    return _han(f'{_who(card, lang)}{act}。', lang)
def _pick_state(ev, cause, reason):
    state = ev.get('state') if isinstance(ev.get('state'), str) else ''
    if state in _STATE['en']:
        return state
    if cause in _STATE['en'] and cause not in _ACT['en']:
        return cause
    if reason in _STATE['en']:
        return reason
    return ''
def _one(ev, lang, now, tz):
    lang = _lang(lang)
    card, vendor, step = _card_name(ev), _clean(ev.get('vendor')), _step(ev.get('step'), lang)
    since, back = _since(ev.get('since'), now, tz, lang), _back(ev.get('until'), now, lang)
    cause = ev.get('cause') if isinstance(ev.get('cause'), str) else ''
    reason = ev.get('reason_code')
    reason = reason.strip() if isinstance(reason, str) else ''
    # Load is a matter for the system. An unknown reason must not read "waits for you" either: that is only for an empty reason
    if reason in ('cpu', 'memory', 'pressure_unknown'):
        return _busy(card, reason, _param(ev, 'pressure', 'psi_cpu', 'psi_mem'), _param(ev, 'limit', 'psi_cpu_max', 'psi_mem_max'), lang)
    # other = nothing better to say; if a confirmation or a full slot is known, say that
    if cause == 'quota':
        return _quota(card, vendor, step, since, back, lang)
    if (picked := _pick_state(ev, cause, reason)) and cause not in _ACT['en']:
        table = _STATE.get(_pack(lang), _STATE['en'])
        said = _named(card, table[picked], lang)
        return said[:-1] + f' during {step}' + said[-1:] if lang == 'en' and step and picked == 'running' else said
    if cause in _ACT['en'] and not (cause == 'other' and reason in _REASON['en']):
        return _act(card, vendor, step, cause, lang)
    if reason:
        table = _REASON[_pack(lang)]
        return _named(card, table[reason], lang) if reason in table else _named(card, _FALL.get(_pack(lang), _FALL['en']), lang)
    state = ev.get('state') if isinstance(ev.get('state'), str) else ''
    table = _STATE.get(_pack(lang), _STATE['en'])
    if state in table:
        said = _named(card, table[state], lang)
        return said[:-1] + f' during {step}' + said[-1:] if lang == 'en' and step and state == 'running' else said
    return _named(card, _FALL.get(_pack(lang), _FALL['en']), lang)
def _moment(ev):
    return next((got for k in ('ts', 'at', 'since') if (got := _epoch(ev.get(k))) is not None), None)
def _system_text(s):
    return bool(_SYS_QUOTA.search(s) or _SYS_CPU.search(s) or _SYS_MEM.search(s) or s == 'host pressure unknown' or _quota_line(s))
def _shown(ev):
    """Show a summary only when a model wrote it. If it begins with a reason code or is a status line of the scheduler, make a sentence."""
    s = _clean(ev.get('summary') if isinstance(ev, dict) else '')
    ev = ev if isinstance(ev, dict) else {}
    codes = [c for c in (ev.get('reason_code'), ev.get('state')) if isinstance(c, str) and c]
    cause = ev.get('cause') if isinstance(ev.get('cause'), str) and ev.get('cause') != 'other' else ''
    codes += [cause] if cause else []
    if _system_text(s) or any(s == c or s.startswith(c + ':') or s.startswith(c + '：') for c in codes):
        return ''
    return s


def _when(ev, now, tz, lang):
    """The day in a joined sentence, by local time, so that last night is not today. No time = today (old callers)."""
    ts = _moment(ev)
    days = 0 if ts is None else max(0, (datetime.fromtimestamp(now, tz).date() - datetime.fromtimestamp(ts, tz).date()).days)
    if lang == 'en':
        return 'today' if not days else 'yesterday' if days == 1 else f'{_num(days, lang)} days ago'
    if lang == 'ja':
        return '今日' if not days else '昨日' if days == 1 else f'{_num(days, lang)}日前'
    return _han('今天' if not days else '昨天' if days == 1 else f'{_num(days, lang)}天前', lang)


def _repeat(group, lang, now, tz):
    lang, n, ev = _lang(lang), len(group), group[0]
    card, vendor, times = _card_name(ev), _clean(ev.get('vendor')), _times(len(group), _lang(lang))
    when = _when(ev, now, tz, lang)
    if ev.get('cause') == 'quota':
        back = _back(ev.get('until'), now, lang)
        if lang == 'en':
            tail = f', {back}' if back else ''
            return f'Waited {times}' + (f' for {vendor}' if vendor else '') + f' {when}{tail}' + (f' on {card}' if card else '') + '.'
        if lang == 'ja':
            tail = f'。{back}' if back else ''
            return f'{when}は{(card + "で") if card else ""}{(vendor + " を") if vendor else ""}{times}待った{tail}。'
        extra = f'，{back}' if back else ''
        return _han(f'{card or ""}{when}' + (f'為了 {vendor} ' if vendor else '') + f'等了{times}{extra}。', lang)
    base = _one({**ev, 'summary': None, 'since': None, 'until': None}, lang, now, tz).rstrip('.。')
    if lang == 'en':
        return f'{base} {times} {when}.'
    if lang == 'ja':
        return f'{base}、{when}で{times}。'
    return _han(f'{base}，{when}{times}。', lang)
def sentence(event, lang='en', now=None, tz=None):
    """One event, one sentence: the summary if a model wrote one, else made from the codes."""
    now, tz = time.time() if now is None else now, HOST_TZ if tz is None else tz
    event = _enrich(event or {}, now, tz)
    summary = _shown(event)
    return summary or re.sub(r' +', ' ', _one(event, lang, now, tz)).strip()
def render(events, lang='en', now=None, tz=None):
    """Events with the same cause, vendor and card become one sentence with a count; those with a summary by a model stay apart."""
    now, tz = time.time() if now is None else now, HOST_TZ if tz is None else tz
    groups, order = {}, []
    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        ev = _enrich(ev, now, tz)
        ts = _moment(ev)
        day = None if ts is None else datetime.fromtimestamp(ts, tz).date()
        key = (ev.get('cause') or ev.get('reason_code') or ev.get('state') or '', _clean(ev.get('vendor')), _card_name(ev), day)
        order.append(key) if key not in groups else None
        groups.setdefault(key, []).append(ev)
    out = []
    for key in order:
        plain = [e for e in groups[key] if not _shown(e)]
        told = [e for e in groups[key] if _shown(e)]
        out.append(_repeat(plain, lang, now, tz) if len(plain) >= 2 else None)
        out.extend(sentence(e, lang, now, tz) for e in (plain if len(plain) < 2 else []))
        out.extend(sentence(e, lang, now, tz) for e in told)
    return [x for x in out if x]
