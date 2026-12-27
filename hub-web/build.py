#!/usr/bin/env python3
"""Build the standalone pages with their inline assets."""
import json
from pathlib import Path

here = Path(__file__).resolve().parent
replacements = {
    '/*ICONS*/': 'const BI = ' + json.dumps(json.loads((here / 'icons.json').read_text())) + ';',
    '/*TASKS_SHARED*/': (here / 'tasks-shared.js').read_text().rstrip(),
    '/*MARKDOWN*/': (here / 'markdown.js').read_text().rstrip(),
}

for page in ('index', 'talk'):
    if not (here / f'{page}.src.html').exists():
        continue        # the public repository has no private start page
    html = (here / f'{page}.src.html').read_text()
    for marker, asset in replacements.items():
        html = html.replace(marker, asset)
    (here / f'{page}.html').write_text(html)
