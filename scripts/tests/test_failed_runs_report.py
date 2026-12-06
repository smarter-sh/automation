"""Tests of scripts/failed_runs/report.py and failed_run_fix.py's report command: the summary and the Slack message."""

import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout

from failed_runs import failed_run_fix, report
from failed_runs.common import (
    ERROR,
    NEEDS_PERSON,
    PR_EXISTS,
    PR_OPENED,
    SKIPPED,
    TRANSIENT,
    WOULD_OPEN,
    Failure,
)
from result_files import save_results

RUN_URL = "https://github.com/smarter-sh/automation/actions/runs/1"


def failure(repository, status, pull_request_url="", reason="", workflow="Build"):
    """A failure that ended with a status."""
    found = Failure(repository, workflow, ".github/workflows/build.yml", "main", 5, "https://run/5", status=status)
    found.pull_request_url = pull_request_url
    found.reason = reason
    return found


class TestSlack(unittest.TestCase):
    def test_a_clean_day_says_so(self):
        message = report.slack_message([], RUN_URL, 25, dry_run=False)
        self.assertIn("no workflow outside the tests failed in the last 25 hours", message)
        self.assertIn(RUN_URL, message)

    def test_lists_the_pull_request_urls_first(self):
        failures = [
            failure("smarter-sh/a", NEEDS_PERSON, reason="the PAT expired"),
            failure("smarter-sh/b", PR_OPENED, "https://github.com/smarter-sh/b/pull/1"),
            failure("smarter-sh/c", PR_EXISTS, "https://github.com/smarter-sh/c/pull/2"),
            failure("smarter-sh/d", TRANSIENT),
            failure("smarter-sh/e", SKIPPED, reason="over this run's limit of 5 fixes"),
        ]
        message = report.slack_message(failures, RUN_URL, 25, dry_run=False)
        lines = message.splitlines()
        self.assertIn("5 failed workflows in 5 repositories", lines[0])
        pull_requests = lines.index("*Pull requests*")
        self.assertTrue(lines[pull_requests + 1].startswith("• https://github.com/smarter-sh/b/pull/1 (new:"))
        self.assertTrue(lines[pull_requests + 2].startswith("• https://github.com/smarter-sh/c/pull/2 (still open:"))
        self.assertIn("*Needs a person*", lines)
        self.assertIn("smarter-sh/a <https://run/5|Build> on main: the PAT expired", message)
        self.assertIn("*Transient, re-run it*", lines)
        self.assertIn("*Not looked at*", lines)
        self.assertNotIn("*Errors*", lines)

    def test_escapes_names_from_github(self):
        message = report.slack_message([failure("smarter-sh/a", TRANSIENT, workflow="<!channel>")], RUN_URL, 25, False)
        self.assertNotIn("<!channel>", message)
        self.assertIn("&lt;!channel&gt;", message)

    def test_a_dry_run_names_the_pull_requests_it_would_open(self):
        message = report.slack_message([failure("smarter-sh/a", WOULD_OPEN)], RUN_URL, 25, dry_run=True)
        self.assertIn("(dry run)", message)
        self.assertIn("• would open one for smarter-sh/a", message)


class TestSummary(unittest.TestCase):
    def test_has_a_row_per_failure_and_the_diagnoses(self):
        opened = failure("smarter-sh/a", PR_OPENED, "https://github.com/smarter-sh/a/pull/1")
        opened.diagnosis = "## Why\nNode 18 is gone."
        opened.cost_usd = 1.25
        opened.change_summary = "1 files, +1 -1"
        page = report.summary(
            [opened, failure("smarter-sh/b", ERROR, reason="Claude Code didn't finish")], RUN_URL, 25, False
        )
        self.assertIn(
            "| smarter-sh/a | Build | main | [#5](https://run/5) | pull request opened 1 files, +1 -1 |", page
        )
        self.assertIn("error (Claude Code didn't finish)", page)
        self.assertIn("<details><summary>smarter-sh/a: Build on main ($1.25)</summary>", page)
        self.assertIn("Claude Code cost $1.25", page)

    def test_has_errors(self):
        self.assertTrue(report.has_errors([failure("smarter-sh/a", ERROR)]))
        self.assertFalse(report.has_errors([failure("smarter-sh/a", NEEDS_PERSON)]))


class TestReportCommand(unittest.TestCase):
    def run_report(self, folder, failures_path):
        summary_path = os.path.join(folder, "summary.md")
        output = io.StringIO()
        with redirect_stdout(output):
            status = failed_run_fix.main(
                ["report", "--failures", failures_path, "--run-url", RUN_URL, "--summary", summary_path]
            )
        return status, output.getvalue()

    def test_fails_when_find_saved_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            status, message = self.run_report(folder, os.path.join(folder, "missing.json"))
        self.assertEqual(status, 1)
        self.assertIn("couldn't be listed", message)

    def test_fails_on_errors_only(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "failures.json")
            save_results([failure("smarter-sh/a", NEEDS_PERSON)], path)
            self.assertEqual(self.run_report(folder, path)[0], 0)
            save_results([failure("smarter-sh/a", ERROR)], path)
            self.assertEqual(self.run_report(folder, path)[0], 1)


if __name__ == "__main__":
    unittest.main()
