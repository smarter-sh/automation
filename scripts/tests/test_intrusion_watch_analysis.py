"""Test scripts/intrusion_watch/analysis.py: bursts, their sources, the hints and the shortcomings."""

import collections
import unittest
from datetime import datetime, timezone

from intrusion_watch.analysis import (
    Sources,
    attach_sources,
    gap_signatures,
    hostname_hint,
    purpose_hints,
    source_hint,
    split_bursts,
    tool_hints,
)
from intrusion_watch.app_log import Probe
from intrusion_watch.edge import EdgeLog, EdgeProbe

T0 = int(datetime(2026, 12, 10, 7, 0, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
SECOND = 1_000_000_000


def probe(seconds: int, path: str = "/.env", outcome: str = "blocked", category: str = "secrets") -> Probe:
    """A probe, ``seconds`` after 07:00 UTC."""
    return Probe(
        time=T0 + seconds * SECOND,
        component="smarter-api",
        method="GET",
        target=path,
        path=path,
        status=404,
        category=category,
        outcome=outcome,
    )


def edge_probe(seconds: int, ip: str, agent: str = "", routed: bool = True) -> EdgeProbe:
    """A probe as the ingress saw it."""
    time = datetime.fromtimestamp(T0 / 1_000_000_000 + seconds, tz=timezone.utc)
    return EdgeProbe(
        time=time,
        ip=ip,
        network=ip.rsplit(".", 2)[0] + ".0.0/16",
        target="/.env",
        status=404,
        agent=agent,
        category="secrets",
        routed=routed,
    )


class SplitTest(unittest.TestCase):
    """Probes close together are one burst; short series are strays."""

    def test_bursts_and_strays(self):
        probes = [probe(0), probe(30), probe(60), probe(1000), probe(5000), probe(5010), probe(5020), probe(5030)]
        bursts, strays = split_bursts(list(reversed(probes)))
        self.assertEqual([len(burst.probes) for burst in bursts], [3, 4])
        self.assertEqual(len(strays), 1)
        self.assertEqual(bursts[0].start.hour, 7)

    def test_sample_targets_are_distinct(self):
        bursts, _strays = split_bursts([probe(0, "/.env"), probe(1, "/.env"), probe(2, "/.git/config")])
        self.assertEqual(bursts[0].sample_targets(), ["/.env", "/.git/config"])
        self.assertEqual(bursts[0].paths, ["/.env", "/.git/config"])


class SourcesTest(unittest.TestCase):
    """The ingress's probes around a burst are its sources."""

    def test_attach_sources(self):
        bursts, _strays = split_bursts([probe(100), probe(110), probe(120)])
        edge_log = EdgeLog(
            probes=[
                edge_probe(100, "203.0.113.7", agent="zgrab/0.x"),
                edge_probe(110, "198.51.100.4"),
                edge_probe(115, "192.0.2.9", routed=False),
                edge_probe(900, "192.0.2.10"),
            ],
            first_line=datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc),
        )
        attach_sources(bursts[0], edge_log)
        sources = bursts[0].sources
        self.assertTrue(sources.covered)
        self.assertEqual(set(sources.ips), {"203.0.113.7", "198.51.100.4"})
        self.assertEqual(len(sources.networks), 2)
        self.assertIn("distributed", source_hint(sources))
        self.assertIn("zgrab2", tool_hints(sources.agents)[0])

    def test_uncovered_burst(self):
        bursts, _strays = split_bursts([probe(100), probe(110), probe(120)])
        edge_log = EdgeLog(probes=[], first_line=datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc))
        attach_sources(bursts[0], edge_log)
        self.assertFalse(bursts[0].sources.covered)
        self.assertEqual(source_hint(bursts[0].sources), "")

    def test_one_address(self):
        sources = Sources(
            covered=True, ips=collections.Counter({"203.0.113.7": 5}), networks=collections.Counter({"x": 5})
        )
        self.assertIn("single scanner", source_hint(sources))


class HintsTest(unittest.TestCase):
    """The hints name what a burst was after, and how it found us."""

    def test_purposes(self):
        hints = purpose_hints(collections.Counter({"vpn-login": 5, "secrets": 2}))
        self.assertIn("edge-device", hints[0])
        self.assertIn("credential", hints[1])

    def test_hostname_hint(self):
        self.assertIn(
            "Certificate Transparency", hostname_hint(collections.Counter({"rejected-host": 3, "blocked": 1}))
        )
        self.assertEqual(hostname_hint(collections.Counter({"blocked": 3})), "")


class GapsTest(unittest.TestCase):
    """Shortcomings are grouped by outcome and category, and long unthrottled bursts are one too."""

    def test_probe_outcomes(self):
        probes = [probe(0, "/wp-login.php", "unrecognized", "php"), probe(1, "/.env", "served"), probe(2)]
        gaps = gap_signatures(probes, [])
        self.assertEqual(gaps, {"unrecognized:php": ["/wp-login.php"], "served:secrets": ["/.env"]})

    def test_an_unthrottled_burst(self):
        probes = []
        for second in range(12):
            probes.append(probe(second, f"/.env.{second}", "rejected-host"))
        bursts, _strays = split_bursts(probes)
        gaps = gap_signatures(probes, bursts)
        self.assertIn("unthrottled:rejected-host", gaps)

    def test_probes_refused_at_the_edge_need_no_throttle(self):
        probes = []
        for second in range(12):
            probes.append(probe(second, f"/.env.{second}", "edge"))
        probes.append(probe(13, "/backup.zip", "blocked", "backup"))
        bursts, _strays = split_bursts(probes)
        self.assertEqual(gap_signatures(probes, bursts), {})

    def test_an_unthrottled_burst_is_named_after_the_platforms_answers(self):
        probes = []
        for second in range(30):
            outcome = "blocked" if second < 10 else "edge"
            probes.append(probe(second, f"/.env.{second}", outcome))
        bursts, _strays = split_bursts(probes)
        self.assertEqual(list(gap_signatures(probes, bursts)), ["unthrottled:blocked"])

    def test_a_throttled_burst_is_fine(self):
        probes = []
        for second in range(12):
            probes.append(probe(second, f"/.env.{second}"))
        probes.append(probe(13, "/.env", "throttled"))
        bursts, _strays = split_bursts(probes)
        self.assertEqual(gap_signatures(probes, bursts), {})


if __name__ == "__main__":
    unittest.main()
