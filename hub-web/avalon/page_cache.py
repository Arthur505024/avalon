"""Freeze site pages for one server lifetime, before accepting requests."""
from pathlib import Path

import i18n
from avalon import edition, preload, ui_routes


def serve(httpd, web_dir, test_mode):
    if not test_mode:
        httpd.page_cache = Snapshot(web_dir)
        preload.run()
    httpd.serve_forever()


def _render(name, lang, web_dir):
    if name.startswith('ui/'):          # a new page: put together from its parts, scripts, styles and tables included
        return ui_routes.render(name, lang, web_dir)
    return i18n.render_page(name, Path(web_dir, name).read_bytes(), lang, web_dir)


def snapshot(handler):
    return getattr(vars(handler).get('server'), 'page_cache', None)


class Snapshot:
    def __init__(self, web_dir):
        self.pages = {}
        langs = set(i18n.LANGUAGES)
        for directory in i18n.page_dirs(web_dir).values():
            langs.update(i18n.available_languages(directory))
        for name in ('index.html', 'quest.html', 'talk.html', 'goals.html', 'vault.html', 'screen.html', *ui_routes.pages(web_dir)):
            if not Path(web_dir, name).is_file():  # some editions omit entire pages
                continue
            variants = self.pages[name] = {}
            for lang in (*langs, None):
                html, translated = _render(name, lang, web_dir)
                variants[lang] = edition.page(html), translated

    def read(self, name, request_path):
        if name not in self.pages:
            raise FileNotFoundError(name)
        variants = self.pages[name]
        query = i18n.lang_from_query(request_path)
        lang = query or i18n.interface_language()
        return i18n.tag_page(*variants.get(lang, variants[None]), lang, bool(query))


def read(handler, name, web_dir):
    path = getattr(handler, 'path', '')
    if cache := snapshot(handler):
        return cache.read(name, path)
    query = i18n.lang_from_query(path)
    lang = query or i18n.interface_language()
    return edition.page(i18n.tag_page(*_render(name, lang, web_dir), lang, bool(query)))


def served(handler, path):
    if (cache := snapshot(handler)) and (rel := edition.route_file(path)).endswith('.html'):
        return Path(rel).name in cache.pages and edition.served_source(rel)
    return edition.served(path)


def has_home(handler):
    cache = snapshot(handler)
    return 'index.html' in cache.pages if cache else edition.present('hub-web/index.html')
