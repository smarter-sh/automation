#!/usr/bin/env python3
"""Find the obvious intrusion probes of the last six hours, and tell Slack who sent them and how they fared.

Usage::

    python3 -E -s scripts/intrusion_watch/watch.py probe --context <kube context> --namespace <namespace> \\
        --state <file> --results <file> [--hours 6] [--window-end <ISO time>]
    python3 -E -s scripts/intrusion_watch/watch.py facts --results <file> --facts <file>
    python3 -E -s scripts/intrusion_watch/watch.py post --results <file> --channel smarter \\
        --where ubc.smarter.sh --run-url <url> [--note <file>] [--summary <file>] [--dry-run]
    python3 -E -s scripts/intrusion_watch/watch.py reviewed --state <file> --results <file>

The intrusion watch (``.github/workflows/intrusionWatch.yml``) runs these steps:

``probe``
    Takes the last whole period of ``--hours`` hours, e.g. 06:00 to 12:00 UTC, so that a run that
    starts late still reads exactly one period and no two runs overlap. Reads every pod's log of the
    period from Loki, through a ``kubectl port-forward``, and finds the probes in it
    (:mod:`intrusion_watch.app_log`); reads the ingress's access log for their sources, and for the
    probes that the ingress refused itself (:mod:`intrusion_watch.edge`); groups them into bursts, and
    records each burst's campaign in the state (:mod:`intrusion_watch.analysis`,
    :mod:`intrusion_watch.campaigns`). The first run, with no campaign saved, also reads the 66 hours
    before the period, the rest of what Loki keeps, so that "seen before?" has something to go on from
    the start. Writes the results file, and ``probes=<count>`` and ``review=true`` (when a shortcoming
    is due for Claude Code's review) to ``$GITHUB_OUTPUT``. Prints counts only.
``facts``
    Writes what Claude Code may read of the results: everything but the addresses.
``post``
    Posts the Slack message, if the period had a probe, with the analyst's note if there is one, and
    writes the run's summary. Without ``SLACK_BOT_TOKEN``, nothing is posted.
``reviewed``
    Remembers that Claude Code reviewed the period's shortcomings, so that they wait a week.

The results file holds the addresses, for Slack, so it is never printed or uploaded: this
repository's workflow logs are public.
"""

import argparse
import collections
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from intrusion_watch import analysis, app_log, campaigns, edge, report  # noqa: E402
from pod_log import loki as pod_log_loki  # noqa: E402
from slack_post import post  # noqa: E402

DESCRIPTION = "Find the obvious intrusion probes of the last six hours, and tell Slack about them."
"""The command line's description."""

BACKFILL_HOURS = 66
"""How far before the period the first run reads, to learn the campaigns: Loki keeps 72 hours."""

COVERAGE_TOLERANCE = timedelta(minutes=5)
"""How late the ingress's log may begin and still count as covering the whole period."""

MAX_SAMPLE_STRAYS = 6
"""The most stray paths the message shows."""


def now() -> datetime:
    """
    Give the current time; a function of its own, so that the tests can replace it.

    :returns: The current time, in UTC.
    """
    return datetime.now(timezone.utc)


def period(current_time: datetime, hours: int, window_end: str) -> tuple[datetime, datetime]:
    """
    Choose the period to read: the last whole one of ``hours`` hours, counted from midnight UTC.

    :param current_time: The current time, in UTC.
    :param hours: The period's length, a divisor of 24, e.g. 6.
    :param window_end: The period's end, as an ISO 8601 time, to choose another; or an empty string.
    :returns: The period's start and end, in UTC.
    """
    if window_end:
        end = datetime.fromisoformat(window_end)
        end = end.astimezone(timezone.utc)
    else:
        midnight = current_time.replace(hour=0, minute=0, second=0, microsecond=0)
        whole_periods = (current_time - midnight) // timedelta(hours=hours)
        end = midnight + whole_periods * timedelta(hours=hours)
    start = end - timedelta(hours=hours)
    return start, end


