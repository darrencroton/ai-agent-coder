# Implementation Plan: A Campaign's Exclusions Reach Every Seat

**Purpose:** Give the Campaign Manager (CM) two things it has had to make by hand in every recent campaign: exclusions that reach every seat, and a command that runs a reading. Both serve any campaign on any product. Four slices, each independently gateable, for a Project Manager run or a single session.

**Status:** Ready to run. Reviewed by the external panel (two reviewers, three rounds, 2026-12-26; every finding verified and settled). Planned at `b62f827`. Moves to `archive/` when done.

---

## Context

A campaign's brief says what no seat may read (`## Exclusions`) and usually that no seat may delete files. Only two routes carry this today without the Campaign Manager (CM):

- a plan reviewer's prompt (`plan_review.build_round` puts the section at the top of its context);
- `product:` paths, which `launch-child` removes from each node worktree and the sandbox denies at any depth.

Everything else is copied by hand: into each node plan's *Explicit Non-Goals*, for Developers and reviewers, and into each task node's prompt by a helper that every campaign writes again. What the last two campaigns show:

- **phase-g** copied its list of exclusions, nearly 5 KB, into every slice. An excluded directory was reached five times all the same: twice by searches in full checkouts, three times by clones or an extracted tree. A helper that left the text out let one delegate read another campaign's results.
- **sage26-v112** wrote its own function to copy the exclusions into plans, and had to send its no-delete rule to running seats by hand.
- **Both** wrote their own `tools/task_node.py` (139 and 132 lines), which meets the condition `docs/deferred-machinery.md` set for building one.

So the plan has one source for the text (Slice 1), the missing tool (Slice 2), and an integration checkout that does not hold the excluded paths (Slice 3). Slice 4 records what was decided.

**Against the vision.** The lens is the register's own: did a seat lack a tool to act well? Slices 1 to 3 remove copying and add no rule the CM must follow. What the text says stays the owner's, what to do with a report stays the CM's, and a node plan may still add exclusions of its own. Nothing shipped names a project, a campaign or a subject, except the register, whose job is to hold evidence.

**What is deliberately not here:**

- **A mechanical block on deletion.** The sandbox policy can deny writes to a path but has no rule for `rm`, git and builds unlink files as they work, and a `PATH` shim is bypassed by `/bin/rm`. The rule stays a prompt rule, and the documents say so. Slice 4 records the proposal and why it is held.
- **Protection against git history.** A sparse checkout removes the files, not the commits. The prompt text covers history.
- **Subagents a seat starts with its own harness.** No prompt the toolkit writes reaches them. Slice 4 says so where the CM reads it.
- **A gate between milestones, or a rehearsal mode.** The CM holds a milestone on its own judgement, helped by a plan-node budget, and a rehearsal is an ordinary campaign under its own id (Slice 4).

**Where the work happens:** a feature branch of the development clone (`campaign/seats` is suggested), cut from `main` with a clean worktree and this plan committed. No source in the live clone changes. Supervising with its `pm.py` writes ordinary ledger files there, unless `PM_LEDGER_DIR` names another place. The owner pushes, and pulls the live clone once CI is green, with no campaign running from it.

**Test commands:** from `skills/project-manager/tests`, `python3 -m unittest <module>`; the whole suite in parallel is `CONTRIBUTING.md`'s loop, whose bare `wait` hides a failure, so each module's result is read.

---

## Slice 1: One Exclusions text, frozen at init, in every Developer and reviewer prompt

### Intended Change

- `launch-child` writes the launcher's brief's `## Exclusions` text, as written, to `.pm/campaign/exclusions.md` in the node worktree, beside `launcher.md`. A no-delete rule, when the owner wants one, is one of its bullets.
- The child PM's `init` freezes that text and its SHA-256 into the MAC-protected run state.
- The Developer and reviewer templates gain one placeholder that renders the frozen text, or the literal `none`.
- The convention that copies the Exclusions into each node plan's *Explicit Non-Goals* is removed, so the text has one source.

