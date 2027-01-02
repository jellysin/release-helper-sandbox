"""Unit tests for .github/scripts/land.py."""

import base64
import importlib.util
import json
import os
import re
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

# land.py reads GITHUB_REPOSITORY at import; set os.environ before import
os.environ.setdefault("GITHUB_REPOSITORY", "jellysin/release-helper-sandbox")
os.environ.setdefault("CYCLE_STARTED", "2026-10-23T00:00:00Z")

# Load land.py via importlib from path
SCRIPT_PATH = Path(__file__).resolve().parent.parent / ".github" / "scripts" / "land.py"
spec = importlib.util.spec_from_file_location("land", SCRIPT_PATH)
land = importlib.util.module_from_spec(spec)
sys.modules["land"] = land
spec.loader.exec_module(land)


class TestCiState(unittest.TestCase):
    def test_run_completed_success(self):
        run = {"status": "completed", "conclusion": "success"}
        self.assertEqual(land.ci_state(run, []), "success")

    def test_run_completed_failure(self):
        run = {"status": "completed", "conclusion": "failure"}
        result = land.ci_state(run, [])
        self.assertNotEqual(result, "success")
        self.assertNotEqual(result, "pending")
        self.assertIn("failure", result)

    def test_run_in_progress_all_jobs_success(self):
        run = {"status": "in_progress", "conclusion": None}
        jobs = [
            {"name": "build", "status": "completed", "conclusion": "success"},
            {"name": "test", "status": "completed", "conclusion": "success"},
        ]
        self.assertEqual(land.ci_state(run, jobs), "success")

    def test_run_in_progress_one_job_failure(self):
        run = {"status": "in_progress", "conclusion": None}
        jobs = [
            {"name": "build", "status": "completed", "conclusion": "success"},
            {"name": "lint", "status": "completed", "conclusion": "failure"},
        ]
        result = land.ci_state(run, jobs)
        self.assertNotEqual(result, "success")
        self.assertNotEqual(result, "pending")
        self.assertIn("lint", result)

    def test_run_in_progress_one_job_in_progress(self):
        run = {"status": "in_progress", "conclusion": None}
        jobs = [
            {"name": "build", "status": "completed", "conclusion": "success"},
            {"name": "lint", "status": "in_progress", "conclusion": None},
        ]
        self.assertEqual(land.ci_state(run, jobs), "pending")

    def test_run_in_progress_no_jobs(self):
        run = {"status": "in_progress", "conclusion": None}
        self.assertEqual(land.ci_state(run, []), "pending")

    def test_skipped_job_counts_as_success(self):
        run = {"status": "in_progress", "conclusion": None}
        jobs = [
            {"name": "optional", "status": "completed", "conclusion": "skipped"},
        ]
        self.assertEqual(land.ci_state(run, jobs), "success")

    def test_neutral_job_counts_as_success(self):
        run = {"status": "in_progress", "conclusion": None}
        jobs = [
            {"name": "neutral_job", "status": "completed", "conclusion": "neutral"},
        ]
        self.assertEqual(land.ci_state(run, jobs), "success")

    def test_action_required_run(self):
        run = {"status": "completed", "conclusion": "action_required"}
        self.assertEqual(land.ci_state(run, []), "action_required")

        run_waiting = {"status": "action_required", "conclusion": "action_required"}
        self.assertEqual(land.ci_state(run_waiting, []), "action_required")

        run_queued = {"status": "queued", "conclusion": None}
        self.assertEqual(land.ci_state(run_queued, []), "pending")

    def test_refuse_100_jobs_as_failure(self):
        run = {"status": "in_progress", "conclusion": None}
        jobs = [{"name": f"job{i}", "status": "completed", "conclusion": "success"} for i in range(100)]
        result = land.ci_state(run, jobs)
        self.assertNotEqual(result, "success")
        self.assertNotEqual(result, "pending")


class TestRunJobs(unittest.TestCase):
    def test_returns_jobs_of_one_page(self):
        page = {"total_count": 2, "jobs": [{"name": "CI"}, {"name": "governance"}]}
        with unittest.mock.patch.object(land, "api", return_value=page):
            self.assertEqual([job["name"] for job in land.run_jobs(1)], ["CI", "governance"])

    def test_refuses_more_than_one_page(self):
        page = {"total_count": 100, "jobs": [{"name": "CI"}] * 100}
        with unittest.mock.patch.object(land, "api", return_value=page):
            with self.assertRaises(SystemExit):
                land.run_jobs(1)


class TestResumeRegex(unittest.TestCase):
    def test_accepts_valid_cycle_change(self):
        match = land.LEFTOVER.match("cycle/123-change")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), "123")

    def test_refuses_cycle_catalog(self):
        self.assertIsNone(land.LEFTOVER.match("cycle/123-catalog"))

    def test_refuses_cycle_abc_change(self):
        self.assertIsNone(land.LEFTOVER.match("cycle/abc-change"))

    def test_refuses_release_please(self):
        self.assertIsNone(land.LEFTOVER.match("release-please--branches--main"))


class TestSignedCommit(unittest.TestCase):
    def test_signed_commit_calls_create_commit_on_branch(self):
        commit_res = json.dumps({"data": {"createCommitOnBranch": {"commit": {"oid": "commit123"}}}})
        with unittest.mock.patch.object(land, "gh", return_value=commit_res) as mock_gh:
            oid = land.signed_commit("test-branch", "base123", "feat: test", {"version.txt": b"1.0.0"})
            self.assertEqual(oid, "commit123")
            mock_gh.assert_called_once()
            args, kwargs = mock_gh.call_args
            self.assertEqual(args, ("api", "graphql", "--input", "-"))
            payload = json.loads(kwargs["data"].decode("utf-8"))
            self.assertEqual(payload["variables"]["input"]["branch"]["branchName"], "test-branch")
            self.assertEqual(payload["variables"]["input"]["expectedHeadOid"], "base123")
            self.assertEqual(
                payload["variables"]["input"]["fileChanges"]["additions"],
                [{"path": "version.txt", "contents": base64.b64encode(b"1.0.0").decode()}],
            )


def make_candidate_pr(number=162, ref="cycle/123-change", title="fix: cycle test", sha="oldsha"):
    """Construct a mock pull request dictionary for cycle candidate tests."""
    return {
        "number": number,
        "title": title,
        "user": {"login": land.BOT},
        "head": {"ref": ref, "sha": sha, "repo": {"full_name": land.REPO}},
    }


