"""`campaign-preflight`: the mechanical half of a campaign's reconcile."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from pm_test_helpers import PmTestCase, minimal_base_policy, write_base_policy

from pm_lib import PmError
from pm_lib import preflight
from pm_lib import sandbox

TEMPLATE = Path(__file__).resolve().parent.parent / "references" / "dossier-template.md"
CAMPAIGN_MODE = Path(__file__).resolve().parent.parent / "references" / "campaign-mode.md"
POLICY = json.dumps({"schema": 1, "protected_paths": ["instruments"]}) + "\n"


# Stated literally, not read from the module under test: the two settings the ref-packing check must require.
REF_PACKING_KEYS = ("gc.packRefs", "maintenance.pack-refs.enabled")


def _sha(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


class PreflightTestCase(PmTestCase):
    """A product repository with a committed policy file and an integration
    branch, a dossier repository with a brief that pins both, and a setup
    script that creates one git-ignored file."""

    def setUp(self) -> None:
        super().setUp()
        (self.repo / ".gitignore").write_text("scaffold\n", encoding="utf-8")
        (self.repo / "campaign-policy.json").write_text(POLICY, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "policy and ignore")
        self.base = self._git("rev-parse", "HEAD").stdout.strip()
        self._git("branch", "integration/t", self.base)
        self.parent = self.repo.parent / "worktrees"
        self.parent.mkdir()
        self.results = self.repo.parent / "results"
        self.results.mkdir()
        self.ledger = self.repo.parent / "ledger"
        self.ledger.mkdir()
        self.dossier = self.repo.parent / "dossier"
        self.dossier.mkdir()
        self.setup = "ln -s README.md scaffold\n"
        (self.dossier / "setup.sh").write_text(self.setup, encoding="utf-8")
        self.write_brief()
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.dossier)], check=True)
        subprocess.run(["git", "-C", str(self.dossier), "config", "core.excludesFile", os.devnull], check=True)
        self._commit_dossier()

    def write_brief(
        self, *, policy_sha: str | None = None, setup_sha: str | None = None, extra: str = "", output_line: bool = True
    ) -> None:
        policy_sha = policy_sha or _sha(POLICY)
        setup_sha = setup_sha or _sha(self.setup)
        exclusions = "" if "## Exclusions" in extra else "## Exclusions\n- none\n"
        (self.dossier / "brief.md").write_text(
            f"# Brief: t\n\n{exclusions}## Pinned references\n"
            f"- Campaign base: `main` at `{self.base}`.\n"
            "## Allowed paths\n"
            f"- Node worktree parent: `{self.parent}`.\n"
            f"- Results root: `{self.results}`.\n"
            f"- Ledger directory: `{self.ledger}`\n"
            f"- Protected-paths policy file: `campaign-policy.json`, SHA-256 `{policy_sha}`.\n"
            + ("- Git-ignored output directories: none\n" if output_line else "")
            + f"## Worktree setup\n- `setup.sh` in this dossier, SHA-256 `{setup_sha}`.\n"
            f"## Budgets\n- max_parallel: 1{extra}\n",
            encoding="utf-8",
        )

    def _commit_dossier(self) -> None:
        subprocess.run(["git", "-C", str(self.dossier), "add", "-A"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.dossier),
                "-c",
                "user.email=t@example.invalid",
                "-c",
                "user.name=t",
                "commit",
                "-q",
                "-m",
                "brief",
            ],
            check=True,
        )

    def preflight(self, *extra: str, explicit: bool = True) -> tuple[int, str, str]:
        """Run the command with tmux stubbed present, so the machine's tmux
        does not decide a test about the brief. `explicit` False leaves the
        paths out, for a test that passes `--launcher`."""
        argv = ["campaign-preflight"]
        if explicit:
            argv += [
                "--dossier",
                str(self.dossier),
                "--repo",
                str(self.repo),
                "--integration-branch",
                "integration/t",
            ]
        real_which = preflight.shutil.which
        with mock.patch.object(
            preflight.shutil, "which", side_effect=lambda n: "/usr/bin/tmux" if n == "tmux" else real_which(n)
        ):
            return self.run_cli(argv + list(extra))

    def failures(self, out: str) -> list[str]:
        return [line[6:] for line in out.splitlines() if line.startswith("FAIL  ")]


class TestPreflight(PreflightTestCase):
    def test_a_sound_campaign_passes_with_the_cm_files_mid_edit_and_the_trial_leaves_no_worktree(self) -> None:
        checkout = self.repo.parent / "integration"
        self._git("worktree", "add", "-q", str(checkout), "integration/t")
        (self.dossier / "work.md").write_text("## Now\n- mid-edit, uncommitted\n", encoding="utf-8")
        digest = hashlib.sha256((self.dossier / "brief.md").read_bytes()).hexdigest()
        with mock.patch.dict(os.environ, {"VIRTUAL_ENV": "/somewhere/venv"}):
            code, out, err = self.preflight("--digest", digest, "--worktree", str(checkout))
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.failures(out), [])
        self.assertIn("brief.md matches the owner's digest", out)
        self.assertIn(f"integration checkout {checkout} is on integration/t at its head", out)
        self.assertIn("setup.sh runs in a fresh worktree and leaves it clean", out)
        self.assertIn("note  trust: a harness that asks per linked worktree", out)
        self.assertIn("the CM adds those entries only under the permission its launcher gives or has it ask for", out)
        self.assertNotIn("asks the owner once", out)
        self.assertIn("note  VIRTUAL_ENV=/somewhere/venv is set and every seat inherits it", out)
        self.assertEqual(self._git("worktree", "list", "--porcelain").stdout.count("worktree "), 2)
        self.assertNotIn("scaffold", self._git("status", "--short").stdout)

    def test_the_dossier_must_ignore_only_its_own_gitignore_and_the_owner_gets_a_todo(self) -> None:
        name = "dossier ignores no file through a global excludes file"
        command = f"git -C {self.dossier.resolve()} config core.excludesFile {os.devnull}"
        self.assertIn(f"ok    {name}\n", self.preflight()[1])
        subprocess.run(["git", "-C", str(self.dossier), "config", "--unset", "core.excludesFile"], check=True)
        code, out, err = self.preflight()
        self.assertEqual(code, 1, out + err)
        self.assertIn(name, self.failures(out))
        self.assertIn(f"-> {command}", out)
        code, out, err = self.preflight("--owner")
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"todo  {name}\n      -> --commit: {command}", out)

    def test_the_templates_own_brief_fails_the_placeholder_check(self) -> None:
        text = TEMPLATE.read_text(encoding="utf-8")
        block = re.search(r"## `brief.md`\n\n```md\n(.*?)```", text, re.S).group(1)
        found = preflight.placeholders(block)
        self.assertIn("<campaign id>", found)
        self.assertIn("<spend limit>", found)
        self.assertEqual(preflight.placeholders("branches `campaign/<id>/<node>` only"), [])
        self.assertEqual(preflight.placeholders("- Campaign-wide: 12 nodes; `<SPEND_LIMIT>`."), ["<SPEND_LIMIT>"])

    def test_each_pin_mismatch_is_its_own_failure_and_an_unverified_script_is_never_run(self) -> None:
        self.write_brief(policy_sha="0" * 64, setup_sha="1" * 64, extra="\n- Spend: <SPEND_LIMIT>")
        self._commit_dossier()
        code, out, err = self.preflight("--digest", "f" * 64)
        self.assertEqual(code, 1, out + err)
        failed = self.failures(out)
        self.assertIn("brief.md has no placeholders", failed)
        self.assertIn("brief.md matches the owner's digest", failed)
        self.assertIn("policy file at the integration head matches its pin", failed)
        self.assertIn("setup.sh matches its pin", failed)
        self.assertIn("<SPEND_LIMIT>", out)
        self.assertNotIn("setup.sh runs in a fresh worktree", out)
        self.assertEqual(len(failed), 4, failed)

    def test_a_digest_mismatch_alone_skips_the_setup_trial(self) -> None:
        code, out, err = self.preflight("--digest", "f" * 64)
        self.assertEqual(code, 1, out + err)
        self.assertEqual(self.failures(out), ["brief.md matches the owner's digest", "setup.sh trial"])
        self.assertIn("skipped", out)

    def test_an_edited_brief_and_an_absent_worktree_parent_fail_and_no_digest_is_a_note(self) -> None:
        (self.dossier / "brief.md").write_text((self.dossier / "brief.md").read_text() + "\nedited\n", encoding="utf-8")
        os.rmdir(self.parent)
        code, out, err = self.preflight()
        self.assertEqual(code, 1, out + err)
        failed = self.failures(out)
        self.assertIn("brief.md is committed and unchanged", failed)
        self.assertTrue(any(f.startswith("node worktree parent") for f in failed), failed)
        self.assertIn("note  brief digest", out)

    def test_a_brief_with_no_setup_script_passes_and_a_historical_pin_is_not_read(self) -> None:
        brief = (self.dossier / "brief.md").read_text(encoding="utf-8")
        brief = brief.replace(f"- `setup.sh` in this dossier, SHA-256 `{_sha(self.setup)}`.", "- none")
        brief = brief.replace(
            "- Protected-paths policy file:",
            f"- Previous protected-paths policy file: `old.json`, SHA-256 `{'2' * 64}`.\n- Protected-paths policy file:",
        )
        (self.dossier / "brief.md").write_text(brief, encoding="utf-8")
        (self.dossier / "setup.sh").unlink()
        self._commit_dossier()
        code, out, err = self.preflight()
        self.assertEqual(code, 0, out + err)
        self.assertIn("ok    Worktree setup: none", out)
        self.assertIn("ok    policy file at the integration head matches its pin", out)
        self.assertIn("no owner digest was compared", out)

    def test_a_setup_script_that_dirties_the_worktree_fails_with_its_log_and_the_trial_is_removed(self) -> None:
        self.setup = "echo stray > stray.txt\necho scaffolding noise >&2\n"  # exits 0; the dirty tree is the failure
        (self.dossier / "setup.sh").write_text(self.setup, encoding="utf-8")
        self.write_brief()
        self._commit_dossier()
        code, out, err = self.preflight()
        self.assertEqual(code, 1, out + err)
        self.assertIn("setup.sh runs in a fresh worktree and leaves it clean", self.failures(out))
        self.assertIn("stray.txt", out)
        self.assertIn("scaffolding noise", out, "the log tail survives the trial's removal")
        self.assertEqual(self._git("worktree", "list", "--porcelain").stdout.count("worktree "), 1)
        # A script launch-child would refuse is refused here too, before any trial.
        (self.dossier / "setup.sh").write_bytes(b"echo a\0b\n")
        self.write_brief(setup_sha=hashlib.sha256(b"echo a\0b\n").hexdigest())
        self._commit_dossier()
        self.assertIn("setup.sh is a script launch-child takes", self.failures(self.preflight()[1]))

    def test_a_handoff_tracked_at_the_head_a_branch_off_the_base_and_a_missing_setup_section_fail(self) -> None:
        (self.repo / "HANDOFF.md").write_text("# h\n", encoding="utf-8")
        self._git("add", "HANDOFF.md")
        self._git("commit", "-q", "-m", "track handoff")
        self._git("branch", "-f", "integration/t", "HEAD")  # the head tracks HANDOFF.md and is not on the pinned base
        self._git("checkout", "-q", "--detach", "HEAD~1")
        self._git("commit", "-q", "--allow-empty", "-m", "another base")
        self.base = self._git("rev-parse", "HEAD").stdout.strip()
        self.write_brief()
        brief = (self.dossier / "brief.md").read_text(encoding="utf-8").replace("## Worktree setup", "## Scaffolding")
        (self.dossier / "brief.md").write_text(brief, encoding="utf-8")
        self._commit_dossier()
        code, out, err = self.preflight("--worktree", str(self.repo.parent / "absent"))
        self.assertEqual(code, 1, out + err)
        failed = self.failures(out)
        self.assertIn("integration head does not track HANDOFF.md", failed)
        self.assertIn("integration head descends from the base", failed)
        self.assertIn("brief has a Worktree setup section", failed)
        self.assertTrue(any(f.startswith("integration checkout") for f in failed), failed)

    def test_product_exclusions_are_counted_a_path_absent_at_the_head_is_a_note_and_a_bad_one_fails(self) -> None:
        code, out, err = self.preflight()
        self.assertIn("ok    exclusions: none\n", out)
        self.write_brief(
            extra="\n## Exclusions\n- product: `campaign-policy.json`\n- product: docs/dev/\n- ~/Obsidian\n"
        )
        self._commit_dossier()
        with mock.patch.object(sandbox.platform, "system", return_value="Darwin"):  # where the deny exists
            code, out, err = self.preflight()
        self.assertEqual(code, 0, out + err)
        self.assertIn("ok    exclusions: 2 product path(s)\n", out)
        notes = [line for line in out.splitlines() if line.startswith("note  exclusions:")]
        # One glob note per path, and the absent-path note for docs/dev.
        self.assertEqual(len(notes), 3, out)
        self.assertIn("denies /**/campaign-policy.json", notes[0])
        self.assertIn("product path docs/dev is not in the integration head's tree", notes[2])
        self.assertIn("ok    output directories: none\n", out)
        for extra in ("", "\n## Elsewhere\n- Git-ignored output directories: output/\n"):
            with self.subTest(extra=extra):
                self.write_brief(output_line=False, extra=extra)
                self._commit_dossier()
                code, out, err = self.preflight()
                self.assertEqual(code, 1, out + err)
                self.assertIn("brief names its git-ignored output directories", self.failures(out))
        self.write_brief(extra="\n## Exclusions\n- product: /abs/docs/dev\n")
        self._commit_dossier()
        code, out, err = self.preflight()
        self.assertEqual(code, 1, out + err)
        # The trial cannot apply exclusions it cannot read, so it is skipped too.
        self.assertEqual(self.failures(out), ["setup.sh trial", "brief's Exclusions product: lines name product paths"])
        self.assertIn("'- product: /abs/docs/dev' is absolute", out)

    def test_exclusions_without_product_paths_and_a_brief_that_cannot_be_read_whole(self) -> None:
        self.write_brief(extra="\n## Exclusions\n- ~/Obsidian\n")
        self._commit_dossier()
        code, out, err = self.preflight()
        self.assertIn(
            "ok    exclusions: 0 product paths; the section's text reaches the seats as a prompt rule only\n", out
        )
        self.write_brief(extra="\n## Exclusions\n1. product: docs/dev\n")
        self._commit_dossier()
        code, out, err = self.preflight()
        self.assertEqual(code, 1, out + err)
        self.assertIn("brief's Exclusions product: lines name product paths", self.failures(out))
        with (self.dossier / "brief.md").open("ab") as brief:
            brief.write(b"\xff\n")
        self._commit_dossier()
        code, out, err = self.preflight()
        self.assertNotEqual(code, 0, out + err)
        self.assertIn(f"brief could not be read: {(self.dossier / 'brief.md').resolve()}", err)

    def test_inside_an_outer_sandbox_exclusions_need_worktree_config_set_outside(self) -> None:
        """Inside a sandbox the repository's config is read-only, so the sparse checkout cannot set it."""
        brief = (self.dossier / "brief.md").read_text(encoding="utf-8")
        brief = brief.replace(f"- `setup.sh` in this dossier, SHA-256 `{_sha(self.setup)}`.", "- none")
        brief = brief.replace("## Exclusions\n- none\n", "## Exclusions\n- product: secret\n")
        (self.dossier / "brief.md").write_text(brief, encoding="utf-8")
        (self.dossier / "setup.sh").unlink()
        self._commit_dossier()
        name = f"extensions.worktreeConfig is on in {self.repo.resolve()}"
        code, out, err = self.preflight()
        self.assertEqual(code, 0, out + err)
        self.assertNotIn(name, out)  # outside, launch-child's sparse checkout sets it
        with mock.patch.dict(os.environ, {"SANDBOX_RUNTIME": "1"}):
            code, out, err = self.preflight()
            self.assertEqual(code, 1, out + err)
            self.assertEqual(self.failures(out), [name])
            self.assertIn("config extensions.worktreeConfig true` outside the sandbox", out)
            self._git("config", "extensions.worktreeConfig", "true")
            code, out, err = self.preflight()
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"ok    {name}\n", out)

    def test_the_trial_applies_the_exclusions_and_fails_a_setup_that_recreates_one(self) -> None:
        (self.repo / "secret").mkdir()
        (self.repo / "secret" / "x.txt").write_text("owner notes\n", encoding="utf-8")
        self._git("add", "secret")
        self._git("commit", "-q", "-m", "owner's notes")
        self._git("branch", "-f", "integration/t", "HEAD")
        exclusions = "\n## Exclusions\n- product: secret\n"
        self.write_brief(extra=exclusions)
        self._commit_dossier()
        code, out, err = self.preflight()
        self.assertEqual(code, 0, out + err)
        # An identical copy: `mkdir` succeeds only if the sparse checkout removed
        # `secret/`, and `git status` stays clean, so only the path check fails it.
        self.setup = "mkdir secret\nprintf 'owner notes\\n' > secret/x.txt\n"
        (self.dossier / "setup.sh").write_text(self.setup, encoding="utf-8")
        self.write_brief(extra=exclusions)
        self._commit_dossier()
        code, out, err = self.preflight()
        self.assertEqual(code, 1, out + err)
        self.assertEqual(self.failures(out), ["setup.sh runs in a fresh worktree and leaves it clean"])
        self.assertIn("the brief excludes secret, but the worktree holds it after setup", out)
        self.assertEqual(self._git("worktree", "list", "--porcelain").stdout.count("worktree "), 1)

    def test_the_command_takes_no_run_or_token(self) -> None:
        import argparse

        from pm_lib import cli

        subparsers = next(a for a in cli.build_parser()._actions if isinstance(a, argparse._SubParsersAction))
        flags = {o for a in subparsers.choices["campaign-preflight"]._actions for o in a.option_strings}
        self.assertFalse(flags & {"--run", "--token"}, flags)


