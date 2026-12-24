"""The plan-node budget at a node launch: what `launch-child` prints about it.

A campaign brief sets how many plan nodes (change and evidence nodes, the ones
that launch a child) a campaign and each of its targets may use. The Campaign
Manager (CM) is to hold them (`campaign-mode.md` *Budgets*), and the record it
holds them from is its own `work.md`, which can go stale. The count here
reads the facts instead: a plan node exists once its node branch
`campaign/<id>/<node>` does, whatever `work.md` says.

The numbers are the brief's `- Plan-node budgets:` line, `campaign <N>`
followed by `<target> <n>` entries separated by `;`, and a node's target is
the first word of its `Target` cell in `work.md`'s Nodes table. The check only
reports: a budget the owner raised mid-campaign is recorded in `decisions.md`
and not in the frozen brief, so a refusal here could be wrong, while a line
and a warning before the launch that reaches a limit cannot be.
"""

from __future__ import annotations

import re
from pathlib import Path

from . import PmError
from . import dossier as dossier_mod
from . import git_ops

_BUDGETS_ITEM = re.compile(r"^\s*[-*+]\s+Plan-node budgets:(.*)$", re.I | re.M)
_ENTRY = re.compile(r"\s*([\w.-]+)\s+(\d+)\s*")
_TARGET_WORD = re.compile(r"[\w.-]+")
_CAMPAIGN = "campaign"


def brief_plan_budgets(text: str) -> dict[str, int] | None:
    """`{name: limit}` from a brief's `- Plan-node budgets:` line, `campaign` being the campaign-wide
    limit; None when the brief has no such line.

    PmError when an entry is not `<name> <whole number>`, so a limit the owner
    meant is never dropped silently.
    """
    match = _BUDGETS_ITEM.search(text)
    if match is None:
        return None
    limits: dict[str, int] = {}
    for entry in match.group(1).split(";"):
        parsed = _ENTRY.fullmatch(entry)
        if parsed is None:
            raise PmError(
                f"the brief's Plan-node budgets entry {entry.strip()!r} is not `<name> <number>`; the line reads "
                "`- Plan-node budgets: campaign 43; T1 2; T2 3`"
            )
        limits[parsed.group(1)] = int(parsed.group(2))
    return limits


def launch_budget_lines(*, repo: Path, branch: str, brief_text: str, work: Path) -> list[str]:
    """The budget lines for launching `branch`: one per limit the node counts against, `WARNING:` when this
    launch reaches or passes it; empty when the brief (`brief_text`) sets no plan-node budgets or the branch
    is not `campaign/<id>/<node>`.

    Counted from `repo`'s branches `campaign/<id>/*`, this launch included. A target's count is those nodes
    whose row in `work` (the dossier's `work.md`) names the target; a node with no row counts against the campaign only, and the line
    says so rather than guess.
    """
    limits = brief_plan_budgets(brief_text)
    prefix, _, node = branch.rpartition("/") if branch.count("/") == 2 else ("", "", "")
    if limits is None or not prefix.startswith("campaign/"):
        return []
    launched = {
        name.removeprefix(f"{prefix}/")
        for name in git_ops.git(repo, "for-each-ref", "--format=%(refname:short)", f"refs/heads/{prefix}/").splitlines()
    }
    launched.add(node)
    lines = [_line(f"the campaign: plan node {len(launched)}", limits.get(_CAMPAIGN), len(launched), "campaign-wide")]
    try:
        rows = dossier_mod.node_rows(work)
    except PmError as exc:
        return [*lines, f"budget: per-target counts not made ({exc})"]
    targets = {row["Id"]: (_TARGET_WORD.match(row.get("Target", "")) or [""])[0] for row in rows}
    target = targets.get(node, "")
    if not target:
        return [*lines, f"budget: {node} has no Target in work.md's Nodes table, so no per-target count was made"]
    used = sum(1 for other in launched if targets.get(other) == target)
    return [*lines, _line(f"target {target}: plan node {used}", limits.get(target), used, target)]


def _line(what: str, limit: int | None, used: int, which: str) -> str:
    if limit is None:
        return f"budget: {what} (the brief sets no {which} limit)"
    if used > limit:
        return (
            f"WARNING: budget: {what} of {limit} exceeds the brief's {which} limit; an owner's raise is in "
            "decisions.md, not the brief: bring it to the owner now if none is recorded"
        )
    if used == limit:
        return f"WARNING: budget: {what} of {limit} reaches the brief's {which} limit; the next plan node exceeds it"
    return f"budget: {what} of {limit}"