class TestResumeRebuild(unittest.TestCase):
    def assert_rebuilt(self, patch_called, created_commits, content_bytes):
        """Assert the branch was reset to main and the change re-committed on it once."""
        self.assertEqual(len(patch_called), 1)
        self.assertEqual(
            patch_called[0],
            (
                f"repos/{land.REPO}/git/refs/heads/cycle/123-change",
                ("--method", "PATCH", "-f", "sha=mainsha123456789012", "-F", "force=true"),
            ),
        )
        self.assertEqual(len(created_commits), 1)
        inp = created_commits[0]["variables"]["input"]
        self.assertEqual(inp["branch"]["branchName"], "cycle/123-change")
        self.assertEqual(inp["expectedHeadOid"], "mainsha123456789012")
        self.assertEqual(inp["message"]["headline"], "fix: cycle test")
        self.assertEqual(
            inp["fileChanges"]["additions"],
            [{"path": "version.txt", "contents": base64.b64encode(content_bytes).decode()}],
        )

    def test_resume_behind_pr_rebuilds_branch(self):
        """Verify resuming a BEHIND pull request resets the branch and recommits changes."""
        pr = make_candidate_pr()
        run = {
            "path": ".github/workflows/cycle.yml",
            "repository": {"full_name": land.REPO},
            "created_at": "2026-10-23T00:00:00Z",
        }
        view = {"mergeStateStatus": "BEHIND", "headRefOid": "headsha123"}
        files = [{"filename": "version.txt", "status": "modified"}]
        content_bytes = b"2.0.0\n"
        content_obj = {"encoding": "base64", "content": base64.b64encode(content_bytes).decode()}
        main_ref = {"object": {"sha": "mainsha123456789012"}}
        graphql_resp = json.dumps({"data": {"createCommitOnBranch": {"commit": {"oid": "new_commit_sha"}}}})
        patch_called, created_commits = [], []

        def fake_api(path, *args):
            responses = {
                f"repos/{land.REPO}/pulls?state=open&per_page=100": [pr],
                f"repos/{land.REPO}/actions/runs/123": run,
                f"repos/{land.REPO}/pulls/162/files?per_page=100": files,
                f"repos/{land.REPO}/contents/version.txt?ref=headsha123": content_obj,
                f"repos/{land.REPO}/git/ref/heads/main": main_ref,
            }
            if path in responses:
                return responses[path]
            if path == f"repos/{land.REPO}/git/refs/heads/cycle/123-change":
                patch_called.append((path, args))
                return {}
            raise AssertionError(f"unexpected api call: {path} {args}")

        def fake_gh(*args, data=None):
            if args[:3] == ("pr", "view", "162"):
                return json.dumps(view)
            if args[:2] == ("api", "graphql"):
                created_commits.append(json.loads(data.decode("utf-8")))
                return graphql_resp
            raise AssertionError(f"unexpected gh call: {args}")

        with (
            unittest.mock.patch.object(land, "api", side_effect=fake_api),
            unittest.mock.patch.object(land, "gh", side_effect=fake_gh),
            unittest.mock.patch.object(land, "pull_request_runs", return_value=[]),
            unittest.mock.patch.object(land, "approve_and_wait") as mock_approve,
            unittest.mock.patch.object(land, "merge_when_clean") as mock_merge,
        ):
            land.resume()

            self.assert_rebuilt(patch_called, created_commits, content_bytes)
            mock_approve.assert_called_once_with(162, started="2026-10-23T00:00:00Z", sha="new_commit_sha")
            mock_merge.assert_called_once_with(162)

    def test_file_outside_allowed_raises_system_exit(self):
        pr = {
            "number": 162,
            "title": "fix: cycle test",
            "head": {"ref": "cycle/123-change", "sha": "headsha"},
        }
        files = [{"filename": "unauthorized.txt", "status": "modified"}]
        content_obj = {"encoding": "base64", "content": base64.b64encode(b"hello").decode()}
        main_ref = {"object": {"sha": "mainsha"}}

        def fake_api(path, *args):
            if "files" in path:
                return files
            if "contents" in path:
                return content_obj
            if "git/ref/heads/main" in path:
                return main_ref
            return {}

        with (
            unittest.mock.patch.object(land, "api", side_effect=fake_api) as mock_api,
            unittest.mock.patch.object(
                land, "gh", return_value=json.dumps({"data": {"createCommitOnBranch": {"commit": {"oid": "newsha"}}}})
            ),
        ):
            with self.assertRaises(SystemExit):
                land.rebuild(pr, "headsha")
            patch_calls = [
                c for c in mock_api.call_args_list if len(c.args) > 1 and "--method" in c.args and "PATCH" in c.args
            ]
            self.assertEqual(patch_calls, [])

    def test_status_removed_raises_system_exit(self):
        pr = {
            "number": 162,
            "title": "fix: cycle test",
            "head": {"ref": "cycle/123-change", "sha": "headsha"},
        }
        files = [{"filename": "version.txt", "status": "removed"}]
        with unittest.mock.patch.object(land, "api", return_value=files):
            with self.assertRaises(SystemExit):
                land.rebuild(pr, "headsha")

    def test_clean_or_blocked_pr_with_both_runs_no_rebuild(self):
        """Verify resume leaves a CLEAN or BLOCKED PR whose head has both runs unrebuilt."""
        pr = {
            "number": 162,
            "title": "fix: cycle test",
            "user": {"login": land.BOT},
            "head": {
                "ref": "cycle/123-change",
                "sha": "old_head_sha",
                "repo": {"full_name": land.REPO},
            },
        }
        run = {
            "path": ".github/workflows/cycle.yml",
            "repository": {"full_name": land.REPO},
            "created_at": "2026-10-23T00:00:00Z",
        }
        view = {"mergeStateStatus": "CLEAN", "headRefOid": "headsha123"}

        def fake_api(path, *args):
            if path == f"repos/{land.REPO}/pulls?state=open&per_page=100":
                return [pr]
            if path == f"repos/{land.REPO}/actions/runs/123":
                return run
            raise AssertionError(f"unexpected api call during CLEAN PR resume: {path} {args}")

        def fake_gh(*args, data=None):
            if args[:3] == ("pr", "view", "162"):
                return json.dumps(view)
            raise AssertionError(f"unexpected gh call during CLEAN PR resume: {args}")

        with (
            unittest.mock.patch.object(land, "api", side_effect=fake_api),
            unittest.mock.patch.object(land, "gh", side_effect=fake_gh),
            unittest.mock.patch.object(
                land, "pull_request_runs", return_value=[{"path": p} for p in land.PR_WORKFLOWS]
            ),
            unittest.mock.patch.object(land, "rebuild") as mock_rebuild,
            unittest.mock.patch.object(land, "approve_and_wait") as mock_approve,
            unittest.mock.patch.object(land, "merge_when_clean") as mock_merge,
        ):
            for state in ("CLEAN", "BLOCKED"):
                with self.subTest(state=state):
                    view["mergeStateStatus"] = state
                    mock_approve.reset_mock()
                    mock_merge.reset_mock()
                    land.resume()
                    mock_rebuild.assert_not_called()
                    mock_approve.assert_called_once_with(162, started="2026-10-23T00:00:00Z", sha=None)
                    mock_merge.assert_called_once_with(162)

    def test_blocked_pr_missing_codeql_rebuilds_once(self):
        """Verify resume rebuilds a BLOCKED PR whose head lacks a CodeQL run, once, and names it."""
        pr = make_candidate_pr()
        run = {
            "path": ".github/workflows/cycle.yml",
            "repository": {"full_name": land.REPO},
            "created_at": "2026-10-23T00:00:00Z",
        }
        view = {"mergeStateStatus": "BLOCKED", "headRefOid": "headsha123"}
        with (
            unittest.mock.patch.object(land, "api", side_effect=[[pr], run]),
            unittest.mock.patch.object(land, "gh", return_value=json.dumps(view)),
            unittest.mock.patch.object(
                land, "pull_request_runs", return_value=[{"path": land.PR_WORKFLOWS[0]}]
            ) as runs,
            unittest.mock.patch.object(land, "rebuild", return_value="rebuiltsha") as rebuild,
            unittest.mock.patch.object(land, "approve_and_wait") as approve,
            unittest.mock.patch.object(land, "merge_when_clean") as merge,
            unittest.mock.patch("builtins.print") as output,
        ):
            land.resume()
        runs.assert_called_once_with("headsha123")
        rebuild.assert_called_once_with(pr, "headsha123")
        approve.assert_called_once_with(162, started="2026-10-23T00:00:00Z", sha="rebuiltsha")
        merge.assert_called_once_with(162)
        messages = [call.args[0] for call in output.call_args_list]
        self.assertTrue(any("PR #162" in msg and "codeql.yml" in msg and "headsha123" in msg for msg in messages))

    def test_rebuild_returns_signed_commit_oid(self):
        pr = make_candidate_pr(title="feat: rebuild test")
        files = [{"filename": "version.txt", "status": "modified"}]
        content_obj = {"encoding": "base64", "content": base64.b64encode(b"1.0.1").decode()}
        main_ref = {"object": {"sha": "main_head_sha"}}

        def fake_api(path, *args):
            if "pulls/162/files" in path:
                return files
            if "contents/version.txt" in path:
                return content_obj
            if "git/ref/heads/main" in path:
                return main_ref
            if "git/refs/heads/cycle/123-change" in path:
                return {}
            raise AssertionError(f"unexpected api call: {path}")

        with (
            unittest.mock.patch.object(land, "api", side_effect=fake_api),
            unittest.mock.patch.object(land, "signed_commit", return_value="rebuilt_commit_oid") as mock_commit,
        ):
            result = land.rebuild(pr, "old_head_sha")
            self.assertEqual(result, "rebuilt_commit_oid")
            mock_commit.assert_called_once()

    def test_approve_and_wait_with_lagging_sha_uses_new_sha(self):
        """Verify approve_and_wait polls until the PR head matches the rebuilt SHA."""
        stale_pr = {"number": 162, "head": {"sha": "stalesha"}}
        new_pr = {"number": 162, "head": {"sha": "newsha"}}
        pull_responses = [stale_pr, new_pr]

        def fake_api(path, *args):
            """Return staged pull request responses for the requested path."""
            if path == f"repos/{land.REPO}/pulls/162":
                return pull_responses.pop(0)
            raise AssertionError(f"unexpected api call: {path}")

        run_ci = {
            "id": 42,
            "path": ".github/workflows/ci.yml",
            "status": "in_progress",
            "conclusion": "action_required",
            "html_url": "http://run/42",
        }
        run_codeql = {
            "id": 43,
            "path": ".github/workflows/codeql.yml",
            "status": "in_progress",
            "conclusion": "action_required",
            "html_url": "http://run/43",
        }
        jobs = [{"name": "test", "status": "completed", "conclusion": "success"}]

        with (
            unittest.mock.patch.object(land, "api", side_effect=fake_api),
            unittest.mock.patch.object(land.time, "sleep") as mock_sleep,
            unittest.mock.patch.object(land, "gh") as mock_gh,
            unittest.mock.patch.object(land, "refusal", return_value=None) as mock_refusal,
            unittest.mock.patch.object(land, "pull_request_runs", return_value=[run_ci, run_codeql]) as mock_runs,
            unittest.mock.patch.object(land, "run_jobs", return_value=jobs),
        ):
            land.approve_and_wait(162, started="2026-10-23T00:00:00Z", sha="newsha")

            mock_sleep.assert_called_with(land.PAUSE)
            mock_refusal.assert_called_once_with(new_pr, "2026-10-23T00:00:00Z")
            mock_runs.assert_called_with("newsha")
            for c in mock_runs.call_args_list:
                self.assertEqual(c[0][0], "newsha")
            mock_gh.assert_has_calls(
                [
                    unittest.mock.call("api", "--method", "POST", f"repos/{land.REPO}/actions/runs/42/approve"),
                    unittest.mock.call("api", "--method", "POST", f"repos/{land.REPO}/actions/runs/43/approve"),
                ],
                any_order=True,
            )
            self.assertEqual(mock_gh.call_count, 2)

    def test_approve_and_wait_sha_never_appears_raises_system_exit(self):
        """Verify approve_and_wait exits when the expected head SHA does not appear."""
        stale_pr = {"number": 162, "head": {"sha": "stalesha"}}
        with (
            unittest.mock.patch.object(land, "POLLS", 3),
            unittest.mock.patch.object(land, "api", return_value=stale_pr) as mock_api,
            unittest.mock.patch.object(land.time, "sleep") as mock_sleep,
        ):
            with self.assertRaises(SystemExit) as ctx:
                land.approve_and_wait(162, started="2026-10-23T00:00:00Z", sha="newsha")
            self.assertIn("PR #162: head is stalesha, not the rebuilt newsha", str(ctx.exception))
            self.assertEqual(mock_api.call_count, 3)
            self.assertEqual(mock_sleep.call_count, 3)

    def _wait(self, run_states):
        """Execute approve_and_wait with mocked runs yielding the provided sequence of states."""
        pr = {"number": 7, "head": {"sha": "abc"}}
        runs = [
            [
                dict(state, id=9, path=".github/workflows/ci.yml", html_url="http://run/9"),
                dict(state, id=10, path=".github/workflows/codeql.yml", html_url="http://run/10"),
            ]
            for state in run_states
        ]
        with (
            unittest.mock.patch.object(land, "POLLS", 3),
            unittest.mock.patch.object(land, "RUN_POLLS", 3),
            unittest.mock.patch.object(land, "api", return_value=pr),
            unittest.mock.patch.object(land.time, "sleep"),
            unittest.mock.patch.object(land, "gh"),
            unittest.mock.patch.object(land, "refusal", return_value=None),
            unittest.mock.patch.object(land, "pull_request_runs", side_effect=runs),
            unittest.mock.patch.object(land, "run_jobs", return_value=[]),
        ):
            land.approve_and_wait(7, started="2026-10-23T00:00:00Z")

    def test_approval_that_never_takes_names_action_required(self):
        """Verify failure message identifies action_required when CI approval fails to clear."""
        waiting = {"status": "completed", "conclusion": "action_required"}
        with self.assertRaises(SystemExit) as ctx:
            self._wait([waiting] * 4)
        self.assertIn("PR #7: CI on abc still action_required, approval did not take", str(ctx.exception))

    def test_approval_lag_then_success(self):
        """Verify approve_and_wait tolerates transient action_required state before success."""
        waiting = {"status": "completed", "conclusion": "action_required"}
        done = {"status": "completed", "conclusion": "success"}
        self._wait([waiting, waiting, done])