class TestBriefSandboxPin(unittest.TestCase):
    """`sandbox.brief_sandbox_pin` and `sandbox.find_brief`, which launch-child and preflight share."""

    PIN = "a" * 64

    def test_no_section_and_none_are_no_pin_and_a_pinned_policy_returns_its_digest(self) -> None:
        self.assertIsNone(sandbox.brief_sandbox_pin("# Brief\n\n## Worktree setup\n- none\n"))
        self.assertIsNone(sandbox.brief_sandbox_pin("## Sandbox\n- none\n\n## Budgets\n- sandbox.json: later\n"))
        pinned = f"## Sandbox\n- `sandbox.json` in this dossier, SHA-256 `{self.PIN}`.\n## Budgets\n"
        self.assertEqual(sandbox.brief_sandbox_pin(pinned), self.PIN)

    def test_a_policy_named_without_a_pin_or_a_section_naming_neither_is_refused(self) -> None:
        for section, fragment in (
            ("- `sandbox.json` in this dossier.", "without its pin"),
            ("- `sandbox.json`, SHA-256 `ABC`.", "without its pin"),
            ("- to be decided", "names neither"),
        ):
            with self.subTest(section=section), self.assertRaises(PmError) as raised:
                sandbox.brief_sandbox_pin(f"## Sandbox\n{section}\n")
            self.assertIn(fragment, str(raised.exception))

    def test_none_is_no_pin_only_as_the_whole_section(self) -> None:
        for section in ("- none", "none", "* NONE", "  1. None  ", "\n\n+ none\n\n"):
            with self.subTest(section=section):
                self.assertIsNone(sandbox.brief_sandbox_pin(f"## Sandbox\n{section}\n## Budgets\n"))
        # `none` among other words is neither reading; the error says which failed.
        for section in ("- none of the drafted policies is final", "- none\n- maybe a policy later", "- none."):
            with self.subTest(section=section), self.assertRaises(PmError) as raised:
                sandbox.brief_sandbox_pin(f"## Sandbox\n{section}\n")
            message = str(raised.exception)
            self.assertIn("names neither sandbox.json nor none", message)
            self.assertIn("read as a pin, it does not name sandbox.json", message)
            self.assertIn("read as no pin, it holds more than `none` alone", message)
        # A section naming sandbox.json is read as a pin, `none` beside it or not.
        with self.assertRaises(PmError) as raised:
            sandbox.brief_sandbox_pin("## Sandbox\n- none (`sandbox.json` not used yet)\n")
        self.assertIn("without its pin: read as a pin, it carries no SHA-256", str(raised.exception))

    def test_find_brief_is_the_dossier_root_s_brief(self) -> None:
        """The brief is `brief.md` at the launcher's git toplevel: a nearer one
        is ignored, a launcher outside any repository has none, one symlinked
        in from elsewhere is refused, and so is one whose dossier git cannot
        read (a broken configuration is not "no repository")."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(os.path.realpath(directory.name))
        dossier = root / "dossier"
        launcher = dossier / "nodes" / "n1" / "launcher.md"
        launcher.parent.mkdir(parents=True)
        launcher.write_text("# Launcher\n", encoding="utf-8")
        self.assertIsNone(sandbox.find_brief(launcher))  # no repository yet
        subprocess.run(["git", "init", "-q", str(dossier)], check=True)
        self.assertIsNone(sandbox.find_brief(launcher))  # a repository without a brief
        (dossier / "brief.md").write_text("# Brief\n", encoding="utf-8")
        self.assertEqual(sandbox.find_brief(launcher), dossier / "brief.md")
        (dossier / "nodes" / "brief.md").write_text("# Nearer\n", encoding="utf-8")
        self.assertEqual(sandbox.find_brief(launcher), dossier / "brief.md")

        outside = root / "elsewhere" / "launcher.md"
        outside.parent.mkdir()
        outside.write_text("# Launcher\n", encoding="utf-8")
        linked = dossier / "nodes" / "n1" / "linked.md"
        linked.symlink_to(outside)
        with self.assertRaises(PmError) as raised:
            sandbox.find_brief(linked)
        self.assertIn(f"its real path {outside} lies in no git repository", str(raised.exception))

        (dossier / ".git" / "config").write_text("[core\n", encoding="utf-8")
        with self.assertRaises(PmError) as raised:
            sandbox.find_brief(launcher)
        self.assertIn(f"which repository {launcher.parent} lies in", str(raised.exception))
        self.assertIn("config", str(raised.exception))


class TestPreflightPins(PreflightTestCase):
    """Every `` `<file>` … SHA-256 `<digest>` `` line the dedicated checks do not
    read, and the toolkit commit pin."""

    def commit_head_file(self, name: str, text: str) -> None:
        """A product file committed on the integration branch only."""
        (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / name).write_text(text, encoding="utf-8")
        self._git("add", name)
        self._git("commit", "-q", "-m", f"add {name}")
        self._git("branch", "-f", "integration/t", "HEAD")
        self._git("reset", "-q", "--hard", self.base)

    def pin_line(self, name: str, text: str) -> str:
        return f"\n- Owner script: `{name}`, SHA-256 `{_sha(text)}`."

    def test_each_pin_is_checked_in_the_dossier_then_at_the_head_and_reported_ok(self) -> None:
        (self.dossier / "probe.sh").write_text("echo probe\n", encoding="utf-8")
        self.commit_head_file("tools/check.sh", "echo check\n")
        self.write_brief(
            extra=self.pin_line("probe.sh", "echo probe\n") + self.pin_line("tools/check.sh", "echo check\n")
        )
        self._commit_dossier()
        code, out, err = self.preflight()
        self.assertEqual(code, 0, out + err)
        self.assertIn("ok    pinned file probe.sh matches its pin (in the dossier)", out)
        self.assertIn("ok    pinned file tools/check.sh matches its pin (in the integration head)", out)
        self.assertEqual(
            out.count("pinned file"), 2, "the policy and setup pins keep their own checks, not a second one"
        )

    def test_a_pin_that_does_not_match_or_names_a_file_found_nowhere_fails_naming_it(self) -> None:
        (self.dossier / "probe.sh").write_text("echo changed\n", encoding="utf-8")
        self.write_brief(extra=self.pin_line("probe.sh", "echo probe\n") + self.pin_line("ghost.sh", "echo ghost\n"))
        self._commit_dossier()
        code, out, err = self.preflight()
        self.assertEqual(code, 1, out + err)
        self.assertEqual(
            self.failures(out),
            [
                "pinned file probe.sh matches its pin",
                "pinned file ghost.sh is in the dossier or at the integration head",
            ],
        )
        self.assertIn(_sha("echo changed\n"), out)

    def test_a_pin_naming_a_path_outside_the_dossier_is_not_read_from_there(self) -> None:
        (self.dossier.parent / "outside.sh").write_text("echo outside\n", encoding="utf-8")
        self.write_brief(extra=self.pin_line("../outside.sh", "echo outside\n"))
        self._commit_dossier()
        code, out, err = self.preflight()
        self.assertEqual(code, 1, out + err)
        self.assertEqual(self.failures(out), ["pinned file ../outside.sh is in the dossier or at the integration head"])

    def toolkit_line(self, commit: str) -> str:
        return f"\n- Campaign toolkit: `{self.repo}` at `{commit}`"

    def preflight_with_toolkit_at_repo(self) -> tuple[int, str, str]:
        with mock.patch.object(preflight.sandbox, "toolkit_root", return_value=self.repo):
            return self.preflight()

    def test_a_toolkit_commit_pin_must_equal_the_checkouts_head(self) -> None:
        head = self._git("rev-parse", "HEAD").stdout.strip()
        self.write_brief(extra=self.toolkit_line(head))
        self._commit_dossier()
        code, out, err = self.preflight_with_toolkit_at_repo()
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"ok    toolkit checkout HEAD is its pinned commit {head[:12]}", out)

        self.write_brief(extra=self.toolkit_line("a" * 40))
        self._commit_dossier()
        code, out, err = self.preflight_with_toolkit_at_repo()
        self.assertEqual(code, 1, out + err)
        self.assertEqual(self.failures(out), ["toolkit checkout is at its pinned commit"])
        self.assertIn(head[:12], out)

    def test_a_short_toolkit_commit_pin_fails_rather_than_reading_as_unpinned(self) -> None:
        head = self._git("rev-parse", "HEAD").stdout.strip()
        self.write_brief(extra=self.toolkit_line(head[:7]))
        self._commit_dossier()
        code, out, err = self.preflight_with_toolkit_at_repo()
        self.assertEqual(code, 1, out + err)
        self.assertEqual(self.failures(out), ["brief pins the campaign toolkit by its full commit"])

    def test_a_pin_inside_the_worktree_setup_section_is_checked_too(self) -> None:
        (self.dossier / "helper.sh").write_text("echo changed\n", encoding="utf-8")
        self.write_brief()
        brief = self.dossier / "brief.md"
        text = brief.read_text(encoding="utf-8")
        setup_line = next(line for line in text.splitlines() if "`setup.sh` in this dossier" in line)
        brief.write_text(
            text.replace(setup_line, setup_line + "\n" + self.pin_line("helper.sh", "echo helper\n").strip()),
            encoding="utf-8",
        )
        self._commit_dossier()
        code, out, err = self.preflight()
        self.assertEqual(code, 1, out + err)
        self.assertEqual(self.failures(out), ["pinned file helper.sh matches its pin"])

    def test_a_pin_sharing_setup_shs_digest_is_still_checked_by_its_own_line(self) -> None:
        (self.dossier / "helper.sh").write_text("echo changed\n", encoding="utf-8")
        self.write_brief(extra=self.pin_line("helper.sh", self.setup))  # pinned at setup.sh's digest
        self._commit_dossier()
        code, out, err = self.preflight()
        self.assertEqual(code, 1, out + err)
        self.assertEqual(self.failures(out), ["pinned file helper.sh matches its pin"])

    def test_a_brief_without_a_toolkit_line_gets_a_note_not_a_failure(self) -> None:
        code, out, err = self.preflight_with_toolkit_at_repo()
        self.assertEqual(code, 0, out + err)
        self.assertIn("note  brief does not pin the campaign toolkit", out)


class TestPreflightSandbox(PreflightTestCase):
    """The brief's `## Sandbox` section: `none`, or a pinned `sandbox.json`
    checked against its pin, `load_base_policy`, launch-child's own `srt`
    checks and platform, and `srt` on PATH. A fake `srt` first on PATH makes
    the version line machine-independent; `check_binaries` (which would look
    for the fake's package) and the platform pass by stand-in, as on a Mac
    with `srt` installed, unless a test says otherwise."""

    def setUp(self) -> None:
        super().setUp()
        fake_bin = self.repo.parent / "fake-bin"
        fake_bin.mkdir()
        srt = fake_bin / "srt"
        srt.write_text("#!/bin/sh\necho 0.0.81-test\n", encoding="utf-8")
        srt.chmod(0o755)
        for patcher in (
            mock.patch.dict(os.environ, {"PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"}),
            mock.patch.object(sandbox, "check_binaries"),
            mock.patch.object(sandbox.platform, "system", return_value="Darwin"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.policy = minimal_base_policy()
        for key in REF_PACKING_KEYS:  # the sound campaign; the ref-packing tests unset them
            self._git("config", key, "false")

    def pin_sandbox(self, *, policy: dict | None = None, sha: str | None = None, section: str | None = None) -> None:
        """Write `sandbox.json` when `policy` is given, add a `## Sandbox` section to the brief (`section`, or a
        pin of `sha` or the file's own digest), and commit the dossier."""
        path = self.dossier / "sandbox.json"
        if policy is not None:
            write_base_policy(path, policy)
        if section is None:
            digest = sha or hashlib.sha256(path.read_bytes()).hexdigest()
            section = f"- `sandbox.json` in this dossier, SHA-256 `{digest}`."
        brief = self.dossier / "brief.md"
        brief.write_text(brief.read_text(encoding="utf-8") + f"## Sandbox\n{section}\n", encoding="utf-8")
        self._commit_dossier()

    def run_preflight(self, *extra: str, srt_present: bool = True) -> tuple[int, str]:
        real_which = shutil.which

        def which(name: str, *args, **kwargs) -> str | None:
            if name == "tmux":
                return "/usr/bin/tmux"
            if name == "srt" and not srt_present:
                return None
            return real_which(name, *args, **kwargs)

        argv = ["campaign-preflight", "--dossier", str(self.dossier), "--repo", str(self.repo)]
        with mock.patch.object(preflight.shutil, "which", side_effect=which):
            code, out, err = self.run_cli(argv + ["--integration-branch", "integration/t", *extra])
        self.assertEqual(err, "")
        return code, out

    def assert_failed_with_instruction(self, out: str, name: str, fragment: str) -> None:
        lines = out.splitlines()
        self.assertIn(f"FAIL  {name}", lines, out)
        instruction = lines[lines.index(f"FAIL  {name}") + 1]
        self.assertTrue(instruction.startswith("      -> "), instruction)
        self.assertIn(fragment, instruction)

    def test_a_brief_without_a_sandbox_section_or_with_none_passes_with_sandbox_none(self) -> None:
        code, out = self.run_preflight()
        self.assertEqual(code, 0, out)
        self.assertIn("ok    sandbox: none\n", out)
        self.assertNotRegex(out, r"(?m)^(ok|FAIL) +srt")
        self.pin_sandbox(section="- none")
        code, out = self.run_preflight()
        self.assertEqual(code, 0, out)
        self.assertIn("ok    sandbox: none\n", out)
        self.assertNotRegex(out, r"(?m)^(ok|FAIL) +srt")

    def test_a_pinned_valid_policy_passes_and_each_warning_is_a_note(self) -> None:
        self.policy["enableWeakerNetworkIsolation"] = True
        self.pin_sandbox(policy=self.policy)
        code, out = self.run_preflight()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.failures(out), [])
        for line in (
            "ok    sandbox.json is committed and unchanged",
            "ok    sandbox.json matches its pin",
            "ok    sandbox.json is a valid sandbox policy",
            "ok    sandbox runtime: 0.0.81-test",
        ):
            self.assertIn(f"{line}\n", out)
        notes = [line for line in out.splitlines() if line.startswith("note  sandbox policy")]
        self.assertEqual(len(notes), 1, out)
        self.assertIn("enableWeakerNetworkIsolation", notes[0])
        # On Linux a shared ledger directory the sandbox denies must exist: a failure for the CM, an owner's todo
        # that only --commit carries out.
        absent = self.repo.parent / "inherited-ledger"
        with (
            mock.patch.object(sandbox, "_linux", return_value=True),
            mock.patch.dict(os.environ, {"PM_LEDGER_DIR": str(absent)}),
        ):
            name = f"shared ledger directory {os.path.realpath(absent)} exists and is writable"
            self.assertIn(name, self.failures(self.run_preflight()[1]))
            self.assertIn(f"todo  {name}\n", self.run_preflight("--owner")[1])
        self.assertFalse(absent.exists())

    def test_an_exclusion_hiding_the_toolkit_from_a_sandboxed_child_fails_where_the_deny_exists(self) -> None:
        brief = self.dossier / "brief.md"
        text = brief.read_text(encoding="utf-8")
        self.assertIn("## Exclusions\n- none\n", text)
        brief.write_text(text.replace("## Exclusions\n- none\n", "## Exclusions\n- product: scripts\n"), "utf-8")
        self.pin_sandbox(policy=self.policy)
        name = "brief's product exclusions leave a sandboxed child what it must read"
        out = self.run_preflight()[1]
        self.assert_failed_with_instruction(out, name, "name a more specific path")
        hidden = sandbox.toolkit_root() / "skills/project-manager/scripts/pm.py"
        self.assertIn(f"`product: scripts` hides {hidden}", out)
        with mock.patch.object(sandbox, "_linux", return_value=True):
            out = self.run_preflight()[1]
        self.assertIn(f"ok    {name}\n", out)
        self.assertIn("the sandbox on Linux adds no deny for product path scripts", out)

    def test_a_pinned_policy_missing_from_the_dossier_fails(self) -> None:
        self.pin_sandbox(sha="0" * 64)
        code, out = self.run_preflight()
        self.assertEqual(code, 1, out)
        self.assert_failed_with_instruction(out, "sandbox.json is in the dossier", "commit it beside brief.md")

    def test_a_policy_that_does_not_match_its_pin_fails_and_is_not_validated(self) -> None:
        self.pin_sandbox(policy=self.policy, sha="0" * 64)
        code, out = self.run_preflight()
        self.assertEqual(code, 1, out)
        self.assert_failed_with_instruction(out, "sandbox.json matches its pin", "question to the owner")
        self.assertNotIn("sandbox.json is a valid sandbox policy", out)

    def test_an_invalid_pinned_policy_fails_naming_the_reason(self) -> None:
        self.policy["allowAppleEvents"] = True
        self.pin_sandbox(policy=self.policy)
        code, out = self.run_preflight()
        self.assertEqual(code, 1, out)
        self.assert_failed_with_instruction(out, "sandbox.json is a valid sandbox policy", "allowAppleEvents")

    @unittest.skipIf(os.geteuid() == 0, "root reads a file whatever its mode")
    def test_an_unreadable_pinned_policy_fails_with_an_instruction_not_a_traceback(self) -> None:
        self.pin_sandbox(policy=self.policy)
        policy_file = self.dossier / "sandbox.json"
        policy_file.chmod(0)
        self.addCleanup(policy_file.chmod, 0o644)
        code, out = self.run_preflight()
        self.assertEqual(code, 1, out)
        self.assert_failed_with_instruction(out, "sandbox.json is readable", f"chmod u+r {policy_file.resolve()}")
        self.assertNotIn("sandbox.json matches its pin", out)
        self.assertNotIn("sandbox.json is a valid sandbox policy", out)

    def test_what_launch_child_refuses_of_a_valid_policy_fails_here_too(self) -> None:
        self.pin_sandbox(policy=self.policy)
        with (
            mock.patch.object(sandbox, "check_binaries", side_effect=PmError("stand-in: grant reaches srt")),
            mock.patch.object(sandbox, "runtime_missing", return_value=None),
            mock.patch.object(sandbox.platform, "system", return_value="Windows"),
        ):
            code, out = self.run_preflight()
        self.assertEqual(code, 1, out)
        self.assertIn("ok    sandbox.json is a valid sandbox policy\n", out)
        self.assert_failed_with_instruction(
            out, "sandbox.json passes launch-child's srt checks", "stand-in: grant reaches srt"
        )
        self.assert_failed_with_instruction(out, "sandboxing is supported on this host", "macOS and Linux only")

    def test_an_absent_sandbox_runtime_fails_when_a_policy_is_pinned(self) -> None:
        self.pin_sandbox(policy=self.policy)
        with mock.patch.object(sandbox, "srt_version", side_effect=PmError(sandbox.SRT_MISSING)):
            code, out = self.run_preflight(srt_present=False)
        self.assertEqual(code, 1, out)
        self.assert_failed_with_instruction(out, "sandbox runtime available", "srt is required")

    def test_ref_packing_must_be_off_when_a_policy_is_pinned(self) -> None:
        """A ref pack prunes the directory a sandboxed child's branch ref needs: either setting unset is a failure
        naming both commands, and the owner's todo sets both."""
        repo = self.repo.resolve()
        name = f"ref packing is off in {repo}"
        commands = "; ".join(f"git -C {repo} config {key} false" for key in REF_PACKING_KEYS)
        self.pin_sandbox(policy=self.policy)
        code, out = self.run_preflight()
        self.assertEqual(code, 0, out)
        self.assertIn(f"ok    {name}\n", out)

        for key in REF_PACKING_KEYS:
            self._git("config", "--unset", key)
            code, out = self.run_preflight()
            self.assertEqual(code, 1, out)
            self.assert_failed_with_instruction(out, name, commands)
            self._git("config", key, "false")

        for key in REF_PACKING_KEYS:
            self._git("config", "--unset", key)
        code, out = self.run_preflight("--owner")
        self.assertEqual(code, 0, out)
        self.assertIn(f"todo  {name}\n      -> --commit: {commands}", out)
        code, out = self.run_preflight("--owner", "--commit")
        self.assertEqual(code, 0, out)
        for key in REF_PACKING_KEYS:
            self.assertEqual(self._git("config", "--get", key).stdout.strip(), "false")
        self.assertIn(f"ok    {name}\n", self.run_preflight()[1])

    def test_ref_packing_is_not_checked_without_a_pinned_policy(self) -> None:
        for key in REF_PACKING_KEYS:
            self._git("config", "--unset", key)
        code, out = self.run_preflight()
        self.assertEqual(code, 0, out)
        self.assertNotIn("ref packing", out)

    def test_a_changed_policy_fails_the_owner_file_check_and_a_malformed_section_fails(self) -> None:
        self.pin_sandbox(policy=self.policy)
        (self.dossier / "sandbox.json").write_text("{}\n", encoding="utf-8")
        code, out = self.run_preflight()
        self.assertEqual(code, 1, out)
        self.assertIn("sandbox.json is committed and unchanged", self.failures(out))
        brief = self.dossier / "brief.md"
        unpinned = brief.read_text(encoding="utf-8").replace(
            "- `sandbox.json` in this dossier, SHA-256 `", "- `sandbox.json`, digest `"
        )
        brief.write_text(unpinned, encoding="utf-8")
        code, out = self.run_preflight()
        self.assertEqual(code, 1, out)
        self.assert_failed_with_instruction(
            out, "brief's Sandbox section names sandbox.json or none", "without its pin"
        )


class TestResultsRoot(PreflightTestCase):
    """The brief's `- Results root:` line: present, absolute, separate from the campaign's own directories, and a
    writable directory, which owner mode lets `--commit` create."""

    def with_results_line(self, line: str | None) -> None:
        self.write_brief()
        brief = self.dossier / "brief.md"
        old = f"- Results root: `{self.results}`.\n"
        text = brief.read_text(encoding="utf-8").replace(old, "" if line is None else f"- Results root: `{line}`.\n")
        brief.write_text(text, encoding="utf-8")
        self._commit_dossier()

    def test_a_missing_line_or_one_overlapping_the_campaigns_directories_fails(self) -> None:
        cases = {
            "missing": (None, "brief names the results root"),
            "inside the node worktree parent": (f"{self.parent}/results", "results root"),
            "holding the dossier": (str(self.repo.parent), "results root"),
            "relative": ("results", "results root"),
        }
        for label, (line, failure) in cases.items():
            with self.subTest(label):
                self.with_results_line(line)
                code, out, err = self.preflight()
                self.assertEqual(code, 1, out + err)
                self.assertTrue(any(f.startswith(failure) for f in self.failures(out)), out)
                self.with_results_line(str(self.results))
        self.assertEqual(self.preflight()[0], 0)

    def test_an_absent_directory_is_a_failure_and_with_owner_a_todo(self) -> None:
        self.results.rmdir()
        code, out, err = self.preflight()
        self.assertEqual(code, 1, out + err)
        self.assertIn(f"results root {self.results} exists and is writable", self.failures(out))
        code, out, err = self.preflight("--owner")
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"todo  results root {self.results} exists and is writable\n      -> --commit: mkdir -p", out)
        self.assertIn("ready: read brief.md once more as the contract", out)


