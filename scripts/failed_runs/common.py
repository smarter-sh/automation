"""What the Failed Run Fix workflow's modules share: one failed run, and how its fix is named.

Each step of ``.github/workflows/failedRunFix.yml`` reads the list of :class:`Failure` that the step
before it saved with ``result_files``, updates each one's :attr:`Failure.status`, and saves it again:

``find``
    ``found``, or ``pr-exists``, ``skipped`` or ``error``.
``fix``
    a ``found`` failure becomes ``fixed``, ``transient``, ``needs-person`` or ``error``.
``publish``
    a ``fixed`` failure becomes ``pr-opened`` (``would-open`` in a dry run), ``refused`` or ``error``.

It uses only Python's standard library, because the workflow's runner has no virtual environment.
"""

import re
from dataclasses import dataclass

FOUND = "found"
"""A failure that Claude Code has yet to look at."""

PR_EXISTS = "pr-exists"
"""An earlier run's pull request for this workflow is still open, so this run leaves it alone."""

SKIPPED = "skipped"
"""Not looked at: over the run's limit, or its log or code couldn't be read."""

FIXED = "fixed"
"""Claude Code changed the code, and the change waits for ``publish``."""

TRANSIENT = "transient"
"""Claude Code judged the failure a passing one (a registry or network outage): re-run it."""

NEEDS_PERSON = "needs-person"
"""Claude Code diagnosed it, but the fix needs a person: a secret, a setting, a decision."""

PR_OPENED = "pr-opened"
"""``publish`` opened a draft pull request with the fix."""

WOULD_OPEN = "would-open"
"""A dry run's ``fixed`` failure: ``publish`` would have opened a pull request."""

REFUSED = "refused"
"""``publish`` refused Claude Code's change: too large, or it touched what it may not."""

ERROR = "error"
"""Something in this workflow went wrong: a command failed, or Claude Code didn't finish."""

BRANCH_PREFIX = "automation/fix-failed-run/"
"""The start of every branch this workflow pushes.

Its open pull requests are found by it.
"""


@dataclass
class Failure:  # pylint: disable=too-many-instance-attributes
    """One workflow whose newest run, on one branch of one repository, failed."""

    #: The repository, as ``owner/name``, e.g. ``smarter-sh/smarter``.
    repository: str
    #: The workflow's name, e.g. ``Build and push``.
    workflow_name: str
    #: The workflow's file, e.g. ``.github/workflows/build.yml``.
    workflow_path: str
    #: The branch the run ran on, and the branch a fix merges into.
    branch: str
    #: The run's id.
    run_id: int
    #: The run's page.
    run_url: str
    #: What started the run, e.g. ``schedule``.
    event: str = ""
    #: How it ended, e.g. ``failure`` or ``timed_out``.
    conclusion: str = ""
    #: When it started, e.g. ``2026-12-05T10:00:00Z``.
    created_at: str = ""
    #: The commit it ran.
    head_sha: str = ""
    #: The commit Claude Code's checkout started from: the branch's head when it was cloned.
    checkout_sha: str = ""
    #: Where this failure progressed to: one of the constants above.
    status: str = FOUND
    #: Why, in a few words, for ``skipped``, ``refused``, ``error`` and ``needs-person``.
    reason: str = ""
    #: The folder that holds the run's log (``run/``) and the checkout Claude Code works in (``repo/``).
    folder: str = ""
    #: Claude Code's diagnosis, in Markdown: the pull request's body.
    diagnosis: str = ""
    #: What Claude Code cost for this failure, in US dollars.
    cost_usd: float = 0.0
    #: The pull request, opened by this run or an earlier one.
    pull_request_url: str = ""
    #: What the fix changed, e.g. ``2 files, +5 -1``.
    change_summary: str = ""


def workflow_stem(workflow_path: str) -> str:
    """
    Name a workflow by its file, for a branch name.

    :param workflow_path: The workflow's file, e.g. ``.github/workflows/Build Docs.yml``.
    :returns: The file's name, without its extension, lowercased, with anything but letters, digits,
        ``.``, ``_`` and ``-`` replaced by ``-``, e.g. ``build-docs``.
    """
    file_name = workflow_path.rsplit("/", 1)[-1]
    stem = file_name.rsplit(".", 1)[0]
    lowered = stem.lower()
    return re.sub(r"[^a-z0-9._-]+", "-", lowered)


def branch_prefix(failure: Failure) -> str:
    """
    Return how every fix branch of one workflow on one branch starts.

    :param failure: The failure.
    :returns: E.g. ``automation/fix-failed-run/alpha/build-docs-``.
    """
    stem = workflow_stem(failure.workflow_path)
    return f"{BRANCH_PREFIX}{failure.branch}/{stem}-"


def branch_name(failure: Failure) -> str:
    """
    Name the branch of one failure's fix.

    The run's id makes it new, so it is never force-pushed.

    :param failure: The failure.
    :returns: E.g. ``automation/fix-failed-run/alpha/build-docs-123456``.
    """
    prefix = branch_prefix(failure)
    return f"{prefix}{failure.run_id}"
