"""Refuse compiled Python files in the index."""

import os
import shutil
import subprocess  # nosec B404
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BYTECODE = (".pyc", ".pyo")


def bytecode(paths):
    """Return the paths that name compiled Python files."""
    return [path for path in paths if path.lower().endswith(BYTECODE) or "__pycache__" in path.lower().split("/")]


def tracked():
    """Return every path in the index of this repository."""
    git = shutil.which("git")
    if git is None:
        raise FileNotFoundError("git is not on PATH")
    # The arguments are fixed, no input reaches the command.
    answer = subprocess.run(  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        [git, "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True, timeout=30
    )
    return [os.fsdecode(path) for path in answer.stdout.split(b"\0") if path]


class TestTrackedFiles(unittest.TestCase):
    """Compiled files name one interpreter version and go stale unseen."""

    def test_no_bytecode_is_tracked(self):
        """The index holds sources and no compiled file."""
        paths = tracked()
        self.assertIn("tests/test_tracked_files.py", paths)
        self.assertEqual(bytecode(paths), [])

    def test_planted_bytecode_is_named(self):
        """Compiled files are found, and near misses are not."""
        planted = ["tests/__pycache__/a.cpython-314.pyc", "b.pyo", "x/__pycache__/note.txt", "B.PYC", "y/__PYCACHE__/n"]
        self.assertEqual(bytecode([*planted, "tests/a.py", "docs/pyc.md"]), planted)


if __name__ == "__main__":
    unittest.main()