class TestLedgerDirectoryAndBudgets(PreflightTestCase):
    """The brief's `- Ledger directory:` line is required, one absolute path in backticks, disjoint from the
    campaign's own directories and the shared ledgers, and a writable directory; the `- Plan-node budgets:` line
    must read."""

    def with_lines(self, *, ledger: str | None = None, budgets: str | None = None) -> None:
        self.write_brief()
        brief = self.dossier / "brief.md"
        text = brief.read_text(encoding="utf-8")
        if ledger is not None:
            text = text.replace(f"- Ledger directory: `{self.ledger}`\n", ledger)
        if budgets is not None:
            text = text.replace("- max_parallel: 1", f"- Plan-node budgets: {budgets}\n- max_parallel: 1")
        brief.write_text(text, encoding="utf-8")
        self._commit_dossier()

    def test_the_fixture_passes_and_a_brief_without_a_budgets_line_gets_a_note(self) -> None:
        code, out, err = self.preflight()
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"ledger directory {self.ledger} is separate from the campaign's own directories", out)
        self.assertIn("no `- Plan-node budgets:` line", out)

    def test_a_ledger_line_that_is_absent_malformed_overlapping_or_unmade_fails(self) -> None:
        shared = str(preflight.sandbox.shared_ledger_dirs()[-1])
        for label, line, failure in (
            ("absent", "", "brief names the ledger directory"),
            ("relative", "- Ledger directory: `ledger`\n", "brief's Ledger directory line"),
            ("a trailing full stop", f"- Ledger directory: `{self.ledger}`.\n", "brief's Ledger directory line"),
            ("inside the results root", f"- Ledger directory: `{self.results}/ledger`\n", "ledger directory"),
            ("holding the dossier", f"- Ledger directory: `{self.repo.parent}`\n", "ledger directory"),
            ("inside a shared ledger", f"- Ledger directory: `{shared}/campaign`\n", "ledger directory"),
        ):
            with self.subTest(label):
                self.with_lines(ledger=line)
                code, out, err = self.preflight()
                self.assertEqual(code, 1, out + err)
                self.assertTrue(any(f.startswith(failure) for f in self.failures(out)), out)
        self.with_lines(ledger=f"- Ledger directory: `{self.repo.parent / 'absent'}`\n")
        code, out, err = self.preflight("--owner")
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"todo  ledger directory {self.repo.parent / 'absent'} exists and is writable", out)

    def test_an_integration_branch_under_a_campaigns_node_branches_fails(self) -> None:
        code, out, err = self.run_cli(
            ["campaign-preflight", "--dossier", str(self.dossier), "--repo", str(self.repo)]
            + ["--integration-branch", "campaign/t/integration"]
        )
        self.assertEqual(code, 1, out + err)
        self.assertIn("integration branch campaign/t/integration is not under campaign/<id>/", self.failures(out))

    def test_a_budgets_line_that_is_not_a_name_and_a_number_per_entry_fails(self) -> None:
        self.with_lines(budgets="campaign 3; T1 many")
        code, out, err = self.preflight()
        self.assertEqual(code, 1, out + err)
        self.assertIn("the brief's Plan-node budgets line is readable", self.failures(out))


