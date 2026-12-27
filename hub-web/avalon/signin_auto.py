"""Bind this host's private sign-in program when its file is present.

The program lives in one fixed folder of this checkout and is not part of the public tree.
A missing file leaves guided sign-in only. A file that cannot be loaded is reported
and this module does not raise, so the site still starts.
"""
import plugins

_mod = None
_err = None
_tried = False


def loaded():
    _ensure()
    return _mod is not None


def error():
    _ensure()
    return _err


def _ensure():
    global _mod, _err, _tried
    if _tried:
        return
    _tried = True
    try:
        mod, err = plugins.load_fixed_code()
    except Exception as e:
        mod, err = None, f'signin-auto program could not be loaded ({type(e).__name__})'
    _mod, _err = mod, err


def install(g):
    """Copy the program's entry points onto the site module. False when it did not load."""
    _ensure()
    if _mod is None:
        return False
    mod = _mod
    g['_as_account'] = lambda *a, **k: mod.as_account(g, *a, **k)
    g['_distribute_all'] = lambda: mod.distribute_all(g)
    g['_signin_finish'] = lambda sid: mod.finish(g, sid)
    g['_signin_watch'] = lambda sid: mod.watch(g, sid)
    g['_signin_watch_inner'] = lambda sid: mod.watch_inner(g, sid)
    g['_install_device_login'] = lambda s, home: mod.install_device(g, s, home)
    g['act_signin_start'] = lambda who, b: mod.act_start(g, who, b)
    return True
