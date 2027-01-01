"""Projects: projects.json of the settings repository, else that of the engine (path = only that file). repo null = paths.CORE, read at each use."""
import json, os, shlex, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config_store
import paths

FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'projects.json')
DEFAULT = 'core'
COMMANDS = ('test', 'build', 'deploy')
PUBLIC_CI, CI_KEYS = 'ci-public', ('ci_remote', 'ci_workflow', 'ci_token')
DEFAULT_INTERFACE, HOST_INTERFACE, DEFAULT_WORK = 'en', 'zh-TW', 'en'  # new installs store English; without a stored value this one stays zh-TW
LANGS = {'en': 'en', 'zh-tw': 'zh-TW', 'zh-cn': 'zh-CN', 'ja': 'ja'}


def test_runners(project):
    """Where tests may run. Missing or empty: only on this machine."""
    names = project.get('test_runners') if isinstance(project, dict) else None
    return list(names) if isinstance(names, list) and names else ['local']


def ci_tree(project):
    """Tree for CI: the whole one only with an explicit 'full', else the public tree."""
    return 'full' if isinstance(project, dict) and project.get('ci_tree') == 'full' else 'public'


def for_runner(project, name):
    """The project as this runner uses it: ci-public has ci_public_remote, _workflow and _token, and always gets the public tree."""
    if name != PUBLIC_CI:
        return project
    return dict(project, ci_tree='public', **{k: project.get(k.replace('ci_', 'ci_public_')) for k in CI_KEYS})


def ci_ready(project, name='ci'):
    """Work goes to GitHub only if the keys of this runner are set, else the project has this host only. ci-public can do without a token."""
    project = for_runner(project, name)
    return all(isinstance(project.get(k), str) and project[k].strip() for k in CI_KEYS[:2 if name == PUBLIC_CI else 3])


def normalize_lang(tag):
    return LANGS.get(tag.strip().lower()) if isinstance(tag, str) else None


def language_defaults():
    """Values that a new install writes into its settings."""
    return {'interface_language': DEFAULT_INTERFACE, 'work_language': DEFAULT_WORK}


def _raw(path=None):
    if path:
        with open(path) as f:
            data = json.load(f)
    else:
        data = config_store.read_engine('projects.json', FILE)
    if not isinstance(data, dict):
        raise ValueError('projects.json: unreadable')
    return data


def load(path=None):
    # Language keys are strings in the same file; a project is always an object
    out = {}
    for name, raw in _raw(path).items():
        if not isinstance(raw, dict):
            continue
        proj = dict(raw, repo=paths.true_folder(raw.get('repo') or paths.CORE))
        proj['test_runners'] = test_runners(raw)
        out[name] = proj
    return out


def get(name):
    projects = load()
    if name not in projects:
        raise ValueError(f'unknown project {name!r}; known: {", ".join(sorted(projects))}')
    return projects[name]


def for_task(task):
    """Project of this card, with test / build / deploy split into arguments. The file and get() keep them as text for the other readers."""
    proj = get((task or {}).get('project') or DEFAULT)
    return dict(proj, **{k: shlex.split(proj[k]) for k in COMMANDS if isinstance(proj.get(k), str)})


def _data(data):
    return _raw() if data is None else data if isinstance(data, dict) else {}


def _saved_projects():
    # The stored copy itself, or None. A key that fill_missing adds while reading does not count as stored
    try:
        with open(os.path.join(paths.get('PRIVATE'), 'settings', 'projects.json')) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def interface_language(data=None):
    """Language for people: interface_language, else owner_language. A copy without either stays zh-TW; without a copy the engine's file counts."""
    if data is None:
        disk = _saved_projects()
        if disk is not None:
            data, missing = disk, HOST_INTERFACE
        else:
            try:
                data = _data(None)
            except (OSError, ValueError, TypeError):
                return DEFAULT_INTERFACE
            missing = DEFAULT_INTERFACE
    else:
        data, missing = data if isinstance(data, dict) else {}, HOST_INTERFACE
    return normalize_lang(data.get('interface_language')) or normalize_lang(data.get('owner_language')) or missing


def work_language(project=None, data=None):
    """Language for prompts, contracts, comments, commits and project documents: work_language of the project, else of the install, else English."""
    try:
        data = _data(data)
    except (OSError, ValueError, TypeError):
        data = {}
    install = normalize_lang(data.get('work_language')) or DEFAULT_WORK
    proj = data.get(DEFAULT if project is None else project)
    over = normalize_lang(proj.get('work_language')) if isinstance(proj, dict) else None
    return over or install
