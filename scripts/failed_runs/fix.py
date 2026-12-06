"""Have Claude Code diagnose each prepared failure, and fix it in the failure's checkout.

For each ``found`` failure, ``claude -p`` runs in its checkout (``repo/``), with the run's facts and
log (``run/``) and this repository's ``.github/prompts`` as the only other folders it may read. It
follows ``.github/prompts/failed-run-fix.md`` and the checkout's own skills (``.claude/skills/``),
may edit the checkout's files, and may run only the read-only commands of
``.github/prompts/failed-run-fix.settings.json``. It never commits or pushes: ``publish`` does
that, later, in a fresh checkout of its own.

Claude's environment holds no credential but its Anthropic one: the log it reads may hold text that
someone wrote to make it misbehave, so there is nothing for it to leak. The last line of its final
answer is its verdict, which sets the failure's status:

``Verdict: fixed``
    ``fixed``: the checkout holds the fix, which ``publish`` proposes.
``Verdict: transient``
    ``transient``: a passing outage; re-running the workflow should pass.
``Verdict: needs-person`` (or anything else)
    ``needs-person``: the diagnosis is in the report, and the fix is a person's.

It uses only Python's standard library.
"""

import json
import os
import subprocess  # nosec B404: runs the claude cli, with a fixed argument list
from pathlib import Path

from failed_runs.common import ERROR, FIXED, FOUND, NEEDS_PERSON, TRANSIENT, Failure
from pod_log.review_stream import ReviewResult

PROMPTS_DIR = str(Path(__file__).resolve().parents[2] / ".github" / "prompts")
"""This repository's prompts folder, as an absolute path: Claude Code runs in another checkout."""

INSTRUCTIONS_FILE = os.path.join(PROMPTS_DIR, "failed-run-fix.md")
"""Claude's instructions, which the prompt tells it to read first."""

PERMISSIONS_FILE = os.path.join(PROMPTS_DIR, "failed-run-fix.settings.json")
"""Claude Code's permission rules."""

TOOLS = "Read,Grep,Glob,Edit,Write,Bash,Skill,TodoWrite"
"""The built-in tools Claude Code may use.

The settings file narrows Bash to read-only commands. Skill loads the checkout's own Agent Skills, in
``.claude/skills/``, e.g. its ``*-ci-failures`` skill.
"""

TIMEOUT_SECONDS = 20 * 60
"""The most one failure may take.

A run that takes longer is stopped, and is an ``error``.
"""

KEPT_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "RUNNER_TEMP", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC")
"""The only variables Claude Code gets, besides one Anthropic credential: none of them is a secret."""

VERDICTS = {"fixed": FIXED, "transient": TRANSIENT, "needs-person": NEEDS_PERSON}
"""The verdicts the instructions ask for, and the status each one gives."""


def claude_environment(environ: dict[str, str]) -> dict[str, str]:
    """
    Build Claude Code's environment: :data:`KEPT_ENV`, and exactly one Anthropic credential.

    :param environ: The step's environment, e.g. ``os.environ``.
    :returns: The environment, with ``CLAUDE_CODE_OAUTH_TOKEN`` (a Claude subscription) if it is
        set, else ``ANTHROPIC_API_KEY`` (API credit).
    :raises SystemExit: When neither is set.
    """
    env = {}
    for name in KEPT_ENV:
        if name in environ:
            env[name] = environ[name]
    oauth_token = environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
    api_key = environ.get("ANTHROPIC_API_KEY", "")
    if oauth_token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = oauth_token
    elif api_key:
        env["ANTHROPIC_API_KEY"] = api_key
    else:
        print("::error::Set the CLAUDE_CODE_OAUTH_TOKEN or ANTHROPIC_API_KEY secret.")
        raise SystemExit(1)
    return env


def prompt(failure: Failure, dry_run: bool) -> str:
    """
    Write the message that starts one fix: where things are.

    The instructions are in a file.

    :param failure: The failure.
    :param dry_run: Whether the fix will only be reported, not proposed.
    :returns: The message.
    """
    run_dir = os.path.join(failure.folder, "run")
    mode = "Dry run: the fix is reported, not proposed." if dry_run else "The fix is proposed as a draft pull request."
    lines = [
        f"A GitHub Actions run failed. Diagnose it and fix it, following {INSTRUCTIONS_FILE}. Read that file first.",
        "",
        f"- Repository: {failure.repository}, checked out in the current directory at its {failure.branch} branch",
        f"- Workflow: {failure.workflow_path}",
        f"- The run's facts: {run_dir}/run.json",
        f"- The end of its failed steps' log: {run_dir}/failed.log",
        f"- Mode: {mode}",
        "",
    ]
    return "\n".join(lines)