def write_output(path: str, values: dict[str, str]) -> None:
    """
    Append a step's outputs to ``$GITHUB_OUTPUT``, or print them when there is no such file.

    :param path: The file, or empty.
    :param values: The outputs' names and values.
    """
    lines = []
    for name, value in values.items():
        lines.append(f"{name}={value}")
    text = "\n".join(lines) + "\n"
    if not path:
        print(text, end="")
        return
    with open(path, "a", encoding="utf-8") as output:
        output.write(text)


def read_probes(loki: pod_log_loki.Loki, namespace: str, start: datetime, end: datetime) -> tuple[list, int, int]:
    """
    Read every pod's log of a period from Loki, and find its probes.

    :param loki: Loki, through the port-forward.
    :param namespace: The environment's namespace.
    :param start: The period's start.
    :param end: The period's end.
    :returns: The probes, the number of pods, and the number of lines read.
    :raises pod_log.loki.LokiError: If Loki cannot be read.
    """
    start_ns = pod_log_loki.nanoseconds(start)
    end_ns = pod_log_loki.nanoseconds(end)
    streams = loki.streams(namespace, start_ns, end_ns)
    probes = []
    lines = 0
    for stream in streams:
        loki.read(stream, namespace, start_ns, end_ns)
        lines += len(stream.lines)
        stream_probes = app_log.parse(stream.component, stream.lines)
        probes.extend(stream_probes)
    return probes, len(streams), lines


def read_loki(args: argparse.Namespace, start: datetime, end: datetime, backfill: bool) -> tuple[list, list, int, int]:
    """
    Read the period's probes from Loki, and, if asked, the probes of the hours before it.

    :param args: The command line: ``context`` and ``namespace``.
    :param start: The period's start.
    :param end: The period's end.
    :param backfill: Whether to read the :data:`BACKFILL_HOURS` before the period too.
    :returns: The period's probes, the earlier probes, the number of pods and of lines read.
    :raises pod_log.loki.LokiError: If Loki cannot be read.
    """
    port = pod_log_loki.free_port()
    process = pod_log_loki.open_port_forward(args.context, args.namespace, port)
    loki = pod_log_loki.Loki(f"http://127.0.0.1:{port}")
    try:
        pod_log_loki.wait_until_ready(loki, process)
        probes, pods, lines = read_probes(loki, args.namespace, start, end)
        earlier: list = []
        if backfill:
            backfill_start = start - timedelta(hours=BACKFILL_HOURS)
            earlier, _pods, _lines = read_probes(loki, args.namespace, backfill_start, start)
    finally:
        pod_log_loki.close_port_forward(process)
    return probes, earlier, pods, lines


