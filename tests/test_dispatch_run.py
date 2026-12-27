"""Replay bounded release-run dispatches, waits, and cycle workflow policy checks."""

import json
import os
import re
import shlex
import shutil
import subprocess  # nosec B404
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / ".github" / "scripts"
BASH = shutil.which("bash")
JQ = shutil.which("jq")
SHA_A = "a" * 40
VIEW = ["run", "view", "123", "--json", "status,conclusion", "--jq", r'"\(.status) \(.conclusion)"']
VIEW_105 = ["run", "view", "105", *VIEW[3:]]
FIND_HEAD = [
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
    f'[.[] | select(.headSha == "{SHA_A}")][0].databaseId // empty',
]
DISPATCH_ENDPOINT = "repos/fixture/repository/actions/workflows/prepare-release.yml/dispatches"
DISPATCH_POST = [
    "api",
    "--method",
    "POST",
    DISPATCH_ENDPOINT,
    "-f",
    "ref=main",
    "-F",
    "return_run_details=true",
    "-f",
    "inputs[tag]=v1.2.3",
    "-f",
    "inputs[commit]=abc",
    "-f",
    "inputs[helper]=def",
    "--jq",
    ".workflow_run_id",
]
PENDING = (0, "in_progress \n", "")
SUCCESS = (0, "completed success\n", "")
FAILED_READ = (1, "", "forge read failed\n")
GH_STUB = """import json
import sys
import time
from pathlib import Path

directory = Path(__file__).parent
answers = json.loads((directory / "answers.json").read_text())
log = directory / "calls.jsonl"
index = len(log.read_text().splitlines())
with log.open("a") as stream:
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
FIND_STEP_NAME = "Find a merged release an earlier cycle left without its tag or its publication"
RECOVER_STEP_NAME = "Recover that release: tag, draft, publication"
TAGGED_STEP_NAME = "Mark the merged release PR tagged with the reusable workflow"
FAIL_STEP_NAME = "Fail the cycle when unreleased lookup, recovery or acknowledgement failed"
ACKNOWLEDGED_STEP_NAME = "Check that release-please marked the recovered release PR tagged"
FAIL_IF_LINE = (
    "if: always() && (steps.unreleased.outcome == 'failure'"
    " || steps.recover.outcome == 'failure'"
    " || steps.acknowledged.outcome == 'failure')"
)
RECOVERY_STEP_ORDER = (
    "Resolve the release-helper commit under test",
    FIND_STEP_NAME,
    RECOVER_STEP_NAME,
    "Resume a cycle pull request an earlier cycle left open",
    "Land a releasable change through a pull request",
    "Prepare the tag and the draft",
    "Package, attest and publish on the tag",
    TAGGED_STEP_NAME,
    "Land the catalog through a pull request",
    ACKNOWLEDGED_STEP_NAME,
    FAIL_STEP_NAME,
)
RECOVERY_EXACT_LINES = (
    (
        FIND_STEP_NAME,
        (
            "id: unreleased",
            "continue-on-error: true",
            "run: python3 .github/scripts/land.py unreleased",
        ),
    ),
    (
        RECOVER_STEP_NAME,
        (
            "id: recover",
            "if: steps.unreleased.outputs.tag != ''",
            "continue-on-error: true",
        ),
    ),
    (
        ACKNOWLEDGED_STEP_NAME,
        (
            "id: acknowledged",
            "if: steps.recover.outcome == 'success'",
            "continue-on-error: true",
            "COMMIT: ${{ steps.unreleased.outputs.commit }}",
            'run: python3 .github/scripts/land.py acknowledged "$COMMIT"',
        ),
    ),
    (
        FAIL_STEP_NAME,
        (
            FAIL_IF_LINE,
            "UNRELEASED: ${{ steps.unreleased.outcome }}",
            "RECOVER: ${{ steps.recover.outcome }}",
            "TAG: ${{ steps.unreleased.outputs.tag }}",
            "exit 1",
        ),
    ),
)
EXPECTED_DISPATCHES = (
    (
        "Recover that release: tag, draft, publication",
        {
            "TAG": "${{ steps.unreleased.outputs.tag }}",
            "COMMIT": "${{ steps.unreleased.outputs.commit }}",
            "HELPER": "${{ steps.helper.outputs.sha }}",
        },
        (
            ("prepare-release.yml", "main", ("tag=$TAG", "commit=$COMMIT", "helper=$HELPER")),
            ("release.yml", "$TAG", ("helper=$HELPER",)),
        ),
    ),
    (
        "Open the release PR with release-helper's reusable release-please workflow",
        {},
        (("release-automation.yml", "main", ("cycle=$GITHUB_RUN_ID-open",)),),
    ),
    (
        "Prepare the tag and the draft",
        {
            "TAG": "${{ steps.version.outputs.tag }}",
            "COMMIT": "${{ steps.version.outputs.commit }}",
            "HELPER": "${{ steps.helper.outputs.sha }}",
        },
        (("prepare-release.yml", "main", ("tag=$TAG", "commit=$COMMIT", "helper=$HELPER")),),
    ),
    (
        "Package, attest and publish on the tag",
        {
            "TAG": "${{ steps.version.outputs.tag }}",
            "HELPER": "${{ steps.helper.outputs.sha }}",
        },
        (("release.yml", "$TAG", ("helper=$HELPER",)),),
    ),
    (
        "Mark the merged release PR tagged with the reusable workflow",
        {"NUMBER": "${{ steps.release-pr.outputs.number }}"},
        (("release-automation.yml", "main", ("cycle=$GITHUB_RUN_ID-tagged",)),),
    ),
)


def _find_step_start(lines, name):
    """Return the line index of a named step in a workflow file."""
    for index, line in enumerate(lines):
        if line.startswith("      - name:"):
            step_name = line.strip().removeprefix("- name:").strip().strip("'\"")
            if step_name == name:
                return index
    raise AssertionError(f"step not found: {name}")


def extract_step_run(content, name):
    """Extract a named workflow step's literal run block using indentation."""
    lines = content.splitlines()
    start = _find_step_start(lines, name)
    step_indent = len(lines[start]) - len(lines[start].lstrip())
    block, run_indent = [], None
    for line in lines[start + 1 :]:
        indent = len(line) - len(line.lstrip())
        if line.strip() and indent <= step_indent:
            break
        if run_indent is None:
            if line.strip() == "run: |":
                run_indent = indent
            elif line.strip().startswith("run:"):
                return line.strip().removeprefix("run:").strip()
        elif line.strip() and indent <= run_indent:
            break
        else:
            block.append(line)
    script = textwrap.dedent("\n".join(block))
    if run_indent is None or not script.strip():
        raise AssertionError(f"run block not found for step: {name}")
    return script


