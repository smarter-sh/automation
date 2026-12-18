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
that header. Behind a CDN such as CloudFront, the first field is the whole ``X-Forwarded-For`` header,
e.g. ``198.51.100.9, 203.0.113.7``: the CDN adds the address that connected to it at the end, and
anything before that was written by the client, so only the last one is believed.

The ingress refuses the commonest probes itself (smarter-infrastructure,
``aws/terraform/smarter/edge-probe-paths.tf``, smarter-sh/smarter#1282). They never reach the platform,
so its logs don't have them: :func:`refusals` gives them as the platform's own probes are given.

Traefik's probe lines are read from the ingress Loki (smarter-infrastructure,
``aws/terraform/kubernetes_ingress/ingress_log.tf``), which keeps them for 14 days, through a ``kubectl
port-forward`` (smarter-sh/smarter#1279). When that Loki can't be read, e.g. on a cluster that doesn't
have it yet, the log is read with ``kubectl logs``, which returns only the container's current log
file: it may begin after the period starts. :class:`EdgeLog` says what part of the period it covers.

The addresses are personal data and never leave the runner but in the Slack message: the run's
summary and the saved state hold counts and networks only.

It uses only Python's standard library:

- ``ipaddress`` reads an address, and gives its network, e.g. the /16 that holds it.
- ``subprocess`` runs ``kubectl``, with an argument list, no shell.
- ``datetime`` reads the log's times.
- :mod:`pod_log.loki` reads the ingress Loki, as it reads an environment's.
"""

import ipaddress
import os
import re
import subprocess  # nosec B404: runs kubectl, with a fixed argument list
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from intrusion_watch.app_log import Probe  # noqa: E402
from intrusion_watch.signatures import classify, normalize_path  # noqa: E402
from pod_log import loki as loki_api  # noqa: E402

ACCESS_LINE = re.compile(
    r'^(?P<client>.+?) \S+ \S+ \[(?P<time>\d{2}/\w{3}/\d{4}:[^\]]+)\] "(?P<method>[A-Z]{3,10}) (?P<target>\S+) [^"]*" '
    r'(?P<status>\d{3}) \S+ "[^"]*" "(?P<agent>[^"]*)" \d+ "(?P<router>[^"]*)"'
)
"""One line of Traefik's access log, in the Common Log Format and Traefik's own fields after it."""

TIME_FORMAT = "%d/%b/%Y:%H:%M:%S %z"
"""The time's format in the access log, e.g. ``10/Dec/2026:07:16:29 +0000``."""

TRAEFIK_NAMESPACE = "traefik"
"""The namespace of the cluster's ingress."""

TRAEFIK_SELECTOR = "app.kubernetes.io/name=traefik"
"""The ingress's pods."""

INGRESS_LOKI_SERVICE = "service/ingress-loki"
"""The Service of the ingress Loki, in :data:`TRAEFIK_NAMESPACE`, which keeps Traefik's probe lines."""

COVERAGE_LOOKBACK = timedelta(hours=24)
"""How far before a period the ingress Loki must hold a line, to cover the period from its start.

Probes arrive by the thousand each day, so a Loki that ran before the period holds one.
"""

REFUSED_OUTCOME = "edge"
"""The outcome of a probe that the ingress refused: a key of :data:`intrusion_watch.app_log.OUTCOMES`."""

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

    refused: bool = False
    """Whether the ingress refused it itself, so that it never reached the platform."""

    method: str = ""
    """The HTTP method, e.g. ``GET``."""


@dataclass
class EdgeLog:
    """The ingress's probes of a period, and how much of the period its log covers."""

    probes: list[EdgeProbe] = field(default_factory=list)
    """Every probe for the environment's hosts, or for no host, oldest first."""

    first_line: datetime | None = None
    """The time of the log's first access line inside the period, or None if it has none."""

    error: str = ""
    """Why the log could not be read, or an empty string."""

    loki_error: str = ""
    """Why the ingress Loki could not be read, so that ``kubectl logs`` was, or an empty string."""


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


def client_address(client: str) -> str:
    """
    Give the address that a line's first field vouches for: the last one.

    :param client: The field: one address, or an ``X-Forwarded-For`` header's list of them.
    :returns: e.g. ``203.0.113.7`` for ``198.51.100.9, 203.0.113.7``.
    """
    addresses = client.split(",")
    last = addresses[-1]
    return last.strip()


def is_refusing_router(router: str, namespace: str) -> bool:
    """
    Tell whether a router is one of those that refuse the environment's commonest probes.

    smarter-infrastructure names their routes ``probe-paths-<namespace>-web`` and ``-websecure``, and
    Traefik adds their own namespace before that and a hash after it.

    :param router: The router's name, e.g. ``traefik-probe-paths-smarter-ubc-prod-web-0a1b2c@kubernetescrd``.
    :param namespace: The environment's namespace, e.g. ``smarter-ubc-prod``.
    :returns: True for one of the environment's refusing routers.
    """
    route_name = f"probe-paths-{namespace}-web"
    return route_name in router


def is_environment_router(router: str, namespace: str) -> bool:
    """
    Tell whether a request was for the environment: one of its routers, or none at all.

    :param router: The router's name, e.g. ``smarter-ubc-prod-api-...@kubernetes``, or ``-``.
    :param namespace: The environment's namespace, e.g. ``smarter-ubc-prod``.
    :returns: True for the environment's routers, and for a request that no router matched.
    """
    if router == UNROUTED:
        return True
    if is_refusing_router(router, namespace):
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
    client = match.group("client")
    ip = client_address(client)
    probe = EdgeProbe(
        time=time,
        ip=ip,
        network=network_of(ip),
        target=target,
        status=int(match.group("status")),
        agent=agent,
        category=category.name,
        routed=router != UNROUTED,
        refused=is_refusing_router(router, namespace),
        method=match.group("method"),
    )
    return (time, probe)


def refusals(log: EdgeLog) -> list[Probe]:
    """
    Give the probes that the ingress refused itself, in the form of the platform's own.

    :param log: The ingress's probes of a period.
    :returns: Those that never reached the platform, so that no pod logged them.
    """
    probes = []
    for edge_probe in log.probes:
        if not edge_probe.refused:
            continue
        raw_path = edge_probe.target.split("?", 1)[0]
        probe = Probe(
            time=loki_api.nanoseconds(edge_probe.time),
            component="traefik",
            method=edge_probe.method,
            target=edge_probe.target,
            path=normalize_path(raw_path),
            status=edge_probe.status,
            category=edge_probe.category,
            outcome=REFUSED_OUTCOME,
        )
        probes.append(probe)
    return probes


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
    Read the ingress's probes of a period: from the ingress Loki, or else with ``kubectl logs``.

    :param context: The kubeconfig context of the cluster.
    :param namespace: The environment's namespace.
    :param start: The period's start, in UTC.
    :param end: The period's end, in UTC.
    :returns: The probes; with ``error`` set, and no probes, if neither could be read. ``loki_error``
        says why Loki was not used.
    """
    log = read_from_ingress_loki(context, namespace, start, end)
    if not log.error:
        return log
    fallback = read_with_kubectl(context, namespace, start, end)
    fallback.loki_error = log.error
    return fallback


def read_from_ingress_loki(context: str, namespace: str, start: datetime, end: datetime) -> EdgeLog:
    """
    Read the ingress's probes of a period from the ingress Loki, through a ``kubectl port-forward``.

    The Loki keeps only probe lines, so the time of its first line in the period says nothing about
    coverage. The log covers the period from its start when Loki holds a line from the
    :data:`COVERAGE_LOOKBACK` before it.

    Side effects: a ``kubectl port-forward`` for the duration, and HTTP GETs to Loki through it.

    :param context: The kubeconfig context of the cluster.
    :param namespace: The environment's namespace.
    :param start: The period's start, in UTC.
    :param end: The period's end, in UTC.
    :returns: The probes; with ``error`` set, and no probes, if Loki could not be read.
    """
    port = loki_api.free_port()
    process = loki_api.open_port_forward(context, TRAEFIK_NAMESPACE, port, service=INGRESS_LOKI_SERVICE)
    try:
        loki = loki_api.Loki(f"http://127.0.0.1:{port}")
        loki_api.wait_until_ready(loki, process)
        text = probe_text(loki, start, end)
        covers_start = has_line_before(loki, start)
    except loki_api.LokiError as e:
        return EdgeLog(error=f"the ingress Loki: {e}")
    finally:
        loki_api.close_port_forward(process)
    log = parse(text, namespace, start, end)
    if covers_start:
        log.first_line = start
    return log


def probe_text(loki: "loki_api.Loki", start: datetime, end: datetime) -> str:
    """
    Read every line of the period from the ingress Loki, oldest first.

    :param loki: The ingress Loki, through the port-forward.
    :param start: The period's start, in UTC.
    :param end: The period's end, in UTC.
    :returns: The lines, one per line, as Traefik wrote them.
    :raises loki_api.LokiError: If a page cannot be read.
    """
    start_ns = loki_api.nanoseconds(start)
    end_ns = loki_api.nanoseconds(end)
    streams = loki.streams(TRAEFIK_NAMESPACE, start_ns, end_ns)
    lines: list[tuple[int, str]] = []
    for stream in streams:
        loki.read(stream, TRAEFIK_NAMESPACE, start_ns, end_ns)
        lines.extend(stream.lines)
    lines.sort(key=loki_api.line_order)
    texts = [text for _, text in lines]
    return "\n".join(texts)


def has_line_before(loki: "loki_api.Loki", start: datetime) -> bool:
    """
    Tell whether the ingress Loki holds a line from the :data:`COVERAGE_LOOKBACK` before a period.

    :param loki: The ingress Loki, through the port-forward.
    :param start: The period's start, in UTC.
    :returns: True if it holds one, so that it ran before the period started.
    :raises loki_api.LokiError: If Loki cannot answer.
    """
    selector = "{namespace=" + loki_api.logql_string(TRAEFIK_NAMESPACE) + "}"
    lookback_start = start - COVERAGE_LOOKBACK
    params = {
        "query": selector,
        "start": str(loki_api.nanoseconds(lookback_start)),
        "end": str(loki_api.nanoseconds(start)),
        "limit": "1",
        "direction": "forward",
    }
    answer = loki.get("/loki/api/v1/query_range", params)
    page = loki_api.page_lines(answer)
    has_line = len(page) > 0
    return has_line


def read_with_kubectl(context: str, namespace: str, start: datetime, end: datetime) -> EdgeLog:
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
