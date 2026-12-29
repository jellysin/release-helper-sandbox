"""Check release workflow dispatch, polling and recovery policy."""

import os
import re
import shlex
import subprocess  # nosec B404
import unittest

from cycle_steps import BASH, ROOT, SCRIPTS, extract_step_run

FIND_STEP_NAME = "Find a merged release an earlier cycle left without its tag or its publication"
RECOVER_STEP_NAME = "Recover that release: tag, draft, publication"
TAGGED_STEP_NAME = "Mark the merged release PR tagged with the reusable workflow"
FAIL_STEP_NAME = "Fail the cycle when unreleased lookup, recovery or acknowledgement failed"
ACKNOWLEDGED_STEP_NAME = "Check that release-please marked the recovered release PR tagged"
FAIL_IF_LINE = (
    "if: always() && (needs.prepare.outputs.lookup == 'failure'"
    " || needs.prepare.outputs.recovery == 'failure'"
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
            "if: needs.prepare.outputs.recovery == 'success'",
            "continue-on-error: true",
            "COMMIT: ${{ needs.prepare.outputs.commit }}",
            'run: python3 .github/scripts/land.py acknowledged "$COMMIT"',
        ),
    ),
    (
        FAIL_STEP_NAME,
        (
            FAIL_IF_LINE,
            "UNRELEASED: ${{ needs.prepare.outputs.lookup }}",
            "RECOVER: ${{ needs.prepare.outputs.recovery }}",
            "TAG: ${{ needs.prepare.outputs.tag }}",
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
            "HELPER": "${{ needs.prepare.outputs.helper }}",
        },
        (("prepare-release.yml", "main", ("tag=$TAG", "commit=$COMMIT", "helper=$HELPER")),),
    ),
    (
        "Package, attest and publish on the tag",
        {
            "TAG": "${{ steps.version.outputs.tag }}",
            "HELPER": "${{ needs.prepare.outputs.helper }}",
        },
        (("release.yml", "$TAG", ("helper=$HELPER",)),),
    ),
    (
        "Mark the merged release PR tagged with the reusable workflow",
        {"NUMBER": "${{ steps.release-pr.outputs.number }}"},
        (("release-automation.yml", "main", ("cycle=$GITHUB_RUN_ID-tagged",)),),
    ),
)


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

    def test_single_wait_budget(self):
        """Bound each wait separately from the cumulative job deadlines."""
        script = (SCRIPTS / "wait-run.sh").read_text(encoding="utf-8")
        polls = re.search(r"^WAIT_POLLS=(\d+)$", script, re.MULTILINE)
        interval = re.search(r"^\s*sleep (\d+)$", script, re.MULTILINE)
        seconds = re.search(r'^WAIT_SECONDS="\$\{WAIT_SECONDS:-(\d+)\}"$', script, re.MULTILINE)
        read_seconds = re.search(r'^WAIT_READ_SECONDS="\$\{WAIT_READ_SECONDS:-(\d+)\}"$', script, re.MULTILINE)
        self.assertIsNotNone(polls)
        self.assertIsNotNone(interval)
        self.assertIsNotNone(seconds)
        self.assertIsNotNone(read_seconds)
        self.assertLessEqual(int(polls[1]) * int(interval[1]), 30 * 60)
        self.assertLessEqual(int(seconds[1]), 30 * 60)
        self.assertLess(int(read_seconds[1]), int(seconds[1]))

    def test_cycle_carries_preparation_results(self):
        """Keep the original CI approval window, helper SHA and recovery results across jobs."""
        workflow = (ROOT / ".github" / "workflows" / "cycle.yml").read_text(encoding="utf-8")
        prepare, cycle = workflow.split("\n  cycle:\n")
        self.assertIn('echo "CYCLE_STARTED=$started" >> "$GITHUB_ENV"', prepare)
        self.assertIn('echo "started=$started" >> "$GITHUB_OUTPUT"', prepare)
        self.assertIn("    needs: prepare\n", cycle)
        self.assertIn("CYCLE_STARTED: ${{ needs.prepare.outputs.started }}", cycle)
        self.assertIn("ref: ${{ needs.prepare.outputs.helper }}", cycle)
        for binding in (
            "helper: ${{ steps.helper.outputs.sha }}",
            "started: ${{ steps.helper.outputs.started }}",
            "lookup: ${{ steps.unreleased.outcome }}",
            "recovery: ${{ steps.recover.outcome }}",
            "tag: ${{ steps.unreleased.outputs.tag }}",
            "commit: ${{ steps.unreleased.outputs.commit }}",
        ):
            self.assertIn(binding, prepare)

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
            ("if: needs.prepare.outputs.recovery == 'success'", "if: needs.prepare.outputs.recovery != 'failure'"),
            ("always() && (", "("),
            ("needs.prepare.outputs.lookup == 'failure' || ", ""),
            (" || needs.prepare.outputs.recovery == 'failure'", ""),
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
