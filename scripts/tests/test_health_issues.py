"""Tests of scripts/health/issues.py, which keeps each repository's health-scan issue.

No test reaches GitHub: ``gh`` is replaced by :class:`FakeGitHub`.
"""

import io
import json
import subprocess  # nosec B404: only to build a CalledProcessError
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import github_cli
from health import issues, organization_health
from tests.health_fixtures import REPOSITORY

RUN_URL = "https://example.test/run"

OTHER = "smarter-sh/other"
"""A repository with no findings in these tests."""


def finding(repository: str = REPOSITORY, detail: str = "`actions/checkout@v4` is not pinned.") -> dict:
    """
    Build one finding, as :func:`health.common.add_finding` records it.

    :param repository: The finding's repository.
    :param detail: Its text.
    :returns: The finding.
    """
    return {
        "repository": repository,
        "category": "Unpinned action",
        "detail": detail,
        "url": f"https://github.com/{repository}/blob/main/.github/workflows/ci.yml",
        "path": ".github/workflows/ci.yml",
    }


def results(findings: list[dict], errors: dict | None = None) -> dict:
    """
    Build a workflow scan's results.

    :param findings: Its findings.
    :param errors: Its error counts, or None for a complete scan.
    :returns: The results.
    """
    return {"kind": "workflow", "repositories_scanned": 2, "findings": findings, "errors": errors or {}}


class FakeGitHub:
    """Answer the ``gh`` commands that :mod:`health.issues` runs, and record them."""

    def __init__(self, open_issue: dict | None = None, labeled: list | None = None, archived: bool = False):
        self.open_issue = open_issue
        self.labeled = labeled or []
        self.archived = archived
        self.calls = []
        self.bodies = []

    def __call__(self, *args: str, check: bool = True, input_text: str | None = None) -> str:
        self.calls.append(args)
        if input_text is not None:
            self.bodies.append(input_text)
        if args[:2] == ("gh", "api"):
            return json.dumps({"archived": self.archived})
        if args[:3] == ("gh", "issue", "list"):
            found = [self.open_issue] if self.open_issue else []
            return json.dumps(found)
        if args[:3] == ("gh", "search", "issues"):
            return json.dumps(self.labeled)
        if args[:3] == ("gh", "issue", "create"):
            return "https://github.com/smarter-sh/example/issues/7"
        return ""

    def ran(self, *prefix: str) -> list[tuple[str, ...]]:
        """
        List the commands that started with a prefix.

        :param prefix: The command's first words, e.g. ``("gh", "issue", "create")``.
        :returns: The matching commands.
        """
        count = len(prefix)
        return [call for call in self.calls if call[:count] == prefix]


def publish(scan_results: dict, fake: FakeGitHub) -> dict:
    """
    Run :func:`issues.publish_issues` against a fake ``gh``, with its log silenced.

    :param scan_results: The scan's results.
    :param fake: The fake ``gh``.
    :returns: The outcome.
    """
    with (
        mock.patch.object(github_cli, "run", fake),
        mock.patch.object(issues, "run", fake),
        mock.patch("sys.stderr", new_callable=io.StringIO),
    ):
        return issues.publish_issues(scan_results, RUN_URL)


class TestText(unittest.TestCase):
    """The issue's title and body."""

    def test_title_counts_findings(self):
        self.assertEqual(issues.issue_title("workflow", 3), "Workflow security hygiene: 3 finding(s)")

    def test_body_lists_findings_and_links_the_run(self):
        body = issues.issue_body(results([]), [finding()], RUN_URL)
        self.assertIn("- **Unpinned action** (`.github/workflows/ci.yml`): `actions/checkout@v4`", body)
        self.assertIn(RUN_URL, body)
        self.assertIn("`health-workflow`", body)

    def test_body_is_cut_at_the_limit(self):
        many = [finding()] * (issues.ISSUE_FINDINGS_LIMIT + 2)
        body = issues.issue_body(results([]), many, RUN_URL)
        self.assertIn("2 more finding(s) omitted.", body)

    def test_stale_body_states_the_threshold(self):
        stale_results = {"kind": "stale", "months": 2, "findings": [], "errors": {}}
        body = issues.issue_body(stale_results, [finding()], RUN_URL)
        self.assertIn("older than 2 month(s)", body)

    def test_mentions_are_quieted_but_action_references_are_not(self):
        self.assertEqual(issues.quiet_mentions("ping @someone"), "ping @​someone")
        self.assertEqual(issues.quiet_mentions("actions/checkout@v4"), "actions/checkout@v4")
        self.assertEqual(issues.quiet_mentions("`@scope/pkg`"), "`@scope/pkg`")


