"""Protected behaviours: Developer and steer prompt template loading and rendering.

Pins prompts.py's rule that no prompt fragments live anywhere else in the
package. Rendering tests run against the real
`references/developer-prompt.md` (the default reference path) so a template
edit that breaks interpolation fails here; `reference_path` overrides let the
loader tests build their own templates instead.
"""

from __future__ import annotations

import functools
import re
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from pm_lib import PmError
from pm_lib import plan as plan_mod
from pm_lib import prompts

_REAL_REFERENCE_PATH = Path(__file__).resolve().parents[1] / "references" / "developer-prompt.md"


def _make_plan_slice(number: int = 1) -> plan_mod.PlanSlice:
    body = (
        "### Intended Change\nDo the thing.\n\n"
        "### Acceptance Criteria\nIt works.\n\n"
        "### Authorized Surface\n- Files allowed to change:\n  - a.py\n\n"
        "### Explicit Non-Goals\nNothing else.\n\n"
        "### Risk Flags\n- Risky surfaces touched: none.\n"
        "- Approval needed before implementation: no.\n"
        "- Independent audit required: no.\n\n"
        "### Validation Plan\nRun the tests.\n\n"
        "### Rollback Path\ngit revert.\n"
    )
    sections = plan_mod.parse_sections(body)
    return plan_mod.PlanSlice(number=number, title="A title", body=body, sections=sections)


class TestLoadTemplate(unittest.TestCase):
    def test_loads_real_reference_file(self) -> None:
        template = prompts.load_template(_REAL_REFERENCE_PATH)
        self.assertIn("{slice_id}", template)
        self.assertIn("{intended_change}", template)

    def test_no_fence_rejected(self, tmp_path: Path | None = None) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "no-fence.md"
            path.write_text("Just some prose, no fenced block here.\n", encoding="utf-8")
            with self.assertRaises(PmError) as ctx:
                prompts.load_template(path)
            self.assertIn(str(path), str(ctx.exception))

    def test_multiple_fences_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "multi-fence.md"
            path.write_text(
                "First:\n\n```md\none\n```\n\nSecond:\n\n```md\ntwo\n```\n",
                encoding="utf-8",
            )
            with self.assertRaises(PmError) as ctx:
                prompts.load_template(path)
            self.assertIn(str(path), str(ctx.exception))

    def test_missing_file_raises_pm_error(self) -> None:
        with self.assertRaises(PmError):
            prompts.load_template(Path("/does/not/exist/reference.md"))

    def test_named_heading_scopes_extraction_around_a_second_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "two-section.md"
            path.write_text(
                "# Top\n\n```md\nmain: {slice_id}\n```\n\n"
                "## Second Section\n\nsome prose\n\n```md\nsecond: {correction}\n```\n",
                encoding="utf-8",
            )
            self.assertIn("{slice_id}", prompts.load_template(path))
            self.assertIn("{correction}", prompts.load_template(path, heading="## Second Section"))

    def test_unknown_heading_raises_pm_error(self) -> None:
        with self.assertRaises(PmError):
            prompts.load_template(_REAL_REFERENCE_PATH, heading="## Not A Real Section")


