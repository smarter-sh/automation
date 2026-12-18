#!/usr/bin/env python3
"""Find the intrusion probes in the platform's own logs, and how the platform answered each one.

The api pods (``smarter-api``) log every request on one line, uvicorn's access log, without the
client's address:

.. code-block:: text

    [2026-12-10 07:16:29] INFO "GET /.env HTTP/1.1" 404 Not Found

A request whose path :func:`intrusion_watch.signatures.classify` calls a probe becomes a
:class:`Probe`. Its :data:`OUTCOMES` says how the platform handled it. The status alone tells most of
it. A 404 is either ``blocked``, when the sensitive files middleware recognized the path and logged,
just before:

.. code-block:: text

    [2026-12-10 07:16:29] WARNING smarter.lib.django.middleware.sensitive_files...() blocked sensitive request: /.env

or ``unrecognized``, an ordinary 404 that counted toward no probe throttle. A 400 is ``rejected-host``
when the security middleware logged, just before, that the request's host failed its checks: a probe
of a deployed LLMClient's own hostname, for a path that the LLMClient doesn't serve. A sensitive path
counts toward the probe throttle there too, once smarter's security middleware counts it: until then, a
long burst of them shows as ``unthrottled:rejected-host``. ``served`` (2xx,
3xx) and ``error`` (5xx) are the outcomes a probe must never get.

It uses only Python's standard library:

- ``re`` is regular expressions: the access line, the middlewares' lines, and terminal colors.
- ``urllib.parse`` takes the path out of the url in the security middleware's line.
- ``dataclasses`` writes :class:`Probe`'s ``__init__``.
"""

import os
import re
import sys
import urllib.parse
from dataclasses import dataclass

# Run by its path, a script has only its own folder on sys.path. Add scripts/, so that it can import
# its package.
SCRIPTS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from intrusion_watch.signatures import classify, normalize_path  # noqa: E402

ACCESS_LINE = re.compile(r'"(?P<method>[A-Z]{3,10}) (?P<target>\S+) HTTP/[\d.]+" (?P<status>\d{3})\b')
"""Uvicorn's access line: the method, the target (path and query string) and the status."""

BLOCKED_LINE = re.compile(r"blocked sensitive request: (?P<path>\S+)")
"""The sensitive files middleware's line for a path it recognized, already normalized."""

HOST_REJECTED_LINE = re.compile(r"(?P<url>https?://\S+) failed security tests")
"""The security middleware's line for a request whose host it rejected, with the request's url."""

TERMINAL_COLORS = re.compile(r"\x1b\[[0-9;]*m")
"""The ANSI color codes in the platform's log prefixes."""

BLOCK_MATCH_NANOSECONDS = 2_000_000_000
"""How long after the middleware's line its request's access line may come."""

OUTCOMES = {
    "edge": "refused by the ingress (403), before it reached the platform",
    "blocked": "blocked as a sensitive file (404)",
    "throttled": "throttled (429)",
    "forbidden": "forbidden (403)",
    "rejected": "rejected (400, 405)",
    "rejected-host": "rejected at an LLMClient's hostname (400)",
    "unrecognized": "an ordinary 404, counted toward no probe throttle",
    "served": "SERVED (2xx or 3xx)",
    "error": "a server error (5xx)",
    "other": "another 4xx",
}
"""Every outcome, and what it means."""

GAP_OUTCOMES = ("served", "error", "unrecognized")
"""The outcomes that show a shortcoming in how the platform handles probes."""


@dataclass
class Probe:
    """One probe request, as the platform logged it."""

    time: int
    """When it was logged, in Unix nanoseconds."""

    component: str
    """The deployment whose pod answered it, e.g. ``smarter-api``."""

    method: str
    """The HTTP method, e.g. ``GET``."""

    target: str
    """The path and query string, as the access log shows them.

    Written by the scanner: untrusted.
    """

    path: str
    """The normalized path, as the sensitive files middleware sees it."""

    status: int
    """The response's HTTP status."""

    category: str
    """What it probes for: a :data:`intrusion_watch.signatures.CATEGORIES` name."""

    outcome: str
    """How the platform handled it: a key of :data:`OUTCOMES`."""


