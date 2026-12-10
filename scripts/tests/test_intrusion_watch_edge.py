"""Test scripts/intrusion_watch/edge.py: the ingress's access log.

kubectl is never run.

The addresses are from the ranges reserved for documentation (RFC 5737).
"""

import subprocess
import unittest
from datetime import datetime, timezone
from unittest import mock

from intrusion_watch import edge

START = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)
END = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
ROUTER = "smarter-ubc-prod-api-ubc-example-com@kubernetes"


def line(ip: str, time: str, target: str, router: str = ROUTER, agent: str = "-") -> str:
    """One access line of Traefik's."""
    return (
        f'{ip} - - [10/Dec/2026:{time} +0000] "GET {target} HTTP/1.1" 404 19 "-" "{agent}" 1043298 '
        f'"{router}" "http://192.0.2.1:8000" 3ms'
    )


class ParseTest(unittest.TestCase):
    """Probes for the environment's hosts are kept, with their sources."""

    def test_a_probe_for_the_environment(self):
        text = line("203.0.113.7", "07:16:29", "/.env", agent="zgrab/0.x")
        log = edge.parse(text, "smarter-ubc-prod", START, END)
        self.assertEqual(len(log.probes), 1)
        probe = log.probes[0]
        self.assertEqual(probe.ip, "203.0.113.7")
        self.assertEqual(probe.network, "203.0.0.0/16")
        self.assertEqual(probe.agent, "zgrab/0.x")
        self.assertEqual(probe.category, "secrets")
        self.assertTrue(probe.routed)
        self.assertEqual(log.first_line, datetime(2026, 12, 10, 7, 16, 29, tzinfo=timezone.utc))

    def test_unrouted_requests_are_kept_as_such(self):
        log = edge.parse(line("198.51.100.4", "07:00:00", "/.env", router="-"), "smarter-ubc-prod", START, END)
        self.assertFalse(log.probes[0].routed)

    def test_other_sites_and_other_requests_are_left_out(self):
        text = "\n".join(
            [
                line("203.0.113.7", "07:00:00", "/wp-login.php", router="blog-www-example-org@kubernetes"),
                line("203.0.113.7", "07:00:01", "/api/v1/cli/apply/"),
                "2026-12-10T07:00:02Z ERR Cannot create service",
            ]
        )
        log = edge.parse(text, "smarter-ubc-prod", START, END)
        self.assertEqual(log.probes, [])
        self.assertEqual(log.first_line, datetime(2026, 12, 10, 7, 0, tzinfo=timezone.utc))

    def test_lines_outside_the_period_are_left_out(self):
        log = edge.parse(line("203.0.113.7", "12:00:00", "/.env"), "smarter-ubc-prod", START, END)
        self.assertEqual(log.probes, [])
        self.assertIsNone(log.first_line)

    def test_a_dash_user_agent_is_empty(self):
        log = edge.parse(line("203.0.113.7", "07:00:00", "/.env"), "smarter-ubc-prod", START, END)
        self.assertEqual(log.probes[0].agent, "")


class ReadTest(unittest.TestCase):
    """Kubectl's failures are reported, not raised."""

    def test_reads_the_log(self):
        completed = subprocess.CompletedProcess([], 0, stdout=line("203.0.113.7", "07:16:29", "/.env"), stderr="")
        with mock.patch.object(edge.subprocess, "run", return_value=completed) as run:
            log = edge.read("context", "smarter-ubc-prod", START, END)
        self.assertEqual(len(log.probes), 1)
        command = run.call_args.args[0]
        self.assertIn("2026-12-10T06:00:00Z", command)
        self.assertIn("--tail=-1", command)

    def test_a_failure_is_an_error(self):
        completed = subprocess.CompletedProcess([], 1, stdout="", stderr="Forbidden")
        with mock.patch.object(edge.subprocess, "run", return_value=completed):
            log = edge.read("context", "smarter-ubc-prod", START, END)
        self.assertIn("status 1", log.error)
        self.assertEqual(log.probes, [])

    def test_network_of_ipv6_and_garbage(self):
        self.assertEqual(edge.network_of("2001:db8::1"), "2001:db8::/32")
        self.assertEqual(edge.network_of("not-an-ip"), "not-an-ip")


if __name__ == "__main__":
    unittest.main()
