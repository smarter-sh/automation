"""Find the smarter-sh repositories' failed workflow runs that aren't tests, and prepare each for Claude Code.

A run counts when all of these hold:

- its workflow's name doesn't contain ``test``, in any case: the test suites have jobs of their own;
- it ran on a long-lived branch, the repository's default branch or one of :data:`LONG_LIVED_BRANCHES`,
  of the repository itself, not of a fork: a fix needs a branch to merge into, and a feature branch's
  failure belongs to whoever works on it;
- something trusted started it (:data:`TRUSTED_EVENTS`): a schedule, a push, a release or a person.
  A pull request's run holds code and text that anyone can write, and its log would reach Claude Code;
- it is the newest completed run of its workflow on that branch, in the period: a workflow that
  failed and then passed needs nothing;
- it ended in one of :data:`FAILED_CONCLUSIONS`. A cancelled run isn't a failure.

A failure for which an earlier run's pull request is still open is ``pr-exists``, and costs nothing.
Of the rest, the newest ``max_fixes`` get a folder each, with the run's log and facts in ``run/`` and
a checkout of the branch in ``repo/``, where Claude Code works.

It uses only Python's standard library and ``gh``, authenticated through ``GH_TOKEN``.
"""

import json
import os
import subprocess  # nosec B404: only to catch CalledProcessError
from datetime import datetime, timedelta

from failed_runs.common import ERROR, FOUND, PR_EXISTS, SKIPPED, Failure, branch_prefix
from github_cli import api_pages, error_line, run, run_json

TRUSTED_EVENTS = ("schedule", "push", "workflow_dispatch", "release")
"""What may have started a run that this workflow looks at."""

LONG_LIVED_BRANCHES = ("main", "alpha", "beta")
"""Branches that are looked at besides each repository's default branch."""

FAILED_CONCLUSIONS = ("failure", "timed_out", "startup_failure")
"""How a run ends when it failed."""

MAX_LOG_LINES = 5000
"""The most lines of a failed run's log that Claude Code gets: its end, where the error is."""

CLONE_DEPTH = "50"
"""How much of the branch's history the checkout holds, for ``git log``."""


def is_test_workflow(workflow_name: str) -> bool:
    """
    Return whether a workflow runs tests, by its name.

    :param workflow_name: The workflow's name, e.g. ``Unit Tests``.
    :returns: Whether it contains ``test``, in any case.
    """
    lowered = workflow_name.lower()
    return "test" in lowered


def is_long_lived(branch: str, default_branch: str) -> bool:
    """
    Return whether a branch is one this workflow proposes fixes to.

    :param branch: The run's branch.
    :param default_branch: The repository's default branch.
    :returns: Whether it is the default branch or one of :data:`LONG_LIVED_BRANCHES`.
    """
    if branch == default_branch:
        return True
    return branch in LONG_LIVED_BRANCHES


def is_candidate(workflow_run: dict, repository: dict) -> bool:
    """
    Return whether a run is one this workflow looks at, whatever its conclusion.

    :param workflow_run: The run, as ``GET /repos/{repo}/actions/runs`` lists it.
    :param repository: The repository, as ``github_cli.repositories`` lists it.
    :returns: Whether it isn't a test workflow, ran on a long-lived branch of the repository
        itself, and was started by a trusted event.
    """
    workflow_name = workflow_run.get("name") or ""
    if is_test_workflow(workflow_name):
        return False
    event = workflow_run.get("event")
    if event not in TRUSTED_EVENTS:
        return False
    head_repository = workflow_run.get("head_repository") or {}
    if head_repository.get("full_name") != repository["name"]:
        return False
    branch = workflow_run.get("head_branch") or ""
    return is_long_lived(branch, repository["default_branch"])


def newest_runs(workflow_runs: list[dict]) -> list[dict]:
    """
    Keep only the newest run of each workflow on each branch.

    :param workflow_runs: Runs of one repository.
    :returns: One run per workflow and branch, the one created last.
    """
    newest: dict[tuple, dict] = {}
    for workflow_run in workflow_runs:
        key = (workflow_run.get("workflow_id"), workflow_run.get("head_branch"))
        known = newest.get(key)
        if known is None:
            newest[key] = workflow_run
            continue
        is_newer = workflow_run.get("created_at", "") > known.get("created_at", "")
        if is_newer:
            newest[key] = workflow_run
    return list(newest.values())


