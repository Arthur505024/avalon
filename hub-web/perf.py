"""Keeps the old `import perf` working."""

import sys

from avalon import perf as _p
from avalon.perf import *  # noqa

sys.modules[__name__] = _p
