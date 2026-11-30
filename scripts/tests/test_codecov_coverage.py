"""Tests of codecov_coverage.py: reading a branch's coverage from Codecov's API, without the network.

Run from the repository's root::

    python3 -m unittest discover -s scripts/tests -t scripts
"""

import io
import json
import unittest
import urllib.error
from unittest import mock

import codecov_coverage as codecov

ANSWER = {
    "name": "main",
    "head_commit": {
        "commitid": "599fe25",
        "totals": {"files": 2098, "lines": 158510, "hits": 154597, "misses": 3913, "coverage": 97.53},
    },
}
"""Codecov's answer about a branch, trimmed."""


class FakeResponse(io.BytesIO):
    """Stands in for urlopen()'s response: a context manager with read()."""


def answering(answer):
    """Make an opener that answers every request with ``answer``, as JSON, and records the request."""
    body = json.dumps(answer).encode()
    opener = mock.Mock(return_value=FakeResponse(body))
    return opener


def failing(error):
    """Make an opener that raises ``error``."""
    return mock.Mock(side_effect=error)


def http_error(code):
    """Make the HTTPError that urlopen() raises for an HTTP status."""
    return urllib.error.HTTPError("https://api.codecov.io/x", code, "error", {}, None)


class TestBranchCoverage(unittest.TestCase):
    """Reading a branch's coverage: branch_coverage() and coverage_from_answer()."""

    def test_reads_totals(self):
        opener = answering(ANSWER)
        coverage = codecov.branch_coverage("smarter-sh/smarter", "main", opener=opener)
        self.assertEqual(coverage, codecov.Coverage(percent=97.53, lines=158510, hits=154597))
        request = opener.call_args.args[0]
        self.assertEqual(
            request.full_url, "https://api.codecov.io/api/v2/github/smarter-sh/repos/smarter/branches/main/"
        )

    def test_branch_is_quoted(self):
        url = codecov.branch_url("smarter-sh/smarter", "feature/x y")
        self.assertTrue(url.endswith("/repos/smarter/branches/feature%2Fx%20y/"))

    def test_no_report_is_quiet(self):
        with mock.patch("sys.stderr", io.StringIO()) as stderr:
            coverage = codecov.branch_coverage("smarter-sh/a", "main", opener=failing(http_error(404)))
        self.assertIsNone(coverage)
        self.assertEqual(stderr.getvalue(), "")

    def test_other_http_error_is_reported(self):
        with mock.patch("sys.stderr", io.StringIO()) as stderr:
            coverage = codecov.branch_coverage("smarter-sh/a", "main", opener=failing(http_error(503)))
        self.assertIsNone(coverage)
        self.assertIn("HTTP 503", stderr.getvalue())

    def test_unreachable(self):
        error = urllib.error.URLError("no route")
        with mock.patch("sys.stderr", io.StringIO()) as stderr:
            coverage = codecov.branch_coverage("smarter-sh/a", "main", opener=failing(error))
        self.assertIsNone(coverage)
        self.assertIn("couldn't reach Codecov", stderr.getvalue())

    def test_not_json(self):
        opener = mock.Mock(return_value=FakeResponse(b"<html>"))
        with mock.patch("sys.stderr", io.StringIO()) as stderr:
            coverage = codecov.branch_coverage("smarter-sh/a", "main", opener=opener)
        self.assertIsNone(coverage)
        self.assertIn("isn't JSON", stderr.getvalue())

    def test_answer_without_totals(self):
        self.assertIsNone(codecov.coverage_from_answer({"name": "main", "head_commit": {"totals": None}}))
        self.assertIsNone(codecov.coverage_from_answer({"name": "main", "head_commit": None}))
        self.assertIsNone(codecov.coverage_from_answer({"head_commit": {"totals": {"coverage": 0, "lines": 0}}}))
        self.assertIsNone(codecov.coverage_from_answer([]))


if __name__ == "__main__":
    unittest.main()
