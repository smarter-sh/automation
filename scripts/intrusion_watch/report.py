#!/usr/bin/env python3
"""Write the intrusion watch's Slack message, and the run's public summary.

The Slack message goes to the team's own channel, so it says everything that helps: each burst's
time, what it probed for and a sample of its paths, how many addresses and networks it came from
(the busiest addresses, with a link to their abuse reports), the tools its user agents name, whether
its campaign was seen before, and how the platform answered. Paths and user agents are written by the
scanners, so they are escaped and shown as code, never as links.

The run's summary is public, like the whole run: it gives counts and category names only, never a
path, an address, a network or a user agent.

It uses only Python's standard library, and :mod:`scan_helpers` for Slack's escaping.
"""

import collections
import ipaddress
import os
import sys

SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from intrusion_watch.app_log import OUTCOMES  # noqa: E402
from intrusion_watch.signatures import describe  # noqa: E402
from scan_helpers import slack_escape  # noqa: E402

MAX_TARGET_LENGTH = 70
"""The longest path that the message shows."""

MAX_AGENT_LENGTH = 80
"""The longest user agent that the message shows."""

TOP_ADDRESSES = 3
"""How many of a burst's busiest addresses the message names."""

WRONG_OUTCOMES = ("served", "error")
"""The outcomes a probe must never get."""

UNCOUNTED_OUTCOMES = ("unrecognized",)
"""
The outcomes that refused the probe but counted it toward no throttle.

``rejected-host`` isn't one: smarter's security middleware counts a sensitive path at a rejected
host toward the throttle. Whether the throttle really fired is the burst's ``unthrottled:`` check.
"""

ABUSE_REPORTS_URL = "https://www.abuseipdb.com/check/"
"""Where anyone can read what others have reported about an address."""

LOSE_INTEREST = (
    "_These sweeps hit every address on the internet, not Smarter in particular. What keeps an address "
    "off their follow-up lists: answer every probe with the same plain 404 or 429, never a 200, a 500, "
    "or anything that looks like WordPress, PHP or a VPN; and block the networks that keep coming back "
    "at the ingress._"
)
"""The standing advice at the end of every message."""


def code(text: str, limit: int) -> str:
    """
    Show untrusted text as inline code in Slack: escaped, without backticks, and short.

    :param text: e.g. a path or a user agent, written by a scanner.
    :param limit: The longest text to show.
    :returns: e.g. ```/.env```.
    """
    shortened = text
    if len(shortened) > limit:
        shortened = shortened[: limit - 1] + "…"
    without_backticks = shortened.replace("`", "'")
    escaped = slack_escape(without_backticks)
    return f"`{escaped}`"


def counted(counts: dict[str, int], labels: dict[str, str] | None = None) -> str:
    """
    List counts, the largest first.

    :param counts: Each name, and its count.
    :param labels: Optional words to show for each name.
    :returns: e.g. ``secrets 9, php 4``.
    """
    ordered = collections.Counter(counts).most_common()
    parts = []
    for name, count in ordered:
        label = name
        if labels and name in labels:
            label = labels[name]
        parts.append(f"{label} {count}")
    return ", ".join(parts)


def address_link(ip: str) -> str:
    """
    Link an address to its abuse reports, or show it as code if it is not a valid address.

    :param ip: An address, from the ingress's log.
    :returns: e.g. ``<https://www.abuseipdb.com/check/203.0.113.7|203.0.113.7>``.
    """
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return code(ip, 45)
    return f"<{ABUSE_REPORTS_URL}{address}|{address}>"


def time_of(iso_time: str) -> str:
    """
    Show the time of an ISO 8601 time.

    :param iso_time: e.g. ``2026-12-10T07:15:58+00:00``.
    :returns: e.g. ``07:15:58``.
    """
    return iso_time[11:19]


def burst_heading(number: int, burst: dict) -> str:
    """
    Give a burst's first line: when, how long and how many.

    :param number: Its number in the message, from 1.
    :param burst: The burst, from the results.
    :returns: The line.
    """
    start = time_of(burst["start"])
    end = time_of(burst["end"])
    return f"*Burst {number}* · {start}–{end} UTC · {burst['count']} probe(s)"


