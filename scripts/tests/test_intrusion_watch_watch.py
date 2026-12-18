"""Test scripts/intrusion_watch/watch.py, the steps that the intrusion watch workflow runs.

Loki, kubectl and Slack are never reached: ``read_loki``, ``edge.read``, ``post`` and the clock are replaced.
"""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from intrusion_watch import watch
from intrusion_watch.app_log import Probe
from intrusion_watch.edge import EdgeLog, EdgeProbe

NOW = datetime(2026, 12, 10, 12, 40, tzinfo=timezone.utc)
SECOND = 1_000_000_000
BURST_START = int(datetime(2026, 12, 10, 7, 16, tzinfo=timezone.utc).timestamp()) * SECOND


def probe(offset: int, path: str, outcome: str = "blocked", category: str = "secrets") -> Probe:
    """A probe, ``offset`` seconds after 07:16 UTC."""
    return Probe(BURST_START + offset * SECOND, "smarter-api", "GET", path, path, 404, category, outcome)


PROBES = [
    probe(0, "/.env"),
    probe(5, "/.git/config"),
    probe(10, "/.aws/credentials"),
    probe(15, "/global-protect/login.esp", "unrecognized", "vpn-login"),
]
EDGE_LOG = EdgeLog(
    probes=[
        EdgeProbe(
            datetime(2026, 12, 10, 7, 16, 1, tzinfo=timezone.utc),
            "203.0.113.7",
            "203.0.0.0/16",
            "/.env",
            404,
            "",
            "secrets",
            True,
        ),
    ],
    first_line=datetime(2026, 12, 10, 6, 0, 30, tzinfo=timezone.utc),
)


class PeriodTest(unittest.TestCase):
    """The period is the last whole one, whenever the run starts."""

    def test_last_whole_period(self):
        start, end = watch.period(NOW, 6, "")
        self.assertEqual(start, datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))
        self.assertEqual(end, datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc))

    def test_just_after_midnight(self):
        start, _end = watch.period(datetime(2026, 12, 10, 0, 37, tzinfo=timezone.utc), 6, "")
        self.assertEqual(start, datetime(2026, 12, 9, 18, 0, tzinfo=timezone.utc))

    def test_a_chosen_end(self):
        start, end = watch.period(NOW, 6, "2026-12-09T18:00:00Z")
        self.assertEqual(start.hour, 12)
        self.assertEqual(end.day, 9)