def outcome(status: int, was_blocked: bool, was_host_rejected: bool = False) -> str:
    """
    Name how the platform handled a probe.

    :param status: The response's HTTP status.
    :param was_blocked: Whether the sensitive files middleware logged the path just before.
    :param was_host_rejected: Whether the security middleware rejected the request's host just before.
    :returns: A key of :data:`OUTCOMES`.
    """
    if status == 404:
        return "blocked" if was_blocked else "unrecognized"
    if status == 400 and was_host_rejected:
        return "rejected-host"
    if status == 429:
        return "throttled"
    if status == 403:
        return "forbidden"
    if status in (400, 405):
        return "rejected"
    if status >= 500:
        return "error"
    if status < 400:
        return "served"
    return "other"


class StreamParser:
    """
    Read one pod's lines, oldest first, and collect its probes.

    :param component: The pod's deployment, e.g. ``smarter-api``.
    """

    def __init__(self, component: str):
        """
        Start with no probes.

        :param component: The pod's deployment.
        """
        self.component = component
        self.probes: list[Probe] = []
        # the paths that the sensitive files middleware blocked recently: each one's path and time.
        self.recent_blocks: list[tuple[str, int]] = []
        # the paths of the requests whose host the security middleware rejected recently.
        self.recent_host_rejections: list[tuple[str, int]] = []

    def feed(self, line_time: int, text: str) -> None:
        """
        Read the pod's next line.

        :param line_time: The line's time, in Unix nanoseconds.
        :param text: The line.
        """
        line = TERMINAL_COLORS.sub("", text)
        blocked = BLOCKED_LINE.search(line)
        if blocked is not None:
            blocked_path = blocked.group("path")
            self.recent_blocks.append((blocked_path, line_time))
            return
        host_rejected = HOST_REJECTED_LINE.search(line)
        if host_rejected is not None:
            url = host_rejected.group("url")
            url_path = urllib.parse.urlsplit(url).path
            rejected_path = normalize_path(url_path)
            self.recent_host_rejections.append((rejected_path, line_time))
            return
        access = ACCESS_LINE.search(line)
        if access is None:
            return
        self.add_request(line_time, access)

    def add_request(self, line_time: int, access: re.Match) -> None:
        """
        Add an access line's request, if it is a probe.

        :param line_time: The line's time.
        :param access: The access line's match of :data:`ACCESS_LINE`.
        """
        target = access.group("target")
        category = classify(target)
        if category is None:
            return
        raw_path = target.split("?", 1)[0]
        path = normalize_path(raw_path)
        status = int(access.group("status"))
        was_blocked = take_recent(self.recent_blocks, path, line_time)
        was_host_rejected = take_recent(self.recent_host_rejections, path, line_time)
        probe = Probe(
            time=line_time,
            component=self.component,
            method=access.group("method"),
            target=target,
            path=path,
            status=status,
            category=category.name,
            outcome=outcome(status, was_blocked, was_host_rejected),
        )
        self.probes.append(probe)


def take_recent(recent: list[tuple[str, int]], path: str, line_time: int) -> bool:
    """
    Find, and forget, a middleware's line for a request, and forget the lines too old to match.

    :param recent: A middleware's recent lines: each one's normalized path and time. Changed in place.
    :param path: The request's normalized path.
    :param line_time: The access line's time.
    :returns: Whether the middleware logged this path just before.
    """
    still_recent = []
    found = False
    for logged_path, logged_time in recent:
        age = line_time - logged_time
        if age > BLOCK_MATCH_NANOSECONDS:
            continue
        if not found and logged_path == path:
            found = True
            continue
        still_recent.append((logged_path, logged_time))
    recent[:] = still_recent
    return found


def parse(component: str, lines: list[tuple[int, str]]) -> list[Probe]:
    """
    Collect the probes of one pod's lines.

    :param component: The pod's deployment, e.g. ``smarter-api``.
    :param lines: The pod's lines, oldest first: each one's time, in Unix nanoseconds, and its text.
    :returns: The pod's probes, oldest first.
    """
    parser = StreamParser(component)
    for line_time, text in lines:
        parser.feed(line_time, text)
    return parser.probes
