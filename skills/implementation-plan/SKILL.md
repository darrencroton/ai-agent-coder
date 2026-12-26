---
name: implementation-plan
description: Create a narrow, auditable implementation plan with frozen acceptance slices. Use only when the user explicitly asks for this skill, an implementation plan, or a plan-first workflow before coding.
---

# Implementation Plan

Use this skill to produce the plan-first artifact for a later implementation chat. Do not implement code while using this skill unless the user explicitly changes the task.

## Purpose

Create a plan that makes each agent loop narrow, boring, and auditable. The output should be good enough that a new chat can implement one slice without needing the original discussion.

## Workflow

1. Inspect the codebase enough to understand the requested change and the relevant conventions.
2. Identify the likely implementation model/profile if the user supplied one. If not supplied, default to conservative atomic slices but include batching guidance for stronger models when adjacent slices can safely share one review.
3. Define the smallest useful acceptance slices. If the request has multiple concerns, split it into ordered slices, but do not split purely mechanical setup/docs/runtime work so finely that the plan becomes harder to execute than the change.
4. Group adjacent slices into optional implementation batches when a stronger model could reasonably implement them together under one drift audit and code review. Never group slices that cross an approval-needed gate, mix unrelated risky surfaces, or would make rollback unclear.
5. For each slice, freeze the contract before proposing implementation detail.
6. Identify risky surfaces: auth, billing, permissions, persistence, database schema, migrations, shared types, API contracts, routing, global state, concurrency, generated files, public CLI flags, or release/deployment config.
7. If a slice touches a risky surface, mark it as requiring explicit approval or split it until the risk is isolated.
8. Define validation before coding: tests to add/update, targeted checks to run, and behaviours that must not regress.
9. End with a copyable implementation prompt for the next chat.

## Slice Granularity

Choose slice size based on risk, coupling, rollback, and expected implementer strength.

- **Frontier model / senior human profile**: prefer one to three substantial slices for a coherent feature when the change is internally coupled, low-to-medium risk, and can be reviewed with one clear diff per slice. Use optional batches so the implementer can run multiple atomic contracts together when that improves coherence.
- **Standard strong model profile**: prefer smaller slices with one main runtime concern per slice and explicit validation after each. Keep batching optional, not required.
- **Weaker or less trusted model profile**: prefer narrower atomic slices, more checkpoints, and less cross-file autonomy.

Do not create extra slices just to separate every file or every documentation step. Split when a boundary improves authorization, reviewability, rollback, or human approval, not because smaller is automatically better. A plan of one or two slices, or one whose only deliverable is a committed report (an evidence node under campaign mode), is a normal plan, with the same receipt shape and nothing extra for `check-plan`.

Treat a slice that bundles several new functions plus their wiring plus documentation as a split signal regardless of profile — it is usually too large for one reviewable diff and one implementer turn. Split on natural seams (pure logic, then I/O, then presentation, then wiring and docs), which also tends to order the resulting slices by descending risk so cheaper models can take the later ones.

When useful, include a short `Implementation Profiles` section before the slice receipts:

```md
## Implementation Profiles

- Recommended for frontier/senior implementer: run Batch A, then Batch B.
- Recommended for standard implementer: run slices individually unless the implementer explicitly confirms the batch contract.
- Recommended for weaker implementer: run atomic slices one at a time.

## Slice Batches

- Batch A: Slices 1-2 — <why these can share one implementation/review loop>
- Batch B: Slices 3-4 — <why these can share one implementation/review loop>
```

## Planning Receipt

Use this shape for every implementation slice:

```md
## Slice <N>: <short name>

### Intended Change
- ...

### Acceptance Criteria
- [ ] <one verifiable assertion>
- [ ] <another, if needed>
- Inputs: <optional context>
- Behaviour that must not change: <optional context>

### Authorized Surface
- Files allowed to change:
- Functions/classes/components allowed to change:
- Tests allowed or expected to change:

### Explicit Non-Goals
- ...

### Risk Flags
- Risky surfaces touched:
- Approval needed before implementation:
- Difficulty: easy | moderate | hard
- Recommended Developer: <free text, optional>

### Validation Plan
- Tests to add/update:
- Commands to run:
- Lint (differential, via the `lint` skill): required unless the slice changes no linted file
- Manual checks:

### Rollback Path
- ...
```

## Writing Acceptance Criteria