### Acceptance Criteria

- [ ] A child's Developer prompt and reviewer prompt each contain the brief's Exclusions text verbatim when the node plan does not mention it.
- [ ] Both templates say, in the template file, that the text binds the seat, that it covers any route including a filesystem search and git history, and that a path on its `CM only:` line is excluded for this seat too.
- [ ] The rendered text comes from run state: changing `.pm/campaign/exclusions.md` after `init` changes no later prompt.
- [ ] `launch-child` refuses, before it creates anything, a launcher whose dossier brief has no `## Exclusions` section or an empty one, naming the brief. A section that says `- none` is accepted.
- [ ] A launcher that lies under no dossier brief still launches, and its `exclusions.md` holds the literal `none`.
- [ ] `init` in a worktree that holds `.pm/campaign/launcher.md` but no readable `exclusions.md` is refused, naming the missing file.
- [ ] A Mode B run outside a campaign initialises as before, and both its prompts render `none`.
- [ ] A run state written before this change still loads, and its prompts render `none`.
- [ ] Text that contains `{`, `}` or a line reading `[sandboxed]` reaches both prompts unchanged and breaks neither render.
- [ ] `references/dossier-template.md`'s *Exclusions* block offers a no-delete bullet as the owner's choice, and `references/campaign-mode.md` no longer tells the CM to copy the Exclusions into *Explicit Non-Goals*, and says a node plan may add its own there.
- [ ] The campaign-child paragraph in `skills/implementation-plan/SKILL.md` tells the child PM that `.pm/campaign/exclusions.md` binds it as well.
- [ ] `references/run-state.md` describes the new run-state key and the new file, and says the file is child-writable and only the frozen copy is relied on; the Project Manager `README.md`'s `launch-child` and privacy rows name the file and the refusal.
- Inputs: UTF-8 text, a few kilobytes.
- Behaviour that must not change: the text is never cut to fit a prompt; `product:` parsing, the sparse checkout, the sandbox policies, and every other line of both prompts.

### Authorized Surface

- Files allowed to change:
  - `skills/project-manager/scripts/pm_lib/campaign.py`
  - `skills/project-manager/scripts/pm_lib/slice_ops.py`
  - `skills/project-manager/scripts/pm_lib/review.py`
  - `skills/project-manager/scripts/pm_lib/prompts.py`
  - `skills/project-manager/scripts/pm_lib/state.py`
  - `skills/project-manager/scripts/pm_lib/sandbox.py`
  - `skills/project-manager/references/developer-prompt.md`
  - `skills/project-manager/references/reviewer-prompt.md`
  - `skills/project-manager/references/campaign-mode.md`
  - `skills/project-manager/references/dossier-template.md`
  - `skills/project-manager/references/run-state.md`
  - `skills/project-manager/README.md`
  - `skills/implementation-plan/SKILL.md`
  - `skills/project-manager/tests/test_campaign.py`
  - `skills/project-manager/tests/test_prompts.py`
  - `skills/project-manager/tests/test_slice_ops.py`
  - `skills/project-manager/tests/test_review.py`
  - `skills/project-manager/tests/test_state.py`
  - `skills/project-manager/tests/pm_test_helpers.py`
  - `CHANGELOG.md`
- Functions/classes/components allowed to change: `launch_child` and its helpers, `init_run`, `create_run`'s initial state, `render_developer_prompt` and `render_reviewer_prompt` and their call sites, `review._Pinned` and where `run_review` builds it; in `sandbox.py`, the docstring of `brief_exclusions_text` only.
- Tests allowed or expected to change: the test files above; campaign fixtures whose brief has no `## Exclusions` gain one.

### Explicit Non-Goals

- No new command, flag or brief field.
- No parsing of the Exclusions beyond what `sandbox.brief_product_exclusions` does.
- No change to what a sandbox denies.
- No attempt to detect or block a deletion.

### Risk Flags

