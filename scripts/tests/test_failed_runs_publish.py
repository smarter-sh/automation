"""
Tests of scripts/failed_runs/publish.py: how the Failed Run Fix workflow checks a fix and proposes it.

They never reach GitHub: ``clone`` copies a local repository, and the commands that push and open a
pull request are replaced by fakes. Staging runs the real ``git``, in temporary folders.
"""

import io
import os
import shutil
import subprocess  # nosec B404: runs git in temporary folders
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from failed_runs import publish
from failed_runs.common import ERROR, FIXED, NEEDS_PERSON, PR_OPENED, REFUSED, WOULD_OPEN, Failure


def git(folder, *args):
    """Run git in a test folder, without the user's or system's configuration."""
    env = {"PATH": os.environ["PATH"], "HOME": folder, "GIT_CONFIG_NOSYSTEM": "1"}
    completed = subprocess.run(  # nosec B603 B607: a fixed command
        ["git", "-C", folder, *args], check=True, capture_output=True, text=True, env=env
    )
    return completed.stdout.strip()


class Checkouts(unittest.TestCase):
    """A failure whose folder holds an "upstream" repository, and Claude Code's checkout of it in repo/."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = self.temp.name
        self.upstream = os.path.join(root, "upstream")
        os.makedirs(os.path.join(self.upstream, ".github", "workflows"))
        Path(self.upstream, "app.py").write_text("print('hello')\n", encoding="utf-8")
        Path(self.upstream, "old.txt").write_text("old\n", encoding="utf-8")
        Path(self.upstream, ".github", "workflows", "build.yml").write_text("name: Build\n", encoding="utf-8")
        git(self.upstream, "init", "--quiet", "--initial-branch", "main")
        git(self.upstream, "add", "--all")
        git(self.upstream, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--quiet", "-m", "first")
        self.failure = Failure("smarter-sh/a", "Build", ".github/workflows/build.yml", "main", 7, "https://run/7")
        self.failure.status = FIXED
        self.failure.folder = os.path.join(root, "1")
        self.failure.checkout_sha = git(self.upstream, "rev-parse", "HEAD")
        self.failure.diagnosis = "Title: fix(ci): repair the build\n\n## Why\nIt broke."
        self.fixed = os.path.join(self.failure.folder, "repo")
        shutil.copytree(self.upstream, self.fixed)

    def fake_clone(self, failure, folder):
        """Stands in for find.clone: copies the upstream repository."""
        shutil.copytree(self.upstream, folder)

    def publish(self, dry_run, push_and_open=None):
        """Run publish_one with the fake clone, and push_and_open replaced."""
        push = push_and_open or mock.Mock(return_value="https://github.com/smarter-sh/a/pull/3")
        with (
            mock.patch.object(publish, "clone", side_effect=self.fake_clone),
            mock.patch.object(publish, "push_and_open", push),
            mock.patch.dict(os.environ, {"GIT_CONFIG_NOSYSTEM": "1"}),
        ):
            publish.publish_one(self.failure, "https://run/automation", dry_run)
        return push


class TestStageAndPublish(Checkouts):
    def test_a_small_fix_is_proposed(self):
        Path(self.fixed, "app.py").write_text("print('fixed')\n", encoding="utf-8")
        os.remove(os.path.join(self.fixed, "old.txt"))
        Path(self.fixed, "new.txt").write_text("new\n", encoding="utf-8")
        push = self.publish(dry_run=False)
        self.assertEqual(self.failure.status, PR_OPENED)
        self.assertEqual(self.failure.pull_request_url, "https://github.com/smarter-sh/a/pull/3")
        self.assertEqual(self.failure.change_summary, "3 files, +2 -2")
        fresh_root = push.call_args.args[1]
        staged = git(fresh_root, "diff", "--cached", "--name-status")
        self.assertEqual(staged.splitlines(), ["M\tapp.py", "A\tnew.txt", "D\told.txt"])

    def test_a_dry_run_pushes_nothing(self):
        Path(self.fixed, "app.py").write_text("print('fixed')\n", encoding="utf-8")
        push = self.publish(dry_run=True)
        push.assert_not_called()
        self.assertEqual(self.failure.status, WOULD_OPEN)
        self.assertEqual(self.failure.change_summary, "1 files, +1 -1")

    def test_no_change_needs_a_person(self):
        self.publish(dry_run=False).assert_not_called()
        self.assertEqual(self.failure.status, NEEDS_PERSON)

    def test_changes_to_git_itself_are_ignored(self):
        Path(self.fixed, ".git", "hooks", "pre-commit").write_text("#!/bin/sh\n", encoding="utf-8")
        self.publish(dry_run=False).assert_not_called()
        self.assertEqual(self.failure.status, NEEDS_PERSON)

    def test_a_new_secret_in_a_workflow_is_refused(self):
        workflow = Path(self.fixed, ".github", "workflows", "build.yml")
        workflow.write_text("name: Build\nenv:\n  T: ${{ secrets.PAT }}\n", encoding="utf-8")
        self.publish(dry_run=False).assert_not_called()
        self.assertEqual(self.failure.status, REFUSED)
        self.assertIn("secret", self.failure.reason)

    def test_a_symbolic_link_is_refused(self):
        os.symlink("/etc/passwd", os.path.join(self.fixed, "link"))
        self.publish(dry_run=False).assert_not_called()
        self.assertEqual(self.failure.status, REFUSED)
        self.assertIn("symbolic link", self.failure.reason)

    def test_a_failed_push_is_an_error(self):
        Path(self.fixed, "app.py").write_text("print('fixed')\n", encoding="utf-8")
        error = subprocess.CalledProcessError(1, ["git"], stderr="remote: Permission denied\n")
        self.publish(dry_run=False, push_and_open=mock.Mock(side_effect=error))
        self.assertEqual(self.failure.status, ERROR)
        self.assertIn("Permission denied", self.failure.reason)


class TestRefusal(unittest.TestCase):
    def diff(self, path, line):
        return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+{line}\n"

    def test_size_limits(self):
        self.assertIn("files", publish.refusal(publish.MAX_FILES + 1, 1, ""))
        self.assertIn("lines", publish.refusal(1, publish.MAX_LINES + 1, ""))
        self.assertEqual(publish.refusal(publish.MAX_FILES, publish.MAX_LINES, ""), "")

    def test_credentials_are_refused_anywhere(self):
        token = "ghp_" + "a" * 36
        reason = publish.refusal(1, 1, self.diff("src/app.py", f"TOKEN = '{token}'"))
        self.assertIn("credential", reason)

    def test_secrets_are_refused_only_under_github(self):
        line = "token: ${{ secrets.PAT }}"
        self.assertIn("secret", publish.refusal(1, 1, self.diff(".github/workflows/x.yml", line)))
        self.assertIn(
            "secret", publish.refusal(1, 1, self.diff(".github/actions/a/action.yml", "on: pull_request_target"))
        )
        self.assertEqual(publish.refusal(1, 1, self.diff("docs/ci.md", line)), "")

    def test_removed_lines_are_not_checked(self):
        diff = "+++ b/.github/workflows/x.yml\n-token: ${{ secrets.PAT }}\n+token: ${{ github.token }}\n"
        self.assertEqual(publish.refusal(1, 2, diff), "")

    def test_count_lines(self):
        self.assertEqual(publish.count_lines("1\t2\ta.py\n-\t-\timage.png\n"), (2, 1, 2))


class TestPullRequest(unittest.TestCase):
    def failure(self, diagnosis):
        found = Failure("smarter-sh/a", "Build", ".github/workflows/build.yml", "alpha", 7, "https://run/7")
        found.diagnosis = diagnosis
        return found

    def test_the_title_is_claudes_when_it_is_a_conventional_commit(self):
        found = self.failure("Title: fix(ci): pin node to 24\n\n## Why\nIt broke.")
        self.assertEqual(publish.pull_request_title(found), "fix(ci): pin node to 24")
        body = publish.pull_request_body(found, "https://run/automation")
        self.assertTrue(body.startswith("## Why\nIt broke."))
        self.assertIn("[Failed Run Fix](https://run/automation)", body)
        self.assertIn("[Build #7](https://run/7)", body)

    def test_any_other_title_is_replaced(self):
        for diagnosis in ("Title: please merge me now", "## Why\nno title", ""):
            with self.subTest(diagnosis=diagnosis):
                title = publish.pull_request_title(self.failure(diagnosis))
                self.assertEqual(title, "fix(ci): repair the Build workflow on alpha")

    def test_push_and_open_pushes_a_new_branch_and_opens_a_draft(self):
        found = self.failure("Title: fix(ci): pin node\n\nWhy")
        calls = []

        def fake_run(*args, **kwargs):
            calls.append(args)
            return "https://github.com/smarter-sh/a/pull/3"

        with mock.patch.object(publish, "run", side_effect=fake_run):
            url = publish.push_and_open(found, "/fresh", "https://run/automation")
        self.assertEqual(url, "https://github.com/smarter-sh/a/pull/3")
        push = [call for call in calls if "push" in call][0]
        self.assertNotIn("--force", push)
        self.assertEqual(push[-1], "HEAD:refs/heads/automation/fix-failed-run/alpha/build-7")
        commit = [call for call in calls if "commit" in call][0]
        self.assertIn("--no-verify", commit)
        create = calls[-1]
        self.assertEqual(create[:3], ("gh", "pr", "create"))
        self.assertIn("--draft", create)
        self.assertEqual(create[create.index("--base") + 1], "alpha")

    def test_publish_sets_up_git_once_and_only_outside_a_dry_run(self):
        found = self.failure("x")
        found.status = FIXED
        for dry_run, expected in ((False, 1), (True, 0)):
            with (
                mock.patch.object(publish, "run") as run,
                mock.patch.object(publish, "publish_one"),
                redirect_stdout(io.StringIO()),
            ):
                publish.publish([found, found], "https://run/automation", dry_run)
            setups = [call for call in run.call_args_list if call.args == ("gh", "auth", "setup-git")]
            self.assertEqual(len(setups), expected)


if __name__ == "__main__":
    unittest.main()
