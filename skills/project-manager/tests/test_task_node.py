"""Tests for `task-node`: the request is built from the task file, the brief and
the inline files, everything refused is refused before a launch, and a run that
failed, timed out or came back empty never reads as a finished reading.

No delegate is run here: `plan_review._DELEGATE_JOBS`, which `task-node`
launches through, is pointed at a stand-in script that logs each step and
answers from a per-test config, and that can stay running until it is
cancelled. The built request is still checked by the orchestrator's own
`validate_contract`, which launches nothing.
"""

from __future__ import annotations

import hashlib
import json
import signal
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

_SKILLS_DIR = Path(__file__).resolve().parents[2]
for _scripts in (_SKILLS_DIR / "project-manager" / "scripts", _SKILLS_DIR / "orchestrator" / "scripts"):
    if str(_scripts) not in sys.path:
        sys.path.insert(0, str(_scripts))

from delegate_contract import validate_contract  # noqa: E402
from pm_test_helpers import PlanTestCase  # noqa: E402

from pm_lib import PmError  # noqa: E402
from pm_lib import plan_review  # noqa: E402
from pm_lib import task_node  # noqa: E402

_EXCLUSIONS = "- product: docs/dev\n- No seat deletes a file.\n- CM only: none"
_BRIEF = f"# Brief\n\n## Exclusions\n{_EXCLUSIONS}\n\n## Later\nx\n"
_TASK = "Audit the receipt.\n\nAnswer in two lines, under a heading of your choice.\n"

# The stand-in for delegate_jobs.py, answering from the config file beside it.
# With `hang` set the delegate is running until a `cancel` that succeeds and is
# not told to `ignore_cancel`. The step named by `signal_at` sends `signum` to
# the command that ran it; a signalled `wait` then stays up until it is ended.
_FAKE_DELEGATE_JOBS = """\
import json, os, sys, time
from pathlib import Path

here = Path(__file__).parent
config = json.loads((here / "config.json").read_text())
root = os.environ.get(config["root_env"])
with open(config["log"], "a") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "root": root}) + "\\n")
command = sys.argv[1]
cancelled = here / "cancelled"
if command == config["signal_at"]:
    if command == "wait":
        (here / "status-at-wait.json").write_text(Path("status.json").read_text())
    os.kill(os.getppid(), config["signum"])
    if command == "wait" and config["wait_code"]:
        time.sleep(60)
if command == "launch":
    sys.exit(config["launch_code"])
if command == "init":
    run = Path(root) / "task-node-fake"
    run.mkdir(parents=True, exist_ok=True)
    print(run)
elif command == "wait":
    sys.exit(config["wait_code"])
elif command == "status":
    label = sys.argv[sys.argv.index("--label") + 1]
    running = config["hang"] and not cancelled.exists()
    state = "running" if running else "cancelled" if cancelled.exists() else config["state"]
    returncode = config["returncode"]
    entry = {"label": label, "state": state, "running": running, "returncode": returncode, "command": ["ARGV"]}
    if config["failure_class"]:
        entry["failure_class"] = config["failure_class"]
    print(json.dumps([entry]))
elif command == "cancel":
    if config["cancel_code"]:
        sys.exit("SIGKILL denied")
    if not config["ignore_cancel"]:
        cancelled.touch()
elif command == "extract":
    if not config["report"]:
        sys.exit("No output available")
    print(json.dumps({"source": config["source"], "text": config["report"].rstrip()}))
"""


class TaskNodeFixture(PlanTestCase):
    """A dossier (a git repository) with a brief, a task file and a file to
    inline, and a product repository."""

    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self._tmp.name).resolve()
        self.dossier = self.root / "dossier"
        self.dossier.mkdir()
        subprocess.run(["git", "init", "-q", str(self.dossier)], check=True)
        (self.dossier / "brief.md").write_text(_BRIEF, encoding="utf-8")
        self.task = self.dossier / "task.md"
        self.task.write_text(_TASK, encoding="utf-8")
        self.excerpt = self.dossier / "excerpt.md"
        self.excerpt.write_text("```\nan open fence\n\nLAST-LINE\n", encoding="utf-8")
        self.record = self.dossier / "tasks" / "Audit_1"
        self.seat = ("codex", "gpt-6.1-sol", "high")