- Risky surfaces touched: run state, prompt contracts
- Approval needed before implementation: no
- Independent audit required: yes
- Difficulty: moderate
- Recommended Developer: claude claude-opus-5-6 high

### Validation Plan

- Tests to add/update: beside the code they cover, extending existing fixtures and without permutations.
- Commands to run: `python3 -m unittest test_campaign test_prompts test_slice_ops test_review test_state`, then the full Project Manager suite.
- Lint (differential, via the `lint` skill): required
- Manual checks: read one rendered Developer prompt and one rendered reviewer prompt end to end.

### Rollback Path

- Revert the slice's commit. A run state carrying the new key is read by older code, which ignores it.

---

## Slice 2: `pm.py task-node`

### Intended Change

- A command that runs one read-only task node through the orchestrator, the counterpart of `review-plan`. It builds the request from a task file, puts the brief's Exclusions at the top of the context, adds the read-only and no-delete constraints, runs the delegate and records what came back.
- The delegate-running steps that `plan_review.review_plan` holds today (init, launch, wait, cancel on timeout, status, extract) become one shared function that both commands use.

### Acceptance Criteria

- [ ] `pm.py task-node --record DIR --repo PATH --seat "TOOL MODEL [EFFORT]" --task FILE [--inline FILE]... [--file REPO-RELATIVE]... [--skill NAME]... [--results PATH] [--timeout N]` runs one task node. `--seat`, `--results` and `--timeout` read as they do for `review-plan`, except that the orchestrator's run root defaults to `<record>/.orchestrator/`, which a dossier already ignores.
- [ ] `--record` names a new or empty directory inside a dossier; a non-empty one is refused, so no earlier record is overwritten.
- [ ] The dossier is the git top level of `--record`. A record that lies in no repository, or whose dossier has no brief or no `## Exclusions` text, is refused before anything is launched.
- [ ] The request's context opens with the Exclusions text as written, under the same wording `review-plan` uses, from one shared definition.
- [ ] The request is read-only, carries the task file's text as its task and binds its digest, and passes on every `--file` and `--skill` given.
- [ ] The constraints forbid deleting or moving any file, and forbid reading what the Exclusions name by any route. They say nothing about how to report.
- [ ] Each `--inline` file appears whole, fenced, under its path and SHA-256, and a missing or non-UTF-8 one is refused.
- [ ] `expected_output`, which the orchestrator requires, is one fixed sentence that points to the task and contains no `SECTION:`. A test passes the built policy and request through the orchestrator's own validation (`delegate_contract.validate_contract`), which launches nothing.
- [ ] The command sets no other output format. The task file says what it wants, the report is whatever came back, and the CM judges it. (A required heading would fail good work: reviewers often return a complete report under a heading written another way.)
- [ ] `request.json`, `delegate-policy.json`, `status.json` and `report.md` are written to the record directory. The composed command is left out of `status.json`, as `review-plan` leaves it out.
- [ ] A failed, timed-out or empty run exits non-zero, says which, and still keeps whatever came back. A timeout cancels the delegate, and a cancellation that fails is reported as such.
- [ ] The command prints the report's path and no judgement of it.
- [ ] `review-plan` writes the same files, request and messages as before, shown by its existing tests passing unedited.
- [ ] `references/campaign-mode.md` names the command wherever it tells the CM to write a helper of its own, the Project Manager `README.md` lists it, and the plan-review exclusions wording is stated once.
- Inputs: a task file and inline files in UTF-8.
- Behaviour that must not change: the orchestrator, its request schema and its access modes.

### Authorized Surface

- Files allowed to change:
  - `skills/project-manager/scripts/pm_lib/plan_review.py`
  - `skills/project-manager/scripts/pm_lib/task_node.py`
  - `skills/project-manager/scripts/pm_lib/cli.py`
  - `skills/project-manager/scripts/pm_lib/__init__.py`
  - `skills/project-manager/tests/test_task_node.py`
  - `skills/project-manager/references/campaign-mode.md`
  - `skills/project-manager/README.md`
  - `CHANGELOG.md`
