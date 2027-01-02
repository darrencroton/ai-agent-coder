from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

JOBS = Path(__file__).resolve().parent.parent / "scripts" / "delegate_jobs.py"
sys.path.insert(0, str(JOBS.parent))

import delegate_sessions  # noqa: E402


class InitTests(unittest.TestCase):
    def test_inits_started_together_all_succeed_and_leave_current_pointing_at_one_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "artifacts"
            env = {**os.environ, "ORCHESTRATOR_ARTIFACT_ROOT": str(root)}
            processes = [
                subprocess.Popen(
                    [sys.executable, str(JOBS), "init", "--prefix", f"t{n}"],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for n in range(8)
            ]
            results = [(process.wait(), process.stderr.read()) for process in processes]
            self.assertEqual([code for code, _ in results], [0] * 8, [err for _, err in results if err])
            runs = sorted(path.name for path in root.iterdir() if path.name.startswith("t"))
            self.assertEqual(len(runs), 8)
            self.assertIn((root / "current").readlink().name, runs)


class RunnerTests(unittest.TestCase):
    def run_claude(self, cut: object) -> tuple[str, str]:
        """The output and the final state of a fake `claude -p` that prints only the second half
        of an answer, where the transcript holds `cut` as the text of its first half."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, out, session = root / "repo", root / "out.txt", str(uuid.uuid4())
            repo.mkdir()
            claude = root / "claude"
            claude.write_text("#!/bin/sh\nprintf ' second half.\\n'\n", encoding="utf-8")
            claude.chmod(0o755)
            with mock.patch.object(Path, "home", return_value=root):
                transcript = delegate_sessions.claude_project_root(repo) / f"{session}.jsonl"
            transcript.parent.mkdir(parents=True)
            rows = [("a", "max_tokens", cut), ("b", "end_turn", " second half.")]
            messages = [
                {"id": ident, "stop_reason": stop, "content": [{"type": "text", "text": text}]}
                for ident, stop, text in rows
            ]
            lines = [json.dumps({"type": "assistant", "message": message}) + "\n" for message in messages]
            transcript.write_text("".join(lines), encoding="utf-8")
            status = root / "s.json"
            runner = [sys.executable, str(JOBS), "_runner", "--label", "01-claude-x", "--status-file", str(status)]
            runner += ["--stdout", str(out), "--stderr", str(root / "err.txt"), "--cwd", str(repo), "--"]
            runner += [str(claude), "-p", "x", "--session-id", session, "--add-dir", str(repo)]
            subprocess.run(runner, env={**os.environ, "HOME": str(root)}, check=True)
            return out.read_text(encoding="utf-8"), json.loads(status.read_text(encoding="utf-8"))["state"]

    def test_the_output_of_a_cut_claude_answer_is_made_whole(self) -> None:
        whole = ("The first half, and the second half.\n", "completed")
        self.assertEqual(self.run_claude("The first half, and the"), whole)

    def test_an_answer_that_cannot_be_joined_is_left_as_printed(self) -> None:
        for cut in ("\ud800", ["not text"]):  # a lone surrogate cannot be written; the other is malformed
            with self.subTest(cut):
                self.assertEqual(self.run_claude(cut), (" second half.\n", "completed"))


if __name__ == "__main__":
    unittest.main()
