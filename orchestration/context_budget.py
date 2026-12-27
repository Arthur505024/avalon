#!/usr/bin/env python3
"""Measure context documents and report low-cost maintenance signals."""
import argparse
import ast
from collections import Counter
from datetime import date, datetime
from itertools import combinations
import json
import math
import os
from pathlib import Path
import re
import shlex
import time

import paths

ROOT = Path(__file__).resolve().parents[1]
LIVE_ROOT = Path(paths.CORE)
DAY = 86400
CJK = re.compile(r'[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff\U00020000-\U000323af]')
PATH_REF = re.compile(
    r'(?<![\w/.:@-])(?: (?:skills|orchestration|hub-web)/[\w./-]+'
    r'| (?:[\w.-]+/)*[\w-][\w.-]*\.(?:py|md))(?![\w/.-])', re.X
)
FUNCTION_REF = re.compile(r'`([A-Za-z_]\w*)\(\)`')
FRONTMATTER = re.compile(r'\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)', re.S)
UPDATED = re.compile(r'^updated:[ \t]*(\d{4}-\d{2}-\d{2})[ \t]*$', re.M)


def estimate_tokens(text):
    other = CJK.sub('', text)
    return len(text) - len(other) + math.ceil(len(other.encode('utf-8')) / 4)


def load_budget(root):
    return json.loads((root / 'orchestration/policy.json').read_text(encoding='utf-8'))['context_budget']


def measure(root, budget):
    rows = []
    for tier in ('auto', 'start', 'memory', 'skills', 'reference'):
        config = budget[tier]
        paths = {p for pattern in config['files'] for p in root.glob(pattern) if p.is_file()}
        for path in sorted(paths):
            name = path.relative_to(root).as_posix()
            if name in config.get('exclude', ()):
                continue
            size = path.stat().st_size
            rows.append({'file': name, 'tier': tier, 'bytes': size, 'budget': config['bytes'],
                         'over': tier != 'auto' and size > config['bytes']})
    return rows


def summarize(rows, budget):
    auto_bytes = sum(row['bytes'] for row in rows if row['tier'] == 'auto')
    auto_budget = budget['auto']['bytes']
    return {'auto_bytes': auto_bytes, 'auto_budget': auto_budget, 'auto_over': auto_bytes > auto_budget,
            'files_over': sum(row['over'] for row in rows)}


def evaluate(root=ROOT):
    budget = load_budget(root)
    rows = measure(root, budget)
    summary = summarize(rows, budget)
    worst = sorted((row for row in rows if row['bytes'] * 2 > row['budget'] * 3),
                   key=lambda row: (-row['bytes'] / row['budget'], row['file']))
    details = []
    if summary['auto_over']:
        details.append(f"auto total {summary['auto_bytes']}/{summary['auto_budget']} B")
    details.extend(f"{row['file']} {row['bytes']}/{row['budget']} B" for row in worst[:3 - len(details)])
    return not details, ', '.join(details) or (
        f"auto total {summary['auto_bytes']}/{summary['auto_budget']} B, "
        f"{summary['files_over']} file(s) over budget"
    ), summary


