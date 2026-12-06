"""Propose each of Claude Code's fixes as a draft pull request into the branch whose run failed.

Claude Code's checkout is never committed from, nor is git run in it with a credential: Claude could
write to it, and git runs what a repository's ``.git/`` tells it to (hooks, ``core.fsmonitor``). So
each fix is copied, file by file, into a fresh checkout of the branch, and committed and pushed
from there.

Before anything is pushed, :func:`refusal` checks the change, and refuses one that

- is larger than :data:`MAX_FILES` files or :data:`MAX_LINES` changed lines: a fix this job proposes
  is small, and a person makes the larger ones;
- adds a line that looks like a credential (:data:`CREDENTIAL_PATTERNS`);
- adds, to a file under ``.github/``, a line that names a secret or ``pull_request_target``
  (:data:`WORKFLOW_PATTERNS`). The pushed branch's workflows run, and a change made from a log that
  anyone could have written into must not reach a secret through them.

Each pull request is a draft, on a new branch (:func:`failed_runs.common.branch_name`), so nothing is
ever force-pushed, and a person reviews it before it is merged.

It uses only Python's standard library, ``git`` and ``gh``, authenticated through ``GH_TOKEN``.
"""

import filecmp
import os
import re
import shutil
import subprocess  # nosec B404: only to catch CalledProcessError

from failed_runs.common import ERROR, FIXED, NEEDS_PERSON, PR_OPENED, REFUSED, WOULD_OPEN, Failure, branch_name
from failed_runs.find import clone
from github_cli import error_line, run

MAX_FILES = 20
"""The most files one fix may change."""

MAX_LINES = 400
"""The most lines one fix may add and remove, together."""

MAX_BODY_CHARS = 60_000
"""The most of the diagnosis that goes in a pull request's body.

GitHub refuses one over 65,536.
"""

