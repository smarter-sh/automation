"""Test scripts/intrusion_watch/app_log.py: the probes in the platform's logs, and how each was answered.

The lines are shaped like prod's, with a made-up LLMClient hostname.
"""

import unittest

from intrusion_watch.app_log import outcome, parse

SECOND = 1_000_000_000
BLOCKED = (
    "[2026-12-10 07:16:29] WARNING \x1b[1msmarter.lib.django.middleware.sensitive_files."
    "SmarterBlockSensitiveFilesMiddleware._inspect_request()\x1b[0m blocked sensitive request: /.env"
)
HOST_REJECTED = (
    "[2026-12-10 07:16:08] WARNING smarter.apps.llmclient.middleware.security.SmarterSecurityMiddleware."
    "process_request() https://example.0000-0000-0000.api.example.com/.env failed security tests."
)


def access(target: str, status: str) -> str:
    """An access line of uvicorn's."""
    return f'[2026-12-10 07:16:29] INFO "GET {target} HTTP/1.1" {status}'


class ParseTest(unittest.TestCase):
    """Each probe gets the outcome the logs show."""

    def test_blocked_by_the_sensitive_files_middleware(self):
        lines = [
            (1 * SECOND, BLOCKED),
            (1 * SECOND, "WARNING Not Found: /.env"),
            (1 * SECOND, access("/.env", "404 Not Found")),
        ]
        probes = parse("smarter-api", lines)
        self.assertEqual(len(probes), 1)
        self.assertEqual(probes[0].outcome, "blocked")
        self.assertEqual(probes[0].category, "secrets")
        self.assertEqual(probes[0].component, "smarter-api")

    def test_an_ordinary_404_is_unrecognized(self):
        probes = parse("smarter-api", [(1 * SECOND, access("/wp-login.php", "404 Not Found"))])
        self.assertEqual(probes[0].outcome, "unrecognized")

    def test_a_block_long_before_does_not_count(self):
        lines = [(1 * SECOND, BLOCKED), (10 * SECOND, access("/.env", "404 Not Found"))]
        probes = parse("smarter-api", lines)
        self.assertEqual(probes[0].outcome, "unrecognized")

    def test_one_block_matches_one_request(self):
        lines = [(1 * SECOND, BLOCKED), (1 * SECOND, access("/.env", "404")), (1 * SECOND, access("/.env", "404"))]
        outcomes = [probe.outcome for probe in parse("smarter-api", lines)]
        self.assertEqual(outcomes, ["blocked", "unrecognized"])

    def test_a_rejected_llmclient_host(self):
        lines = [(1 * SECOND, HOST_REJECTED), (1 * SECOND, access("/.env", "400 Bad Request"))]
        probes = parse("smarter-api", lines)
        self.assertEqual(probes[0].outcome, "rejected-host")

    def test_a_400_without_the_host_check_is_rejected(self):
        probes = parse("smarter-api", [(1 * SECOND, access("/.env", "400 Bad Request"))])
        self.assertEqual(probes[0].outcome, "rejected")

    def test_requests_that_are_not_probes_are_ignored(self):
        lines = [(1 * SECOND, access("/api/v1/cli/apply/", "200 OK")), (2 * SECOND, "INFO something else")]
        self.assertEqual(parse("smarter-api", lines), [])


class OutcomeTest(unittest.TestCase):
    """The status names the outcome."""

    def test_statuses(self):
        self.assertEqual(outcome(429, False), "throttled")
        self.assertEqual(outcome(403, False), "forbidden")
        self.assertEqual(outcome(405, False), "rejected")
        self.assertEqual(outcome(200, False), "served")
        self.assertEqual(outcome(302, False), "served")
        self.assertEqual(outcome(502, False), "error")
        self.assertEqual(outcome(418, False), "other")


if __name__ == "__main__":
    unittest.main()
