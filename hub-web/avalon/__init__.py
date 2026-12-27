"""Modules of the site.

They are taken out of server.py step by step.
"""
from pathlib import Path
import sys

orchestration = str(Path(__file__).resolve().parents[2] / 'orchestration')
if orchestration not in sys.path:
    sys.path.insert(0, orchestration)
