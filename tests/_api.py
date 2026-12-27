"""Settings-repo fixtures. switch_all: every API switch in one settings commit. One tk.set_switch per endpoint was about 40 commits (160 git processes)
in every setUp; the single-switch path itself is tested in test_api_v1_quests.Switches."""
import atexit, copy, os, shutil, tempfile

import _util  # noqa: F401
from avalon import api_tokens as tk, api_v1
import config_store


def switch_all(api=True, off=()):
    """Master switch = api, every endpoint on except the names in off."""
    s = tk.switches()
    s.update(enabled=api, endpoints={**(s.get('endpoints') or {}), **{e['name']: {'enabled': e['name'] not in off} for e in api_v1.ENDPOINTS}})
    config_store.write(tk.SETTINGS, s, 'test', 'API switches')


_BUILT = {}


def prepared(key, build):
    """Run build() on this test's empty $AVALON_PRIVATE once per process; later calls with the same key get a copy of the repo
    it left (a git repo with real commits, about 25 git processes) and of its return value. build must only write there."""
    private = os.environ['AVALON_PRIVATE']
    if key not in _BUILT:
        value, keep = build(), tempfile.mkdtemp(prefix='avalon-prepared-')
        atexit.register(shutil.rmtree, keep, True)
        shutil.copytree(private, os.path.join(keep, 'private'))
        _BUILT[key] = os.path.join(keep, 'private'), value
        return value
    assert not os.path.exists(private), 'prepared() needs an empty settings folder'
    shutil.copytree(_BUILT[key][0], private)
    return copy.deepcopy(_BUILT[key][1])
