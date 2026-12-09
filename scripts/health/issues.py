#!/usr/bin/env python3
"""Open, update and close the GitHub issue that an organization health scan keeps in each repository.

Part of :mod:`health.organization_health`, which runs it; see that module for the scans and how
they are run. It uses only Python's standard library and ``gh``.

Each repository with findings gets one open issue per scan, labeled with the scan's label from
:data:`health.common.ISSUE_LABELS`. A later run finds it by that label and rewrites its title and
body, so a repository never has more than one. A run that finds nothing in a repository closes
its issue, but only when the scan was complete: a repository whose settings could not be read
would otherwise look fixed.

What it prints is public (the workflow's log), so it prints counts and HTTP statuses only,
never a repository's name.
"""

import re
import subprocess  # nosec B404: only for CalledProcessError
import sys

from github_cli import ORGANIZATION, api_object, http_status, run, run_json
from health.common import DISPLAY_NAMES, ISSUE_LABELS

LABEL_COLOR = "d93f0b"
"""The labels' color, as GitHub takes it: six hex digits, without ``#``."""

ISSUE_FINDINGS_LIMIT = 100
"""The most findings listed in one issue, which keeps its body well under GitHub's size limit."""

SEARCH_LIMIT = "1000"
"""The most open issues ``gh search issues`` returns: GitHub's own limit for a search."""

MENTION_PATTERN = re.compile(r"(?<![\w`/.-])@(?=\w)")
"""An ``@`` that GitHub would read as a mention, e.g. in a stale issue's title."""

ZERO_WIDTH_SPACE = "​"
"""Put after a mention's ``@``, so that the issue doesn't notify the person it names."""


def quiet_mentions(text: str) -> str:
    """Stop GitHub from notifying the people that a finding's text mentions.

    :param text: A finding's text, which may quote an issue title written by someone else.
    :returns: The text, with a zero-width space after the ``@`` of each mention.
    """
    return MENTION_PATTERN.sub("@" + ZERO_WIDTH_SPACE, text)


def findings_by_repository(findings: list[dict]) -> dict[str, list[dict]]:
    """Group a scan's findings by the repository they are in.

    :param findings: The findings from :func:`health.common.add_finding`.
    :returns: Each repository's findings, by ``owner/name``, in the order they were found.
    """
    grouped = {}
    for finding in findings:
        repository = finding["repository"]
        grouped.setdefault(repository, []).append(finding)
    return grouped


def issue_title(kind: str, finding_count: int) -> str:
    """Write the issue's title.

    :param kind: The scan name, as a key in :data:`DISPLAY_NAMES`.
    :param finding_count: How many findings the repository has.
    :returns: The title, e.g. ``Workflow security hygiene: 3 finding(s)``.
    """
    title = DISPLAY_NAMES[kind]
    return f"{title}: {finding_count} finding(s)"


def issue_finding_line(finding: dict) -> str:
    """Format one finding as a Markdown bullet.

    :param finding: One finding from :func:`health.common.add_finding`.
    :returns: The bullet, with any mention in the finding's text quieted.
    """
    category = finding["category"]
    detail = quiet_mentions(finding["detail"])
    path = ""
    if finding.get("path"):
        path = f" (`{finding['path']}`)"
    return f"- **{category}**{path}: {detail} ([link]({finding['url']}))"


def issue_body(results: dict, findings: list[dict], run_url: str) -> str:
    """Write the issue's body: the repository's findings, and how the issue is kept.

    :param results: The scan's results, for its name and the stale scan's threshold.
    :param findings: This repository's findings.
    :param run_url: The workflow run's URL, which the body links.
    :returns: The Markdown body.
    """
    kind = results["kind"]
    title = DISPLAY_NAMES[kind]
    lines = [f"The Smarter Project's [{title}]({run_url}) scan found the following in this repository.", ""]
    if kind == "stale":
        lines += [f"Open pull requests and issues older than {results['months']} month(s).", ""]
    for finding in findings[:ISSUE_FINDINGS_LIMIT]:
        lines.append(issue_finding_line(finding))
    omitted = len(findings) - ISSUE_FINDINGS_LIMIT
    if omitted > 0:
        lines.append(f"- {omitted} more finding(s) omitted.")
    label = ISSUE_LABELS[kind]
    lines += [
        "",
        f"Every run of the scan rewrites this issue, found by its `{label}` label, and the first run that "
        "finds nothing here closes it. Fix the findings rather than editing the list.",
    ]
    return "\n".join(lines)


def find_open_issue(repository: str, label: str) -> dict | None:
    """Find the repository's open issue with the scan's label.

    :param repository: The repository's ``owner/name`` identifier.
    :param label: The scan's label.
    :returns: The issue, as ``{"number": ..., "url": ...}``, or None when there is none.
    :raises subprocess.CalledProcessError: When ``gh`` fails.
    :raises ValueError: When ``gh`` prints something that isn't JSON.
    """
    items = run_json(
        "gh", "issue", "list", "--repo", repository, "--state", "open", "--label", label,
        "--json", "number,url", "--limit", "1",
    )  # fmt: skip
    if not items:
        return None
    return items[0]


def is_archived(repository: str) -> bool:
    """Check whether a repository is archived, and so takes no new issues.

    :param repository: The repository's ``owner/name`` identifier.
    :returns: Whether it is archived.
    :raises subprocess.CalledProcessError: When ``gh`` fails.
    :raises ValueError: When GitHub returns a non-object response.
    """
    metadata = api_object(f"repos/{repository}")
    return metadata.get("archived") is True