class TestWaitForRun(unittest.TestCase):
    def test_wait_for_run_empty_poll_then_success(self):
        """Verify wait_for_run handles an initial empty poll before succeeding."""
        run_ci = {
            "id": 42,
            "path": ".github/workflows/ci.yml",
            "status": "completed",
            "conclusion": "success",
            "html_url": "http://run/42",
        }
        run_codeql = {
            "id": 43,
            "path": ".github/workflows/codeql.yml",
            "status": "completed",
            "conclusion": "success",
            "html_url": "http://run/43",
        }
        jobs = [{"name": "CI", "status": "completed", "conclusion": "success"}]
        with (
            unittest.mock.patch.object(land, "pull_request_runs", side_effect=[[], [run_ci, run_codeql]]) as mock_runs,
            unittest.mock.patch.object(land, "run_jobs", return_value=jobs) as mock_jobs,
            unittest.mock.patch.object(land.time, "sleep") as mock_sleep,
            unittest.mock.patch("builtins.print") as mock_print,
        ):
            land.wait_for_run(7, "abc")
            self.assertEqual(mock_runs.call_count, 2)
            self.assertEqual(mock_jobs.call_count, 2)
            mock_jobs.assert_has_calls([unittest.mock.call(42), unittest.mock.call(43)])
            mock_sleep.assert_called_once_with(land.PAUSE)
            self.assertEqual(mock_print.call_count, 2)
            self.assertIn("CI success", mock_print.call_args_list[0][0][0])
            self.assertIn("CI success", mock_print.call_args_list[1][0][0])

    def test_wait_for_run_all_empty_raises_system_exit(self):
        """Verify wait_for_run exits if workflow runs never appear before timeout."""
        with (
            unittest.mock.patch.object(land, "RUN_POLLS", 3),
            unittest.mock.patch.object(land, "pull_request_runs", return_value=[]),
            unittest.mock.patch.object(land.time, "sleep") as mock_sleep,
        ):
            with self.assertRaises(SystemExit) as ctx:
                land.wait_for_run(7, "abc")
            self.assertIn("PR #7: CI on abc did not finish in time", str(ctx.exception))
            self.assertEqual(mock_sleep.call_count, 3)

    def test_wait_for_run_ci_success_codeql_pending_then_success(self):
        """Verify wait_for_run succeeds when CodeQL transitions from pending to success."""
        run_ci = {
            "id": 1,
            "path": ".github/workflows/ci.yml",
            "status": "completed",
            "conclusion": "success",
            "html_url": "http://run/1",
        }
        run_codeql_pending = {
            "id": 2,
            "path": ".github/workflows/codeql.yml",
            "status": "in_progress",
            "conclusion": None,
            "html_url": "http://run/2",
        }
        run_codeql_success = {
            "id": 2,
            "path": ".github/workflows/codeql.yml",
            "status": "completed",
            "conclusion": "success",
            "html_url": "http://run/2",
        }
        runs_poll1 = [run_ci, run_codeql_pending]
        runs_poll2 = [run_ci, run_codeql_success]
        with (
            unittest.mock.patch.object(land, "pull_request_runs", side_effect=[runs_poll1, runs_poll2]) as mock_runs,
            unittest.mock.patch.object(land, "run_jobs", return_value=[]),
            unittest.mock.patch.object(land.time, "sleep") as mock_sleep,
            unittest.mock.patch("builtins.print") as mock_print,
        ):
            land.wait_for_run(7, "abc")
            self.assertEqual(mock_runs.call_count, 2)
            mock_sleep.assert_called_once_with(land.PAUSE)
            self.assertEqual(mock_print.call_count, 2)
            self.assertIn("CI success", mock_print.call_args_list[0][0][0])
            self.assertIn("CI success", mock_print.call_args_list[1][0][0])

    def test_wait_for_run_ci_success_codeql_missing_raises_system_exit(self):
        """Verify wait_for_run exits when a required workflow run never appears."""
        run_ci = {
            "id": 1,
            "path": ".github/workflows/ci.yml",
            "status": "completed",
            "conclusion": "success",
            "html_url": "http://run/1",
        }
        with (
            unittest.mock.patch.object(land, "RUN_POLLS", 2),
            unittest.mock.patch.object(land, "pull_request_runs", return_value=[run_ci]),
            unittest.mock.patch.object(land, "run_jobs", return_value=[]),
            unittest.mock.patch.object(land.time, "sleep"),
        ):
            with self.assertRaises(SystemExit) as ctx:
                land.wait_for_run(7, "abc")
            self.assertIn("PR #7: CI on abc did not finish in time", str(ctx.exception))
            self.assertIn(".github/workflows/codeql.yml", str(ctx.exception))

    def test_wait_for_run_codeql_failure_raises_system_exit(self):
        """Verify wait_for_run exits when a required workflow run fails."""
        run_ci = {
            "id": 1,
            "path": ".github/workflows/ci.yml",
            "status": "completed",
            "conclusion": "success",
            "html_url": "http://run/1",
        }
        run_codeql_fail = {
            "id": 2,
            "path": ".github/workflows/codeql.yml",
            "status": "completed",
            "conclusion": "failure",
            "html_url": "http://run/2",
        }
        with (
            unittest.mock.patch.object(land, "pull_request_runs", return_value=[run_ci, run_codeql_fail]),
            unittest.mock.patch.object(land, "run_jobs", return_value=[]),
        ):
            with self.assertRaises(SystemExit) as ctx:
                land.wait_for_run(7, "abc")
            self.assertIn("http://run/2", str(ctx.exception))

    def test_wait_for_run_approves_later_action_required_run_exactly_once(self):
        """Verify a run turning action_required on a later poll is approved exactly once."""
        run_ci_ok = {
            "id": 10,
            "path": ".github/workflows/ci.yml",
            "status": "completed",
            "conclusion": "success",
            "html_url": "http://run/10",
        }
        run_codeql_pending = {
            "id": 20,
            "path": ".github/workflows/codeql.yml",
            "status": "in_progress",
            "conclusion": None,
            "html_url": "http://run/20",
        }
        run_codeql_action_req = {
            "id": 20,
            "path": ".github/workflows/codeql.yml",
            "status": "in_progress",
            "conclusion": "action_required",
            "html_url": "http://run/20",
        }
        run_codeql_success = {
            "id": 20,
            "path": ".github/workflows/codeql.yml",
            "status": "completed",
            "conclusion": "success",
            "html_url": "http://run/20",
        }
        poll1 = [run_ci_ok, run_codeql_pending]
        poll2 = [run_ci_ok, run_codeql_action_req]
        poll3 = [run_ci_ok, run_codeql_success]
        with (
            unittest.mock.patch.object(land, "RUN_POLLS", 5),
            unittest.mock.patch.object(land, "pull_request_runs", side_effect=[poll1, poll2, poll3]),
            unittest.mock.patch.object(land, "run_jobs", return_value=[]),
            unittest.mock.patch.object(land.time, "sleep"),
            unittest.mock.patch.object(land, "gh") as mock_gh,
        ):
            land.wait_for_run(7, "abc")
            mock_gh.assert_called_once_with("api", "--method", "POST", f"repos/{land.REPO}/actions/runs/20/approve")

    def test_wait_for_run_stuck_action_required_approves_once_and_raises_timeout(self):
        """Verify a run staying action_required is approved only once before timeout."""
        run_ci = {
            "id": 10,
            "path": ".github/workflows/ci.yml",
            "status": "completed",
            "conclusion": "success",
            "html_url": "http://run/10",
        }
        run_codeql_stuck = {
            "id": 20,
            "path": ".github/workflows/codeql.yml",
            "status": "in_progress",
            "conclusion": "action_required",
            "html_url": "http://run/20",
        }
        with (
            unittest.mock.patch.object(land, "RUN_POLLS", 3),
            unittest.mock.patch.object(land, "pull_request_runs", return_value=[run_ci, run_codeql_stuck]),
            unittest.mock.patch.object(land, "run_jobs", return_value=[]),
            unittest.mock.patch.object(land.time, "sleep") as mock_sleep,
            unittest.mock.patch.object(land, "gh") as mock_gh,
        ):
            with self.assertRaises(SystemExit) as ctx:
                land.wait_for_run(7, "abc")
            self.assertIn("still action_required", str(ctx.exception))
            self.assertIn("approval did not take", str(ctx.exception))
            mock_gh.assert_called_once_with("api", "--method", "POST", f"repos/{land.REPO}/actions/runs/20/approve")
            self.assertEqual(mock_sleep.call_count, 3)

    def test_wait_for_run_uses_run_polls(self):
        """Verify wait_for_run bounds iterations using RUN_POLLS rather than POLLS."""
        run_ci = {
            "id": 10,
            "path": ".github/workflows/ci.yml",
            "status": "in_progress",
            "conclusion": None,
            "html_url": "http://run/10",
        }
        with (
            unittest.mock.patch.object(land, "POLLS", 50),
            unittest.mock.patch.object(land, "RUN_POLLS", 3),
            unittest.mock.patch.object(land, "pull_request_runs", return_value=[run_ci]) as mock_runs,
            unittest.mock.patch.object(land, "run_jobs", return_value=[]),
            unittest.mock.patch.object(land.time, "sleep") as mock_sleep,
        ):
            with self.assertRaises(SystemExit):
                land.wait_for_run(7, "abc")
            self.assertEqual(mock_runs.call_count, 3)
            self.assertEqual(mock_sleep.call_count, 3)


