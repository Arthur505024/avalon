"""The new pages (docs/new-pages.md): GET /next/<page>, their data below /api/ui/, and the home sky's small answer.

server.py checks the sign-in and the edition, and for a write the owner and the site's origin, before it calls get() or post().
A page is hub-web/ui/<page>.html and <page>.js. render() puts them with the shared files into one document, so a page stays one request
under the site's script nonce; page_cache.py keeps the result from the start of the server, like the old pages."""
import html
import json
import re
import time
from pathlib import Path
from typing import Callable, NamedTuple

import board_view
import i18n
import owner_questions
from avalon import decisions, edition
from avalon.util import read_json

PAGE = re.compile(r'/next/([a-z][a-z0-9-]{0,40})/?')
USES = re.compile(r'<!--uses ([a-z0-9. -]+)-->\n?')         # <!--uses cards.js ask.js-->: more shared files, between core.js and the page's own script
PLACE = re.compile(r'<!--(\w+)-->|/\*(\w+)\*/')
MENU = (('map', '/#map', 'Map'), ('talk', '/talk', 'Talk'), ('goals', '/grail', 'Grail'), ('quests', '/quests', 'Quests'), ('vault', '/vault', 'Vault'), ('quota', '/#quota', 'Quota'))


class Site(NamedTuple):
    """Where this server reads and writes. requests is a folder of its own on a test site, so nothing reaches the real scheduler."""
    state: str
    backlog: str
    requests: str
    audit: Callable


# ---------- the pages ----------

def pages(web_dir):
    """Every page of this tree as a file name, 'ui/kit.html'; _shell.html is not a page."""
    return [f'ui/{p.name}' for p in sorted(Path(web_dir, 'ui').glob('[a-z]*.html'))]


def header(page):
    """The top of every new page: the way to the text, the menu and, top right, the place for STOP. The links are plain, so edition.page()
    takes out the ones this edition does not serve (it takes out every "#…" link of an installed copy too: hence the button). Menu names stay English in every language (i18n/do-not-translate.json)."""
    links = ''.join(f'<a href="/next/{key}" class="here" aria-current="page">{label}</a>' if key == page else f'<a href="{old}">{label}</a>'
                    for key, old, label in MENU)
    return ('<button type="button" class="skip" id="skip" data-t="menu.skip"></button>\n<nav class="topnav" data-t-label="menu.label"><a class="logo" href="/">AVALON</a>'
            f'<div class="links">{links}</div><div class="stopbox" id="stop"></div></nav>')


def render(filename, lang, web_dir):
    """(the page as bytes, does it have words of its own in this language). lang None = the fallback for a language without tables."""
    ui, page, tables = Path(web_dir, 'ui'), Path(filename).stem, i18n.page_dirs(web_dir)
    read = lambda name: ui.joinpath(name).read_text(encoding='utf-8').rstrip('\n')  # noqa: E731
    body, words = read(f'{page}.html'), {}
    used = [name for names in USES.findall(body) for name in names.split()]
    folders = [tables[name] for name in ('ui', f'ui-{page}') if name in tables]      # the page's own words win over the shared ones
    for folder in folders:
        words.update(i18n.load_strings(folder, lang))
    parts = {'title': html.escape(words.get(f'doc.{page}', 'Avalon')), 'header': header(page), 'page': USES.sub('', body),
             'style': '\n'.join(map(read, ['kit.css', *(n for n in used if n.endswith('.css'))])),
             'script': '\n'.join([f'const T = {i18n.format_js_object(words)};', *map(read, ['core.js', *(n for n in used if n.endswith('.js')), f'{page}.js'])])}
    whole = PLACE.sub(lambda m: parts[m[1] or m[2]], read('_shell.html'))
    return whole.encode(), lang is not None and any(Path(i18n.lang_path(folder, lang)).is_file() for folder in folders)


# ---------- the data ----------

def sky(site, user):
    """GET /api/quest-sky: the summary for the sky of the home page; its age by the clock of this host, not of the browser."""
    if user == 'local':                 # not signed in: nothing, and no error in the console; the home page stays calm
        return 204, None
    board = read_json(f'{site.state}/quest-board.json')
    summary, at = (board.get('sky'), board.get('updated_at')) if isinstance(board, dict) else (None, None)
    if not isinstance(summary, dict) or isinstance(at, bool) or not isinstance(at, (int, float)):
        return 503, {'error': 'scheduler snapshot unavailable'}
    return 200, {'updated_at': at, 'age_s': max(0, int(time.time() - at)), 'sky': summary}


def board(site, user, rest):
    """GET /api/ui/board."""
    got = board_view.view(site.state, site.backlog)
    return (200, got) if got else (503, {'error': 'no_snapshot'})


def waiting(site, user, rest):
    """GET /api/ui/waiting."""
    return 200, owner_questions.questions(site.state, site.backlog, time.time(), decisions.build)


READS, WRITES = {'board': board, 'waiting': waiting}, {}          # name after /api/ui/ → fn(site, user, the rest of the path or the JSON body) → (status, answer)


def _send(handler, code, body):
    return handler._send(code, b'' if body is None else json.dumps(body, ensure_ascii=False).encode(), 'application/json; charset=utf-8')


def get(handler, user, path, site):
    if path == '/api/quest-sky':
        return _send(handler, *sky(site, user))
    if edition.board_hidden(user):      # the pages too: the local token is not the owner's sign-in
        return _send(handler, 403, {'error': 'sign in'})
    if m := PAGE.fullmatch(path):
        return handler._page(f'ui/{m[1]}.html')
    name, _, rest = path.removeprefix('/api/ui/').partition('/')
    if not path.startswith('/api/ui/') or name not in READS:
        return _send(handler, 404, {'error': 'not found'})
    return _send(handler, *READS[name](site, user, rest))


def post(handler, user, path, site):
    name = path.removeprefix('/api/ui/')
    if name not in WRITES:
        return _send(handler, 404, {'error': 'not found'})
    try:
        n = int(handler.headers.get('Content-Length') or 0)
        body = json.loads(handler.rfile.read(n)) if 0 < n <= 4096 else None
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return _send(handler, 400, {'ok': False, 'error': 'bad_request'})
    return _send(handler, *WRITES[name](site, user, body))
