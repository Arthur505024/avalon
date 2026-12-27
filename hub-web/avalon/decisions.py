"""Triage owner decisions and read their cached cards."""
import hashlib
import re
import sys
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from avalon import card_writer


HAND = 'hand_to_system'
DISMISS = 'dismiss'
SNOOZE = 'snooze'
ISSUE_ACTIONS = {'security.reviewed', 'signin.start', 'claude.reset_used'}
CATEGORIES = ('money', 'delete_data', 'access', 'preference', 'risk')


def needs_arthur(item):
    need = item.get('needs_arthur')
    if (isinstance(need, dict) and need.get('category') in CATEGORIES
            and isinstance(need.get('because'), str) and need['because'].strip()):
        return {'category': need['category'], 'because': need['because'].strip()}
    return None


def protected_proposal(item, forbidden):
    hits = forbidden(item)
    gate = item.get('gate')
    if hits:
        protected = '、'.join(hits)
        return {'category': 'access', 'because': f'這項提案涉及受保護的範圍（{protected}），需要你決定是否調整。'}
    if isinstance(gate, dict) and (gate.get('blocked') or gate.get('label') == 'forbidden'):
        area = gate.get('protected_area') or gate.get('reason') or '自動檢查標示的受保護範圍'
        return {'category': 'risk', 'because': f'這項提案觸及禁區（{area}），需要你判斷是否接受風險。'}
    return None


def proposal_need(item, forbidden):
    return protected_proposal(item, forbidden) or needs_arthur(item)


def issue_key(item):
    ident = str(item.get('id') or item.get('text') or '')
    return 'issue-' + hashlib.sha256(ident.encode()).hexdigest()[:24]


def task_needs_takeover(task):
    return task.get('status') != 'done' and not needs_arthur(task) and (
        task.get('status') == 'review' or task.get('owner') == 'arthur' or task.get('blocked_owner') == 'arthur'
    )


def triage(issues, tasks, proposals, forbidden, taken_issues, apply=None):
    """Plan from the current sources and optionally apply each takeover."""
    changes = []
    seen = set()
    for source, items in (('task', tasks), ('proposal', proposals), ('issue', issues)):
        for item in items:
            ident = item.get('id')
            if source == 'task':
                if not task_needs_takeover(item):
                    continue
                action = 'queue cross-vendor review' if item['status'] == 'review' else 'return to todo'
            elif source == 'proposal':
                if not ident or proposal_need(item, forbidden):
                    continue
                action = 'accept proposal'
            else:
                ident = issue_key(item)
                if item.get('owner') != 'arthur' or needs_arthur(item) or ident in taken_issues:
                    continue
                action = 'assign to system'
            title = str(item.get('title') or item.get('text') or ident).splitlines()[0]
            title = card_writer.safe_text(title) or ident
            change = (source, ident, title, action)
            if (source, ident) not in seen and (apply is None or apply(*change)):
                changes.append(change)
                seen.add((source, ident))
    return changes


def owner_issue(item, category, because):
    return dict(item, owner='arthur', needs_arthur={'category': category, 'because': because})


def first_sentence(text):
    first = ' '.join(text.strip().splitlines()[0].split()) if text.strip() else ''
    first = re.sub(r'^(?:Self-heal could not fix|Check failing|Scheduled job failed):\s*', '', first, flags=re.I)
    return re.split(r'(?<=[。！？!?])|(?<=\.)\s', first, maxsplit=1)[0].strip()


def candidates(issues, tasks, proposals, forbidden):
    for source, items, fields in (
        ('issue', issues, ('text', 'details', 'note')),
        ('task', tasks, ('title', 'blocked_text', 'note', 'summary')),
        ('proposal', proposals, ('title', 'why', 'evidence', 'notes', 'files')),
    ):
        for item in items:
            if source != 'issue' and not isinstance(item.get('id'), str):
                continue
            if source == 'task' and item.get('status') == 'done':
                continue
            if source == 'proposal' and item.get('status', 'new') != 'new':
                continue
            protected = protected_proposal(item, forbidden) if source == 'proposal' else None
            need = protected or needs_arthur(item)
            if not need:
                continue
            key = issue_key(item) if source == 'issue' else f'{source}-{item["id"]}'
            details = '\n\n'.join(str(item[k]) for k in fields if item.get(k))
            options = [
                {'label': '明天提醒', 'effect': '如果還沒處理，明天會再顯示這張卡。', 'act': SNOOZE},
                {'label': '關閉這張卡', 'effect': '結束這個請求並保留處理紀錄。', 'act': DISMISS},
            ]
            if source != 'proposal':
                options.insert(0, {'label': '請系統找替代方案', 'effect': '請 Avalon 找出可以安全接手的做法。',
                                   'act': HAND, 'payload': {'mode': 'read'}})
            elif not protected:
                options.insert(0, {'label': '接受提案', 'effect': '把提案加入待辦清單。', 'act': 'improve.accept'})
            if source == 'task' and item['status'] == 'review':
                options.insert(0, {'label': '確認完成', 'effect': '把這項工作標記為完成並保留紀錄。',
                                   'act': 'backlog.set', 'payload': {'status': 'done'}})
            if source == 'task' and isinstance(item.get('last_run'), dict):
                summary = item['last_run'].get('summary')
                if isinstance(summary, str) and summary:
                    details += '\n\n' + summary
            reason = card_writer.safe_text(need['because']) or '這項決定需要你的授權。'
            heading = first_sentence(card_writer.safe_text(str(item.get('title') or item.get('text') or reason))) or reason
            inputs = {'title': heading, 'details': card_writer.safe_text(details),
                      'needs_arthur': dict(need, because=reason), 'options': options}
            yield key, item, inputs


def fallback(inputs):
    options = [{k: option[k] for k in ('act', 'effect', 'label')} for option in inputs['options']]
    index = next(i for i, option in enumerate(options) if option['act'] == SNOOZE)
    return {'title': inputs['title'][:30], 'what_happened': inputs['title'][:300],
            'why_you': inputs['needs_arthur']['because'], 'options': options,
            'recommended': {'index': index, 'reason': '先保留這個選擇，明天可以再決定。'}}


def build(issues, tasks, proposals, deferrals, now, forbidden=lambda _: (), issue_cards=None):
    cards = {}
    for key, item, inputs in candidates(issues, tasks, proposals, forbidden):
        defer = deferrals.get(key)
        if defer and (defer.get('until') is None or defer['until'] > now):
            continue
        cached = (issue_cards or {}).get(key, {}) if key.startswith('issue-') else item
        digest = card_writer.source_hash(inputs)
        content = cached.get('decision') if cached.get('decision_src_hash') == digest else None
        if not isinstance(content, dict):
            content = {'title': inputs['title'][:30], 'what_happened': 'Writing this card…', 'why_you': '',
                       'options': [], 'recommended': None}
        actions = {option['act']: option.get('payload', {}) for option in inputs['options']}
        choices = [dict(option, payload=actions[option['act']]) for option in content['options']]
        cards[key] = dict(content, id=key, version=digest, details=inputs['details'], options=choices,
                          level=item.get('level', 'info'))
    return list(cards.values())


def main():
    import argparse
    import server

    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['triage'])
    parser.add_argument('--dry-run', required=True, action='store_true')
    parser.parse_args()
    changes = server.decision_maintenance(dry_run=True)
    for source, ident, title, action in changes:
        print(f'{source} {ident}: {action} — {title}')
    print(f'{len(changes)} takeover(s)')


if __name__ == '__main__':
    raise SystemExit(main())