class TestRemoteHost(PreflightTestCase):
    """`--host` reads that host's node worktree parent, results root and ledger directory from the brief's Remote
    hosts section, and only those lines change."""

    def setUp(self) -> None:
        super().setUp()
        self.host_parent = self.repo.parent / "host-worktrees"
        self.host_results = self.repo.parent / "host-results"
        self.host_ledger = self.repo.parent / "host-ledger"
        self.write_brief(
            extra="\n## Remote hosts\n"
            f"- siteb node worktree parent: `{self.host_parent}`\n"
            f"- siteb results root: `{self.host_results}`\n"
            f"- siteb ledger directory: `{self.host_ledger}`\n"
        )
        self._commit_dossier()

    def test_the_hosts_directories_replace_the_cm_hosts(self) -> None:
        code, out, err = self.preflight("--host", "siteb")
        self.assertEqual(code, 1, out + err)
        self.assertIn(f"node worktree parent {self.host_parent} exists and is writable", self.failures(out))
        self.assertIn(f"results root {self.host_results} exists and is writable", self.failures(out))
        self.assertIn(f"ledger directory {self.host_ledger} exists and is writable", self.failures(out))
        for made in (self.host_parent, self.host_results, self.host_ledger):
            made.mkdir()
        for gone in (self.parent, self.results, self.ledger):
            gone.rmdir()
        self.assertEqual(self.preflight("--host", "siteb")[0], 0)
        code, out, err = self.preflight("--host", "other")
        self.assertEqual(code, 1, out + err)
        self.assertTrue(any(f.startswith("brief names host other's node worktree parent") for f in self.failures(out)))
        self.assertTrue(any(f.startswith("brief names host other's results root") for f in self.failures(out)))
        self.assertTrue(any(f.startswith("brief names host other's ledger directory") for f in self.failures(out)))

    def test_owner_launcher_and_a_bad_name_are_refused(self) -> None:
        cases = {
            "are the owner's steps": ("--host", "siteb", "--owner"),
            "is not a host name": ("--host", "n t"),
        }
        for refusal, argv in cases.items():
            with self.subTest(refusal):
                code, out, err = self.preflight(*argv)
                self.assertEqual(code, 2, out + err)
                self.assertIn(refusal, err)
        code, out, err = self.preflight(
            "--host", "siteb", "--launcher", str(self.dossier / "launcher.md"), explicit=False
        )
        self.assertEqual(code, 2, out + err)
        self.assertIn("--launcher holds the Campaign Manager's paths", err)


