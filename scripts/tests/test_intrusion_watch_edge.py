"""Test scripts/intrusion_watch/edge.py: the ingress's access log.

kubectl is never run.

The addresses are from the ranges reserved for documentation (RFC 5737).
"""

import subprocess
import unittest
from datetime import datetime, timezone
from unittest import mock

from intrusion_watch import edge
from intrusion_watch.app_log import OUTCOMES
from pod_log import loki as loki_api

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


class RefusedTest(unittest.TestCase):
    """The probes that the ingress refuses itself are the environment's, and are given as probes."""

    def test_refusals(self):
        refusing = "traefik-probe-paths-smarter-ubc-prod-websecure-0a1b2c3d4e@kubernetescrd"
        another = "traefik-probe-paths-smarter-ubc-alpha-web-0a1b2c3d4e@kubernetescrd"
        text = "\n".join(
            [
                line("203.0.113.7", "07:16:29", "/.ENV?x=1", router=refusing).replace('" 404 ', '" 403 '),
                line("203.0.113.8", "07:16:30", "/.env", router=another),
                line("203.0.113.9", "07:16:31", "/.env"),
            ]
        )
        log = edge.parse(text, "smarter-ubc-prod", START, END)
        self.assertEqual([probe.ip for probe in log.probes], ["203.0.113.7", "203.0.113.9"])
        refused = edge.refusals(log)
        self.assertEqual(len(refused), 1)
        probe = refused[0]
        self.assertEqual(probe.outcome, "edge")
        self.assertIn(probe.outcome, OUTCOMES)
        self.assertEqual(probe.target, "/.ENV?x=1")
        self.assertEqual(probe.path, "/.env")
        self.assertEqual(probe.status, 403)
        self.assertEqual(probe.method, "GET")
        self.assertEqual(probe.time, nanoseconds(log.probes[0].time))

    def test_a_namespace_that_begins_like_another(self):
        router = "traefik-probe-paths-smarter-ubc-prod-web-0a1b2c3d4e@kubernetescrd"
        self.assertFalse(edge.is_refusing_router(router, "smarter-ubc"))

    def test_only_the_last_forwarded_address_is_believed(self):
        for client in ("198.51.100.9, 203.0.113.7", "un[known, 203.0.113.7"):
            log = edge.parse(line(client, "07:16:29", "/.env"), "smarter-ubc-prod", START, END)
            self.assertEqual(log.probes[0].ip, "203.0.113.7")


class ReadTest(unittest.TestCase):
    """Without the ingress Loki, the log is read with kubectl; kubectl's failures are reported, not raised."""

    def setUp(self):
        no_loki = edge.EdgeLog(error="the ingress Loki: kubectl port-forward stopped")
        patcher = mock.patch.object(edge, "read_from_ingress_loki", return_value=no_loki)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_reads_the_log(self):
        completed = subprocess.CompletedProcess([], 0, stdout=line("203.0.113.7", "07:16:29", "/.env"), stderr="")
        with mock.patch.object(edge.subprocess, "run", return_value=completed) as run:
            log = edge.read("context", "smarter-ubc-prod", START, END)
        self.assertEqual(len(log.probes), 1)
        self.assertIn("port-forward stopped", log.loki_error)
        command = run.call_args.args[0]
        self.assertIn("2026-12-10T06:00:00Z", command)
        self.assertIn("--tail=-1", command)

    def test_a_failure_is_an_error(self):
        completed = subprocess.CompletedProcess([], 1, stdout="", stderr="Forbidden")
        with mock.patch.object(edge.subprocess, "run", return_value=completed):
            log = edge.read("context", "smarter-ubc-prod", START, END)
        self.assertIn("status 1", log.error)
        self.assertEqual(log.probes, [])


