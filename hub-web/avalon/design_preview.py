"""Read-only preview of design drafts: lists design/proposals/*/{prototypes,reviews,prototypes/history}/*.html and resolves one file path safely."""
import datetime, glob, html, os, re

ROOT = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))), 'design', 'proposals')
SUBS = ('prototypes', 'reviews', 'prototypes/history')
_GF = re.compile(rb'[ \t]*<link[^>]*fonts\.(?:googleapis|gstatic)\.com[^>]*>[ \t]*\r?\n?', re.I)
# No allow-same-origin: the page counts as another site. Its scripts run, but cannot read this site's cookies or use the owner's actions
CSP = 'sandbox allow-scripts allow-popups'


def entries(root=None):
    """[(topic, sub, name, mtime)], history last, newest first in each group."""
    root = root or ROOT
    out = []
    for sub in SUBS:
        for fp in glob.glob(os.path.join(glob.escape(root), '*', sub, '*.html')):
            if os.path.isfile(fp) and resolve(os.path.relpath(fp, root), root):
                out.append((os.path.relpath(fp, root).split(os.sep)[0], sub, os.path.basename(fp), os.path.getmtime(fp)))
    return sorted(out, key=lambda e: (e[1] == 'prototypes/history', -e[3]))


def resolve(rel, root=None):
    """rel is <topic>/<sub>/<name>.html. Returns the absolute path only if it is a regular file that resolves to below root, otherwise None."""
    root = os.path.realpath(root or ROOT)
    parts = rel.split('/')
    if len(parts) < 3 or '/'.join(parts[1:-1]) not in SUBS or not parts[-1].endswith('.html') \
            or any(p in ('', '.', '..') for p in parts):
        return None
    fp = os.path.realpath(os.path.join(root, *parts))
    if fp != os.path.join(root, *parts) or not os.path.isfile(fp):
        return None   # never through a symbolic link, even one that points back into root
    return fp


def _shown(body):
    from avalon import edition
    return edition.page(body)          # changes the page only in the public version


def page(fp):
    """Content of a draft, without Google Fonts: the sandbox cannot load this site's fonts, so use system fonts. Other files are sent unchanged."""
    with open(fp, 'rb') as f:
        body = f.read()
    if _GF.search(body):
        body = _GF.sub(b'', body)
        extra = b'<style>body{font-family:system-ui,sans-serif}</style>'
        body = body.replace(b'<head>', b'<head>' + extra, 1) if b'<head>' in body else extra + body
    return _shown(body)


def deliver(handler, body):
    """Send a draft or the list. The Content-Security-Policy is only `sandbox`: no allow-same-origin, and no script nonce of this site."""
    data = body if isinstance(body, bytes) else str(body).encode()
    handler.send_response(200)
    handler.send_header('Content-Type', 'text/html; charset=utf-8')
    handler.send_header('Content-Length', str(len(data)))
    handler.send_header('Cache-Control', 'no-store')
    handler.send_header('X-Content-Type-Options', 'nosniff')
    handler.send_header('Content-Security-Policy', CSP)
    handler.send_header('Referrer-Policy', 'no-referrer')
    handler.end_headers()
    handler.wfile.write(data)


def index(root=None):
    rows = ''.join(f'<li><a href="/design/{html.escape(t)}/{s}/{html.escape(n)}">{html.escape(t)} / {s} / {html.escape(n)}</a>'
                   f' <small>{datetime.datetime.fromtimestamp(m).strftime("%Y-%m-%d %H:%M")}</small></li>'
                   for t, s, n, m in entries(root))
    return _shown(('<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><title>Design prototypes</title>'
            '<style>body{font-family:system-ui,sans-serif;margin:16px;line-height:1.6}'
            'small{color:#888}</style></head><body><h1>Design prototypes</h1><ul>'
            + (rows or '<li>No prototypes yet.</li>') + '</ul></body></html>').encode())