class OwnerSetupCase(PreflightTestCase):
    """A campaign as the owner has it before the first launch: the dossier's brief and setup script written but
    not a repository, no integration branch or checkout, no directories. `make_fresh` takes the fixture back to
    that state; the identity git commits under comes from the environment, as on a configured machine."""

    def setUp(self) -> None:
        super().setUp()
        identity = {
            f"GIT_{role}_{field}": "t@example.invalid" if field == "EMAIL" else "t"
            for role in ("AUTHOR", "COMMITTER")
            for field in ("NAME", "EMAIL")
        }
        patcher = mock.patch.dict(os.environ, identity)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.checkout = self.repo.parent / "integration"

    def make_fresh(self) -> None:
        shutil.rmtree(self.dossier / ".git")
        self._git("branch", "-D", "integration/t")
        self.parent.rmdir()
        self.results.rmdir()

    def owner(self, *extra: str) -> tuple[int, str, str]:
        return self.preflight("--owner", "--worktree", str(self.checkout), *extra)

    def dossier_git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.dossier), *args], check=True, text=True, capture_output=True
        ).stdout.strip()


class TestOwnerMode(OwnerSetupCase):
    """`--owner`: what is merely not done yet is a `todo`, everything else is as strict as ever, and a plain run
    still fails on a fresh campaign."""

    def test_a_fresh_campaign_has_only_todos_the_trial_runs_at_the_base_and_nothing_is_created(self) -> None:
        self.make_fresh()
        code, out, err = self.owner()
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.failures(out), [])
        for todo in (
            "dossier is its own git repository",
            "dossier has a first commit",
            f"integration branch integration/t exists in {self.repo.resolve()}",
            f"integration checkout {self.checkout} exists",
            f"node worktree parent {self.parent} exists and is writable",
            f"results root {self.results} exists and is writable",
        ):
            self.assertIn(f"todo  {todo}\n", out)
        self.assertIn("2 file(s): brief.md, setup.sh", out)
        self.assertIn("ok    setup.sh runs in a fresh worktree and leaves it clean", out)
        self.assertTrue(
            out.rstrip().endswith(
                "ready: read brief.md once more as the contract, then run this command again with --commit"
            ),
            out,
        )
        self.assertFalse((self.dossier / ".git").exists() or self.checkout.exists() or self.parent.exists())
        self.assertEqual(self._git("branch", "--list", "integration/t").stdout, "")
        code, out, err = self.preflight("--worktree", str(self.checkout))
        self.assertEqual(code, 1, out + err)
        self.assertIn("dossier is its own git repository", self.failures(out))
        self.assertIn("setup.sh trial", self.failures(out))

    def test_a_pin_mismatch_fails_with_the_owners_fix_and_the_unverified_script_is_not_run(self) -> None:
        self.make_fresh()
        self.write_brief(setup_sha="1" * 64)
        code, out, err = self.owner()
        self.assertEqual(code, 1, out + err)
        self.assertIn("setup.sh matches its pin", self.failures(out))
        self.assertIn(f"update the pin in brief.md to `{_sha(self.setup)}`, or restore the pinned file", out)
        self.assertNotIn("setup.sh runs in a fresh worktree", out)
        self.assertIn("campaign preflight: 1 problem(s); fix the FAIL lines and run it again", out)

    def test_a_branch_name_git_refuses_is_a_failure_not_a_todo(self) -> None:
        self.make_fresh()
        code, out, err = self.preflight("--owner", "--integration-branch=-bad")
        self.assertEqual(code, 1, out + err)
        self.assertIn("integration branch -bad is a valid branch name", self.failures(out))
        self.assertNotIn("todo  integration branch", out)

    def test_a_dossier_inside_another_repository_still_fails(self) -> None:
        self.make_fresh()
        subprocess.run(["git", "init", "-q", str(self.repo.parent)], check=True)
        code, out, err = self.owner()
        self.assertEqual(code, 1, out + err)
        self.assertIn("dossier is its own git repository", self.failures(out))

    def test_a_changed_owner_file_after_the_first_commit_is_one_todo_and_does_not_skip_the_trial(self) -> None:
        self.write_brief(extra="\n- more: yes")
        (self.dossier / "setup.sh").write_text(self.setup + "# edited\n", encoding="utf-8")
        code, out, err = self.preflight("--owner")
        self.assertEqual(code, 1, out + err)  # setup.sh no longer matches its pin: that is not a gap `--commit` closes
        self.write_brief(extra="\n- more: yes")
        (self.dossier / "setup.sh").write_text(self.setup, encoding="utf-8")
        code, out, err = self.preflight("--owner")
        self.assertEqual(code, 0, out + err)
        self.assertIn(
            "todo  dossier's owner files are committed and unchanged\n      -> --commit: commit brief.md", out
        )
        self.assertIn("ok    setup.sh runs in a fresh worktree and leaves it clean", out)
        self._commit_dossier()
        code, out, err = self.preflight("--owner")
        self.assertEqual(code, 0, out + err)
        brief_digest = _sha((self.dossier / "brief.md").read_text(encoding="utf-8"))
        self.assertTrue(
            out.rstrip().endswith(f"campaign preflight: all checks passed; brief digest {brief_digest}"), out
        )


