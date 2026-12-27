"""The site's language switch: who may save interface_language, and the save itself (docs/i18n.md)."""
import json, os

import i18n
import paths as host_paths
from avalon import edition
from avalon.util import Bad


def saves(user, test_mode):
    """False = the switch only opens ?lang=: read-only visitors, demo, and every test server (it cannot tell whether
    its settings repo is also the live site's, so it never saves). Decided without reading any path setting."""
    return user != 'local' and not edition.DEMO and not test_mode


def save(who, b, test_mode):
    """Owner only: interface_language in projects.json; read and written under the settings lock, so a concurrent save is kept."""
    import config_store as cs, projects
    if (lang := b.get('language')) not in i18n.LANGUAGES:
        raise Bad('Choose one of: ' + ', '.join(i18n.LANGUAGES))
    if not saves(who, test_mode):
        raise Bad('This server does not save the language; open the page with ?lang= instead')
    p = cs.path('projects.json')
    with cs._lock():
        old = open(p, 'rb').read() if os.path.isfile(p) else None
        data = {**(cs.read('projects.json', projects.FILE, {}) or {}), 'interface_language': lang}
        cs._restore(p, (json.dumps(data, ensure_ascii=False, indent=1) + '\n').encode())
        cs._commit(host_paths.get('PRIVATE'), [p], f'{who}: interface language {lang}', undo=lambda: cs._restore(p, old))
    return f'Language set to {i18n.LANGUAGE_NAMES[lang]}', {'language': lang}
