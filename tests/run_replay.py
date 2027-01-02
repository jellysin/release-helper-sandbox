"""Isolate release-run replays from the network and the caller environment."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

VIEW = ["run", "view", "123", "--json", "status,conclusion", "--jq", r'"\(.status) \(.conclusion)"']
SUCCESS = (0, "completed success\n", "")
FAILED_READ = (1, "", "forge read failed\n")
GH_STUB = """import json
import sys
import time

directory = __file__.rpartition("/")[0]
with open(directory + "/answers.json") as stream:
    answers = json.load(stream)
log = directory + "/calls.jsonl"
with open(log) as stream:
    index = len(stream.readlines())
with open(log, "a") as stream:
    stream.write(json.dumps(sys.argv[1:]) + "\\n")
if index >= len(answers):
    sys.stderr.write("unexpected gh call\\n")
    sys.exit(97)
answer = answers[index]
code, stdout, stderr = answer[:3]
if len(answer) == 4:
    time.sleep(answer[3])
sys.stdout.write(stdout)
sys.stderr.write(stderr)
sys.exit(code)
"""


class RunReplay(unittest.TestCase):
    """Provide one temporary command directory per test."""

    def setUp(self):
        """Install executable stubs and isolate their replay files."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        # One test starts the stub 180 times: -IS and no pathlib import keep each start short.
        self.write_executable("gh", f"#!{sys.executable} -IS\n{GH_STUB}")
        self.write_executable("sleep", "#!/bin/sh\nexit 0\n")
        self.environment = dict(os.environ)
        self.environment.update(
            PATH=str(self.directory) + os.pathsep + os.environ.get("PATH", ""),
            GITHUB_SERVER_URL="https://github.com",
            GITHUB_REPOSITORY="fixture/repository",
            WAIT_SECONDS="1800",
            WAIT_READ_SECONDS="30",
            FIND_READ_SECONDS="30",
        )

    def write_executable(self, name, content):
        """Write a stub with executable permissions."""
        path = self.directory / name
        path.write_text(content)
        path.chmod(0o755)