`Acceptance Criteria` is the shared behavioural checklist: it reaches the implementer and a `project-manager`-commissioned reviewer verbatim, as the pinned contract the change must satisfy. Under `project-manager` the Developer receives all seven sections of its slice; a reviewer receives Intended Change, Acceptance Criteria, Authorized Surface, Explicit Non-Goals, Risk Flags and Validation Plan, plus the Developer's `validation.md`; plan-level text outside a slice reaches neither, and `check-plan` names those sections. Requirements that must bind both seats belong in those slice sections.

Write them as an enumerable checklist, one verifiable assertion per line, rather than as paragraphs. The `- [ ]` checkbox lines are required, not advice: `project-manager` counts them (the count is the denominator of the Developer judgment's `criteria_met`), and a slice with none fails `check-plan`. `Inputs:` and `Behaviour that must not change:` may remain as plain context bullets, but they are not counted. Requirements buried mid-paragraph get lost even by strong models, and a checklist is what lets a reviewer or supervisor check completeness at a glance:

```md
- [ ] Both axes are log-scaled on every path, including the all-unusable empty figure.
- [ ] Unusable points are never passed to `errorbar`.
```

Make each assertion independently checkable, and state explicitly when one must hold on *every* path — that is the coupling implementers most often miss when two requirements share a sentence.

For slices specifying numerical functions, declare the expected input domain once under `Inputs:` and state that behaviour outside it is unspecified, so implementers need not guard overflow or underflow of intermediate products for out-of-domain values. Three rules keep that from becoming a blanket excuse:

- Name any **in-domain exception that must hold** as its own assertion (for example, "a bin with `sigma == 0` must yield exactly `0`, not `nan`").
- Keep the declared domain consistent with what the CLI and configuration actually accept. A value the program admits without error is in-domain by definition; narrowing the declaration instead of validating the input is a planning defect.
- Validation of *malformed* input — wrong dtype, wrong shape, non-finite, negative counts — is still required wherever untrusted values enter the program: the CLI, configuration, and data files. A declared domain excuses float64 extremity handling, never missing validation at those boundaries.

Declare the domain; do not instruct reviewers how to rate findings. Severity is the `code-review` skill's contract, and it already caps out-of-domain behaviour below the blocking levels.

## Keep The Contract Self-Consistent

The contract reaches an implementer and a reviewer verbatim, and both read it literally, so a clause that disagrees with another clause costs a real implementation round. Before finalising, and especially before finalising a *revision*, check that:

- no `Intended Change` sentence requires behaviour the plan's own conventions, `Explicit Non-Goals`, or `Authorized Surface` forbid — a requirement whose every implementation is prohibited elsewhere cannot be satisfied at all;
- prose describing a design you later reversed is *deleted*, not left standing. This is the most common defect in a revised plan: the new decision is added, the sentence it replaced survives a section above it, and the two now contradict.

Reviewers surface such a conflict; only the deciding seat resolves it. Every one you leave behind costs execution and review attention to rediscover.

## Choosing an Authorized Surface

The authorized surface should describe the narrowest reasonable engineering boundary, not a prediction of the eventual diff. Authorize exact files when the topology is genuinely known. Authorize a directory or glob **write envelope** (`src/query/`, `tests/query/`) instead when the work is complex or the repository large enough that implementation will legitimately discover sibling files inside that boundary — matching semantics (trailing `/` for a subtree, segment-aware globs) are defined once below, in *Machine-Consumed Fields*.

This is not licence to widen for convenience — an envelope must still be the narrowest boundary that honestly contains the work. When a run freezes a protected-paths policy file (`check-plan --policy`, `init --policy`), an authorized entry whose literal prefix overlaps a protected path is refused at plan time, so write entries whose literal directory is disjoint from every protected path.

Under Mode B, a single path discovered outside the surface is not a dead end: `project-manager` can grant it mid-run on recorded repository evidence, at the cost of mandatory elevated review (`project-manager`'s SKILL.md, *Surface grants*) — but a grant covers exactly one file, never a boundary, so it recovers one discovered path at a time rather than the envelope a slice might actually need. That recovery is real but not free, so a well-chosen envelope — the only thing that covers a *boundary* rather than a single file — is cheaper than either an over-broad surface or an over-narrow one that turns ordinary discovery into a stop.

## Machine-Consumed Fields

`project-manager` parses these plan fields mechanically, so keep their labels and shapes exact:

- Slice headings must be `## Slice <N>: <name>` with unique numbers, and each slice must include all seven `###` sections above verbatim. Heading text beginning with the standalone word `Slice` is reserved for these machine-consumed headings, except the optional `Slice Batches` heading. The parser reads nothing inside a fenced code block: a fenced line that opens with `##` or `###` is ordinary slice text and reaches the Developer with the rest of its section, and a fenced file list, flag line or checkbox is an example, never the slice's own. Never place a slice-like heading inside a fence or leave a fence unclosed — `check-plan` rejects both, because either could hide planned work.
- `Files allowed to change:` must list each authorized repository-relative path as an indented sub-bullet. Empty, absolute, `.`/`..`, `./`-prefixed, empty-segment, and backslash-separated paths are invalid, as are paths with unwrapped whitespace — to annotate an entry, backtick-wrap the path itself (`` `src/app.py` `` (new file)) so only the path is matched. Entries are matched segment-aware: a plain path matches exactly and never matches beneath a directory (add a trailing `/` to authorize a subtree), and `*`, `?`, and `[` match within one segment. A lone `*` covers top-level paths only; use `/` separators and `**` for a recursive glob (`docs/**/*.md`).
- `Approval needed before implementation:` must be an exact `no` to run unattended. Anything else (`yes`, `not yet decided`, `none`, blank) stops the run for a human. An explicit `yes` is satisfied at runtime by a recorded human approval (`project-manager`'s `approve` command) without editing the plan; anything unclear cannot be.
- `Independent audit required:` is optional and lives in the `Risk Flags` section, a sibling of `Approval needed before implementation:`. It defaults to off: absent, blank, or anything that is not an exact `yes` leaves it off. An exact `yes` makes the slice **elevated risk** under `project-manager` (Mode B): PM must commission independent `drift-audit` and `code-review` reviews of the final diff, both fresh at the exact final commit, before the slice can be accepted. In Mode A it is not mechanically enforced: the human or Developer judges independence directly, and the `orchestrator` skill's fallback rules apply (stop and report rather than self-audit such a slice).
- `Risky surfaces touched:` is read mechanically: the value must be exactly `none` (case-insensitive, a trailing period is ignored) or a list of the surfaces touched. Anything else, including prose after the word `none`, is read as touched and makes the slice **elevated risk** under `project-manager`, which commissions both mandatory reviews. `check-plan` prints each slice's derived risk and the flag that raised it.
- `Difficulty:` lives in the `Risk Flags` section and must be exactly one of `easy`, `moderate`, `hard` (case-insensitive, a trailing period is ignored); absent, blank or anything else is a `check-plan` error. `project-manager` stores it as the slice's `difficulty`. The label must open its own bullet line in Risk Flags: a `Difficulty:` quoted inside another flag's free text, such as `Recommended Developer:`, is never read. Rate the slice, never the model, and set it before any attempt, using these anchors:
  - **easy**: a tightly specified or mechanical change, typically in one module; follows an existing pattern; no new interfaces; little room for a wrong reading.
  - **moderate**: new behaviour across a few files within the existing design; some judgement inside the contract; ordinary test work.
  - **hard**: cross-cutting, or new interfaces or algorithms; subtle state, concurrency, numerics, persistence or schema; a wrong reading is likely or costly.
- `Recommended Developer:` is optional free text in the `Risk Flags` section (for example a model and effort) for the operator and PM to read. `project-manager` never parses it.
- Checkbox criteria: the count of `- [ ]` / `- [x]` lines in `### Acceptance Criteria` is stored as the slice's `criteria_total`; checkboxes inside fenced code blocks are not counted. Zero is a `check-plan` error.
- Slice batches (`Batch A: Slices 1-2`) apply to Mode A runs only (either usage). `project-manager` (Mode B) executes atomic slices in plan order and ignores batch groupings, so a plan destined for PM should make each slice independently gateable rather than relying on a batch sharing one review.
- `project-manager`'s `check-plan` command validates all of the above (including `Difficulty:` and the checkbox criteria) across every slice before a run begins (and again automatically at `init`), plus lint warnings for dependency/license-shaped authorized files, whole-repo globs, plain entries that name existing directories (when run with repo context), and batch groupings. Running it against a fresh plan is the fast way to confirm the plan is PM-ready.

## Execution Modes

The same plan file serves two run modes — Mode A (a human-managed run in one agent session, checkpointed or autonomous per its launcher's `Supervision:` line) and Mode B (a PM-managed run under `project-manager`) — but not every plan feature binds in both. In campaign mode (Mode C) a Campaign Manager writes node plans with this skill and runs each in Mode B, so a node plan is an ordinary Mode B plan. The mode-binding rules for batches, the approval flag, and independent audit are stated once, in "Machine-Consumed Fields" above; this section covers only what is genuinely comparative between the two modes:

- **Atomic slices** are safe everywhere — they are the unit both modes gate on.
- **The approval flag's stop differs by mode**: an explicit `yes` stops an autonomous Mode A run for human review, and stops Mode B until the operator records approval. See "Machine-Consumed Fields" for the exact-`no` rule and what counts as a planning defect.
- **Risky-surface control is plan-level in both modes**: gates verify file authorization mechanically, but dependency/license/side-effect stops are heuristic — the plan is where those surfaces are kept out of unattended slices.

## Output Rules

- Keep plans specific to files, symbols, and observable behaviour.
- Prefer one slice that can be completed and reviewed independently over a broad multi-concern pass.
- Do not list files, directories, or globs as authorized just because they might be convenient. Authorize exactly what the work is expected to touch — as exact files when known, or as the narrowest write envelope that honestly bounds it otherwise (see *Choosing an Authorized Surface*).
- Do not put dependency manifests, lockfiles, or license files in the authorized surface of a slice that runs unattended. Runtime dependency/license stops are heuristic, not diff inspection, so the plan is the real control: isolate such changes into their own slice and mark it `Approval needed before implementation: yes`.
- If discovery shows the planned surface is too broad, recommend a smaller first slice.
- If the repository state is unclear or dirty in relevant files, call that out before finalising the plan.
- Include final `Next Chat Prompts` using the formats below: one Mode A launcher and one Mode B launcher, so the user can choose how to run the plan. Set the plan file path, the Mode A scope and the recommended `Supervision:` value, and reference the plan file rather than pasting receipts so each launcher stays lean.

## Next Chat Prompt Format

End the plan with two copyable launchers for the next chat: the Mode A launcher, then the Mode B launcher. The skill chain uses the same skills in every mode (`scoped-implementation`, `drift-audit`, `code-review`, `commit`, with `orchestrator` for read-only Reviewer delegation and `handoff` at boundaries); the modes differ in who holds the gates, when handoff happens, and ordering — Mode A reviews before the commit, while Mode B commits the slice first and PM commissions reviews against the committed diff before accepting. The Mode C (campaign) launcher is not plan-generated; its only copy is in `project-manager`'s `references/campaign-mode.md`.

- **Mode A — human-managed plan.** One agent session acts as the Developer over the slices in scope; the human holds the gates. Its `Supervision:` line selects one of two usages, and the plan recommends one:
  - *Checkpointed* (default) — when slices are risky, touch flagged surfaces, or you want a checkpoint between them. You stay in the loop, approve before approval-flagged slices, review findings, and approve each commit. One slice (or a few tightly-coupled slices) per chat, then a handoff to the next session.
  - *Autonomous* — the same session runs over all remaining slices, for when the plan is straightforward, the selected models are suitable, the work fits one session, and you do not want to stand up an external supervisor. The launcher is standing authorization to commit each slice that clears every gate; the gates are promises kept in-session, not externally verified, and you assess at the end.
- **Mode B — PM-managed plan.** The alternative when the plan is long, the run is unattended, models are weaker or cheaper, or you want external verification with a durable audit trail. Include the launcher below — this file is its only copy — with the plan file and repository paths filled in and exactly one of its two mode paragraphs kept: the human-present paragraph by default, the campaign-child paragraph only when a Campaign Manager launches the run. Every slice must remain independently gateable because PM ignores batches, and the plan should pass `check-plan` cleanly.

Every launcher keeps two non-negotiables: a slice whose Risk Flags mark approval-needed pauses a checkpointed Mode A run and stops an autonomous Mode A or Mode B run, and each slice reports its authorization-gate result before quality review.

### Mode A — Human-managed plan

```md
Plan file: <path>
Scope: <Slice 2, Slices 2–3, Batch A, or: all remaining slices, in plan order>
Supervision: <checkpointed — I am present: ask me before coding an approval-flagged slice and before each commit | autonomous — I am not present: this is standing authorization to commit each slice that clears every gate; end the run on anything that needs me>
Reviewers (optional): drift auditor <harness> <full model id> <effort>; code reviewers <harness> <full model id> <effort>; …

Read the full plan file first. If a slice or batch receipt in scope is incomplete or the plan state is unclear, stop and tell me before coding.

Work on the current feature branch for this plan; if none exists, create one and tell me the name.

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

### Mode B — PM-managed plan

```md
Plan file: <path>
Repo: <path>
Developer: <harness> <full model id> <effort>   (model and effort may be "per plan": each slice's Recommended Developer line)
Drift auditor: <harness> <full model id> <effort>
Code reviewers: <harness> <full model id> <effort>; <harness> <full model id> <effort>
Fallback reviewer (optional): <harness> <full model id> <effort>   (the seat review --fallback re-commissions on when a reviewer fails)
Run tag (optional): <tag>
Sandbox policy (optional, macOS): <absolute path to an srt base policy, per project-manager's references/sandbox.md; omit the line for a campaign child, whose server the Campaign Manager sandboxes>
Use the project-manager skill. You are the PM: the accountable supervisor of this run. You never write slice code.

Handoff: HANDOFF.md in the repo root, git-ignored (add it to .git/info/exclude if it is not; a campaign child's is already excluded), is the sole entry point for a restart and for my post-run review. Create it after init and update it after every slice decision and before any stop with: run identity (never the token), seats, branch, commit authorisation, review protocol, slice log, plan decisions, residuals and follow-ups, and PM lessons.

Starting the run: keep exactly one of the two mode paragraphs below and delete the other. Either way, `init` takes full model ids, efforts where the harness supports them, the run tag, your own model and effort as `--pm-model` and, when a sandbox policy is given, `--sandbox <path>`; set `PM_TMUX_SOCKET` exactly as the `export PM_TMUX_SOCKET=…` line init prints, for every later command of the run.

Human present (the default):
- If HANDOFF.md names an unfinished run of this plan, read it fully and resume that run (I will supply the token). Otherwise prepare, then confirm with me once:
  - Read the whole plan, run check-plan with repo context, and check that the repo still matches what the plan assumes. Init freezes the plan, so raise any drift or warning now.
  - Require a clean worktree with the plan committed. Propose the plan's feature branch, or a new branch name to create.
  - Confirm: plan read, check-plan result, seats, branch, first slice, any approval-flagged slices (each stops the run until I approve it), my standing authorisation for Developers to commit each slice, and, when the Developer's harness asks for directory trust per worktree, my permission to add the repo's trust entry yourself (project-manager's references/sandbox.md *Troubleshooting*).
- After my go-ahead, run init. Give me the run id and token, then begin.

Campaign child (a Campaign Manager launched this run; the contract this serves is project-manager's references/campaign-mode.md):
- Nobody is present: confirm nothing with a human. The plan is committed in the dossier at the path given, which meets the "plan committed" requirement; it is not in the product repository.
- `.pm/campaign/exclusions.md` holds the campaign's Exclusions, and they bind you as well as your Developers and reviewers: read it before anything else, read nothing it names by any route (a filesystem search and git history included), count a path on its `CM only:` line as excluded for you too, and follow any other rule in it. `init` freezes the text into every Developer and reviewer prompt, so never edit the file.
- If HANDOFF.md names an unfinished run of this plan, read it fully and resume that run with the token you kept. Otherwise, after `check-plan` and the repo check, run `init` yourself with `--branch <branch>`, `--policy <protected-paths policy file, when given>`, `--run-tag <campaign tag>`, `--pm-model <your own model and effort>` and `--max-attempts <N>`, and, for an evidence node, `--model-tag evidence` so its Developer windows get their own leaderboard rows, and hold the token.
- The Campaign Manager's launcher carries the owner's standing authorisation for each Developer to commit each slice on `<branch>`; never merge: the Campaign Manager merges.
- A decision the Campaign Manager can give in a line (a reading the plan leaves genuinely open, a tolerance) goes to `.pm/campaign/cm-question.md` with the options and your recommendation; then wait for the one-line pointer to the answer.
- For an evidence node, the "full test suite" in the per-slice steps below is reading the files the node's pinned script wrote, never running it again, and a measured `fail` or `error` faithfully reported is acceptable slice work.
- A directory-trust dialog a Developer's harness shows is a question to the Campaign Manager through `cm-question.md`, which holds the owner's permission to add the trust entry; you never add or acknowledge one yourself. A human gate, a floor failure you cannot steer within budget, an integrity stop, any other dialog or an exhausted budget ends the run.
- When the run is decided, run `status --report`, confirm the ledger was written, write `.pm/campaign/child-result.json` as `{"status": "complete" | "stopped" | "needs-human", "run_id": "<run id, or null when init never succeeded>", "summary": "<one paragraph>"}`, make the Finish report your last message, and stay idle.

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
