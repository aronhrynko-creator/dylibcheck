#!/usr/bin/env python3
"""Start dylibcheck without installing it: python3 run.py MyApp.app"""

import os
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

from dylibcheck.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
