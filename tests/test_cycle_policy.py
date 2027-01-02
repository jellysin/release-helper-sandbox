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
LAND_STEP_NAME = "Land a releasable change through a pull request"
PREP_STOP_STEP_NAME = "Name the unfinished release when preparation stops"
PREP_STOP_IF = (
    "(failure() || cancelled()) && (steps.unreleased.outcome == 'failure' || steps.unreleased.outputs.tag != '')"
)
FAIL_IF_LINE = (
    "if: always() && (needs.prepare.outputs.lookup == 'failure'"
    " || needs.prepare.outputs.recovery == 'failure'"
    " || steps.acknowledged.outcome == 'failure')"
)
LOOKUP_ERROR = "::error title=unreleased::could not check main for an unreleased version; see the unreleased step"
RECOVERY_ERROR = (
    "::error title=recovery::v1.2.3 was merged earlier and could not be tagged and published; see the recovery step"
)
FINAL_ACK_ERROR = (
    "::error title=acknowledged::v1.2.3 was recovered, but its release PR was not marked "
    "autorelease: tagged; see the acknowledged step"
)
PREP_ACK_ERROR = (
    "::error title=acknowledged::v1.2.3 was recovered, but preparation stopped before the check "
    "that its release PR is marked autorelease: tagged"
)
RECOVERY_STEP_ORDER = (
    "Resolve the release-helper commit under test",
    FIND_STEP_NAME,
    RECOVER_STEP_NAME,
    "Resume a cycle pull request an earlier cycle left open",
    LAND_STEP_NAME,
    PREP_STOP_STEP_NAME,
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
        {"id": "unreleased", "continue-on-error": "true", "run": "python3 .github/scripts/land.py unreleased"},
        {},
        (),
    ),
    (
        RECOVER_STEP_NAME,
        {
            "id": "recover",
            "if": "steps.unreleased.outputs.tag != ''",
            "continue-on-error": "true",
            "env": "",
            "run": "|",
        },
        {
            "TAG": "${{ steps.unreleased.outputs.tag }}",
            "COMMIT": "${{ steps.unreleased.outputs.commit }}",
            "HELPER": "${{ steps.helper.outputs.sha }}",
        },
        (),
    ),
    (
        PREP_STOP_STEP_NAME,
        {"if": PREP_STOP_IF, "env": "", "run": "|"},
        {
            "UNRELEASED": "${{ steps.unreleased.outcome }}",
            "RECOVER": "${{ steps.recover.outcome }}",
            "TAG": "${{ steps.unreleased.outputs.tag }}",
        },
        ('elif [[ "$RECOVER" != success ]]; then',),
    ),
    (
        ACKNOWLEDGED_STEP_NAME,
        {
            "id": "acknowledged",
            "if": "needs.prepare.outputs.recovery == 'success'",
            "continue-on-error": "true",
            "env": "",
            "run": 'python3 .github/scripts/land.py acknowledged "$COMMIT"',
        },
        {"COMMIT": "${{ needs.prepare.outputs.commit }}"},
        (),
    ),
    (
        FAIL_STEP_NAME,
        {"if": FAIL_IF_LINE.removeprefix("if: "), "env": "", "run": "|"},
        {
            "UNRELEASED": "${{ needs.prepare.outputs.lookup }}",
            "RECOVER": "${{ needs.prepare.outputs.recovery }}",
            "TAG": "${{ needs.prepare.outputs.tag }}",
        },
        ("exit 1",),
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
    def _step_keys(step_block):
        """Return only keys declared at the eight-space step level."""
        keys = {}
        for line in step_block.splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if len(line) - len(line.lstrip()) != 8 or ":" not in line:
                continue
            key, value = line.strip().split(":", 1)
            keys[key.strip()] = value.strip()
        return keys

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

    @classmethod
    def _recovery_step_errors(cls, content, by_name):
        """Compare step keys, whole env mappings, and required script lines."""
        errors = []
        for name, expected_keys, expected_env, expected_run in RECOVERY_EXACT_LINES:
            block = by_name[name]
            keys = cls._step_keys(block)
            if keys != expected_keys:
                errors.append(f"{name}: step keys {keys} != {expected_keys}")
            env = cls._step_env(block)
            if env != expected_env:
                errors.append(f"{name}: env {env} != {expected_env}")
            if expected_run:
                try:
                    run_lines = {line.strip() for line in extract_step_run(content, name).splitlines()}
                except AssertionError:
                    errors.append(f"{name}: run script missing")
                    continue
                for expected in expected_run:
                    if expected not in run_lines:
                        errors.append(f"{name}: missing run line {expected}")
        return errors

    @staticmethod
    def _misplaced_tolerance(steps):
        """Name steps that carry continue-on-error anywhere but at the step level or in a comment."""
        errors = []
        for name, block in steps:
            for line in block.splitlines():
                if "continue-on-error" not in line or line.lstrip().startswith("#"):
                    continue
                if not line.startswith("        continue-on-error: "):
                    errors.append(f"{name}: misplaced continue-on-error text")
        return errors

    @classmethod
    def _validate_cycle_recovery(cls, content):
        """Return policy violations for cycle.yml unreleased, recover, acknowledged, and final steps."""
        steps = cls._cycle_steps(content)
        names = [name for name, _ in steps]
        by_name = dict(steps)
        if not all(name in by_name for name in RECOVERY_STEP_ORDER):
            return ["missing expected cycle step"]
        errors = cls._recovery_step_errors(content, by_name)
        continue_steps = [name for name, block in steps if "continue-on-error" in cls._step_keys(block)]
        if continue_steps != [FIND_STEP_NAME, RECOVER_STEP_NAME, ACKNOWLEDGED_STEP_NAME]:
            errors.append(f"unexpected continue-on-error steps: {continue_steps}")
        errors += cls._misplaced_tolerance(steps)
        indices = [names.index(name) for name in RECOVERY_STEP_ORDER]
        if indices != sorted(indices):
            errors.append("cycle steps out of order")
        if names.index(PREP_STOP_STEP_NAME) != names.index(LAND_STEP_NAME) + 1:
            errors.append("preparation failure step must immediately follow the cycle change")
        prepare, _ = content.split("\n  cycle:\n")
        if cls._cycle_steps(prepare)[-1][0] != PREP_STOP_STEP_NAME:
            errors.append("preparation failure step must be last in prepare")
        if names[-2:] != [ACKNOWLEDGED_STEP_NAME, FAIL_STEP_NAME]:
            errors.append("acknowledged and failure steps must be the final two steps in order")
        return errors

    def test_cycle_recovery_steps_and_planted_negatives(self):
        """Verify continue-on-error, conditions, and step placement, and reject planted mutations."""
        cycle = (ROOT / ".github" / "workflows" / "cycle.yml").read_text(encoding="utf-8")
        self.assertEqual(self._validate_cycle_recovery(cycle), [])
        by_name = dict(self._cycle_steps(cycle))
        for step_name in (FIND_STEP_NAME, RECOVER_STEP_NAME, ACKNOWLEDGED_STEP_NAME):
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
            (FIND_STEP_NAME, "Resume a cycle pull request an earlier cycle left open"),
            ("Mark the merged release PR tagged with the reusable workflow", ACKNOWLEDGED_STEP_NAME),
            (catalog_name, ACKNOWLEDGED_STEP_NAME),
            (ACKNOWLEDGED_STEP_NAME, FAIL_STEP_NAME),
        ):
            swapped = cycle.replace(by_name[first], "PLACEHOLDER", 1)
            swapped = swapped.replace(by_name[second], by_name[first], 1)
            swapped = swapped.replace("PLACEHOLDER", by_name[second], 1)
            self.assertNotEqual(self._validate_cycle_recovery(swapped), [])

    def test_cycle_recovery_rejects_misplaced_step_keys(self):
        """Reject tolerant and conditional keys moved into a step's environment."""
        cycle = (ROOT / ".github" / "workflows" / "cycle.yml").read_text(encoding="utf-8")
        by_name = dict(self._cycle_steps(cycle))
        for name in (FIND_STEP_NAME, RECOVER_STEP_NAME, ACKNOWLEDGED_STEP_NAME):
            with self.subTest(name=name, key="continue-on-error"):
                block = by_name[name].replace("        continue-on-error: true\n", "", 1)
                if name == FIND_STEP_NAME:
                    block = block.replace(
                        "        run: ", "        env:\n          continue-on-error: true\n        run: ", 1
                    )
                else:
                    block = block.replace("        env:\n", "        env:\n          continue-on-error: true\n", 1)
                mutated = cycle.replace(by_name[name], block, 1)
                self.assertNotEqual(mutated, cycle)
                self.assertNotEqual(self._validate_cycle_recovery(mutated), [])
        for name in (RECOVER_STEP_NAME, ACKNOWLEDGED_STEP_NAME):
            with self.subTest(name=name, key="if"):
                condition = self._step_keys(by_name[name])["if"]
                block = by_name[name].replace(f"        if: {condition}\n", "", 1)
                block = block.replace("        env:\n", f"        env:\n          if: {condition}\n", 1)
                mutated = cycle.replace(by_name[name], block, 1)
                self.assertNotEqual(mutated, cycle)
                self.assertNotEqual(self._validate_cycle_recovery(mutated), [])
        with self.subTest(name=RECOVER_STEP_NAME, key="quoted script text"):
            target = "        run: |\n          .github/scripts/dispatch-run.sh prepare-release.yml"
            replacement = '        run: |\n          echo "# continue-on-error: true"\n'
            replacement += "          .github/scripts/dispatch-run.sh prepare-release.yml"
            mutated = cycle.replace(target, replacement, 1)
            self.assertNotEqual(mutated, cycle)
            self.assertNotEqual(self._validate_cycle_recovery(mutated), [])

    def test_cycle_preparation_failure_condition_mutations(self):
        """Reject weakened preparation diagnostics or a diagnostic moved to cycle."""
        cycle = (ROOT / ".github" / "workflows" / "cycle.yml").read_text(encoding="utf-8")
        prepare, cycle_job = cycle.split("\n  cycle:\n")
        block = dict(self._cycle_steps(prepare))[PREP_STOP_STEP_NAME]
        mutations = (
            ("failure() || cancelled()", "failure()"),
            ("failure() || cancelled()", "always()"),
            (" || steps.unreleased.outputs.tag != ''", ""),
            ("steps.unreleased.outcome == 'failure' || ", ""),
        )
        for target, replacement in mutations:
            with self.subTest(target=target, replacement=replacement):
                mutated = cycle.replace(block, block.replace(target, replacement, 1), 1)
                self.assertNotEqual(mutated, cycle)
                self.assertNotEqual(self._validate_cycle_recovery(mutated), [])
        moved = prepare.replace(block, "", 1) + "\n  cycle:\n"
        moved += cycle_job.replace(
            "      - name: Open the release PR", block + "\n      - name: Open the release PR", 1
        )
        self.assertNotEqual(moved, cycle)
        self.assertNotEqual(self._validate_cycle_recovery(moved), [])
        inserted = cycle.replace(
            f"      - name: {PREP_STOP_STEP_NAME}",
            "      - name: Unexpected preparation step\n        run: echo unexpected\n"
            f"      - name: {PREP_STOP_STEP_NAME}",
            1,
        )
        self.assertNotEqual(inserted, cycle)
        self.assertNotEqual(self._validate_cycle_recovery(inserted), [])

    def _assert_failure_step_cases(self, cycle, step_name, cases, expected_returncode):
        """Run one workflow diagnostic and require its distinct exact error lines."""
        script = extract_step_run(cycle, step_name)
        seen_lines = []
        for env_overrides, expected_line in cases:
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
                self.assertEqual(res.returncode, expected_returncode)
                lines = [line for line in res.stdout.splitlines() if line.strip()]
                self.assertEqual(len(lines), 1)
                self.assertTrue(lines[0].startswith("::error "))
                self.assertEqual(lines[0], expected_line)
                if env_overrides["TAG"]:
                    self.assertIn("v1.2.3", lines[0])
                else:
                    self.assertNotIn("v1.2.3", lines[0])
                seen_lines.append(lines[0])
        self.assertEqual(len(set(seen_lines)), 3)

    @unittest.skipUnless(BASH, "bash is not on PATH; shell scripts require bash")
    def test_cycle_final_failure_step_cases(self):
        """Execute the cycle failure step across lookup, recovery, and acknowledgement failures."""
        cycle = (ROOT / ".github" / "workflows" / "cycle.yml").read_text(encoding="utf-8")
        cases = (
            ({"UNRELEASED": "failure", "RECOVER": "skipped", "TAG": ""}, LOOKUP_ERROR),
            ({"UNRELEASED": "success", "RECOVER": "failure", "TAG": "v1.2.3"}, RECOVERY_ERROR),
            ({"UNRELEASED": "success", "RECOVER": "success", "TAG": "v1.2.3"}, FINAL_ACK_ERROR),
        )
        self._assert_failure_step_cases(cycle, FAIL_STEP_NAME, cases, 1)

    @unittest.skipUnless(BASH, "bash is not on PATH; shell scripts require bash")
    def test_cycle_preparation_failure_step_cases(self):
        """Execute the preparation diagnostic across lookup, recovery, and later failures."""
        cycle = (ROOT / ".github" / "workflows" / "cycle.yml").read_text(encoding="utf-8")
        cases = (
            ({"UNRELEASED": "failure", "RECOVER": "skipped", "TAG": ""}, LOOKUP_ERROR),
            ({"UNRELEASED": "success", "RECOVER": "failure", "TAG": "v1.2.3"}, RECOVERY_ERROR),
            ({"UNRELEASED": "success", "RECOVER": "success", "TAG": "v1.2.3"}, PREP_ACK_ERROR),
        )
        self._assert_failure_step_cases(cycle, PREP_STOP_STEP_NAME, cases, 0)


if __name__ == "__main__":
    unittest.main()
