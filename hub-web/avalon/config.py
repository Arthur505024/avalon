"""Paths and constants of the site.

Host and state paths come from orchestration/paths.py (environment variables AVALON_* > settings file > defaults).
Environment variables are read only once, on import (HUB_WEB_PORT, AVALON_TEST_OWNER, HOME, AVALON_*).
"""
import datetime
import os
import sys

_ORCH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'orchestration')
if _ORCH not in sys.path:
    sys.path.append(_ORCH)
import paths  # noqa: E402  where all host paths come from

HOST, PORT = '127.0.0.1', int(os.environ.get('HUB_WEB_PORT', '8790'))
ROOT = paths.ROOT
CORE = paths.CORE
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_DIR = paths.STATE
TZ = datetime.timezone(datetime.timedelta(hours=8))
SETTINGS_FILE = f'{STATE_DIR}/settings.json'
SCREEN_PROFILE = os.path.expanduser('~/.config/hub/browser-profile')
VNC_SOCK = f'/run/user/{os.getuid()}/vnc.sock'
CRED_REGISTRY = f'{STATE_DIR}/credentials.json'
INTEGRITY = f'{STATE_DIR}/integrity.json'
HELPERS_FILE = f'{STATE_DIR}/session-helpers.json'
VAULT = f'{CORE}/skills/vault/vault'
IMPROVE = f'{CORE}/orchestration/improve.py'
PROPOSALS_FILE = f'{STATE_DIR}/proposals.json'
PROPOSALS_HISTORY = f'{STATE_DIR}/proposals-history.jsonl'
HUB_LOGINS = f'{STATE_DIR}/hub-logins.json'     # written by skills/agent-logins/hub-logins.py (metadata only)
NIGHTLY_DIR = f'{STATE_DIR}/nightly'     # morning summary of the nightly maintenance (orchestration/nightly.sh)
TOOLS_BIN = f'{ROOT}/tools/bin'
ORIGIN = paths.get('ORIGIN').rstrip('/') or f'http://{HOST}:{PORT}'   # address of the site (this host's value is in paths_host.py)
TEST_MODE = PORT != 8790 and len(os.environ.get('AVALON_TEST_OWNER') or '') >= 24
AUDIT = f'{STATE_DIR}/audit.jsonl'
DEVICES_FILE = f'{STATE_DIR}/devices.json'
BACKLOG = f'{CORE}/backlog/tasks.json'
MEM_DIR = f'{CORE}/memory'
TALK = f'{STATE_DIR}/talk.jsonl'
DISPATCH = f'{CORE}/skills/dispatch/dispatch'
UPLOADS = f'{STATE_DIR}/uploads'
ARCHIVE_FILE = os.path.join(STATE_DIR, 'talk-archived.json')
QUEUE_EVENTS = f'{STATE_DIR}/queue-events.jsonl'
SIGNIN_DIR = f'{STATE_DIR}/signin'
HUB_LOGINS_CMD = f'{CORE}/skills/agent-logins/hub-logins.py'
