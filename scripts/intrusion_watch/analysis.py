#!/usr/bin/env python3
"""Group a period's probes into bursts, say where each came from, and what it was likely after.

A scanner sends its whole list of paths in a tight series: a :class:`Burst` is a run of probes with
no more than :data:`BURST_GAP_SECONDS` between two of them, across every pod. A burst of fewer than
:data:`MIN_BURST` probes is a stray: one-off requests, counted but not described.

The platform's logs (:mod:`intrusion_watch.app_log`) give the paths, times and outcomes of the probes
that reached it, and the ingress's log (:mod:`intrusion_watch.edge`) those of the probes that it
refused itself. The ingress's log also adds, where it reaches back far enough, the addresses, their
networks and the user agents. From those, :func:`source_hint`, :func:`tool_hints` and
:func:`purpose_hints` say what kind of scanner it was. They are hints, from public, well-known
patterns, never a certain attribution.

It uses only Python's standard library: ``collections.Counter`` counts, ``dataclasses`` writes the
classes, and ``datetime`` handles the times.
"""

import collections
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from intrusion_watch.app_log import GAP_OUTCOMES, Probe  # noqa: E402
from intrusion_watch.edge import REFUSED_OUTCOME, EdgeLog  # noqa: E402

BURST_GAP_SECONDS = 120
"""The longest pause between two probes of one burst."""

MIN_BURST = 3
"""The fewest probes that make a burst; fewer are strays."""

EDGE_MARGIN_SECONDS = 60
"""How far around a burst the ingress's probes are counted as its own."""

MAX_SAMPLE_PATHS = 6
"""The most of a burst's paths that its description shows."""

UNTHROTTLED_MIN = 10
"""The fewest probes in a burst that the platform should have slowed down: twice the sensitive files.

middleware's limit of 5.
"""

MAX_GAP_TARGETS = 20
"""The most examples of one shortcoming that are kept."""

TOOL_SIGNATURES = (
    ("zgrab", "zgrab2, an internet-wide scanner (research projects, and botnets that reuse it)"),
    ("nuclei", "Nuclei, ProjectDiscovery's vulnerability scanner"),
    ("l9explore", "LeakIX's l9explore, which indexes exposed files and services"),
    ("l9tcpid", "LeakIX's l9tcpid"),
    ("censysinspect", "Censys, an internet-wide search engine"),
    ("expanse", "Palo Alto Networks' Cortex Xpanse attack-surface scanner"),
    ("masscan", "masscan, a mass port and HTTP scanner"),
    ("nmap", "the Nmap scripting engine"),
    ("sqlmap", "sqlmap, an SQL injection tool"),
    ("wpscan", "WPScan, a WordPress scanner"),
    ("nikto", "Nikto, a web server scanner"),
    ("gobuster", "gobuster, a path brute-forcer"),
    ("ffuf", "ffuf, a path brute-forcer"),
    ("dirbuster", "DirBuster, a path brute-forcer"),
    ("hello, world", "a Mirai-family IoT botnet (its fixed user agent)"),
    ("hello world", "a Mirai-family IoT botnet (its fixed user agent)"),
    ("libredtail-http", "the RedTail cryptomining botnet"),
    ("custom-asynchttpclient", "a scripted async scanner often seen in .env harvesting"),
    ("go-http-client", "a script written in Go (generic)"),
    ("python-requests", "a Python script (generic)"),
    ("aiohttp", "a Python script (generic)"),
    ("curl/", "curl, by hand or in a script"),
)
"""Fragments of a user agent, lower-cased, and the tool they identify."""

PURPOSES = {
    "secrets": (
        "credential harvesting: .env, .git and cloud key files, which bots (e.g. Androxgh0st-style) "
        "mine for API and cloud keys to send spam or mine crypto"
    ),
    "vpn-login": (
        "an edge-device sweep: the login pages of VPN and firewall appliances (Palo Alto GlobalProtect, "
        "Cisco ASA, Ivanti/Pulse, Citrix NetScaler, Fortinet), looked for by initial-access brokers and "
        "botnets that exploit them"
    ),
    "php": "a WordPress and PHP sweep: login pages and vulnerable plugins, for brute-force and plugin exploits",
    "traversal": "an exploit attempt: path traversal to read system files",
    "injection": "an exploit attempt: code, command or SQL injection",
    "backup": "backup hunting: archives and database dumps left on the server",
    "other-stack": "stack fingerprinting: other platforms' scripts and admin pages",
}
"""What each category of probe is after, for people."""

HOSTNAME_HINT = (
    "it went for LLMClient hostnames, which are public: each one gets its own TLS certificate, and every "
    "certificate is published in the Certificate Transparency logs, which scanners watch for new names"
)
"""What it means when a burst's probes went to LLMClients' own hostnames."""


