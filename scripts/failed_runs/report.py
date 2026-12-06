"""Write the Failed Run Fix workflow's summary on the run's page, and its Slack message.

The Slack message starts with the bullet list of pull requests: the ones this run opened, then the
ones earlier runs opened that are still open. Then the failures that need a person, the passing
ones to re-run, and what this run couldn't do. A run that found no failure says so, so that silence
means the job didn't run.

The summary on the run's page has one row per failure, and Claude Code's diagnosis of each. The
repositories are public, as are their logs and the pull requests, so the diagnosis is too.

Every name that GitHub returned is escaped for Slack (``scan_helpers.slack_escape``).
"""

from failed_runs.common import (
    ERROR,
    NEEDS_PERSON,
    PR_EXISTS,
    PR_OPENED,
    REFUSED,
    SKIPPED,
    TRANSIENT,
    WOULD_OPEN,
    Failure,
)
from scan_helpers import slack_escape

OUTCOMES = {
    PR_OPENED: "pull request opened",
    WOULD_OPEN: "would open a pull request (dry run)",
    PR_EXISTS: "pull request already open",
    TRANSIENT: "transient: re-run it",
    NEEDS_PERSON: "needs a person",
    REFUSED: "fix refused",
    SKIPPED: "skipped",
    ERROR: "error",
}
"""How the summary and Slack describe each final status."""


def outcome(failure: Failure) -> str:
    """
    Describe how a failure ended, with the reason when there is one.

    :param failure: The failure.
    :returns: E.g. ``fix refused (it changes 30 files, more than 20)``.
    """
    text = OUTCOMES.get(failure.status, failure.status)
    if failure.reason:
        return f"{text} ({failure.reason})"
    return text


def with_status(failures: list[Failure], status: str) -> list[Failure]:
    """
    Pick the failures that ended with one status.

    :param failures: Every failure.
    :param status: The status.
    :returns: Those with it, in their order.
    """
    return [failure for failure in failures if failure.status == status]


def has_errors(failures: list[Failure]) -> bool:
    """
    Return whether this workflow failed at something, so that its run fails.

    :param failures: Every failure.
    :returns: Whether any ended as ``error``.
    """
    errors = with_status(failures, ERROR)
    return bool(errors)


def table_row(failure: Failure) -> str:
    """
    Write a failure's row of the summary's table.

    :param failure: The failure.
    :returns: A Markdown table row.
    """
    if not failure.run_id:
        return f"| {failure.repository} | | | | {outcome(failure)} | |"
    run_link = f"[#{failure.run_id}]({failure.run_url})"
    pull_request = failure.pull_request_url or ""
    change = f" {failure.change_summary}" if failure.change_summary else ""
    return (
        f"| {failure.repository} | {failure.workflow_name} | {failure.branch} | {run_link} "
        f"| {outcome(failure)}{change} | {pull_request} |"
    )


def diagnosis_section(failure: Failure) -> str:
    """
    Write a failure's diagnosis, folded, for the summary.

    :param failure: A failure that Claude Code looked at.
    :returns: A ``<details>`` block, in Markdown.
    """
    heading = f"{failure.repository}: {failure.workflow_name} on {failure.branch}"
    cost = f"{failure.cost_usd:.2f}"
    return f"<details><summary>{heading} (${cost})</summary>\n\n{failure.diagnosis}\n\n</details>\n"