class FakeLoki:
    """The ingress Loki's api, with the lines it holds: (Unix nanoseconds, text)."""

    def __init__(self, lines: list[tuple[int, str]], fail: bool = False):
        self.lines = lines
        self.fail = fail

    def streams(self, namespace, start, end):
        if self.fail:
            raise loki_api.LokiError("Loki answered HTTP 500 to /loki/api/v1/series")
        return [loki_api.Stream(component="unknown", pod="traefik-0")]

    def read(self, stream, namespace, start, end):
        for line_time, text in self.lines:
            if start <= line_time < end:
                stream.lines.append((line_time, text))

    def get(self, path, params):
        start = int(params["start"])
        end = int(params["end"])
        values = []
        for line_time, text in self.lines:
            if start <= line_time < end:
                values.append([str(line_time), text])
        return {"status": "success", "data": {"result": [{"stream": {}, "values": values[:1]}]}}


def nanoseconds(when: datetime) -> int:
    """A time as Loki gives it."""
    return loki_api.nanoseconds(when)


class LokiReadTest(unittest.TestCase):
    """The ingress Loki is read first; kubectl is never run when it answers."""

    def read(self, fake: FakeLoki) -> edge.EdgeLog:
        """Read the period through a faked port-forward to a fake Loki."""
        process = mock.Mock(spec=subprocess.Popen)
        with (
            mock.patch.object(edge.loki_api, "free_port", return_value=41234),
            mock.patch.object(edge.loki_api, "open_port_forward", return_value=process) as forward,
            mock.patch.object(edge.loki_api, "wait_until_ready"),
            mock.patch.object(edge.loki_api, "close_port_forward") as close,
            mock.patch.object(edge.loki_api, "Loki", return_value=fake),
            mock.patch.object(edge, "read_with_kubectl") as kubectl,
        ):
            kubectl.return_value = edge.EdgeLog(error="kubectl logs exited with status 1")
            log = edge.read("context", "smarter-ubc-prod", START, END)
        self.forward_args = forward.call_args
        self.kubectl = kubectl
        close.assert_called_once_with(process)
        return log

    def test_reads_the_probes_from_loki(self):
        probe_time = datetime(2026, 12, 10, 7, 16, 29, tzinfo=timezone.utc)
        before = datetime(2026, 12, 9, 22, 0, tzinfo=timezone.utc)
        fake = FakeLoki(
            [
                (nanoseconds(before), line("198.51.100.9", "00:00:00", "/.git/HEAD").replace("10/Dec", "09/Dec")),
                (nanoseconds(probe_time), line("203.0.113.7", "07:16:29", "/.env")),
            ]
        )
        log = self.read(fake)
        self.assertEqual(log.error, "")
        self.assertEqual(log.loki_error, "")
        self.assertEqual(len(log.probes), 1)
        self.assertEqual(log.probes[0].ip, "203.0.113.7")
        # a line before the period: Loki ran then, so it covers the whole period.
        self.assertEqual(log.first_line, START)
        self.kubectl.assert_not_called()
        self.assertEqual(self.forward_args.args[1], "traefik")
        self.assertEqual(self.forward_args.kwargs["service"], "service/ingress-loki")

    def test_a_loki_without_earlier_lines_covers_from_its_first(self):
        probe_time = datetime(2026, 12, 10, 9, 0, 0, tzinfo=timezone.utc)
        fake = FakeLoki([(nanoseconds(probe_time), line("203.0.113.7", "09:00:00", "/.env"))])
        log = self.read(fake)
        self.assertEqual(log.first_line, probe_time)

    def test_a_loki_failure_falls_back_to_kubectl(self):
        log = self.read(FakeLoki([], fail=True))
        self.kubectl.assert_called_once()
        self.assertIn("HTTP 500", log.loki_error)
        self.assertIn("status 1", log.error)

    def test_network_of_ipv6_and_garbage(self):
        self.assertEqual(edge.network_of("2001:db8::1"), "2001:db8::/32")
        self.assertEqual(edge.network_of("not-an-ip"), "not-an-ip")


if __name__ == "__main__":
    unittest.main()
