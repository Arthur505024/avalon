"""The site's language switch: who may save interface_language, and the save itself (docs/i18n.md)."""
import i18n
from avalon import edition
from avalon.util import Bad


def saves(user, test_mode):
    """False = the switch only opens ?lang=: read-only visitors, demo, and every test server (it cannot tell whether
    its settings repo is also the live site's, so it never saves). Decided without reading any path setting."""
    return user != 'local' and not edition.DEMO and not test_mode


def save(who, b, test_mode):
    """Owner only: interface_language in projects.json; read and written under the settings lock, so a concurrent save is kept,
    also one by an editor that knows no lock. A broken file: the last saved version gets the language, and the owner's text stays as projects.json.invalid."""
    import config_store as cs, projects
    if (lang := b.get('language')) not in i18n.LANGUAGES:
        raise Bad('Choose one of: ' + ', '.join(i18n.LANGUAGES))
    if not saves(who, test_mode):
        raise Bad('This server does not save the language; open the page with ?lang= instead')
    try:
        cs.update('projects.json', projects.FILE, lambda data: {**data, 'interface_language': lang}, who, f'interface language {lang}', keep=True)
    except ValueError as e:                     # nothing was saved: an editor kept saving, or the file holds a secret
        raise Bad(str(e))
    return f'Language set to {i18n.LANGUAGE_NAMES[lang]}', {'language': lang}