class TestCommit(OwnerSetupCase):
    """`--owner --commit`: the todos' actions in order, the dossier's commit last, then the CM's own check."""

    def test_a_fresh_campaign_is_set_up_committed_checked_as_the_cm_will_and_a_repeat_changes_nothing(self) -> None:
        self.make_fresh()
        code, out, err = self.owner("--commit")
        self.assertEqual(code, 0, out + err)
        digest = _sha((self.dossier / "brief.md").read_text(encoding="utf-8"))
        self.assertIn("ok    brief.md matches the owner's digest", out)
        self.assertTrue(out.rstrip().endswith(f"brief digest {digest}"), out)
        self.assertEqual(self.dossier_git("log", "--format=%s"), "Brief: dossier")
        self.assertEqual(git_branch(self.checkout), "integration/t")
        self.assertTrue(self.parent.is_dir() and self.results.is_dir())
        self.assertEqual(self.dossier_git("status", "--porcelain"), "")
        code, out, err = self.owner("--commit")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("done  ", out)
        self.assertEqual(self.dossier_git("rev-list", "--count", "HEAD"), "1")

    def test_the_dossier_commits_what_the_owners_global_excludes_file_would_ignore(self) -> None:
        """A fresh dossier is set up to ignore only its own `.gitignore`, and the first commit's listing is what is
        committed; an existing dossier without the setting gets it from `--commit` too."""
        excludes = self.repo.parent / "global-ignore"
        excludes.write_text("*.log\n", encoding="utf-8")
        config = self.repo.parent / "global-config"
        config.write_text(f"[core]\n\texcludesFile = {excludes}\n", encoding="utf-8")
        self.make_fresh()
        (self.dossier / "receipt.log").write_text("cited\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(config)}):
            code, out, err = self.owner()
            self.assertEqual(code, 0, out + err)
            self.assertIn("3 file(s): brief.md, receipt.log, setup.sh", out)
            code, out, err = self.owner("--commit")
            self.assertEqual(code, 0, out + err)
            self.assertEqual(self.dossier_git("ls-files").split(), ["brief.md", "receipt.log", "setup.sh"])
            self.assertEqual(self.dossier_git("config", "--local", "--get", "core.excludesFile"), os.devnull)
            self.dossier_git("config", "--local", "--unset", "core.excludesFile")
            trace = "trace\n"
            (self.dossier / "trace.log").write_text(trace, encoding="utf-8")
            self.write_brief(extra=f"\n- Owner log: `trace.log`, SHA-256 `{_sha(trace)}`.")
            code, out, err = self.owner("--commit")
            self.assertEqual(code, 0, out + err)
            self.assertEqual(self.dossier_git("config", "--local", "--get", "core.excludesFile"), os.devnull)
            self.assertIn("trace.log", self.dossier_git("show", "--name-only", "--format=", "HEAD").split())

    def test_after_the_first_commit_only_the_changed_owner_files_are_committed_by_path(self) -> None:
        self._git("worktree", "add", "-q", str(self.checkout), "integration/t")
        (self.dossier / "work.md").write_text("## Now\n- the CM's own edit\n", encoding="utf-8")
        self.dossier_git("add", "work.md")
        self.write_brief(extra="\n- more: yes")
        code, out, err = self.owner("--commit")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(self.dossier_git("show", "--name-only", "--format=", "HEAD"), "brief.md")
        self.assertEqual(self.dossier_git("diff", "--cached", "--name-only"), "work.md")

    def test_a_relative_checkout_is_made_where_the_check_looked_for_it(self) -> None:
        """`git -C <repo> worktree add` reads a relative path against the repository, not the shell."""
        previous = os.getcwd()
        os.chdir(self.repo.parent)
        self.addCleanup(os.chdir, previous)
        code, out, err = self.preflight("--owner", "--commit", "--worktree", "integration")
        self.assertEqual(code, 0, out + err)
        self.assertTrue((self.repo.parent / "integration").is_dir())
        self.assertFalse((self.repo / "integration").exists())

    def test_a_pinned_dossier_file_that_git_ignores_is_never_a_todo_and_does_not_block_a_later_commit(self) -> None:
        (self.dossier / ".gitignore").write_text("notes.txt\n", encoding="utf-8")
        (self.dossier / "notes.txt").write_text("private\n", encoding="utf-8")
        pin = f"\n- Owner note: `notes.txt`, SHA-256 `{_sha('private' + chr(10))}`."
        self.write_brief(extra=pin)
        self._commit_dossier()
        for change in ("\n- more: one", "\n- more: two"):
            self.write_brief(extra=pin + change)
            code, out, err = self.preflight("--owner", "--commit")
            self.assertEqual(code, 0, out + err)
            self.assertEqual(self.dossier_git("show", "--name-only", "--format=", "HEAD"), "brief.md")
        code, out, err = self.preflight("--owner")
        self.assertEqual(code, 0, out + err)
        self.assertIn("campaign preflight: all checks passed", out)

    def test_a_failure_creates_and_commits_nothing(self) -> None:
        self.make_fresh()
        self.write_brief(setup_sha="1" * 64)
        code, out, err = self.owner("--commit")
        self.assertEqual(code, 1, out + err)
        self.assertNotIn("done  ", out)
        self.assertFalse((self.dossier / ".git").exists() or self.checkout.exists() or self.parent.exists())

    def test_commit_needs_owner_and_owner_excludes_the_digest(self) -> None:
        code, out, err = self.preflight("--commit")
        self.assertEqual(code, 2, out + err)
        self.assertIn("--commit", err)
        self.assertIn("--owner", err)
        code, out, err = self.preflight("--owner", "--digest", "f" * 64)
        self.assertEqual(code, 2, out + err)
        self.assertIn("not allowed with", err)


class TestCheckoutExclusions(OwnerSetupCase):
    """The integration checkout holds none of the brief's `product:` paths."""

    PATHS = ("secret", "notes")

    def setUp(self) -> None:
        super().setUp()
        self.checkout = self.repo.parent / "integration checkout"  # a space the printed command must quote
        self.commit_file("secret/x.txt")
        self.commit_file("pub/a.txt")
        self._git("branch", "-f", "integration/t", "HEAD")
        self.exclude(*self.PATHS)

    def commit_file(self, name: str) -> None:
        (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / name).write_text(f"{name}\n", encoding="utf-8")
        self._git("add", name)
        self._git("commit", "-q", "-m", f"add {name}")

    def exclude(self, *paths: str) -> None:
        self.write_brief(extra="\n## Exclusions\n" + "".join(f"- product: {path}\n" for path in paths))
        self._commit_dossier()

    def checkout_git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.checkout), *args], check=True, text=True, capture_output=True
        ).stdout.strip()

    def readings(self) -> list[str]:
        """The owner's and the CM's outputs, having checked that both fail only on the excluded paths."""
        outputs = []
        for extra in (("--owner",), ()):
            code, out, err = self.preflight("--worktree", str(self.checkout), *extra)
            self.assertEqual(code, 1, out + err)
            self.assertEqual(self.failures(out), [f"integration checkout {self.checkout} holds no excluded path"], out)
            outputs.append(out)
        return outputs

    def passes(self) -> None:
        code, out, err = self.preflight("--worktree", str(self.checkout))
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"ok    integration checkout {self.checkout} holds no excluded path\n", out)

    def test_commit_creates_a_sparse_checkout_and_a_merge_leaves_excluded_paths_absent(self) -> None:
        head = self._git("rev-parse", "integration/t").stdout.strip()
        code, out, err = self.owner("--commit")
        self.assertEqual(code, 0, out + err)
        self.assertFalse((self.checkout / "secret").exists())
        self.assertEqual(self.checkout_git("status", "--porcelain"), "")
        self.assertEqual(self.checkout_git("rev-parse", "HEAD"), head)
        self._git("checkout", "-q", "-b", "node", head)
        self.commit_file("notes/new.md")
        self.commit_file("secret/x2.txt")
        self.commit_file("kept.txt")
        self.checkout_git("merge", "-q", "--no-ff", "-m", "merge node", "node")
        self.assertTrue((self.checkout / "kept.txt").is_file())
        self.assertFalse((self.checkout / "secret").exists() or (self.checkout / "notes").exists())
        self.assertEqual(self.checkout_git("status", "--porcelain"), "")
        self.passes()

    def test_a_checkout_that_is_not_sparse_fails_and_the_printed_commands_fix_it(self) -> None:
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.checkout.parent)  # a relative --worktree: the printed commands must still agree
        code, out, err = self.preflight("--worktree", self.checkout.name)
        add, sparse = re.search(r"-> (git -C .*worktree add .*), then `(.*)`", out).groups()
        subprocess.run(add, shell=True, check=True)
        for out in self.readings():
            self.assertIn("to exclude secret, notes: run", out)
            self.assertIn("on disk: secret;", out)
            self.assertIn(f"run `{sparse}`", out)
        self.assertTrue((self.checkout / "secret" / "x.txt").exists(), "preflight changes no existing checkout")
        subprocess.run(sparse, shell=True, check=True)
        self.passes()

    def test_patterns_are_judged_by_their_form_even_for_paths_the_head_lacks(self) -> None:
        self.assertEqual(self.owner("--commit")[0], 0)
        cases = {
            "a path not in the head": (["/*", "!/secret"], "notes"),
            "a later re-include": (["/*", "!/secret", "!/notes", "secret/x.txt"], "secret, notes"),
            "a re-include beneath one": (["/*", "!/secret", "!/notes", "/notes/sub/"], "secret, notes"),
            # Git reads a line of one tab as a pattern that brings a path back.
            "a tab-only line": (["/*", "!/secret", "!/notes", "\t"], "secret, notes"),
        }
        for label, (patterns, named) in cases.items():
            with self.subTest(label):
                self.checkout_git("sparse-checkout", "set", "--no-cone", "--", *patterns)
                for out in self.readings():
                    self.assertIn(f"to exclude {named}: run", out)
        self.checkout_git("sparse-checkout", "set", "--cone", "pub")
        command = re.search(r"run `(.*?)`", self.readings()[0]).group(1)
        subprocess.run(command, shell=True, check=True)
        self.passes()
        # A wider pattern excludes the path without naming it.
        self.commit_file("docs/dev/a.md")
        self.exclude("docs/dev")
        self.checkout_git("sparse-checkout", "set", "--no-cone", "--", "/*", "!/docs")
        self.passes()

    def test_a_recreated_committed_file_fails_though_the_patterns_and_the_status_are_right(self) -> None:
        self.assertEqual(self.owner("--commit")[0], 0)
        (self.checkout / "secret").mkdir()
        (self.checkout / "secret" / "x.txt").write_text("secret/x.txt\n", encoding="utf-8")
        self.assertEqual(self.checkout_git("status", "--porcelain"), "")
        for out in self.readings():
            self.assertIn("on disk: secret;", out)
            self.assertNotIn("sparse-checkout set", out)
        self.assertTrue((self.checkout / "secret" / "x.txt").exists())
        # A subdirectory given as the checkout still finds the path at its top level.
        self.assertIn("on disk: secret;", self.preflight("--worktree", str(self.checkout / "pub"))[1])
        if os.geteuid() != 0:  # root reads a file whatever its mode
            patterns = Path(
                self.checkout_git("rev-parse", "--path-format=absolute", "--git-path", "info/sparse-checkout")
            )
            patterns.chmod(0)
            self.addCleanup(patterns.chmod, 0o644)
            out = self.preflight("--worktree", str(self.checkout))[1]
            self.assertIn("its sparse patterns could not be read to check that they exclude secret, notes:", out)
            self.assertIn("on disk: secret;", out)

    def test_a_brief_that_excludes_nothing_gets_a_full_checkout(self) -> None:
        self.write_brief()
        self._commit_dossier()
        code, out, err = self.owner("--commit")
        self.assertEqual(code, 0, out + err)
        self.assertTrue((self.checkout / "secret" / "x.txt").is_file())
        sparse = subprocess.run(["git", "-C", str(self.checkout), "config", "--get", "core.sparseCheckout"])
        self.assertEqual(sparse.returncode, 1, "not set at all")

    def test_a_failed_sparse_step_names_what_is_left_and_how_to_remove_it(self) -> None:
        apply = preflight.campaign.apply_exclusions

        def dirtied(worktree: Path, exclusions: list[str], *, left_behind: str) -> None:
            if worktree == self.checkout:  # not the setup trial's
                (worktree / "stray").write_text("x\n", encoding="utf-8")
            apply(worktree, exclusions, left_behind=left_behind)

        with mock.patch.object(preflight.campaign, "apply_exclusions", side_effect=dirtied):
            code, out, err = self.owner("--commit")
        self.assertEqual(code, 1, out + err)
        self.assertIn(f"the checkout {self.checkout} is left behind", out)
        subprocess.run(re.search(r"remove it with `(.*?)`", out).group(1), shell=True, check=True)
        self.assertFalse(self.checkout.exists())

    def test_inside_an_outer_sandbox_without_worktree_config_there_is_one_message(self) -> None:
        self._git("worktree", "add", "-q", str(self.checkout), "integration/t")
        with mock.patch.dict(os.environ, {"SANDBOX_RUNTIME": "1"}):
            code, out, err = self.preflight("--worktree", str(self.checkout))
        self.assertEqual(
            self.failures(out), [f"extensions.worktreeConfig is on in {self.repo.resolve()}", "setup.sh trial"], out
        )

    def test_a_missing_or_empty_exclusions_section_fails_and_none_passes(self) -> None:
        name = "brief has an Exclusions section that is not empty"
        brief = self.dossier / "brief.md"
        for label, section, failed in (
            ("missing", "", [name]),
            ("empty", "## Exclusions\n\n", [name]),
            ("none", None, []),
        ):
            with self.subTest(label):
                self.write_brief()
                if section is not None:
                    text = brief.read_text(encoding="utf-8").replace("## Exclusions\n- none\n", section)
                    brief.write_text(text, encoding="utf-8")
                self._commit_dossier()
                code, out, err = self.preflight()
                self.assertEqual(self.failures(out), failed, out + err)


