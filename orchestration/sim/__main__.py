"""python3 -m sim compare|ablate (run from orchestration/): see abtest.py."""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import abtest  # noqa: E402

sys.exit(abtest.main())