def failure_from_run(workflow_run: dict, repository_name: str) -> Failure:
    """
    Build a failure from a run.

    :param workflow_run: The run, as the API lists it.
    :param repository_name: The repository, as ``owner/name``.
    :returns: The failure, with status ``found``.
    """
    # A workflow called by another reports its path as "path@ref".
    path = workflow_run.get("path") or ""
    workflow_path = path.split("@", 1)[0]
    return Failure(
        repository=repository_name,
        workflow_name=workflow_run.get("name") or "",
        workflow_path=workflow_path,
        branch=workflow_run.get("head_branch") or "",
        run_id=workflow_run["id"],
        run_url=workflow_run.get("html_url") or "",
        event=workflow_run.get("event") or "",
        conclusion=workflow_run.get("conclusion") or "",
        created_at=workflow_run.get("created_at") or "",
        head_sha=workflow_run.get("head_sha") or "",
    )


def failures_of(repository: dict, workflow_runs: list[dict]) -> list[Failure]:
    """
    Pick a repository's failures from its completed runs.

    :param repository: The repository, as ``github_cli.repositories`` lists it.
    :param workflow_runs: Its completed runs in the period.
    :returns: One failure per workflow and branch whose newest candidate run failed.
    """
    candidates = []
    for workflow_run in workflow_runs:
        if is_candidate(workflow_run, repository):
            candidates.append(workflow_run)
    failures = []
    for workflow_run in newest_runs(candidates):
        if workflow_run.get("conclusion") in FAILED_CONCLUSIONS:
            failure = failure_from_run(workflow_run, repository["name"])
            failures.append(failure)
    return failures


def completed_runs(repository_name: str, since: datetime) -> list[dict]:
    """
    List a repository's runs that completed, and were created since a time.

    :param repository_name: The repository, as ``owner/name``.
    :param since: The start of the period. It must be in UTC.
    :returns: The runs, as the API lists them.
    :raises subprocess.CalledProcessError: When ``gh`` fails.
    """
    since_text = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    # %3E%3D is ">=": runs created at or after the time.
    query = f"status=completed&exclude_pull_requests=true&created=%3E%3D{since_text}"
    endpoint = f"repos/{repository_name}/actions/runs?{query}"
    return api_pages(endpoint, "workflow_runs")


def open_fix_pull_request(failure: Failure) -> str:
    """
    Find an earlier run's pull request that proposes a fix for the same workflow and branch.

    :param failure: The failure.
    :returns: The open pull request's url, or an empty string.
    :raises subprocess.CalledProcessError: When ``gh`` fails.
    """
    pull_requests = run_json(
        "gh", "pr", "list", "--repo", failure.repository, "--state", "open", "--base", failure.branch,
        "--limit", "200", "--json", "url,headRefName",
    )  # fmt: skip
    prefix = branch_prefix(failure)
    for pull_request in pull_requests or []:
        head = pull_request.get("headRefName") or ""
        if head.startswith(prefix):
            return pull_request.get("url") or ""
    return ""


def failed_steps(repository_name: str, run_id: int) -> list[str]:
    """
    Name the run's failed jobs and steps.

    :param repository_name: The repository, as ``owner/name``.
    :param run_id: The run.
    :returns: E.g. ``["build / Push the image"]``, or a job's name alone when no step failed.
    :raises subprocess.CalledProcessError: When ``gh`` fails.
    """
    answer = run_json("gh", "run", "view", str(run_id), "--repo", repository_name, "--json", "jobs")
    if not answer:
        return []
    jobs = answer.get("jobs") or []
    names = []
    for job in jobs:
        if job.get("conclusion") not in FAILED_CONCLUSIONS:
            continue
        job_name = job.get("name", "")
        steps = job.get("steps") or []
        failed = []
        for step in steps:
            if step.get("conclusion") in FAILED_CONCLUSIONS:
                failed.append(step.get("name", ""))
        if not failed:
            names.append(job_name)
        for step_name in failed:
            names.append(f"{job_name} / {step_name}")
    return names


def log_tail(log: str) -> str:
    """
    Keep the end of a log, where the error is.

    :param log: The whole log.
    :returns: Its last :data:`MAX_LOG_LINES` lines, after a line that says how many were left out.
    """
    lines = log.splitlines()
    if len(lines) <= MAX_LOG_LINES:
        return log
    left_out = len(lines) - MAX_LOG_LINES
    kept = lines[-MAX_LOG_LINES:]
    kept_text = "\n".join(kept)
    return f"[the log's first {left_out} lines are left out]\n{kept_text}\n"


