"""`budget.launch_budget_lines`: the plan-node budget `launch-child` prints, counted from node branches."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from pm_test_helpers import PmTestCase

from pm_lib import PmError
from pm_lib import budget

WORK = "# Work\n\n## Nodes\n| Id | Kind | Target |\n|---|---|---|\n| a | change | T1 |\n| b | evidence | T2 |\n"


class TestPlanNodeBudgets(PmTestCase):
    def brief(self, line: str | None = "- Plan-node budgets: campaign 2; T1 1\n", work: str | None = WORK) -> Path:
        dossier = self.repo.parent / "dossier"
        dossier.mkdir(exist_ok=True)
        (dossier / "brief.md").write_text("# Brief\n\n## Budgets\n" + (line or "") + "- max_parallel: 1\n")
        if work is not None:
            (dossier / "work.md").write_text(work)
        return dossier / "brief.md"

    def brief_arguments(self, **arguments) -> dict:
        path = self.brief(**arguments)
        return {"brief_text": path.read_text(), "work": path.parent / "work.md"}

    def lines(self, node: str, launched: tuple[str, ...] = (), **brief_arguments) -> list[str]:
        for other in launched:
            self._git("branch", "-f", f"campaign/t/{other}", "HEAD")
        return budget.launch_budget_lines(
            repo=self.repo, branch=f"campaign/t/{node}", **self.brief_arguments(**brief_arguments)
        )

    def test_a_launch_past_a_limit_warns_and_one_below_it_does_not(self) -> None:
        self.assertEqual(
            self.lines("a"),
            [
                "budget: the campaign: plan node 1 of 2",
                "WARNING: budget: target T1: plan node 1 of 1"
                " reaches the brief's T1 limit; the next plan node exceeds it",
            ],
        )
        past = self.lines("b", launched=("a",))
        self.assertEqual(
            past[0],
            "WARNING: budget: the campaign: plan node 2 of 2 reaches the brief's campaign-wide limit; the next plan node exceeds it",
        )
        self.assertEqual(past[1], "budget: target T2: plan node 1 (the brief sets no T2 limit)")
        over = self.lines("c", launched=("a", "b"), work=WORK + "| c | change | T1 |\n")
        self.assertIn("plan node 3 of 2 exceeds the brief's campaign-wide limit", over[0])
        self.assertIn("plan node 2 of 1 exceeds the brief's T1 limit", over[1])

    def test_the_count_is_the_branches_not_the_table(self) -> None:
        # The table lists only `a`; two more nodes were launched, and the campaign count sees them.
        lines = self.lines("a", launched=("x", "y"))
        self.assertIn("plan node 3 of 2 exceeds", lines[0])

    def test_a_node_without_a_row_counts_for_the_campaign_only_and_says_so(self) -> None:
        lines = self.lines("zz")
        self.assertEqual(len(lines), 2)
        self.assertIn("zz has no Target in work.md's Nodes table", lines[1])

    def test_no_budgets_line_or_a_branch_outside_a_campaign_prints_nothing(self) -> None:
        self.assertEqual(self.lines("a", line=None), [])
        self.assertEqual(budget.launch_budget_lines(repo=self.repo, branch="feature", **self.brief_arguments()), [])

    def test_an_unreadable_work_table_still_gives_the_campaign_line(self) -> None:
        lines = self.lines("a", work="# Work\n")
        self.assertEqual(lines[0], "budget: the campaign: plan node 1 of 2")
        self.assertIn("per-target counts not made", lines[1])

    def test_an_entry_that_is_not_a_name_and_a_number_is_refused(self) -> None:
        with self.assertRaises(PmError) as caught:
            budget.brief_plan_budgets("- Plan-node budgets: campaign 43; T1 two\n")
        self.assertIn("'T1 two'", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