def hostname_hint(outcomes: collections.Counter) -> str:
    """
    Say how the scanner likely found its target, when most of a burst went to LLMClients' hostnames.

    :param outcomes: The burst's outcomes, counted.
    :returns: :data:`HOSTNAME_HINT`, or an empty string.
    """
    total = sum(outcomes.values())
    at_hostnames = outcomes["rejected-host"]
    if total and at_hostnames * 2 >= total:
        return HOSTNAME_HINT
    return ""


@dataclass
class Sources:
    """Where a burst came from, as far as the ingress's log tells."""

    covered: bool = False
    """Whether the ingress's log reaches back to the burst's start."""

    ips: collections.Counter = field(default_factory=collections.Counter)
    """Each address, and how many of the burst's probes it sent.

    Personal data: Slack only.
    """

    networks: collections.Counter = field(default_factory=collections.Counter)
    """Each network (/16), and how many probes came from it."""

    agents: collections.Counter = field(default_factory=collections.Counter)
    """Each user agent that Traefik kept, and how many probes sent it."""


@dataclass
class Burst:
    """A tight series of probes."""

    probes: list[Probe]
    """Its probes, oldest first."""

    sources: Sources = field(default_factory=Sources)
    """Where it came from."""

    @property
    def start(self) -> datetime:
        """The first probe's time, in UTC."""
        return nanoseconds_to_time(self.probes[0].time)

    @property
    def end(self) -> datetime:
        """The last probe's time, in UTC."""
        return nanoseconds_to_time(self.probes[-1].time)

    @property
    def categories(self) -> collections.Counter:
        """How many probes of each category."""
        names = []
        for probe in self.probes:
            names.append(probe.category)
        return collections.Counter(names)

    @property
    def outcomes(self) -> collections.Counter:
        """How many probes got each outcome."""
        names = []
        for probe in self.probes:
            names.append(probe.outcome)
        return collections.Counter(names)

    @property
    def paths(self) -> list[str]:
        """Its distinct normalized paths, sorted."""
        unique = set()
        for probe in self.probes:
            unique.add(probe.path)
        return sorted(unique)

    def sample_targets(self) -> list[str]:
        """
        Give a few of its distinct targets, in the order they were sent, one per path.

        :returns: At most :data:`MAX_SAMPLE_PATHS` targets.
        """
        seen = set()
        sample = []
        for probe in self.probes:
            if probe.path in seen:
                continue
            seen.add(probe.path)
            sample.append(probe.target)
            if len(sample) == MAX_SAMPLE_PATHS:
                break
        return sample


def nanoseconds_to_time(value: int) -> datetime:
    """
    Convert Unix nanoseconds, as Loki gives a line's time, into a time.

    :param value: The time, in Unix nanoseconds.
    :returns: The time, in UTC.
    """
    seconds = value / 1_000_000_000
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


def probe_time(probe: Probe) -> int:
    """
    Give a probe's time, for ``sort()``.

    :param probe: A probe.
    :returns: Its time, in Unix nanoseconds.
    """
    return probe.time


def split_bursts(probes: list[Probe]) -> tuple[list[Burst], list[Probe]]:
    """
    Group probes into bursts.

    :param probes: Every probe of the period, from every pod, in any order.
    :returns: The bursts, oldest first, and the strays: the probes of series shorter than :data:`MIN_BURST`.
    """
    ordered = sorted(probes, key=probe_time)
    series: list[list[Probe]] = []
    gap = BURST_GAP_SECONDS * 1_000_000_000
    for probe in ordered:
        starts_new_series = not series or probe.time - series[-1][-1].time > gap
        if starts_new_series:
            series.append([])
        series[-1].append(probe)
    bursts = []
    strays = []
    for group in series:
        if len(group) >= MIN_BURST:
            bursts.append(Burst(probes=group))
        else:
            strays.extend(group)
    return bursts, strays


def attach_sources(burst: Burst, edge_log: EdgeLog) -> None:
    """
    Count where a burst came from, from the ingress's probes around its time.

    :param burst: The burst; its ``sources`` is replaced.
    :param edge_log: The ingress's probes of the period.
    """
    margin = timedelta(seconds=EDGE_MARGIN_SECONDS)
    window_start = burst.start - margin
    window_end = burst.end + margin
    sources = Sources()
    first_line = edge_log.first_line
    sources.covered = first_line is not None and first_line <= burst.start
    for edge_probe in edge_log.probes:
        in_window = window_start <= edge_probe.time <= window_end
        if not in_window or not edge_probe.routed:
            continue
        sources.ips[edge_probe.ip] += 1
        sources.networks[edge_probe.network] += 1
        if edge_probe.agent:
            sources.agents[edge_probe.agent] += 1
    burst.sources = sources