class BuildTaskNodeTests(TaskNodeFixture):
    def build(self) -> tuple[dict, dict]:
        return task_node.build_task_node(
            record=self.record,
            dossier=self.dossier,
            repo=self.repo.resolve(),
            seat=self.seat,
            task=self.task,
            inline=[self.excerpt],
            files=["README.md"],
            skills=["code-review", "drift-audit"],
            artifact_root=self.record / ".orchestrator",
        )

    def test_the_request_is_read_only_and_opens_with_the_exclusions(self) -> None:
        policy, request = self.build()

        context = request["context"]
        self.assertTrue(context.startswith(plan_review.exclusions_block(_EXCLUSIONS) + "\n\n"), context[:80])
        self.assertNotIn("## Later", context)
        digest = hashlib.sha256(self.excerpt.read_bytes()).hexdigest()
        self.assertIn(
            f"===== BEGIN {self.excerpt} (SHA-256 {digest}) =====\n```\nan open fence\n\nLAST-LINE\n===== END", context
        )
        self.assertEqual((request["access"], policy["required_access"]), ("read-only", ["read-only"]))
        self.assertEqual(request["task"], _TASK)
        self.assertEqual(request["plan_sha256"], hashlib.sha256(self.task.read_bytes()).hexdigest())
        self.assertEqual(policy["plan_path"], str(self.task))
        self.assertEqual(request["files"], ["README.md"])
        self.assertEqual(request["required_skills"], ["code-review", "drift-audit"])
        self.assertEqual(request["label"], "01-codex-audit-1-task-node")
        constraints = " ".join(request["constraints"])
        self.assertIn("no rm, unlink or mv", constraints)
        self.assertIn("Read nothing the campaign's Exclusions", constraints)
        self.assertIn("by any other route", constraints)
        self.assertNotIn("SECTION:", request["expected_output"] + constraints)

    def test_a_file_under_a_product_exclusion_is_refused(self) -> None:
        (self.dossier / "brief.md").write_text("## Exclusions\n- product: README.md\n", encoding="utf-8")
        with self.assertRaisesRegex(PmError, "--file README.md is excluded .*`product: README.md`"):
            self.build()
        (self.dossier / "brief.md").write_text("## Exclusions\n- product: private\n", encoding="utf-8")
        (self.repo / "private").mkdir()
        self.excerpt = self.repo / "private" / "notes.md"
        self.excerpt.write_text("x\n", encoding="utf-8")
        with self.assertRaisesRegex(PmError, "--inline .*notes.md is excluded"):
            self.build()
        self.task = self.excerpt
        with self.assertRaisesRegex(PmError, "--task .*notes.md is excluded"):
            self.build()

    def test_a_product_exclusion_does_not_reach_into_a_dossier_given_as_the_repository(self) -> None:
        (self.dossier / "brief.md").write_text("## Exclusions\n- product: README.md\n", encoding="utf-8")
        self.repo = self.dossier
        _policy, request = self.build()
        self.assertEqual(request["files"], ["README.md"])

    def test_an_inline_file_keeps_its_trailing_whitespace(self) -> None:
        for content in ("a\tb\t\n\n\n", "a\tb\t", "line\r\n"):
            with self.subTest(content=content):
                self.excerpt.write_bytes(content.encode())

                _policy, request = self.build()

                body = content if content.endswith("\n") else content + "\n"
                self.assertIn(f") =====\n{body}===== END ", request["context"])

    def test_the_orchestrator_accepts_the_policy_and_request(self) -> None:
        policy, request = self.build()

        contract = validate_contract(policy, request, self.record / ".orchestrator" / "run")

        self.assertEqual(contract["access"], "read-only")


