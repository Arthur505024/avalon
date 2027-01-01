"""The accounts the site may start jobs in."""
import re

from avalon import edition
from avalon.config import CORE
from avalon.util import read_json


def _roster():
    """The names are used to run commands as another account (sudo runuser): accept only well-formed normal users with uid >= 1000, never root."""
    import pwd
    out = {}
    for a in edition.roster((read_json(f'{CORE}/reference/agents.json') or {}).get('agents', [])):
        acct = a.get('account') if isinstance(a, dict) else None
        try:
            if isinstance(acct, str) and re.fullmatch(r'[a-z][a-z0-9_-]{0,31}', acct) and acct != 'root' and pwd.getpwnam(acct).pw_uid >= 1000:
                out[acct] = a
        except KeyError:
            pass
    if edition.INSTALLED and not edition.DEMO:      # no roster file on a new install: 'hub' is the site's own account (never run through sudo)
        out.setdefault('hub', {'agent': 'hub', 'label': 'Avalon'})
    return out