def source_hint(sources: Sources) -> str:
    """
    Say what the spread of addresses suggests.

    :param sources: A burst's sources.
    :returns: e.g. ``one address: a single scanner walking a list``, or an empty string when the
        ingress's log does not cover the burst.
    """
    ip_count = len(sources.ips)
    network_count = len(sources.networks)
    if not sources.covered or ip_count == 0:
        return ""
    if ip_count == 1:
        return "one address: a single scanner walking its list"
    if network_count == 1:
        return f"{ip_count} addresses in one network: one provider's servers, e.g. a scanning service or rented hosts"
    return (
        f"{ip_count} addresses in {network_count} networks, sharing one list: "
        "a distributed botnet or a scanner rotating its addresses"
    )


def tool_hints(agents: collections.Counter) -> list[str]:
    """
    Name the tools that a burst's user agents identify.

    :param agents: The user agents, counted.
    :returns: Each tool's description, once, the most frequent first.
    """
    hints = []
    for agent, _count in agents.most_common():
        lower_agent = agent.lower()
        for fragment, description in TOOL_SIGNATURES:
            if fragment in lower_agent and description not in hints:
                hints.append(description)
    return hints


def purpose_hints(categories: collections.Counter) -> list[str]:
    """
    Say what a burst was after, from its categories.

    :param categories: The burst's categories, counted.
    :returns: Each category's purpose, the most frequent first.
    """
    hints = []
    for name, _count in categories.most_common():
        purpose = PURPOSES.get(name)
        if purpose:
            hints.append(purpose)
    return hints


def gap_probes(probes: list[Probe]) -> list[Probe]:
    """
    Give the probes whose outcome shows a shortcoming.

    :param probes: Probes.
    :returns: Those with an outcome in :data:`intrusion_watch.app_log.GAP_OUTCOMES`.
    """
    gaps = []
    for probe in probes:
        if probe.outcome in GAP_OUTCOMES:
            gaps.append(probe)
    return gaps


def platform_outcomes(burst: Burst) -> collections.Counter:
    """
    Count the outcomes of a burst's probes that reached the platform.

    :param burst: A burst.
    :returns: Its outcomes, without the probes that the ingress refused: the platform can't slow those down.
    """
    outcomes = burst.outcomes
    del outcomes[REFUSED_OUTCOME]
    return outcomes


def is_unthrottled(burst: Burst) -> bool:
    """
    Tell whether a long burst ran to its end without the platform ever slowing it down.

    :param burst: A burst.
    :returns: True if at least :data:`UNTHROTTLED_MIN` of its probes reached the platform, and none of
        them got a 429 or a 403.
    """
    outcomes = platform_outcomes(burst)
    if sum(outcomes.values()) < UNTHROTTLED_MIN:
        return False
    slowed_down = outcomes["throttled"] + outcomes["forbidden"]
    return slowed_down == 0


def add_target(signatures: dict[str, list[str]], signature: str, target: str) -> None:
    """
    Add a target to a shortcoming's examples, once, and at most :data:`MAX_GAP_TARGETS` of them.

    :param signatures: Each shortcoming, and its targets. Changed in place.
    :param signature: The shortcoming, e.g. ``unrecognized:php``.
    :param target: A probe's target.
    """
    targets = signatures.setdefault(signature, [])
    if target not in targets and len(targets) < MAX_GAP_TARGETS:
        targets.append(target)


def gap_signatures(probes: list[Probe], bursts: list[Burst]) -> dict[str, list[str]]:
    """
    Group the shortcomings by kind, each with examples of its targets.

    A probe that was served, failed, or counted toward no throttle is ``<outcome>:<category>``, e.g.
    ``unrecognized:vpn-login``. A long burst that was never slowed down is ``unthrottled:<outcome>``,
    named after how most of its probes were answered, e.g. ``unthrottled:rejected-host``.

    :param probes: Every probe of the period.
    :param bursts: The period's bursts.
    :returns: Each signature, and up to :data:`MAX_GAP_TARGETS` of its distinct targets, in the order seen.
    """
    signatures: dict[str, list[str]] = {}
    for probe in gap_probes(probes):
        signature = f"{probe.outcome}:{probe.category}"
        add_target(signatures, signature, probe.target)
    for burst in bursts:
        if not is_unthrottled(burst):
            continue
        outcomes = platform_outcomes(burst)
        most_common_outcome = outcomes.most_common(1)[0][0]
        signature = f"unthrottled:{most_common_outcome}"
        for target in burst.sample_targets():
            add_target(signatures, signature, target)
    return signatures