class RunTaskNodeTests(TaskNodeFixture):
    def setUp(self) -> None:
        super().setUp()
        self.fake_dir = self.root / "fake"
        self.fake_dir.mkdir()
        fake = self.fake_dir / "delegate_jobs.py"
        fake.write_text(_FAKE_DELEGATE_JOBS, encoding="utf-8")
        self.log = self.fake_dir / "log.jsonl"
        patcher = mock.patch.object(plan_review, "_DELEGATE_JOBS", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.configure(report="All is well.\n")

    def configure(
        self,
        *,
        report: str,
        wait_code: int = 0,
        state: str = "completed",
        hang: bool = False,
        cancel_code: int = 0,
        ignore_cancel: bool = False,
        source: str = "outfile",
        returncode: int | None = 0,
        failure_class: str | None = None,
        signal_at: str = "",
        signum: int = 0,
        launch_code: int = 0,
    ) -> None:
        (self.fake_dir / "cancelled").unlink(missing_ok=True)
        config = {
            "log": str(self.log),
            "root_env": plan_review._ARTIFACT_ROOT_ENV,
            "report": report,
            "wait_code": wait_code,
            "state": state,
            "hang": hang,
            "cancel_code": cancel_code,
            "ignore_cancel": ignore_cancel,
            "source": source,
            "returncode": returncode,
            "failure_class": failure_class,
            "signal_at": signal_at,
            "signum": signum,
            "launch_code": launch_code,
        }
        (self.fake_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")

    def steps(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def step_names(self) -> list[str]:
        return [step["argv"][0] for step in self.steps()]

    def run_node(self, **kwargs) -> Path:
        arguments = {"record": self.record, "repo": self.repo, "seat": self.seat, "task": self.task, **kwargs}
        return task_node.run_task_node(**arguments)

    def recorded(self, name: str) -> str:
        return (self.record / name).read_text(encoding="utf-8")

    def test_the_cli_records_the_run_and_prints_only_the_reports_path(self) -> None:
        self.record.mkdir(parents=True)

        code, out, err = self.run_cli(
            [
                "task-node",
                *("--record", str(self.record), "--repo", str(self.repo), "--seat", "codex gpt-6.1-sol high"),
                *("--task", str(self.task), "--inline", str(self.excerpt), "--inline", str(self.task)),
                *("--file", "README.md", "--skill", "code-review", "--skill", "drift-audit"),
                *("--timeout", "90"),
            ]
        )

        self.assertEqual(code, 0, err)
        self.assertEqual(out, f"report: {self.record / 'report.md'}\n")
        self.assertEqual(self.recorded("report.md"), "All is well.\n")
        request = json.loads(self.recorded("request.json"))
        self.assertEqual(request["required_skills"], ["code-review", "drift-audit"])
        self.assertEqual(request["files"], ["README.md"])
        self.assertEqual(request["context"].count("===== BEGIN "), 2)
        self.assertEqual(json.loads(self.recorded("delegate-policy.json"))["required_model"], "gpt-6.1-sol")
        self.assertEqual(
            json.loads(self.recorded("status.json")),
            {"label": request["label"], "state": "completed", "running": False, "returncode": 0},
        )
        self.assertEqual(self.step_names(), ["init", "launch", "status", "wait", "status", "extract"])
        self.assertEqual({step["root"] for step in self.steps()}, {str(self.record / ".orchestrator")})
        self.assertIn("90", self.steps()[3]["argv"])

    def test_results_moves_the_run_root(self) -> None:
        results = self.root / "results"

        self.run_node(results=results)

        self.assertEqual({step["root"] for step in self.steps()}, {str(results)})
        self.assertEqual(json.loads(self.recorded("delegate-policy.json"))["delegate_artifact_root"], str(results))

    def test_a_record_that_holds_anything_is_refused_and_left_as_it_was(self) -> None:
        self.run_node()
        first = self.recorded("report.md")
        self.log.unlink()
        self.configure(report="A second reading.\n")

        with self.assertRaisesRegex(PmError, "is not empty"):
            self.run_node()
        with self.assertRaisesRegex(PmError, "is not a directory"):
            self.run_node(record=self.task)

        self.assertEqual(self.recorded("report.md"), first)
        self.assertFalse(self.log.exists())

    def test_of_two_runs_that_both_found_the_record_empty_only_one_writes_it(self) -> None:
        build = task_node.build_task_node
        winner = self.record / "delegate-policy.json"

        def claimed_meanwhile(**kwargs):
            self.record.mkdir(parents=True)
            winner.write_text("THE-OTHER-RUN\n", encoding="utf-8")
            return build(**kwargs)

        with mock.patch.object(task_node, "build_task_node", claimed_meanwhile):
            with self.assertRaisesRegex(PmError, "an earlier record is never overwritten"):
                self.run_node()

        self.assertEqual([path.name for path in self.record.iterdir()], [winner.name])
        self.assertEqual(winner.read_text(encoding="utf-8"), "THE-OTHER-RUN\n")
        self.assertFalse(self.log.exists())

    def assert_refused(self, message: str, **kwargs) -> None:
        with self.assertRaisesRegex(PmError, message):
            self.run_node(**kwargs)
        self.assertFalse(self.log.exists(), "something was launched")
        self.assertFalse(kwargs.get("record", self.record).exists(), "a record was left behind")

    def test_bad_inputs_are_refused_before_anything_is_launched(self) -> None:
        binary = self.dossier / "binary.dat"
        binary.write_bytes(b"\xff\xfe\x00")
        empty = self.dossier / "empty.md"
        empty.write_text("\n", encoding="utf-8")

        self.assert_refused("lies in no git repository", record=self.root / "outside")
        self.assert_refused("inline file could not be read", inline=[self.dossier / "absent.md"])
        self.assert_refused("inline file could not be read", inline=[binary])
        self.assert_refused("task file could not be read", task=binary)
        self.assert_refused("task file is empty", task=empty)
        self.assert_refused("product repository does not exist", repo=self.root / "absent")

    def test_a_dossier_without_a_brief_or_exclusions_is_refused(self) -> None:
        brief = self.dossier / "brief.md"
        brief.write_text("# Brief\n\n## Exclusions\n\n## Later\nx\n", encoding="utf-8")
        self.assert_refused("has no ## Exclusions section; a task node carries it")
        brief.unlink()
        self.assert_refused("brief could not be read")

    def test_a_failed_run_says_so_and_keeps_what_came_back(self) -> None:
        self.configure(report="Half a reading.\n", wait_code=1, state="failed", returncode=3)

        with self.assertRaisesRegex(PmError, "the delegate failed \\(state=failed, returncode=3.*the report is at"):
            self.run_node()

        self.assertEqual(self.recorded("report.md"), "Half a reading.\n")
        self.assertEqual(json.loads(self.recorded("status.json"))["state"], "failed")

    def test_a_clean_wait_on_a_run_that_did_not_complete_is_no_success(self) -> None:
        stalled = "the delegate stalled .* what was left was cancelled"
        cancelled = "did not complete \\(state=cancelled, returncode=0\\)"
        partial = "Part of a reading.\n"
        for name, state, returncode, report, message in (
            ("stalled", "stalled", None, partial, f"{stalled}; the report is at"),
            ("cancelled", "cancelled", 0, partial, f"{cancelled}; the report is at"),
            ("silent-stall", "stalled", None, "", f"{stalled}; no report came back"),
            ("silent-cancel", "cancelled", 0, "", f"{cancelled}; no report came back"),
        ):
            with self.subTest(name):
                self.log.unlink(missing_ok=True)
                self.configure(report=report, state=state, returncode=returncode)
                record = self.dossier / "tasks" / name

                with self.assertRaisesRegex(PmError, message):
                    self.run_node(record=record)

                self.assertEqual("cancel" in self.step_names(), state == "stalled")
                written = record / "report.md"
                self.assertEqual(written.read_text(encoding="utf-8") if written.exists() else "", report)

    def test_a_stalled_delegate_that_cannot_be_cancelled_is_said_to_be(self) -> None:
        self.configure(report="", state="stalled", returncode=None, cancel_code=1)

        with self.assertRaisesRegex(PmError, "stalled .* and cancelling it failed, .*SIGKILL denied"):
            self.run_node()

    def test_a_status_that_cannot_be_recorded_still_cancels_the_delegate(self) -> None:
        for cancel_code, message in ((0, "no readable entry$"), (1, "no readable entry; .*may still be running$")):
            with self.subTest(cancel_code=cancel_code):
                self.log.unlink(missing_ok=True)
                self.configure(report="", cancel_code=cancel_code)
                with mock.patch.object(plan_review, "_status", side_effect=PmError("no readable entry")):
                    with self.assertRaisesRegex(PmError, message):
                        self.run_node(record=self.dossier / "tasks" / f"cancel-{cancel_code}")

                self.assertEqual(self.step_names(), ["init", "launch", "cancel"])

    def test_a_usage_limit_is_named(self) -> None:
        self.configure(report="Limit reached.\n", wait_code=1, state="failed", failure_class="limit")

        with self.assertRaisesRegex(PmError, "the delegate failed .*; failure_class=limit; the report is at"):
            self.run_node()

    def keep_handler(self, signum: int, handler) -> None:
        """Set `signum`'s handler for this test, so a signal the command drops never ends the runner."""
        self.addCleanup(signal.signal, signum, signal.signal(signum, handler))

    def test_an_interrupted_wait_cancels_the_delegate_and_completes_the_record(self) -> None:
        def before(signum, frame) -> None:
            self.fail("the signal reached the handler from before the run")

        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signum.name):
                self.keep_handler(signum, before)
                self.log.unlink(missing_ok=True)
                self.configure(report="Half way.\n", wait_code=1, hang=True, signal_at="wait", signum=signum)
                record = self.dossier / "tasks" / signum.name

                with self.assertRaisesRegex(PmError, "interrupted and the delegate was cancelled; the report is at"):
                    self.run_node(record=record)

                self.assertIn("cancel", self.step_names())
                # What a command killed outright would have left behind.
                at_wait = json.loads((self.fake_dir / "status-at-wait.json").read_text(encoding="utf-8"))
                self.assertEqual(at_wait["state"], "running")
                self.assertNotIn("command", at_wait)
                self.assertEqual(json.loads((record / "status.json").read_text())["state"], "cancelled")
                self.assertEqual((record / "report.md").read_text(encoding="utf-8"), "Half way.\n")
                self.assertIs(signal.getsignal(signum), before)

    def test_an_interrupted_launch_cancels_what_it_started(self) -> None:
        self.keep_handler(signal.SIGTERM, lambda signum, frame: None)
        for name, launch_code, message in (
            ("launched", 0, "interrupted and the delegate was cancelled"),
            ("launch-failed", 1, "interrupted during the launch: delegate_jobs.py launch exited 1"),
        ):
            with self.subTest(name):
                self.log.unlink(missing_ok=True)
                self.configure(report="", hang=True, signal_at="launch", signum=signal.SIGTERM, launch_code=launch_code)

                with self.assertRaisesRegex(PmError, message):
                    self.run_node(record=self.dossier / "tasks" / name)

                self.assertIn("cancel", self.step_names())

    def test_a_signal_ignored_on_entry_stays_ignored(self) -> None:
        self.keep_handler(signal.SIGHUP, signal.SIG_IGN)
        self.configure(report="Done.\n", signal_at="wait", signum=signal.SIGHUP)

        self.assertTrue(self.run_node().is_file())

    def test_a_delegate_that_finished_after_the_wait_gave_up_is_said_to_have(self) -> None:
        self.configure(report="Just too late.\n", wait_code=1)

        with self.assertRaisesRegex(PmError, "timed out after 5s and then finished; the report is at"):
            self.run_node(timeout=5)

        self.assertNotIn("cancel", self.step_names())
        self.assertEqual(self.recorded("report.md"), "Just too late.\n")

    def test_an_answer_read_from_stderr_is_an_empty_run_that_keeps_the_text(self) -> None:
        for source in ("errfile", "errfile_sections", "errfile_result", "a_source_added_later"):
            with self.subTest(source):
                self.configure(report="warning: something\n", source=source)
                record = self.dossier / "tasks" / source

                with self.assertRaisesRegex(PmError, f"the run is empty.*\\(source {source}\\) is at"):
                    self.run_node(record=record)

                self.assertEqual((record / "report.md").read_text(encoding="utf-8"), "warning: something\n")

    def test_an_answer_read_from_the_session_record_is_an_answer(self) -> None:
        for source in ("claude_session", "codex_session"):
            with self.subTest(source):
                self.configure(report="A real answer.\n", source=source)

                self.assertTrue(self.run_node(record=self.dossier / "tasks" / source).is_file())

    def test_an_incomplete_run_with_recovered_text_says_both(self) -> None:
        self.configure(report="Recovered.\n", wait_code=1, state="incomplete", source="claude_session")

        with self.assertRaisesRegex(
            PmError, "standard output \\(state=incomplete\\); what was recovered instead .*claude_session"
        ) as caught:
            self.run_node()

        self.assertNotIn("reported nothing", str(caught.exception))
        self.assertEqual(self.recorded("report.md"), "Recovered.\n")

    def test_an_empty_run_says_so(self) -> None:
        for name, wait_code, state, report in (("clean-exit", 1, "incomplete", ""), ("blank", 0, "completed", " \n")):
            with self.subTest(name):
                self.configure(report=report, wait_code=wait_code, state=state)
                record = self.dossier / "tasks" / name

                with self.assertRaisesRegex(PmError, "the run is empty.*no report came back"):
                    self.run_node(record=record)

                self.assertTrue((record / "status.json").is_file())
                self.assertFalse((record / "report.md").exists())

    def test_a_timeout_cancels_the_delegate_and_keeps_what_came_back(self) -> None:
        self.configure(report="As far as I got.\n", wait_code=1, hang=True)

        code, out, err = self.run_cli(
            [
                "task-node",
                *("--record", str(self.record), "--repo", str(self.repo), "--seat", "codex gpt-6.1-sol high"),
                *("--task", str(self.task), "--timeout", "5"),
            ]
        )

        self.assertEqual((code, out), (2, ""))
        self.assertIn("timed out after 5s and was cancelled; the report is at", err)
        self.assertEqual(
            self.step_names(), ["init", "launch", "status", "wait", "status", "cancel", "status", "extract"]
        )
        self.assertEqual(json.loads(self.recorded("status.json"))["state"], "cancelled")
        self.assertEqual(self.recorded("report.md"), "As far as I got.\n")

    def test_a_cancel_that_fails_is_reported_as_one(self) -> None:
        self.configure(report="", wait_code=1, hang=True, cancel_code=1)

        with self.assertRaisesRegex(PmError, "cancelling it failed, so it may still be running .*SIGKILL denied"):
            self.run_node()

        self.assertTrue(json.loads(self.recorded("status.json"))["running"])

    def test_a_cancel_that_leaves_the_delegate_running_is_reported_as_failed(self) -> None:
        self.configure(report="", wait_code=1, hang=True, ignore_cancel=True)

        with self.assertRaisesRegex(PmError, "cancelling it failed, so it may still be running .it is still running"):
            self.run_node()


if __name__ == "__main__":
    unittest.main()
