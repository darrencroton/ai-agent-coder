"""Protected behaviours: harness launch-command composition and model inventory.

The five profiles' base commands and override flags are observed operational
data pinned verbatim; the composing code is independent of them. Two
fail-closed rules run through the module: an effort request against a harness
whose interactive command has no effort mechanism raises rather than being
dropped, and an opencode model inventory that cannot be read, or that lacks
the requested model or variant, raises rather than allowing a silent
substitution.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sys

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from pm_lib import PmError
from pm_lib import profiles


class TestHarnessProfileTable(unittest.TestCase):
    def test_exactly_five_supported_harnesses(self) -> None:
        expected = ("codex", "claude", "copilot", "opencode", "qwen")
        self.assertEqual(profiles.SUPPORTED_HARNESSES, expected)
        self.assertEqual(set(profiles.HARNESS_PROFILES), set(expected))


class TestComposeCommandBaseCommands(unittest.TestCase):
    BASE_COMMANDS = {
        "codex": "codex --no-alt-screen --dangerously-bypass-approvals-and-sandbox",
        "claude": "claude --permission-mode bypassPermissions",
        "copilot": "copilot --allow-all --autopilot",
        "opencode": "opencode --standalone --auto",
        "qwen": "qwen --yolo",
    }

    def test_base_commands(self) -> None:
        for harness, expected in self.BASE_COMMANDS.items():
            with self.subTest(harness=harness):
                self.assertEqual(profiles.compose_command(harness), expected)

    def test_every_supported_harness_is_pinned(self) -> None:
        self.assertEqual(set(self.BASE_COMMANDS), set(profiles.SUPPORTED_HARNESSES))


class TestComposeCommandOverrides(unittest.TestCase):
    def test_codex_model_and_effort(self) -> None:
        composed = profiles.compose_command("codex", model="o3", effort="high")
        # shlex.join shell-quotes the -c value because it contains embedded
        # double quotes; the underlying token is still model_reasoning_effort="high".
        self.assertEqual(
            composed,
            "codex --no-alt-screen --dangerously-bypass-approvals-and-sandbox "
            "-m o3 -c 'model_reasoning_effort=\"high\"'",
        )
        self.assertIn('model_reasoning_effort="high"', composed)

    def test_claude_model_and_effort(self) -> None:
        composed = profiles.compose_command("claude", model="sonnet", effort="medium")
        self.assertEqual(composed, "claude --permission-mode bypassPermissions --model sonnet --effort medium")

    def test_copilot_model_and_effort(self) -> None:
        composed = profiles.compose_command("copilot", model="gpt-5", effort="low")
        self.assertEqual(composed, "copilot --allow-all --autopilot --model gpt-5 --effort low")

    def test_opencode_model_and_effort_are_inline_config(self) -> None:
        # The TUI has no model flag: the model, with effort as its #variant,
        # is OPENCODE_CONFIG_CONTENT, set by a leading shell assignment.
        composed = profiles.compose_command("opencode", model="local/qwen3.6", effort="high")
        self.assertEqual(
            composed, """OPENCODE_CONFIG_CONTENT='{"model": "local/qwen3.6#high"}' opencode --standalone --auto"""
        )
        argv = shlex.split(composed)
        self.assertEqual(argv[0], 'OPENCODE_CONFIG_CONTENT={"model": "local/qwen3.6#high"}')
        self.assertEqual(profiles.command_executable(argv), "opencode")

    def test_opencode_effort_fails_closed(self) -> None:
        with self.assertRaises(PmError) as ctx:
            profiles.compose_command("opencode", effort="high")
        self.assertIn("opencode", str(ctx.exception))

    def test_qwen_model_only(self) -> None:
        self.assertEqual(profiles.compose_command("qwen", model="qwen/qwen3.6"), "qwen --yolo -m qwen/qwen3.6")

    def test_qwen_effort_fails_closed(self) -> None:
        with self.assertRaises(PmError) as ctx:
            profiles.compose_command("qwen", effort="high")
        self.assertIn("qwen", str(ctx.exception))


class TestComposeCommandClaudeSpecific(unittest.TestCase):
    def test_session_id_flag(self) -> None:
        composed = profiles.compose_command("claude", session_id="11111111-1111-1111-1111-111111111111")
        self.assertEqual(
            composed, "claude --permission-mode bypassPermissions --session-id 11111111-1111-1111-1111-111111111111"
        )

    def test_session_id_is_a_noop_for_other_harnesses(self) -> None:
        composed = profiles.compose_command("codex", session_id="11111111-1111-1111-1111-111111111111")
        self.assertEqual(composed, "codex --no-alt-screen --dangerously-bypass-approvals-and-sandbox")


class TestComposeCommandUnknownHarness(unittest.TestCase):
    def test_unknown_harness_fails_closed_naming_supported_harnesses(self) -> None:
        with self.assertRaises(PmError) as ctx:
            profiles.compose_command("gemini")
        message = str(ctx.exception)
        for name in ("codex", "claude", "copilot", "opencode", "qwen"):
            self.assertIn(name, message)


class TestQueryModelIdentityNoInventory(unittest.TestCase):
    def test_codex_claude_copilot_qwen_have_no_inventory_contract(self) -> None:
        for harness in ("codex", "claude", "copilot", "qwen"):
            with self.subTest(harness=harness):
                self.assertIsNone(profiles.query_model_identity(harness, "some-model"))

    def test_unknown_harness_fails_closed(self) -> None:
        with self.assertRaises(PmError):
            profiles.query_model_identity("gemini", "some-model")


class TestQueryModelIdentityOpencode(unittest.TestCase):
    def _mock_result(self, returncode: int, stdout: str = "", stderr: str = "") -> mock.Mock:
        result = mock.Mock()
        result.returncode = returncode
        result.stdout = stdout
        result.stderr = stderr
        return result

    @staticmethod
    def _listing(*entries: dict) -> str:
        """`opencode api model.list` output, reduced to the fields read."""
        return json.dumps({"location": {"directory": "/repo"}, "data": list(entries)})

    @staticmethod
    def _entry(model: str, name: str, variants: tuple[str, ...] = ()) -> dict:
        provider, _, model_id = model.partition("/")
        return {"providerID": provider, "id": model_id, "name": name, "variants": [{"id": v} for v in variants]}

    SERVER = "http://127.0.0.1:4096"

    def setUp(self) -> None:
        # An absent model is re-queried for this long; the tests need no wait.
        for patcher in (
            mock.patch.object(profiles, "OPENCODE_INVENTORY_WAIT_SECONDS", 0.0),
            # The private server is exercised by TestOpencodeInventoryServer.
            mock.patch.object(profiles, "_opencode_inventory_server", self._fake_server),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    @contextlib.contextmanager
    def _fake_server(self):
        yield self.SERVER, {"OPENCODE_PASSWORD": "pw"}

    def test_found_with_display_name(self) -> None:
        stdout = self._listing(self._entry("local/qwen3.6-35b", "Qwen 3.6 35B Instruct"))
        with mock.patch.object(profiles.subprocess, "run", return_value=self._mock_result(0, stdout)) as run:
            identity = profiles.query_model_identity("opencode", "local/qwen3.6-35b")
        self.assertEqual(run.call_args.kwargs["env"], {"OPENCODE_PASSWORD": "pw"})
        self.assertEqual(identity["requested"], "local/qwen3.6-35b")
        self.assertEqual(identity["resolved_id"], "local/qwen3.6-35b")
        self.assertEqual(identity["display_name"], "Qwen 3.6 35B Instruct")
        expected = [
            "opencode",
            "api",
            "--server",
            self.SERVER,
            "model.list",
            "--param",
            f"location[directory]={os.getcwd()}",
        ]
        self.assertEqual(run.call_args[0][0], expected)
        self.assertEqual(identity["inventory_command"], shlex.join(expected))

    def test_model_id_is_everything_after_the_provider(self) -> None:
        stdout = self._listing(self._entry("openrouter/anthropic/claude-x", "Claude X"))
        with mock.patch.object(profiles.subprocess, "run", return_value=self._mock_result(0, stdout)):
            identity = profiles.query_model_identity("opencode", "openrouter/anthropic/claude-x")
        self.assertEqual(identity["display_name"], "Claude X")

    def test_a_model_the_service_is_still_loading_is_found_on_a_later_query(self) -> None:
        """The service loads a directory's providers asynchronously: a first
        query can list none of them, or all but one."""
        results = [
            self._mock_result(0, self._listing()),
            self._mock_result(0, self._listing(self._entry("local/m", "M"))),
        ]
        with (
            mock.patch.object(profiles, "OPENCODE_INVENTORY_WAIT_SECONDS", 5.0),
            mock.patch.object(profiles.time, "sleep"),
            mock.patch.object(profiles.subprocess, "run", side_effect=results) as run,
        ):
            identity = profiles.query_model_identity("opencode", "local/m")
        self.assertEqual(identity["display_name"], "M")
        self.assertEqual(run.call_count, 2)

    def test_missing_model_fails_closed(self) -> None:
        stdout = self._listing(self._entry("local/other-model", "Other"))
        with mock.patch.object(profiles.subprocess, "run", return_value=self._mock_result(0, stdout)):
            with self.assertRaises(PmError) as ctx:
                profiles.query_model_identity("opencode", "local/qwen3.6-35b")
        self.assertIn("qwen3.6-35b", str(ctx.exception))

    def test_query_failure_fails_closed(self) -> None:
        with mock.patch.object(profiles.subprocess, "run", return_value=self._mock_result(1, "", "no such provider")):
            with self.assertRaises(PmError) as ctx:
                profiles.query_model_identity("opencode", "local/qwen3.6-35b")
        self.assertIn("no such provider", str(ctx.exception))

    def test_malformed_json_fails_closed(self) -> None:
        with mock.patch.object(profiles.subprocess, "run", return_value=self._mock_result(0, "not valid json")):
            with self.assertRaises(PmError):
                profiles.query_model_identity("opencode", "local/qwen3.6-35b")

    def test_empty_display_name_fails_closed(self) -> None:
        stdout = self._listing(self._entry("local/qwen3.6-35b", "  "))
        with mock.patch.object(profiles.subprocess, "run", return_value=self._mock_result(0, stdout)):
            with self.assertRaises(PmError):
                profiles.query_model_identity("opencode", "local/qwen3.6-35b")

    def test_variants_are_exposed(self) -> None:
        stdout = self._listing(self._entry("local/m", "M", ("max", "high")))
        with mock.patch.object(profiles.subprocess, "run", return_value=self._mock_result(0, stdout)):
            identity = profiles.query_model_identity("opencode", "local/m")
        self.assertEqual(identity["variants"], ("high", "max"))

    def test_variants_empty_when_model_declares_none(self) -> None:
        stdout = self._listing(self._entry("local/m", "M"))
        with mock.patch.object(profiles.subprocess, "run", return_value=self._mock_result(0, stdout)):
            identity = profiles.query_model_identity("opencode", "local/m")
        self.assertEqual(identity["variants"], ())

    @property
    def _WITH_VARIANTS(self) -> str:
        return self._listing(self._entry("local/m", "M", ("high", "max")))

    @property
    def _NO_VARIANTS(self) -> str:
        return self._listing(self._entry("local/tiny", "Tiny"))

    def test_resolve_opencode_variant_accepts_declared_variant(self) -> None:
        with mock.patch.object(profiles.subprocess, "run", return_value=self._mock_result(0, self._WITH_VARIANTS)):
            resolved = profiles.resolve_opencode_variant("local/m", "max", explicit=True)
        self.assertEqual(resolved, "max")

    def test_resolve_opencode_variant_rejects_undeclared_variant(self) -> None:
        with mock.patch.object(profiles.subprocess, "run", return_value=self._mock_result(0, self._WITH_VARIANTS)):
            with self.assertRaises(PmError) as ctx:
                profiles.resolve_opencode_variant("local/m", "xhigh", explicit=True)
        self.assertIn("does not offer variant", str(ctx.exception))

    def test_resolve_opencode_variant_requires_explicit_model(self) -> None:
        with self.assertRaises(PmError) as ctx:
            profiles.resolve_opencode_variant(None, "max", explicit=True)
        self.assertIn("explicit", str(ctx.exception))

    def test_resolve_opencode_variant_inherited_default_on_a_zero_variant_model(self) -> None:
        # Most local models declare no variants at all -- an inherited
        # run-level effort resolves to the model's sole behaviour rather
        # than failing closed.
        with mock.patch.object(profiles.subprocess, "run", return_value=self._mock_result(0, self._NO_VARIANTS)):
            resolved = profiles.resolve_opencode_variant("local/tiny", "high", explicit=False)
        self.assertIsNone(resolved)

    def test_resolve_opencode_variant_explicit_request_on_a_zero_variant_model_fails_closed(self) -> None:
        with mock.patch.object(profiles.subprocess, "run", return_value=self._mock_result(0, self._NO_VARIANTS)):
            with self.assertRaises(PmError) as ctx:
                profiles.resolve_opencode_variant("local/tiny", "high", explicit=True)
        self.assertIn("declares no effort variants", str(ctx.exception))


class TestOpencodeInventoryServer(unittest.TestCase):
    """The private server the inventory is read from: started with a password
    and without the PM run token, its URL read from its output, and gone once
    the block ends (it exits when its stdin closes)."""

    def test_starts_privately_and_stops(self) -> None:
        with tempfile.TemporaryDirectory() as bin_dir:
            stub = Path(bin_dir) / "opencode"
            # Like `opencode serve --stdio`: announce the URL, run until stdin closes.
            stub.write_text(
                '#!/bin/sh\nenv > "$(dirname "$0")/env.txt"\necho $$ > "$(dirname "$0")/pid.txt"\n'
                'echo \'{"url":"http://127.0.0.1:4096"}\'\nexec cat > /dev/null\n'
            )
            stub.chmod(0o755)
            path = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"
            with mock.patch.dict(os.environ, {"PATH": path, "PM_RUN_TOKEN": "secret"}):
                with profiles._opencode_inventory_server() as (url, env):
                    self.assertEqual(url, "http://127.0.0.1:4096")
                    self.assertTrue(env["OPENCODE_PASSWORD"])
            server_env = (Path(bin_dir) / "env.txt").read_text()
            pid = int((Path(bin_dir) / "pid.txt").read_text())
        self.assertIn("OPENCODE_PASSWORD=", server_env)
        self.assertNotIn("PM_RUN_TOKEN", server_env)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


class TestLaunchCommand(unittest.TestCase):
    def test_override_is_returned_verbatim_without_an_inventory_query(self) -> None:
        with mock.patch.object(profiles, "query_model_identity") as query:
            result = profiles.launch_command("opencode", override="my-harness --flag", model="local/m", effort=None)
        self.assertEqual(result, ("my-harness --flag", None))
        query.assert_not_called()

    def test_claude_command_carries_a_fresh_session_id(self) -> None:
        first, display = profiles.launch_command("claude", override=None, model="opus", effort="high")
        second, _ = profiles.launch_command("claude", override=None, model="opus", effort="high")
        self.assertIsNone(display)
        self.assertIn("--session-id", first)
        self.assertNotEqual(first, second)

    def test_opencode_with_a_model_returns_the_inventory_display_name(self) -> None:
        identity = {"display_name": "Qwen 3.6 35B"}
        with mock.patch.object(profiles, "query_model_identity", return_value=identity) as query:
            command, display = profiles.launch_command("opencode", override=None, model="local/m", effort=None)
        query.assert_called_once_with("opencode", "local/m")
        self.assertEqual(command, profiles.compose_command("opencode", model="local/m"))
        self.assertEqual(display, "Qwen 3.6 35B")

    def test_opencode_seat_effort_must_be_a_variant_the_model_offers(self) -> None:
        identity = {"display_name": "M", "variants": ("high", "max")}
        with mock.patch.object(profiles, "query_model_identity", return_value=identity):
            command, _ = profiles.launch_command("opencode", override=None, model="local/m", effort="max")
            self.assertIn("local/m#max", command)
            with self.assertRaises(PmError) as ctx:
                profiles.launch_command("opencode", override=None, model="local/m", effort="xhigh")
        self.assertIn("does not offer variant", str(ctx.exception))

    def test_other_harnesses_have_no_display_name_and_no_session_id(self) -> None:
        with mock.patch.object(profiles, "query_model_identity") as query:
            command, display = profiles.launch_command("codex", override=None, model="gpt-x", effort=None)
            no_model = profiles.launch_command("opencode", override=None, model=None, effort=None)
        query.assert_not_called()
        self.assertEqual(command, profiles.compose_command("codex", model="gpt-x"))
        self.assertIsNone(display)
        self.assertEqual(no_model, (profiles.compose_command("opencode"), None))


class TestSandboxedVariants(unittest.TestCase):
    """Inside an `srt` sandbox a harness cannot start a sandbox of its own,
    so the Codex and Claude profiles append their sandboxed arguments; every
    other harness, and every unsandboxed command, is unchanged."""

    CLAUDE_SANDBOX_OFF = ["--settings", '{"sandbox":{"enabled":false}}']

    def test_codex_sandboxed_ends_with_no_daemon(self) -> None:
        plain = profiles.compose_command("codex", model="o3", effort="high")
        sandboxed = profiles.compose_command("codex", model="o3", effort="high", sandboxed=True)
        self.assertTrue(sandboxed.endswith(" --no-daemon"), sandboxed)
        self.assertEqual(sandboxed, plain + " --no-daemon")

    def test_claude_sandboxed_carries_the_settings_pair(self) -> None:
        session = "11111111-1111-1111-1111-111111111111"
        plain = profiles.compose_command("claude", model="opus", session_id=session)
        sandboxed = profiles.compose_command("claude", model="opus", session_id=session, sandboxed=True)
        self.assertEqual(shlex.split(sandboxed), shlex.split(plain) + self.CLAUDE_SANDBOX_OFF)

    def test_other_harnesses_and_unsandboxed_commands_are_unchanged(self) -> None:
        for harness in profiles.SUPPORTED_HARNESSES:
            with self.subTest(harness=harness):
                self.assertEqual(
                    profiles.compose_command(harness, sandboxed=False),
                    TestComposeCommandBaseCommands.BASE_COMMANDS[harness],
                )
        for harness in ("copilot", "opencode", "qwen"):
            with self.subTest(harness=harness, sandboxed=True):
                self.assertEqual(profiles.compose_command(harness, sandboxed=True), profiles.compose_command(harness))

    def test_launch_command_threads_the_flag(self) -> None:
        codex, _ = profiles.launch_command("codex", override=None, model="gpt-x", effort=None, sandboxed=True)
        self.assertEqual(codex, profiles.compose_command("codex", model="gpt-x", sandboxed=True))
        claude, _ = profiles.launch_command("claude", override=None, model=None, effort=None, sandboxed=True)
        self.assertEqual(shlex.split(claude)[-2:], self.CLAUDE_SANDBOX_OFF)
        unsandboxed, _ = profiles.launch_command("codex", override=None, model="gpt-x", effort=None)
        self.assertEqual(unsandboxed, profiles.compose_command("codex", model="gpt-x"))

    def test_an_override_is_never_edited(self) -> None:
        command, _ = profiles.launch_command(
            "codex", override="my-harness --flag", model=None, effort=None, sandboxed=True
        )
        self.assertEqual(command, "my-harness --flag")


class TestParseReviewerTools(unittest.TestCase):
    def test_comma_separated_lowercased_stripped(self) -> None:
        self.assertEqual(profiles.parse_reviewer_tools(" Copilot , CODEX ,claude"), ("copilot", "codex", "claude"))

    def test_none_and_empty_return_empty_tuple(self) -> None:
        self.assertEqual(profiles.parse_reviewer_tools(None), ())
        self.assertEqual(profiles.parse_reviewer_tools(""), ())

    def test_blank_entries_dropped(self) -> None:
        self.assertEqual(profiles.parse_reviewer_tools("codex,, ,claude"), ("codex", "claude"))


if __name__ == "__main__":
    unittest.main()
