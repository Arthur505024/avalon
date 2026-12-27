"""The switches a user can set: key, type, choices, default, description, page.
Values are in rule-settings.json of the settings repository; every change is a commit "<who>: <why>". matrix_auto belongs to
model_matrix.auto_settings and is only passed on. There is no schema file: the form is checked here."""
import config_store
import model_matrix
from jsonio import rjson

FILE = 'rule-settings.json'
OWNER_ONLY = ('approval_mode',)

REGISTRY = {
    'approval_mode': {'key': 'approval_mode', 'type': 'choice', 'choices': ['guarded', 'manual', 'model', 'auto'],
                      'default': 'guarded', 'page': 'rules',
                      'description': 'Who approves rule proposals before they take effect'},
    'matrix_auto': {'key': 'matrix_auto', 'type': 'bool', 'choices': [True, False], 'default': False, 'page': 'matrix',
                    'description': 'Auto: let the model matrix tune itself (stored in the model-matrix auto settings)'},
}


def _spec(key):
    if key not in REGISTRY:
        raise KeyError(f'unknown setting: {key!r}')
    return REGISTRY[key]


def _stored():
    v = rjson(config_store.path(FILE))
    return v if isinstance(v, dict) else {}


def get(key):
    spec = _spec(key)
    if key == 'matrix_auto':
        return model_matrix.auto_settings()['auto']
    v = _stored().get(key)
    return v if v in spec['choices'] else spec['default']


def set(key, value, who, why, owner=False):
    """Change a switch. True = changed. An unknown key, a wrong value, or approval_mode by anyone but the owner raises a clear error."""
    spec = _spec(key)
    if not isinstance(who, str) or not who or not isinstance(why, str) or not why:
        raise ValueError('who and why are required')
    if not any(value == c and type(value) is type(c) for c in spec['choices']):
        raise ValueError(f'{key}: {value!r} is not allowed; use one of {spec["choices"]}')
    if key in OWNER_ONLY and owner is not True:
        raise PermissionError(f'{key} can only be changed by the owner')
    if key == 'matrix_auto':
        before = model_matrix.auto_settings()['auto']
        model_matrix.set_auto(auto=value, who=who)
        return before != value
    cur = dict(_stored())
    cur[key] = value
    return config_store.write(FILE, cur, who, why)