- Functions/classes/components allowed to change: `review_plan`'s delegate steps, moved into a shared function that also reports whether it cancelled; the exclusions wording in `build_round`, moved to a shared definition; the new command.
- Tests allowed or expected to change: `test_task_node.py` (new). `test_plan_review.py` is not edited.

### Explicit Non-Goals

- No read-write task node: a diagnosis that runs code stays as `campaign-mode.md` describes it.
- No verdict vocabulary, no parsing of the report, and no edit to `evidence.md` or `work.md`.
- No configuration file for the command.
- No rounds: a second reading is a second record directory.

### Risk Flags

- Risky surfaces touched: public CLI
- Approval needed before implementation: no
- Independent audit required: yes
- Difficulty: moderate
- Recommended Developer: claude claude-sonnet-5-6 high

### Validation Plan

- Tests to add/update: the refusals, the request's content, and the success, failure and timeout paths, with a fake delegate like `test_plan_review.py`'s that can also stay running until it is cancelled.
- Commands to run: `python3 -m unittest test_task_node test_plan_review`, then the full Project Manager suite; CI's no-baggage greps, run from the workflow file.
- Lint (differential, via the `lint` skill): required
- Manual checks: read the request written for a scratch dossier. No real delegate is launched in the slice (*After the Run*).

### Rollback Path

- Revert the slice's commit; `review-plan` returns to its own copy of the steps.

---

## Slice 3: The integration checkout holds no excluded path

### Intended Change

- `campaign-preflight --owner --commit` creates the integration checkout without the brief's `product:` paths, with the function `launch-child` uses (`campaign.apply_exclusions`).
- Preflight fails when an existing integration checkout does not exclude one, and gives the command that fixes it.
- Preflight says what `launch-child` will refuse: a brief whose `## Exclusions` section is missing or empty.

### Acceptance Criteria

- [ ] After `--owner --commit`, no `product:` path exists in the new checkout, `git status` there is clean, and the commit at its head is unchanged.
- [ ] Both readings, the owner's and the CM's, report `FAIL` for an existing checkout when a `product:` path is on disk, or when the sparse patterns do not exclude it, even if the current head does not contain it. (A recreated copy of a committed file leaves the patterns right and the status clean.) The message names the path and, when the patterns are at fault, the `git sparse-checkout` command that fixes them; a copy left on disk is the owner's to remove. Preflight never changes an existing checkout itself.
- [ ] A brief with no `## Exclusions` section, or an empty one, is a `FAIL`; one that says `- none` passes.
- [ ] A brief with no `product:` line gives a full checkout, as today.
- [ ] A `--no-ff` merge of a node branch into the sparse checkout leaves an excluded path absent and the status clean, including one the merge brings in.
- [ ] A repository in which the sparse checkout cannot be set (a read-only config inside an outer sandbox) gets the message preflight already gives for the setup trial, not a second one.
- [ ] `references/campaign-mode.md` and the Project Manager `README.md` say that the checkout is sparse, that history still holds the paths, and that outside a sandbox a search in any other full checkout is bound by the prompt text alone.
- Behaviour that must not change: node worktrees, the setup trial, and every other preflight check.

### Authorized Surface

- Files allowed to change:
  - `skills/project-manager/scripts/pm_lib/preflight.py`
  - `skills/project-manager/tests/test_preflight.py`
  - `skills/project-manager/references/campaign-mode.md`
  - `skills/project-manager/README.md`
  - `CHANGELOG.md`
- Functions/classes/components allowed to change: `_add_checkout`, and the integration-checkout and exclusions checks of `campaign_preflight`.
- Tests allowed or expected to change: `test_preflight.py`.

### Explicit Non-Goals

- No change to `campaign.apply_exclusions`.
- No sparse state in the owner's main checkout.

### Risk Flags

