#!/usr/bin/env python3
"""Read a repository's test coverage from Codecov.

Codecov's public API answers for public repositories without a token::

    GET https://api.codecov.io/api/v2/github/<owner>/repos/<name>/branches/<branch>/

Its ``head_commit.totals`` are the coverage of the branch's newest commit that Codecov has a
report for: ``lines`` (the lines the report measures), ``hits`` (those the tests ran) and
``coverage`` (the percentage, as Codecov shows it). A repository or branch that never uploaded a
report is answered with HTTP 404.
"""

import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

CODECOV_API = "https://api.codecov.io/api/v2/github"
"""Codecov's API for GitHub repositories."""

TIMEOUT_SECONDS = 30
"""How long to wait for Codecov's answer."""


@dataclass
class Coverage:
    """One branch's coverage, as Codecov reports it."""

    #: The percentage of :attr:`lines` that the tests ran, e.g. ``97.53``.
    percent: float
    #: The lines the coverage report measures.
    lines: int
    #: The lines that the tests ran.
    hits: int


def branch_url(repository: str, branch: str) -> str:
    """
    Write the API url of a branch on Codecov.

    :param repository: The repository, as ``owner/name``.
    :param branch: The branch, e.g. ``main``.
    :returns: The url.
    """
    owner, name = repository.split("/", 1)
    quoted_branch = urllib.parse.quote(branch, safe="")
    return f"{CODECOV_API}/{owner}/repos/{name}/branches/{quoted_branch}/"


def branch_coverage(repository: str, branch: str, opener=urllib.request.urlopen) -> Coverage | None:
    """
    Read the coverage of a branch's newest commit that Codecov has a report for.

    :param repository: The repository, as ``owner/name``.
    :param branch: The branch, e.g. ``main``.
    :param opener: ``urllib.request.urlopen``, which the tests replace.
    :returns: The coverage, or None when Codecov has no report for the branch, or couldn't be read.
    """
    url = branch_url(repository, branch)
    request = urllib.request.Request(url, headers={"Accept": "application/json"})  # nosec B310: a fixed https url
    try:
        with opener(request, timeout=TIMEOUT_SECONDS) as response:  # nosec B310
            raw_answer = response.read()
    except urllib.error.HTTPError as error:
        if error.code != 404:
            print(f"{repository}: couldn't read Codecov's coverage: HTTP {error.code}", file=sys.stderr)
        return None
    except (urllib.error.URLError, TimeoutError) as error:
        print(f"{repository}: couldn't reach Codecov: {error}", file=sys.stderr)
        return None
    try:
        answer = json.loads(raw_answer)
    except ValueError:
        print(f"{repository}: Codecov's answer isn't JSON", file=sys.stderr)
        return None
    return coverage_from_answer(answer)


def coverage_from_answer(answer) -> Coverage | None:
    """
    Take the coverage out of Codecov's answer about a branch.

    :param answer: Codecov's answer, parsed from JSON.
    :returns: The coverage, or None when the answer has no totals.
    """
    if not isinstance(answer, dict):
        return None
    head_commit = answer.get("head_commit") or {}
    totals = head_commit.get("totals") or {}
    percent = totals.get("coverage")
    lines = totals.get("lines")
    hits = totals.get("hits")
    if percent is None or not lines:
        return None
    return Coverage(percent=float(percent), lines=int(lines), hits=int(hits or 0))