CREDENTIAL_PATTERNS = (
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"xox[abposr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}"),
    re.compile(r"\bA(?:KIA|SIA)[A-Z0-9]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)
"""What an added line may not hold anywhere: tokens and keys."""

WORKFLOW_PATTERNS = (
    re.compile(r"\bsecrets\s*\."),
    re.compile(r"\bsecrets\s*\["),
    re.compile(r"pull_request_target"),
)
"""What an added line of a file under ``.github/`` may not hold."""

TITLE_PATTERN = re.compile(r"^(fix|ci|build|chore|docs|refactor|perf)(\([a-z0-9._/-]+\))?!?: \S.{0,90}$")
"""A conventional-commit subject, the only title Claude may give its fix."""

BOT_NAME = "github-actions[bot]"
"""The fix commit's author."""

BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
"""The fix commit author's email: GitHub's own address for the Actions bot."""

NO_CHANGE = "no change"
"""What :func:`stage_fix` says when Claude Code's checkout is the same as the fresh one."""


def tree_files(root: str) -> dict[str, str]:
    """
    List a checkout's files and symbolic links, without ``.git/``.

    :param root: The checkout.
    :returns: Each one's path, relative to ``root`` and with ``/`` separators, mapped to its full path.
    """
    found = {}
    for directory, subdirectories, file_names in os.walk(root):
        if ".git" in subdirectories:
            subdirectories.remove(".git")
        for name in subdirectories + file_names:
            full_path = os.path.join(directory, name)
            is_plain_directory = os.path.isdir(full_path) and not os.path.islink(full_path)
            if is_plain_directory:
                continue
            relative = os.path.relpath(full_path, root)
            key = relative.replace(os.sep, "/")
            found[key] = full_path
    return found


def same_entry(changed_path: str, original_path: str) -> bool:
    """
    Return whether two files, or two symbolic links, are the same.

    :param changed_path: The entry in Claude Code's checkout.
    :param original_path: The entry in the fresh checkout.
    :returns: Whether both are links to the same target, or both are files with the same bytes.
    """
    changed_is_link = os.path.islink(changed_path)
    original_is_link = os.path.islink(original_path)
    if changed_is_link or original_is_link:
        if changed_is_link != original_is_link:
            return False
        return os.readlink(changed_path) == os.readlink(original_path)
    return filecmp.cmp(changed_path, original_path, shallow=False)


def changed_entries(fixed_root: str, fresh_root: str) -> tuple[list[str], list[str]]:
    """
    Compare Claude Code's checkout with a fresh one.

    :param fixed_root: Claude Code's checkout.
    :param fresh_root: A fresh checkout of the same branch.
    :returns: The paths Claude added or changed, and the paths it removed, both sorted.
    """
    fixed = tree_files(fixed_root)
    fresh = tree_files(fresh_root)
    written = []
    for path, full_path in fixed.items():
        original = fresh.get(path)
        if original is None:
            written.append(path)
            continue
        if not same_entry(full_path, original):
            written.append(path)
    removed = []
    for path in fresh:
        if path not in fixed:
            removed.append(path)
    return sorted(written), sorted(removed)


def copy_changes(fixed_root: str, fresh_root: str, written: list[str], removed: list[str]) -> str:
    """
    Copy Claude Code's changes into the fresh checkout.

    :param fixed_root: Claude Code's checkout.
    :param fresh_root: The fresh checkout.
    :param written: The paths it added or changed.
    :param removed: The paths it removed.
    :returns: Why the change can't be copied, e.g. a symbolic link, or an empty string.
    """
    for path in written:
        source = os.path.join(fixed_root, path)
        if os.path.islink(source):
            return f"it adds or changes a symbolic link, {path}"
        target = os.path.join(fresh_root, path)
        target_folder = os.path.dirname(target)
        os.makedirs(target_folder, exist_ok=True)
        shutil.copyfile(source, target)
    for path in removed:
        os.remove(os.path.join(fresh_root, path))
    return ""


def added_lines(diff: str) -> list[tuple[str, str]]:
    """
    List the lines a unified diff adds, with the file each is in.

    :param diff: ``git diff`` output.
    :returns: ``(path, line)`` pairs.
    """
    found = []
    path = ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            path = line[4:]
            path = path.removeprefix("b/")
            continue
        if line.startswith("+"):
            found.append((path, line[1:]))
    return found


def forbidden_line(path: str, line: str) -> str:
    """
    Say why an added line may not be pushed.

    :param path: The file, relative to the checkout.
    :param line: The line.
    :returns: The reason, or an empty string when the line is fine.
    """
    for pattern in CREDENTIAL_PATTERNS:
        if pattern.search(line):
            return f"it adds what looks like a credential to {path}"
    if not path.startswith(".github/"):
        return ""
    for pattern in WORKFLOW_PATTERNS:
        if pattern.search(line):
            return f"it adds a secret or pull_request_target to {path}"
    return ""


def count_lines(numstat: str) -> tuple[int, int, int]:
    """
    Count the files and lines that ``git diff --numstat`` reports.

    :param numstat: Its output: ``added<TAB>removed<TAB>path`` per file, ``-`` for a binary file.
    :returns: The files, the lines added and the lines removed.
    """
    files = 0
    added = 0
    removed = 0
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        files += 1
        if parts[0].isdigit():
            added += int(parts[0])
        if parts[1].isdigit():
            removed += int(parts[1])
    return files, added, removed


def refusal(files: int, changed_lines: int, diff: str) -> str:
    """
    Say why a change may not be pushed.

    :param files: How many files it changes.
    :param changed_lines: How many lines it adds and removes, together.
    :param diff: The change, as ``git diff`` prints it.
    :returns: The reason, or an empty string when it may be pushed.
    """
    if files > MAX_FILES:
        return f"it changes {files} files, more than {MAX_FILES}"
    if changed_lines > MAX_LINES:
        return f"it changes {changed_lines} lines, more than {MAX_LINES}"
    for path, line in added_lines(diff):
        reason = forbidden_line(path, line)
        if reason:
            return reason
    return ""


def split_title(diagnosis: str) -> tuple[str, str]:
    """
    Take the title off the diagnosis's first line, ``Title: fix(ci): ...``.

    :param diagnosis: Claude's answer, without its verdict.
    :returns: The title, or an empty string when the first line holds none or an invalid one, and the
        diagnosis without that line.
    """
    lines = diagnosis.strip().splitlines()
    if not lines:
        return "", ""
    first_line = lines[0].strip()
    if not first_line.lower().startswith("title:"):
        return "", diagnosis.strip()
    title = first_line.split(":", 1)[1]
    title = title.strip(" `*")
    rest = "\n".join(lines[1:])
    body = rest.strip()
    if not TITLE_PATTERN.match(title):
        return "", body
    return title, body


def pull_request_title(failure: Failure) -> str:
    """
    Return the fix's title: Claude's, or one that names the workflow.

    :param failure: The failure.
    :returns: A conventional-commit subject.
    """
    title, _ = split_title(failure.diagnosis)
    if title:
        return title
    return f"fix(ci): repair the {failure.workflow_name} workflow on {failure.branch}"


def pull_request_body(failure: Failure, run_url: str) -> str:
    """
    Write the pull request's body: Claude's diagnosis, and where it came from.

    :param failure: The failure.
    :param run_url: This workflow run's page.
    :returns: The body, in Markdown.
    """
    _, diagnosis = split_title(failure.diagnosis)
    diagnosis = diagnosis[:MAX_BODY_CHARS]
    run_link = f"[{failure.workflow_name} #{failure.run_id}]({failure.run_url})"
    footer = (
        f"Opened by The Smarter Project's daily [Failed Run Fix]({run_url}) workflow, after {run_link} failed "
        f"on `{failure.branch}`. Claude Code wrote this change and its diagnosis from the run's log and this "
        "repository's code, and couldn't run anything: review it, and mark it ready only when its checks pass."
    )
    return f"{diagnosis}\n\n---\n\n{footer}\n"


def stage_fix(failure: Failure, fresh_root: str) -> tuple[str, str]:
    """
    Copy the fix into a fresh checkout and stage it, then check it.

    :param failure: A ``fixed`` failure.
    :param fresh_root: The fresh checkout of its branch.
    :returns: Why it may not be pushed (:data:`NO_CHANGE` when there is nothing to push, or an
        empty string when it may be), and a summary of the change.
    :raises subprocess.CalledProcessError: When ``git`` fails.
    """
    fixed_root = os.path.join(failure.folder, "repo")
    written, removed = changed_entries(fixed_root, fresh_root)
    if not written and not removed:
        return NO_CHANGE, ""
    copy_refusal = copy_changes(fixed_root, fresh_root, written, removed)
    if copy_refusal:
        return copy_refusal, ""
    run("git", "-C", fresh_root, "add", "--all")
    numstat = run("git", "-C", fresh_root, "diff", "--cached", "--numstat")
    diff = run("git", "-C", fresh_root, "diff", "--cached", strip=False)
    files, added, removed_lines = count_lines(numstat)
    change_summary = f"{files} files, +{added} -{removed_lines}"
    reason = refusal(files, added + removed_lines, diff)
    return reason, change_summary


def push_and_open(failure: Failure, fresh_root: str, run_url: str) -> str:
    """
    Commit the staged fix on a new branch, push it, and open a draft pull request into the failed branch.

    :param failure: The failure.
    :param fresh_root: The fresh checkout, with the fix staged.
    :param run_url: This workflow run's page.
    :returns: The pull request's url.
    :raises subprocess.CalledProcessError: When ``git`` or ``gh`` fails.
    """
    branch = branch_name(failure)
    title = pull_request_title(failure)
    body = pull_request_body(failure, run_url)
    message = f"{title}\n\nProposed by the Failed Run Fix workflow, {run_url}, after {failure.run_url} failed.\n"
    run("git", "-C", fresh_root, "config", "user.name", BOT_NAME)
    run("git", "-C", fresh_root, "config", "user.email", BOT_EMAIL)
    run("git", "-C", fresh_root, "commit", "--quiet", "--no-verify", "--file", "-", input_text=message)
    run("git", "-C", fresh_root, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")
    return run(
        "gh", "pr", "create", "--repo", failure.repository, "--base", failure.branch, "--head", branch,
        "--draft", "--title", title, "--body-file", "-", input_text=body,
    )  # fmt: skip


def publish_one(failure: Failure, run_url: str, dry_run: bool) -> None:
    """
    Check one fix and propose it, or, in a dry run, say that it would be.

    :param failure: A ``fixed`` failure. Its status, reason, change summary and pull request change.
    :param run_url: This workflow run's page.
    :param dry_run: Whether to push nothing and open nothing.
    """
    fresh_root = os.path.join(failure.folder, "publish")
    try:
        clone(failure, fresh_root)
        # the commit Claude Code started from, even if the branch has moved since.
        run("git", "-C", fresh_root, "checkout", "--quiet", "--detach", failure.checkout_sha)
        reason, change_summary = stage_fix(failure, fresh_root)
        failure.change_summary = change_summary
        if reason == NO_CHANGE:
            failure.status = NEEDS_PERSON
            failure.reason = "Claude Code called it fixed, but changed nothing"
            return
        if reason:
            failure.status = REFUSED
            failure.reason = reason
            return
        if dry_run:
            failure.status = WOULD_OPEN
            return
        failure.pull_request_url = push_and_open(failure, fresh_root, run_url)
        failure.status = PR_OPENED
    except subprocess.CalledProcessError as error:
        failure.status = ERROR
        failure.reason = f"couldn't propose the fix: {error_line(error)}"


def publish(failures: list[Failure], run_url: str, dry_run: bool) -> None:
    """
    Propose every ``fixed`` failure's fix.

    Outside a dry run, ``gh auth setup-git`` first lets git push with ``GH_TOKEN``. Prints one line
    per fix: its repository, workflow and new status.

    :param failures: Every failure. Only the ``fixed`` ones change.
    :param run_url: This workflow run's page.
    :param dry_run: Whether to push nothing and open nothing.
    """
    to_publish = [failure for failure in failures if failure.status == FIXED]
    if not to_publish:
        print("No fix to propose.")
        return
    if not dry_run:
        run("gh", "auth", "setup-git")
    for failure in to_publish:
        publish_one(failure, run_url, dry_run)
        print(f"{failure.repository} {failure.workflow_path}: {failure.status}")
