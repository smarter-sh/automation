"""Test scripts/intrusion_watch/report.py: the Slack message, and the public summary."""

import unittest

from intrusion_watch.report import message, summary


def results(probes: int = 3, gaps: dict | None = None, hostile_path: str = "/.env") -> dict:
    """A probe's results, with one burst from one address."""
    burst = {
        "start": "2026-12-10T07:15:58+00:00",
        "end": "2026-12-10T07:16:51+00:00",
        "count": probes,
        "categories": {"secrets": probes},
        "outcomes": {"blocked": probes - 1, "throttled": 1},
        "sample_targets": [hostile_path, "/.git/config"],
        "paths": [hostile_path, "/.git/config"],
        "sources": {
            "covered": True,
            "ips": {"203.0.113.7": probes},
            "networks": {"203.0.0.0/16": probes},
            "agents": {"zgrab/0.x": probes},
        },
        "hints": {
            "source": "one address: a single scanner walking its list",
            "tools": ["zgrab2, an internet-wide scanner"],
            "purposes": ["credential harvesting"],
            "hostname": "",
        },
        "campaign": {
            "id": "C-abc123",
            "is_new": False,
            "first_seen": "2026-12-07T12:13:00+00:00",
            "previous_last_seen": "2026-12-09T05:48:00+00:00",
            "previous_sightings": 4,
            "networks": ["203.0.0.0/16"],
        },
    }
    bursts = [burst] if probes else []
    return {
        "window": {"start": "2026-12-10T06:00:00+00:00", "end": "2026-12-10T12:00:00+00:00", "minutes": 360},
        "pods": 9,
        "lines": 4210,
        "probes": probes,
        "categories": {"secrets": probes},
        "outcomes": {"blocked": probes},
        "bursts": bursts,
        "strays": {"count": 0, "categories": {}, "outcomes": {}, "sample_targets": []},
        "unrouted": {"probes": 0, "ips": 0},
        "edge": {"error": "", "coverage_minutes": 74},
        "gaps": gaps or {},
        "review_due": list(gaps or {}),
    }


class MessageTest(unittest.TestCase):
    """The message says everything that helps, safely."""

    def test_no_probe_no_message(self):
        self.assertIsNone(message(results(probes=0), "ubc.example.com", "https://run"))

    def test_the_bursts_details(self):
        text = message(results(), "ubc.example.com", "https://run", note="Looks like a zgrab sweep.")
        self.assertIn("*Burst 1* · 07:15:58–07:16:51 UTC · 3 probe(s)", text)
        self.assertIn("<https://www.abuseipdb.com/check/203.0.113.7|203.0.113.7>", text)
        self.assertIn("1 address(es) in 1 network(s)", text)
        self.assertIn("zgrab2", text)
        self.assertIn("*Yes*: campaign C-abc123, 4 earlier burst(s) since 2026-12-07", text)
        self.assertIn("covers only the last 74 of 360 minutes", text)
        self.assertIn(":shield: Every probe got a 4xx", text)
        self.assertIn("Analyst note", text)
        self.assertIn("<https://run|Workflow run>", text)

    def test_hostile_paths_are_escaped(self):
        text = message(results(hostile_path="/<!channel>`x`"), "ubc.example.com", "https://run")
        self.assertNotIn("<!channel>", text)
        self.assertIn("`/&lt;!channel&gt;'x'`", text)

    def test_shortcomings(self):
        gaps = {"unrecognized:vpn-login": ["/global-protect/login.esp"]}
        text = message(results(gaps=gaps), "ubc.example.com", "https://run")
        self.assertIn(":warning: *Shortcomings*", text)
        self.assertIn("Claude Code is reviewing", text)

    def test_unknown_campaign(self):
        data = results()
        data["bursts"][0]["campaign"] = None
        text = message(data, "ubc.example.com", "https://run")
        self.assertIn("Seen before? Can't tell", text)


class SummaryTest(unittest.TestCase):
    """The public summary holds counts and category names only."""

    def test_no_address_path_or_agent(self):
        text = summary(results(gaps={"unrecognized:php": ["/wp-login.php"]}), "ubc.example.com", dry_run=True)
        self.assertIn("Probe requests: 3", text)
        self.assertIn("dry run", text)
        self.assertIn("unrecognized:php", text)
        for secret in ("203.0.113.7", "203.0.0.0", "zgrab", "/.env", "/wp-login.php"):
            self.assertNotIn(secret, text)


if __name__ == "__main__":
    unittest.main()
