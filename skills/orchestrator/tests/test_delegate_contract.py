from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

import delegate_contract
import delegate_jobs
import delegate_sessions
from test_delegate_sessions import make_opencode_store

# Captured before setUp stubs it, for the tests that exercise the real preflight.
REAL_CODEX_PREFLIGHT = delegate_jobs.assert_codex_sandbox_usable


class DelegateContractTests(unittest.TestCase):
    def setUp(self):
        # Neither the host's Codex profile nor its real sandbox may leak into a test.
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(delegate_contract.CODEX_SANDBOX_ENV, None)
        os.environ.pop(delegate_contract.OUTER_SANDBOX_ENV, None)
        preflight = mock.patch.object(delegate_jobs, "assert_codex_sandbox_usable")
        preflight.start()
        self.addCleanup(preflight.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        # OpenCode's session store is a fixture database, never the host's.
        store = mock.patch.object(delegate_sessions, "opencode_session_db", return_value=self.root / "opencode.db")
        store.start()
        self.addCleanup(store.stop)
        (self.repo / "target.py").write_text("print('ok')\n", encoding="utf-8")
        self.artifact_root = self.repo / ".delegate-runs"
        self.run_dir = self.artifact_root / "delegates-test"
        self.run_dir.mkdir(parents=True)
        self.policy = {
            "schema_version": 3,
            "run_id": "run-1",
            "slice_id": "Slice 1",
            "plan_sha256": "a" * 64,
            "repo_path": str(self.repo),
            "delegate_artifact_root": str(self.artifact_root),
            "required_tools": ["opencode"],
            "required_model": "provider/model",
            "required_effort": "default",
            "required_access": ["read-only"],
        }
        self.request = {
            "schema_version": 3,
            "label": "01-opencode-check-output",
            "slice_id": "Slice 1",
            "plan_sha256": "a" * 64,
            "tool": "opencode",
            "model": "provider/model",
            "effort": "default",
            "access": "read-only",
            "task": "Check the output.",
            "context": "A bounded validation task.",
            "required_skills": [],
            "files": ["target.py"],
            "constraints": ["Cite the actual evidence."],
            "expected_output": "RESULT: pass or RESULT: blocked.",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def validate(self, *, tool: str = "opencode"):
        policy = dict(self.policy, required_tools=[tool])
        request = dict(self.request, tool=tool)
        return delegate_contract.validate_contract(policy, request, self.run_dir)

    def validate_write(self, *, tool: str = "opencode"):
        policy = dict(self.policy, required_tools=[tool], required_access=["read-only", "read-write"])
        request = dict(
            self.request,
            tool=tool,
            access="read-write",
            authorized_surface=["target.py"],
            non_goals=["Do not touch unrelated files."],
        )
        return delegate_contract.validate_contract(policy, request, self.run_dir)

    def add_terminal_parent(
        self,
        delegate_jobs,
        *,
        label: str = "01-opencode-review",
        tool: str = "opencode",
        session_id: str | None = "12345678-1234-1234-1234-123456789abc",
        state: str = "completed",
        stored_prompt: str | None = "own",
    ) -> dict:
        """`stored_prompt`: the prompt OpenCode stored in the parent's session:
        "own" (the parent's), another launch's text, or None (none)."""
        manifest = delegate_jobs.ensure_manifest(self.run_dir)
        prompt = f"prompt of {label}"
        if tool == "opencode" and session_id and stored_prompt is not None:
            stored = prompt if stored_prompt == "own" else stored_prompt
            make_opencode_store(self.root / "opencode.db", session_id, 0, prompt=stored)
        status_file = self.run_dir / f"{label}-status.json"
        outfile = self.run_dir / f"{label}-out.txt"
        errfile = self.run_dir / f"{label}-err.txt"
        returncode = 0 if state == "completed" else -signal.SIGTERM if state == "cancelled" else 1
        delegate_jobs.write_json(
            status_file,
            {
                "label": label,
                "state": state,
                "returncode": returncode,
                "finished_at": "2026-07-23T00:00:00Z",
            },
        )
        entry = {
            "label": label,
            "tool": tool,
            "pid": 999999,
            "session_id": session_id,
            "status_file": str(status_file),
            "outfile": str(outfile),
            "errfile": str(errfile),
            "command": ["opencode", "run", prompt] if tool == "opencode" else [tool],
            "started_at": "2026-07-23T00:00:00Z",
            "cwd": str(self.repo),
        }
        manifest["delegates"][label] = entry
        delegate_jobs.save_manifest(self.run_dir, manifest)
        return entry

    def test_normalized_contract_defaults_to_read_only_access(self):
        contract = self.validate()
        self.assertEqual(contract["schema_version"], 3)
        self.assertEqual(contract["access"], "read-only")
        self.assertEqual(contract["authorized_surface"], [])
        self.assertEqual(contract["non_goals"], [])
        self.assertNotIn("role", self.request)

    def test_read_write_request_is_authorized_and_normalizes_surface(self):
        contract = self.validate_write()
        self.assertEqual(contract["access"], "read-write")
        self.assertEqual(contract["authorized_surface"], ["target.py"])
        self.assertEqual(contract["non_goals"], ["Do not touch unrelated files."])

    def test_continuation_request_normalizes_parent_and_requires_r_suffix(self):
        request = dict(
            self.request,
            label="01-opencode-review-r1",
            parent_label="01-opencode-review",
        )
        contract = delegate_contract.validate_contract(self.policy, request, self.run_dir)
        self.assertEqual(contract["parent_label"], "01-opencode-review")

        request["label"] = "01-opencode-review-followup"
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(self.policy, request, self.run_dir)
        self.assertIn("continuation-label-required", {issue.code for issue in raised.exception.issues})

        # A continuation naming itself is a label-shape defect too, and the
        # validator is the single place that decides it.
        request["label"] = "01-opencode-review"
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(self.policy, request, self.run_dir)
        self.assertIn("self-parent", {issue.code for issue in raised.exception.issues})

    def test_retry_label_without_parent_remains_a_first_launch(self):
        request = dict(self.request, label="02-opencode-check-output-r2")
        contract = delegate_contract.validate_contract(self.policy, request, self.run_dir)
        self.assertIsNone(contract["parent_label"])
        command = delegate_contract.compose_delegate_command(contract, "prompt")
        # A first launch: OpenCode's `--session` names a fresh id, not a parent's.
        self.assertRegex(command[command.index("--session") + 1], r"^ses_[0-9a-f-]{36}$")

    def test_read_write_request_requires_nonempty_authorized_surface(self):
        policy = dict(self.policy, required_access=["read-only", "read-write"])
        request = dict(self.request, access="read-write")
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(policy, request, self.run_dir)
        issues = {issue.field: issue for issue in raised.exception.issues}
        self.assertIn("authorized_surface", issues)
        self.assertEqual(issues["authorized_surface"].code, "missing-field")

    def test_read_only_request_rejects_authorized_surface_and_non_goals(self):
        request = dict(self.request, authorized_surface=["target.py"], non_goals=["none"])
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(self.policy, request, self.run_dir)
        codes = {issue.field: issue.code for issue in raised.exception.issues}
        self.assertEqual(codes.get("authorized_surface"), "field-not-applicable")
        self.assertEqual(codes.get("non_goals"), "field-not-applicable")

    def test_read_only_request_rejects_explicitly_empty_authorized_surface(self):
        # An empty list is still a write-mode field placed on a read-only
        # request: rejection must key off presence in the raw payload, not
        # truthiness of the parsed list, or an explicit [] silently passes.
        request = dict(self.request, authorized_surface=[], non_goals=[])
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(self.policy, request, self.run_dir)
        codes = {issue.field: issue.code for issue in raised.exception.issues}
        self.assertEqual(codes.get("authorized_surface"), "field-not-applicable")
        self.assertEqual(codes.get("non_goals"), "field-not-applicable")

    def test_read_write_request_requires_nonempty_non_goals(self):
        policy = dict(self.policy, required_access=["read-only", "read-write"])
        request = dict(self.request, access="read-write", authorized_surface=["target.py"], non_goals=[])
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(policy, request, self.run_dir)
        issues = {issue.field: issue for issue in raised.exception.issues}
        self.assertIn("non_goals", issues)
        self.assertEqual(issues["non_goals"].code, "missing-field")

    def test_access_must_be_authorized_by_policy(self):
        request = dict(
            self.request,
            access="read-write",
            authorized_surface=["target.py"],
            non_goals=[],
        )
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(self.policy, request, self.run_dir)
        issue = raised.exception.issues[0]
        self.assertEqual(issue.code, "access-not-authorized")
        self.assertEqual(issue.field, "access")

    def test_request_rejects_retired_role_and_write_fields(self):
        for field, value in (
            ("role", "senior-reviewer"),
            ("worker_role", "junior-worker"),
            ("authorized_files", ["target.py"]),
        ):
            with self.subTest(field=field):
                request = dict(self.request, **{field: value})
                with self.assertRaises(delegate_contract.DelegateContractError) as raised:
                    delegate_contract.validate_contract(self.policy, request, self.run_dir)
                self.assertEqual(raised.exception.issues[0].code, "unknown-field")
                self.assertEqual(raised.exception.issues[0].field, f"request.{field}")

    def test_never_delegate_skills_are_rejected_in_either_access_mode(self):
        for skill in ("commit", "orchestrator", "project-manager", "scoped-implementation"):
            with self.subTest(skill=skill):
                request = dict(self.request, required_skills=[skill])
                with self.assertRaises(delegate_contract.DelegateContractError) as raised:
                    delegate_contract.validate_contract(self.policy, request, self.run_dir)
                issue = raised.exception.issues[0]
                self.assertEqual(issue.code, "skill-not-permitted")
                self.assertEqual(issue.field, "required_skills[0]")

                write_request = dict(
                    self.request,
                    required_skills=[skill],
                    access="read-write",
                    authorized_surface=["target.py"],
                    non_goals=["none"],
                )
                write_policy = dict(self.policy, required_access=["read-only", "read-write"])
                with self.assertRaises(delegate_contract.DelegateContractError) as raised:
                    delegate_contract.validate_contract(write_policy, write_request, self.run_dir)
                self.assertEqual(raised.exception.issues[0].code, "skill-not-permitted")

    def test_write_only_skill_is_read_write_only(self):
        for skill in ("code-simplifier", "style-guide"):
            with self.subTest(skill=skill):
                read_only_request = dict(self.request, required_skills=[skill])
                with self.assertRaises(delegate_contract.DelegateContractError) as raised:
                    delegate_contract.validate_contract(self.policy, read_only_request, self.run_dir)
                issue = raised.exception.issues[0]
                self.assertEqual(issue.code, "skill-not-permitted-for-access")
                self.assertEqual(issue.field, "required_skills[0]")

                write_policy = dict(self.policy, required_access=["read-only", "read-write"])
                write_request = dict(
                    self.request,
                    required_skills=[skill],
                    access="read-write",
                    authorized_surface=["target.py"],
                    non_goals=["none"],
                )
                contract = delegate_contract.validate_contract(write_policy, write_request, self.run_dir)
                self.assertEqual(contract["required_skills"], [skill])

    def test_malformed_skill_name_is_rejected(self):
        for skill in ("../../etc/passwd", "Code-Review", "code_review", "/etc/passwd", ""):
            with self.subTest(skill=skill or "(empty)"):
                request = dict(self.request, required_skills=[skill] if skill else [""])
                with self.assertRaises(delegate_contract.DelegateContractError) as raised:
                    delegate_contract.validate_contract(self.policy, request, self.run_dir)
                codes = {issue.code for issue in raised.exception.issues}
                # An empty string is caught earlier by _string_list's
                # non-empty-item check; every other case must fail the skill
                # name format check specifically.
                self.assertTrue(codes & {"invalid-skill-name", "wrong-type"})

    def test_request_rejects_unsupported_access_value(self):
        request = dict(self.request, access="workspace-write")
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(self.policy, request, self.run_dir)
        issue = raised.exception.issues[0]
        self.assertEqual(issue.code, "unsupported-access")
        self.assertEqual(issue.field, "access")

    def test_request_requires_explicit_tool_model_effort_and_access(self):
        for field in ("tool", "model", "effort", "access"):
            with self.subTest(field=field):
                request = dict(self.request)
                del request[field]
                with self.assertRaises(delegate_contract.DelegateContractError) as raised:
                    delegate_contract.validate_contract(self.policy, request, self.run_dir)
                self.assertIn(
                    field,
                    {issue.field for issue in raised.exception.issues if issue.code == "missing-field"},
                )

    def test_policy_rejects_retired_and_unknown_fields(self):
        for field, value in (
            ("worker_artifact_root", str(self.artifact_root)),
            ("allowed_roles", ["reviewer"]),
            ("allowed_access", ["read-only"]),
            ("authorized_files", ["target.py"]),
            ("extension", True),
        ):
            with self.subTest(field=field):
                policy = dict(self.policy, **{field: value})
                with self.assertRaises(delegate_contract.DelegateContractError) as raised:
                    delegate_contract.validate_contract(policy, self.request, self.run_dir)
                self.assertEqual(raised.exception.issues[0].code, "unknown-field")
                self.assertEqual(raised.exception.issues[0].field, f"policy.{field}")

    def test_policy_rejects_unsupported_required_access_value(self):
        policy = dict(self.policy, required_access=["read-only", "write-anything"])
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(policy, self.request, self.run_dir)
        issue = raised.exception.issues[0]
        self.assertEqual(issue.code, "unsupported-access")
        self.assertEqual(issue.field, "required_access[1]")

    def test_schema_v2_is_rejected_for_policy_and_request(self):
        for target in ("policy", "request"):
            policy = dict(self.policy)
            request = dict(self.request)
            (policy if target == "policy" else request)["schema_version"] = 2
            with self.assertRaises(delegate_contract.DelegateContractError) as raised:
                delegate_contract.validate_contract(policy, request, self.run_dir)
            self.assertIn("schema-version", {issue.code for issue in raised.exception.issues})

    def test_schema_v2_run_manifest_is_rejected_without_migration(self):
        delegate_jobs.write_json(
            self.run_dir / delegate_jobs.MANIFEST_NAME,
            {"schema_version": 2, "delegates": {}},
        )
        with self.assertRaisesRegex(delegate_jobs.DelegateJobsError, "Start a new .orchestrator run"):
            delegate_jobs.ensure_manifest(self.run_dir)

    def test_first_launch_composition_is_exact_for_every_harness(self):
        """One table for every harness's read-only first launch.

        Full-argv equality is what preserves the behaviours previously spread
        over four tests: the repository flag and its value, the read-only
        access mode, whether a session id is generated at all, and the exact
        flag ordering each CLI was tested against. The per-harness negatives
        below name the read-only property directly so a future reordering
        cannot quietly turn one of these into a write-enabled launch.
        """
        session_id = "12345678-1234-1234-1234-123456789abc"
        repo = str(self.repo.resolve())
        expected_commands = {
            "claude": [
                "claude",
                "-p",
                "prompt",
                "--model",
                "provider/model",
                "--permission-mode",
                "plan",
                "--session-id",
                session_id,
                "--output-format",
                "text",
                "--add-dir",
                repo,
            ],
            "codex": [
                "codex",
                "exec",
                "prompt",
                "-m",
                "provider/model",
                "-c",
                'sandbox_mode="read-only"',
                "-c",
                'approval_policy="never"',
                "--skip-git-repo-check",
                "-C",
                repo,
            ],
            "copilot": [
                "copilot",
                "--model",
                "provider/model",
                "-p",
                "prompt",
                "--allow-all-tools",
                "--autopilot",
                "--session-id",
                session_id,
                "--silent",
                "--add-dir",
                repo,
            ],
            "opencode": [
                "opencode",
                "run",
                "prompt",
                "-m",
                "provider/model",
                "--session",
                f"ses_{session_id}",
                "--agent",
                "plan",
                "--auto",
                "--standalone",
            ],
            "qwen": [
                "qwen",
                "--prompt",
                "prompt",
                "--model",
                "provider/model",
                "--approval-mode",
                "yolo",
                "--sandbox",
                "--output-format",
                "text",
            ],
        }
        # Only the settable-id harnesses generate one (OpenCode's flag is
        # `--session`); the others must not carry a session flag at all.
        generates_session_id = {"claude", "copilot", "opencode"}

        for tool, expected in expected_commands.items():
            with self.subTest(tool=tool):
                with mock.patch.object(delegate_contract.uuid, "uuid4", return_value=session_id):
                    command = delegate_contract.compose_delegate_command(self.validate(tool=tool), "prompt")
                self.assertEqual(command, expected)
                self.assertEqual("--session-id" in command or "--session" in command, tool in generates_session_id)
                for write_marker in ("acceptEdits", "workspace-write", "build"):
                    self.assertNotIn(write_marker, command)

        self.assertEqual(set(delegate_contract.DELEGATE_PROFILES), set(expected_commands))
        self.assertEqual(
            delegate_contract.DELEGATE_PROFILES["copilot"]["read_only_enforcement"],
            "prompt-enforced",
        )

    def test_harness_resume_commands_use_only_the_explicit_parent_session_id(self):
        session_id = "12345678-1234-1234-1234-123456789abc"
        expected_prefixes = {
            "claude": ["claude", "-p", "prompt"],
            "codex": ["codex", "exec", "resume", session_id, "prompt"],
            "copilot": ["copilot"],
            "opencode": ["opencode", "run", "prompt"],
            "qwen": ["qwen", "--prompt", "prompt", "--resume", session_id],
        }
        for tool, expected_prefix in expected_prefixes.items():
            with self.subTest(tool=tool):
                command = delegate_contract.compose_delegate_command(
                    self.validate(tool=tool),
                    "prompt",
                    resume_session_id=session_id,
                )
                self.assertEqual(command[: len(expected_prefix)], expected_prefix)
                self.assertNotIn("--session-id", command)
                self.assertNotIn("--last", command)
                self.assertNotIn("--continue", command)
                if tool == "claude":
                    self.assertEqual(command[command.index("--resume") + 1], session_id)
                if tool == "copilot":
                    self.assertIn(f"--resume={session_id}", command)
                if tool == "opencode":
                    self.assertEqual(command[command.index("--session") + 1], session_id)

    def test_codex_resume_command_uses_only_flags_the_resume_subcommand_accepts(self):
        """`codex exec resume` has its own, smaller flag set than `codex exec`: it
        rejects `--sandbox` and `-C` outright, so composing them fails the launch
        before the delegate ever starts. Assert against the accepted set rather than
        a denylist, so any future flag added to the shared codex branch is caught."""
        accepted_resume_flags = {"-c", "-m", "--skip-git-repo-check"}
        for contract in (self.validate(tool="codex"), self.validate_write(tool="codex")):
            with self.subTest(access=contract["access"]):
                command = delegate_contract.compose_delegate_command(
                    contract,
                    "prompt",
                    resume_session_id="12345678-1234-1234-1234-123456789abc",
                )
                composed_flags = {arg for arg in command if arg.startswith("-")}
                self.assertEqual(composed_flags - accepted_resume_flags, set())

    def test_codex_pins_the_sandbox_and_forbids_approval_escalation_on_both_paths(self):
        """The codex sandbox is only a boundary while approvals cannot escalate out of
        it (rationale and evidence: references/codex.md), so launch and continuation
        must both pin the sandbox and pin the approval policy. This is the only place
        `approval_policy` is asserted for the delegate paths — the neighbouring
        `test_harness_commands_select_*` tests are index-based on `sandbox_mode` alone."""
        for contract, expected_sandbox in (
            (self.validate(tool="codex"), "read-only"),
            (self.validate_write(tool="codex"), "workspace-write"),
        ):
            for resume_session_id in (None, "12345678-1234-1234-1234-123456789abc"):
                with self.subTest(access=contract["access"], resumed=resume_session_id is not None):
                    command = delegate_contract.compose_delegate_command(
                        contract, "prompt", resume_session_id=resume_session_id
                    )
                    self.assertIn(f'sandbox_mode="{expected_sandbox}"', command)
                    self.assertIn('approval_policy="never"', command)
                    # A host's own writable roots must not widen a workspace-write delegate.
                    self.assertEqual(
                        "sandbox_workspace_write.writable_roots=[]" in command, expected_sandbox == "workspace-write"
                    )

    def test_codex_sandbox_network_profile_keeps_the_sandbox_and_the_escalation_pin_on_both_paths(self):
        os.environ[delegate_contract.CODEX_SANDBOX_ENV] = "sandbox-network"
        for contract in (self.validate(tool="codex"), self.validate_write(tool="codex")):
            for resume_session_id in (None, "12345678-1234-1234-1234-123456789abc"):
                with self.subTest(access=contract["access"], resumed=resume_session_id is not None):
                    command = delegate_contract.compose_delegate_command(
                        contract, "prompt", resume_session_id=resume_session_id
                    )
                    self.assertIn('sandbox_mode="workspace-write"', command)
                    self.assertIn("sandbox_workspace_write.network_access=true", command)
                    self.assertIn("sandbox_workspace_write.writable_roots=[]", command)
                    self.assertIn('approval_policy="never"', command)
                    self.assertNotIn("danger-full-access", " ".join(command))

    def test_inside_an_outer_sandbox_codex_runs_without_its_own_whatever_the_host_profile(self):
        os.environ[delegate_contract.CODEX_SANDBOX_ENV] = "sandbox-network"
        os.environ[delegate_contract.OUTER_SANDBOX_ENV] = "1"
        # The marker alone, outside any sandbox (as this test runs), changes nothing.
        if not delegate_contract.inside_outer_sandbox():
            self.assertEqual(delegate_contract.codex_sandbox_profile(), "sandbox-network")
        self.enterContext(mock.patch.object(delegate_contract, "inside_outer_sandbox", return_value=True))
        for contract in (self.validate(tool="codex"), self.validate_write(tool="codex")):
            with self.subTest(access=contract["access"]):
                command = delegate_contract.compose_delegate_command(contract, "prompt")
                self.assertIn('sandbox_mode="danger-full-access"', command)
                self.assertIn('approval_policy="never"', command)
                self.assertNotIn("workspace-write", " ".join(command))
        with mock.patch.object(delegate_jobs.subprocess, "run") as run:
            REAL_CODEX_PREFLIGHT(self.validate(tool="codex"))
        run.assert_not_called()

    def test_unknown_codex_sandbox_profile_is_rejected(self):
        os.environ[delegate_contract.CODEX_SANDBOX_ENV] = "yolo"
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.compose_delegate_command(self.validate(tool="codex"), "prompt")
        self.assertEqual(raised.exception.issues[0].code, "invalid-codex-sandbox")

    def test_codex_preflight_rejects_a_host_whose_sandbox_cannot_start(self):
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="bwrap: Creating new namespace failed")
        with mock.patch.object(delegate_jobs.subprocess, "run", return_value=failed):
            with self.assertRaises(delegate_contract.DelegateContractError) as raised:
                REAL_CODEX_PREFLIGHT(self.validate(tool="codex"))
        issue = raised.exception.issues[0]
        self.assertEqual(issue.code, "codex-sandbox-unavailable")
        self.assertIn(delegate_contract.CODEX_SANDBOX_ENV, issue.correction)

    def test_codex_preflight_passes_or_skips_when_there_is_nothing_to_reject(self):
        ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        namespace_path = subprocess.CompletedProcess([], 1, stdout="", stderr="cannot read /srv/namespace/config.toml")
        unrelated = subprocess.CompletedProcess([], 2, stdout="", stderr="error: invalid value in config.toml")
        codex = self.validate(tool="codex")
        for label, result in (
            ("sandbox works", ok),
            ("failure that does not name the sandbox", unrelated),
            ("path that merely says namespace", namespace_path),
        ):
            with self.subTest(label), mock.patch.object(delegate_jobs.subprocess, "run", return_value=result):
                REAL_CODEX_PREFLIGHT(codex)
        with mock.patch.object(delegate_jobs.subprocess, "run", side_effect=OSError("no codex")):
            REAL_CODEX_PREFLIGHT(codex)
        # No probe for another tool, or when the host has opted out of the sandbox.
        with mock.patch.object(delegate_jobs.subprocess, "run") as run:
            REAL_CODEX_PREFLIGHT(self.validate(tool="opencode"))
            os.environ[delegate_contract.CODEX_SANDBOX_ENV] = "sandbox-network"
            REAL_CODEX_PREFLIGHT(codex)
        run.assert_not_called()

    def test_profiles_command_reports_the_hosts_codex_boundary(self):
        os.environ[delegate_contract.CODEX_SANDBOX_ENV] = "sandbox-network"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(delegate_jobs.command_profiles(mock.Mock()), 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["codex_sandbox"], "sandbox-network")
        self.assertEqual(payload["profiles"]["codex"]["read_only_enforcement"], "prompt-enforced-workspace-confined")
        self.assertEqual(delegate_contract.DELEGATE_PROFILES["codex"]["read_only_enforcement"], "mechanical-sandbox")

    def test_harness_commands_select_write_enabled_modes(self):
        cases = {
            "claude": ("--permission-mode", "acceptEdits"),
            "codex": ("-c", 'sandbox_mode="workspace-write"'),
            "opencode": ("--agent", "build"),
        }
        for tool, (flag, expected) in cases.items():
            with self.subTest(tool=tool):
                command = delegate_contract.compose_delegate_command(self.validate_write(tool=tool), "prompt")
                if tool == "codex":
                    self.assertEqual(command[command.index(expected) - 1], flag)
                else:
                    self.assertEqual(command[command.index(flag) + 1], expected)

        # Copilot and Qwen have no tested mechanical write-enabled flag distinct
        # from their read-only command; access is entirely prompt-enforced for
        # both, so the composed command is identical either way.
        for tool in ("copilot", "qwen"):
            with self.subTest(tool=tool):
                with mock.patch.object(
                    delegate_contract.uuid, "uuid4", return_value="12345678-1234-1234-1234-123456789abc"
                ):
                    read_only_command = delegate_contract.compose_delegate_command(self.validate(tool=tool), "prompt")
                    write_command = delegate_contract.compose_delegate_command(self.validate_write(tool=tool), "prompt")
                self.assertEqual(read_only_command, write_command)

    def test_qwen_carries_yolo_approval_mode_in_every_mode_and_on_resume(self):
        """Without yolo approval mode qwen gates every tool call on a confirmation
        a headless delegate cannot answer, and the launch hangs until cancelled.
        Composed as the documented `--approval-mode yolo` rather than the hidden
        `--yolo` alias; qwen does not reject unknown argv, so a silent removal
        would restore that hang green."""
        for contract in (self.validate(tool="qwen"), self.validate_write(tool="qwen")):
            for resume in (None, "12345678-1234-1234-1234-123456789abc"):
                with self.subTest(access=contract["access"], resume=resume):
                    command = delegate_contract.compose_delegate_command(contract, "prompt", resume_session_id=resume)
                    self.assertEqual(command[command.index("--approval-mode") + 1], "yolo")

    def test_opencode_nondefault_effort_becomes_the_model_variant(self):
        """OpenCode v2 takes effort only as `-m provider/model#variant`, and
        refuses a variant the model does not offer itself, so no inventory
        check precedes the launch."""
        policy = dict(self.policy, required_effort="high")
        request = dict(self.request, effort="high")
        contract = delegate_contract.validate_contract(policy, request, self.run_dir)
        command = delegate_contract.compose_delegate_command(contract, "prompt")
        self.assertEqual(command[command.index("-m") + 1], f"{contract['model']}#high")

    def test_opencode_effort_without_a_model_fails_closed(self):
        policy = dict(self.policy, required_effort="high", required_model="default")
        request = dict(self.request, effort="high", model="default")
        contract = delegate_contract.validate_contract(policy, request, self.run_dir)
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.compose_delegate_command(contract, "prompt")
        self.assertEqual(raised.exception.issues[0].code, "unsupported-effort")

    def test_qwen_nondefault_effort_fails_closed(self):
        policy = dict(self.policy, required_tools=["qwen"], required_effort="high")
        request = dict(self.request, tool="qwen", effort="high")
        contract = delegate_contract.validate_contract(policy, request, self.run_dir)
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.compose_delegate_command(contract, "prompt")
        self.assertEqual(raised.exception.issues[0].code, "unsupported-effort")
        self.assertEqual(raised.exception.issues[0].field, "effort")

    def test_prompt_intrinsically_forbids_mutation_for_read_only_delegate(self):
        for tool in delegate_contract.DELEGATE_PROFILES:
            with self.subTest(tool=tool):
                prompt = delegate_contract.render_delegate_prompt(self.validate(tool=tool))
                self.assertIn("ACCESS: read-only", prompt)
                self.assertIn("must not create, edit, delete, move, or format files", prompt)
                self.assertIn("Do not run tests or commands that may write", prompt)
                self.assertIn("Do not perform Git, GitHub, commit, branch, staging, push", prompt)
                self.assertIn("Do not invoke orchestrator, re-delegate", prompt)
                self.assertIn(delegate_contract.SCOPE_SKIP_NOTE, prompt)

    def test_prompt_read_write_includes_authorized_surface_and_forbids_git_mutations(self):
        prompt = delegate_contract.render_delegate_prompt(self.validate_write())
        self.assertIn("ACCESS: read-write", prompt)
        self.assertIn("AUTHORIZED SURFACE:", prompt)
        self.assertIn("target.py", prompt)
        self.assertIn("NON-GOALS:", prompt)
        self.assertIn("Do not touch unrelated files.", prompt)
        self.assertIn("Do not perform Git, GitHub, commit, branch, staging, push", prompt)
        self.assertIn("Do not invoke orchestrator", prompt)
        self.assertIn("only inside the authorized surface", prompt)
        self.assertIn(delegate_contract.SCOPE_SKIP_NOTE, prompt)

    def test_contract_mismatch_returns_actionable_corrections(self):
        self.request["slice_id"] = "Slice 2"
        self.request["model"] = "wrong/model"
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(self.policy, self.request, self.run_dir)
        issues = {issue.code: issue for issue in raised.exception.issues}
        self.assertIn("slice-mismatch", issues)
        self.assertIn("model-mismatch", issues)
        self.assertIn("Rewrite the request for Slice 1", issues["slice-mismatch"].correction)
        self.assertIn("provider/model", issues["model-mismatch"].correction)

    def test_missing_and_outside_inputs_fail_closed(self):
        self.request["files"] = ["missing.py", "../outside.py"]
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(self.policy, self.request, self.run_dir)
        codes = {issue.code for issue in raised.exception.issues}
        self.assertIn("missing-input", codes)
        self.assertIn("path-outside-repo", codes)

    def test_launch_records_schema_v3_normalized_evidence_and_artifacts(self):
        self.request["required_skills"] = ["drift-audit"]
        policy_path = self.repo / "delegate-policy.json"
        request_path = self.repo / "delegate-request.json"
        policy_path.write_text(json.dumps(self.policy), encoding="utf-8")
        request_path.write_text(json.dumps(self.request), encoding="utf-8")
        delegate_jobs.ensure_manifest(self.run_dir)
        args = mock.Mock(run_dir=str(self.run_dir), policy=str(policy_path), request=str(request_path))
        with (
            mock.patch.dict(os.environ, {delegate_jobs.ARTIFACT_ROOT_ENV: str(self.artifact_root)}),
            mock.patch.object(
                delegate_jobs,
                "start_tracked_delegate",
                return_value={"label": self.request["label"], "pid": 123, "run_dir": str(self.run_dir)},
            ) as start,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(delegate_jobs.command_launch(args), 0)

        evidence = start.call_args.kwargs["launch_contract"]
        self.assertEqual(evidence["schema_version"], 3)
        self.assertNotIn("role", evidence)
        self.assertEqual(evidence["access"], "read-only")
        self.assertEqual(evidence["authorized_surface"], [])
        self.assertEqual(evidence["required_skills"], ["drift-audit"])
        self.assertEqual(evidence["cwd"], str(self.repo.resolve()))
        self.assertTrue((self.run_dir / f"{self.request['label']}-launch.json").is_file())
        self.assertTrue((self.run_dir / f"{self.request['label']}-prompt.md").is_file())

    def test_launch_records_read_write_surface_and_non_goals_evidence(self):
        policy = dict(self.policy, required_access=["read-only", "read-write"])
        request = dict(
            self.request,
            access="read-write",
            authorized_surface=["target.py: add a helper"],
            non_goals=["Do not touch any other file."],
        )
        policy_path = self.repo / "delegate-policy.json"
        request_path = self.repo / "delegate-request.json"
        policy_path.write_text(json.dumps(policy), encoding="utf-8")
        request_path.write_text(json.dumps(request), encoding="utf-8")
        delegate_jobs.ensure_manifest(self.run_dir)
        args = mock.Mock(run_dir=str(self.run_dir), policy=str(policy_path), request=str(request_path))
        with (
            mock.patch.dict(os.environ, {delegate_jobs.ARTIFACT_ROOT_ENV: str(self.artifact_root)}),
            mock.patch.object(
                delegate_jobs,
                "start_tracked_delegate",
                return_value={"label": request["label"], "pid": 123, "run_dir": str(self.run_dir)},
            ) as start,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(delegate_jobs.command_launch(args), 0)

        evidence = start.call_args.kwargs["launch_contract"]
        self.assertEqual(evidence["access"], "read-write")
        self.assertEqual(evidence["authorized_surface"], ["target.py: add a helper"])
        self.assertEqual(evidence["non_goals"], ["Do not touch any other file."])
        prompt_text = (self.run_dir / f"{request['label']}-prompt.md").read_text(encoding="utf-8")
        self.assertIn("ACCESS: read-write", prompt_text)
        self.assertIn("target.py: add a helper", prompt_text)

    def test_continuation_launch_revalidates_contract_and_passes_verified_lineage(self):
        parent = self.add_terminal_parent(delegate_jobs)
        request = dict(
            self.request,
            label="01-opencode-review-r1",
            parent_label=parent["label"],
        )
        policy_path = self.repo / "delegate-policy.json"
        request_path = self.repo / "delegate-request.json"
        policy_path.write_text(json.dumps(self.policy), encoding="utf-8")
        request_path.write_text(json.dumps(request), encoding="utf-8")
        args = mock.Mock(run_dir=str(self.run_dir), policy=str(policy_path), request=str(request_path))

        with (
            mock.patch.dict(os.environ, {delegate_jobs.ARTIFACT_ROOT_ENV: str(self.artifact_root)}),
            mock.patch.object(
                delegate_jobs,
                "start_tracked_delegate",
                return_value={"label": request["label"], "pid": 123, "run_dir": str(self.run_dir)},
            ) as start,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(delegate_jobs.command_launch(args), 0)

        command = start.call_args.args[2]
        self.assertEqual(command[:2], ["opencode", "run"])
        self.assertEqual(command[command.index("--session") + 1], parent["session_id"])
        continuation = start.call_args.kwargs["continuation"]
        self.assertEqual(continuation["parent_label"], parent["label"])
        self.assertEqual(continuation["parent_session_id"], parent["session_id"])
        self.assertEqual(continuation["continuation_index"], 1)
        launch_contract = start.call_args.kwargs["launch_contract"]
        self.assertEqual(launch_contract["parent_label"], parent["label"])
        self.assertEqual(launch_contract["parent_session_id"], parent["session_id"])

    def launch(self, policy: dict, request: dict) -> tuple[int, mock.Mock]:
        """Run ``command_launch`` with the process start mocked; return its exit code and the start mock."""
        policy_path = self.repo / "delegate-policy.json"
        request_path = self.repo / "delegate-request.json"
        policy_path.write_text(json.dumps(policy), encoding="utf-8")
        request_path.write_text(json.dumps(request), encoding="utf-8")
        args = mock.Mock(run_dir=str(self.run_dir), policy=str(policy_path), request=str(request_path))
        with (
            mock.patch.dict(os.environ, {delegate_jobs.ARTIFACT_ROOT_ENV: str(self.artifact_root)}),
            mock.patch.object(
                delegate_jobs,
                "start_tracked_delegate",
                return_value={"label": request["label"], "pid": 123, "run_dir": str(self.run_dir)},
            ) as start,
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = delegate_jobs.command_launch(args)
        return code, start

    def write_plan(self) -> tuple[Path, str]:
        plan = self.repo / "plan.md"
        plan.write_text("# frozen plan\n", encoding="utf-8")
        return plan, delegate_contract.sha256_path(plan)

    def test_policy_plan_path_accepts_the_files_digest_and_records_it(self):
        plan, digest = self.write_plan()
        policy = {key: value for key, value in self.policy.items() if key != "plan_sha256"}
        policy["plan_path"] = "plan.md"
        request = dict(self.request, plan_sha256=digest)
        code, start = self.launch(policy, request)
        self.assertEqual(code, 0)
        evidence = start.call_args.kwargs["launch_contract"]
        self.assertEqual(evidence["plan_sha256"], digest)
        self.assertEqual(evidence["plan_path"], str(plan.resolve()))

    def test_policy_plan_path_lets_the_request_omit_the_digest(self):
        _, digest = self.write_plan()
        policy = {key: value for key, value in self.policy.items() if key != "plan_sha256"}
        policy["plan_path"] = str(self.repo / "plan.md")
        request = {key: value for key, value in self.request.items() if key != "plan_sha256"}
        code, start = self.launch(policy, request)
        self.assertEqual(code, 0)
        self.assertEqual(start.call_args.kwargs["launch_contract"]["plan_sha256"], digest)

    def test_policy_plan_path_rejects_a_mismatching_digest_naming_the_computed_one(self):
        _, digest = self.write_plan()
        policy = dict(self.policy, plan_path="plan.md")
        policy.pop("plan_sha256")
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(policy, dict(self.request, plan_sha256="b" * 64), self.run_dir)
        issues = {issue.code: issue for issue in raised.exception.issues}
        self.assertIn(digest, issues["plan-digest-mismatch"].message)
        self.assertIn(digest, issues["plan-digest-mismatch"].correction)
        # A policy digest beside plan_path must agree with the file too.
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(
                dict(policy, plan_sha256="b" * 64), dict(self.request, plan_sha256=digest), self.run_dir
            )
        self.assertEqual({issue.field for issue in raised.exception.issues}, {"policy.plan_sha256"})

    def test_policy_plan_path_to_a_missing_file_fails_closed(self):
        policy = dict(self.policy, plan_path="absent.md")
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(policy, self.request, self.run_dir)
        self.assertIn("plan_path", {issue.field for issue in raised.exception.issues})

    def test_policy_without_plan_path_still_requires_and_compares_the_digest(self):
        no_digest = {key: value for key, value in self.request.items() if key != "plan_sha256"}
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(self.policy, no_digest, self.run_dir)
        self.assertEqual([issue.code for issue in raised.exception.issues], ["missing-field"])
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(self.policy, dict(self.request, plan_sha256="b" * 64), self.run_dir)
        self.assertEqual([issue.code for issue in raised.exception.issues], ["plan-digest-mismatch"])
        self.assertNotIn("plan_path", delegate_contract.validate_contract(self.policy, self.request, self.run_dir))

    def continuation_prompt(self, parent_skills: list[str], skills: list[str]) -> tuple[str, dict]:
        parent = self.add_terminal_parent(delegate_jobs)
        manifest = delegate_jobs.load_manifest(self.run_dir)
        manifest["delegates"][parent["label"]]["launch_contract"] = {"required_skills": parent_skills}
        delegate_jobs.save_manifest(self.run_dir, manifest)
        request = dict(
            self.request, label="01-opencode-review-r1", parent_label=parent["label"], required_skills=skills
        )
        code, start = self.launch(self.policy, request)
        self.assertEqual(code, 0)
        prompt = (self.run_dir / "01-opencode-review-r1-prompt.md").read_text(encoding="utf-8")
        return prompt, start.call_args.kwargs["launch_contract"]

    def test_continuation_with_the_parents_skills_omits_the_skill_bundle(self):
        prompt, evidence = self.continuation_prompt(["drift-audit"], ["drift-audit"])
        self.assertNotIn("EMBEDDED SKILL INSTRUCTIONS", prompt)
        self.assertIs(evidence["skills_embedded"], False)
        for section in ("TASK:", "ACCESS:", "FILES:", "CONTEXT:", "CONSTRAINTS:", "RETURN:"):
            self.assertIn(section, prompt)
        self.assertIn("  - drift-audit", prompt)

    def test_continuation_with_different_skills_embeds_them(self):
        prompt, evidence = self.continuation_prompt([], ["drift-audit"])
        self.assertIn("EMBEDDED SKILL INSTRUCTIONS", prompt)
        self.assertIs(evidence["skills_embedded"], True)

    def test_first_launch_embeds_its_skills(self):
        code, start = self.launch(self.policy, dict(self.request, required_skills=["drift-audit"]))
        self.assertEqual(code, 0)
        self.assertIs(start.call_args.kwargs["launch_contract"]["skills_embedded"], True)
        prompt = (self.run_dir / f"{self.request['label']}-prompt.md").read_text(encoding="utf-8")
        self.assertIn("EMBEDDED SKILL INSTRUCTIONS", prompt)

    def test_continuation_rejects_unauthorized_access_before_start(self):
        parent = self.add_terminal_parent(delegate_jobs)
        request = dict(
            self.request,
            label="01-opencode-review-r1",
            parent_label=parent["label"],
            access="read-write",
            authorized_surface=["target.py"],
            non_goals=["Do not touch unrelated files."],
        )
        policy_path = self.repo / "delegate-policy.json"
        request_path = self.repo / "delegate-request.json"
        policy_path.write_text(json.dumps(self.policy), encoding="utf-8")
        request_path.write_text(json.dumps(request), encoding="utf-8")
        args = mock.Mock(run_dir=str(self.run_dir), policy=str(policy_path), request=str(request_path))

        with (
            mock.patch.dict(os.environ, {delegate_jobs.ARTIFACT_ROOT_ENV: str(self.artifact_root)}),
            mock.patch.object(delegate_jobs, "start_tracked_delegate") as start,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(delegate_jobs.command_launch(args), 2)
        start.assert_not_called()
        feedback = json.loads((self.run_dir / f"{request['label']}-request-feedback.json").read_text())
        self.assertIn("access-not-authorized", {issue["code"] for issue in feedback["issues"]})

    def test_authorized_read_write_continuation_composes_write_mode_resume(self):
        parent = self.add_terminal_parent(delegate_jobs)
        policy = dict(self.policy, required_access=["read-only", "read-write"])
        request = dict(
            self.request,
            label="01-opencode-review-r1",
            parent_label=parent["label"],
            access="read-write",
            authorized_surface=["target.py"],
            non_goals=["Do not touch unrelated files."],
        )
        policy_path = self.repo / "delegate-policy.json"
        request_path = self.repo / "delegate-request.json"
        policy_path.write_text(json.dumps(policy), encoding="utf-8")
        request_path.write_text(json.dumps(request), encoding="utf-8")
        args = mock.Mock(run_dir=str(self.run_dir), policy=str(policy_path), request=str(request_path))

        with (
            mock.patch.dict(os.environ, {delegate_jobs.ARTIFACT_ROOT_ENV: str(self.artifact_root)}),
            mock.patch.object(
                delegate_jobs,
                "start_tracked_delegate",
                return_value={"label": request["label"], "pid": 123, "run_dir": str(self.run_dir)},
            ) as start,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(delegate_jobs.command_launch(args), 0)

        command = start.call_args.args[2]
        self.assertEqual(command[command.index("--session") + 1], parent["session_id"])
        self.assertEqual(command[command.index("--agent") + 1], "build")
        self.assertEqual(start.call_args.kwargs["launch_contract"]["access"], "read-write")
        self.assertEqual(start.call_args.kwargs["continuation"]["parent_label"], parent["label"])

    def test_read_write_continuation_still_requires_bounded_surface(self):
        policy = dict(self.policy, required_access=["read-only", "read-write"])
        request = dict(
            self.request,
            label="01-opencode-review-r1",
            parent_label="01-opencode-review",
            access="read-write",
        )
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_contract.validate_contract(policy, request, self.run_dir)
        fields = {issue.field for issue in raised.exception.issues}
        self.assertTrue({"authorized_surface", "non_goals"}.issubset(fields))

    def test_continuation_parent_identity_gate_rejects_invalid_parents(self):
        # The prompt OpenCode stored in the parent's session. Its id is
        # reserved at launch, so a parent cancelled before its own prompt was
        # stored has nothing of its own to continue: no prompt at all, or only
        # another launch's in the same session.
        own, never, other = "own", None, "another launch's prompt"
        cases = (
            ("01-opencode-running", "opencode", "session-running", "running", own, "continuation-parent-not-terminal"),
            ("02-qwen-review", "qwen", "session-qwen", "completed", own, "continuation-tool-mismatch"),
            ("03-opencode-idless", "opencode", None, "completed", own, "continuation-session-unavailable"),
            (
                "04-opencode-unstored",
                "opencode",
                "ses_unstored",
                "cancelled",
                never,
                "continuation-session-unavailable",
            ),
            ("05-opencode-other", "opencode", "ses_other", "cancelled", other, "continuation-session-unavailable"),
        )
        for label, tool, session_id, state, stored_prompt, expected_code in cases:
            with self.subTest(label=label):
                if state == "running":
                    manifest = delegate_jobs.ensure_manifest(self.run_dir)
                    entry = {
                        "label": label,
                        "tool": tool,
                        "pid": 999999,
                        "session_id": session_id,
                        "status_file": str(self.run_dir / f"{label}-status.json"),
                        "outfile": str(self.run_dir / f"{label}-out.txt"),
                        "errfile": str(self.run_dir / f"{label}-err.txt"),
                        "command": [tool],
                    }
                    delegate_jobs.write_json(Path(entry["status_file"]), {"label": label, "state": "running"})
                    manifest["delegates"][label] = entry
                    delegate_jobs.save_manifest(self.run_dir, manifest)
                else:
                    self.add_terminal_parent(
                        delegate_jobs,
                        label=label,
                        tool=tool,
                        session_id=session_id,
                        state=state,
                        stored_prompt=stored_prompt,
                    )
                request = dict(
                    self.request,
                    label=f"{label}-r1",
                    parent_label=label,
                )
                contract = delegate_contract.validate_contract(self.policy, request, self.run_dir)
                with self.assertRaises(delegate_contract.DelegateContractError) as raised:
                    delegate_jobs.resolve_continuation_parent(self.run_dir, contract)
                self.assertEqual(raised.exception.issues[0].code, expected_code)

    def test_a_codex_session_id_missed_at_launch_is_backfilled_and_persisted(self):
        # A slow Codex start can outlast the launch-time capture, leaving the
        # manifest id null; status and continuation must look again.
        session_id = "01a2932a-3981-7fb0-a2a6-6c25db223140"
        banner = f"OpenAI Codex v0.179.0\nsession id: {session_id}\n"
        policy = dict(self.policy, required_tools=["codex"])
        empty_store = mock.patch.object(delegate_sessions, "codex_session_root", return_value=self.root / "none")
        for label, read in (
            ("01-codex-status", lambda label: self.status_session_id(label)),
            ("02-codex-parent", lambda label: self.continuation_session_id(policy, label)),
        ):
            with self.subTest(label=label), empty_store:
                parent = self.add_terminal_parent(delegate_jobs, label=label, tool="codex", session_id=None)
                Path(parent["errfile"]).write_text(banner, encoding="utf-8")
                self.assertEqual(read(label), session_id)
                stored = delegate_jobs.load_manifest(self.run_dir)["delegates"][label]
                self.assertEqual(stored["session_id"], session_id)

        # Without a banner, a later backfill never trusts transcript correlation:
        # long after launch, another run's rollout could be the only match.
        store = self.root / "codex-store"
        store.mkdir()
        label = "03-codex-no-banner"
        self.add_terminal_parent(delegate_jobs, label=label, tool="codex", session_id=None)
        manifest = delegate_jobs.load_manifest(self.run_dir)
        manifest["delegates"][label].update(
            command=["codex", "exec", "same prompt", "-C", str(self.repo)],
            started_at=delegate_jobs.iso_now(),
        )
        delegate_jobs.save_manifest(self.run_dir, manifest)
        (store / "rollout-87654321-4321-4321-4321-cba987654321.jsonl").write_text(
            json.dumps({"type": "session_meta", "payload": {"cwd": str(self.repo)}})
            + "\n"
            + json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "same prompt"}})
            + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(delegate_sessions, "codex_session_root", return_value=store):
            self.assertIsNotNone(delegate_sessions.resolve_session_path(manifest["delegates"][label]))  # it would match
            self.assertIsNone(self.status_session_id(label))

    def status_session_id(self, label: str) -> str | None:
        args = mock.Mock(run_dir=str(self.run_dir), label=label, json=True)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(delegate_jobs.command_status(args), 0)
        return json.loads(output.getvalue())[0]["session_id"]

    def continuation_session_id(self, policy: dict, label: str) -> str | None:
        request = dict(self.request, tool="codex", label=f"{label}-r1", parent_label=label)
        contract = delegate_contract.validate_contract(policy, request, self.run_dir)
        return delegate_jobs.resolve_continuation_parent(self.run_dir, contract)["parent_session_id"]

    def test_continuation_accepts_each_terminal_parent_state(self):
        for index, state in enumerate(("completed", "cancelled", "failed"), start=1):
            with self.subTest(state=state):
                label = f"0{index}-opencode-{state}"
                parent = self.add_terminal_parent(delegate_jobs, label=label, state=state)
                request = dict(self.request, label=f"{label}-r1", parent_label=label)
                contract = delegate_contract.validate_contract(self.policy, request, self.run_dir)
                continuation = delegate_jobs.resolve_continuation_parent(self.run_dir, contract)
                self.assertEqual(continuation["parent_label"], label)
                self.assertEqual(continuation["parent_session_id"], parent["session_id"])

    def test_continuation_accepts_an_advancing_grandchild_lineage(self):
        parent = self.add_terminal_parent(delegate_jobs, label="01-opencode-review-r1")
        request = dict(
            self.request,
            label="01-opencode-review-r2",
            parent_label=parent["label"],
        )
        contract = delegate_contract.validate_contract(self.policy, request, self.run_dir)
        continuation = delegate_jobs.resolve_continuation_parent(self.run_dir, contract)
        self.assertEqual(continuation["continuation_index"], 2)
        self.assertEqual(continuation["parent_session_id"], parent["session_id"])

    def test_continuation_reports_malformed_parent_metadata(self):
        manifest = delegate_jobs.ensure_manifest(self.run_dir)
        label = "01-opencode-corrupt"
        manifest["delegates"][label] = {
            "label": label,
            "tool": "opencode",
            "pid": 999999,
            "session_id": "session-corrupt",
        }
        delegate_jobs.save_manifest(self.run_dir, manifest)
        request = dict(self.request, label=f"{label}-r1", parent_label=label)
        contract = delegate_contract.validate_contract(self.policy, request, self.run_dir)
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_jobs.resolve_continuation_parent(self.run_dir, contract)
        self.assertEqual(raised.exception.issues[0].code, "continuation-parent-malformed")

    def test_continuation_reports_non_object_parent_status(self):
        parent = self.add_terminal_parent(delegate_jobs, label="01-opencode-corrupt-status")
        Path(parent["status_file"]).write_text("[]\n", encoding="utf-8")
        request = dict(
            self.request,
            label="01-opencode-corrupt-status-r1",
            parent_label=parent["label"],
        )
        contract = delegate_contract.validate_contract(self.policy, request, self.run_dir)
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_jobs.resolve_continuation_parent(self.run_dir, contract)
        self.assertEqual(raised.exception.issues[0].code, "continuation-parent-malformed")

    def test_continuation_label_must_extend_and_advance_parent_lineage(self):
        """Only the lineage rules that genuinely need the parent manifest entry.
        Label shape (`-rN` suffix, self-parent) is validate_contract's job and is
        asserted against the validator itself, not re-checked here."""
        self.add_terminal_parent(delegate_jobs, label="01-opencode-review-r2")
        cases = (
            ("02-opencode-fix-r3", "continuation-lineage-mismatch"),
            ("01-opencode-review-r1", "continuation-lineage-order"),
        )
        for child_label, expected_code in cases:
            with self.subTest(expected_code=expected_code):
                request = dict(
                    self.request,
                    label=child_label,
                    parent_label="01-opencode-review-r2",
                )
                contract = delegate_contract.validate_contract(self.policy, request, self.run_dir)
                with self.assertRaises(delegate_contract.DelegateContractError) as raised:
                    delegate_jobs.resolve_continuation_parent(self.run_dir, contract)
                self.assertIn(expected_code, {issue.code for issue in raised.exception.issues})

    def test_continuation_parent_must_exist_in_the_same_managed_run(self):
        other_run = self.artifact_root / "delegates-other"
        other_run.mkdir()
        original_run = self.run_dir
        self.run_dir = other_run
        try:
            self.add_terminal_parent(delegate_jobs, label="01-opencode-review")
        finally:
            self.run_dir = original_run
        delegate_jobs.ensure_manifest(self.run_dir)
        request = dict(
            self.request,
            label="01-opencode-review-r1",
            parent_label="01-opencode-review",
        )
        contract = delegate_contract.validate_contract(self.policy, request, self.run_dir)
        with self.assertRaises(delegate_contract.DelegateContractError) as raised:
            delegate_jobs.resolve_continuation_parent(self.run_dir, contract)
        self.assertEqual(raised.exception.issues[0].code, "continuation-parent-not-found")

    def test_tracked_continuation_records_parent_lineage_in_manifest(self):
        delegate_jobs.ensure_manifest(self.run_dir)
        process = mock.Mock(pid=4242)
        session_id = "12345678-1234-1234-1234-123456789abc"
        continuation = {
            "parent_label": "01-opencode-review",
            "parent_session_id": session_id,
            "parent_session_path": None,
            "continuation_index": 1,
        }
        with (
            mock.patch.object(delegate_jobs.subprocess, "Popen", return_value=process),
            mock.patch.object(delegate_jobs, "resolve_launch_session", return_value=(session_id, None)),
        ):
            delegate_jobs.start_tracked_delegate(
                self.run_dir,
                "01-opencode-review-r1",
                ["opencode", "run", "prompt", "--session", session_id],
                cwd=self.repo,
                continuation=continuation,
            )

        entry = delegate_jobs.load_manifest(self.run_dir)["delegates"]["01-opencode-review-r1"]
        self.assertEqual(entry["session_id"], session_id)
        self.assertEqual(entry["parent_label"], continuation["parent_label"])
        self.assertEqual(entry["parent_session_id"], session_id)
        self.assertEqual(entry["continuation_index"], 1)

    def test_tracked_launch_persists_session_metadata_for_every_harness(self):
        delegate_jobs.ensure_manifest(self.run_dir)
        session_id = "12345678-1234-1234-1234-123456789abc"
        commands = {
            "claude": ["claude", "-p", "prompt", "--session-id", session_id],
            "codex": ["codex", "exec", "prompt", "-C", str(self.repo)],
            "copilot": ["copilot", "-p", "prompt", "--session-id", session_id],
            "opencode": ["opencode", "run", "prompt", "--dir", str(self.repo)],
            "qwen": ["qwen", "--prompt", "prompt"],
        }
        captured_ids = {
            "claude": session_id,
            "codex": "22345678-1234-1234-1234-123456789abc",
            "copilot": session_id,
            "opencode": "ses_owned",
            "qwen": "32345678-1234-1234-1234-123456789abc",
        }
        process = mock.Mock(pid=4242)

        def resolved(entry, *, wait_seconds):
            self.assertEqual(wait_seconds, 5.0)
            return captured_ids[entry["tool"]], self.root / f"{entry['tool']}.jsonl"

        with (
            mock.patch.object(delegate_jobs.subprocess, "Popen", return_value=process),
            mock.patch.object(delegate_jobs, "resolve_launch_session", side_effect=resolved),
        ):
            for index, (tool, command) in enumerate(commands.items(), start=1):
                result = delegate_jobs.start_tracked_delegate(
                    self.run_dir,
                    f"0{index}-{tool}-capture",
                    command,
                    cwd=self.repo,
                )
                self.assertEqual(result["session_id"], captured_ids[tool])

        manifest = delegate_jobs.load_manifest(self.run_dir)
        self.assertEqual(len(manifest["delegates"]), 5)
        for entry in manifest["delegates"].values():
            self.assertIn("session_id", entry)
            self.assertEqual(entry["session_id"], captured_ids[entry["tool"]])
            self.assertEqual(entry["session_path"], str(self.root / f"{entry['tool']}.jsonl"))

    def test_tracked_launch_succeeds_with_null_when_post_launch_capture_fails(self):
        delegate_jobs.ensure_manifest(self.run_dir)
        process = mock.Mock(pid=4242)
        label = "01-qwen-capture"
        with (
            mock.patch.object(delegate_jobs.subprocess, "Popen", return_value=process),
            mock.patch.object(delegate_jobs, "resolve_launch_session", side_effect=OSError("store unavailable")),
            contextlib.redirect_stderr(io.StringIO()) as stderr,
        ):
            result = delegate_jobs.start_tracked_delegate(
                self.run_dir, label, ["qwen", "--prompt", "prompt"], cwd=self.repo
            )

        self.assertIsNone(result["session_id"])
        self.assertIn("session capture failed", stderr.getvalue())
        entry = delegate_jobs.load_manifest(self.run_dir)["delegates"][label]
        self.assertIn("session_id", entry)
        self.assertIsNone(entry["session_id"])
        self.assertNotIn("session_path", entry)

    def test_failed_persistence_terminates_the_launched_wrapper_and_reraises(self):
        """Between Popen and the first durable manifest write the wrapper exists
        but nothing records it, so no later `cancel` could ever reach it. A
        persistence failure must therefore stop the process it started - and must
        surface the original error, not a cleanup error."""
        delegate_jobs.ensure_manifest(self.run_dir)
        process = mock.Mock(pid=4242)
        label = "01-qwen-orphan"

        with (
            mock.patch.object(delegate_jobs.subprocess, "Popen", return_value=process),
            mock.patch.object(delegate_jobs, "save_manifest", side_effect=OSError("disk full")),
            mock.patch.object(delegate_jobs, "tracked_wrapper_running", return_value=True),
            mock.patch.object(delegate_jobs, "signal_tracked_child", return_value=False),
            mock.patch.object(delegate_jobs.os, "killpg") as killpg,
        ):
            with self.assertRaisesRegex(OSError, "disk full"):
                delegate_jobs.start_tracked_delegate(self.run_dir, label, ["qwen", "--prompt", "prompt"], cwd=self.repo)

        killpg.assert_called_once_with(process.pid, signal.SIGTERM)
        self.assertNotIn(label, delegate_jobs.load_manifest(self.run_dir)["delegates"])

    def test_failed_persistence_cleanup_never_masks_the_original_error(self):
        """A teardown that itself fails must not replace the launch failure the
        caller has to act on."""
        delegate_jobs.ensure_manifest(self.run_dir)
        process = mock.Mock(pid=4242)

        with (
            mock.patch.object(delegate_jobs.subprocess, "Popen", return_value=process),
            mock.patch.object(delegate_jobs, "save_manifest", side_effect=OSError("disk full")),
            mock.patch.object(delegate_jobs, "tracked_wrapper_running", return_value=True),
            mock.patch.object(delegate_jobs, "signal_tracked_child", side_effect=PermissionError("denied")),
            mock.patch.object(delegate_jobs.os, "killpg", side_effect=PermissionError("denied")),
        ):
            with self.assertRaisesRegex(OSError, "disk full"):
                delegate_jobs.start_tracked_delegate(
                    self.run_dir, "02-qwen-orphan", ["qwen", "--prompt", "prompt"], cwd=self.repo
                )

    def test_a_prompt_too_long_for_the_command_line_is_refused_plainly(self):
        """The real limit of the host: 4 MB is past Linux's per argument and macOS's in all."""
        delegate_jobs.ensure_manifest(self.run_dir)
        with self.assertRaisesRegex(delegate_jobs.DelegateJobsError, "too long .*4000000 bytes"):
            delegate_jobs.start_tracked_delegate(
                self.run_dir, "01-qwen-long", ["qwen", "--prompt", "x" * 4_000_000], cwd=self.repo
            )
        self.assertEqual(delegate_jobs.load_manifest(self.run_dir)["delegates"], {})

    def test_tracked_launch_preserves_settable_id_when_capture_fails(self):
        delegate_jobs.ensure_manifest(self.run_dir)
        process = mock.Mock(pid=4242)
        session_id = "12345678-1234-1234-1234-123456789abc"
        with (
            mock.patch.object(delegate_jobs.subprocess, "Popen", return_value=process),
            mock.patch.object(delegate_jobs, "resolve_launch_session", side_effect=OSError("store unavailable")),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            for index, tool in enumerate(("claude", "copilot"), start=1):
                label = f"0{index}-{tool}-capture"
                result = delegate_jobs.start_tracked_delegate(
                    self.run_dir,
                    label,
                    [tool, "-p", "prompt", "--session-id", session_id],
                    cwd=self.repo,
                )
                self.assertEqual(result["session_id"], session_id)
                entry = delegate_jobs.load_manifest(self.run_dir)["delegates"][label]
                self.assertEqual(entry["session_id"], session_id)

    def test_status_and_activity_json_surface_session_id_for_every_harness(self):
        manifest = delegate_jobs.ensure_manifest(self.run_dir)
        session_ids = {}
        for index, tool in enumerate(("claude", "codex", "copilot", "opencode", "qwen"), start=1):
            label = f"0{index}-{tool}-capture"
            session_ids[label] = f"session-{tool}"
            manifest["delegates"][label] = {
                "label": label,
                "tool": tool,
                "pid": 9000 + index,
                "session_id": session_ids[label],
                "status_file": str(self.run_dir / f"{label}-status.json"),
                "outfile": str(self.run_dir / f"{label}-out.txt"),
                "errfile": str(self.run_dir / f"{label}-err.txt"),
                "command": [tool],
            }
        delegate_jobs.save_manifest(self.run_dir, manifest)

        def status(entry):
            return {
                "label": entry["label"],
                "pid": entry["pid"],
                "tool": entry["tool"],
                "state": "running",
                "running": True,
                "outfile_size": 0,
                "errfile_size": 0,
                "returncode": None,
                "session_id": entry["session_id"],
            }

        status_args = mock.Mock(run_dir=str(self.run_dir), label=None, json=True)
        activity_args = mock.Mock(run_dir=str(self.run_dir), label=None, json=True, max_idle=60)
        with (
            mock.patch.object(delegate_jobs, "delegate_status", side_effect=status),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(delegate_jobs.command_status(status_args), 0)
        status_rows = json.loads(output.getvalue())
        self.assertEqual({row["label"]: row["session_id"] for row in status_rows}, session_ids)

        with (
            mock.patch.object(delegate_jobs, "delegate_status", side_effect=status),
            mock.patch.object(delegate_jobs, "resolve_session_path", return_value=None),
            mock.patch.object(delegate_jobs, "helper_activity", return_value={}),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(delegate_jobs.command_activity(activity_args), 0)
        activity_rows = json.loads(output.getvalue())
        self.assertEqual({row["label"]: row["session_id"] for row in activity_rows}, session_ids)

    def test_activity_uses_session_signals_for_every_harness(self):
        manifest = delegate_jobs.ensure_manifest(self.run_dir)
        tools = ("claude", "codex", "copilot", "opencode", "qwen")
        for index, tool in enumerate(tools, start=1):
            label = f"0{index}-{tool}-activity"
            manifest["delegates"][label] = {
                "label": label,
                "tool": tool,
                "pid": 9000 + index,
                "session_id": f"session-{tool}",
                "status_file": str(self.run_dir / f"{label}-status.json"),
                "outfile": str(self.run_dir / f"{label}-out.txt"),
                "errfile": str(self.run_dir / f"{label}-err.txt"),
                "command": [tool],
            }
        delegate_jobs.save_manifest(self.run_dir, manifest)

        def status(entry):
            return {
                "label": entry["label"],
                "pid": entry["pid"],
                "tool": entry["tool"],
                "state": "running",
                "running": True,
                "outfile_size": 0,
                "errfile_size": 0,
                "returncode": None,
                "session_id": entry["session_id"],
            }

        args = mock.Mock(run_dir=str(self.run_dir), label=None, json=True, max_idle=60)
        with (
            mock.patch.object(delegate_jobs, "delegate_status", side_effect=status),
            mock.patch.object(delegate_jobs, "resolve_session_path", return_value=self.root / "session-source"),
            mock.patch.object(
                delegate_jobs,
                "session_activity",
                return_value={
                    "activity_source": "session_transcript",
                    "last_activity_at": "2026-07-23T00:00:00Z",
                    "last_activity_age_s": 1,
                },
            ) as session_activity,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(delegate_jobs.command_activity(args), 0)

        rows = json.loads(output.getvalue())
        self.assertEqual(session_activity.call_count, 5)
        self.assertEqual({call.args[0] for call in session_activity.call_args_list}, set(tools))
        self.assertTrue(all(row["healthy"] for row in rows))
        self.assertTrue(all(row["activity_source"] == "session_transcript" for row in rows))

    def test_activity_falls_back_to_captured_outfile_mtime(self):
        manifest = delegate_jobs.ensure_manifest(self.run_dir)
        label = "01-opencode-activity"
        outfile = self.run_dir / f"{label}-out.txt"
        errfile = self.run_dir / f"{label}-err.txt"
        status_file = self.run_dir / f"{label}-status.json"
        outfile.write_text("", encoding="utf-8")
        errfile.write_text("older stderr output", encoding="utf-8")
        status_file.write_text("{}", encoding="utf-8")
        os.utime(outfile, (1000, 1000))
        os.utime(errfile, (900, 900))
        os.utime(status_file, (3000, 3000))
        entry = {
            "label": label,
            "tool": "opencode",
            "pid": 9001,
            "session_id": "ses_owned",
            "status_file": str(status_file),
            "outfile": str(outfile),
            "errfile": str(errfile),
            "command": ["opencode"],
        }
        manifest["delegates"][label] = entry
        delegate_jobs.save_manifest(self.run_dir, manifest)

        status = {
            "label": label,
            "pid": 9001,
            "tool": "opencode",
            "state": "running",
            "running": True,
            "outfile_size": 0,
            "errfile_size": errfile.stat().st_size,
            "returncode": None,
            "session_id": "ses_owned",
        }
        args = mock.Mock(run_dir=str(self.run_dir), label=None, json=True, max_idle=60)
        with (
            mock.patch.object(delegate_jobs, "delegate_status", return_value=status),
            mock.patch.object(delegate_jobs, "resolve_session_path", return_value=None),
            mock.patch.object(delegate_jobs.time, "time", return_value=1010),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(delegate_jobs.command_activity(args), 0)

        row = json.loads(output.getvalue())[0]
        self.assertEqual(row["activity_source"], "outfile")
        self.assertEqual(row["last_activity_path"], str(outfile))
        self.assertEqual(row["last_activity_age_s"], 10)
        self.assertTrue(row["healthy"])

        text_args = mock.Mock(run_dir=str(self.run_dir), label=None, json=False, max_idle=60)
        with (
            mock.patch.object(delegate_jobs, "delegate_status", return_value=status),
            mock.patch.object(delegate_jobs, "resolve_session_path", return_value=None),
            mock.patch.object(delegate_jobs.time, "time", return_value=1010),
            contextlib.redirect_stdout(io.StringIO()) as text_output,
        ):
            self.assertEqual(delegate_jobs.command_activity(text_args), 0)
        self.assertIn(f"helper_activity={outfile}", text_output.getvalue())

    def test_helper_activity_uses_newer_captured_stderr(self):
        outfile = self.run_dir / "delegate-out.txt"
        errfile = self.run_dir / "delegate-err.txt"
        outfile.write_text("", encoding="utf-8")
        errfile.write_text("streaming progress", encoding="utf-8")
        os.utime(outfile, (1000, 1000))
        os.utime(errfile, (1005, 1005))

        activity = delegate_jobs.helper_activity(
            {"outfile": str(outfile), "errfile": str(errfile)},
            1010,
        )

        self.assertEqual(activity["activity_source"], "errfile")
        self.assertEqual(activity["last_activity_path"], str(errfile))
        self.assertEqual(activity["last_activity_age_s"], 5)

    def test_command_activity_reads_opencode_store_with_captured_session_id(self):
        manifest = delegate_jobs.ensure_manifest(self.run_dir)
        database = self.root / "opencode.db"
        updated_ms = int(delegate_jobs.time.time() * 1000)
        make_opencode_store(
            database,
            "ses_owned",
            updated_ms,
            [("msg_1", "assistant", updated_ms, "text", json.dumps({"type": "text"}))],
        )
        label = "01-opencode-activity"
        entry = {
            "label": label,
            "tool": "opencode",
            "pid": 9001,
            "session_id": "ses_owned",
            "status_file": str(self.run_dir / f"{label}-status.json"),
            "outfile": str(self.run_dir / f"{label}-out.txt"),
            "errfile": str(self.run_dir / f"{label}-err.txt"),
            "command": ["opencode"],
        }
        manifest["delegates"][label] = entry
        delegate_jobs.save_manifest(self.run_dir, manifest)
        status = {
            "label": label,
            "pid": 9001,
            "tool": "opencode",
            "state": "running",
            "running": True,
            "outfile_size": 0,
            "errfile_size": 0,
            "returncode": None,
            "session_id": "ses_owned",
        }
        args = mock.Mock(run_dir=str(self.run_dir), label=None, json=True, max_idle=60)
        with (
            mock.patch.object(delegate_jobs, "delegate_status", return_value=status),
            mock.patch.object(delegate_jobs, "resolve_session_path", return_value=database),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(delegate_jobs.command_activity(args), 0)

        row = json.loads(output.getvalue())[0]
        self.assertEqual(row["activity_source"], "session_store")
        self.assertEqual(row["session_id"], "ses_owned")
        self.assertTrue(row["healthy"])

    def test_rejected_launch_writes_feedback_and_starts_nothing(self):
        self.request["role"] = "reviewer"
        policy_path = self.repo / "delegate-policy.json"
        request_path = self.repo / "delegate-request.json"
        policy_path.write_text(json.dumps(self.policy), encoding="utf-8")
        request_path.write_text(json.dumps(self.request), encoding="utf-8")
        delegate_jobs.ensure_manifest(self.run_dir)
        args = mock.Mock(run_dir=str(self.run_dir), policy=str(policy_path), request=str(request_path))
        with (
            mock.patch.dict(os.environ, {delegate_jobs.ARTIFACT_ROOT_ENV: str(self.artifact_root)}),
            mock.patch.object(delegate_jobs, "start_tracked_delegate") as start,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(delegate_jobs.command_launch(args), 2)
        start.assert_not_called()
        feedback = json.loads((self.run_dir / f"{self.request['label']}-request-feedback.json").read_text())
        self.assertEqual(feedback["issues"][0]["code"], "unknown-field")

    def test_required_skill_bundle_includes_transitive_markdown_references(self):
        bundle = delegate_contract.compile_skill_bundle("orchestrator")
        self.assertIn("# Deterministic Delegate Contract", bundle)
        self.assertIn("delegate_jobs.py launch", bundle)

    def test_delegate_status_dead_wrapper_without_status_payload_is_failed(self):
        entry = {
            "label": "01-opencode-check",
            "pid": 999999,
            "tool": "opencode",
            "status_file": str(self.run_dir / "01-opencode-check-status.json"),
            "outfile": str(self.run_dir / "01-opencode-check.out"),
            "errfile": str(self.run_dir / "01-opencode-check.err"),
            "started_at": "2026-01-01T00:00:00Z",
            "command": ["opencode"],
        }

        with mock.patch.object(delegate_jobs, "process_running", return_value=False):
            status = delegate_jobs.delegate_status(entry)

        self.assertFalse(status["running"])
        self.assertEqual(status["state"], "failed")

    def test_command_wait_exits_nonzero_for_dead_wrapper_without_status_payload(self):
        entry = {
            "label": "01-opencode-check",
            "pid": 999999,
            "tool": "opencode",
            "status_file": str(self.run_dir / "01-opencode-check-status.json"),
            "outfile": str(self.run_dir / "01-opencode-check.out"),
            "errfile": str(self.run_dir / "01-opencode-check.err"),
            "started_at": "2026-01-01T00:00:00Z",
            "command": ["opencode"],
        }
        manifest = delegate_jobs.ensure_manifest(self.run_dir)
        manifest["delegates"][entry["label"]] = entry
        delegate_jobs.save_manifest(self.run_dir, manifest)
        args = mock.Mock(run_dir=str(self.run_dir), label=None, timeout=None, interval=0, json=False)

        with (
            mock.patch.object(delegate_jobs, "process_running", return_value=False),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            # A wrapper that died before writing *-status.json must not report
            # exit 0 ("success") from wait: PM's evidence gate still rejects
            # such a slice, so a 0 here would mislead any caller trusting the
            # helper's exit code instead of the gate.
            self.assertEqual(delegate_jobs.command_wait(args), 1)

    def _contract_entry(self, label: str, *, expected_output: str, out_text: str, err_text: str = "") -> dict:
        status_file = self.run_dir / f"{label}-status.json"
        outfile = self.run_dir / f"{label}-out.txt"
        errfile = self.run_dir / f"{label}-err.txt"
        request_path = self.run_dir / f"{label}-request.json"
        delegate_jobs.write_json(status_file, {"label": label, "state": "completed", "returncode": 0})
        outfile.write_text(out_text)
        errfile.write_text(err_text)
        delegate_jobs.write_json(request_path, dict(self.request, label=label, expected_output=expected_output))
        return {
            "label": label,
            "pid": 999999,
            "tool": "opencode",
            "status_file": str(status_file),
            "outfile": str(outfile),
            "errfile": str(errfile),
            "started_at": "2026-08-10T00:00:00Z",
            "command": ["opencode"],
            "launch_contract": {"request_artifact": str(request_path)},
        }

    def test_delegate_status_downgrades_completed_to_incomplete_when_contract_unmet(self):
        entry = self._contract_entry(
            "01-opencode-review",
            expected_output="SECTION: VERDICT\n<pass|fail>",
            out_text="Investigating the repository...\n",
        )
        with mock.patch.object(delegate_jobs, "process_running", return_value=False):
            status = delegate_jobs.delegate_status(entry)
        self.assertEqual(status["state"], "incomplete")
        self.assertFalse(status["contract_met"])

    def test_delegate_status_stays_completed_when_contract_satisfied(self):
        entry = self._contract_entry(
            "02-opencode-review",
            expected_output="SECTION: VERDICT\n<pass|fail>",
            out_text="SECTION: VERDICT\npass\n",
        )
        with mock.patch.object(delegate_jobs, "process_running", return_value=False):
            status = delegate_jobs.delegate_status(entry)
        self.assertEqual(status["state"], "completed")
        self.assertTrue(status["contract_met"])

    def test_delegate_status_contract_met_is_none_without_declared_section_contract(self):
        entry = self._contract_entry(
            "03-opencode-review",
            expected_output="RESULT: pass or RESULT: blocked.",
            out_text="No SECTION markers here, just prose.\n",
        )
        with mock.patch.object(delegate_jobs, "process_running", return_value=False):
            status = delegate_jobs.delegate_status(entry)
        self.assertEqual(status["state"], "completed")
        self.assertIsNone(status["contract_met"])
        self.assertIsNone(status["failure_class"])

    def test_delegate_status_without_a_section_contract_is_incomplete_when_nothing_was_reported(self):
        entry = self._contract_entry(
            "04-opencode-review",
            expected_output="RESULT: pass or RESULT: blocked.",
            out_text=" \n",
            err_text="\n",
        )
        with mock.patch.object(delegate_jobs, "process_running", return_value=False):
            status = delegate_jobs.delegate_status(entry)
        self.assertEqual(status["state"], "incomplete")
        self.assertIsNone(status["contract_met"])
        self.assertIsNone(status["failure_class"])

    def test_delegate_status_without_a_section_contract_fails_a_harness_limit_or_login_notice(self):
        cases = (
            ("limit", "You've hit your usage limit. Upgrade to Pro or try again in 3 hours.\n", ""),
            # The notice reaches stderr only: the primary output falls back to it.
            ("auth", "", "Error: not logged in. Run `opencode auth login` first.\n"),
        )
        for index, (expected, out_text, err_text) in enumerate(cases):
            with self.subTest(expected=expected):
                entry = self._contract_entry(
                    f"0{5 + index}-opencode-review",
                    expected_output="RESULT: pass or RESULT: blocked.",
                    out_text=out_text,
                    err_text=err_text,
                )
                with mock.patch.object(delegate_jobs, "process_running", return_value=False):
                    status = delegate_jobs.delegate_status(entry)
                self.assertEqual(status["state"], "failed")
                self.assertEqual(status["failure_class"], expected)

    def test_an_unmet_section_contract_still_names_a_harness_limit(self):
        entry = self._contract_entry(
            "07-opencode-review", expected_output="SECTION: FINDINGS.", out_text="You've hit your usage limit.\n"
        )
        with mock.patch.object(delegate_jobs, "process_running", return_value=False):
            status = delegate_jobs.delegate_status(entry)
        self.assertEqual((status["state"], status["failure_class"]), ("incomplete", "limit"))

    def test_delegate_status_never_reads_a_long_report_about_logins_as_a_harness_failure(self):
        report = "RESULT: pass\n" + "The login handler rejects an expired OAuth token with a 401. " * 30
        entry = self._contract_entry(
            "07-opencode-review", expected_output="RESULT: pass or RESULT: blocked.", out_text=report
        )
        with mock.patch.object(delegate_jobs, "process_running", return_value=False):
            status = delegate_jobs.delegate_status(entry)
        self.assertEqual(status["state"], "completed")
        self.assertIsNone(status["failure_class"])

    def test_harness_phrase_tables_match_the_pm_review_copy_textually(self):
        """The limit and auth tables are a declared copy of pm_lib/review.py's
        (neither skill may import the other); this keeps the copy honest."""

        def tables(path: Path) -> dict[str, str]:
            source = path.read_text(encoding="utf-8")
            found = {}
            for node in ast.parse(source).body:
                if isinstance(node, ast.Assign) and len(node.targets) == 1:
                    name = getattr(node.targets[0], "id", None)
                    if name in {"_LIMIT_PATTERNS", "_AUTH_PATTERNS"}:
                        found[name] = ast.get_source_segment(source, node)
            return found

        skills = SCRIPT_DIR.parents[1]
        review = tables(skills / "project-manager" / "scripts" / "pm_lib" / "review.py")
        self.assertEqual(set(review), {"_LIMIT_PATTERNS", "_AUTH_PATTERNS"})
        self.assertEqual(tables(SCRIPT_DIR / "delegate_jobs.py"), review)

    def test_delegate_status_survives_unreadable_and_malformed_request_artifacts(self):
        cases = (
            {"launch_contract": {"request_artifact": str(self.run_dir / "missing-request.json")}},
            {"launch_contract": {"request_artifact": str(self.run_dir)}},  # a directory, not a file
            {"launch_contract": "01-opencode-request.json"},  # wrongly-shaped launch_contract
            {"launch_contract": {"request_artifact": {}}},  # request_artifact not path-like
        )
        malformed_json_path = self.run_dir / "malformed-request.json"
        malformed_json_path.write_text("{not valid json")
        cases = cases + ({"launch_contract": {"request_artifact": str(malformed_json_path)}},)
        for launch_contract in cases:
            with self.subTest(launch_contract=launch_contract):
                label = "07-opencode-review"
                status_file = self.run_dir / f"{label}-status.json"
                outfile = self.run_dir / f"{label}-out.txt"
                errfile = self.run_dir / f"{label}-err.txt"
                delegate_jobs.write_json(status_file, {"label": label, "state": "completed", "returncode": 0})
                outfile.write_text("Investigating the repository...\n")
                errfile.write_text("")
                entry = {
                    "label": label,
                    "pid": 999999,
                    "tool": "opencode",
                    "status_file": str(status_file),
                    "outfile": str(outfile),
                    "errfile": str(errfile),
                    "started_at": "2026-08-10T00:00:00Z",
                    "command": ["opencode"],
                    **launch_contract,
                }
                with mock.patch.object(delegate_jobs, "process_running", return_value=False):
                    status = delegate_jobs.delegate_status(entry)
                self.assertEqual(status["state"], "completed")
                self.assertIsNone(status["contract_met"])

    def test_command_wait_fails_on_incomplete_state(self):
        entry = self._contract_entry(
            "04-opencode-review",
            expected_output="SECTION: VERDICT\n<pass|fail>",
            out_text="Investigating the repository...\n",
        )
        manifest = delegate_jobs.ensure_manifest(self.run_dir)
        manifest["delegates"][entry["label"]] = entry
        delegate_jobs.save_manifest(self.run_dir, manifest)
        args = mock.Mock(run_dir=str(self.run_dir), label=None, timeout=None, interval=0, json=False)
        with (
            mock.patch.object(delegate_jobs, "process_running", return_value=False),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(delegate_jobs.command_wait(args), 1)

    def test_extract_best_result_falls_through_to_errfile_when_contract_unmet(self):
        entry = self._contract_entry(
            "05-opencode-review",
            expected_output="SECTION: VERDICT\n<pass|fail>",
            out_text="Investigating the repository...\n",
            err_text="SECTION: VERDICT\nfail\n",
        )
        result = delegate_jobs.extract_best_result(entry)
        self.assertEqual(result["source"], "errfile_sections")
        self.assertIn("SECTION: VERDICT", result["text"])

    def test_output_cut_inside_a_character_is_still_read(self):
        entry = self._contract_entry("07-opencode-review", expected_output="A short answer.", out_text="")
        Path(entry["outfile"]).write_bytes("A partial report: \u00e9".encode()[:-1])
        with mock.patch.object(delegate_jobs, "process_running", return_value=False):
            status = delegate_jobs.delegate_status(entry)

        self.assertEqual(status["state"], "completed")
        self.assertEqual(delegate_jobs.extract_best_result(entry)["text"], "A partial report: \ufffd")

    def test_continuation_accepts_incomplete_terminal_parent(self):
        entry = self._contract_entry(
            "06-opencode-review",
            expected_output="SECTION: VERDICT\n<pass|fail>",
            out_text="Investigating the repository...\n",
        )
        entry["session_id"] = "12345678-1234-1234-1234-123456789abc"
        entry["command"] = ["opencode", "run", "the parent's prompt"]
        make_opencode_store(self.root / "opencode.db", entry["session_id"], 0, prompt="the parent's prompt")
        manifest = delegate_jobs.ensure_manifest(self.run_dir)
        manifest["delegates"][entry["label"]] = entry
        delegate_jobs.save_manifest(self.run_dir, manifest)
        request = dict(self.request, label=f"{entry['label']}-r1", parent_label=entry["label"])
        with mock.patch.object(delegate_jobs, "process_running", return_value=False):
            # Prove the parent actually derives to "incomplete" before relying on
            # it: otherwise reverting the terminal-set change alongside the
            # state-derivation change would leave the parent "completed" and
            # this test would pass without exercising the terminal-set fix.
            self.assertEqual(delegate_jobs.delegate_status(entry)["state"], "incomplete")
            contract = delegate_contract.validate_contract(self.policy, request, self.run_dir)
            continuation = delegate_jobs.resolve_continuation_parent(self.run_dir, contract)
        self.assertEqual(continuation["parent_label"], entry["label"])

    def test_force_cancel_does_not_signal_reused_child_pid(self):
        status_file = self.run_dir / "01-opencode-check-status.json"
        status_file.write_text(
            json.dumps(
                {
                    "label": "01-opencode-check",
                    "state": "running",
                    "child_pid": 4242,
                    "child_identity": "original-start original-command",
                }
            ),
            encoding="utf-8",
        )
        entry = {
            "label": "01-opencode-check",
            "pid": 3131,
            "status_file": str(status_file),
        }

        with (
            mock.patch.object(delegate_jobs, "process_identity", return_value="reused-start unrelated-command"),
            mock.patch.object(delegate_jobs, "tracked_wrapper_running", return_value=False),
            mock.patch.object(delegate_jobs.os, "killpg") as killpg,
        ):
            delegate_jobs.force_cancel_entry(entry)

        killpg.assert_not_called()

    def test_force_cancel_surfaces_permission_failure_without_claiming_cancelled(self):
        status_file = self.run_dir / "01-opencode-permission-status.json"
        status_file.write_text(
            json.dumps(
                {
                    "label": "01-opencode-permission",
                    "state": "running",
                    "child_pid": 4242,
                    "child_identity": "original-start",
                }
            ),
            encoding="utf-8",
        )
        entry = {"label": "01-opencode-permission", "pid": 3131, "status_file": str(status_file)}

        with (
            mock.patch.object(delegate_jobs, "process_identity", return_value="original-start"),
            mock.patch.object(delegate_jobs.os, "getpgid", return_value=4242),
            mock.patch.object(delegate_jobs.os, "killpg", side_effect=PermissionError("denied")),
        ):
            with self.assertRaises(PermissionError):
                delegate_jobs.force_cancel_entry(entry)

        status = json.loads(status_file.read_text(encoding="utf-8"))
        self.assertEqual(status["state"], "running")

    def test_cancel_terminates_identity_verified_orphan_child(self):
        delegate_jobs.ensure_manifest(self.run_dir)
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            start_new_session=True,
        )
        try:
            status_file = self.run_dir / "01-opencode-orphan-child.status.json"
            outfile = self.run_dir / "01-opencode-orphan-child.stdout.log"
            errfile = self.run_dir / "01-opencode-orphan-child.stderr.log"
            delegate_jobs.write_json(
                status_file,
                {
                    "label": "01-opencode-orphan-child",
                    "state": "running",
                    "child_pid": child.pid,
                    "child_identity": delegate_jobs.process_identity(child.pid),
                },
            )
            manifest = delegate_jobs.load_manifest(self.run_dir)
            manifest["delegates"]["01-opencode-orphan-child"] = {
                "label": "01-opencode-orphan-child",
                "pid": 99999999,
                "status_file": str(status_file),
                "outfile": str(outfile),
                "errfile": str(errfile),
            }
            delegate_jobs.save_manifest(self.run_dir, manifest)
            args = mock.Mock(run_dir=str(self.run_dir), label=None, timeout=2.0, interval=0.05, json=True)

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(delegate_jobs.command_cancel(args), 0)

            child.wait(timeout=5)
            self.assertEqual(child.returncode, -signal.SIGTERM)
            status = json.loads(status_file.read_text(encoding="utf-8"))
            self.assertEqual(status["state"], "cancelled")
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait(timeout=5)

    def test_cancel_kills_a_group_member_that_ignores_sigterm(self):
        # The member reports ready only once SIGTERM is ignored; its leader takes the default and dies.
        member = (
            "import os, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
            "open(sys.argv[1] + '.part', 'w').write(str(os.getpid())); os.rename(sys.argv[1] + '.part', sys.argv[1]);"
            "time.sleep(60)"
        )
        leader = (
            "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]]);"
            "time.sleep(60)"
        )

        def alive(pid):
            ps = subprocess.run(["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True)
            return bool(ps.stdout.strip()) and not ps.stdout.strip().startswith("Z")

        for index, wrapper_dead in enumerate((False, True), start=1):
            with self.subTest(wrapper_dead=wrapper_dead):
                label = f"0{index}-opencode-group"
                ready = self.run_dir / f"{label}-ready"
                launched = delegate_jobs.start_tracked_delegate(
                    self.run_dir, label, [sys.executable, "-c", leader, member, str(ready)], cwd=self.repo
                )
                pid = None
                try:
                    deadline = time.monotonic() + 30
                    while not ready.exists() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    pid = int(ready.read_text())
                    if wrapper_dead:
                        os.kill(launched["pid"], signal.SIGKILL)
                        os.waitpid(launched["pid"], 0)
                    args = mock.Mock(run_dir=str(self.run_dir), label=label, timeout=10.0, interval=0.05, json=True)

                    with contextlib.redirect_stdout(io.StringIO()):
                        self.assertEqual(delegate_jobs.command_cancel(args), 0)

                    deadline = time.monotonic() + 10
                    while alive(pid) and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertFalse(alive(pid), "the member that ignores SIGTERM outlived the cancel")
                finally:
                    if pid is not None and alive(pid):
                        os.kill(pid, signal.SIGKILL)

    def test_cancel_fails_when_a_group_member_survives(self):
        entry = {"label": "01-opencode-stuck", "pid": 99999999, "status_file": str(self.run_dir / "s.json")}
        manifest = delegate_jobs.ensure_manifest(self.run_dir)
        manifest["delegates"][entry["label"]] = {**entry, "outfile": "o", "errfile": "e"}
        delegate_jobs.save_manifest(self.run_dir, manifest)
        args = mock.Mock(run_dir=str(self.run_dir), label=None, timeout=1.0, interval=0.05, json=True)
        with (
            mock.patch.object(delegate_jobs, "tracked_child_running", side_effect=[True, False]),
            mock.patch.object(delegate_jobs, "tracked_child_group", return_value=(99999998, "then")),
            mock.patch.object(delegate_jobs, "signal_tracked_child"),
            mock.patch.object(delegate_jobs, "kill_leftover_group", return_value=False),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(delegate_jobs.DelegateJobsError, "still has a live member"):
                delegate_jobs.command_cancel(args)

    def test_cancel_attempts_remaining_delegates_after_one_permission_failure(self):
        delegate_jobs.ensure_manifest(self.run_dir)
        manifest = delegate_jobs.load_manifest(self.run_dir)
        for index in (1, 2):
            label = f"0{index}-opencode-check"
            status_file = self.run_dir / f"{label}-status.json"
            outfile = self.run_dir / f"{label}-out.txt"
            errfile = self.run_dir / f"{label}-err.txt"
            outfile.write_text("", encoding="utf-8")
            errfile.write_text("", encoding="utf-8")
            delegate_jobs.write_json(status_file, {"label": label, "state": "running"})
            manifest["delegates"][label] = {
                "label": label,
                "pid": 9000 + index,
                "status_file": str(status_file),
                "outfile": str(outfile),
                "errfile": str(errfile),
            }
        delegate_jobs.save_manifest(self.run_dir, manifest)

        def signal_child(entry, requested_signal):
            # Another delegate is launched into the run while this cancel waits: it is left alone.
            late = {**entry, "label": "03-opencode-late"}
            manifest["delegates"][late["label"]] = late
            delegate_jobs.save_manifest(self.run_dir, manifest)
            return True

        def force(entry):
            if entry["label"].startswith("01-"):
                raise PermissionError("denied")
            delegate_jobs.mark_cancelled_entry(entry, forced=True, returncode=-signal.SIGKILL)

        args = mock.Mock(run_dir=str(self.run_dir), label=None, timeout=0.0, interval=0.01, json=True)
        with (
            mock.patch.object(delegate_jobs, "tracked_wrapper_running", return_value=False),
            mock.patch.object(delegate_jobs, "tracked_child_running", return_value=True),
            mock.patch.object(delegate_jobs, "signal_tracked_child", side_effect=signal_child),
            mock.patch.object(delegate_jobs, "force_cancel_entry", side_effect=force) as force_cancel,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with self.assertRaisesRegex(delegate_jobs.DelegateJobsError, "01-opencode-check"):
                delegate_jobs.command_cancel(args)

        self.assertEqual(
            [call.args[0]["label"] for call in force_cancel.call_args_list],
            ["01-opencode-check", "02-opencode-check"],
        )
        second_status = json.loads((self.run_dir / "02-opencode-check-status.json").read_text(encoding="utf-8"))
        self.assertEqual(second_status["state"], "cancelled")


if __name__ == "__main__":
    unittest.main()
