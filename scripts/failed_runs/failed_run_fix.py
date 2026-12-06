#!/usr/bin/env python3
"""Find the smarter-sh repositories' failed workflow runs that aren't tests, fix them, and report.

The command line of ``.github/workflows/failedRunFix.yml``. Each subcommand is one of its steps,
and they share one file of results, ``--failures``::

    python3 -E -s scripts/failed_runs/failed_run_fix.py find --failures F --work-dir D --hours 25 --max-fixes 5
    python3 -E -s scripts/failed_runs/failed_run_fix.py fix --failures F --model M --max-budget-usd 5
    python3 -E -s scripts/failed_runs/failed_run_fix.py publish --failures F --run-url URL
    python3 -E -s scripts/failed_runs/failed_run_fix.py report --failures F --run-url URL --hours 25 \\
        --summary S > slack.txt

``find`` (``failed_runs.find``) lists every repository's failed runs and prepares the newest for
Claude Code; ``fix`` (``failed_runs.fix``) runs Claude Code on each; ``publish``
(``failed_runs.publish``) proposes each fix as a draft pull request; ``report``
(``failed_runs.report``) writes the run's summary, prints the Slack message, and fails when this
workflow itself failed at something. ``fix``, ``publish`` and ``report`` take ``--dry-run``.

It uses only Python's standard library, and ``gh`` authenticated through ``GH_TOKEN`` (``find`` and
``publish``) or the Anthropic credential (``fix``).
"""

import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

# Run by its path, a script has only its own folder on sys.path. Add scripts/, for the packages and
# the shared modules.
SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent)
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

from failed_runs import find, fix, publish, report  # noqa: E402
from failed_runs.common import Failure  # noqa: E402
from github_cli import repositories  # noqa: E402
from result_files import load_results, save_results  # noqa: E402


def only_repository(found: list[dict], name: str) -> list[dict]:
    """
    Keep one repository, when the run asks for one.

    :param found: The organization's repositories.
    :param name: ``owner/name``, a bare name, or an empty string for all of them.
    :returns: The repositories to look at.
    """
    if not name:
        return found
    full_name = name if "/" in name else f"smarter-sh/{name}"
    return [repository for repository in found if repository["name"] == full_name]


def run_find(args: argparse.Namespace) -> int:
    """
    Find the failures, prepare them, and save them.

    :param args: The command line.
    :returns: 0.
    """
    now = datetime.now(timezone.utc)
    since = find.period_start(now, args.hours)
    found = repositories()
    chosen = only_repository(found, args.repository)
    failures = find.find(chosen, since, args.max_fixes, args.work_dir)
    save_results(failures, args.failures)
    print(f"{len(chosen)} repositories, {len(failures)} failed workflows.")
    for failure in failures:
        print(f"{failure.repository} {failure.workflow_path} {failure.branch}: {failure.status}")
    return 0


def load(path: str) -> list[Failure]:
    """
    Read the failures that an earlier step saved.

    :param path: The file.
    :returns: The failures, or none when the file is missing.
    """
    failures = load_results(Failure, path)
    return failures or []


def run_fix(args: argparse.Namespace) -> int:
    """
    Run Claude Code on each prepared failure, and save how it went.

    :param args: The command line.
    :returns: 0.
    """
    failures = load(args.failures)
    try:
        fix.fix(failures, args.model, args.max_budget_usd, args.dry_run, dict(os.environ))
    finally:
        save_results(failures, args.failures)
    return 0


def run_publish(args: argparse.Namespace) -> int:
    """
    Propose each fix as a draft pull request, and save how it went.

    :param args: The command line.
    :returns: 0.
    """
    failures = load(args.failures)
    try:
        publish.publish(failures, args.run_url, args.dry_run)
    finally:
        save_results(failures, args.failures)
    return 0


def run_report(args: argparse.Namespace) -> int:
    """
    Write the summary, and print the Slack message.

    :param args: The command line.
    :returns: 1 when this workflow failed at something, else 0.
    """
    loaded = load_results(Failure, args.failures)
    if loaded is None:
        # find failed before it saved anything: say so, rather than report a clean day.
        with open(args.summary, "a", encoding="utf-8") as summary_file:
            summary_file.write("# Failed Run Fix\n\nThe failed runs couldn't be listed: see the step's log.\n")
        print(f"*Failed Run Fix*: the failed runs couldn't be listed. <{args.run_url}|Run>")
        return 1
    failures = loaded
    page = report.summary(failures, args.run_url, args.hours, args.dry_run)
    with open(args.summary, "a", encoding="utf-8") as summary_file:
        summary_file.write(page)
    message = report.slack_message(failures, args.run_url, args.hours, args.dry_run)
    print(message)
    if report.has_errors(failures):
        return 1
    return 0


def parser() -> argparse.ArgumentParser:
    """
    Describe the command line.

    :returns: The parser.
    """
    module_doc = __doc__ or ""
    description = module_doc.splitlines()[0]
    top = argparse.ArgumentParser(description=description)
    commands = top.add_subparsers(dest="command", required=True)

    find_command = commands.add_parser("find", help="find and prepare the failures")
    find_command.add_argument("--work-dir", required=True, help="where each failure gets its folder")
    find_command.add_argument("--hours", type=int, default=25, help="how far back to look")
    find_command.add_argument("--max-fixes", type=int, default=5, help="the most failures to prepare")
    find_command.add_argument("--repository", default="", help="only this repository")

    fix_command = commands.add_parser("fix", help="run Claude Code on each failure")
    fix_command.add_argument("--model", required=True)
    fix_command.add_argument("--max-budget-usd", default="5")
    fix_command.add_argument("--dry-run", action="store_true")

    publish_command = commands.add_parser("publish", help="propose each fix as a draft pull request")
    publish_command.add_argument("--run-url", required=True)
    publish_command.add_argument("--dry-run", action="store_true")

    report_command = commands.add_parser("report", help="write the summary, print the Slack message")
    report_command.add_argument("--run-url", required=True)
    report_command.add_argument("--hours", type=int, default=25)
    report_command.add_argument("--summary", default=os.devnull, help="the run page's summary file")
    report_command.add_argument("--dry-run", action="store_true")

    for command in (find_command, fix_command, publish_command, report_command):
        command.add_argument("--failures", required=True, help="the results file the steps share")
    return top


def main(argv: list[str] | None = None) -> int:
    """
    Run the subcommand named on the command line.

    :param argv: The arguments, without the program's name, or None for ``sys.argv``.
    :returns: Its exit status.
    """
    args = parser().parse_args(argv)
    commands = {"find": run_find, "fix": run_fix, "publish": run_publish, "report": run_report}
    command = commands[args.command]
    return command(args)


if __name__ == "__main__":
    sys.exit(main())