def coverage_minutes(edge_log: edge.EdgeLog, start: datetime, end: datetime) -> int:
    """
    Measure how much of the period the ingress's log covers.

    :param edge_log: The ingress's log of the period.
    :param start: The period's start.
    :param end: The period's end.
    :returns: The minutes from the log's first line to the period's end; all of them if it began
        within :data:`COVERAGE_TOLERANCE` of the start; 0 if it could not be read or has no line.
    """
    total = int((end - start).total_seconds() // 60)
    if edge_log.error or edge_log.first_line is None:
        return 0
    if edge_log.first_line - start <= COVERAGE_TOLERANCE:
        return total
    covered = end - edge_log.first_line
    return int(covered.total_seconds() // 60)


def campaign_dict(sighting: campaigns.Sighting | None) -> dict | None:
    """
    Describe a burst's campaign for the results file.

    :param sighting: The sighting, from :func:`record_burst`, or None.
    :returns: The campaign, as plain data, or None.
    """
    if sighting is None:
        return None
    return {
        "id": sighting.campaign.id,
        "is_new": sighting.is_new,
        "first_seen": sighting.campaign.first_seen,
        "previous_last_seen": sighting.previous_last_seen,
        "previous_sightings": sighting.previous_sightings,
        "networks": sighting.campaign.networks,
    }


def burst_dict(burst: analysis.Burst, sighting: campaigns.Sighting | None) -> dict:
    """
    Describe a burst for the results file.

    :param burst: The burst, with its sources.
    :param sighting: Its campaign, from :func:`record_burst`, or None.
    :returns: The burst, as plain data.
    """
    sources = burst.sources
    return {
        "start": burst.start.isoformat(),
        "end": burst.end.isoformat(),
        "count": len(burst.probes),
        "categories": dict(burst.categories),
        "outcomes": dict(burst.outcomes),
        "sample_targets": burst.sample_targets(),
        "paths": burst.paths,
        "sources": {
            "covered": sources.covered,
            "ips": dict(sources.ips),
            "networks": dict(sources.networks),
            "agents": dict(sources.agents),
        },
        "hints": {
            "source": analysis.source_hint(sources),
            "tools": analysis.tool_hints(sources.agents),
            "purposes": analysis.purpose_hints(burst.categories),
            "hostname": analysis.hostname_hint(burst.outcomes),
        },
        "campaign": campaign_dict(sighting),
    }


def record_burst(state: campaigns.State, burst: analysis.Burst) -> campaigns.Sighting | None:
    """
    Record a burst in its campaign, if it can be told from other scanners' bursts.

    :param state: The saved campaigns; changed in place.
    :param burst: The burst, with its sources.
    :returns: The sighting, or None if the burst probed too few paths, from no known network, to
        say which scanner sent it.
    """
    networks = list(burst.sources.networks)
    if not networks and not campaigns.can_fingerprint(burst.paths):
        return None
    agents = list(burst.sources.agents)
    categories = list(burst.categories)
    return campaigns.record(
        state,
        burst.start.isoformat(),
        burst.paths,
        networks,
        agents,
        categories,
        len(burst.probes),
    )


def learn_earlier(state: campaigns.State, earlier: list) -> int:
    """
    Record the bursts of the hours before the period, without their sources.

    :param state: The saved campaigns; changed in place.
    :param earlier: The probes before the period.
    :returns: How many bursts were recorded.
    """
    bursts, _strays = analysis.split_bursts(earlier)
    for burst in bursts:
        record_burst(state, burst)
    return len(bursts)


def strays_dict(strays: list) -> dict:
    """
    Describe the stray probes for the results file.

    :param strays: The probes outside every burst.
    :returns: Their count, categories, outcomes and a sample of their targets.
    """
    categories = collections.Counter()
    outcomes = collections.Counter()
    samples: list[str] = []
    for probe in strays:
        categories[probe.category] += 1
        outcomes[probe.outcome] += 1
        if probe.target not in samples and len(samples) < MAX_SAMPLE_STRAYS:
            samples.append(probe.target)
    return {"count": len(strays), "categories": dict(categories), "outcomes": dict(outcomes), "sample_targets": samples}


def unrouted_dict(edge_log: edge.EdgeLog) -> dict:
    """
    Count the probes for the load balancer's bare address, which never reached the platform.

    :param edge_log: The ingress's log of the period.
    :returns: Their count, and how many addresses sent them.
    """
    count = 0
    ips = set()
    for edge_probe in edge_log.probes:
        if edge_probe.routed:
            continue
        count += 1
        ips.add(edge_probe.ip)
    return {"probes": count, "ips": len(ips)}


def totals(probes: list) -> tuple[dict, dict]:
    """
    Count the period's probes by category and by outcome.

    :param probes: Every probe of the period.
    :returns: The counts by category, and by outcome.
    """
    categories = collections.Counter()
    outcomes = collections.Counter()
    for probe in probes:
        categories[probe.category] += 1
        outcomes[probe.outcome] += 1
    return dict(categories), dict(outcomes)


def describe_bursts(state: campaigns.State, bursts: list[analysis.Burst], edge_log: edge.EdgeLog) -> list[dict]:
    """
    Find the bursts' sources, and record their campaigns.

    :param state: The saved campaigns; changed in place.
    :param bursts: The period's bursts; their sources are set.
    :param edge_log: The ingress's log of the period.
    :returns: The bursts, as plain data.
    """
    burst_dicts = []
    for burst in bursts:
        analysis.attach_sources(burst, edge_log)
        sighting = record_burst(state, burst)
        burst_dicts.append(burst_dict(burst, sighting))
    return burst_dicts


def build_results(state: campaigns.State, probes: list, edge_log: edge.EdgeLog, window: dict) -> dict:
    """
    Describe the period: its probes, bursts, sources, shortcomings, and the ones due for review.

    :param state: The saved campaigns; changed in place.
    :param probes: Every probe of the period.
    :param edge_log: The ingress's log of the period.
    :param window: The period: ``start`` and ``end`` (times), and ``hours``.
    :returns: The results, as plain data.
    """
    start = window["start"]
    end = window["end"]
    bursts, strays = analysis.split_bursts(probes)
    burst_dicts = describe_bursts(state, bursts, edge_log)
    gaps = analysis.gap_signatures(probes, bursts)
    gap_names = list(gaps)
    review_due = campaigns.due_for_review(state, gap_names, now())
    categories, outcomes = totals(probes)
    covered = coverage_minutes(edge_log, start, end)
    return {
        "window": {"start": start.isoformat(), "end": end.isoformat(), "minutes": window["hours"] * 60},
        "probes": len(probes),
        "categories": categories,
        "outcomes": outcomes,
        "bursts": burst_dicts,
        "strays": strays_dict(strays),
        "unrouted": unrouted_dict(edge_log),
        "edge": {"error": edge_log.error, "coverage_minutes": covered},
        "gaps": gaps,
        "review_due": review_due,
    }


def command_probe(args: argparse.Namespace) -> int:
    """
    Read the period's logs, find and describe its probes, and record their campaigns.

    Side effects: a ``kubectl port-forward`` and HTTP GETs to Loki, ``kubectl logs`` of the ingress,
    the results file, the state file, and the step's outputs.

    :param args: The command line.
    :returns: 0, or 1 if Loki could not be read.
    """
    start, end = period(now(), args.hours, args.window_end)
    state_path = Path(args.state)
    state = campaigns.load_state(state_path)
    backfill = not state.campaigns
    try:
        probes, earlier, pods, lines = read_loki(args, start, end, backfill)
    except pod_log_loki.LokiError as e:
        print(f"::error::The logs could not be read from Loki: {e}")
        return 1
    if backfill:
        learned = learn_earlier(state, earlier)
        print(f"first run: learned {learned} earlier burst(s) from the {BACKFILL_HOURS} hours before the period")

    edge_log = edge.read(args.context, args.namespace, start, end)
    if edge_log.loki_error:
        print(f"::notice::The ingress Loki could not be read, so kubectl logs was: {edge_log.loki_error}")
    if edge_log.error:
        print(f"::warning::The ingress's log could not be read: {edge_log.error}")
    refused = edge.refusals(edge_log)
    probes = probes + refused
    window = {"start": start, "end": end, "hours": args.hours}
    results = build_results(state, probes, edge_log, window)
    results["pods"] = pods
    results["lines"] = lines
    write_json(Path(args.results), results)
    campaigns.save_state(state, state_path)

    burst_count = len(results["bursts"])
    gap_count = len(results["gaps"])
    due_count = len(results["review_due"])
    print(f"read {lines} line(s) of {pods} pod(s), {start.isoformat()} to {end.isoformat()}")
    print(f"found {len(probes)} probe(s) in {burst_count} burst(s); {gap_count} shortcoming(s), {due_count} due")
    review = "true" if due_count else "false"
    write_output(args.github_output, {"probes": str(len(probes)), "review": review})
    return 0


def write_json(path: Path, data: dict) -> None:
    """
    Write data as JSON.

    :param path: The file; its folder is created.
    :param data: The data.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2)
    path.write_text(text + "\n", encoding="utf-8")


def read_json(path: str) -> dict:
    """
    Read a JSON file.

    :param path: The file.
    :returns: Its data.
    """
    text = Path(path).read_text(encoding="utf-8")
    return json.loads(text)


def without_addresses(results: dict) -> dict:
    """
    Copy the results without the client addresses, for Claude Code.

    :param results: The probe's results.
    :returns: A copy whose bursts' sources hold the number of addresses, not the addresses.
    """
    facts = json.loads(json.dumps(results))
    for burst in facts["bursts"]:
        sources = burst["sources"]
        address_count = len(sources.pop("ips"))
        sources["address_count"] = address_count
    return facts


def command_facts(args: argparse.Namespace) -> int:
    """
    Write what Claude Code may read of the results: everything but the addresses.

    :param args: The command line: ``results`` and ``facts``.
    :returns: 0.
    """
    results = read_json(args.results)
    facts = without_addresses(results)
    write_json(Path(args.facts), facts)
    return 0


def read_note(path: str) -> str:
    """
    Read the analyst's note, if there is one.

    :param path: The note's file, or an empty string.
    :returns: The note, or an empty string.
    """
    if not path or not os.path.isfile(path):
        return ""
    text = Path(path).read_text(encoding="utf-8")
    return text.strip()


def command_post(args: argparse.Namespace) -> int:
    """
    Post the Slack message, if the period had a probe, and write the run's summary.

    :param args: The command line.
    :returns: 0, or 1 if Slack refused the message.
    """
    results = read_json(args.results)
    if args.summary:
        summary = report.summary(results, args.where, args.dry_run)
        with open(args.summary, "a", encoding="utf-8") as summary_file:
            summary_file.write(summary)
    note = read_note(args.note)
    text = report.message(results, args.where, args.run_url, note)
    if text is None:
        print("no probe in the period, so nothing is posted")
        return 0
    if args.dry_run:
        print("dry run: the Slack message is not posted, and not printed, since it holds addresses")
        return 0
    token = os.environ.get("SLACK_BOT_TOKEN", "")
    if not token:
        print("::warning::SLACK_BOT_TOKEN is not set, so nothing is posted.")
        return 0
    try:
        post(args.channel, text, token)
    except (OSError, RuntimeError, ValueError) as e:
        print(f"::error::The Slack message was not posted: {e}")
        return 1
    print(f"posted to {args.channel}")
    return 0


def command_reviewed(args: argparse.Namespace) -> int:
    """
    Remember that Claude Code reviewed the period's shortcomings.

    :param args: The command line: ``state`` and ``results``.
    :returns: 0.
    """
    state_path = Path(args.state)
    state = campaigns.load_state(state_path)
    results = read_json(args.results)
    due = results.get("review_due") or []
    campaigns.mark_reviewed(state, due, now())
    campaigns.save_state(state, state_path)
    print(f"marked {len(due)} shortcoming(s) as reviewed")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """
    Describe the command line.

    :returns: The parser, with one subcommand per step.
    """
    parser = argparse.ArgumentParser(description=DESCRIPTION)
    commands = parser.add_subparsers(dest="command", required=True)

    probe = commands.add_parser("probe", help="find the period's probes")
    probe.add_argument("--context", required=True, help="the kubeconfig context of the cluster")
    probe.add_argument("--namespace", required=True, help="the environment's namespace")
    probe.add_argument("--state", required=True, help="the saved state's file")
    probe.add_argument("--results", required=True, help="the file to write the results to")
    probe.add_argument("--hours", type=int, default=6, help="the period's length, a divisor of 24")
    probe.add_argument("--window-end", default="", help="the period's end, as an ISO 8601 time")
    probe.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT", ""), help="the step's output file")
    probe.set_defaults(handler=command_probe)

    facts = commands.add_parser("facts", help="write the results without the addresses")
    facts.add_argument("--results", required=True, help="the probe's results")
    facts.add_argument("--facts", required=True, help="the file to write")
    facts.set_defaults(handler=command_facts)

    post_parser = commands.add_parser("post", help="post to Slack, and write the run's summary")
    post_parser.add_argument("--results", required=True, help="the probe's results")
    post_parser.add_argument("--channel", required=True, help="the Slack channel")
    post_parser.add_argument("--where", required=True, help="the environment's domain, e.g. ubc.smarter.sh")
    post_parser.add_argument("--run-url", required=True, help="the workflow run's page")
    post_parser.add_argument("--note", default="", help="the analyst's note, if any")
    post_parser.add_argument("--summary", default="", help="the run's summary file, $GITHUB_STEP_SUMMARY")
    post_parser.add_argument("--dry-run", action="store_true", help="post nothing")
    post_parser.set_defaults(handler=command_post)

    reviewed = commands.add_parser("reviewed", help="remember that the shortcomings were reviewed")
    reviewed.add_argument("--state", required=True, help="the saved state's file")
    reviewed.add_argument("--results", required=True, help="the probe's results")
    reviewed.set_defaults(handler=command_reviewed)
    return parser


def main(argv: list[str] | None = None) -> int:
    """
    Run one step.

    :param argv: The command line, without the program's name; None reads ``sys.argv``.
    :returns: The step's exit code.
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