class TestPublish(unittest.TestCase):
    """Opening, updating and closing the issues."""

    def test_opens_an_issue_with_the_scan_label(self):
        fake = FakeGitHub()
        outcome = publish(results([finding()]), fake)
        created = fake.ran("gh", "issue", "create")
        self.assertEqual(len(created), 1)
        self.assertIn("health-workflow", created[0])
        self.assertEqual(len(fake.ran("gh", "label", "create")), 1)
        self.assertEqual(outcome["urls"], {REPOSITORY: "https://github.com/smarter-sh/example/issues/7"})
        self.assertEqual(outcome["failed"], 0)

    def test_a_later_run_updates_the_open_issue(self):
        open_issue = {"number": 3, "url": "https://github.com/smarter-sh/example/issues/3"}
        fake = FakeGitHub(open_issue=open_issue)
        outcome = publish(results([finding(), finding()]), fake)
        self.assertEqual(fake.ran("gh", "issue", "create"), [])
        edited = fake.ran("gh", "issue", "edit", "3")
        self.assertEqual(len(edited), 1)
        self.assertIn("Workflow security hygiene: 2 finding(s)", edited[0])
        self.assertEqual(outcome["urls"][REPOSITORY], open_issue["url"])

    def test_an_archived_repository_gets_no_issue(self):
        fake = FakeGitHub(archived=True)
        outcome = publish(results([finding()]), fake)
        self.assertEqual(fake.ran("gh", "issue", "create"), [])
        self.assertEqual(outcome["urls"], {})

    def test_closes_the_issue_of_a_repository_without_findings(self):
        labeled = [
            {"number": 4, "repository": {"nameWithOwner": OTHER}},
            {"number": 3, "repository": {"nameWithOwner": REPOSITORY}},
        ]
        fake = FakeGitHub(labeled=labeled)
        outcome = publish(results([finding()]), fake)
        closed = fake.ran("gh", "issue", "close")
        self.assertEqual(len(closed), 1)
        self.assertEqual(closed[0][3:6], ("4", "--repo", OTHER))
        self.assertEqual(outcome["closed"], 1)

    def test_an_incomplete_scan_closes_nothing(self):
        labeled = [{"number": 4, "repository": {"nameWithOwner": OTHER}}]
        fake = FakeGitHub(labeled=labeled)
        publish(results([], errors={"Workflow inventory (500)": 1}), fake)
        self.assertEqual(fake.ran("gh", "search"), [])
        self.assertEqual(fake.ran("gh", "issue", "close"), [])

    def test_a_failed_write_is_counted_and_logged_without_names(self):
        def failing(*args: str, check: bool = True, input_text: str | None = None) -> str:
            if args[:2] == ("gh", "api"):
                return json.dumps({"archived": False})
            raise subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 403: smarter-sh/example is secret")

        with (
            mock.patch.object(github_cli, "run", failing),
            mock.patch.object(issues, "run", failing),
            mock.patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            outcome = issues.publish_issues(results([finding()]), RUN_URL)
        log = stderr.getvalue()
        self.assertGreaterEqual(outcome["failed"], 1)
        self.assertIn("HTTP 403", log)
        self.assertNotIn("example", log)


class TestIssuesCommand(unittest.TestCase):
    """``organization_health.py issues`` saves the outcome with the results, and fails on a failed write."""

    def run_command(self, outcome: dict) -> tuple[int, dict]:
        """
        Run the ``issues`` command on saved results, with :func:`publish_issues` faked.

        :param outcome: What the fake returns.
        :returns: The exit status, and the results file as it was saved afterwards.
        """
        with tempfile.TemporaryDirectory() as directory:
            results_path = Path(directory) / "results.json"
            results_path.write_text(json.dumps(results([finding()])), encoding="utf-8")
            with mock.patch.object(organization_health, "publish_issues", return_value=outcome):
                status = organization_health.main(["issues", "--results", str(results_path), "--run-url", RUN_URL])
            saved = results_path.read_text(encoding="utf-8")
        return status, json.loads(saved)

    def test_saves_the_outcome(self):
        outcome = {"urls": {REPOSITORY: "https://example.test/issues/1"}, "closed": 0, "failed": 0}
        status, saved = self.run_command(outcome)
        self.assertEqual(status, 0)
        self.assertEqual(saved["issues"], outcome)
        self.assertEqual(len(saved["findings"]), 1)

    def test_fails_on_a_failed_write(self):
        status, _ = self.run_command({"urls": {}, "closed": 0, "failed": 1})
        self.assertEqual(status, 1)


if __name__ == "__main__":
    unittest.main()
