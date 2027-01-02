"""Refuse compiled Python files in the index."""

import os
import shutil
import subprocess  # nosec B404
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BYTECODE = (".pyc", ".pyo")


def bytecode(paths):
    """Return the paths that name compiled Python files."""
    return [path for path in paths if path.lower().endswith(BYTECODE) or "__pycache__" in path.lower().split("/")]


def run_git(root, *arguments, index=None):
    """Run git in root, on another index if one is named, and return its output as bytes."""
    git = shutil.which("git")
    if git is None:
        raise FileNotFoundError("git is not on PATH")
    environment = clean_environment()
    if index:
        environment["GIT_INDEX_FILE"] = index
    # Every argument is a constant of this file, no input reaches the command.
    answer = subprocess.run(  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        [git, *arguments], cwd=root, check=True, capture_output=True, timeout=30, env=environment
    )
    return answer.stdout


def clean_environment():
    """Return the environment without the variables a git hook sets for its own repository."""
    return {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}


def tracked(root, index=None):
    """Return every path in the index of the repository at root."""
    return [os.fsdecode(path) for path in run_git(root, "ls-files", "-z", index=index).split(b"\0") if path]


class TestTrackedFiles(unittest.TestCase):
    """Compiled files name one interpreter version and go stale unseen."""

    def test_no_bytecode_is_tracked(self):
        """The index in use, which git can name in the environment, holds no compiled file."""
        paths = tracked(ROOT, os.environ.get("GIT_INDEX_FILE"))
        self.assertIn("Makefile", paths)
        self.assertEqual(bytecode(paths), [])

    def test_index_with_bytecode_is_refused(self):
        """A compiled file counts once it is staged, and not before."""
        with tempfile.TemporaryDirectory() as folder:
            run_git(folder, "init", "--quiet")
            for name in ("a.py", "a.pyc"):
                Path(folder, name).write_bytes(b"")
            run_git(folder, "add", "--force", "a.py")
            self.assertEqual(bytecode(tracked(folder)), [])
            run_git(folder, "add", "--force", "a.pyc")
            self.assertEqual(bytecode(tracked(folder)), ["a.pyc"])

    def test_another_index_is_read_when_named(self):
        """A commit can use its own index, and the scan then reads that one."""
        with tempfile.TemporaryDirectory() as folder:
            run_git(folder, "init", "--quiet")
            Path(folder, "a.pyc").write_bytes(b"")
            other = str(Path(folder, "other-index"))
            run_git(folder, "add", "--force", "a.pyc", index=other)
            self.assertEqual(tracked(folder), [])
            self.assertEqual(bytecode(tracked(folder, other)), ["a.pyc"])

    def test_planted_bytecode_is_named(self):
        """Compiled files are found, and near misses are not."""
        planted = ["tests/__pycache__/a.cpython-314.pyc", "b.pyo", "x/__pycache__/note.txt", "B.PYC", "y/__PYCACHE__/n"]
        self.assertEqual(bytecode([*planted, "tests/a.py", "docs/pyc.md"]), planted)


if __name__ == "__main__":
    unittest.main()
