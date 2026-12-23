#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "pymupdf>=1.24.0",
#     "pillow>=10.0.0",
# ]
# ///
"""Backward-compatible entry point for `paper_ja.py`."""
from pathlib import Path
import sys

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from paper_ja import *  # noqa: F401,F403,E402
from paper_ja import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
