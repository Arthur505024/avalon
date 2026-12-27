"""Write decision copy in the background. Action IDs and payloads belong to Avalon."""
import hashlib
import json
import re
import subprocess

from avalon.config import CORE, DISPATCH

TITLE_MAX, LABEL_MAX = 30, 12                # characters of Chinese or Japanese; twice as many in English


def safe_text(text):
    from secretscan import scan_text

    return '\n'.join(line for line in text.splitlines() if not scan_text('decision-card', line))


def source_hash(inputs):
    data = json.dumps(inputs, ensure_ascii=False, sort_keys=True).encode()
    return hashlib.sha256(b'card-v1\0' + data).hexdigest()


def _wide():
    """The owner reads Chinese or Japanese: the card has to be written in it, and a label holds half as many characters."""
    from language import interface_language

    return interface_language() != 'en'


def _text(value, limit, sentences=1):
    if not isinstance(value, str) or not value.strip() or safe_text(value) != value:
        return False
    wide = bool(re.search(r'[㐀-鿿ぁ-ヿ]', value))         # a Japanese label may be kana only
    if len(value) > limit * (1 if wide else 2) or _wide() and not wide or any(ord(char) < 32 for char in value):
        return False
    return len([part for part in re.split(r'[。！？!?]+|\.(?=\s|$)', value) if part.strip()]) <= sentences


def validate(raw, allowed):
    def unique_object(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError('Duplicate JSON key')
        return obj

    try:
        card = json.loads(raw, object_pairs_hook=unique_object)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(card, dict) or set(card) != {'title', 'what_happened', 'why_you', 'options', 'recommended'}:
        return None
    if not (_text(card['title'], TITLE_MAX) and _text(card['what_happened'], 300, 2) and _text(card['why_you'], 180)):
        return None
    options = card['options']
    if not isinstance(options, list) or not 2 <= len(options) <= 4:
        return None
    for option in options:
        if not isinstance(option, dict) or set(option) != {'label', 'effect', 'act'}:
            return None
        if not (_text(option['label'], LABEL_MAX) and _text(option['effect'], 180)
                and isinstance(option['act'], str) and option['act'] in allowed):
            return None
    if len({option['act'] for option in options}) != len(options):
        return None
    rec = card['recommended']
    if not (isinstance(rec, dict) and set(rec) == {'index', 'reason'} and type(rec['index']) is int
            and 0 <= rec['index'] < len(options) and _text(rec['reason'], 180)):
        return None
    return card


def dispatch(prompt):
    result = subprocess.run(
        [DISPATCH, 'ask', 'auto', '--kind', 'chat', '--mode', 'read', '--from', 'avalon-cards',
         '--title', 'Decision card copy', '--timeout', '90', '--json', '--', '-'],
        input=prompt, text=True, capture_output=True, timeout=105, cwd=CORE,
    )
    if result.returncode != 0:
        return ''
    reply = json.loads(result.stdout)
    return reply.get('reply', '') if isinstance(reply, dict) and reply.get('ok') else ''


def write(inputs, cached, fallback):
    digest = source_hash(inputs)
    if cached.get('decision_src_hash') == digest and isinstance(cached.get('decision'), dict):
        return None
    import language

    work, room = language.work_language(), 1 if _wide() else 2
    says = language.prompts(work)
    prompt = says['decision_card'].format(face=language.reply_language(work), title=TITLE_MAX * room, label=LABEL_MAX * room) + json.dumps(inputs, ensure_ascii=False)
    for attempt in range(2):
        try:
            raw = dispatch(prompt + (says['decision_again'] if attempt else ''))
        except (OSError, subprocess.TimeoutExpired, ValueError):
            continue
        card = validate(raw, [option['act'] for option in inputs['options']])
        if card:
            break
    else:
        card = fallback
    return {'decision': card, 'decision_src_hash': digest}