def claude_command(failure: Failure, model: str, max_budget_usd: str, dry_run: bool) -> list[str]:
    """
    Return the ``claude`` command line for one failure.

    :param failure: The failure.
    :param model: The Claude model, e.g. ``claude-opus-5-5``.
    :param max_budget_usd: The most it may spend, in US dollars.
    :param dry_run: Whether the fix will only be reported.
    :returns: The command and its arguments, for :func:`subprocess.run`, without a shell.
    """
    message = prompt(failure, dry_run)
    run_dir = os.path.join(failure.folder, "run")
    return [
        "claude", "-p", message,
        "--model", model,
        "--settings", PERMISSIONS_FILE,
        "--permission-mode", "dontAsk",
        "--tools", TOOLS,
        "--strict-mcp-config",
        "--add-dir", run_dir,
        "--add-dir", PROMPTS_DIR,
        "--max-budget-usd", max_budget_usd,
        "--output-format", "json",
        "--no-session-persistence",
    ]  # fmt: skip


def parse_result(output: str) -> ReviewResult | None:
    """
    Read Claude Code's ``--output-format json`` answer: one ``result`` object.

    :param output: What ``claude`` printed.
    :returns: The result, or None when it printed no JSON object.
    """
    try:
        event = json.loads(output)
    except ValueError:
        return None
    if not isinstance(event, dict):
        return None
    return ReviewResult.from_event(event)


def plain_line(line: str) -> str:
    """
    Lowercase a line, without the white space and Markdown emphasis around it.

    :param line: A line of Claude's answer, e.g. ``**Verdict: fixed**``.
    :returns: E.g. ``verdict: fixed``.
    """
    stripped = line.strip()
    unemphasized = stripped.strip("*_` ")
    return unemphasized.lower()


def verdict_status(answer: str) -> str:
    """
    Read the verdict on the answer's last non-empty line, e.g. ``Verdict: fixed``.

    :param answer: Claude's final answer.
    :returns: The status it gives, or ``needs-person`` when there is no verdict Claude may give.
    """
    lines = answer.strip().splitlines()
    if not lines:
        return NEEDS_PERSON
    last_line = plain_line(lines[-1])
    if not last_line.startswith("verdict:"):
        return NEEDS_PERSON
    verdict = last_line.split(":", 1)[1]
    verdict = verdict.strip(" *_.`")
    return VERDICTS.get(verdict, NEEDS_PERSON)


def without_verdict(answer: str) -> str:
    """
    Remove the verdict line from the end of an answer, for the pull request's body.

    :param answer: Claude's final answer.
    :returns: The answer, without its last line when that is the verdict.
    """
    lines = answer.strip().splitlines()
    if not lines:
        return ""
    last_line = plain_line(lines[-1])
    if last_line.startswith("verdict:"):
        lines = lines[:-1]
    text = "\n".join(lines)
    return text.strip()


def apply_result(failure: Failure, result: ReviewResult | None) -> None:
    """
    Set a failure's status, diagnosis and cost from how Claude Code ended.

    :param failure: The failure.
    :param result: Claude Code's result, or None when it printed none.
    """
    if result is None:
        failure.status = ERROR
        failure.reason = "Claude Code didn't finish"
        return
    failure.cost_usd = result.total_cost_usd or 0.0
    if result.is_error:
        failure.status = ERROR
        failure.reason = f"Claude Code failed: {result.describe()}"
        return
    answer = result.answer or ""
    failure.status = verdict_status(answer)
    failure.diagnosis = without_verdict(answer)


def fix_one(failure: Failure, model: str, max_budget_usd: str, dry_run: bool, env: dict[str, str]) -> None:
    """
    Run Claude Code on one failure, and record how it went.

    :param failure: A ``found`` failure, with its folder.
    :param model: The Claude model.
    :param max_budget_usd: The most it may spend, in US dollars.
    :param dry_run: Whether the fix will only be reported.
    :param env: Claude Code's environment, from :func:`claude_environment`.
    """
    command = claude_command(failure, model, max_budget_usd, dry_run)
    repo_dir = os.path.join(failure.folder, "repo")
    try:
        completed = subprocess.run(  # nosec B603: a fixed command, no shell
            command, cwd=repo_dir, env=env, capture_output=True, text=True, check=False, timeout=TIMEOUT_SECONDS
        )
    except subprocess.TimeoutExpired:
        failure.status = ERROR
        failure.reason = f"Claude Code took longer than {TIMEOUT_SECONDS // 60} minutes"
        return
    result = parse_result(completed.stdout)
    apply_result(failure, result)


def fix(failures: list[Failure], model: str, max_budget_usd: str, dry_run: bool, environ: dict[str, str]) -> None:
    """
    Run Claude Code on every ``found`` failure, one after another.

    Prints one line per failure: its repository, workflow and new status, never Claude's answer.

    :param failures: Every failure. Only the ``found`` ones change.
    :param model: The Claude model.
    :param max_budget_usd: The most each failure may spend, in US dollars.
    :param dry_run: Whether the fixes will only be reported.
    :param environ: The step's environment, which holds the Anthropic credential.
    """
    to_fix = [failure for failure in failures if failure.status == FOUND]
    if not to_fix:
        print("No failure to fix.")
        return
    env = claude_environment(environ)
    for failure in to_fix:
        fix_one(failure, model, max_budget_usd, dry_run, env)
        print(f"{failure.repository} {failure.workflow_path}: {failure.status}")
