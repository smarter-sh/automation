"""
Tests of scripts/failed_runs/find.py and common.py: which failed runs the Failed Run Fix workflow looks at.

They never run gh or git: ``api_pages``, ``run_json``, ``run`` and ``prepare`` are replaced by fakes.
"""

import subprocess  # nosec B404: only to build a CalledProcessError
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from failed_runs import find
from failed_runs.common import ERROR, FOUND, PR_EXISTS, SKIPPED, Failure, branch_name, branch_prefix, workflow_stem

REPOSITORY = {"name": "smarter-sh/smarter", "default_branch": "main"}


def workflow_run(
    run_id,
    name="Build",
    conclusion="failure",
    branch="main",
    event="push",
    created="2026-12-05T10:00:00Z",
    workflow_id=1,
    head="smarter-sh/smarter",
):
    """A run, as GET /repos/{repo}/actions/runs lists it."""
    return {
        "id": run_id,
        "name": name,
        "path": ".github/workflows/build.yml",
        "workflow_id": workflow_id,
        "head_branch": branch,
        "head_sha": "abc123",
        "event": event,
        "conclusion": conclusion,
        "created_at": created,
        "html_url": f"https://github.com/smarter-sh/smarter/actions/runs/{run_id}",
        "head_repository": {"full_name": head},
    }


class TestCommon(unittest.TestCase):
    def test_workflow_stem(self):
        self.assertEqual(workflow_stem(".github/workflows/Build Docs.yml"), "build-docs")
        self.assertEqual(workflow_stem(".github/workflows/apiContractSync.yaml"), "apicontractsync")

    def test_branch_name_holds_the_branch_workflow_and_run(self):
        failure = Failure("smarter-sh/a", "Build", ".github/workflows/build.yml", "alpha", 42, "url")
        self.assertEqual(branch_prefix(failure), "automation/fix-failed-run/alpha/build-")
        self.assertEqual(branch_name(failure), "automation/fix-failed-run/alpha/build-42")


class TestCandidates(unittest.TestCase):
    def test_test_workflows_are_left_out_in_any_case(self):
        for name in ("Tests", "unit TEST", "Run tests and lint", "Contest"):
            with self.subTest(name=name):
                self.assertFalse(find.is_candidate(workflow_run(1, name=name), REPOSITORY))

    def test_a_build_on_the_default_branch_counts(self):
        self.assertTrue(find.is_candidate(workflow_run(1), REPOSITORY))

    def test_long_lived_branches_count_and_feature_branches_do_not(self):
        self.assertTrue(find.is_candidate(workflow_run(1, branch="alpha"), REPOSITORY))
        self.assertTrue(find.is_candidate(workflow_run(1, branch="beta"), REPOSITORY))
        self.assertFalse(find.is_candidate(workflow_run(1, branch="feature/x"), REPOSITORY))

    def test_pull_requests_and_forks_are_left_out(self):
        self.assertFalse(find.is_candidate(workflow_run(1, event="pull_request"), REPOSITORY))
        self.assertFalse(find.is_candidate(workflow_run(1, event="pull_request_target"), REPOSITORY))
        self.assertFalse(find.is_candidate(workflow_run(1, head="someone/smarter"), REPOSITORY))

    def test_schedules_releases_and_people_count(self):
        for event in ("schedule", "workflow_dispatch", "release"):
            with self.subTest(event=event):
                self.assertTrue(find.is_candidate(workflow_run(1, event=event), REPOSITORY))


class TestFailuresOf(unittest.TestCase):
    def test_only_the_newest_run_of_each_workflow_and_branch_counts(self):
        runs = [
            workflow_run(1, conclusion="failure", created="2026-12-05T01:00:00Z"),
            workflow_run(2, conclusion="success", created="2026-12-05T02:00:00Z"),
            workflow_run(3, conclusion="success", branch="alpha", created="2026-12-05T01:00:00Z"),
            workflow_run(4, conclusion="timed_out", branch="alpha", created="2026-12-05T03:00:00Z"),
        ]
        failures = find.failures_of(REPOSITORY, runs)
        self.assertEqual([failure.run_id for failure in failures], [4])
        self.assertEqual(failures[0].branch, "alpha")
        self.assertEqual(failures[0].conclusion, "timed_out")

    def test_cancelled_runs_are_not_failures(self):
        failures = find.failures_of(REPOSITORY, [workflow_run(1, conclusion="cancelled")])
        self.assertEqual(failures, [])

    def test_a_called_workflow_path_loses_its_ref(self):
        run = workflow_run(1)
        run["path"] = ".github/workflows/build.yml@refs/heads/main"
        failures = find.failures_of(REPOSITORY, [run])
        self.assertEqual(failures[0].workflow_path, ".github/workflows/build.yml")