class TestPullRequestRuns(unittest.TestCase):
    @staticmethod
    def make_run(run_id, path=".github/workflows/ci.yml", **changes):
        """Build a pull_request run for testsha on path, with the given fields changed."""
        return {"id": run_id, "path": path, "head_sha": "testsha", "event": "pull_request", **changes}

    def test_unfiltered_workflow_endpoints_and_newest_id(self):
        """Verify one unfiltered call per workflow, in PR_WORKFLOWS order, keeping the newest id."""
        ci, codeql = land.PR_WORKFLOWS
        pages = [
            {"total_count": 3, "workflow_runs": [self.make_run(20), self.make_run(10), self.make_run(99, codeql)]},
            {
                "total_count": 3,
                "workflow_runs": [self.make_run(5, codeql), self.make_run(4, codeql), self.make_run(99)],
            },
        ]
        with unittest.mock.patch.object(land, "api", side_effect=pages) as api:
            runs = land.pull_request_runs("testsha")
        self.assertEqual(
            api.call_args_list,
            [
                unittest.mock.call(f"repos/{land.REPO}/actions/workflows/ci.yml/runs?per_page=100"),
                unittest.mock.call(f"repos/{land.REPO}/actions/workflows/codeql.yml/runs?per_page=100"),
            ],
        )
        self.assertEqual([run["id"] for run in runs], [20, 5])
        self.assertEqual([run["path"] for run in runs], list(land.PR_WORKFLOWS))

    def test_filters_foreign_head_sha(self):
        """Verify runs of another or no head_sha are dropped."""
        page = {
            "workflow_runs": [
                self.make_run(10),
                self.make_run(99, head_sha="foreign"),
                self.make_run(100, head_sha=None),
            ]
        }
        with unittest.mock.patch.object(land, "api", return_value=page):
            self.assertEqual([run["id"] for run in land.pull_request_runs("testsha")], [10])

    def test_filters_non_pull_request_events(self):
        """Verify push and schedule runs are dropped."""
        page = {
            "workflow_runs": [self.make_run(10), self.make_run(99, event="push"), self.make_run(100, event="schedule")]
        }
        with unittest.mock.patch.object(land, "api", return_value=page):
            self.assertEqual([run["id"] for run in land.pull_request_runs("testsha")], [10])

    def test_filters_foreign_path(self):
        """Verify runs of a workflow outside PR_WORKFLOWS are dropped."""
        page = {"workflow_runs": [self.make_run(10), self.make_run(99, ".github/workflows/other.yml")]}
        with unittest.mock.patch.object(land, "api", return_value=page):
            self.assertEqual([run["id"] for run in land.pull_request_runs("testsha")], [10])

    def test_missing_workflow_absent_from_result(self):
        """Verify a workflow without a matching run is absent from the result."""
        pages = [{"workflow_runs": [self.make_run(10)]}, {"workflow_runs": []}]
        with unittest.mock.patch.object(land, "api", side_effect=pages):
            self.assertEqual(land.pull_request_runs("testsha"), [self.make_run(10)])

    def test_missing_workflows_in_allow_list_order(self):
        """Verify missing_workflows lists every absent path in PR_WORKFLOWS order."""
        with unittest.mock.patch.object(land, "pull_request_runs", return_value=[]) as runs:
            self.assertEqual(land.missing_workflows("testsha"), list(land.PR_WORKFLOWS))
        runs.assert_called_once_with("testsha")

    def test_accepts_exactly_run_page(self):
        """Verify a page of exactly RUN_PAGE runs is accepted."""
        page = {"total_count": 1000, "workflow_runs": [self.make_run(i) for i in range(land.RUN_PAGE)]}
        with unittest.mock.patch.object(land, "api", return_value=page):
            self.assertEqual([run["id"] for run in land.pull_request_runs("testsha")], [land.RUN_PAGE - 1])

    def test_refuses_more_than_run_page(self):
        """Verify a page longer than RUN_PAGE is refused on either workflow."""
        page = {"total_count": 1000, "workflow_runs": [self.make_run(i) for i in range(land.RUN_PAGE + 1)]}
        for pages in ([page], [{"workflow_runs": []}, page]):
            with self.subTest(page=len(pages)), unittest.mock.patch.object(land, "api", side_effect=pages):
                with self.assertRaisesRegex(SystemExit, "more than one page"):
                    land.pull_request_runs("testsha")

    def test_pr404_unfiltered_pages_recover_both_action_required_runs(self):
        """Verify both PR #404 action_required runs come back where the filtered list held CI only."""
        sha = "0eeb7954944f1d8568e6302064c0a351c21de85f"
        ci = self.make_run(42712679106, head_sha=sha, conclusion="action_required")
        codeql = self.make_run(42712678951, land.PR_WORKFLOWS[1], head_sha=sha, conclusion="action_required")
        pages = {
            f"repos/{land.REPO}/actions/workflows/ci.yml/runs?per_page=100": {"workflow_runs": [ci]},
            f"repos/{land.REPO}/actions/workflows/codeql.yml/runs?per_page=100": {"workflow_runs": [codeql]},
            f"repos/{land.REPO}/actions/runs?event=pull_request&head_sha={sha}&per_page=20": {
                "total_count": 1,
                "workflow_runs": [ci],
            },
        }
        with unittest.mock.patch.object(land, "api", side_effect=pages.__getitem__):
            self.assertEqual(land.pull_request_runs(sha), [ci, codeql])


class TestApproveBothRuns(unittest.TestCase):
    def test_wait_for_run_approves_both_action_required_runs(self):
        """Verify wait_for_run approves both action_required runs."""
        run_ci = {
            "id": 101,
            "path": ".github/workflows/ci.yml",
            "conclusion": "action_required",
            "html_url": "http://run/101",
        }
        run_codeql = {
            "id": 102,
            "path": ".github/workflows/codeql.yml",
            "conclusion": "action_required",
            "html_url": "http://run/102",
        }
        run_ci_ok = dict(run_ci, status="completed", conclusion="success")
        run_codeql_ok = dict(run_codeql, status="completed", conclusion="success")

        with (
            unittest.mock.patch.object(land, "RUN_POLLS", 2),
            unittest.mock.patch.object(
                land, "pull_request_runs", side_effect=[[run_ci, run_codeql], [run_ci_ok, run_codeql_ok]]
            ),
            unittest.mock.patch.object(land, "run_jobs", return_value=[]),
            unittest.mock.patch.object(land.time, "sleep"),
            unittest.mock.patch.object(land, "gh") as mock_gh,
        ):
            land.wait_for_run(88, "sha88")
            mock_gh.assert_has_calls(
                [
                    unittest.mock.call("api", "--method", "POST", f"repos/{land.REPO}/actions/runs/101/approve"),
                    unittest.mock.call("api", "--method", "POST", f"repos/{land.REPO}/actions/runs/102/approve"),
                ],
                any_order=False,
            )
            self.assertEqual(mock_gh.call_count, 2)

    def test_approve_and_wait_delegates_to_wait_for_run_without_approving(self):
        """Verify approve_and_wait delegates to wait_for_run without its own approve loop."""
        pr = {"number": 88, "head": {"sha": "sha88"}}
        run_ci = {"id": 101, "path": ".github/workflows/ci.yml", "head_sha": "sha88", "event": "pull_request"}
        run_codeql = {"id": 102, "path": ".github/workflows/codeql.yml", "head_sha": "sha88", "event": "pull_request"}

        def fake_api(path, *args, **kwargs):
            """Return mock PR or runs payload for requested path."""
            if path == f"repos/{land.REPO}/pulls/88":
                return pr
            if path == f"repos/{land.REPO}/actions/workflows/ci.yml/runs?per_page=100":
                return {"workflow_runs": [run_ci]}
            if path == f"repos/{land.REPO}/actions/workflows/codeql.yml/runs?per_page=100":
                return {"workflow_runs": [run_codeql]}
            raise AssertionError(f"unexpected api call: {path}")

        with (
            unittest.mock.patch.object(land, "POLLS", 2),
            unittest.mock.patch.object(land, "api", side_effect=fake_api),
            unittest.mock.patch.object(land, "refusal", return_value=None),
            unittest.mock.patch.object(land.time, "sleep"),
            unittest.mock.patch.object(land, "gh") as mock_gh,
            unittest.mock.patch.object(land, "wait_for_run") as mock_wait,
        ):
            land.approve_and_wait(88, started="2026-10-23T00:00:00Z")
            mock_gh.assert_not_called()
            mock_wait.assert_called_once_with(88, "sha88")


