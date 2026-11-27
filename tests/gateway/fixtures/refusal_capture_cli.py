"""File-backed CLI entry for the frozen evidence helper in a disposable home."""
import runpy
import sys
from pathlib import Path

sys.path.insert(0, sys.argv.pop(1))
runpy.run_path(str(Path(__file__).with_name('refusal_capture_once.py')), run_name='__main__')
