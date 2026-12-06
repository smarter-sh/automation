"""
Tests of scripts/failed_runs/fix.py: how the Failed Run Fix workflow runs Claude Code, and reads its verdict.

They never start Claude Code: ``subprocess.run`` is replaced by a fake.
"""

import io
import json
import subprocess  # nosec B404: only to build a TimeoutExpired
import unittest
from contextlib import redirect_stdout
from unittest import mock

from failed_runs import fix
from failed_runs.common import ERROR, FIXED, FOUND, NEEDS_PERSON, PR_EXISTS, TRANSIENT, Failure

FOLDER = "/runner/failed-runs/1"
"""A failure's folder: the tests only name it, and never write to it."""


def failure(status=FOUND):
    """A prepared failure."""
    found = Failure("smarter-sh/a", "Build", ".github/workflows/build.yml", "main", 1, "url", status=status)
    found.folder = FOLDER
    return found


def claude_output(answer, is_error=False, cost=0.5):
    """What claude -p --output-format json prints."""
    event = {"type": "result", "subtype": "success", "is_error": is_error, "result": answer, "total_cost_usd": cost}
    return json.dumps(event)


class TestVerdict(unittest.TestCase):
    def test_reads_each_verdict(self):
        self.assertEqual(fix.verdict_status("text\n\nVerdict: fixed"), FIXED)
        self.assertEqual(fix.verdict_status("text\nVerdict: transient\n"), TRANSIENT)
        self.assertEqual(fix.verdict_status("text\n**Verdict: needs-person**"), NEEDS_PERSON)
        self.assertEqual(fix.verdict_status("text\nverdict: `fixed`."), FIXED)

    def test_anything_else_needs_a_person(self):
        self.assertEqual(fix.verdict_status(""), NEEDS_PERSON)
        self.assertEqual(fix.verdict_status("Verdict: fixed\nmore text"), NEEDS_PERSON)
        self.assertEqual(fix.verdict_status("Verdict: merged"), NEEDS_PERSON)

    def test_without_verdict_removes_only_the_last_line(self):
        self.assertEqual(fix.without_verdict("## Why\nit broke\n\nVerdict: fixed\n"), "## Why\nit broke")
        self.assertEqual(fix.without_verdict("no verdict here"), "no verdict here")
        self.assertEqual(fix.without_verdict(""), "")


class TestEnvironment(unittest.TestCase):
    def test_keeps_no_github_or_cloud_credential(self):
        environ = {
            "PATH": "/usr/bin",
            "HOME": "/home/runner",
            "GH_TOKEN": "x",
            "GITHUB_TOKEN": "x",
            "AWS_SECRET_ACCESS_KEY": "x",
            "ACTIONS_RUNTIME_TOKEN": "x",
            "ANTHROPIC_API_KEY": "key",
        }
        env = fix.claude_environment(environ)
        self.assertEqual(env, {"PATH": "/usr/bin", "HOME": "/home/runner", "ANTHROPIC_API_KEY": "key"})

    def test_prefers_the_subscription(self):
        env = fix.claude_environment({"CLAUDE_CODE_OAUTH_TOKEN": "oauth", "ANTHROPIC_API_KEY": "key"})
        self.assertEqual(env, {"CLAUDE_CODE_OAUTH_TOKEN": "oauth"})

    def test_fails_without_a_credential(self):
        with redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            fix.claude_environment({"PATH": "/usr/bin"})


class TestCommand(unittest.TestCase):
    def test_reads_only_the_run_and_the_prompts(self):
        command = fix.claude_command(failure(), "claude-opus-5-5", "5", dry_run=False)
        self.assertEqual(command[:2], ["claude", "-p"])
        add_dirs = [command[index + 1] for index, value in enumerate(command) if value == "--add-dir"]
        self.assertEqual(add_dirs, [f"{FOLDER}/run", fix.PROMPTS_DIR])
        self.assertIn(fix.PERMISSIONS_FILE, command)
        self.assertIn("--strict-mcp-config", command)
        tools = command[command.index("--tools") + 1].split(",")
        self.assertIn("Skill", tools)
        self.assertIn(fix.INSTRUCTIONS_FILE, command[2])
        self.assertIn(f"{FOLDER}/run/failed.log", command[2])


class TestFix(unittest.TestCase):
    def run_fix(self, failures, completed=None, side_effect=None):
        environ = {"ANTHROPIC_API_KEY": "key", "GH_TOKEN": "pat"}
        with (
            mock.patch.object(fix.subprocess, "run", return_value=completed, side_effect=side_effect) as run,
            redirect_stdout(io.StringIO()),
        ):
            fix.fix(failures, "claude-opus-5-5", "5", False, environ)
        return run

    def test_a_fixed_failure_keeps_the_diagnosis(self):
        found = failure()
        completed = subprocess.CompletedProcess(
            [], 0, stdout=claude_output("Title: fix(ci): x\n\nWhy\n\nVerdict: fixed")
        )
        run = self.run_fix([found], completed)
        self.assertEqual(found.status, FIXED)
        self.assertEqual(found.diagnosis, "Title: fix(ci): x\n\nWhy")
        self.assertEqual(found.cost_usd, 0.5)
        self.assertEqual(run.call_args.kwargs["cwd"], f"{FOLDER}/repo")
        self.assertNotIn("GH_TOKEN", run.call_args.kwargs["env"])

    def test_only_found_failures_run(self):
        existing = failure(status=PR_EXISTS)
        run = self.run_fix([existing])
        run.assert_not_called()

    def test_an_error_or_no_output_is_an_error(self):
        errored = failure()
        silent = failure()
        outputs = [
            subprocess.CompletedProcess([], 1, stdout=claude_output("budget", is_error=True)),
            subprocess.CompletedProcess([], 1, stdout=""),
        ]
        self.run_fix([errored, silent], side_effect=outputs)
        self.assertEqual(errored.status, ERROR)
        self.assertIn("Claude Code failed", errored.reason)
        self.assertEqual(silent.status, ERROR)
        self.assertEqual(silent.reason, "Claude Code didn't finish")

    def test_a_timeout_is_an_error(self):
        found = failure()
        self.run_fix([found], side_effect=subprocess.TimeoutExpired(["claude"], 1))
        self.assertEqual(found.status, ERROR)
        self.assertIn("longer than", found.reason)


if __name__ == "__main__":
    unittest.main()
