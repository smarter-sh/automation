#!/usr/bin/env python3
"""Have Claude Code check how the platform handles the probes, and fix the shortcomings it finds.

Usage::

    python3 -E -s scripts/intrusion_watch/review.py run
    python3 -E -s scripts/intrusion_watch/review.py summarize
    python3 -E -s scripts/intrusion_watch/review.py slack --channel smarter --title "..." --run-url URL

The intrusion watch (``.github/workflows/intrusionWatch.yml``) runs these when its probe found a
shortcoming that was not reviewed in the past week: a probe that was served, failed, or counted toward
no throttle, or a long burst that the platform never slowed down.

``run``
    Runs ``claude -p`` in the checkout of smarter-sh/smarter, following this repository's
    ``.github/prompts/intrusion-watch.md``, with the facts file (the results without the addresses).
    Claude reads the middleware and verifies, in the code, what the platform does with probes
    (blocking, throttling, its 4xx answers), and keeps smarter's issues current through the Smarter
    Project MCP server: an issue for each shortcoming, and a draft pull request when the fix is small
    and safe. Its environment holds no AWS, Kubernetes or GitHub credential. A failed run is retried
    once, as :mod:`pod_log.review` does, and only if it wrote nothing to GitHub.
``summarize``
    Appends Claude's final answer to the run's page.
``slack``
    Posts one message listing each issue and pull request that Claude wrote, taken from the MCP
    server's results, not from what Claude says. A run that wrote nothing posts nothing.

It uses only Python's standard library, and the pod log review's modules, which run Claude Code the
same way.
"""

import argparse
import os
import subprocess  # nosec B404: runs the claude cli, with a fixed argument list
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent)
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from pod_log.review import claude_environment, succeeded, worth_retrying  # noqa: E402
from pod_log.review_slack import actions, actions_message  # noqa: E402
from pod_log.review_stream import final_result, write_attempts  # noqa: E402
from slack_post import post  # noqa: E402

ATTEMPTS = 2
"""The first run, and one retry when it is safe."""

RETRY_DELAY_SECONDS = 120
"""How long to wait before the retry."""

MAX_SUMMARY_CHARS = 500_000
"""The most of Claude's final answer written to the run's page: GitHub refuses a summary over 1 MiB."""

PROMPTS_DIR = str(Path(__file__).resolve().parents[2] / ".github" / "prompts")
"""This repository's prompts folder, as an absolute path: Claude runs in the smarter checkout."""

INSTRUCTIONS_FILE = os.path.join(PROMPTS_DIR, "intrusion-watch.md")
"""Claude's instructions."""

PERMISSIONS_FILE = os.path.join(PROMPTS_DIR, "intrusion-watch.settings.json")
"""Claude Code's permission rules."""

TOOLS = "Read,Grep,Glob,Bash,Skill,TodoWrite"
"""The built-in tools Claude Code may use.

The MCP server's tools come from its configuration.
"""


