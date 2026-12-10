"""Test scripts/intrusion_watch/analyst.py and review.py, which run Claude Code.

Claude and Slack are faked.
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from intrusion_watch import analyst, review


class AnalystTest(unittest.TestCase):
    """The note is Claude's answer, made safe; any failure leaves it out."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.facts = Path(self.folder.name) / "facts.json"
        self.facts.write_text(json.dumps({"bursts": [], "probes": 3}), encoding="utf-8")
        self.note = Path(self.folder.name) / "note.txt"
        self.argv = ["--facts", str(self.facts), "--note", str(self.note)]

    def run_analyst(self, completed: subprocess.CompletedProcess) -> int:
        """Run the analyst with a fake claude."""
        environ = {"ANTHROPIC_API_KEY": "test-key", "AWS_SECRET_ACCESS_KEY": "aws"}
        with (
            mock.patch.dict(os.environ, environ, clear=True),
            mock.patch.object(analyst.subprocess, "run", return_value=completed) as run,
        ):
            code = analyst.main(self.argv)
        self.command = run.call_args.args[0]
        self.env = run.call_args.kwargs["env"]
        return code

    def test_writes_the_note(self):
        answer = json.dumps({"is_error": False, "result": "Looks like  <!here> a\nzgrab sweep."})
        code = self.run_analyst(subprocess.CompletedProcess([], 0, stdout=answer, stderr=""))
        self.assertEqual(code, 0)
        self.assertEqual(self.note.read_text(encoding="utf-8"), "Looks like &lt;!here&gt; a zgrab sweep.\n")
        tools_index = self.command.index("--tools")
        self.assertEqual(self.command[tools_index + 1], "")
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", self.env)

    def test_an_error_leaves_no_note(self):
        answer = json.dumps({"is_error": True, "result": "budget"})
        code = self.run_analyst(subprocess.CompletedProcess([], 1, stdout=answer, stderr=""))
        self.assertEqual(code, 0)
        self.assertFalse(self.note.exists())

    def test_no_credential_leaves_no_note(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(analyst.main(self.argv), 0)
        self.assertFalse(self.note.exists())

    def test_clean_cuts_long_answers(self):
        self.assertEqual(len(analyst.clean("word " * 1000)), analyst.MAX_NOTE_LENGTH)
        self.assertEqual(analyst.read_answer("not json"), "")


class ReviewTest(unittest.TestCase):
    """The review's command line, prompt, and Slack message."""

    def settings(self, folder: str, dry_run: bool = False) -> review.Settings:
        """Settings for a review in a temporary folder."""
        return review.Settings(
            environment="prod",
            smarter_dir=folder,
            platform_domain="ubc.example.com",
            facts_file=os.path.join(folder, "facts", "facts.json"),
            run_url="https://run",
            pr_base="alpha",
            max_new_issues="3",
            max_comments="3",
            max_pull_requests="2",
            max_budget_usd="10",
            dry_run=dry_run,
            claude_model="claude-opus-5-5",
            runner_temp=folder,
            github_step_summary=os.devnull,
        )

    def test_prompt_and_command(self):
        settings = self.settings("/runner/x", dry_run=True)
        message = review.prompt(settings)
        self.assertIn("intrusion-watch.md", message)
        self.assertIn("DRY RUN", message)
        command = review.claude_command(settings, message)
        self.assertIn("/runner/x/facts", command)
        self.assertIn("Read(//runner/x/claude/**)", command)
        self.assertTrue(os.path.isfile(review.INSTRUCTIONS_FILE))
        self.assertTrue(os.path.isfile(review.PERMISSIONS_FILE))

    def test_slack_posts_only_what_was_written(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = self.settings(folder)
            os.makedirs(settings.claude_dir)
            events = [
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "1", "name": "mcp__smarter-project__create_issue", "input": {}}
                        ]
                    },
                },
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "1",
                                "content": "Opened issue #7 in smarter-sh/smarter: probes go unthrottled\n"
                                "https://github.com/smarter-sh/smarter/issues/7",
                            }
                        ]
                    },
                },
            ]
            lines = [json.dumps(event) for event in events]
            Path(settings.stream_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
            with (
                mock.patch.dict(os.environ, {"SLACK_BOT_TOKEN": "xoxb-test"}),
                mock.patch.object(review, "post", return_value={"ok": True}) as slack,
            ):
                code = review.slack(settings, "smarter", "Intrusion watch")
        self.assertEqual(code, 0)
        text = slack.call_args.args[1]
        self.assertIn("issues/7", text)

    def test_slack_posts_nothing_without_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            settings = self.settings(folder)
            with mock.patch.object(review, "post") as slack:
                self.assertEqual(review.slack(settings, "smarter", "t"), 0)
        slack.assert_not_called()


if __name__ == "__main__":
    unittest.main()
