"""Replay bounded release-run dispatches and waits."""

import json
import shutil
import subprocess  # nosec B404
import time
import unittest

from cycle_steps import BASH, SCRIPTS
from run_replay import FAILED_READ, SUCCESS, VIEW, RunReplay

JQ = shutil.which("jq")
SHA_A = "a" * 40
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


@unittest.skipUnless(BASH, "bash is not on PATH; shell scripts require bash")
@unittest.skipUnless(shutil.which("timeout"), "timeout is not on PATH; wait reads require a deadline")
class TestRunScripts(RunReplay):
    """Execute the shell entry points against file-backed gh and sleep stubs."""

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
        self.environment["WAIT_SECONDS"] = "3"
        started = time.monotonic()
        result, calls = self.replay("wait-run.sh", [(*PENDING, 1.2)] * 5, "123")
        elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 1)
        self.assertIn("within 180 polls or 3 seconds", result.stderr)
        # Bash counts whole seconds, so a budget of 3 ends after more than 2 and one read takes 1.2.
        self.assertGreater(elapsed, 2)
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
        typed_indices = [idx for idx, flag in enumerate(calls[0]) if flag == "-F"]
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
            ("prepare-release.yml?x=1", "main"),
            ("prepare-release%2f.yml", "main"),
            ("..", "main"),
            ("prepare-release.yml", "main", "missing_equals"),
            ("prepare-release.yml", "main", "=value"),
            ("prepare-release.yml", "main", "1bad=value"),
            ("prepare-release.yml", "main", "-bad=value"),
            ("prepare-release.yml", "main", "bad.name=value"),
            ("prepare-release.yml", "main", "bad[name]=value"),
            ("prepare-release.yml", "main", "bad name=value"),
            ("prepare-release.yml", "main", "--ref", "main"),
            ("prepare-release.yml", "main", *[f"name{index}=value" for index in range(26)]),
        )
        for args in invalid:
            with self.subTest(args=args):
                result, calls = self.replay("dispatch-run.sh", [], *args)
                self.assertEqual(result.returncode, 2)
                self.assertIn("usage:", result.stderr.lower())
                self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