def summary(failures: list[Failure], run_url: str, hours: int, dry_run: bool) -> str:
    """
    Write the summary on the run's page.

    :param failures: Every failure.
    :param run_url: This run's page.
    :param hours: How far back the run looked.
    :param dry_run: Whether it pushed nothing.
    :returns: Markdown.
    """
    mode = " (dry run)" if dry_run else ""
    lines = [f"# Failed Run Fix{mode}", ""]
    if not failures:
        lines.append(f"No workflow outside the tests failed in the last {hours} hours. [This run]({run_url}).")
        return "\n".join(lines) + "\n"
    total_cost = sum(failure.cost_usd for failure in failures)
    lines.append(f"{len(failures)} failed workflows in the last {hours} hours. Claude Code cost ${total_cost:.2f}.")
    lines.append("")
    lines.append("| Repository | Workflow | Branch | Run | Outcome | Pull request |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for failure in failures:
        lines.append(table_row(failure))
    lines.append("")
    for failure in failures:
        if failure.diagnosis:
            lines.append(diagnosis_section(failure))
    return "\n".join(lines) + "\n"


def slack_failure(failure: Failure) -> str:
    """
    Name a failure in Slack: its repository, workflow and branch, linked to the run.

    :param failure: The failure.
    :returns: E.g. ``smarter-sh/smarter <url|Build> on alpha``.
    """
    repository = slack_escape(failure.repository)
    if not failure.run_id:
        return repository
    workflow = slack_escape(failure.workflow_name)
    branch = slack_escape(failure.branch)
    return f"{repository} <{failure.run_url}|{workflow}> on {branch}"


def slack_section(title: str, failures: list[Failure], with_reason: bool) -> list[str]:
    """
    Write one section of the Slack message: a title, and a bullet per failure.

    :param title: The section's title.
    :param failures: Its failures. None gives no section.
    :param with_reason: Whether to add each failure's reason.
    :returns: The section's lines.
    """
    if not failures:
        return []
    lines = ["", f"*{title}*"]
    for failure in failures:
        reason = ""
        if with_reason and failure.reason:
            reason = f": {slack_escape(failure.reason)}"
        lines.append(f"• {slack_failure(failure)}{reason}")
    return lines


def pull_request_lines(failures: list[Failure], dry_run: bool) -> list[str]:
    """
    Write the Slack message's bullet list of pull request urls.

    :param failures: Every failure.
    :param dry_run: Whether the run opened nothing.
    :returns: The section's lines, or none when there is no pull request.
    """
    opened = with_status(failures, PR_OPENED)
    existing = with_status(failures, PR_EXISTS)
    would_open = with_status(failures, WOULD_OPEN)
    if not opened and not existing and not would_open:
        return []
    lines = ["", "*Pull requests*"]
    for failure in opened:
        lines.append(f"• {failure.pull_request_url} (new: {slack_failure(failure)})")
    for failure in existing:
        lines.append(f"• {failure.pull_request_url} (still open: {slack_failure(failure)})")
    if dry_run:
        for failure in would_open:
            lines.append(f"• would open one for {slack_failure(failure)}")
    return lines


def slack_message(failures: list[Failure], run_url: str, hours: int, dry_run: bool) -> str:
    """
    Write the run's Slack message.

    :param failures: Every failure.
    :param run_url: This run's page.
    :param hours: How far back the run looked.
    :param dry_run: Whether it pushed nothing.
    :returns: The message, in Slack's mrkdwn.
    """
    mode = " (dry run)" if dry_run else ""
    if not failures:
        clean = f"no workflow outside the tests failed in the last {hours} hours"
        return f"*Failed Run Fix*{mode}: {clean}. <{run_url}|Run>"
    repositories = {failure.repository for failure in failures}
    lines = [
        f"*Failed Run Fix*{mode}: {len(failures)} failed workflows in {len(repositories)} repositories, "
        f"in the last {hours} hours. <{run_url}|Run>"
    ]
    pull_requests = pull_request_lines(failures, dry_run)
    lines.extend(pull_requests)
    needs_person = with_status(failures, NEEDS_PERSON) + with_status(failures, REFUSED)
    transient = with_status(failures, TRANSIENT)
    skipped = with_status(failures, SKIPPED)
    errors = with_status(failures, ERROR)
    lines.extend(slack_section("Needs a person", needs_person, with_reason=True))
    lines.extend(slack_section("Transient, re-run it", transient, with_reason=False))
    lines.extend(slack_section("Not looked at", skipped, with_reason=True))
    lines.extend(slack_section("Errors", errors, with_reason=True))
    return "\n".join(lines)