@dataclass(frozen=True)
class Settings:  # pylint: disable=too-many-instance-attributes
    """The review's settings, from the environment that the workflow sets."""

    #: The environment, e.g. ``prod``.
    environment: str
    #: The checkout of smarter-sh/smarter, where Claude Code runs.
    smarter_dir: str
    #: The environment's domain, e.g. ``ubc.smarter.sh``.
    platform_domain: str
    #: The results of the probe, without the addresses.
    facts_file: str
    #: The workflow run's url.
    run_url: str
    #: The branch that fix pull requests merge into.
    pr_base: str
    #: The most issues to open.
    max_new_issues: str
    #: The most comments to add to existing issues.
    max_comments: str
    #: The most fix pull requests to open.
    max_pull_requests: str
    #: The most that one Claude Code run may spend, in US dollars.
    max_budget_usd: str
    #: Whether to write nothing to GitHub.
    dry_run: bool
    #: The Claude model.
    claude_model: str
    #: The runner's temporary folder; ``claude/`` in it holds the MCP configuration and the stream.
    runner_temp: str
    #: The run's page, or ``os.devnull``.
    github_step_summary: str

    @classmethod
    def from_env(cls) -> "Settings":
        """
        Read the settings from the environment.

        :returns: The settings; a variable that isn't set gets its default.
        """

        def env(name: str, default: str = "") -> str:
            """Read an environment variable, falling back when it is unset or empty.

            :param name: The variable's name.
            :param default: The value when it is unset or empty.
            :returns: The value.
            """
            return os.environ.get(name, "") or default

        return cls(
            environment=env("ENVIRONMENT"),
            smarter_dir=env("SMARTER_DIR", os.getcwd()),
            platform_domain=env("PLATFORM_DOMAIN"),
            facts_file=env("FACTS_FILE"),
            run_url=env("RUN_URL"),
            pr_base=env("PR_BASE", "alpha"),
            max_new_issues=env("MAX_NEW_ISSUES", "3"),
            max_comments=env("MAX_COMMENTS", "3"),
            max_pull_requests=env("MAX_PULL_REQUESTS", "2"),
            max_budget_usd=env("MAX_BUDGET_USD", "10"),
            dry_run=env("DRY_RUN") == "true",
            claude_model=env("CLAUDE_MODEL"),
            runner_temp=env("RUNNER_TEMP", "/tmp"),  # nosec B108: GitHub always sets RUNNER_TEMP
            github_step_summary=env("GITHUB_STEP_SUMMARY", os.devnull),
        )

    @property
    def claude_dir(self) -> str:
        """Return the folder of the MCP configuration and the stream.

        :returns: ``claude/`` in :attr:`runner_temp`.
        """
        return os.path.join(self.runner_temp, "claude")

    @property
    def stream_path(self) -> str:
        """Return the path of Claude Code's stream-json output.

        :returns: ``stream.jsonl`` in :attr:`claude_dir`.
        """
        return os.path.join(self.claude_dir, "stream.jsonl")


def review_mode(dry_run: bool) -> str:
    """
    Tell Claude whether to write to GitHub.

    :param dry_run: Whether the run writes nothing to GitHub.
    :returns: The prompt's mode line, without its label.
    """
    if dry_run:
        return "DRY RUN: write nothing to GitHub. Report what you would have opened, commented and proposed."
    return "Act: write issues, comments and pull requests within the limits."


def prompt(settings: Settings) -> str:
    """
    Write the message that starts the review: the run's parameters.

    :param settings: The review's settings.
    :returns: The message.
    """
    today = datetime.now(timezone.utc)
    mode = review_mode(settings.dry_run)
    limits = (
        f"{settings.max_new_issues} new issues, {settings.max_comments} comments, "
        f"{settings.max_pull_requests} pull requests"
    )
    lines = [
        f"Check how the Smarter platform handles intrusion probes, following {INSTRUCTIONS_FILE}. "
        "Read that file first.",
        "",
        f"- Environment: {settings.environment}, https://{settings.platform_domain}",
        f"- Facts of the period (probes, bursts, outcomes, shortcomings): {settings.facts_file}",
        f"- Date: {today:%Y-%m-%d}",
        f"- Workflow run: {settings.run_url}",
        f"- Pull request base branch: {settings.pr_base}",
        f"- Limits for this run: {limits}",
        f"- Mode: {mode}",
        "",
    ]
    return "\n".join(lines)


def claude_command(settings: Settings, message: str) -> list[str]:
    """
    Give the ``claude`` command line.

    :param settings: The review's settings.
    :param message: The prompt.
    :returns: The command and its arguments, for :func:`subprocess.run`, without a shell.
    """
    facts_dir = os.path.dirname(settings.facts_file)
    return [
        "claude",
        "-p",
        message,
        "--model",
        settings.claude_model,
        "--settings",
        PERMISSIONS_FILE,
        "--permission-mode",
        "dontAsk",
        "--tools",
        TOOLS,
        "--mcp-config",
        os.path.join(settings.claude_dir, "mcp.json"),
        "--strict-mcp-config",
        "--add-dir",
        facts_dir,
        "--add-dir",
        PROMPTS_DIR,
        # "//" starts an absolute path in a permission rule: claude_dir is absolute.
        "--disallowedTools",
        f"Read(/{settings.claude_dir}/**)",
        "--max-budget-usd",
        settings.max_budget_usd,
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
    ]


