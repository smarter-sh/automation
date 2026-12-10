#!/usr/bin/env python3
"""Read the ingress's access log, which alone knows where each probe came from.

The platform's own logs hold no client address. The cluster's ingress, Traefik, logs every request
in the Common Log Format, with the client's address (the network load balancer passes it on with the
proxy protocol), the user agent, and the router, which names the namespace and the host:

.. code-block:: text

    203.0.113.7 - - [10/Dec/2026:07:16:29 +0000] "GET /.env HTTP/1.1" 404 19 "-" "zgrab/0.x" 1043298
    "smarter-ubc-prod-api-ubc-smarter-sh-api-ubc-smarter-sh@kubernetes" "http://192.168.8.125:8000" 3ms

``"-"`` as the router means that no router matched: a request for the load balancer's bare address
or an unknown host. Traefik writes ``"-"`` for the user agent too unless it is configured to keep
that header.

Traefik's log is read with ``kubectl logs``, which returns only the container's current log file: it
may begin after the period starts. :class:`EdgeLog` says what part of the period it covers.

The addresses are personal data and never leave the runner but in the Slack message: the run's
summary and the saved state hold counts and networks only.

It uses only Python's standard library:

- ``ipaddress`` reads an address, and gives its network, e.g. the /16 that holds it.
- ``subprocess`` runs ``kubectl``, with an argument list, no shell.
- ``datetime`` reads the log's times.
"""

import ipaddress
import os
import re
import subprocess  # nosec B404: runs kubectl, with a fixed argument list
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone

SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from intrusion_watch.signatures import classify  # noqa: E402

ACCESS_LINE = re.compile(
    r'^(?P<ip>[0-9a-fA-F.:]+) \S+ \S+ \[(?P<time>[^\]]+)\] "(?P<method>[A-Z]{3,10}) (?P<target>\S+) [^"]*" '
    r'(?P<status>\d{3}) \S+ "[^"]*" "(?P<agent>[^"]*)" \d+ "(?P<router>[^"]*)"'
)
"""One line of Traefik's access log, in the Common Log Format and Traefik's own fields after it."""

TIME_FORMAT = "%d/%b/%Y:%H:%M:%S %z"
"""The time's format in the access log, e.g. ``10/Dec/2026:07:16:29 +0000``."""

TRAEFIK_NAMESPACE = "traefik"
"""The namespace of the cluster's ingress."""

TRAEFIK_SELECTOR = "app.kubernetes.io/name=traefik"
"""The ingress's pods."""

UNROUTED = "-"
"""The router of a request that no router matched."""

KUBECTL_TIMEOUT_SECONDS = 300
"""How long ``kubectl logs`` may take."""

NETWORK_PREFIX = 16
"""The size of the network that groups an IPv4 address, e.g. ``203.0.0.0/16``: usually one provider's."""


@dataclass
class EdgeProbe:
    """One probe, as the ingress saw it."""

    time: datetime
    """When it arrived, in UTC."""

    ip: str
    """The client's address.

    Personal data: never in a public summary or the saved state.
    """

    network: str
    """The network that holds the address, e.g. ``203.0.0.0/16``."""

    target: str
    """The path and query string.

    Untrusted.
    """

    status: int
    """The response's HTTP status."""

    agent: str
    """The user agent, or an empty string when Traefik did not keep it.

    Untrusted.
    """

    category: str
    """What it probes for: a :data:`intrusion_watch.signatures.CATEGORIES` name."""

    routed: bool
    """Whether it was for one of the environment's hosts; False for the load balancer's bare address."""


@dataclass
class EdgeLog:
    """The ingress's probes of a period, and how much of the period its log covers."""

    probes: list[EdgeProbe] = field(default_factory=list)
    """Every probe for the environment's hosts, or for no host, oldest first."""

    first_line: datetime | None = None
    """The time of the log's first access line inside the period, or None if it has none."""

    error: str = ""
    """Why the log could not be read, or an empty string."""


def network_of(ip: str) -> str:
    """
    Give the network that holds an address: a /16 for IPv4, a /32 for IPv6.

    :param ip: e.g. ``203.0.113.7``.
    :returns: e.g. ``203.0.0.0/16``, or the text itself if it is not an address.
    """
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    prefix = NETWORK_PREFIX if address.version == 4 else 32
    network = ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
    return str(network)


def is_environment_router(router: str, namespace: str) -> bool:
    """
    Tell whether a request was for the environment: one of its routers, or none at all.

    :param router: The router's name, e.g. ``smarter-ubc-prod-api-...@kubernetes``, or ``-``.
    :param namespace: The environment's namespace, e.g. ``smarter-ubc-prod``.
    :returns: True for the environment's routers, and for a request that no router matched.
    """
    if router == UNROUTED:
        return True
    return router.startswith(namespace + "-")


def parse_line(line: str, namespace: str) -> tuple[datetime, EdgeProbe | None] | None:
    """
    Read one line of the access log.

    :param line: The line.
    :param namespace: The environment's namespace.
    :returns: The line's time, and its probe, or None if it is not a probe of the environment; or None
        if the line is not an access line.
    """
    match = ACCESS_LINE.match(line)
    if match is None:
        return None
    try:
        time = datetime.strptime(match.group("time"), TIME_FORMAT)
    except ValueError:
        return None
    time = time.astimezone(timezone.utc)
    router = match.group("router")
    target = match.group("target")
    category = classify(target)
    for_environment = is_environment_router(router, namespace)
    if category is None or not for_environment:
        return (time, None)
    agent = match.group("agent")
    if agent == "-":
        agent = ""
    ip = match.group("ip")
    probe = EdgeProbe(
        time=time,
        ip=ip,
        network=network_of(ip),
        target=target,
        status=int(match.group("status")),
        agent=agent,
        category=category.name,
        routed=router != UNROUTED,
    )
    return (time, probe)


def parse(text: str, namespace: str, start: datetime, end: datetime) -> EdgeLog:
    """
    Collect the probes of a period from the access log.

    :param text: The log, every line.
    :param namespace: The environment's namespace.
    :param start: The period's start, in UTC.
    :param end: The period's end, in UTC.
    :returns: The probes, and the time of the first access line in the period.
    """
    log = EdgeLog()
    for line in text.splitlines():
        parsed = parse_line(line, namespace)
        if parsed is None:
            continue
        time, probe = parsed
        if time < start or time >= end:
            continue
        if log.first_line is None:
            log.first_line = time
        if probe is not None:
            log.probes.append(probe)
    return log


def read(context: str, namespace: str, start: datetime, end: datetime) -> EdgeLog:
    """
    Read the ingress's access log of a period, with ``kubectl logs``.

    :param context: The kubeconfig context of the cluster.
    :param namespace: The environment's namespace.
    :param start: The period's start, in UTC.
    :param end: The period's end, in UTC.
    :returns: The probes; with ``error`` set, and no probes, if the log could not be read.
    """
    since_time = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    command = [
        "kubectl",
        "--context",
        context,
        "--namespace",
        TRAEFIK_NAMESPACE,
        "logs",
        "--selector",
        TRAEFIK_SELECTOR,
        "--tail=-1",
        "--since-time",
        since_time,
        "--max-log-requests",
        "10",
    ]
    try:
        completed = subprocess.run(  # nosec B603
            command, capture_output=True, text=True, timeout=KUBECTL_TIMEOUT_SECONDS, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return EdgeLog(error=f"kubectl failed: {type(e).__name__}")
    if completed.returncode != 0:
        return EdgeLog(error=f"kubectl logs exited with status {completed.returncode}")
    return parse(completed.stdout, namespace, start, end)