def git_branch(checkout: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(checkout), "rev-parse", "--abbrev-ref", "HEAD"], check=True, text=True, capture_output=True
    ).stdout.strip()


def filled_launcher(values: dict[str, str]) -> str:
    """The toolkit's own launcher template, with the lines in `values` filled; a key the template does not
    hold on a line of its own (it may share one) is appended as one."""
    text = CAMPAIGN_MODE.read_text(encoding="utf-8")
    block = re.search(r"## The campaign launcher\n.*?```md\n(.*?)```", text, re.S).group(1)
    lines = block.splitlines()
    for key, value in values.items():
        entry = f"{key}: {value}"
        index = next((i for i, line in enumerate(lines) if line.startswith(f"{key}:")), None)
        if index is None:
            lines.append(entry)
        else:
            lines[index] = entry
    return "\n".join(lines) + "\n"


class TestLauncher(OwnerSetupCase):
    """`--launcher FILE`: the paths and the seats' harnesses come from the launcher the owner fills."""

    def setUp(self) -> None:
        super().setUp()
        self.values = {
            "Dossier": str(self.dossier),
            "Product repo": str(self.checkout),
            "Integration branch": "integration/t",
            "Created from": str(self.repo),
            "Child PM": "claude claude-sonnet-5-5 high",
            "Child seats": "Developer codex gpt-6.1-sol high; drift auditor claude claude-sonnet-5-5 high; "
            "code reviewers opencode opencode-go/x high; fallback reviewer codex gpt-6.1-sol high",
            "Task-node delegate": "codex gpt-6.1-sol high",
            "Plan reviewer": "codex gpt-6.1-sol high",
            "Acceptance auditor": "claude claude-sonnet-5-5 high",
        }
        self.launcher = self.repo.parent / "launcher.md"
        fake_bin = self.repo.parent / "fake-bin"
        fake_bin.mkdir()
        for name in ("claude", "codex", "opencode"):
            (fake_bin / name).write_text("#!/bin/sh\n", encoding="utf-8")
            (fake_bin / name).chmod(0o755)
        patcher = mock.patch.dict(os.environ, {"PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_launcher(self, **overrides: str) -> None:
        values = {**self.values, **{key.replace("_", " "): value for key, value in overrides.items()}}
        self.launcher.write_text(filled_launcher(values), encoding="utf-8")

    def test_a_filled_template_yields_the_paths_the_integration_checkout_and_each_harness_once(self) -> None:
        self.write_launcher()
        inputs = preflight.read_launcher(self.launcher)
        self.assertEqual(
            (inputs.dossier, inputs.repo, inputs.worktree, inputs.integration_branch),
            (self.dossier, self.repo, self.checkout, "integration/t"),
        )
        self.assertEqual(inputs.harnesses, ("claude", "codex", "opencode"))  # the model ids add none
        self.checkout.mkdir()
        self.assertEqual(preflight.read_launcher(self.launcher).repo, self.checkout)
        self.checkout.rmdir()
        self.make_fresh()
        code, out, err = self.preflight("--owner", "--launcher", str(self.launcher), explicit=False)
        self.assertEqual(code, 0, out + err)
        self.assertIn(f"todo  integration checkout {self.checkout} exists", out)
        for harness in ("claude", "codex", "opencode"):
            self.assertIn(f"ok    harness {harness} on PATH", out)

    def test_a_missing_line_a_placeholder_a_seat_without_a_harness_and_a_launcher_in_the_dossier_are_refused(
        self,
    ) -> None:
        cases = {
            "Plan reviewer": dict(Plan_reviewer="codx gpt-6.1-sol high"),
            "Integration branch": dict(Integration_branch="<branch>"),
            "Created from": dict(Created_from=""),
        }
        for key, overrides in cases.items():
            with self.subTest(key):
                self.write_launcher(**overrides)
                code, out, err = self.preflight("--launcher", str(self.launcher), explicit=False)
                self.assertEqual(code, 2, out + err)
                self.assertIn(key, err)
        self.write_launcher()
        self.launcher.write_text(self.launcher.read_text(encoding="utf-8") + "Brief digest: again\n", encoding="utf-8")
        code, out, err = self.preflight("--launcher", str(self.launcher), explicit=False)
        self.assertEqual(code, 2, out + err)
        self.assertIn("exactly one `Brief digest:` line", err)
        self.launcher = self.dossier / "launcher.md"
        self.write_launcher()
        code, out, err = self.preflight("--launcher", str(self.launcher), explicit=False)
        self.assertEqual(code, 2, out + err)
        self.assertIn("inside the dossier", err)
        code, out, err = self.preflight("--launcher", str(self.launcher))
        self.assertEqual(code, 2, out + err)
        self.assertIn("--launcher replaces --dossier, --repo, --integration-branch", err)

    def test_commit_with_a_launcher_writes_the_digest_line_and_nothing_else(self) -> None:
        self.make_fresh()
        self.write_launcher()
        before = self.launcher.read_text(encoding="utf-8")
        code, out, err = self.preflight("--owner", "--commit", "--launcher", str(self.launcher), explicit=False)
        self.assertEqual(code, 0, out + err)
        digest = _sha((self.dossier / "brief.md").read_text(encoding="utf-8"))
        self.assertEqual(
            self.launcher.read_text(encoding="utf-8"),
            re.sub(r"^(Brief digest: ).*$", rf"\g<1>{digest}", before, flags=re.M),
        )
        self.assertIn(f"wrote the digest to {self.launcher}", out)


if __name__ == "__main__":
    unittest.main()
