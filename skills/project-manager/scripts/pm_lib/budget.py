"""The plan-node budget at a node launch: what `launch-child` prints about it, and when it refuses.

A campaign brief sets how many plan nodes (change and evidence nodes, the ones
that launch a child) a campaign and each of its targets may use. The Campaign
Manager (CM) is to hold them (`campaign-mode.md` *Budgets*), and the record it
holds them from is its own `work.md`, which can go stale. The count here
reads the facts instead: a plan node exists once its node branch
`campaign/<id>/<node>` does, here or on a remote, whatever `work.md` says.

The numbers are the brief's `- Plan-node budgets:` line, `campaign <N>`
followed by `<target> <n>` entries separated by `;`, and a node's target is
the first word of its `Target` cell in `work.md`'s Nodes table. A launch that
reaches a limit is warned; one that would pass a limit is refused unless it
names the owner's raise (`launch-child --budget-raise D<n>`), a `decisions.md`
entry whose `Actor` is `owner`, because a raise is recorded there and not in
the frozen brief. That check is evidence-checked: it reads the record the CM
keeps, not who wrote it, and whether the raise covers this count is the
CM's judgement.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from . import PmError
from . import dossier as dossier_mod
from . import git_ops

_BUDGETS_ITEM = re.compile(r"^\s*[-*+]\s+Plan-node budgets:(.*)$", re.I | re.M)
_ENTRY = re.compile(r"\s*([\w.-]+)\s+(\d+)\s*")
_TARGET_WORD = re.compile(r"[\w.-]+")
_REMOTE_HOSTS = re.compile(r"^##\s+Remote hosts\s*$(.*?)(?=^##\s|\Z)", re.M | re.S | re.I)
_NONE_ONLY = re.compile(r"\s*(?:[-*+]\s+)?none\s*", re.I)
_CAMPAIGN = "campaign"
# A decision's id as `decisions.md` heads it (`dossier.add_decision`).
_RAISE_ID = re.compile(r"D[1-9]\d*")


@dataclass(frozen=True)
class LaunchBudget:
    """What `launch_budget` found: the lines `launch-child` prints, and the limits this launch would pass
    (`campaign-wide` or a target's name), each a refusal unless the owner's raise is named."""

    lines: list[str] = field(default_factory=list)
    exceeded: list[str] = field(default_factory=list)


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


def check_owner_raise(dossier: Path, raise_id: str) -> None:
    """PmError unless `raise_id` names a `decisions.md` entry of `dossier` whose `Actor` is `owner`."""
    if not _RAISE_ID.fullmatch(raise_id):
        raise PmError(f"--budget-raise {raise_id!r} is not a decision id such as D17")
    fields = dossier_mod.decision_fields(dossier, raise_id)
    if fields is None:
        raise PmError(f"--budget-raise {raise_id}: {dossier / 'decisions.md'} has no entry headed `## {raise_id}:`")
    if fields.get("Actor") != "owner":
        raise PmError(
            f"--budget-raise {raise_id}: that decision's Actor is {fields.get('Actor')!r}, not owner; only the owner "
            "raises a budget"
        )


def launched_nodes(repo: Path, prefix: str) -> tuple[set[str], bool]:
    """The node ids of `repo`'s branches `<prefix>/<node>` (`prefix` being `campaign/<id>`), local and every
    remote's, so a node launched on another host and fetched here is counted once; and whether any came from
    a remote. Only branches present in this clone are seen."""
    pattern = re.compile(rf"refs/(heads|remotes/[^/]+)/{re.escape(prefix)}/([^/]+)")
    refs = git_ops.git(repo, "for-each-ref", "--format=%(refname)", f"refs/heads/{prefix}/", "refs/remotes/")
    matches = [match for ref in refs.splitlines() if (match := pattern.fullmatch(ref))]
    return {match.group(2) for match in matches}, any(match.group(1) != "heads" for match in matches)


def launch_budget(*, repo: Path, branch: str, brief_text: str, work: Path) -> LaunchBudget:
    """The budget for launching `branch`: one line per limit the node counts against, `WARNING:` when this
    launch reaches it, and the limits it would pass; empty when the brief (`brief_text`) sets no plan-node
    budgets or the branch is not `campaign/<id>/<node>`.

    Counted from `launched_nodes`, this launch included. A target's count is those nodes whose row in
    `work` (the dossier's `work.md`) names the target. A launched node with no row, or no Target, cannot
    be placed, so the target's count is then a lower bound and the line names those nodes; a refusal is
    decided on that lower bound, so, as long as every branch under `campaign/<id>/` is a plan node's (the
    integration branch is not there: `campaign-preflight`), it never refuses a launch within the limit, and
    it can miss an excess the unplaced nodes hide. Only branches in this clone are counted, so on a
    multi-host campaign (a remote node branch seen, or a brief with `## Remote hosts`) the campaign line says
    the count is a lower bound unless every host's node branches were fetched first. A launching node with
    no Target counts against the campaign only.
    """
    limits = brief_plan_budgets(brief_text)
    prefix, _, node = branch.rpartition("/") if branch.count("/") == 2 else ("", "", "")
    if limits is None or not prefix.startswith("campaign/"):
        return LaunchBudget()
    launched, remote = launched_nodes(repo, prefix)
    launched.add(node)
    exceeded: list[str] = []
    lines = [
        _line(
            f"the campaign: plan node {len(launched)}", limits.get(_CAMPAIGN), len(launched), "campaign-wide", exceeded
        )
    ]
    if remote or _multi_host(brief_text):
        lines[0] += (
            " (counted from the node branches in this clone: a lower bound unless every host's node branches"
            " were fetched before this launch)"
        )
    try:
        rows = dossier_mod.node_rows(work)
    except PmError as exc:
        return LaunchBudget([*lines, f"budget: per-target counts not made ({exc})"], exceeded)
    targets = {row["Id"]: (_TARGET_WORD.match(row.get("Target", "")) or [""])[0] for row in rows}
    target = targets.get(node, "")
    if not target:
        lines.append(f"budget: {node} has no Target in work.md's Nodes table, so no per-target count was made")
        return LaunchBudget(lines, exceeded)
    used = sum(1 for other in launched if targets.get(other) == target)
    line = _line(f"target {target}: plan node {used}", limits.get(target), used, target, exceeded)
    unplaced = sorted(other for other in launched if not targets.get(other))
    if unplaced:
        line += (
            f" (a lower bound: {len(unplaced)} launched node(s) have no Target in work.md's Nodes table: "
            f"{', '.join(unplaced)}; a refusal is decided on this lower bound)"
        )
    return LaunchBudget([*lines, line], exceeded)


def _multi_host(brief_text: str) -> bool:
    """Whether the brief's `## Remote hosts` section names any host (it is present and not `none`)."""
    section = _REMOTE_HOSTS.search(brief_text)
    return section is not None and not _NONE_ONLY.fullmatch(section.group(1))


def _line(what: str, limit: int | None, used: int, which: str, exceeded: list[str]) -> str:
    """The line for one limit; appends `which` to `exceeded` when `used` passes it."""
    if limit is None:
        return f"budget: {what} (the brief sets no {which} limit)"
    if used > limit:
        exceeded.append(which)
        return f"WARNING: budget: {what} of {limit} exceeds the brief's {which} limit"
    if used == limit:
        return f"WARNING: budget: {what} of {limit} reaches the brief's {which} limit; the next plan node exceeds it"
    return f"budget: {what} of {limit}"