- Risky surfaces touched: the product repository's git configuration (`extensions.worktreeConfig`, which `launch-child` already sets)
- Approval needed before implementation: no
- Difficulty: easy
- Recommended Developer: claude claude-sonnet-5-6 medium

### Validation Plan

- Tests to add/update: creation, the refusals, and the merge.
- Commands to run: `python3 -m unittest test_preflight test_campaign`, then the full Project Manager suite.
- Lint (differential, via the `lint` skill): required
- Manual checks: none

### Rollback Path

- Revert the slice's commit. An existing sparse checkout keeps working.

---

## Slice 4: Record the decisions and three conventions

### Intended Change

- `docs/deferred-machinery.md` takes the decisions in the table below, and nothing else in it changes.
- `references/campaign-mode.md` and `references/dossier-template.md` say three things that a CM needs and nothing states today.

| Entry | What sage26-v112 adds | Decision |
|---|---|---|
| *A task-node helper in the toolkit* | It wrote the same helper (`tools/task_node.py`, 132 lines), so the condition is met | Built (Slice 2). Move to *Built* |
| *Host-check receipts* | It wrote `tools/hostcheck.sh`. The condition was already met | Hold. The contract amendment is the owner's, and has not been made |
| *Templated nodes* | It wrote 35 per-node plan generators over two shared templates (`tools/change_plan.py`, `tools/evidence_plan.py`) that it kept in its dossier | Hold. The CM built what it needed in its own shape, which differs from sage26's |
| *Clock-stamped times in `work.md`* | About ten wrong times, each corrected (`retrospective.md`, *Times from the clock*) | Hold. None misled a decision or a count |
| New: *A mechanical block on deletion* | A delegate removed one empty file of its own although its prompt stated the rule, and the retrospective asks for a wrapper or a sandbox rule | Hold. The sandbox has no rule for unlinking, a `PATH` shim is bypassed by `/bin/rm`, and git and builds unlink as they work. Revisit when a deletion loses something |

### Acceptance Criteria

- [ ] Each row above is one dated *History* line on its entry, in the register's own format, and the last is a new entry in it. Every pointer is opened and found to say what the row says; one that does not is reported, not adjusted.
- [ ] No other entry changes.
- [ ] The `work.md` template has the *Budgets* section that `campaign-mode.md` tells the CM to keep.
- [ ] One passage says how a plan-node budget of 0 helps a CM hold a later milestone, and what it does not do: `launch-child` refuses a plan node whose `Target` names that milestone until `--budget-raise` names an owner decision; it does not see task nodes or a node with no `Target`, does not judge what the decision covers, and sets no limit after the raise. Holding the milestone stays the CM's judgement.
- [ ] One sentence says that a rehearsal needs nothing new: a copy of the dossier with its own id, and its own branch, directories and ledger as far as the owner wants them apart. Whether the real campaign may read its outputs is the owner's line in *Exclusions*.
- [ ] One sentence says that a subagent a seat starts through its own harness gets the exclusions only if that seat passes them on.
- [ ] Each is stated in one place, and names no project or campaign.
- Behaviour that must not change: any code.

### Authorized Surface

- Files allowed to change:
  - `docs/deferred-machinery.md`
  - `skills/project-manager/references/campaign-mode.md`
  - `skills/project-manager/references/dossier-template.md`
  - `skills/project-manager/tests/test_budget.py`
  - `CHANGELOG.md`
- Functions/classes/components allowed to change: none
- Tests allowed or expected to change: one assertion in `test_budget.py` that a budget of 0 refuses the first node.

### Explicit Non-Goals

- No new machinery for any entry.
- No rewrite of either reference beyond these points.

### Risk Flags

- Risky surfaces touched: none
- Approval needed before implementation: no
- Difficulty: easy
- Recommended Developer: claude claude-sonnet-5-6 medium

### Validation Plan

- Tests to add/update: the assertion above.
- Commands to run: `python3 -m unittest test_budget`; CI's no-baggage greps, run from the workflow file.
- Lint (differential, via the `lint` skill): required
- Manual checks: read both references' changed passages as a CM starting a campaign would.

