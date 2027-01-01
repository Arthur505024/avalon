"""python3 -m sim compare|ablate|calibrate (abtest.py) or weeks (weekcal.py); run from orchestration/."""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if sys.argv[1:2] == ['weeks']:
    import weekcal
    sys.exit(weekcal.main(sys.argv[2:]))
import abtest  # noqa: E402

sys.exit(abtest.main())