class TestCycleJobTimeout(unittest.TestCase):
    """Verify cycle.yml job timeout accommodates worst-case land.py waits and step headroom."""

    def _dispatch_and_wait_seconds(self):
        """Derive the longest wall-clock wait of one dispatch and one standalone wait from the scripts."""
        scripts = Path(__file__).resolve().parent.parent / ".github" / "scripts"
        dispatch = (scripts / "dispatch-run.sh").read_text(encoding="utf-8")
        wait = (scripts / "wait-run.sh").read_text(encoding="utf-8")
        dispatch_timeouts = [int(value) for value in re.findall(r"\btimeout\s+(\d+)\s+gh\b", dispatch)]
        self.assertEqual(len(dispatch_timeouts), 1)
        self.assertEqual(len(re.findall(r'/wait-run\.sh"', dispatch)), 1)
        wait_polls = int(re.search(r"^WAIT_POLLS=(\d+)$", wait, re.MULTILINE)[1])
        wait_seconds = int(re.search(r'^WAIT_SECONDS="\$\{WAIT_SECONDS:-(\d+)\}"$', wait, re.MULTILINE)[1])
        wait_read = int(re.search(r'^WAIT_READ_SECONDS="\$\{WAIT_READ_SECONDS:-(\d+)\}"$', wait, re.MULTILINE)[1])
        wait_pause = int(re.search(r"^\s*sleep (\d+)$", wait, re.MULTILINE)[1])
        self.assertIn("(( left >= limit )) || limit=$left", wait)
        wait_wait = min(wait_seconds + wait_pause, wait_polls * (wait_read + wait_pause))
        return sum(dispatch_timeouts) + wait_wait, wait_wait

    @staticmethod
    def _check_recovery_seconds(recovery_seconds, longest_wait):
        """Return True when recovery_seconds covers longest_wait rounded up to five minutes."""
        rounded = ((longest_wait + 299) // 300) * 300
        return recovery_seconds >= longest_wait and recovery_seconds == rounded

    def test_recovery_seconds_derived_from_scripts(self):
        """Compute longest recovery wait from the shell scripts and fail when RECOVERY_SECONDS is smaller."""
        longest = 2 * self._dispatch_and_wait_seconds()[0]
        rounded = ((longest + 299) // 300) * 300
        self.assertGreaterEqual(land.RECOVERY_SECONDS, longest)
        self.assertEqual(land.RECOVERY_SECONDS, rounded)
        self.assertTrue(self._check_recovery_seconds(land.RECOVERY_SECONDS, longest))
        self.assertFalse(self._check_recovery_seconds(longest - 1, longest))
        self.assertFalse(self._check_recovery_seconds(30 * 60, longest))

    @staticmethod
    def _find_seconds():
        """Bound each lookup, counting a pause even on the final poll."""
        find = (SCRIPT_PATH.parent / "find-run.sh").read_text(encoding="utf-8")
        polls = int(re.search(r"poll<=(\d+)", find)[1])
        read = int(re.search(r"FIND_READ_SECONDS:-(\d+)", find)[1])
        pause = int(re.search(r"sleep (\d+)", find)[1])
        return polls * (read + pause)

    def _check_budget(self, job, polling, recovery=False):
        dispatch, wait = self._dispatch_and_wait_seconds()
        calls = job.count(".github/scripts/dispatch-run.sh ")
        dispatches = calls * dispatch
        if recovery:
            self.assertEqual(calls, 2)
            self.assertGreaterEqual(land.RECOVERY_SECONDS, dispatches)
            dispatches = land.RECOVERY_SECONDS
        required = polling + dispatches + (30 + 30) * 60  # Other steps and API calls.
        required += job.count(".github/scripts/wait-run.sh ") * wait
        required += job.count(".github/scripts/find-run.sh ") * self._find_seconds()
        required += sum(map(int, re.findall(r"\b(?:timeout|sleep) (\d+)\b", job)))
        minutes = int(re.search(r"^    timeout-minutes: (\d+)$", job, re.MULTILINE)[1])
        self.assertLess(minutes, 360)
        self.assertGreaterEqual(minutes * 60, required)

    def test_cycle_job_timeout_accommodates_worst_case_waits(self):
        """Both jobs need independent headroom, including the failed CI rerun path."""
        workflow = (SCRIPT_PATH.parent.parent / "workflows" / "cycle.yml").read_text(encoding="utf-8")
        preparation, cycle = workflow.split("\n  cycle:\n")
        release = 2 * (2 * land.POLLS + land.RUN_POLLS) * land.PAUSE
        self._check_budget(cycle, release)
        self._check_budget(preparation, land.WORST_CASE_SECONDS - release, recovery=True)
        for job, polling, recovery in ((preparation, land.WORST_CASE_SECONDS - release, True), (cycle, release, False)):
            with self.assertRaises(AssertionError):
                self._check_budget(job + "\n          .github/scripts/wait-run.sh extra", polling, recovery)

    def test_worst_case_seconds_grows_when_run_polls_grows(self):
        """Verify worst_case_seconds increases when run_polls grows."""
        base = land.worst_case_seconds(land.POLLS, land.RUN_POLLS, land.PAUSE, land.MAX_LEFTOVERS)
        self.assertEqual(base, land.WORST_CASE_SECONDS)
        larger = land.worst_case_seconds(land.POLLS, land.RUN_POLLS + 1, land.PAUSE, land.MAX_LEFTOVERS)
        self.assertGreater(larger, base)

    def test_worst_case_seconds_counts_every_leftover(self):
        """Verify each leftover PR resume may settle adds one full rebuild wait."""
        one = land.worst_case_seconds(land.POLLS, land.RUN_POLLS, land.PAUSE, 1)
        two = land.worst_case_seconds(land.POLLS, land.RUN_POLLS, land.PAUSE, 2)
        self.assertEqual(two - one, (3 * land.POLLS + land.RUN_POLLS) * land.PAUSE)

    def test_resume_refuses_more_than_max_leftovers(self):
        """Verify resume stops before any wait when more leftovers exist than the bound allows."""
        pulls = [{"number": n} for n in range(land.MAX_LEFTOVERS + 1)]
        candidates = [(pr, str(n)) for n, pr in enumerate(pulls)]
        with (
            unittest.mock.patch.object(land, "api", return_value=pulls),
            unittest.mock.patch.object(land, "leftover_prs", return_value=candidates),
            unittest.mock.patch.object(land, "approve_and_wait") as wait,
        ):
            with self.assertRaises(SystemExit) as ctx:
                land.resume()
        self.assertIn(f"more than {land.MAX_LEFTOVERS} leftover", str(ctx.exception))
        wait.assert_not_called()


class TestUnreleased(unittest.TestCase):
    """Verify land.py unreleased detects merged versions lacking a tag or published release."""

    @staticmethod
    def _b64(text):
        """Encode version text in the GitHub contents base64 payload shape."""
        return {"encoding": "base64", "content": base64.b64encode(text.encode("utf-8")).decode("ascii")}

    @staticmethod
    def _graphql_release(release):
        """Encode a GraphQL repository release response payload for gh stubbing."""
        return json.dumps({"data": {"repository": {"release": release}}})

    @staticmethod
    def _tag(sha, kind="commit"):
        """Encode the tag listing for v1.2.3 that names sha."""
        return [{"ref": "refs/tags/v1.2.3", "object": {"type": kind, "sha": sha}}]

    def _run(self, commits, content_obj=None, refs=None, graphql_raw=None, forbid_graphql=False):
        """Execute land.unreleased() against mocked REST and GraphQL calls and return trace details."""
        sha = commits[0].get("sha", "") if commits else ""
        version = ""
        if isinstance(content_obj, dict) and content_obj.get("encoding") == "base64":
            version = base64.b64decode(content_obj["content"]).decode("utf-8", errors="replace").strip()
        tag = f"v{version}"
        payload = self._graphql_release(None) if graphql_raw is None else graphql_raw
        api_paths, graphql_calls = [], []

        def fake_api(path, *args):
            """Return staged REST API payloads and reject any release-list read."""
            api_paths.append(path)
            responses = {
                f"repos/{land.REPO}/commits?sha=main&path=version.txt&per_page=1": commits,
                f"repos/{land.REPO}/contents/version.txt?ref={sha}": content_obj,
                f"repos/{land.REPO}/git/matching-refs/tags/{tag}": refs,
            }
            if path in responses:
                return responses[path]
            raise AssertionError(f"unexpected api call: {path} {args}")

        def fake_gh(*args, data=None):
            """Replay GraphQL release lookup through gh and reject other gh calls."""
            if args == ("api", "graphql", "--input", "-") and not forbid_graphql:
                graphql_calls.append(json.loads(data.decode("utf-8")))
                return payload
            raise AssertionError(f"unexpected gh call: {args}")

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = Path(tmpdir) / "github_output"
            out_path.write_text("", encoding="utf-8")
            with (
                unittest.mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(out_path)}),
                unittest.mock.patch.object(land, "api", side_effect=fake_api),
                unittest.mock.patch.object(land, "gh", side_effect=fake_gh),
                unittest.mock.patch("builtins.print") as mock_print,
            ):
                land.unreleased()
            messages = [call.args[0] for call in mock_print.call_args_list]
            return out_path.read_text(encoding="utf-8"), messages, api_paths, graphql_calls

    def test_merged_version_without_tag_writes_tag_and_commit(self):
        """Write exact GITHUB_OUTPUT without querying publication when the tag ref is missing."""
        sha = "a" * 40
        out, messages, api_paths, graphql_calls = self._run(
            [{"sha": sha}], self._b64("1.2.3\n"), refs=[], forbid_graphql=True
        )
        self.assertEqual(out, f"tag=v1.2.3\ncommit={sha}\n")
        self.assertEqual(messages, [f"v1.2.3 merged as {sha} has no tag"])
        self.assertTrue(all("releases" not in path for path in api_paths))
        self.assertEqual(graphql_calls, [])
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            unittest.mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(Path(tmpdir) / "out")}),
            unittest.mock.patch.object(land, "unreleased") as mock_unreleased,
        ):
            land.main(["unreleased"])
            mock_unreleased.assert_called_once_with()
            self.assertFalse((Path(tmpdir) / "out").exists())

    def test_tag_with_null_release_writes_tag_and_commit(self):
        """Write exact tag and commit output when the tag exists and GraphQL release is null."""
        sha = "9" * 40
        refs = self._tag(sha)
        out, messages, api_paths, graphql_calls = self._run(
            [{"sha": sha}], self._b64("1.2.3\n"), refs=refs, graphql_raw=self._graphql_release(None)
        )
        self.assertEqual(out, f"tag=v1.2.3\ncommit={sha}\n")
        self.assertEqual(messages, [f"v1.2.3 merged as {sha} has a tag but no published release"])
        self.assertTrue(all("releases" not in path for path in api_paths))
        self.assertEqual(len(graphql_calls), 1)

    def test_tag_with_draft_only_writes_tag_and_commit(self):
        """Write exact tag and commit output when the tag exists but its release is still a draft."""
        sha = "b" * 40
        refs = self._tag(sha)
        out, messages, api_paths, graphql_calls = self._run(
            [{"sha": sha}], self._b64("1.2.3\n"), refs=refs, graphql_raw=self._graphql_release({"isDraft": True})
        )
        self.assertEqual(out, f"tag=v1.2.3\ncommit={sha}\n")
        self.assertEqual(messages, [f"v1.2.3 merged as {sha} has a tag but no published release"])
        self.assertTrue(all("releases" not in path for path in api_paths))
        self.assertEqual(len(graphql_calls), 1)

    def test_tagged_and_published_writes_nothing(self):
        """Write no output when the exact tag exists and GraphQL isDraft is exactly false."""
        sha = "c" * 40
        refs = self._tag(sha)
        out, messages, api_paths, graphql_calls = self._run(
            [{"sha": sha}], self._b64("1.2.3\n"), refs=refs, graphql_raw=self._graphql_release({"isDraft": False})
        )
        self.assertEqual(out, "")
        self.assertEqual(messages, ["v1.2.3 is tagged and published, nothing to recover"])
        self.assertTrue(all("releases" not in path for path in api_paths))
        self.assertEqual(len(graphql_calls), 1)
        self.assertEqual(
            graphql_calls[0]["variables"],
            {"owner": "jellysin", "name": "release-helper-sandbox", "tag": "v1.2.3"},
        )
        self.assertIn("release(tagName: $tag)", graphql_calls[0]["query"])
        self.assertIn("isDraft", graphql_calls[0]["query"])

    def test_prefix_tag_does_not_count_as_exact_tag(self):
        """Ignore prefix-matched tag v1.2.30 without querying publication."""
        sha = "d" * 40
        refs = [{"ref": "refs/tags/v1.2.30"}]
        out, messages, api_paths, graphql_calls = self._run(
            [{"sha": sha}], self._b64("1.2.3\n"), refs=refs, forbid_graphql=True
        )
        self.assertEqual(out, f"tag=v1.2.3\ncommit={sha}\n")
        self.assertEqual(messages, [f"v1.2.3 merged as {sha} has no tag"])
        self.assertTrue(all("releases" not in path for path in api_paths))
        self.assertEqual(graphql_calls, [])

    def test_refuses_malformed_graphql_release_answers(self):
        """Exit when the GraphQL release response is malformed or isDraft is not a boolean."""
        sha = "8" * 40
        refs = self._tag(sha)
        malformed = (
            "not-json",
            "null",
            "[]",
            json.dumps({}),
            json.dumps({"data": None}),
            json.dumps({"data": {}}),
            json.dumps({"data": {"repository": None}}),
            json.dumps({"data": {"repository": {}}}),
            json.dumps({"data": {"repository": {"release": None}}, "errors": [{"message": "failed"}]}),
            self._graphql_release([]),
            self._graphql_release({}),
            self._graphql_release({"isDraft": None}),
            self._graphql_release({"isDraft": 0}),
            self._graphql_release({"isDraft": 1}),
            self._graphql_release({"isDraft": "false"}),
            self._graphql_release({"isDraft": "true"}),
        )
        for raw in malformed:
            with self.subTest(raw=raw), self.assertRaises(SystemExit):
                self._run([{"sha": sha}], self._b64("1.2.3\n"), refs=refs, graphql_raw=raw)

    def test_refuses_tag_that_names_another_object(self):
        """Exit before the publication check when the tag does not name the version commit."""
        sha = "6" * 40
        bare = [{"ref": "refs/tags/v1.2.3"}]
        for refs in (self._tag("5" * 40), self._tag(sha, "tag"), self._tag(None), bare):
            with self.subTest(refs=refs), self.assertRaisesRegex(SystemExit, f"v1.2.3 names .*, not {sha}"):
                self._run([{"sha": sha}], self._b64("1.2.3\n"), refs=refs, forbid_graphql=True)

    def test_refuses_malformed_tag_list(self):
        """Exit instead of reading an unusable tag answer as a missing tag."""
        for refs in (None, {}, "", ["refs/tags/v1.2.3"]):
            with self.subTest(refs=refs), self.assertRaisesRegex(SystemExit, "malformed tag list for v1.2.3"):
                self._run([{"sha": "7" * 40}], self._b64("1.2.3\n"), refs=refs, forbid_graphql=True)

    def test_refuses_missing_commit_bad_sha_or_bad_version(self):
        """Refuse empty commit lists, non-40-hex SHAs, and malformed version strings."""
        good_sha = "e" * 40
        bad_commits = ([], [{"sha": good_sha}, {"sha": "f" * 40}], [{"sha": "abc123"}], [{"sha": "E" * 40}])
        for commits in bad_commits:
            with self.subTest(commits=commits), self.assertRaises(SystemExit):
                self._run(commits, self._b64("1.2.3\n"), refs=[])
        for bad_version in ("v1.2.3", "1.2", "1.2.3.4", "1.2.x", ""):
            with self.subTest(version=bad_version), self.assertRaises(SystemExit):
                self._run([{"sha": good_sha}], self._b64(bad_version), refs=[])
        with self.assertRaises(SystemExit):
            self._run([{"sha": good_sha}], {"encoding": "none", "content": "1.2.3"}, refs=[])