def shell_reads(command):
    """Recognize direct cat, head and sed -n invocations without executing shell text."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=';&|()<>\n')
        lexer.whitespace = ' \t\r'
        lexer.whitespace_split = True
        lexer.commenters = ''
        words = list(lexer)
    except ValueError:
        return
    invocation = []
    for word in [*words, ';']:
        if word and all(ch in ';&|()<>\n' for ch in word):
            if invocation:
                cmd, *args = invocation
                cmd = os.path.basename(cmd)
                if cmd in ('cat', 'head') or (cmd == 'sed' and '-n' in args):
                    yield from args
            invocation = []
        else:
            invocation.append(word)


def tool_paths(record):
    if not isinstance(record, dict) or not isinstance(record.get('message'), dict):
        return
    content = record['message'].get('content')
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict) or block.get('type') != 'tool_use':
            continue
        args = block.get('input')
        if not isinstance(args, dict):
            continue
        if block.get('name') == 'Read' and isinstance(args.get('file_path'), str):
            yield [args['file_path']]
        if block.get('name') == 'Bash' and isinstance(args.get('command'), str):
            yield shell_reads(args['command'])


def scan_usage(root, names, projects, now):
    counts = Counter()
    for transcript in projects.glob('*/*.jsonl'):
        try:
            if transcript.stat().st_mtime < now - 30 * DAY:
                continue
            with transcript.open(encoding='utf-8', errors='replace') as stream:
                for line in stream:
                    try:
                        record = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    cwd = record.get('cwd') if isinstance(record, dict) else None
                    for paths in tool_paths(record):
                        touched = set()
                        for raw in paths:
                            candidate = Path(os.path.expanduser(raw))
                            if not candidate.is_absolute():
                                candidate = (Path(cwd) if isinstance(cwd, str) and cwd else root) / candidate
                            candidate = Path(os.path.normpath(candidate))
                            for base in (root, LIVE_ROOT):
                                if candidate.is_relative_to(base):
                                    name = candidate.relative_to(base).as_posix()
                                    if name in names:
                                        touched.add(name)
                        counts.update(touched)
        except OSError:
            continue
    return counts


def reference_index(root):
    basenames, functions = set(), set()
    # Source documents and definitions count as live, archived copies do not.
    for directory, subdirs, files in os.walk(root):
        subdirs[:] = [d for d in subdirs if not d.startswith('.') and d not in ('archive', '__pycache__')]
        for name in files:
            if name.endswith(('.py', '.md')):
                basenames.add(name)
            if name.endswith('.py'):
                try:
                    tree = ast.parse((Path(directory) / name).read_bytes())
                except (OSError, SyntaxError, ValueError, RecursionError):
                    continue
                functions.update(node.name for node in ast.walk(tree)
                                 if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    return basenames, functions


def dead_references(text, file, root, index):
    basenames, functions = index
    dead = set()
    for match in PATH_REF.finditer(text):
        ref = match[0].rstrip('./')
        if '/' not in ref and ref in basenames:
            continue
        if (root / ref).exists() or (root / file).parent.joinpath(ref).exists():
            continue
        dead.add(ref)
    dead.update(f'{name}()' for name in FUNCTION_REF.findall(text) if name not in functions)
    return sorted(dead)


def age_days(text, today):
    front = FRONTMATTER.match(text)
    updated = UPDATED.search(front[1]) if front else None
    if updated:
        try:
            return (today - date.fromisoformat(updated[1])).days
        except ValueError:
            pass
    return None


def duplicate_pairs(documents):
    def lines(text):
        body = FRONTMATTER.sub('', text, count=1)
        return {normalized for line in body.splitlines()
                if (normalized := ' '.join(line.casefold().split())) and any(c.isalnum() for c in normalized)}

    sets = {name: lines(text) for name, text in documents.items()}
    pairs = []
    for a, b in combinations(sorted(sets), 2):
        union = sets[a] | sets[b]
        if union and (score := len(sets[a] & sets[b]) / len(union)) >= 0.4:
            pairs.append((a, b, score))
    return pairs


def report(root=ROOT, projects=None, now=None):
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now).date()
    projects = Path.home() / '.claude/projects' if projects is None else projects
    budget = load_budget(root)
    rows = measure(root, budget)
    counts = scan_usage(root, {row['file'] for row in rows}, projects, now)
    index = reference_index(root)
    memory = {}
    by_name = {}
    for row in rows:
        name = row['file']
        path = root / name
        raw = path.read_bytes()
        text = raw.decode('utf-8', errors='replace')
        age = age_days(text, today)
        if row['tier'] == 'memory':
            memory[name] = text
        row.update(bytes=len(raw), tokens=estimate_tokens(text), reads_30d=counts[name],
                   age_days=age, stale=age is not None and age > 45,
                   file_age_days=(today - datetime.fromtimestamp(path.stat().st_mtime).date()).days,
                   dead_refs=dead_references(text, name, root, index)
                   if row['tier'] in ('memory', 'skills', 'reference') else [],
                   duplicates=[])
        row['over'] = row['tier'] != 'auto' and row['bytes'] > row['budget']
        by_name[name] = row
    for a, b, score in duplicate_pairs(memory):
        by_name[a]['duplicates'].append({'file': b, 'overlap': score})
        by_name[b]['duplicates'].append({'file': a, 'overlap': score})
    return {'summary': summarize(rows, budget), 'files': rows}


def format_report(result):
    summary = result['summary']
    status = 'over budget' if summary['auto_over'] else 'within budget'
    lines = [f"Auto-loaded {summary['auto_bytes']} / {summary['auto_budget']} B ({status}) · "
             f"{summary['files_over']} files over individual budgets",
             'File | Bytes | Tokens~ | Budget | Over? | Reads (30d) | Age (days) | Dead refs | Duplicate partners']
    for row in result['files']:
        budget = f"{row['budget']} shared" if row['tier'] == 'auto' else row['budget']
        over = summary['auto_over'] if row['tier'] == 'auto' else row['over']
        age = '—' if row['age_days'] is None else str(row['age_days'])
        if row['stale']:
            age += ' (stale)'
        partners = ', '.join(f"{item['file']} ({item['overlap']:.0%})" for item in row['duplicates'])
        lines.append(f"{row['file']} | {row['bytes']} | {row['tokens']} | {budget} | "
                     f"{'yes' if over else 'no'} | {row['reads_30d']} | {age} | "
                     f"{', '.join(row['dead_refs']) or '—'} | {partners or '—'}")
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    sub.add_parser('report').add_argument('--json', action='store_true')
    args = parser.parse_args()
    result = report()
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else format_report(result))


if __name__ == '__main__':
    main()
