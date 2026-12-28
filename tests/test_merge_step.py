"""Replay the release merge step against isolated command stubs."""

import json
import shutil
import subprocess  # nosec B404
import sys
import textwrap
import unittest

from cycle_steps import BASH, ROOT, SCRIPTS, extract_step_run
from run_replay import FAILED_READ, SUCCESS, VIEW, RunReplay


@unittest.skipUnless(BASH, "bash is not on PATH; shell scripts require bash")
@unittest.skipUnless(shutil.which("timeout"), "timeout is not on PATH; wait reads require a deadline")
class TestMergeStep(RunReplay):
    """Execute the release PR merge step with replayed forge responses."""

    BRANCH = "release-please--branches--main"
    COMMIT = "0123456789abcdef0123456789abcdef01234567"
    FAILURE = (0, "completed failure\n", "")
    RERUN = ["run", "rerun", "55", "--failed"]
    MERGE = [".github/scripts/land.py", "merge", "408"]

    def setUp(self):
        """Reuse replay stubs and copy the executable waiter into an isolated cwd."""
        super().setUp()
        scripts = self.directory / ".github" / "scripts"
        scripts.mkdir(parents=True)
        shutil.copy2(SCRIPTS / "wait-run.sh", scripts / "wait-run.sh")
        shutil.copy2(SCRIPTS / "find-run.sh", scripts / "find-run.sh")
        stub = f"#!{sys.executable}\n" + textwrap.dedent("""\
            import json
            import sys
            from pathlib import Path

            command = Path(sys.argv[0])
            with command.with_suffix(".jsonl").open("a") as stream:
                stream.write(json.dumps(sys.argv[1:]) + "\\n")
            if command.name == "git" and sys.argv[1] == "show":
                sys.stdout.write("0.1.125\\n")
            """)
        for name in ("git", "python3"):
            self.write_executable(name, stub)
            (self.directory / f"{name}.jsonl").write_text("")
        self.output = self.directory / "output"
        self.output.write_text("")
        self.environment.update(NUMBER="408", GITHUB_OUTPUT=str(self.output))

    def merge_block(self):
        """Extract the merge step's literal run block from cycle.yml."""
        content = (ROOT / ".github" / "workflows" / "cycle.yml").read_text(encoding="utf-8")
        return extract_step_run(content, "Merge the release PR when CLEAN and read the version it records")

    def replay(self, waits, rerun=False, lists=None, head=None):
        """Run the real block with strict bash and return its recorded argv lists."""
        head = f"{self.BRANCH} {self.COMMIT}\n" if head is None else head
        answers = [(0, "", ""), (0, head, "")]
        answers.extend(lists if lists is not None else [(0, "55\n", "")])
        answers.extend(waits[:1])
        if rerun:
            answers.append((0, "", ""))
        answers.extend(waits[1:])
        answers.append((0, f"{self.COMMIT}\n", ""))
        (self.directory / "answers.json").write_text(json.dumps(answers))
        (self.directory / "calls.jsonl").write_text("")
        for name in ("wait-run.sh", "find-run.sh"):
            path = (SCRIPTS / name).resolve()
            self.assertTrue(path.is_file() and path.is_relative_to(SCRIPTS))
        # Fixed bash from shutil.which, argument list, no shell, repository scripts under test, stub commands on PATH.
        result = subprocess.run(  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
            [BASH, "-e", "-o", "pipefail", "-c", self.merge_block()],
            cwd=self.directory,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        gh = list(map(json.loads, (self.directory / "calls.jsonl").read_text().splitlines()))
        python = list(map(json.loads, (self.directory / "python3.jsonl").read_text().splitlines()))
        git = list(map(json.loads, (self.directory / "git.jsonl").read_text().splitlines()))
        self.assertNotIn("unexpected gh call", result.stderr)
        return result, gh, python, git

    def assert_merged(self, result, python, git):
        """Require one merge invocation and version outputs from the recorded commit."""
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(python, [self.MERGE])
        self.assertEqual(git, [["fetch", "--quiet", "origin", "main"], ["show", f"{self.COMMIT}:version.txt"]])
        self.assertEqual(self.output.read_text().splitlines(), ["tag=v0.1.125", f"commit={self.COMMIT}"])

    def test_first_wait_success(self):
        """Merge immediately after successful dispatched CI without rerunning it."""
        result, gh, python, git = self.replay([SUCCESS])
        self.assert_merged(result, python, git)
        self.assertEqual(result.stderr, "")
        self.assertNotIn(self.RERUN, gh)
        self.assertEqual(
            gh,
            [
                ["pr", "edit", "408", "--add-label", "release-ready"],
                ["pr", "view", "408", "--json", "headRefName,headRefOid", "--jq", r'"\(.headRefName) \(.headRefOid)"'],
                [
                    "run",
                    "list",
                    "--workflow",
                    "ci.yml",
                    "--event",
                    "workflow_dispatch",
                    "--limit",
                    "20",
                    "--json",
                    "databaseId,headSha",
                    "--jq",
                    f'[.[] | select(.headSha == "{self.COMMIT}")][0].databaseId // empty',
                ],
                ["run", "view", "55", *VIEW[3:]],
                ["pr", "view", "408", "--json", "mergeCommit", "--jq", ".mergeCommit.oid"],
            ],
        )

    def test_run_registration_delayed(self):
        """Wait for the current head's run to register before polling run 55."""
        result, gh, python, git = self.replay([SUCCESS], lists=[(0, "", ""), (0, "55\n", "")])
        self.assert_merged(result, python, git)
        self.assertEqual(gh[2], gh[3])
        self.assertEqual(gh[4], ["run", "view", "55", *VIEW[3:]])
        self.assertEqual(len(gh), 6)

    def test_run_never_found(self):
        """Fail closed without merging or invoking python when CI never registers."""
        result, gh, python, git = self.replay([], lists=[(0, "", "")] * 24)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"no ci.yml run with headSha '{self.COMMIT}' appeared", result.stderr)
        self.assertEqual(len(gh), 26)
        self.assertEqual(python, [])
        self.assertEqual(git, [])
        self.assertEqual(self.output.read_text(), "")

    def test_head_commit_unreadable(self):
        """Stop by name before any run lookup when the release PR head commit is unreadable."""
        result, gh, python, git = self.replay([], lists=[], head=f"{self.BRANCH}\n")
        self.assertEqual(result.returncode, 1)
        self.assertIn("release PR #408 has no readable head commit: ''", result.stderr)
        self.assertEqual(len(gh), 2)
        self.assertEqual(python, [])
        self.assertEqual(git, [])
        self.assertEqual(self.output.read_text(), "")

    def test_head_read_has_deadline(self):
        """Require a thirty-second deadline on the merge step's head read."""
        self.assertIn('$(timeout 30 gh pr view "$NUMBER" --json headRefName,headRefOid --jq ', self.merge_block())

    def test_rerun_success(self):
        """Rerun failed jobs exactly once and merge only after their success."""
        result, gh, python, git = self.replay([self.FAILURE, SUCCESS], rerun=True)
        self.assert_merged(result, python, git)
        self.assertEqual(result.stderr, "")
        self.assertEqual(gh.count(self.RERUN), 1)
        self.assertEqual(gh[3:6], [["run", "view", "55", *VIEW[3:]], self.RERUN, ["run", "view", "55", *VIEW[3:]]])
        self.assertEqual(len(gh), 7)

    def test_rerun_fails_again(self):
        """Stop before merging or any further forge call when rerun CI fails again."""
        result, gh, python, git = self.replay([self.FAILURE, self.FAILURE], rerun=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"dispatched CI run 55 on {self.BRANCH}: failure", result.stderr)
        self.assertEqual(python, [])
        self.assertEqual(git, [])
        self.assertEqual(self.output.read_text(), "")
        self.assertEqual(gh.count(self.RERUN), 1)
        self.assertEqual(gh[3:], [["run", "view", "55", *VIEW[3:]], self.RERUN, ["run", "view", "55", *VIEW[3:]]])

    def test_transient_read(self):
        """Let the real waiter recover from a failed read before the merge step proceeds."""
        result, gh, python, git = self.replay([FAILED_READ, SUCCESS])
        self.assert_merged(result, python, git)
        self.assertIn("gh run view 55 failed (1/3 in a row)", result.stderr)
        self.assertNotIn(self.RERUN, gh)
        self.assertEqual(gh[3:5], [["run", "view", "55", *VIEW[3:]]] * 2)
        self.assertEqual(len(gh), 6)


if __name__ == "__main__":
    unittest.main()