class TestRenderSteerPointer(unittest.TestCase):
    def test_single_line_pointer_names_the_correction_path_and_states_frozen_contract(self) -> None:
        rendered = prompts.render_steer_pointer(Path("/runs/x/slices/slice-001/steer-attempt-2.md"))
        # Must be a single line — sessions.send_line refuses a newline, and
        # the whole point is that the correction stays in the file.
        self.assertNotIn("\n", rendered)
        self.assertIn("/runs/x/slices/slice-001/steer-attempt-2.md", rendered)
        self.assertNotIn("{correction_path}", rendered)
        self.assertIn("frozen slice contract", rendered)
        self.assertIn("never expands your authorized surface", rendered)

    def test_wording_is_sourced_from_the_reference_file_not_hardcoded(self) -> None:
        """A custom reference file with a distinctive marker proves
        `render_steer_pointer` actually reads its wording from disk rather
        than duplicating an equivalent wrapper inline in prompts.py."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "custom-developer-prompt.md"
            path.write_text(
                "# Top\n\n```md\nmain: {slice_id}\n```\n\n"
                "## Steer Message Template\n\n"
                "```md\nCUSTOM_WRAPPER_MARKER_TEXT_9f3a: {correction_path}\n```\n",
                encoding="utf-8",
            )
            rendered = prompts.render_steer_pointer(Path("/p/steer-attempt-1.md"), reference_path=path)
            self.assertIn("CUSTOM_WRAPPER_MARKER_TEXT_9f3a", rendered)
            self.assertIn("/p/steer-attempt-1.md", rendered)


class TestRenderAnswerPointer(unittest.TestCase):
    def test_single_line_pointer_names_the_answer_path_and_states_frozen_contract(self) -> None:
        rendered = prompts.render_answer_pointer(Path("/runs/x/slices/slice-001/answer-2.md"))
        # One line, no newline: sessions.send_line refuses a newline, and the
        # answer itself stays in the file.
        self.assertNotIn("\n", rendered)
        self.assertIn("/runs/x/slices/slice-001/answer-2.md", rendered)
        self.assertNotIn("{answer_path}", rendered)
        self.assertIn("frozen contract", rendered)
        self.assertIn("never widens your authorized surface", rendered)

    def test_wording_is_sourced_from_the_answer_pointer_section(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "custom-developer-prompt.md"
            path.write_text(
                "# Top\n\n```md\nmain: {slice_id}\n```\n\n"
                "## Steer Message Template\n\n"
                "```md\nsteer: {correction_path}\n```\n\n"
                "## Answer Pointer\n\n"
                "```md\nCUSTOM_ANSWER_MARKER_7c55 read {answer_path}\n```\n",
                encoding="utf-8",
            )
            rendered = prompts.render_answer_pointer(Path("/p/answer-1.md"), reference_path=path)
            self.assertEqual(rendered, "CUSTOM_ANSWER_MARKER_7c55 read /p/answer-1.md")


class TestRenderNotePointer(unittest.TestCase):
    def test_single_line_pointer_names_the_note_path_and_states_frozen_contract(self) -> None:
        rendered = prompts.render_note_pointer(Path("/w/.pm/campaign/cm-note-1.md"))
        self.assertNotIn("\n", rendered)
        self.assertIn("/w/.pm/campaign/cm-note-1.md", rendered)
        self.assertNotIn("{note_path}", rendered)
        self.assertIn("frozen contract", rendered)
        self.assertIn("never widens your authorized surface", rendered)


class TestRenderLaunchPointer(unittest.TestCase):
    def test_single_line_pointer_names_the_contract_path(self) -> None:
        rendered = prompts.render_launch_pointer(Path("/runs/x/slices/slice-001/prompt.md"))
        # Must be a single line — sessions.send_prompt refuses a newline, and
        # the whole point is that the multi-KB contract stays in the file.
        self.assertNotIn("\n", rendered)
        self.assertIn("/runs/x/slices/slice-001/prompt.md", rendered)
        self.assertNotIn("{prompt_path}", rendered)

    def test_wording_is_sourced_from_the_reference_file_not_hardcoded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "custom-developer-prompt.md"
            path.write_text(
                "# Top\n\n```md\nmain: {slice_id}\n```\n\n"
                "## Launch Pointer\n\n"
                "```md\nCUSTOM_POINTER_MARKER_4b21 read {prompt_path}\n```\n\n"
                "## Steer Message Template\n\n"
                "```md\nsteer: {correction_path}\n```\n",
                encoding="utf-8",
            )
            rendered = prompts.render_launch_pointer(Path("/p/prompt.md"), reference_path=path)
            self.assertIn("CUSTOM_POINTER_MARKER_4b21", rendered)
            self.assertIn("/p/prompt.md", rendered)


class TestRenderDeveloperPrompt(unittest.TestCase):
    def test_render_against_real_reference_file(self) -> None:
        plan_slice = _make_plan_slice(3)
        rendered = prompts.render_developer_prompt(
            plan_slice,
            plan_path=Path("/repo/plan.md"),
            artifact_dir=Path("/repo/.pm/runs/run-a/slices/slice-003"),
            notes_path=Path("/repo/.pm/runs/run-a/notes.md"),
            result_path=Path("/repo/.pm/runs/run-a/slices/slice-003/result.json"),
        )
        self.assertIn("Slice 3", rendered)
        self.assertIn("A title", rendered)
        self.assertIn("Do the thing.", rendered)
        self.assertIn("It works.", rendered)
        self.assertIn("a.py", rendered)
        self.assertIn("Nothing else.", rendered)
        self.assertIn("Risky surfaces touched: none.", rendered)
        self.assertIn("Run the tests.", rendered)
        self.assertIn("git revert.", rendered)
        self.assertIn("/repo/plan.md", rendered)
        self.assertIn("/repo/.pm/runs/run-a/slices/slice-003", rendered)
        self.assertIn("/repo/.pm/runs/run-a/notes.md", rendered)
        self.assertIn("/repo/.pm/runs/run-a/slices/slice-003/result.json", rendered)
        # The JSON example's escaped {{ }} braces resolve to plain braces,
        # never to a leftover unresolved {placeholder}.
        self.assertNotIn("{{", rendered)
        self.assertNotIn("}}", rendered)
        self.assertNotIn("{slice_id}", rendered)
        self.assertNotIn("{intended_change}", rendered)
        import re

        # No brace-wrapped identifier survives rendering.
        self.assertIsNone(re.search(r"\{[a-z_]+\}", rendered))

    def test_question_path_is_named_in_the_workflow_hard_rule_and_stop_rules(self) -> None:
        rendered = prompts.render_developer_prompt(
            _make_plan_slice(3),
            plan_path=Path("/repo/plan.md"),
            artifact_dir=Path("/repo/a"),
            notes_path=Path("/repo/n.md"),
            result_path=Path("/repo/a/result.json"),
            question_path=Path("/elsewhere/q.md"),
        )
        self.assertIn("write one question to `/elsewhere/q.md` with the options and your recommendation", rendered)
        self.assertIn("write only your code changes, `validation.md`, `/elsewhere/q.md`, and", rendered)
        self.assertIn("is a question, not a stop: write it to `/elsewhere/q.md`", rendered)
        self.assertIn(
            'Stop (status "blocked") when: a second reading is also implementable and PM\'s answer to your '
            "question did not settle it (an unanswered question is not a stop: wait for the pointer), or",
            rendered,
        )
        self.assertNotIn("/repo/a/question.md", rendered)

    def test_question_path_defaults_to_the_artifact_dir(self) -> None:
        rendered = prompts.render_developer_prompt(
            _make_plan_slice(3),
            plan_path=Path("/repo/plan.md"),
            artifact_dir=Path("/repo/a"),
            notes_path=Path("/repo/n.md"),
            result_path=Path("/repo/a/result.json"),
        )
        self.assertEqual(rendered.count("`/repo/a/question.md`"), 3)

    def test_lint_base_is_the_slices_starting_commit(self) -> None:
        # The lint ref must be before_head, not HEAD: once the Developer has
        # committed, `--base HEAD` scopes nothing and lints nothing.
        rendered = prompts.render_developer_prompt(
            _make_plan_slice(3),
            plan_path=Path("/repo/plan.md"),
            artifact_dir=Path("/repo/a"),
            notes_path=Path("/repo/n.md"),
            result_path=Path("/repo/r.json"),
            before_head="d5676715b19d9fa12fa46856ca97a179da19756a",
        )
        self.assertIn("check --base d5676715b19d9fa12fa46856ca97a179da19756a", rendered)
        self.assertNotIn("check --base HEAD", rendered)

    def test_stray_unescaped_brace_raises_pm_error_naming_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "broken.md"
            path.write_text(
                "```md\nSlice: {slice_id}\nExample: { not a field }\n```\n",
                encoding="utf-8",
            )
            plan_slice = _make_plan_slice()
            with self.assertRaises(PmError) as ctx:
                prompts.render_developer_prompt(
                    plan_slice,
                    plan_path=Path("/repo/plan.md"),
                    artifact_dir=Path("/repo/.pm/runs/run-a/slices/slice-001"),
                    notes_path=Path("/repo/.pm/runs/run-a/notes.md"),
                    result_path=Path("/repo/.pm/runs/run-a/slices/slice-001/result.json"),
                    reference_path=path,
                )
            self.assertIn(str(path), str(ctx.exception))

    def test_granted_surface_renders_path_or_the_literal_none(self) -> None:
        plan_slice = _make_plan_slice(3)
        kwargs = dict(
            plan_path=Path("/repo/plan.md"),
            artifact_dir=Path("/repo/.pm/runs/run-a/slices/slice-003"),
            notes_path=Path("/repo/.pm/runs/run-a/notes.md"),
            result_path=Path("/repo/.pm/runs/run-a/slices/slice-003/result.json"),
        )
        with_grant = prompts.render_developer_prompt(
            plan_slice,
            granted_surface=[{"path": "b.py", "evidence": "needed for the fix", "at": "2026-01-01T00:00:00Z"}],
            **kwargs,
        )
        self.assertIn("- b.py — granted 2026-01-01T00:00:00Z: needed for the fix", with_grant)

        without_grant = prompts.render_developer_prompt(plan_slice, **kwargs)
        self.assertIn(
            "additions (paths PM authorized mid-run on recorded repository evidence; `none` if there are none):\nnone",
            without_grant,
        )

    def test_exclusions_render_as_plain_text_or_the_literal_none(self) -> None:
        text = "- product: docs/dev\n- `{home}/{{notes}}` and a lone }\n[sandboxed]\n- no `rm`"
        for rendered in self._render_both(exclusions=text):
            self.assertIn(f"binds you in the same way:\n{text}\n\nWorkflow:", rendered)
        for rendered in self._render_both():
            self.assertIn("binds you in the same way:\nnone\n\nWorkflow:", rendered)

    def test_both_templates_bind_the_seat_to_the_exclusions_by_any_route(self) -> None:
        for path in (prompts._DEFAULT_REFERENCE_PATH, prompts._DEFAULT_REVIEWER_REFERENCE_PATH):
            template = prompts.load_template(path)
            for phrase in (
                "They bind you",
                "by any route, a filesystem search, another checkout and git history included",
                "A path on their `CM only:` line is excluded for you too",
                "{exclusions}",
            ):
                with self.subTest(template=path.name, phrase=phrase):
                    self.assertIn(phrase, template)

    def _render_both(self, **kwargs) -> tuple[str, str]:
        paths = dict(
            plan_path=Path("/repo/plan.md"),
            artifact_dir=Path("/repo/.pm/runs/run-a/slices/slice-003"),
            notes_path=Path("/repo/.pm/runs/run-a/notes.md"),
            result_path=Path("/repo/.pm/runs/run-a/slices/slice-003/result.json"),
        )
        plain = prompts.render_developer_prompt(_make_plan_slice(3), **paths, **kwargs)
        sandboxed = prompts.render_developer_prompt(_make_plan_slice(3), **paths, sandboxed=True, **kwargs)
        return plain, sandboxed

    def test_sandboxed_render_adds_only_the_sandbox_paragraph(self) -> None:
        """The paragraph's wording lives in the template between marker
        lines; an unsandboxed render drops the block whole and a sandboxed one
        drops only the markers, so the two differ by exactly that paragraph."""
        plain, sandboxed = self._render_both()
        match = re.search(r"^\[sandboxed\]\n(.*?)\n\[/sandboxed\]$", prompts.load_template(), re.S | re.M)
        self.assertIsNotNone(match, "the developer template must carry a [sandboxed] paragraph")
        paragraph = match.group(1)
        self.assertIn(paragraph, sandboxed)
        self.assertNotIn(paragraph, plain)
        self.assertEqual(sandboxed.replace(paragraph + "\n\n", "", 1), plain)
        for rendered in (plain, sandboxed):
            self.assertNotIn("[sandboxed]", rendered)
            self.assertNotIn("[/sandboxed]", rendered)
        self.assertNotIn("\n\n\n", plain)
        # What the operator's boundary denies, named for the session.
        for phrase in (
            "Operation not permitted",
            "$TMPDIR",
            "the paths the operator granted",
            "the few paths the sandbox needs in order to run",
            "the hosts the operator listed, so a push to any other host fails",
            "`.git/config` and `.git/hooks` are never writable",
            "In a linked worktree (a campaign node)",
            "`git stash`",
            "`git tag`",
            "`git worktree`",
            "`git gc`",
            "anything that updates a branch other than the one you work on",
            "a boundary, not a bug to work around",
        ):
            self.assertIn(phrase, paragraph)

    def test_unsandboxed_render_is_the_default(self) -> None:
        plain, _ = self._render_both()
        default = prompts.render_developer_prompt(
            _make_plan_slice(3),
            plan_path=Path("/repo/plan.md"),
            artifact_dir=Path("/repo/.pm/runs/run-a/slices/slice-003"),
            notes_path=Path("/repo/.pm/runs/run-a/notes.md"),
            result_path=Path("/repo/.pm/runs/run-a/slices/slice-003/result.json"),
        )
        self.assertEqual(plain, default)

    def test_sandboxed_render_of_a_template_without_the_paragraph_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            reference = Path(tmp) / "developer-prompt.md"
            reference.write_text("# T\n\n```md\nSlice {slice_id}.\n```\n", encoding="utf-8")
            plain = prompts.render_developer_prompt(
                _make_plan_slice(3),
                plan_path=Path("/p"),
                artifact_dir=Path("/a"),
                notes_path=Path("/n"),
                result_path=Path("/r"),
                reference_path=reference,
            )
            self.assertEqual(plain, "Slice Slice 3.")
            with self.assertRaises(PmError) as ctx:
                prompts.render_developer_prompt(
                    _make_plan_slice(3),
                    plan_path=Path("/p"),
                    artifact_dir=Path("/a"),
                    notes_path=Path("/n"),
                    result_path=Path("/r"),
                    reference_path=reference,
                    sandboxed=True,
                )
        self.assertIn("[sandboxed]", str(ctx.exception))
        self.assertIn(str(reference), str(ctx.exception))

    def test_a_malformed_sandbox_block_raises_whether_sandboxed_or_not(self) -> None:
        """A block the pattern cannot match would otherwise ship its markers
        and paragraph to an unsandboxed seat, unannounced."""
        malformed = {
            "trailing space on the opening marker": "[sandboxed] \nBoundary.\n[/sandboxed]\n\nSlice {slice_id}.",
            "block at the end of the fence": "Slice {slice_id}.\n\n[sandboxed]\nBoundary.\n[/sandboxed]",
            "bullet-prefixed markers": "- [sandboxed]\n- Boundary.\n- [/sandboxed]\n\nSlice {slice_id}.",
            "quote-prefixed markers": "> [sandboxed]\n> Boundary.\n> [/sandboxed]\n\nSlice {slice_id}.",
        }
        with tempfile.TemporaryDirectory() as tmp:
            reference = Path(tmp) / "developer-prompt.md"
            for shape, body in malformed.items():
                reference.write_text(f"# T\n\n```md\n{body}\n```\n", encoding="utf-8")
                for sandboxed in (False, True):
                    with self.subTest(shape=shape, sandboxed=sandboxed), self.assertRaises(PmError) as ctx:
                        prompts.render_developer_prompt(
                            _make_plan_slice(3),
                            plan_path=Path("/p"),
                            artifact_dir=Path("/a"),
                            notes_path=Path("/n"),
                            result_path=Path("/r"),
                            reference_path=reference,
                            sandboxed=sandboxed,
                        )
                    self.assertIn("malformed [sandboxed] block", str(ctx.exception))
                    self.assertIn(str(reference), str(ctx.exception))

    def test_two_blocks_with_a_malformed_first_closer_raise_even_when_unsandboxed(self) -> None:
        """A closer the pattern does not recognise lets it run on to the second
        block's closer; the prose between them must not be dropped silently.
        A block whose markers are both malformed matches nothing, and must not
        ship with its marker text either."""
        bodies = {
            "malformed first closer": (
                "[sandboxed]\nFirst boundary.\n[/sandboxed ]\n\nProse that must survive {slice_id}.\n\n"
                "[sandboxed]\nSecond boundary.\n[/sandboxed]\n\nSlice {slice_id}."
            ),
            "both markers malformed": "[sandboxed ]\nBoundary.\n[/sandboxed ]\n\nSlice {slice_id}.",
        }
        with tempfile.TemporaryDirectory() as tmp:
            reference = Path(tmp) / "developer-prompt.md"
            for shape, body in bodies.items():
                reference.write_text(f"# T\n\n```md\n{body}\n```\n", encoding="utf-8")
                with self.subTest(shape=shape), self.assertRaises(PmError) as ctx:
                    prompts.render_developer_prompt(
                        _make_plan_slice(3),
                        plan_path=Path("/p"),
                        artifact_dir=Path("/a"),
                        notes_path=Path("/n"),
                        result_path=Path("/r"),
                        reference_path=reference,
                    )
                self.assertIn("malformed [sandboxed] block", str(ctx.exception))
                self.assertIn(str(reference), str(ctx.exception))

    def test_an_empty_sandbox_block_counts_as_missing_when_sandboxed(self) -> None:
        """An empty paragraph would announce no boundary at all; unsandboxed,
        the block is removed as usual."""
        with tempfile.TemporaryDirectory() as tmp:
            reference = Path(tmp) / "developer-prompt.md"
            for shape, body in {"empty": "", "whitespace only": "   \t"}.items():
                reference.write_text(
                    f"# T\n\n```md\n[sandboxed]\n{body}\n[/sandboxed]\n\nSlice {{slice_id}}.\n```\n", encoding="utf-8"
                )
                render = functools.partial(
                    prompts.render_developer_prompt,
                    _make_plan_slice(3),
                    plan_path=Path("/p"),
                    artifact_dir=Path("/a"),
                    notes_path=Path("/n"),
                    result_path=Path("/r"),
                    reference_path=reference,
                )
                with self.subTest(shape=shape):
                    self.assertEqual(render(), "Slice Slice 3.")
                    with self.assertRaises(PmError) as ctx:
                        render(sandboxed=True)
                    self.assertIn("an empty or no [sandboxed] paragraph", str(ctx.exception))
                    self.assertIn(str(reference), str(ctx.exception))

    def test_missing_placeholder_field_raises_pm_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "unknown-field.md"
            path.write_text("```md\nSlice: {slice_id}\nUnknown: {not_a_real_field}\n```\n", encoding="utf-8")
            plan_slice = _make_plan_slice()
            with self.assertRaises(PmError) as ctx:
                prompts.render_developer_prompt(
                    plan_slice,
                    plan_path=Path("/repo/plan.md"),
                    artifact_dir=Path("/repo/.pm/runs/run-a/slices/slice-001"),
                    notes_path=Path("/repo/.pm/runs/run-a/notes.md"),
                    result_path=Path("/repo/.pm/runs/run-a/slices/slice-001/result.json"),
                    reference_path=path,
                )
            self.assertIn(str(path), str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