def sources_lines(burst: dict) -> list[str]:
    """
    Describe where a burst came from.

    :param burst: The burst, from the results.
    :returns: Its lines: the addresses and networks, the tools; or why they are unknown.
    """
    sources = burst["sources"]
    if not sources["covered"]:
        return ["• Sources: unknown: the ingress's log does not reach back to this burst"]
    ips = collections.Counter(sources["ips"])
    if not ips:
        return ["• Sources: the ingress logged none of these requests"]
    top = []
    for ip, count in ips.most_common(TOP_ADDRESSES):
        top.append(f"{address_link(ip)} ({count})")
    networks = len(sources["networks"])
    lines = [f"• Sources: {len(ips)} address(es) in {networks} network(s) (/16) · busiest: {', '.join(top)}"]
    hint = burst["hints"]["source"]
    if hint:
        lines.append(f"• Pattern: {hint}")
    agents = collections.Counter(sources["agents"])
    if agents:
        shown = []
        for agent, count in agents.most_common(2):
            shown.append(f"{code(agent, MAX_AGENT_LENGTH)} ({count})")
        lines.append(f"• User agents: {', '.join(shown)}")
    for tool in burst["hints"]["tools"]:
        lines.append(f"• Tool: {tool}")
    return lines


def campaign_line(campaign: dict | None, path_count: int) -> str:
    """
    Say whether a burst's campaign was seen before.

    :param campaign: The burst's campaign, from the results, or None if it could not be told.
    :param path_count: How many distinct paths the burst probed.
    :returns: The line.
    """
    if campaign is None:
        return (
            f"• Seen before? Can't tell: {path_count} distinct path(s) is a list that most scanners share, "
            "and its sources are unknown"
        )
    name = campaign["id"]
    if campaign["is_new"]:
        return f"• Seen before? No: a new list of paths, now tracked as {name}"
    first = campaign["first_seen"][:10]
    last = campaign["previous_last_seen"][:16].replace("T", " ")
    times = campaign["previous_sightings"]
    return f"• Seen before? *Yes*: campaign {name}, {times} earlier burst(s) since {first}, last at {last} UTC"


def handling_line(outcomes: dict[str, int]) -> str:
    """
    Say how the platform answered a burst's probes.

    :param outcomes: Each outcome, and its count.
    :returns: The line, with a warning when an outcome shows a shortcoming.
    """
    emoji = ":white_check_mark:"
    for name in UNCOUNTED_OUTCOMES:
        if outcomes.get(name):
            emoji = ":large_yellow_circle:"
    for name in WRONG_OUTCOMES:
        if outcomes.get(name):
            emoji = ":warning:"
    return f"• Handling {emoji} {counted(outcomes, OUTCOMES)}"


def burst_lines(number: int, burst: dict) -> list[str]:
    """
    Describe one burst.

    :param number: Its number in the message.
    :param burst: The burst, from the results.
    :returns: Its lines.
    """
    lines = [burst_heading(number, burst)]
    looking_for = []
    for name, count in collections.Counter(burst["categories"]).most_common():
        looking_for.append(f"{describe(name)} ({count})")
    lines.append(f"• Looking for: {'; '.join(looking_for)}")
    samples = []
    for target in burst["sample_targets"]:
        samples.append(code(target, MAX_TARGET_LENGTH))
    lines.append(f"• Paths: {' '.join(samples)}")
    for purpose in burst["hints"]["purposes"][:2]:
        lines.append(f"• Likely after: {purpose}")
    hostname = burst["hints"].get("hostname")
    if hostname:
        lines.append(f"• How it found us: {hostname}")
    lines.extend(sources_lines(burst))
    path_count = len(burst["paths"])
    lines.append(campaign_line(burst["campaign"], path_count))
    lines.append(handling_line(burst["outcomes"]))
    return lines


def coverage_line(results: dict) -> str:
    """
    Say how much of the period the ingress's log covered.

    :param results: The probe's results.
    :returns: The line.
    """
    edge = results["edge"]
    if edge["error"]:
        return f":grey_question: Source addresses unknown: the ingress's log could not be read ({edge['error']})."
    covered = edge["coverage_minutes"]
    total = results["window"]["minutes"]
    if covered >= total:
        return ""
    if covered == 0:
        return (
            ":grey_question: The ingress's log does not reach back into this period (it rotates within "
            "hours), so the sources are unknown."
        )
    return (
        f":grey_question: The ingress's log covers only the last {covered} of {total} minutes, so the "
        "sources of earlier bursts are unknown."
    )