class TestScan(unittest.TestCase):
    def test_lists_completed_runs_since_the_start_of_the_period(self):
        since = datetime(2026, 12, 5, 9, 30, tzinfo=timezone.utc)
        with mock.patch.object(find, "api_pages", return_value=[]) as pages:
            find.completed_runs("smarter-sh/a", since)
        endpoint = pages.call_args.args[0]
        self.assertIn("repos/smarter-sh/a/actions/runs?", endpoint)
        self.assertIn("status=completed", endpoint)
        self.assertIn("created=%3E%3D2026-12-05T09:30:00Z", endpoint)
        self.assertEqual(pages.call_args.args[1], "workflow_runs")

    def test_an_open_pull_request_of_an_earlier_run_is_kept(self):
        open_pull_requests = [
            {
                "url": "https://github.com/smarter-sh/smarter/pull/9",
                "headRefName": "automation/fix-failed-run/main/build-1",
            },
            {"url": "https://github.com/smarter-sh/smarter/pull/8", "headRefName": "feature/build-1"},
        ]
        with (
            mock.patch.object(find, "api_pages", return_value=[workflow_run(5)]),
            mock.patch.object(find, "run_json", return_value=open_pull_requests),
        ):
            failures = find.scan_repository(REPOSITORY, datetime.now(timezone.utc))
        self.assertEqual(failures[0].status, PR_EXISTS)
        self.assertEqual(failures[0].pull_request_url, "https://github.com/smarter-sh/smarter/pull/9")

    def test_a_repository_that_cannot_be_read_is_an_error(self):
        error = subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 403: Forbidden\n")
        with mock.patch.object(find, "api_pages", side_effect=error):
            failures = find.scan_repository(REPOSITORY, datetime.now(timezone.utc))
        self.assertEqual(failures[0].status, ERROR)
        self.assertIn("HTTP 403", failures[0].reason)


class TestFind(unittest.TestCase):
    def test_prepares_the_newest_failures_up_to_the_limit(self):
        runs = [
            workflow_run(1, workflow_id=1, created="2026-12-05T01:00:00Z"),
            workflow_run(2, workflow_id=2, created="2026-12-05T03:00:00Z"),
            workflow_run(3, workflow_id=3, created="2026-12-05T02:00:00Z"),
        ]
        with (
            tempfile.TemporaryDirectory() as work_dir,
            mock.patch.object(find, "api_pages", return_value=runs),
            mock.patch.object(find, "run_json", return_value=[]),
            mock.patch.object(find, "prepare") as prepare,
        ):
            failures = find.find([REPOSITORY], datetime.now(timezone.utc), 2, work_dir)
        self.assertEqual([failure.run_id for failure in failures], [2, 3, 1])
        self.assertEqual([failure.status for failure in failures], [FOUND, FOUND, SKIPPED])
        self.assertIn("limit of 2", failures[2].reason)
        prepared = [call.args[0].run_id for call in prepare.call_args_list]
        self.assertEqual(prepared, [2, 3])


class TestPrepare(unittest.TestCase):
    def test_a_log_that_cannot_be_read_skips_the_failure(self):
        failure = Failure("smarter-sh/a", "Build", ".github/workflows/build.yml", "main", 1, "url")
        error = subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 410: Gone\n")
        with tempfile.TemporaryDirectory() as work_dir, mock.patch.object(find, "write_run_files", side_effect=error):
            find.prepare(failure, f"{work_dir}/1")
        self.assertEqual(failure.status, SKIPPED)
        self.assertIn("HTTP 410", failure.reason)

    def test_failed_steps_names_the_failed_jobs_and_steps(self):
        jobs = {
            "jobs": [
                {"name": "build", "conclusion": "failure", "steps": [
                    {"name": "Checkout", "conclusion": "success"},
                    {"name": "Push the image", "conclusion": "failure"},
                ]},
                {"name": "lint", "conclusion": "success", "steps": []},
                {"name": "deploy", "conclusion": "timed_out", "steps": []},
            ]
        }  # fmt: skip
        with mock.patch.object(find, "run_json", return_value=jobs):
            names = find.failed_steps("smarter-sh/a", 1)
        self.assertEqual(names, ["build / Push the image", "deploy"])

    def test_log_tail_keeps_the_end(self):
        log = "\n".join(str(number) for number in range(find.MAX_LOG_LINES + 10))
        tail = find.log_tail(log)
        self.assertTrue(tail.startswith("[the log's first 10 lines are left out]"))
        self.assertTrue(tail.rstrip().endswith(str(find.MAX_LOG_LINES + 9)))
        self.assertEqual(find.log_tail("short\n"), "short\n")


if __name__ == "__main__":
    unittest.main()