@unittest.skipUnless(BASH, "bash is not on PATH; shell scripts require bash")
@unittest.skipUnless(shutil.which("timeout"), "timeout is not on PATH; wait reads require a deadline")
class TestRunScripts(unittest.TestCase):
    """Execute the shell entry points against file-backed gh and sleep stubs."""

    def setUp(self):
        """Install executable stubs and isolate their replay files."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.write_executable("gh", f"#!{sys.executable}\n{GH_STUB}")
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

    def replay(self, script, answers, *arguments):
        """Run one script from outside the repository with a bounded deadline."""
        (self.directory / "answers.json").write_text(json.dumps(answers))
        log = self.directory / "calls.jsonl"
        log.write_text("")
        path = (SCRIPTS / script).resolve()
        self.assertTrue(path.is_file() and path.is_relative_to(SCRIPTS))
        # Fixed bash from shutil.which, argument list, no shell, repository scripts under test, stub commands on PATH.
        result = subprocess.run(  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
            [BASH, str(path), *arguments],
            cwd=self.directory,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        calls = list(map(json.loads, log.read_text().splitlines()))
        self.assertNotIn("unexpected gh call", result.stderr)
        return result, calls

    def test_wait_in_progress_then_success(self):
        """Return only the conclusion after polling the exact view arguments."""
        result, calls = self.replay("wait-run.sh", [PENDING, PENDING, SUCCESS], "123")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "success\n")
        self.assertEqual(result.stderr, "")
        self.assertEqual(calls, [VIEW] * 3)

    def test_wait_tolerates_two_failed_reads(self):
        """Preserve gh stderr and tolerate two consecutive read failures."""
        result, calls = self.replay("wait-run.sh", [FAILED_READ, FAILED_READ, SUCCESS], "123")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "success\n")
        self.assertEqual(
            result.stderr,
            "forge read failed\ngh run view 123 failed (1/3 in a row)\n"
            "forge read failed\ngh run view 123 failed (2/3 in a row)\n",
        )
        self.assertEqual(calls, [VIEW] * 3)

    def test_wait_good_read_resets_failure_count(self):
        """Count only consecutive failures across an intervening good read."""
        answers = [FAILED_READ, PENDING, FAILED_READ, FAILED_READ, SUCCESS]
        result, calls = self.replay("wait-run.sh", answers, "123")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "success\n")
        self.assertEqual(result.stderr.count("failed (1/3 in a row)"), 2)
        self.assertEqual(result.stderr.count("failed (2/3 in a row)"), 1)
        self.assertEqual(calls, [VIEW] * 5)

    def test_wait_three_failed_reads(self):
        """Stop after the third consecutive failure with a clear diagnostic."""
        result, calls = self.replay("wait-run.sh", [FAILED_READ] * 3, "123")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("gh run view 123 failed (3/3 in a row)\n", result.stderr)
        self.assertTrue(result.stderr.endswith("gh run view 123 failed 3 times in a row\n"))
        self.assertEqual(calls, [VIEW] * 3)

    def test_wait_completed_failure(self):
        """Leave interpretation of an unsuccessful conclusion to the caller."""
        result, calls = self.replay("wait-run.sh", [(0, "completed failure\n", "")], "123")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "failure\n")
        self.assertEqual(calls, [VIEW])

    def test_wait_invalid_run(self):
        """Reject a nonnumeric run before invoking gh."""
        result, calls = self.replay("wait-run.sh", [], "abc")
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage:", result.stderr.lower())
        self.assertEqual(calls, [])

    def test_wait_missing_run(self):
        """Report usage for a missing run without invoking gh."""
        result, calls = self.replay("wait-run.sh", [])
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage:", result.stderr.lower())
        self.assertEqual(calls, [])

    def test_wait_success_on_poll_180(self):
        """Accept completion on the last permitted poll."""
        result, calls = self.replay("wait-run.sh", [PENDING] * 179 + [SUCCESS], "123")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "success\n")
        self.assertEqual(calls, [VIEW] * 180)

    def test_wait_stops_after_180_polls(self):
        """Fail after exactly 180 incomplete reads without requesting poll 181."""
        result, calls = self.replay("wait-run.sh", [PENDING] * 180 + [SUCCESS], "123")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "run 123 did not complete within 180 polls or 1800 seconds\n")
        self.assertEqual(calls, [VIEW] * 180)

    def test_wait_hung_read(self):
        """Time out a hung read and recover within the per-read budget."""
        self.environment["WAIT_READ_SECONDS"] = "1"
        started = time.monotonic()
        result, calls = self.replay("wait-run.sh", [(*PENDING, 5), SUCCESS], "123")
        elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "success\n")
        self.assertIn("timed out after 1s (1/3 in a row)", result.stderr)
        self.assertLess(elapsed, 4)
        self.assertEqual(calls, [VIEW] * 2)

    def test_wait_wall_clock_stop(self):
        """Stop slow successful reads at the wall-clock budget before poll exhaustion."""
        self.environment["WAIT_SECONDS"] = "2"
        result, calls = self.replay("wait-run.sh", [(*PENDING, 1.2)] * 5, "123")
        self.assertEqual(result.returncode, 1)
        self.assertIn("within 180 polls or 2 seconds", result.stderr)
        self.assertGreater(len(calls), 0)
        self.assertLessEqual(len(calls), 3)
        self.assertEqual(calls, [VIEW] * len(calls))

    def test_wait_invalid_budgets(self):
        """Reject zero and nonnumeric time budgets before invoking gh."""
        for name in ("WAIT_SECONDS", "WAIT_READ_SECONDS"):
            for value in ("0", "x"):
                with self.subTest(name=name, value=value):
                    self.environment.update(WAIT_SECONDS="1800", WAIT_READ_SECONDS="30")
                    self.environment[name] = value
                    result, calls = self.replay("wait-run.sh", [], "123")
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("usage:", result.stderr.lower())
                    self.assertEqual(calls, [])

    def test_find_head_sha(self):
        """Select the exact head SHA with the two-argument find-run.sh contract."""
        result, calls = self.replay("find-run.sh", [(0, "55\n", "")], "ci.yml", SHA_A)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "55\n")
        self.assertEqual(calls, [FIND_HEAD])

    def test_find_hung_list(self):
        """Time out a hung list read and find the head-SHA run on the next poll."""
        self.environment["FIND_READ_SECONDS"] = "1"
        started = time.monotonic()
        result, calls = self.replay("find-run.sh", [(0, "", "", 5), (0, "123\n", "")], "ci.yml", SHA_A)
        elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "123\n")
        self.assertIn("timed out after 1s (poll 1/24)", result.stderr)
        self.assertLess(elapsed, 4)
        self.assertEqual(calls, [FIND_HEAD] * 2)

    def test_find_list_fails_once(self):
        """Retry a failed list read and return the matching run id on the next poll."""
        result, calls = self.replay("find-run.sh", [FAILED_READ, (0, "123\n", "")], "ci.yml", SHA_A)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "123\n")
        self.assertEqual(result.stderr, "forge read failed\ngh run list failed (poll 1/24)\n")
        self.assertEqual(calls, [FIND_HEAD] * 2)

    @unittest.skipUnless(JQ, "jq is not on PATH")
    def test_find_head_sha_real_jq_selects_matching_run(self):
        """Execute the real jq filter from find-run.sh against non-matching and matching SHAs."""
        result, calls = self.replay("find-run.sh", [(0, "105\n", "")], "ci.yml", SHA_A)
        self.assertEqual(result.returncode, 0, result.stderr)
        jq_filter = calls[0][-1]
        other_only = [{"databaseId": 100, "headSha": "b" * 40}]
        both_runs = [{"databaseId": 100, "headSha": "b" * 40}, {"databaseId": 105, "headSha": SHA_A}]
        # Fixed jq binary from shutil.which, argument list, no shell, filter under test.
        miss_res = subprocess.run(  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
            [JQ, "-r", jq_filter],
            input=json.dumps(other_only),
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        self.assertEqual(miss_res.stdout.strip(), "")
        # Fixed jq binary from shutil.which, argument list, no shell, filter under test.
        hit_res = subprocess.run(  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
            [JQ, "-r", jq_filter],
            input=json.dumps(both_runs),
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        self.assertEqual(hit_res.stdout.strip(), "105")

    def test_find_invalid_read_seconds(self):
        """Reject zero and nonnumeric list deadlines before invoking gh."""
        for value in ("0", "x"):
            with self.subTest(value=value):
                self.environment["FIND_READ_SECONDS"] = value
                result, calls = self.replay("find-run.sh", [], "ci.yml", SHA_A)
                self.assertEqual(result.returncode, 2)
                self.assertIn("usage:", result.stderr.lower())
                self.assertIn("FIND_READ_SECONDS", result.stderr)
                self.assertEqual(calls, [])

    def test_find_invalid_head_sha_or_arity(self):
        """Reject malformed SHAs, empty workflow, missing arguments, and extra arguments."""
        bad_cases = (
            (),
            ("ci.yml",),
            ("", SHA_A),
            ("ci.yml", "a" * 39),
            ("ci.yml", "a" * 41),
            ("ci.yml", "g" * 40),
            ("ci.yml", "A" * 40),
            ("ci.yml", "headSha", SHA_A),
            ("ci.yml", SHA_A, "100"),
        )
        for args in bad_cases:
            with self.subTest(args=args):
                result, calls = self.replay("find-run.sh", [], *args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("usage:", result.stderr.lower())
                self.assertEqual(calls, [])

    def test_find_never_appears(self):
        """Fail discovery after exactly twenty-four unmatched head-SHA reads."""
        result, calls = self.replay("find-run.sh", [(0, "", "")] * 24, "ci.yml", SHA_A)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, f"no ci.yml run with headSha '{SHA_A}' appeared\n")
        self.assertEqual(len(calls), 24)

    def test_dispatch_run_arguments_raw_fields_and_success(self):
        """Dispatch once via REST with return_run_details=true and raw -f inputs, then wait."""
        answers = [(0, "105\n", ""), PENDING, SUCCESS]
        result, calls = self.replay(
            "dispatch-run.sh",
            answers,
            "prepare-release.yml",
            "main",
            "tag=v1.2.3",
            "commit=abc",
            "helper=def",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout,
            "prepare-release.yml run 105: https://github.com/fixture/repository/actions/runs/105\nconcluded: success\n",
        )
        self.assertEqual(result.stderr, "")
        self.assertEqual(calls, [DISPATCH_POST, VIEW_105, VIEW_105])
        typed_indices = [idx for idx, token in enumerate(calls[0]) if token == "-F"]
        self.assertEqual([calls[0][idx + 1] for idx in typed_indices], ["return_run_details=true"])

    def test_dispatch_run_without_optional_inputs(self):
        """Allow dispatching a workflow with WORKFLOW and REF when no inputs are supplied."""
        result, calls = self.replay("dispatch-run.sh", [(0, "105\n", ""), SUCCESS], "ci.yml", "main")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            calls,
            [
                [
                    "api",
                    "--method",
                    "POST",
                    "repos/fixture/repository/actions/workflows/ci.yml/dispatches",
                    "-f",
                    "ref=main",
                    "-F",
                    "return_run_details=true",
                    "--jq",
                    ".workflow_run_id",
                ],
                VIEW_105,
            ],
        )

    def test_dispatch_run_special_value_characters_unchanged(self):
        """Pass values containing '=', spaces, and leading '@' unchanged as raw -f fields."""
        special = "@literal/path key=value=more  with spaces"
        result, calls = self.replay(
            "dispatch-run.sh",
            [(0, "105\n", ""), SUCCESS],
            "prepare-release.yml",
            "@ref=1",
            f"note_1-a={special}",
            "empty_ok=",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            calls[0],
            [
                "api",
                "--method",
                "POST",
                DISPATCH_ENDPOINT,
                "-f",
                "ref=@ref=1",
                "-F",
                "return_run_details=true",
                "-f",
                f"inputs[note_1-a]={special}",
                "-f",
                "inputs[empty_ok]=",
                "--jq",
                ".workflow_run_id",
            ],
        )

    def test_dispatch_run_bad_or_failed_answer_stops_without_wait(self):
        """Exit 1 naming workflow without waiting or re-dispatching on empty, non-numeric, or failed POST."""
        bad_answers = (
            FAILED_READ,
            (0, "", ""),
            (0, "\n", ""),
            (0, "null\n", ""),
            (0, "abc\n", ""),
            (0, "0\n", ""),
            (0, "01\n", ""),
            (0, "-5\n", ""),
            (0, "12\n34\n", ""),
        )
        for answer in bad_answers:
            with self.subTest(answer=answer):
                result, calls = self.replay("dispatch-run.sh", [answer], "prepare-release.yml", "main", "tag=v1.2.3")
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn("prepare-release.yml", result.stderr)
                self.assertEqual(len(calls), 1)

    def test_dispatch_run_conclusion_failure_exits_nonzero(self):
        """Propagate non-zero exit when the dispatched workflow run concludes with failure."""
        answers = [(0, "105\n", ""), (0, "completed failure\n", "")]
        result, calls = self.replay("dispatch-run.sh", answers, "prepare-release.yml", "main", "tag=v1.2.3")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(result.stdout.endswith("concluded: failure\n"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], VIEW_105)

    def test_dispatch_run_three_failed_views(self):
        """Propagate wait-run.sh failure after three consecutive view errors without printing conclusion."""
        result, calls = self.replay("dispatch-run.sh", [(0, "123\n", "")] + [FAILED_READ] * 3, "ci.yml", "main")
        self.assertEqual(result.returncode, 1)
        self.assertIn("gh run view 123 failed 3 times in a row\n", result.stderr)
        self.assertNotIn("concluded:", result.stdout)
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[1:], [VIEW] * 3)

    def test_dispatch_run_invalid_arguments_exit_2(self):
        """Validate WORKFLOW, REF, and NAME=VALUE syntax with usage on stderr and exit 2."""
        invalid = (
            (),
            ("prepare-release.yml",),
            ("", "main"),
            ("prepare-release.yml", ""),
            ("nested/prepare-release.yml", "main"),
            ("prepare-release.yml", "main", "missing_equals"),
            ("prepare-release.yml", "main", "=value"),
            ("prepare-release.yml", "main", "1bad=value"),
            ("prepare-release.yml", "main", "-bad=value"),
            ("prepare-release.yml", "main", "bad.name=value"),
            ("prepare-release.yml", "main", "bad[name]=value"),
            ("prepare-release.yml", "main", "bad name=value"),
            ("prepare-release.yml", "main", "--ref", "main"),
        )
        for args in invalid:
            with self.subTest(args=args):
                result, calls = self.replay("dispatch-run.sh", [], *args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("usage:", result.stderr.lower())
                self.assertEqual(calls, [])


@unittest.skipUnless(BASH, "bash is not on PATH; shell scripts require bash")
@unittest.skipUnless(shutil.which("timeout"), "timeout is not on PATH; wait reads require a deadline")
class TestMergeStep(unittest.TestCase):
    """Execute the release PR merge step with replayed forge responses."""

    BRANCH = "release-please--branches--main"
    COMMIT = "0123456789abcdef0123456789abcdef01234567"
    FAILURE = (0, "completed failure\n", "")
    RERUN = ["run", "rerun", "55", "--failed"]
    MERGE = [".github/scripts/land.py", "merge", "408"]
    write_executable = TestRunScripts.write_executable

    def setUp(self):
        """Reuse replay stubs and copy the executable waiter into an isolated cwd."""
        TestRunScripts.setUp(self)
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


class TestWaitPolicy(unittest.TestCase):
    """Guard workflow dispatch, polling, and recovery policies."""

    def test_run_reads_have_deadlines(self):
        """Allow a run list or view only after timeout or as the start of an echo diagnostic."""
        read = re.compile(r"\bgh\s+run\s+(?:list|view)\b")
        allowed = re.compile(r"(?:\btimeout\s+\S+\s+|^\s*echo\s+\")$")
        for path in sorted(SCRIPTS.glob("*.sh")):
            for number, line in enumerate(path.read_text().splitlines(), 1):
                for match in read.finditer(line):
                    self.assertRegex(
                        line[: match.start()],
                        allowed,
                        f"{path.relative_to(ROOT)}:{number}: run read lacks timeout",
                    )

    def test_no_raw_run_watch_or_plain_workflow_run(self):
        """Reject unguarded gh run watch and plain gh workflow run calls across workflows and scripts."""
        paths = tuple((ROOT / ".github" / "workflows").glob("*.yml")) + tuple(SCRIPTS.glob("*"))
        for path in paths:
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                with self.subTest(path=str(path.relative_to(ROOT))):
                    self.assertNotRegex(text, r"\bgh\s+run\s+watch\b")
                    self.assertNotRegex(text, r"\bgh\s+workflow\s+run\b")

    def test_wait_budget_within_cycle_headroom(self):
        """Keep poll and wall-clock budgets within the cycle timeout's headroom."""
        script = (SCRIPTS / "wait-run.sh").read_text(encoding="utf-8")
        cycle = (ROOT / ".github" / "workflows" / "cycle.yml").read_text(encoding="utf-8")
        polls = re.search(r"^WAIT_POLLS=(\d+)$", script, re.MULTILINE)
        interval = re.search(r"^\s*sleep (\d+)$", script, re.MULTILINE)
        seconds = re.search(r'^WAIT_SECONDS="\$\{WAIT_SECONDS:-(\d+)\}"$', script, re.MULTILINE)
        read_seconds = re.search(r'^WAIT_READ_SECONDS="\$\{WAIT_READ_SECONDS:-(\d+)\}"$', script, re.MULTILINE)
        headroom = re.search(r"# land\.py's WORST_CASE_SECONDS .* plus (\d+) for the other steps", cycle)
        self.assertIsNotNone(polls)
        self.assertIsNotNone(interval)
        self.assertIsNotNone(seconds)
        self.assertIsNotNone(read_seconds)
        self.assertIsNotNone(headroom)
        self.assertLessEqual(int(polls[1]) * int(interval[1]), int(headroom[1]) * 60)
        self.assertLessEqual(int(seconds[1]), int(headroom[1]) * 60)
        self.assertLess(int(read_seconds[1]), int(seconds[1]))

    def test_scripts_inventory_and_executable(self):
        """Require exact shell script inventory with execute permissions."""
        shell_scripts = sorted(path.name for path in SCRIPTS.glob("*.sh"))
        self.assertEqual(shell_scripts, ["dispatch-run.sh", "find-run.sh", "wait-run.sh"])
        for name in shell_scripts:
            self.assertTrue((SCRIPTS / name).stat().st_mode & 0o111, f"{name} is not executable")

    def test_no_single_latest_run_selection(self):
        """Reject selecting one latest run from the reused release branch."""
        cycle = (ROOT / ".github" / "workflows" / "cycle.yml").read_text(encoding="utf-8")
        self.assertNotRegex(cycle, r"--limit\s+1\b")

    @staticmethod
    def _cycle_steps(content):
        """Parse step blocks under cycle.yml into (name, raw_block) pairs."""
        steps = []
        current_name, current_lines = None, []
        for raw in content.splitlines():
            stripped = raw.strip()
            if raw.startswith("      - "):
                if current_name is not None:
                    steps.append((current_name, "\n".join(current_lines)))
                if raw.startswith("      - name:"):
                    current_name = stripped.removeprefix("- name:").strip().strip("'\"")
                else:
                    current_name = stripped.removeprefix("- ").strip()
                current_lines = [raw]
            elif current_name is not None:
                current_lines.append(raw)
        if current_name is not None:
            steps.append((current_name, "\n".join(current_lines)))
        return steps

    @staticmethod
    def _step_env(step_block):
        """Parse the env mapping of one cycle.yml step block."""
        env, in_env = {}, False
        for line in step_block.splitlines()[1:]:
            if not line.strip() or line.strip().startswith("#"):
                continue
            indent = len(line) - len(line.lstrip())
            if indent == 8:
                in_env = line.strip() == "env:"
            elif in_env and indent == 10 and ":" in line:
                key, value = line.strip().split(":", 1)
                env[key.strip()] = value.strip()
        return env

    @staticmethod
    def _step_dispatches(step_block):
        """Extract parsed (workflow, ref, inputs) tuples for dispatch-run.sh lines in a step."""
        calls = []
        for line in step_block.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if "dispatch-run.sh" in stripped:
                tokens = shlex.split(stripped)
                if tokens[:1] != [".github/scripts/dispatch-run.sh"] or len(tokens) < 3:
                    calls.append(("INVALID", stripped, ()))
                else:
                    calls.append((tokens[1], tokens[2], tuple(tokens[3:])))
        return tuple(calls)

    @classmethod
    def _validate_cycle_dispatches(cls, content):
        """Validate all six dispatch-run.sh calls, their step env mappings, and absence of gh workflow run."""
        errors = []
        if re.search(r"\bgh\s+workflow\s+run\b", content):
            errors.append("plain gh workflow run present")
        steps = cls._cycle_steps(content)
        by_name = dict(steps)
        expected_names = {name for name, _, _ in EXPECTED_DISPATCHES}
        for name, block in steps:
            dispatches = cls._step_dispatches(block)
            if dispatches and name not in expected_names:
                errors.append(f"unexpected dispatch in {name}")
        for name, expected_env, expected_calls in EXPECTED_DISPATCHES:
            if name not in by_name:
                errors.append(f"missing step {name}")
                continue
            actual_env = cls._step_env(by_name[name])
            if actual_env != expected_env:
                errors.append(f"{name}: env {actual_env} != {expected_env}")
            actual_calls = cls._step_dispatches(by_name[name])
            if actual_calls != expected_calls:
                errors.append(f"{name}: dispatches {actual_calls} != {expected_calls}")
        return errors

    def test_cycle_dispatches_and_planted_negatives(self):
        """Verify all six dispatch-run.sh calls and step envs, and reject planted mutations."""
        cycle = (ROOT / ".github" / "workflows" / "cycle.yml").read_text(encoding="utf-8")
        self.assertEqual(self._validate_cycle_dispatches(cycle), [])

        wrong_ref = cycle.replace(
            '.github/scripts/dispatch-run.sh release.yml "$TAG" helper="$HELPER"',
            '.github/scripts/dispatch-run.sh release.yml main helper="$HELPER"',
            1,
        )
        self.assertNotEqual(wrong_ref, cycle)
        self.assertNotEqual(self._validate_cycle_dispatches(wrong_ref), [])

        missing_input = cycle.replace(
            'tag="$TAG" commit="$COMMIT" helper="$HELPER"',
            'tag="$TAG" commit="$COMMIT"',
            1,
        )
        self.assertNotEqual(missing_input, cycle)
        self.assertNotEqual(self._validate_cycle_dispatches(missing_input), [])

        wrong_env = cycle.replace(
            "TAG: ${{ steps.version.outputs.tag }}",
            "TAG: ${{ steps.unreleased.outputs.tag }}",
            1,
        )
        self.assertNotEqual(wrong_env, cycle)
        self.assertNotEqual(self._validate_cycle_dispatches(wrong_env), [])

        plain_workflow_run = cycle.replace(
            '.github/scripts/dispatch-run.sh release-automation.yml main cycle="$GITHUB_RUN_ID-open"',
            'gh workflow run release-automation.yml --ref main -f cycle="$GITHUB_RUN_ID-open"',
            1,
        )
        self.assertNotEqual(plain_workflow_run, cycle)
        self.assertNotEqual(self._validate_cycle_dispatches(plain_workflow_run), [])

    @staticmethod
    def _missing_exact_lines(by_name, required_lines):
        """Return missing exact stripped lines across named steps."""
        errors = []
        for name, expected_lines in required_lines:
            present = {line.strip() for line in by_name[name].splitlines()}
            for expected in expected_lines:
                if expected not in present:
                    errors.append(f"{name}: missing exact line {expected}")
        return errors

    @classmethod
    def _validate_cycle_recovery(cls, content):
        """Return policy violations for cycle.yml unreleased, recover, acknowledged, and final steps."""
        steps = cls._cycle_steps(content)
        names = [name for name, _ in steps]
        by_name = dict(steps)
        if not all(name in by_name for name in RECOVERY_STEP_ORDER):
            return ["missing expected cycle step"]
        errors = cls._missing_exact_lines(by_name, RECOVERY_EXACT_LINES)
        continue_steps = [name for name, block in steps if "continue-on-error: true" in block]
        if continue_steps != [FIND_STEP_NAME, RECOVER_STEP_NAME, ACKNOWLEDGED_STEP_NAME]:
            errors.append(f"unexpected continue-on-error steps: {continue_steps}")
        indices = [names.index(name) for name in RECOVERY_STEP_ORDER]
        if indices != sorted(indices):
            errors.append("cycle steps out of order")
        if names[-2:] != [ACKNOWLEDGED_STEP_NAME, FAIL_STEP_NAME]:
            errors.append("acknowledged and failure steps must be the final two steps in order")
        return errors

    def test_cycle_recovery_steps_and_planted_negatives(self):
        """Verify continue-on-error, conditions, and step placement, and reject planted mutations."""
        cycle = (ROOT / ".github" / "workflows" / "cycle.yml").read_text(encoding="utf-8")
        self.assertEqual(self._validate_cycle_recovery(cycle), [])
        by_name = dict(self._cycle_steps(cycle))
        find_name = "Find a merged release an earlier cycle left without its tag or its publication"
        recover_name = "Recover that release: tag, draft, publication"
        for step_name in (find_name, recover_name, ACKNOWLEDGED_STEP_NAME):
            dropped = cycle.replace(
                by_name[step_name],
                by_name[step_name].replace("        continue-on-error: true\n", "", 1),
                1,
            )
            self.assertNotEqual(dropped, cycle)
            self.assertNotEqual(self._validate_cycle_recovery(dropped), [])

        mutations = (
            ("if: steps.unreleased.outputs.tag != ''", "if: steps.unreleased.outcome == 'success'"),
            ("if: steps.recover.outcome == 'success'", "if: steps.recover.outcome != 'failure'"),
            ("always() && (", "("),
            ("steps.unreleased.outcome == 'failure' || ", ""),
            (" || steps.recover.outcome == 'failure'", ""),
            (" || steps.acknowledged.outcome == 'failure'", ""),
        )
        for target, replacement in mutations:
            with self.subTest(target=target):
                mutated = cycle.replace(target, replacement, 1)
                self.assertNotEqual(mutated, cycle)
                self.assertNotEqual(self._validate_cycle_recovery(mutated), [])

        catalog_name = "Land the catalog through a pull request"
        for first, second in (
            (find_name, "Resume a cycle pull request an earlier cycle left open"),
            ("Mark the merged release PR tagged with the reusable workflow", ACKNOWLEDGED_STEP_NAME),
            (catalog_name, ACKNOWLEDGED_STEP_NAME),
            (ACKNOWLEDGED_STEP_NAME, FAIL_STEP_NAME),
        ):
            swapped = cycle.replace(by_name[first], "PLACEHOLDER", 1)
            swapped = swapped.replace(by_name[second], by_name[first], 1)
            swapped = swapped.replace("PLACEHOLDER", by_name[second], 1)
            self.assertNotEqual(self._validate_cycle_recovery(swapped), [])

    @unittest.skipUnless(BASH, "bash is not on PATH; shell scripts require bash")
    def test_cycle_final_failure_step_cases(self):
        """Execute the final failure step across unreleased, recovery, and acknowledgement failures."""
        cycle = (ROOT / ".github" / "workflows" / "cycle.yml").read_text(encoding="utf-8")
        script = extract_step_run(cycle, FAIL_STEP_NAME)
        cases = (
            ({"UNRELEASED": "failure", "RECOVER": "skipped", "TAG": ""}, False),
            ({"UNRELEASED": "success", "RECOVER": "failure", "TAG": "v1.2.3"}, True),
            ({"UNRELEASED": "success", "RECOVER": "success", "TAG": "v1.2.3"}, True),
        )
        seen_lines = []
        for env_overrides, expects_tag in cases:
            with self.subTest(env=env_overrides):
                env = dict(os.environ, **env_overrides)
                # Fixed bash from shutil.which, argument list, no shell, workflow run block under test.
                res = subprocess.run(  # nosec B603  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
                    [BASH, "-e", "-o", "pipefail", "-c", script],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(res.returncode, 1)
                lines = [line for line in res.stdout.splitlines() if line.strip()]
                self.assertEqual(len(lines), 1)
                self.assertTrue(lines[0].startswith("::error "))
                if expects_tag:
                    self.assertIn("v1.2.3", lines[0])
                else:
                    self.assertNotIn("v1.2.3", lines[0])
                seen_lines.append(lines[0])
        self.assertEqual(len(set(seen_lines)), 3)


if __name__ == "__main__":
    unittest.main()