### Rollback Path

- Revert the slice's commit.

---

## After the Run

1. The owner reviews, runs one real `task-node` against a scratch dossier, pushes the branch and merges it once CI is green.
2. With no campaign running from it, the live clone is pulled to the same commit, and so is the second machine's copy.
3. This plan moves to `archive/`.
4. Campaign briefs written after that pin the new commit. A brief from before it needs a `## Exclusions` section, a ledger directory and a budgets line, so an old one is not copied unchanged.

## Next Chat Prompts

### Mode B (recommended)

```md
Plan file: docs/campaign-seats-plan.md
Repo: /Users/dcroton/Local/git-repos/ai-agent-coder
Developer: per plan (each slice's Recommended Developer line)
Drift auditor: codex gpt-6.3-astra high
Code reviewers: codex gpt-6.3-astra high; claude claude-fable-5-2 high
Run tag: campaign-seats
Use the project-manager skill. You are the PM: the accountable supervisor of this run. You never write slice code.

For this plan:
- Read `docs/VISION.md` and `CONTRIBUTING.md` first.
- Supervise with the live clone's `pm.py` (`/Users/dcroton/Documents/AI/repos/ai-agent-coder/skills/project-manager/scripts/pm.py`), never the branch being changed, and change no source in the live clone.

Handoff: HANDOFF.md in the repo root, git-ignored (add it to .git/info/exclude if it is not; a campaign child's is already excluded), is the sole entry point for a restart and for my post-run review. Create it after init and update it after every slice decision and before any stop with: run identity (never the token), seats, branch, commit authorisation, review protocol, slice log, plan decisions, residuals and follow-ups, and PM lessons.

Starting the run: `init` takes full model ids, efforts where the harness supports them, the run tag, and your own model and effort as `--pm-model`; set `PM_TMUX_SOCKET` exactly as the `export PM_TMUX_SOCKET=…` line init prints, for every later command of the run.

Human present:
- If HANDOFF.md names an unfinished run of this plan, read it fully and resume that run (I will supply the token). Otherwise prepare, then confirm with me once:
  - Read the whole plan, run check-plan with repo context, and check that the repo still matches what the plan assumes. Init freezes the plan, so raise any drift or warning now.
  - Require a clean worktree with the plan committed. The branch is `campaign/seats`, which init creates from `main`.
  - Confirm: plan read, check-plan result, seats, branch, first slice, any approval-flagged slices (each stops the run until I approve it), my standing authorisation for Developers to commit each slice, and, when the Developer's harness asks for directory trust per worktree, my permission to add the repo's trust entry yourself (project-manager's references/sandbox.md *Troubleshooting*).
- After my go-ahead, run init. Give me the run id and token, then begin.

Per slice, in plan order:
1. start-slice with the Developer seat's model and effort. Wait with one long background `observe --wait`; never poll.
2. Run finalize, then your own checks: pane, diff, validation output, full test suite, lint, differential code-health if the structure changed, and a style-guide audit (the project's guide, otherwise the baseline). Treat newly introduced, in-contract style deviations as cleanup to steer.
3. Review as project-manager's *Risk* section sets: on a standard slice your own checks in step 2 are the review, and commissioning more is your recorded review-depth discretion; an elevated slice (`Independent audit required: yes` or a risky surface) commissions the drift audit first, which you read and rate, then the code reviewers, who share one `--adjudicated-file`. Let reviews run to completion without watching them.
4. Rate every commissioned report (with its confirmed-defect count), order the code panel when there is one, and score the Developer (criteria met, confirmed defects).
5. Decide: accept, steer or stop. Steer only once every review is in, with all findings batched into one correction. Each follow-up round re-runs what the change needs: on an elevated slice, both reviews fresh at the new head, focused on the change since the last round through an adjudication line.
6. Update `pm notes` for the next Developer, and HANDOFF.md for me.

Plan defects: where the plan's goals make one resolution natural and its impact stays within the slice or touches only a few slices, decide it yourself and record it as a delegated plan decision. Never edit the plan, widen the surface except by grant, or relax a floor fact. Stop for anything serious, contested or cross-cutting, and whenever the floor or a plan gate needs a human.

Finish: run `status --report`, confirm the ledger was written, run `ledger render`, and read `run-report.md` end to end. Record the run's actual status in HANDOFF.md. Report:
- total run time, quoted from the report with its endpoints
- commits (unpushed)
- what was accepted, and on what evidence
- what stopped, and why
- plan defects, with the decisions you took and the amendments you recommend
- residual risks and follow-ups, with a convergence read
- the leaderboard path
```