def review_once(settings: Settings, command: list[str], env: dict[str, str]) -> int:
    """
    Run Claude Code once, in the smarter checkout, replacing the stream with its output.

    :param settings: The review's settings.
    :param command: The command line.
    :param env: The environment, without credentials but the Anthropic one.
    :returns: Claude Code's exit status.
    """
    with open(settings.stream_path, "w", encoding="utf-8") as stream:
        completed = subprocess.run(command, cwd=settings.smarter_dir, env=env, stdout=stream, check=False)  # nosec B603
    return completed.returncode


def run(settings: Settings) -> int:
    """
    Run the review, and once more if it failed in a way that is safe to retry.

    :param settings: The review's settings.
    :returns: 0 if an attempt succeeded, else 1.
    """
    env = claude_environment()
    message = prompt(settings)
    command = claude_command(settings, message)
    for attempt in range(1, ATTEMPTS + 1):
        status = review_once(settings, command, env)
        result = final_result(settings.stream_path)
        if succeeded(status, result):
            return 0
        writes = write_attempts(settings.stream_path)
        ending = result.describe() if result else "did not finish"
        print(f"Attempt {attempt} failed: exit status {status}, {ending}, GitHub writes: {writes}.")
        is_last_attempt = attempt == ATTEMPTS
        if is_last_attempt or not worth_retrying(result, writes):
            return 1
        print(f"Retrying in {RETRY_DELAY_SECONDS} seconds.")
        time.sleep(RETRY_DELAY_SECONDS)
    return 1


def summarize(settings: Settings) -> int:
    """
    Append Claude's final answer, and the run's turns and cost, to the run's page.

    :param settings: The review's settings.
    :returns: 1 if the run ended in an error, else 0.
    """
    result = final_result(settings.stream_path)
    with open(settings.github_step_summary, "a", encoding="utf-8") as summary:
        if result is None:
            summary.write("Claude Code did not finish: see the step above.\n")
            return 0
        answer = result.answer or "Claude Code returned no summary."
        answer = answer[:MAX_SUMMARY_CHARS]
        description = result.describe()
        summary.write(f"\n# How the platform handles probes: Claude Code's review\n\n{answer}\n\n---\n{description}\n")
    if not result.is_error:
        return 0
    print(f"Claude Code failed: {result.describe()}")
    return 1


def slack(settings: Settings, channel: str, title: str) -> int:
    """
    Post the issues and pull requests that Claude wrote, if any.

    :param settings: The review's settings, for the stream's path and the run's url.
    :param channel: The Slack channel.
    :param title: The message's heading.
    :returns: 0, or 1 if Slack refused the message.
    """
    if not os.path.exists(settings.stream_path):
        print("Claude Code wrote no output, so there is nothing to post.")
        return 0
    lines = actions(settings.stream_path)
    if not lines:
        print("Claude Code wrote nothing to GitHub, so nothing is posted.")
        return 0
    text = actions_message(title, lines, settings.run_url)
    token = os.environ.get("SLACK_BOT_TOKEN", "")
    if not token:
        print("::warning::SLACK_BOT_TOKEN is not set, so nothing is posted.")
        return 0
    try:
        post(channel, text, token)
    except (OSError, RuntimeError, ValueError) as e:
        print(f"::error::The Slack message was not posted: {e}")
        return 1
    print(f"posted {len(lines)} GitHub write(s) to {channel}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """
    Run the command named on the command line.

    :param argv: The command line, without the program's name; None reads ``sys.argv``.
    :returns: The command's exit status.
    """
    parser = argparse.ArgumentParser(description="Have Claude Code check how the platform handles the probes.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="run the review")
    commands.add_parser("summarize", help="put the review's answer on the run's page")
    slack_parser = commands.add_parser("slack", help="post what the review wrote to GitHub")
    slack_parser.add_argument("--channel", required=True, help="the Slack channel")
    slack_parser.add_argument("--title", required=True, help="the message's heading")
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    if args.command == "run":
        return run(settings)
    if args.command == "summarize":
        return summarize(settings)
    return slack(settings, args.channel, args.title)


if __name__ == "__main__":
    sys.exit(main())
