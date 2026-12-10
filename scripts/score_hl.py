"""Validator scoring from the command line: services/scoring.py."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))

from scoring import *  # noqa: E402,F401,F403
from scoring import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