### Mode A

```md
Plan file: docs/campaign-seats-plan.md
Scope: all remaining slices, in plan order
Supervision: checkpointed — I am present: ask me before coding an approval-flagged slice and before each commit
Reviewers: drift auditor codex gpt-6.3-astra high; code reviewers codex gpt-6.3-astra high; claude claude-fable-5-2 high

Read the full plan file first. If a slice or batch receipt in scope is incomplete or the plan state is unclear, stop and tell me before coding.

Work on the branch `campaign/seats`; create it from `main` if it does not exist.

For this plan:
- Read `docs/VISION.md` and `CONTRIBUTING.md` first.
- Supervise with the live clone's `pm.py` (`/Users/dcroton/Documents/AI/repos/ai-agent-coder/skills/project-manager/scripts/pm.py`), never the branch being changed, and change no source in the live clone.

Use orchestrator as the controlling skill. Act as the Developer: keep implementation, validation, Git operations, and commits local. Use a read-only Reviewer (the reviewers above, when given) only for investigation, evidence gathering, the hostile drift-audit skill, and an independent code-review skill pass. If no Reviewer is configured or available, perform Developer self-audit on a default slice and record that provenance explicitly; for a slice whose Risk Flags say `Independent audit required: yes`, stop and report instead of self-auditing.

For each slice or batch in scope, in plan order:
1. Restate the frozen contract (authorized surface + non-goals) from the plan.
2. If any included slice's Risk Flags mark approval-needed, stop before coding: checkpointed, get my approval; autonomous, end the run and report — never self-approve a slice the plan gated for a human.
3. apply the scoped-implementation skill against the selected contract.
4. apply the drift-audit skill using a read-only Reviewer when available; otherwise perform Developer self-audit. Report the authorization gate result and who performed it before any quality review.
5. If the gate fails, fix the drift inside the contract and re-audit; if it cannot be fixed inside the contract, stop and report.
6. On a passing gate: for a broad or structural change, first run the code-health skill differentially against the slice's starting commit and supply its report as review evidence. Then apply the code-review skill using the code reviewers when available, in parallel if there are several; otherwise perform Developer self-audit through the code-review skill. Record who performed it.
7. Collect every finding from the current audit or review round before fixing (checkpointed, surface them to me first), record them in the slice summary, fix them as one batch, then re-run the relevant gate. If consecutive reviews return only minor findings and have clearly converged, record residuals in the slice summary and proceed.
8. Commit with the commit skill: checkpointed, ask me first; autonomous, commit a slice that has passed validation, the drift-audit gate and the code-review gate — and only such a slice.

Stop early on: a blocker, an unapproved scope change, a gate or validation failure unfixable inside the contract, or context pressure. When the scope is done, or on any stop with slices remaining, use the handoff skill to record state, audit provenance (Reviewer tool/label or Developer self-audit and fallback context), and the next slice or batch to resume from. Do not continue past the scope.

When the scope was all remaining slices and the plan is complete, use the report skill instead to write a final report covering slices committed, gate results and audit provenance per slice, validation, and every residual or post-plan consideration left for me to assess. Do not lose a non-blocking observation merely because it did not belong in the frozen plan.

Confirm before starting: plan file read, scope, supervision, branch, and the first slice. Then begin.
```
