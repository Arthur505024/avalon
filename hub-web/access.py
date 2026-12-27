"""Checks the identity that Cloudflare Access sends along (Cf-Access-Jwt-Assertion).

Cloudflare is the first layer outside; this is the second: the request really came through the Access application
of the console (aud matches, signed with a key of this team, not expired).
Both values come from the settings: ACCESS_TEAM and ACCESS_AUD in orchestration/paths.py (this host's own in paths_host.py). They are not secret.
"""
import base64
import json
import os
import threading
import time
import urllib.request


from avalon.config import STATE_DIR  # state folder (set in orchestration/paths.py)
import paths  # avalon.config has put orchestration/ on the path

# Read once, when the site starts. Both empty = sign-in through Cloudflare Access is not set up on this machine.
TEAM = paths.get('ACCESS_TEAM').strip().removeprefix('https://').rstrip('/')
AUD = paths.get('ACCESS_AUD').strip()
NOT_SET_UP = 'sign-in is not set up: ACCESS_TEAM and ACCESS_AUD are empty (docs/public-edition.md)'
_keys = {'t': 0.0, 'by_kid': {}, 'forced': 0.0}
_klock = threading.Lock()
OWNER_FILE = f'{STATE_DIR}/owner.json'


def owners():
    try:
        return {e.lower() for e in json.load(open(OWNER_FILE)).get('emails', [])}
    except (OSError, ValueError):
        return set()


def _b64(s):
    return base64.urlsafe_b64decode(s + '=' * (-len(s) % 4))


def _load_keys(force=False):
    with _klock:
        now = time.time()
        if not force and _keys['by_kid'] and now - _keys['t'] < 3600:
            return _keys['by_kid']
        if force and now - _keys['forced'] < 60:      # a made-up kid must not make us fetch the keys again and again
            return _keys['by_kid']
        if force:
            _keys['forced'] = now
        return _fetch_keys()


def _fetch_keys():
    with urllib.request.urlopen(f'https://{TEAM}/cdn-cgi/access/certs', timeout=8) as r:
        jwks = json.load(r)
    # Loaded only when an Access signature must be checked: a local install has just the standard library, never gets here, and must still start
    from cryptography.hazmat.primitives.asymmetric import rsa
    out = {}
    for k in jwks.get('keys', []):
        if k.get('kty') == 'RSA':
            n = int.from_bytes(_b64(k['n']), 'big')
            e = int.from_bytes(_b64(k['e']), 'big')
            out[k['kid']] = rsa.RSAPublicNumbers(e, n).public_key()
    _keys.update(t=time.time(), by_kid=out)
    return out


def verify(token):
    """Returns (email, None) or (None, reason)."""
    if not (TEAM and AUD):                  # refuse before anything is read from the token or asked from outside
        return None, NOT_SET_UP
    try:
        h64, p64, s64 = token.split('.')
        header, payload = json.loads(_b64(h64)), json.loads(_b64(p64))
        if header.get('alg') != 'RS256':
            return None, 'alg'
        key = _load_keys().get(header.get('kid')) or _load_keys(force=True).get(header.get('kid'))
        if key is None:
            return None, 'unknown key'
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        key.verify(_b64(s64), f'{h64}.{p64}'.encode(), padding.PKCS1v15(), hashes.SHA256())
        aud = payload.get('aud')
        if AUD not in (aud if isinstance(aud, list) else [aud]):
            return None, 'aud'
        if payload.get('iss') != f'https://{TEAM}':
            return None, 'iss'
        now = time.time()
        if payload.get('exp', 0) < now or payload.get('nbf', 0) > now + 60:
            return None, 'expired'
        email = (payload.get('email') or '').strip().lower()
        if not email:                       # a machine credential (service token) has no email: not a person, so refuse
            return None, 'no email'
        allow = owners()
        if not allow:                       # list of owners missing, empty or broken: let nobody in
            return None, 'owner list missing'
        if email not in allow:              # second layer behind the Access rules: only registered addresses
            return None, 'not owner'
        return email, None
    except Exception as e:  # bad signature, bad format, or the keys could not be fetched
        return None, type(e).__name__