def open_or_update_issue(repository: str, label: str, title: str, body: str) -> str:
    """Open the repository's issue, or rewrite the one an earlier run opened.

    It first creates the label, or updates it (``--force``), because ``gh issue create`` fails on
    a label the repository doesn't have.

    :param repository: The repository's ``owner/name`` identifier.
    :param label: The scan's label.
    :param title: The issue's title.
    :param body: The issue's Markdown body.
    :returns: The issue's URL.
    :raises subprocess.CalledProcessError: When ``gh`` fails.
    :raises ValueError: When ``gh`` prints something that isn't JSON.
    """
    run(
        "gh", "label", "create", label, "--repo", repository, "--color", LABEL_COLOR,
        "--description", "Found by an organization health scan of The Smarter Project", "--force",
    )  # fmt: skip
    issue = find_open_issue(repository, label)
    if issue:
        number = str(issue["number"])
        run(
            "gh", "issue", "edit", number, "--repo", repository, "--title", title,
            "--body-file", "-", input_text=body,
        )  # fmt: skip
        return issue["url"]
    return run(
        "gh", "issue", "create", "--repo", repository, "--title", title, "--label", label,
        "--body-file", "-", input_text=body,
    )  # fmt: skip


def open_labeled_issues(label: str) -> list[tuple[str, str]]:
    """Find every open issue in the organization with the scan's label.

    :param label: The scan's label.
    :returns: One ``(repository, number)`` pair per issue.
    :raises subprocess.CalledProcessError: When ``gh`` fails.
    :raises ValueError: When ``gh`` prints something that isn't JSON.
    """
    items = run_json(
        "gh", "search", "issues", "--owner", ORGANIZATION, "--label", label, "--state", "open",
        "--json", "number,repository", "--limit", SEARCH_LIMIT,
    )  # fmt: skip
    found = []
    for item in items or []:
        repository = item.get("repository") or {}
        name = repository.get("nameWithOwner")
        if not isinstance(name, str):
            continue
        number = str(item.get("number"))
        found.append((name, number))
    return found


def report_failure(counts: dict, step: str, error: Exception) -> None:
    """Count a failed issue write, and log its step and HTTP status only.

    :param counts: The run's counts, whose ``failed`` count is raised.
    :param step: What failed, e.g. ``open or update``.
    :param error: The failure.
    """
    counts["failed"] += 1
    status = "unknown"
    if isinstance(error, subprocess.CalledProcessError):
        status = http_status(error)
    print(f"error: could not {step} an issue (HTTP {status})", file=sys.stderr)


def publish_findings(results: dict, run_url: str, counts: dict) -> dict[str, str]:
    """Open or update the issue of every unarchived repository with findings.

    :param results: The scan's results.
    :param run_url: The workflow run's URL, which each issue links.
    :param counts: The run's counts, whose ``failed`` count is raised on each failure.
    :returns: Each issue's URL, by repository.
    """
    kind = results["kind"]
    label = ISSUE_LABELS[kind]
    urls = {}
    grouped = findings_by_repository(results["findings"])
    for repository, findings in sorted(grouped.items()):
        title = issue_title(kind, len(findings))
        body = issue_body(results, findings, run_url)
        try:
            if is_archived(repository):
                continue
            urls[repository] = open_or_update_issue(repository, label, title, body)
        except (subprocess.CalledProcessError, ValueError) as error:
            report_failure(counts, "open or update", error)
    return urls


def close_fixed(results: dict, run_url: str, counts: dict) -> None:
    """Close the scan's open issues in repositories where it found nothing.

    :param results: The scan's results, which must be complete (no errors).
    :param run_url: The workflow run's URL, which the closing comment links.
    :param counts: The run's counts, whose ``closed`` and ``failed`` counts are raised.
    """
    kind = results["kind"]
    label = ISSUE_LABELS[kind]
    title = DISPLAY_NAMES[kind]
    comment = f"The [{title}]({run_url}) scan found nothing more here. Closed by the scan."
    with_findings = findings_by_repository(results["findings"])
    try:
        issues = open_labeled_issues(label)
    except (subprocess.CalledProcessError, ValueError) as error:
        report_failure(counts, "search for", error)
        return
    for repository, number in issues:
        if repository in with_findings:
            continue
        try:
            run("gh", "issue", "close", number, "--repo", repository, "--comment", comment)
        except subprocess.CalledProcessError as error:
            report_failure(counts, "close", error)
            continue
        counts["closed"] += 1


def publish_issues(results: dict, run_url: str) -> dict:
    """Bring the scan's issues in line with its findings.

    **Side effects:** creates labels, and opens, edits and closes issues in the organization's
    repositories, as the ``PAT``'s owner.

    :param results: The scan's results.
    :param run_url: The workflow run's URL, which the issues link.
    :returns: ``{"urls": {repository: url}, "closed": n, "failed": n}``.
    """
    counts = {"closed": 0, "failed": 0}
    urls = publish_findings(results, run_url, counts)
    if results["errors"]:
        print("The scan was incomplete, so no issue is closed.", file=sys.stderr)
    else:
        close_fixed(results, run_url, counts)
    print(
        f"{len(urls)} issue(s) opened or updated, {counts['closed']} closed, {counts['failed']} failed.",
        file=sys.stderr,
    )
    return {"urls": urls, "closed": counts["closed"], "failed": counts["failed"]}