class TestAcknowledged(unittest.TestCase):
    """Verify land.py acknowledged checks the release PR labels for a recovered commit."""

    SHA = "a" * 40

    @classmethod
    def _pr(cls, number=50, labels=("autorelease: tagged",), sha=None, title="chore(main): release 1.2.3"):
        """Build a pull request dictionary matching GitHub's commit-pulls response shape."""
        return {
            "number": number,
            "title": title,
            "merge_commit_sha": cls.SHA if sha is None else sha,
            "labels": [{"name": name} for name in labels],
        }

    def test_tagged_ok_and_main_dispatch(self):
        """Accept exactly one matching release PR marked autorelease: tagged without pending."""
        pr = self._pr(labels=("release-ready", "autorelease: tagged"))
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            unittest.mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(Path(tmpdir) / "out")}),
            unittest.mock.patch.object(land, "api", return_value=[pr]) as mock_api,
            unittest.mock.patch("builtins.print") as mock_print,
        ):
            land.main(["acknowledged", self.SHA])
            self.assertFalse((Path(tmpdir) / "out").exists())
        mock_api.assert_called_once_with(f"repos/{land.REPO}/commits/{self.SHA}/pulls?per_page=100")
        self.assertTrue(any("#50" in call.args[0] for call in mock_print.call_args_list))

    def test_pending_raises_naming_pr_and_labels(self):
        """Reject a release PR still carrying autorelease: pending and name PR and labels."""
        pr = self._pr(number=51, labels=("autorelease: pending", "release-ready"))
        with unittest.mock.patch.object(land, "api", return_value=[pr]):
            with self.assertRaises(SystemExit) as ctx:
                land.acknowledged(self.SHA)
        self.assertIn("#51", str(ctx.exception))
        self.assertIn("autorelease: pending", str(ctx.exception))
        self.assertIn("release-ready", str(ctx.exception))

    def test_both_tagged_and_pending_raises_naming_pr_and_labels(self):
        """Reject a release PR carrying both autorelease: tagged and autorelease: pending."""
        pr = self._pr(number=52, labels=("autorelease: tagged", "autorelease: pending"))
        with unittest.mock.patch.object(land, "api", return_value=[pr]):
            with self.assertRaises(SystemExit) as ctx:
                land.acknowledged(self.SHA)
        self.assertIn("#52", str(ctx.exception))
        self.assertIn("autorelease: tagged", str(ctx.exception))
        self.assertIn("autorelease: pending", str(ctx.exception))

    def test_no_tagged_label_raises_naming_pr_and_labels(self):
        """Reject a release PR lacking autorelease: tagged even without autorelease: pending."""
        for labels, expected in (((), "none"), (("release-ready",), "release-ready")):
            prs = [self._pr(number=53, labels=labels)]
            with self.subTest(labels=labels), unittest.mock.patch.object(land, "api", return_value=prs):
                with self.assertRaises(SystemExit) as ctx:
                    land.acknowledged(self.SHA)
                self.assertIn("#53", str(ctx.exception))
                self.assertIn(expected, str(ctx.exception))

    def test_no_pr_or_non_release_title_raises(self):
        """Reject commit-pulls responses containing zero matching release PRs."""
        non_release = self._pr(title="fix: release cycle change")
        for pulls in ([], [non_release]):
            with self.subTest(count=len(pulls)), unittest.mock.patch.object(land, "api", return_value=pulls):
                with self.assertRaises(SystemExit) as ctx:
                    land.acknowledged(self.SHA)
                self.assertIn(self.SHA, str(ctx.exception))

    def test_malformed_commit_or_pull_list_raises(self):
        """Refuse an invalid commit before any read, and an answer that is no list."""
        for commit in ("bad", "A" * 40, "a" * 41, None):
            with self.subTest(commit=commit), unittest.mock.patch.object(land, "api") as mock_api:
                with self.assertRaisesRegex(SystemExit, "invalid release commit SHA"):
                    land.acknowledged(commit)
                mock_api.assert_not_called()
        for pulls in (None, {}, "", {"message": "failed"}):
            with self.subTest(pulls=pulls), unittest.mock.patch.object(land, "api", return_value=pulls):
                with self.assertRaisesRegex(SystemExit, "malformed pull request list"):
                    land.acknowledged(self.SHA)

    def test_full_page_raises(self):
        """Refuse a full page even when it holds the release PR, and accept one entry less."""
        other = self._pr(number=56, sha="b" * 40)
        with unittest.mock.patch.object(land, "api", return_value=[self._pr()] + [other] * 99):
            with self.assertRaisesRegex(SystemExit, "100 or more pull requests"):
                land.acknowledged(self.SHA)
        with (
            unittest.mock.patch.object(land, "api", return_value=[self._pr()] + [other] * 98),
            unittest.mock.patch("builtins.print"),
        ):
            land.acknowledged(self.SHA)

    def test_two_prs_raises_naming_prs(self):
        """Reject commit-pulls responses containing more than one matching release PR."""
        pulls = [self._pr(number=54), self._pr(number=55, title="chore(main): release 1.2.4")]
        with unittest.mock.patch.object(land, "api", return_value=pulls):
            with self.assertRaises(SystemExit) as ctx:
                land.acknowledged(self.SHA)
        self.assertIn("#54", str(ctx.exception))
        self.assertIn("#55", str(ctx.exception))

    def test_pr_with_other_merge_commit_ignored(self):
        """Filter out PRs whose merge_commit_sha differs from COMMIT."""
        other = self._pr(number=56, labels=("autorelease: pending",), sha="b" * 40)
        with unittest.mock.patch.object(land, "api", return_value=[other]):
            with self.assertRaises(SystemExit):
                land.acknowledged(self.SHA)
        matching = self._pr(number=57, labels=("autorelease: tagged",))
        with (
            unittest.mock.patch.object(land, "api", return_value=[other, matching]),
            unittest.mock.patch("builtins.print") as mock_print,
        ):
            land.acknowledged(self.SHA)
        self.assertTrue(any("#57" in call.args[0] for call in mock_print.call_args_list))


