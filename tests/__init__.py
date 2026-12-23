"""Add both `tests/` and `scripts/` to sys.path so unittest discovery works cleanly."""
from pathlib import Path
import sys

_TESTS_DIR = Path(__file__).resolve().parent
_SCRIPTS_DIR = _TESTS_DIR.parent / "scripts"
for _p in (_TESTS_DIR, _SCRIPTS_DIR):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))