def write_run_files(failure: Failure, run_dir: str) -> None:
    """
    Write the run's facts (``run.json``) and the end of its failed steps' log (``failed.log``).

    :param failure: The failure.
    :param run_dir: The folder to write them in.
    :raises subprocess.CalledProcessError: When ``gh`` fails.
    """
    steps = failed_steps(failure.repository, failure.run_id)
    facts = {
        "repository": failure.repository,
        "workflow": failure.workflow_name,
        "workflow_file": failure.workflow_path,
        "branch": failure.branch,
        "event": failure.event,
        "conclusion": failure.conclusion,
        "created_at": failure.created_at,
        "commit": failure.head_sha,
        "run_url": failure.run_url,
        "failed_steps": steps,
    }
    facts_text = json.dumps(facts, indent=2)
    with open(os.path.join(run_dir, "run.json"), "w", encoding="utf-8") as facts_file:
        facts_file.write(facts_text + "\n")
    log = run("gh", "run", "view", str(failure.run_id), "--repo", failure.repository, "--log-failed", strip=False)
    if not log.strip():
        log = "[GitHub has no log for this run: it failed before any step ran, e.g. on an invalid workflow file]\n"
    tail = log_tail(log)
    with open(os.path.join(run_dir, "failed.log"), "w", encoding="utf-8") as log_file:
        log_file.write(tail)


def clone(failure: Failure, repo_dir: str) -> None:
    """
    Check out the failure's branch, without credentials: the repositories are public.

    :param failure: The failure.
    :param repo_dir: The folder to clone into.
    :raises subprocess.CalledProcessError: When ``git`` fails.
    """
    url = f"https://github.com/{failure.repository}.git"
    run(
        "git", "clone", "--quiet", "--depth", CLONE_DEPTH, "--single-branch", "--branch", failure.branch,
        url, repo_dir,
    )  # fmt: skip


def prepare(failure: Failure, folder: str) -> None:
    """
    Give a failure its folder: ``run/`` with its log and facts, and ``repo/`` with the checkout.

    On an error, the failure is ``skipped``, with the reason.

    :param failure: The failure. Its :attr:`Failure.folder` is set.
    :param folder: The failure's folder, which must not exist yet.
    """
    failure.folder = folder
    run_dir = os.path.join(folder, "run")
    repo_dir = os.path.join(folder, "repo")
    os.makedirs(run_dir)
    try:
        write_run_files(failure, run_dir)
        clone(failure, repo_dir)
        failure.checkout_sha = run("git", "-C", repo_dir, "rev-parse", "HEAD")
    except subprocess.CalledProcessError as error:
        failure.status = SKIPPED
        failure.reason = f"couldn't read its log or code: {error_line(error)}"


def scan_repository(repository: dict, since: datetime) -> list[Failure]:
    """
    Find one repository's failures, and the open pull requests of earlier runs.

    :param repository: The repository, as ``github_cli.repositories`` lists it.
    :param since: The start of the period, in UTC.
    :returns: Its failures. When listing them failed, one ``error`` failure that says so.
    """
    name = repository["name"]
    try:
        workflow_runs = completed_runs(name, since)
        failures = failures_of(repository, workflow_runs)
        for failure in failures:
            failure.pull_request_url = open_fix_pull_request(failure)
    except (subprocess.CalledProcessError, ValueError) as error:
        failure = Failure(repository=name, workflow_name="", workflow_path="", branch="", run_id=0, run_url="")
        failure.status = ERROR
        failure.reason = f"couldn't list its runs: {describe_error(error)}"
        return [failure]
    for failure in failures:
        if failure.pull_request_url:
            failure.status = PR_EXISTS
    return failures


def describe_error(error: Exception) -> str:
    """
    Say what went wrong, in one line.

    :param error: A failed command, or a response that wasn't what was expected.
    :returns: The command's last line of error output, or the exception's text.
    """
    if isinstance(error, subprocess.CalledProcessError):
        return error_line(error)
    return str(error)


def find(repositories: list[dict], since: datetime, max_fixes: int, work_dir: str) -> list[Failure]:
    """
    Find every repository's failures, and prepare the newest ``max_fixes`` of them for Claude Code.

    :param repositories: The repositories, as ``github_cli.repositories`` lists them.
    :param since: The start of the period, in UTC.
    :param max_fixes: The most failures to prepare. The others are ``skipped``.
    :param work_dir: The folder that gets one subfolder per prepared failure.
    :returns: Every failure, newest first, and one ``error`` per repository that couldn't be read.
    """
    failures = []
    for repository in repositories:
        found = scan_repository(repository, since)
        failures.extend(found)
    failures.sort(key=lambda failure: failure.created_at, reverse=True)
    prepared = 0
    for failure in failures:
        if failure.status != FOUND:
            continue
        if prepared >= max_fixes:
            failure.status = SKIPPED
            failure.reason = f"over this run's limit of {max_fixes} fixes"
            continue
        prepared += 1
        folder = os.path.join(work_dir, str(prepared))
        prepare(failure, folder)
    return failures


def period_start(now: datetime, hours: int) -> datetime:
    """
    Return when the period that is looked at starts.

    :param now: The current time, in UTC.
    :param hours: How long the period is.
    :returns: ``now`` less ``hours``.
    """
    return now - timedelta(hours=hours)