class StepsTest(unittest.TestCase):
    """The steps run in a temporary folder, with the clock fixed and the cluster faked."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name)
        self.state = self.path / "state" / "state.json"
        self.results = self.path / "results.json"
        self.output = self.path / "output.txt"
        self.summary = self.path / "summary.md"
        patcher = mock.patch.object(watch, "now", return_value=NOW)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_step(self, argv: list[str], environ: dict | None = None) -> tuple[int, str]:
        """Run a step; return its exit code and output."""
        out = io.StringIO()
        with mock.patch.dict("os.environ", environ or {}, clear=True), redirect_stdout(out):
            code = watch.main(argv)
        return code, out.getvalue()

    def probe(self, earlier: list | None = None) -> tuple[int, str]:
        """Run the probe step on the fake logs."""
        loki_answer = (PROBES, earlier or [], 9, 4210)
        argv = [
            "probe",
            "--context",
            "ctx",
            "--namespace",
            "smarter-ubc-prod",
            "--state",
            str(self.state),
            "--results",
            str(self.results),
            "--github-output",
            str(self.output),
        ]
        with (
            mock.patch.object(watch, "read_loki", return_value=loki_answer),
            mock.patch.object(watch.edge, "read", return_value=EDGE_LOG),
        ):
            return self.run_step(argv)

    def test_probe_writes_results_state_and_outputs(self):
        code, out = self.probe()
        self.assertEqual(code, 0)
        self.assertIn("found 4 probe(s) in 1 burst(s)", out)
        self.assertNotIn("203.0.113.7", out)
        self.assertEqual(self.output.read_text(encoding="utf-8"), "probes=4\nreview=true\n")
        results = json.loads(self.results.read_text(encoding="utf-8"))
        burst = results["bursts"][0]
        self.assertEqual(burst["sources"]["ips"], {"203.0.113.7": 1})
        self.assertTrue(burst["campaign"]["is_new"])
        self.assertEqual(results["gaps"], {"unrecognized:vpn-login": ["/global-protect/login.esp"]})
        self.assertEqual(results["edge"]["coverage_minutes"], 360)
        state_text = self.state.read_text(encoding="utf-8")
        self.assertNotIn("203.0.113.7", state_text)
        self.assertIn("203.0.0.0/16", state_text)

    def test_a_burst_that_only_the_edge_saw_is_reported(self):
        edge_probes = []
        for second in range(3):
            time = datetime(2026, 12, 10, 9, 0, second, tzinfo=timezone.utc)
            edge_probe = EdgeProbe(
                time, "203.0.113.9", "203.0.0.0/16", f"/.env.{second}", 403, "", "secrets", True, refused=True
            )
            edge_probes.append(edge_probe)
        edge_log = EdgeLog(probes=edge_probes, first_line=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc))
        with mock.patch(f"{__name__}.EDGE_LOG", edge_log):
            _code, out = self.probe()
        self.assertIn("found 7 probe(s) in 2 burst(s)", out)
        results = json.loads(self.results.read_text(encoding="utf-8"))
        burst = results["bursts"][1]
        self.assertEqual(burst["outcomes"], {"edge": 3})
        self.assertEqual(burst["sources"]["ips"], {"203.0.113.9": 3})

    def test_second_run_knows_the_campaign_and_the_review(self):
        self.probe()
        self.run_step(["reviewed", "--state", str(self.state), "--results", str(self.results)])
        self.output.unlink()
        self.probe()
        self.assertEqual(self.output.read_text(encoding="utf-8"), "probes=4\nreview=false\n")
        results = json.loads(self.results.read_text(encoding="utf-8"))
        self.assertFalse(results["bursts"][0]["campaign"]["is_new"])

    def test_first_run_learns_earlier_bursts(self):
        earlier = [probe(-90000, "/.env"), probe(-89990, "/.git/config"), probe(-89980, "/.aws/credentials")]
        _code, out = self.probe(earlier)
        self.assertIn("learned 1 earlier burst(s)", out)
        results = json.loads(self.results.read_text(encoding="utf-8"))
        self.assertFalse(results["bursts"][0]["campaign"]["is_new"])

    def test_facts_hold_no_address(self):
        self.probe()
        facts = self.path / "facts" / "facts.json"
        self.run_step(["facts", "--results", str(self.results), "--facts", str(facts)])
        facts_text = facts.read_text(encoding="utf-8")
        self.assertNotIn("203.0.113.7", facts_text)
        self.assertIn('"address_count": 1', facts_text)

    def test_post(self):
        self.probe()
        argv = [
            "post",
            "--results",
            str(self.results),
            "--channel",
            "smarter",
            "--where",
            "ubc.example.com",
            "--run-url",
            "https://run",
            "--summary",
            str(self.summary),
        ]
        with mock.patch.object(watch, "post", return_value={"ok": True}) as slack:
            code, out = self.run_step(argv, {"SLACK_BOT_TOKEN": "xoxb-test"})
        self.assertEqual(code, 0)
        self.assertIn("posted to smarter", out)
        channel, text, _token = slack.call_args.args
        self.assertEqual(channel, "smarter")
        self.assertIn("203.0.113.7", text)
        summary = self.summary.read_text(encoding="utf-8")
        self.assertNotIn("203.0.113.7", summary)

    def test_post_dry_run_and_no_token(self):
        self.probe()
        base = ["post", "--results", str(self.results), "--channel", "c", "--where", "w", "--run-url", "u"]
        with mock.patch.object(watch, "post") as slack:
            _code, dry = self.run_step([*base, "--dry-run"], {"SLACK_BOT_TOKEN": "xoxb-test"})
            _code, no_token = self.run_step(base)
        slack.assert_not_called()
        self.assertNotIn("203.0.113.7", dry)
        self.assertIn("SLACK_BOT_TOKEN is not set", no_token)

    def test_post_slack_refuses(self):
        self.probe()
        argv = ["post", "--results", str(self.results), "--channel", "c", "--where", "w", "--run-url", "u"]
        with mock.patch.object(watch, "post", side_effect=RuntimeError("not_in_channel")):
            code, out = self.run_step(argv, {"SLACK_BOT_TOKEN": "xoxb-test"})
        self.assertEqual(code, 1)
        self.assertIn("not_in_channel", out)

    def test_probe_fails_when_loki_cannot_be_read(self):
        argv = ["probe", "--context", "c", "--namespace", "n", "--state", str(self.state)]
        argv += ["--results", str(self.results)]
        error = watch.pod_log_loki.LokiError("down")
        with mock.patch.object(watch, "read_loki", side_effect=error):
            code, out = self.run_step(argv)
        self.assertEqual(code, 1)
        self.assertIn("could not be read from Loki", out)


class CoverageTest(unittest.TestCase):
    """The ingress's log covers the period from its first line."""

    def test_coverage(self):
        start = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)
        end = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
        late = EdgeLog(first_line=datetime(2026, 12, 10, 10, 46, tzinfo=timezone.utc))
        self.assertEqual(watch.coverage_minutes(late, start, end), 74)
        self.assertEqual(watch.coverage_minutes(EdgeLog(error="x"), start, end), 0)
        self.assertEqual(watch.coverage_minutes(EDGE_LOG, start, end), 360)


if __name__ == "__main__":
    unittest.main()