class TestMergeWhenClean(unittest.TestCase):
    """Verify merge_when_clean surfaces unresolved review threads on BLOCKED pull requests."""

    def test_catalog_waits_for_review_but_only_merges_clean(self):
        """A transient block must not strand the catalog for an already published release."""
        for final in ("BLOCKED", "CLEAN"):
            blocked = json.dumps({"mergeStateStatus": "BLOCKED", "state": "OPEN"})
            replies = ["https://github.com/example/example/pull/42", blocked]
            if final == "CLEAN":
                replies.extend(
                    [
                        json.dumps({"mergeStateStatus": final, "state": "OPEN"}),
                        "",
                        json.dumps({"mergeCommit": {"oid": "abc"}, "state": "MERGED"}),
                    ]
                )
            else:
                replies.append(blocked)
            with (
                self.subTest(final=final),
                unittest.mock.patch.object(land, "POLLS", 2),
                unittest.mock.patch.object(land, "api", return_value={"object": {"sha": "base"}}),
                unittest.mock.patch.object(land.Path, "read_bytes", return_value=b"{}"),
                unittest.mock.patch.object(land, "signed_commit"),
                unittest.mock.patch.object(land, "approve_and_wait"),
                unittest.mock.patch.object(land, "gh", side_effect=replies) as gh,
                unittest.mock.patch.object(land, "open_threads", return_value=["review-url"]) as threads,
                unittest.mock.patch.object(land.time, "sleep") as sleep,
            ):
                args = ("cycle/123-catalog", "title", ["catalog/manifest.json"])
                if final == "CLEAN":
                    self.assertEqual(land.land(*args), "abc")
                    gh.assert_any_call("pr", "merge", "42", "--squash", "--delete-branch")
                    threads.assert_not_called()
                else:
                    with self.assertRaisesRegex(SystemExit, "review-url"):
                        land.land(*args)
                    threads.assert_called_once_with("42")
                    self.assertFalse(any(call.args[:2] == ("pr", "merge") for call in gh.call_args_list))
                sleep.assert_called_once_with(land.PAUSE)

    @staticmethod
    def _threads_payload(nodes, has_next=False, end_cursor=None):
        """Encode GraphQL reviewThreads response payload with pageInfo for gh stubbing."""
        threads = {
            "nodes": nodes,
            "pageInfo": {"hasNextPage": has_next, "endCursor": end_cursor},
        }
        return json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": threads}}}})

    def test_blocked_with_open_thread_stops_at_first_poll(self):
        """Exit immediately on the first BLOCKED poll when an unresolved review thread exists."""
        url = "https://github.com/jellysin/release-helper-sandbox/pull/42#discussion_r99"
        graphql_calls = []

        def fake_gh(*args, data=None):
            """Replay pr view and graphql calls while rejecting merge calls."""
            if args == ("pr", "view", "42", "--json", "mergeStateStatus,state"):
                return json.dumps({"mergeStateStatus": "BLOCKED", "state": "OPEN"})
            if args == ("api", "graphql", "--input", "-"):
                graphql_calls.append(json.loads(data.decode("utf-8")))
                return self._threads_payload(
                    [
                        {"isResolved": True, "comments": {"nodes": [{"url": "https://example.invalid/resolved"}]}},
                        {"isResolved": False, "comments": {"nodes": [{"url": url}]}},
                    ]
                )
            raise AssertionError(f"unexpected gh call: {args}")

        with (
            unittest.mock.patch.object(land, "gh", side_effect=fake_gh) as mock_gh,
            unittest.mock.patch.object(land.time, "sleep") as mock_sleep,
        ):
            with self.assertRaises(SystemExit) as ctx:
                land.merge_when_clean("42")
        self.assertEqual(str(ctx.exception), f"PR #42 is BLOCKED by 1 open review thread(s): {url}")
        self.assertEqual(mock_gh.call_count, 2)
        mock_sleep.assert_not_called()
        self.assertEqual(len(graphql_calls), 1)
        self.assertEqual(
            graphql_calls[0]["variables"],
            {"owner": "jellysin", "name": "release-helper-sandbox", "number": 42, "cursor": None},
        )
        self.assertIn("first: 100", graphql_calls[0]["query"])
        self.assertIn("after: $cursor", graphql_calls[0]["query"])
        self.assertIn("pageInfo", graphql_calls[0]["query"])
        self.assertIn("hasNextPage", graphql_calls[0]["query"])
        self.assertIn("endCursor", graphql_calls[0]["query"])
        self.assertIn("isResolved", graphql_calls[0]["query"])
        self.assertIn("url", graphql_calls[0]["query"])

    def test_blocked_with_only_resolved_threads_keeps_polling_then_merges(self):
        """Continue polling when BLOCKED has no unresolved threads and squash-merge once CLEAN."""
        views = [
            json.dumps({"mergeStateStatus": "BLOCKED", "state": "OPEN"}),
            json.dumps({"mergeStateStatus": "CLEAN", "state": "OPEN"}),
        ]
        graphql_calls, merges = [], []

        def fake_gh(*args, data=None):
            """Replay BLOCKED-to-CLEAN transition and record the squash merge."""
            if args == ("pr", "view", "42", "--json", "mergeStateStatus,state"):
                return views.pop(0)
            if args == ("api", "graphql", "--input", "-"):
                graphql_calls.append(args)
                return self._threads_payload(
                    [{"isResolved": True, "comments": {"nodes": [{"url": "https://example.invalid/r1"}]}}]
                )
            if args == ("pr", "merge", "42", "--squash", "--delete-branch"):
                merges.append(args)
                return ""
            if args == ("pr", "view", "42", "--json", "mergeCommit,state"):
                return json.dumps({"mergeCommit": {"oid": "mergedsha42"}, "state": "MERGED"})
            raise AssertionError(f"unexpected gh call: {args}")

        with (
            unittest.mock.patch.object(land, "gh", side_effect=fake_gh),
            unittest.mock.patch.object(land.time, "sleep") as mock_sleep,
            unittest.mock.patch("builtins.print"),
        ):
            oid = land.merge_when_clean(42)
        self.assertEqual(oid, "mergedsha42")
        self.assertEqual(len(graphql_calls), 1)
        mock_sleep.assert_called_once_with(land.PAUSE)
        self.assertEqual(len(merges), 1)

    def test_clean_merges_without_reading_open_threads(self):
        """Merge immediately when CLEAN without querying review threads even if stubbed open."""
        merges = []

        def fake_gh(*args, data=None):
            """Replay CLEAN state and fail if any GraphQL thread query is attempted."""
            if args == ("pr", "view", "42", "--json", "mergeStateStatus,state"):
                return json.dumps({"mergeStateStatus": "CLEAN", "state": "OPEN"})
            if args == ("pr", "merge", "42", "--squash", "--delete-branch"):
                merges.append(args)
                return ""
            if args == ("pr", "view", "42", "--json", "mergeCommit,state"):
                return json.dumps({"mergeCommit": {"oid": "mergedsha42"}, "state": "MERGED"})
            raise AssertionError(f"unexpected gh call: {args}")

        with (
            unittest.mock.patch.object(land, "gh", side_effect=fake_gh),
            unittest.mock.patch.object(land, "open_threads", side_effect=AssertionError("read threads on CLEAN")),
            unittest.mock.patch.object(land.time, "sleep") as mock_sleep,
            unittest.mock.patch("builtins.print"),
        ):
            oid = land.merge_when_clean(42)
        self.assertEqual(oid, "mergedsha42")
        self.assertEqual(len(merges), 1)
        mock_sleep.assert_not_called()

    def test_unstable_and_unknown_poll_without_reading_threads(self):
        """Keep polling across UNSTABLE and UNKNOWN states without reading review threads."""
        views = [
            json.dumps({"mergeStateStatus": "UNSTABLE", "state": "OPEN"}),
            json.dumps({"mergeStateStatus": "UNKNOWN", "state": "OPEN"}),
            json.dumps({"mergeStateStatus": "CLEAN", "state": "OPEN"}),
        ]

        def fake_gh(*args, data=None):
            """Replay UNSTABLE and UNKNOWN polls followed by CLEAN merge."""
            if args == ("pr", "view", "42", "--json", "mergeStateStatus,state"):
                return views.pop(0)
            if args == ("pr", "merge", "42", "--squash", "--delete-branch"):
                return ""
            if args == ("pr", "view", "42", "--json", "mergeCommit,state"):
                return json.dumps({"mergeCommit": {"oid": "mergedsha42"}, "state": "MERGED"})
            raise AssertionError(f"unexpected gh call: {args}")

        with (
            unittest.mock.patch.object(land, "gh", side_effect=fake_gh),
            unittest.mock.patch.object(land, "open_threads") as mock_threads,
            unittest.mock.patch.object(land.time, "sleep") as mock_sleep,
            unittest.mock.patch("builtins.print"),
        ):
            oid = land.merge_when_clean(42)
        self.assertEqual(oid, "mergedsha42")
        mock_threads.assert_not_called()
        self.assertEqual(mock_sleep.call_count, 2)

    def test_blocked_thread_without_comment_still_blocks(self):
        """Count an unresolved review thread even when its comments list is empty."""

        def fake_gh(*args, data=None):
            """Replay BLOCKED pull request with a commentless unresolved review thread."""
            if args == ("pr", "view", "42", "--json", "mergeStateStatus,state"):
                return json.dumps({"mergeStateStatus": "BLOCKED", "state": "OPEN"})
            if args == ("api", "graphql", "--input", "-"):
                return self._threads_payload([{"isResolved": False, "comments": {"nodes": []}}])
            raise AssertionError(f"unexpected gh call: {args}")

        with (
            unittest.mock.patch.object(land, "gh", side_effect=fake_gh),
            unittest.mock.patch.object(land.time, "sleep") as mock_sleep,
        ):
            with self.assertRaises(SystemExit) as ctx:
                land.merge_when_clean(42)
        self.assertIn("PR #42 is BLOCKED by 1 open review thread(s):", str(ctx.exception))
        mock_sleep.assert_not_called()

    def test_open_threads_unresolved_on_second_page_passes_cursor_and_stops(self):
        """Pass endCursor to page 2 and return immediately without fetching page 3."""
        resolved = {"isResolved": True, "comments": {"nodes": [{"url": "https://example.invalid/r"}]}}
        url = "https://github.com/jellysin/release-helper-sandbox/pull/42#discussion_r202"
        unresolved = {"isResolved": False, "comments": {"nodes": [{"url": url}]}}
        pages = [
            self._threads_payload([resolved] * 100, has_next=True, end_cursor="cursor-page-1"),
            self._threads_payload([resolved, unresolved], has_next=True, end_cursor="cursor-page-2"),
        ]
        calls = []

        def fake_gh(*args, data=None):
            """Record GraphQL pagination variables and return staged reviewThread pages."""
            self.assertEqual(args, ("api", "graphql", "--input", "-"))
            calls.append(json.loads(data.decode("utf-8")))
            return pages[len(calls) - 1]

        with unittest.mock.patch.object(land, "gh", side_effect=fake_gh):
            result = land.open_threads(42)
        self.assertEqual(result, [url])
        self.assertEqual(len(calls), 2)
        self.assertIsNone(calls[0]["variables"]["cursor"])
        self.assertEqual(calls[1]["variables"]["cursor"], "cursor-page-1")

    def test_open_threads_all_resolved_across_ten_full_pages_exits_naming_pr(self):
        """Stop after 10 full resolved pages when hasNextPage stays true and name the PR."""
        resolved = {"isResolved": True, "comments": {"nodes": [{"url": "https://example.invalid/r"}]}}
        calls = []

        def fake_gh(*args, data=None):
            """Record GraphQL cursor progression across 10 full resolved pages."""
            self.assertEqual(args, ("api", "graphql", "--input", "-"))
            calls.append(json.loads(data.decode("utf-8")))
            return self._threads_payload([resolved] * 100, has_next=True, end_cursor=f"cursor-{len(calls)}")

        with unittest.mock.patch.object(land, "gh", side_effect=fake_gh):
            with self.assertRaises(SystemExit) as ctx:
                land.open_threads(42)
        self.assertIn("PR #42", str(ctx.exception))
        self.assertEqual(len(calls), 10)
        self.assertEqual(
            [call["variables"]["cursor"] for call in calls],
            [None, *[f"cursor-{index}" for index in range(1, 10)]],
        )

    def test_open_threads_malformed_answer_names_pr(self):
        """Name the PR for an error answer or a missing level instead of a bare traceback."""
        valid = json.loads(self._threads_payload([], has_next=False, end_cursor=None))
        threads = {"nodes": [], "pageInfo": {"hasNextPage": None}}
        malformed = (
            None,
            [],
            {"data": None},
            {"data": {"repository": None}},
            {"data": {"repository": {"pullRequest": None}}},
            {"data": {"repository": {"pullRequest": {"reviewThreads": None}}}},
            {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}},
            {"data": {"repository": {"pullRequest": {"reviewThreads": threads}}}},
            {**valid, "errors": [{"message": "failed"}]},
        )
        for answer in malformed:
            with (
                self.subTest(answer=answer),
                unittest.mock.patch.object(land, "gh", return_value=json.dumps(answer)),
                self.assertRaisesRegex(SystemExit, "PR #42: malformed review thread response"),
            ):
                land.open_threads(42)

    def test_open_threads_ten_pages_ending_cleanly_returns_empty(self):
        """Return empty list when the tenth resolved page reports hasNextPage false."""
        resolved = {"isResolved": True, "comments": {"nodes": [{"url": "https://example.invalid/r"}]}}
        calls = []

        def fake_gh(*args, data=None):
            """Return hasNextPage true for pages 1..9 and false on page 10."""
            self.assertEqual(args, ("api", "graphql", "--input", "-"))
            calls.append(json.loads(data.decode("utf-8")))
            has_next = len(calls) < 10
            cursor = f"cursor-{len(calls)}" if has_next else None
            return self._threads_payload([resolved] * 100, has_next=has_next, end_cursor=cursor)

        with unittest.mock.patch.object(land, "gh", side_effect=fake_gh):
            self.assertEqual(land.open_threads(42), [])
        self.assertEqual(len(calls), 10)


if __name__ == "__main__":
    unittest.main()
