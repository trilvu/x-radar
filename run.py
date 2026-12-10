#!/usr/bin/env python3
"""Run without -m: python3 x_radar/run.py <cmd> (works from any cwd)."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from x_radar.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