def gap_lines(results: dict) -> list[str]:
    """
    List the shortcomings, and whether Claude Code reviews them.

    :param results: The probe's results.
    :returns: Lines, or none if there is no shortcoming.
    """
    gaps = results["gaps"]
    if not gaps:
        return [":shield: Every probe got a 4xx that the platform meant to give."]
    lines = [":warning: *Shortcomings*"]
    for signature, targets in gaps.items():
        kind, category = signature.split(":", 1)
        sample = code(targets[0], MAX_TARGET_LENGTH)
        lines.append(f"• {OUTCOMES.get(kind, kind)}: {describe(category)}, e.g. {sample}")
    due = results.get("review_due") or []
    if due:
        lines.append("Claude Code is reviewing the code for these now, and will post its issues and pull requests.")
    else:
        lines.append("Claude Code reviewed these in the past week: see its earlier post.")
    return lines


def message(results: dict, where: str, run_url: str, note: str = "") -> str | None:
    """
    Write the Slack message.

    :param results: The probe's results.
    :param where: The environment's domain, e.g. ``ubc.smarter.sh``.
    :param run_url: The workflow run's url.
    :param note: An analyst's note to add, already safe for Slack, or an empty string.
    :returns: The message, in Slack mrkdwn, or None if the period had no probe.
    """
    if not results["probes"]:
        return None
    window = results["window"]
    day = window["start"][:10]
    lines = [
        f":rotating_light: *Intrusion probes on {slack_escape(where)}* · {day}, "
        f"{time_of(window['start'])[:5]}–{time_of(window['end'])[:5]} UTC",
        f"{results['probes']} probe request(s): {len(results['bursts'])} burst(s), {results['strays']['count']} stray.",
        "",
    ]
    for number, burst in enumerate(results["bursts"], start=1):
        lines.extend(burst_lines(number, burst))
        lines.append("")
    strays = results["strays"]
    if strays["count"]:
        samples = []
        for target in strays["sample_targets"]:
            samples.append(code(target, MAX_TARGET_LENGTH))
        lines.append(f"*Strays*: {strays['count']} one-off probe(s): {' '.join(samples)}")
    unrouted = results["unrouted"]
    if unrouted["probes"]:
        lines.append(
            f"Also {unrouted['probes']} probe(s) for the load balancer's bare address, from "
            f"{unrouted['ips']} address(es): answered by the ingress, they never reached Smarter."
        )
    coverage = coverage_line(results)
    if coverage:
        lines.append(coverage)
    lines.append("")
    lines.extend(gap_lines(results))
    if note:
        lines.append("")
        lines.append(f":mag: *Analyst note* (Claude): {note}")
    lines.append("")
    lines.append(LOSE_INTEREST)
    lines.append(f"<{run_url}|Workflow run>")
    return "\n".join(lines)


def summary(results: dict, where: str, dry_run: bool) -> str:
    """
    Write the run's summary, which is public: counts and category names only.

    :param results: The probe's results.
    :param where: The environment's domain.
    :param dry_run: Whether this is a dry run.
    :returns: The summary, in GitHub's Markdown.
    """
    window = results["window"]
    dry_run_note = " (dry run: nothing posted, saved or written to GitHub)" if dry_run else ""
    burst_count = len(results["bursts"])
    stray_count = results["strays"]["count"]
    lines = [
        f"## Intrusion watch of {where}{dry_run_note}",
        "",
        f"Period: {window['start']} to {window['end']}. Read {results['lines']} line(s) of {results['pods']} pod(s).",
        "",
        f"- Probe requests: {results['probes']}, in {burst_count} burst(s), {stray_count} stray",
        f"- What they probed for: {counted(results['categories']) or 'nothing'}",
        f"- How the platform answered: {counted(results['outcomes']) or 'n/a'}",
    ]
    returning = 0
    for burst in results["bursts"]:
        campaign = burst["campaign"]
        if campaign and not campaign["is_new"]:
            returning += 1
    lines.append(f"- Bursts from campaigns seen before: {returning}")
    lines.append(f"- Ingress log coverage: {results['edge']['coverage_minutes']} of {window['minutes']} minutes")
    gap_names = ", ".join(results["gaps"]) or "none"
    lines.append(f"- Shortcomings: {gap_names}")
    due = ", ".join(results.get("review_due") or []) or "none"
    lines.append(f"- Handed to Claude Code for review: {due}")
    return "\n".join(lines) + "\n"
