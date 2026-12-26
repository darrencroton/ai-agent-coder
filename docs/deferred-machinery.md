# Deferred machinery

**Status:** Living. This document holds every toolkit change a post-campaign review proposed and did not build, with the evidence it rested on, why it was held, and what would reopen it. It exists because campaigns throw up an almost unbounded variety of issues, and the toolkit's job is to let the Campaign Manager (CM) and the child PM act well on all of them, not to patch each one. A proposal held once for lack of evidence can be the right change after the next campaign, and this is where that evidence accumulates instead of being rediscovered.

**How it is used.** Each post-campaign review reads this document before proposing machinery, and appends or revises entries when it closes: a new proposal that was not built gets an entry; an existing entry whose evidence grew gets a line under *History*; an entry that was built names the change and moves to *Built*; one closed for good says why and moves to *Closed*. An entry is judged by the same lens as the reviews: [`VISION.md`](VISION.md) (no mechanism for a hypothetical need, one source of truth, mechanise the floor and judge the rest, honest about which layer enforces what), and the question is whether the seats lacked a tool to act well, not which rule would have stopped a bump.

The reviews this document distils are the shakedown review (2026-10-25) and the sage26 machinery work document (2026-11-08). Both are superseded by this document and the changes they led to, and are archived under `archive/docs/` of the owner's checkout; git history keeps them, last tracked at commit `1ab21d3` as `docs/shakedown-review-20261025.md` and `docs/sage26-campaign-machinery-work-20261108.md`. The campaigns' own records are their dossiers (`~/Local/git-repos/campaigns/<id>/`).

## Entry format

- **Proposed:** the change, in outcome terms, with the command or contract shape it would take.
- **Evidence:** the campaign, the numbers, and where in the dossier or ledger they are.
- **Held because:** the reason, against the vision.
- **Done instead:** what was built or written in its place, if anything.
- **Revisit when:** the concrete trigger that would reopen it.
- **History:** dated decisions.

---

## Open

### Templated nodes: `pm.py new-node --template <kind> --head <sha>`

- **Proposed:** a node generated from a reviewed template by named substitutions, carrying the template's digest, with the substitution diff recorded as its plan review and a receipt writer driven by the runner's `context.txt` and status files; a substitution outside the template's named fields refused.
- **Evidence:** sage26 ran 22 ratchet nodes (of 54) on one reviewed template through the CM's own `make_rnode.py` (26 invocations) and `rnode_receipt.py` (21), each differing from the template only in named substitutions, with the substitution diff recorded as its review.
- **Held because:** one campaign's shape. A ratchet at every head is sage26's method, and the generator took the CM a day to write in the dossier. A toolkit node kind, a template digest and a substitution-diff review are a new concept with its own state, and principle 9 says no mechanism for a need one campaign has shown.
- **Done instead:** the contract now allows the review shape without the tooling: a node generated from a template the owner approved passes the plan-review rule with the template reviewed once and its substitution diff recorded as the instance's review (`references/campaign-mode.md` *Nodes*). The generator stays a dossier script.
- **Revisit when:** a second campaign writes the same generator, or a campaign's templated nodes again outnumber its change nodes. The design then starts from sage26's `make_rnode.py` and `rnode_receipt.py` in its dossier.
- **History:** 2026-11-08 proposed (sage26 item 8); 2026-11-09 held, contract clause written; 2026-11-18 lab-families derived N16 and N17 by hand from the reviewed runners and plans of N13 and N14, which cut their plan reviews to two rounds each; no generator was written, so the trigger is not met; 2026-11-23 uchuu-trees E19: the CM again wrote its own launcher generator, which rendered the wrong Developer seat for two nodes; it was a launcher generator, not a node generator, so the trigger is not met; 2026-12-26 sage26-v112 wrote 35 per-node plan generators over two shared templates (`tools/change_plan.py`, `tools/evidence_plan.py`) that it kept in its dossier; held: the CM built what it needed in its own shape, which differs from sage26's.

### Host-check receipts: `pm.py host-check <runner> --at <commit>`

- **Proposed:** a pinned runner or gate run on the host, outside any sandbox, in a sparse throwaway clone at a commit, with a receipt-grade hashed log and a `context.txt`; its record naming which of two uses it is (the evidence for a measurement the sandbox cannot make, or the CM's own verification before a merge).
- **Evidence:** sage26 made seven aligned rebuilds, two converter host runs, five T2 reruns and two judge-script runs, each a hand-written `verify.sh` derived by `sed` from the first. Two were the evidence (the sandbox denied `os.sysconf("SC_SEM_NSEMS_MAX")` behind `ProcessPoolExecutor`, so two converter cases needed a host run per measurement, an owner-accepted denial); the rest were the CM's own verification before a merge.
- **Held because:** it creates a second evidence path outside both the sandbox and plan nodes, which blurs who measures (`references/campaign-mode.md` *Validation*: the CM measures through evidence nodes, run by a child PM at a recorded SHA). The CM's pre-merge verification needs no command: it reuses the evidence-runner skeleton and is recorded as verification. The accepted-denial use is campaign-specific so far.
- **Done instead:** one sentence in *Validation*: a check the CM runs on the host is its own verification, recorded in the dossier, and never the receipt.
- **Revisit when:** a campaign again records a measurement as impossible in the sandbox (an accepted denial in the brief) and needs it more than once or twice. The change is then a contract amendment first, approved by the owner before anything is built: a host check is the receipt only for such a measurement, and otherwise stays verification.
- **History:** 2026-11-08 proposed (sage26 item 9); 2026-11-09 held, one sentence written; 2026-11-23 uchuu-trees E28: the same two converter cases the sandbox refuses needed a host run again, so the revisit condition is met; the contract amendment is the owner's decision, and the entry stays open until it is made; 2026-12-26 sage26-v112 wrote `tools/hostcheck.sh`, the revisit condition having been met already; held: the contract amendment is the owner's, and has not been made.

### Token spend per review commission in the ledger

- **Proposed:** the ledger records token spend per commission where the harness reports it, else null; the leaderboard renders cost beside ratings.
- **Evidence:** sage26's spend was not recorded at all (the ledger has no token or cost field); the owner's budget note reserved one provider for diversity on the most important tasks with no measured spend to steer by.
- **Held because:** the one-shot reviewer path captures the report as plain text, and each harness reports usage in its own place and shape, so recording it means a per-harness parser for a number the leaderboard would show as context, not a score.
- **Done instead:** the failure class (limit, auth, capacity, timeout, empty) is recorded per commission and rendered by class, which answers the budget question the campaign actually had (which seats fail on limits).
- **Revisit when:** a harness exposes usage in a stable machine-readable form on the path the toolkit already captures, or an owner needs spend per seat for a budget decision the class column cannot inform.
- **History:** 2026-11-08 proposed (sage26 item 14, second half); 2026-11-09 held; 2026-12-25 phase-g (retrospective *Spend and wall time*): only the codex harness reports tokens in anything the toolkit captures (its `tokens used` line in the review logs the child runs kept: 3,069,856 over 21 code-review commissions, 85,393 to 200,693 each, and 109,567 for one failed reading); the Claude seats, which did most of the work, report none, so no per-seat spend could be quoted from any record. Still held: one harness of five reports it, on the path the toolkit already captures, which is the trigger's first half only.

### Local-model signals in the ledger: floor-check pass rate and harness telemetry

- **Proposed:** record each submission's floor-check outcome in its ledger row (the `floor` event already carries the failing facts) and render a first-check pass rate; and capture harness-level signals (tokens per second, context overflows, malformed tool calls).
- **Evidence:** the ledger review of 2026-11-12 (70 runs, 150 windows, every Developer a frontier model): 148 windows accepted, 13 nudges plus relaunches in total, no Developer scored 0. The owner intends to start running weaker, slower local models, where these signals may discriminate.
- **Held because:** a floor failure already forces a steer, so it shows in first-pass acceptance and interventions. Harness telemetry needs a per-harness parser (the reason the token-spend entry is held), and its symptoms already surface as time, interventions and non-accepts. No local Developer run exists yet, and `VISION.md` principle 9 allows no mechanism for a need not yet shown.
- **Done instead:** the board keeps Accepted, Interventions and Δ complexity visible, because local models are where they will discriminate.
- **Revisit when:** the first local-model runs show a failure the board cannot explain.
- **History:** 2026-11-12 proposed (ledger review) and held.

### Seat advice from sage26, for the next campaign's brief

- **Proposed:** nothing in the toolkit (`VISION.md`: every supported tool is eligible for any seat, and enforcement differences are documented without becoming rankings). The record is kept here so the next brief and launcher can start from it.
- **Evidence:** the sage26 ledger (54 runs, 100 windows; a copy is at `/Volumes/Internal/results/sage26-campaign/toolkit-ledger/`, rendered by `pm ledger render --run-tag campaign/sage26`). Code review: claude opus-5-5 high 146 commissions, 3 failed, mean 1.88, won 181 of 229 panel pairs, median 245 s; codex gpt-6.1-sol high 93, 14 failed on usage limits, 1.24, won 23 of 157; opencode deepseek-v4.1-flash max 86, 17 failed, 1.61, median 1,033 s; opencode qwen3.8-flash xhigh 70, 0 failed, 1.46; opencode adacs/qwen 13, 1 failed, 1.00, won 0 of 24. Drift audit: sonnet-5-5 high 79, 0 failed, 1.82, median 120 s; deepseek 68, 1 failed, 1.91, median 793 s. Developers: opus high on hard slices 11 of 57 accepted without a steer; sonnet medium on easy slices 28 of 32. Plan review, surveys and the acceptance audit ran on codex outside the ledger and found the real defects (two runner defects, one plan-wording defect, two scope blockers).
- **The advice, as the sage26 review gave it:** code panel opus high first seat, deepseek-v4.1-flash max second with one retry then qwen3.8-flash xhigh, adacs/qwen dropped, codex sol only as a third seat on instrument nodes and for the acceptance audit; plan review on a Claude seat other than the plan's author, codex sol for instrument plans and the first round of each physics node; drift audit sonnet high; Developers opus high hard, sonnet high moderate, sonnet medium easy and evidence nodes.
- **Revisit when:** every campaign; the next campaign's ledger supersedes these figures.
- **History:** 2026-11-08 recorded (sage26 item 13); 2026-12-16 lab-ladder added: every blocking finding of 31 (all upheld) came from codex `gpt-6.2-sol` high, as auditor, attacker or challenger, while all 47 plan-review rounds ran on one claude seat (`claude-sonnet-5-5` high) and none caught an instrument flaw, so a new check wants one read by a model family other than the CM's and the plan reviewer's (now in `references/campaign-mode.md` *Nodes*); the second code reviewer `opencode-go/deepseek-v4.1-flash` (max) ended part-way with exit 0 three times (E4 for the two in n2-reduce slice 1; the n3-checks slice 1 review event for the third; reports of 519, 88 and 331 bytes) and was replaced by `opencode-go/qwen3.8-flash`.

### Tracking `TMPDIR` across CM restarts

- **Proposed:** the toolkit records which `TMPDIR` owns each sandboxed child's temp dir, so `stop-child` finds and removes it however the CM was restarted.
- **Evidence:** the lab campaigns' owner guide had to tell the owner to keep one terminal open for every CM restart. No incident is recorded yet.
- **Held because:** it needs design (which `TMPDIR` owns a temp dir), not a check, and `campaign.py` deliberately leaves another `TMPDIR`'s temp dirs in place (see the `sandbox_stopped` property and the `stop_child` docstring in `skills/project-manager/scripts/pm_lib/campaign.py`).
- **Done instead:** `skills/project-manager/README.md` *Start a campaign* states the rule: start the CM, and every restart, from the same shell.
- **Revisit when:** a restart from another shell leaves a temp dir behind in a real campaign.
- **History:** 2026-11-15 proposed (campaign owner setup plan) and held.

### One home for a fact two node plans share

- **Proposed:** a dossier convention or check so that a fact two node plans rely on (an output order, a schema) is written once and cited, never restated.
- **Evidence:** lab-universe E7: the CM wrote the order of `verdicts.json`'s tests into two plans in two forms; each node's tests held its own literal order, so neither could see the other, and a figure would have pointed at the wrong tests. The CM's own cross-check caught it before the merge, and one change node (`wiring`) fixed it.
- **Held because:** it is CM practice, not machinery, and a check would need to know which facts are shared; the CM's retrospective already records the lesson.
- **Done instead:** nothing in the toolkit.
- **Revisit when:** a second campaign loses a node to a restated cross-node fact.
- **History:** 2026-11-17 proposed (lab-universe E7) and held.

### Observe waking on a Developer idle at its prompt

- **Proposed:** `observe` and `wait-child` return when a Developer sits idle at its prompt after a commit with no `result.json`, instead of only when the wait runs out.
- **Evidence:** lab-families E6 and D5: one incident in the six campaigns searched (shakedown, shakedown2, sage26, lab-physics, lab-universe, lab-families), about 20 minutes lost while the child PM waited with no signal.
- **Held because:** detecting idle means reading each harness's screen, and every supported harness stays eligible for every seat (principle 9 allows no mechanism for a need one campaign has shown).
- **Done instead:** `answer-child --note`, which makes the existing no-signal return actionable: the CM can tell the child that its Developer stopped without its result file.
- **Revisit when:** a second campaign loses time to a Developer that stopped without its result file.
- **History:** 2026-11-18 proposed (lab-families E6, D5) and held.

### A controls gate in the evidence-runner skeleton

- **Proposed:** the skeleton runs every control, writes a gate file, and runs the confirming phase only when every control status is zero.
- **Evidence:** lab-families N13: the CM's own runner did this.
- **Held because:** the skeleton is capture-only and judges capture, never outcome; it is one campaign's runner; and the cause of the audit failures, controls missing at the wrong grain, is answered by the *Trust before use* text in `references/campaign-mode.md` *Validation*.
- **Done instead:** that text.
- **Revisit when:** a second campaign writes the same gate into its runner.
- **History:** 2026-11-18 proposed (lab-families N13) and held; 2026-12-16 lab-ladder wrote no gate into its runner; its control failure was a known-bad control that counted as passed on any of several reasons (n10-same), which *Trust before use* now answers (a known-bad control fails for the planted fault alone), so the trigger is not met.

### `observe --wait` ignoring a `result.json` left from before a steer

- **Proposed:** after a steer, `observe --wait` waits for a fresh `result.json` rather than returning at once on the previous one.
- **Evidence:** lab-build E41: one child PM reported it in its HANDOFF.md and watched with its own loop instead; the CM did not reproduce it.
- **Held because:** seen once, second-hand, with a workaround the child found unaided.
- **Revisit when:** a second report, or one the CM reproduces.
- **History:** 2026-11-19 proposed (lab-build E41) and held.

### An evidence-node lens for the plan reviewer

- **Proposed:** the plan-review request asks, for an evidence node, that every comparator has its good and bad control.
- **Evidence:** lab-build E43 and D17: a clause survived six review rounds, and no round noticed that two comparators lacked controls.
- **Held because:** the gaps were in what the value map was asked to cover, which *Trust before use* now scopes; a reviewer checklist would repeat that contract in a second home.
- **Done instead:** 2026-12-16: a script that introduces a comparison or verdict, or computes a number a report quotes, is read before its node launches by one task node on a seat of a model family other than the CM's and the plan reviewer's, given the script and the one question "could it pass, or the number be wrong, with the claim false?" (`references/campaign-mode.md` *Nodes*), which puts the second reader on the script and not on a checklist about it (`review-plan` sends the plan, never the script).
- **Revisit when:** a campaign's value map was complete and plan review still passed an uncontrolled comparator.
- **History:** 2026-11-19 proposed (lab-build E43) and held; 2026-12-16 lab-ladder: the value map was complete and plan review still passed flawed comparison scripts: n8-answers cleared in one round and n9-loader in two, 47 rounds in all on one model family (the CM on `claude-opus-5-5`, the plan reviewer on `claude-sonnet-5-5`), and the auditor on another broke both; two attacks on n10-same's scripts took about ten minutes and found nine holes. What was missing was a reader from another model family, not a comparator checklist, so the proposal stays held and the second-family read of the script is the contract's answer.

### `launch-child` and `stop-child` options for the CM's per-node steps

- **Proposed:** `launch-child` options for a worktree trust entry and the dossier snapshot, and a collect option on `stop-child` that copies a receipt's artifacts into `validation/<node>/`.
- **Evidence:** lab-build E42: the CM repeated four small steps at every node launch and close (one, the ref-directory check, is answered by `campaign-preflight`'s ref-packing todo, see *Built*).
- **Held because:** each is small, and their contents vary by campaign (which files a snapshot excludes, which artifacts a receipt hashes); the CM's own judgement is the cheaper home.
- **Revisit when:** a missed step costs a node or a receipt.
- **History:** 2026-11-19 proposed (lab-build E42) and held; 2026-12-16 lab-ladder left 12 trust entries for node worktrees whose directories were gone in `~/.claude.json` (D1), plus 95 from earlier campaigns. A stale entry costs no node or receipt, so the trust-entry option stays held: the launcher now gives the permission itself and the CM removes the entries it added at the close (`references/campaign-mode.md` *After sign-off*). `stop-child`'s own change after that campaign is the leftover-process scan (see *Built*).

### Clock-stamped times in `work.md`

- **Proposed:** `work.md`'s times stamped by a command (as `pm dossier add-decision` stamps decisions) instead of typed by the CM.
- **Evidence:** uchuu-trees action item 2: the CM wrote a time ahead of the clock four times, despite a lesson recorded after the first.
- **Held because:** times in `work.md` are the CM's notes, not evidence: the record's times come from commits and `pm dossier counts`. The lesson, take the time from `date` in the writing command, is practice, and a tool would need a schema for a table the CM edits as Markdown (see the closed dossier sidecar).
- **Revisit when:** a wrong time misleads an owner decision or a count.
- **History:** 2026-11-23 proposed (uchuu-trees action item 2) and held; 2026-12-25 phase-g: the CM wrote two times without reading the clock on 24 Dec (reading 94's launch and the dispositions' window, the clock read 20:44 and 20:46), after the lesson was recorded (D51). Still no wrong time reached an owner decision or a count, so it stays held; the rule that times come from `date`, in the command that writes them, is now in `references/campaign-mode.md` *The CM's own conduct*; 2026-12-26 sage26-v112: about ten wrong times, each corrected (`retrospective.md`, *Times from the clock*); held: none is recorded as having misled a decision or a count.

### Claude read-only delegates run in plan mode and cannot write temporary files

- **Proposed:** a read-only Claude delegate (`orchestrator`'s `claude -p`, `--permission-mode plan`) that can write scratch files under its own temporary directory only, so a reading that traces an instrument's controls can run them.
- **Evidence:** phase-g readings 41 and 48 (Opus, plan mode) could not write temporary files and traced controls instead of running them; the CM ran the controls itself (`work.md` *Follow-ups*, 20 and 21 Dec). The task-node helper that launched them was the campaign's own (`tools/task_node.py`); the mode is the orchestrator's, `scripts/delegate_contract.py:966`, `references/claude-code.md` (plan mode is "the closest tested read-only configuration", its boundary partial).
- **Held because:** plan mode is what makes a Claude delegate read-only at all; a mode that writes scratch files is a weaker boundary, and `acceptEdits` writes the repository too. A scratch-only grant needs a sandbox the orchestrator does not start for a delegate, and a read-only delegate that runs code is a different seat (the diagnosis delegate of `references/campaign-mode.md` *Nodes*).
- **Done instead:** a reading that needs to run a control is planned as a diagnosis, or the CM runs the control and the reading judges its output.
- **Revisit when:** a campaign's readings need to run code more than occasionally, or `claude` gains a read-only mode that allows writes beneath one directory.
- **History:** 2026-12-25 proposed (phase-g toolkit review) and held.

---

### Closing the runs of a child `stop-child` stopped

- **Proposed:** when `stop-child` kills a child, its runs are recorded as stopped, so `pm dossier counts` reads them `stopped` and their last ledger window `stopped`, not `active` and `open`. The safe shape, from the external panel's review (2026-12-25): a host-owned record outside the child's state tree, keyed by a validated run-directory basename (one path component matching the run-id form, never a `run_id` read from a child-written `run.json`), in a directory taken from a host-side source only (the brief's ledger line or the CM's own configuration, never the child-writable manifest `child.json`), written with no-follow, descriptor-relative opens (`O_NOFOLLOW` under a directory descriptor, so a planted symbolic link cannot redirect the host's write), the check for an existing record and the append made under one lock, and a partial failure (some runs recorded, some not) retried by the next `stop-child` without double-recording; `dossier counts` and the ledger read that record beside the child's own state.
- **Evidence:** phase-g (2026-12-22 to 24): four stopped children (N3, N9, X2c, X2e) stayed `active` in `pm dossier counts`, their ledger windows `open`, because a killed child never runs `pm stop`; the CM corrected the counts by hand.
- **Held because:** the first version, built 2026-12-25 (`campaign.close_stopped_runs`), wrote on the host into the child-writable state tree: the ledger directory came from `child.json`, the ledger file name from the unverified `run_id` (an absolute or `../` id escaped the directory), and `events.jsonl` and `.lock` were opened with plain `open`, so a planted link redirected the host's append. The panel rated it P0/P1 and it was removed before release. The safe design is a new host-side record with its own lock and retry, more machinery than four miscounted runs in one campaign justify before a second campaign shows the need.
- **Done instead:** `campaign-mode.md` *One ledger per campaign* says a stopped child's run stays `active` and its last window `open`, and that the CM says so where it quotes those counts.
- **Revisit when:** a second campaign's counts or leaderboard are distorted by stopped children, or a findings report needs `dossier counts` to be right without a hand correction.
- **History:** 2026-12-25 built and removed the same day (the panel's review of the phase-g toolkit change); opened with the safe design above.

### A mechanical block on deletion

- **Proposed:** a seat is stopped from deleting a file, not only told not to: a shell wrapper around `rm`, or a sandbox rule.
- **Evidence:** sage26-v112: a delegate removed one empty file of its own with `rm -f` although its prompt stated the rule, and nothing of value was lost; the retrospective asks for a shell wrapper or a sandbox deny on `rm` (`retrospective.md`, *A delegate used `rm -f`*).
- **Held because:** the sandbox has no rule for unlinking, a `PATH` shim is bypassed by `/bin/rm`, and git and builds unlink as they work.
- **Done instead:** it stays a prompt rule, and nothing detects or blocks a deletion: the owner's no-delete bullet in the brief's `## Exclusions` reaches the seats' prompts (`references/dossier-template.md` offers it), and `review-plan` and `task-node` forbid deleting or moving anything.
- **Revisit when:** a deletion loses something.
- **History:** 2026-12-26 proposed (sage26-v112 retrospective) and held.

## Closed

Proposals declined with a reason that does not depend on evidence growing. Each stays here so a later review does not re-propose it without saying why the reason no longer holds.

### A seat probe before reviews or review clusters

- **Proposed:** a probe of each reviewer seat in `campaign-preflight` or before a review cluster, so a dead key or an exhausted limit is found before a commission.
- **Evidence:** shakedown: an expired OpenCode key found at the first review; sage26: 35 of 408 code-review commissions failed, 14 on usage limits.
- **Closed because:** composing a one-shot prompt per harness duplicates the reviewer launch path (one source of truth), and a probe that passed would not have prevented the capacity exits and timeouts minutes later. The failure class and bounded re-commission in `pm.py review --fallback` address what actually happened.
- **History:** 2026-10-25 declined (shakedown D3); 2026-11-08 declined again (sage26); 2026-12-16 lab-ladder (E4): a reviewer ended part-way with exit 0 three times, which a probe would not have caught either; `review` now classes a report with no verdict as `incomplete` and the fallback seat engages (see *Built*).

### A dossier sidecar and renderer

- **Proposed:** a machine-readable sidecar for `work.md`'s node table and a renderer, after scripted edits mangled rows.
- **Evidence:** shakedown: the 16-column table lost cells twice; sage26: about 550 inline edits of the dossier's four files.
- **Closed because:** table state is the CM's own record and a schema is a second source of truth; the shakedown's "trim the table rather than add tooling" stands. What a tool can own without a schema, numbering and timestamps, became `pm.py dossier add-decision`, `add-evidence` and `set-head`, and the table was trimmed.
- **History:** 2026-10-25 declined; 2026-11-09 numbering and stamps built, sidecar closed.

### A `campaign.yaml` holding seats and access rules

- **Closed because:** the brief's digest is the access rules' only protection, and a second file would be a second copy; the seat lines the launcher lacked were added to the existing campaign launcher instead.
- **History:** 2026-11-08 declined (sage26).

### A `pm.py notify` command

- **Closed because:** a wrapper would not fix a broken notifier; one launcher line names the notification command and the events.
- **History:** 2026-11-08 declined (sage26).

### A sanctioned state-changing task node for one-commit closing work

- **Closed because:** the dividing line (anything that changes state is a plan node) stays; the one case was ruled acceptable by the owner after verification.
- **History:** 2026-11-08 declined (sage26).

### `launch-child --plan-review <output>` refusing unless the review begins `RESULT: clean`

- **Closed because:** it couples the toolkit to a delegate prompt's output format and mechanises a judgement gate the acceptance audit already backstops (principle 2 cuts both ways: no determinism dressed over judgement). `pm.py review-plan` now builds and records the round, and fails on an empty or incomplete report, but the clean-or-revise reading stays the CM's.
- **History:** 2026-10-25 declined (shakedown D2); 2026-12-16 checked, not reopened, for lab-ladder: four plan-review reports (n3-checks rounds 5 and 6, n4-figures round 2, n9-loader round 1) open with narration and carry `RESULT:` on line 3, before the first `SECTION:`, and `review-plan` reads each as the contract says (the lab-universe E1 fix); the clean-or-revise reading stays the CM's. The missing-verdict failure of that campaign was a slice review's, a different layer (see *Built*).

### `launch-child` scrubbing or recording the inherited environment

- **Closed because:** the sensitive variable set is product-specific; the evidence-runner skeleton records and removes the make, git and Python variables, which is the right layer.
- **History:** 2026-10-25 declined (shakedown D4).

### Renaming node worktrees `<campaign>-<node>` by default

- **Closed because:** the worktree path is the brief's, under the owner's trusted parent.
- **History:** 2026-10-25 declined (shakedown D5).

### A "none recorded" line from `stop-child` when no reviewer process groups are recorded

- **Closed because:** an unreadable state root already prints that the groups are unknown, a bare "none" would misreport a single unreadable `run.json`, and *Cleanup* already mandates the by-hand reviewer check.
- **History:** 2026-10-25 declined (shakedown A6/D6).

### Copying the ledger file into `validation/<node>/`

- **Closed because:** the ledger is the toolkit's model-performance record, kept in the toolkit checkout by design (`PM_LEDGER_DIR`), survives worktree removal and is not campaign evidence.
- **History:** 2026-10-25 declined (shakedown D7).

### Claude Code's dangerous-`rm` dialog in an unattended child

- **Closed because:** the toolkit has no lever on the harness's own prompt, and the harness resolved it safely (blocked after about two minutes; the child carried on) while the CM correctly left the human gate unanswered.
- **History:** 2026-11-17 seen once in lab-universe (E6) and closed.

### An evidence-runner collect step that copies every file a comparison lists as DIFFERENT

- **Closed because:** the runner owns its capture list, and the skeleton cannot know a product's comparisons.
- **History:** 2026-11-18 declined (lab-families N11, where the CM copied the files afterwards).

### A plan criterion that names a target verdict

- **Closed because:** target verdicts are the CM's by the brief, and a plan asks for measurements; this is CM practice, settled in one answer.
- **History:** 2026-11-18 declined (lab-families D17).

### Cosmetic, deferred until the code is next touched

- Child session names double the word (`campaign-campaign-<id>-<node>-<hex>`), since the prefix is added to a branch that by convention starts `campaign/`; it costs 9 of the 32 characters kept for the socket name (shakedown A7).
- The run report counts attempts from 0 and the judgments from 1 (`status --report`; shakedown C).

---

## Built

Proposals that were first held or declined and later built when the evidence changed. Kept as the record that a decision here is not final.

### One ledger per campaign

- **Proposed and held 2026-12-15** (the external panel's review of the `lab-ladder` re-pin, Mimic): with no override the ledger directory is the skill's own `ledger/`, shared by every run, and Mode C granted children that directory, so a child could read and write the review and outcome records other campaigns tagged there. `lab-ladder` had no hold-out to protect, so it ran on the shared ledger; the owner's rule was to build it before any campaign with frozen targets or a hold-out (Mimic's Result 3 campaign) or before two campaigns ran at once.
- **Built 2026-12-25**, before the Result 3 campaign, with phase-g's toolkit review, and hardened the same day after an external panel's review. Every brief names `- Ledger directory:` (a remote host's `- <name> ledger directory:`, bound to that host by `launch-child --host`), read by one section-aware parser (`sandbox.brief_ledger_dir`: the path alone in backticks); `campaign-preflight` fails a brief without it and `launch-child` refuses one (an owner decision, 2026-12-25), and `launch-child --ledger-dir` must be it; both check it with one function (`sandbox.ledger_dir_refusals`: disjoint, by file identity, from the campaign's directories, the toolkit checkout, the tmux socket directory, the default ledger directory and an inherited `PM_LEDGER_DIR`), which `sandbox.derive_policy` repeats, with the dossier and product repository, where it grants the directory, `launch-child` refusing one that no longer resolves to the directory checked and giving the child that resolved path; the child runs with `PM_LEDGER_DIR` set to it; the derived policy grants that directory alone for writes and denies reads of the default and an inherited `PM_LEDGER_DIR` ledger directory, on Linux each created first (a sandboxed launch makes them before it creates anything, `sandbox.prepare_shared_ledger_dirs`; preflight of a brief that pins a sandbox fails a missing one, the owner's `--commit` making it) so the Linux launcher keeps the rule; launches of one campaign on one host count the budget under one lock, the count covers only the node branches in the clone (a lower bound on a multi-host campaign, said on the line), and an integration branch under `campaign/<id>/` fails preflight; the manifest records it; the launcher's `ledger render` line sets `PM_LEDGER_DIR` to it, which also answers the leaderboard being written into the toolkit's tree, since it now goes beside the campaign's files. `pm dossier counts` reads no ledger, so it needed no change.
- **The concurrent-writer question, checked 2026-12-25:** safe. A run's ledger file is written only by that run's token-bearing commands, under the run's lock, atomically (`_atomic_write_bytes`, a unique temp name then `os.replace`), and run ids are unique, so two campaigns never write one file; `ledger render` reads whole files and writes only its own leaderboard atomically; `ledger tag` is the one cross-file rewrite and is for a finished run. Sharing a ledger therefore cannot corrupt it; it only lets one campaign's children read another's records, which the directory per campaign removes.
- **Held within it:** another campaign's own ledger directory elsewhere is the owner's `denyRead` entry (as for its results); the toolkit denies only the shared ones. A brief written before the line existed must gain it before its next launch.

### Plan-node budgets checked at every launch

- **Seen 2026-12-24** (phase-g `work.md` *Follow-ups*, retrospective *What went badly*): the per-target budgets (T4 8 to 16, T5 7 to 13) were passed without being raised with the owner, and the campaign-wide limit was found at 42 of 43 by accident, because the budget line in `work.md` was not kept current after 19 Dec and its *Nodes* table stopped at N9.
- **Built 2026-12-25** in `pm_lib/budget.py` and `launch-child`: the brief's `- Plan-node budgets: campaign <N>; <target> <n>` line is the machine-read copy, and each launch prints where it stands against the campaign and the node's target, counted from the `campaign/<id>/*` branches launched (never from `work.md`'s table) and the node's `Target` cell, with a `WARNING:` when the launch reaches a limit. After the panel's review the same day, by an owner decision: a launch that would pass a limit is refused unless `launch-child --budget-raise D<n>` names a `decisions.md` entry whose `Actor` is `owner` (evidence-checked: the record, not its author), which the manifest records; node branches fetched from a remote count too; and a launched node with no `work.md` row makes the target's count a lower bound, named on the line, on which a refusal is decided. `pm dossier counts` now says how many nodes `validation/` archived and warns when the Nodes table lacks one (phase-g's reported 17 against 45).
- **Held within it:** whether a named raise covers the count it is used for (a raise records no new limit the toolkit reads); a target the line does not name, and a group of targets sharing one budget (`T6 and T7 together`), are not checked.

### `launch-child` insists on the campaign's setup

- **Seen 2026-12-22 to 24** (phase-g): N19 was launched without `--setup`, the child PM asking before any Developer ran.
- **Built 2026-12-25:** `launch-child` refuses a launch without `--setup`, or with a file other than the pinned one, when the brief's `## Worktree setup` declares `setup.sh` (`sandbox.brief_setup_pin`). After the panel's review the same day, `launch-child` and `campaign-preflight`'s trial run exactly the bytes they hashed, read from an anonymous temporary file passed as a descriptor (`campaign.run_setup_script`), so a script replaced between the check and the run cannot run.

### A standard evidence-node runner in the toolkit

- **Declined 2026-10-25** (shakedown D1): product-shaped, and principle 9. The convention (a pinned dossier script, a steer edits the report only) plus a worked example was the proportionate cost.
- **Built after the second shakedown** as the capture-only skeleton `references/evidence-runner.sh`, once the convention had settled and every runner was re-deriving the same provenance checks.
- **Extended 2026-11-09** with the four additions sage26's ten runners all made (a sparse-clone step, `require`, per-stage declared files, the heredoc exception). The skeleton stays capture-only: it judges capture, never outcome.
- **Fixed 2026-11-19** after lab-build (E31, E39, E40): the sparse clone copies no hook templates, which the sandbox denies; every variable the runner sets is `_ev_`-prefixed, so it cannot overwrite a step's own; and the runner records its own exit status in `$OUT.exit`.

### Dossier bookkeeping commands

- **Declined 2026-10-25** in the form of a scripted table editor ("trim the table rather than add tooling").
- **Built 2026-11-09** in the smallest form: `pm.py dossier add-decision`, `add-evidence` and `set-head`, which own only numbering and timestamps; the Markdown stays the source and a value a tool cannot know stays the CM's to write. sage26's 550 hand edits were the evidence.
- **Extended 2026-11-19** with `dossier counts`, which counts the record a findings report quotes (child runs and their run times, plan-review rounds, child questions, a range's change size) from files the toolkit writes. lab-build's audit and value map found such counts uncontrolled one class at a time, and its CM had written the same counter for itself (E43).

### Ref packing in `campaign-preflight`

- **Built after lab-build** (E22, E42): `gc.packRefs false` in a sandboxed campaign's product repository as an owner todo, because a ref pack removed the directory a child's branch ref needed and blocked its commits.
- **Fixed 2026-11-23** after uchuu-trees (E35, with lab-build E22): `git maintenance run --auto`, which `git pull`, `fetch` and `merge` trigger, still packed refs, because its `pack-refs` task does not read `gc.packRefs`. The one check, `ref packing is off in <repo>`, now requires `maintenance.pack-refs.enabled false` as well, and its todo and its `FAIL` name both commands; only an explicit `git pack-refs` or `git maintenance run --task=pack-refs` still packs.

### Dossier ignore rules in `campaign-preflight`

- **Built 2026-11-23** after uchuu-trees (E29): the owner's global git excludes file (`*.log`, `*.gz`, `*.zip`, `*.sqlite`) silently kept 47 cited receipt files out of the dossier's history. `--owner --commit` sets the dossier repository's `core.excludesFile` to the null device when it makes the repository, a check (`dossier ignores no file through a global excludes file`, a todo for the owner and a `FAIL` for the CM) requires it of every dossier, and the first commit's listing and the owner-file check are read under the same setting, so the owner's global file does not apply and the dossier's own `.gitignore` decides what the commit stages.

### `check-plan` warning on dossier paths a sandboxed child cannot read

- **Built 2026-11-23** after uchuu-trees (E34, E38): a sandboxed child reads only its own node directory, and 3 of the campaign's 4 child questions were about a dossier file a node plan relied on (verify2's `match.json`, dupaudit's `setup.sh`). For a plan at `<dossier>/nodes/<node>/plan.md` with `<dossier>/brief.md` present, `check-plan` prints one warning naming each existing backtick-quoted file under the dossier but outside `nodes/<node>/` (skipping one that also exists in the node directory or in `--repo`, and directories, which plans name to describe the dossier); the warning is a heuristic reading of the plan's text and never changes the exit status. The rule it serves, copy such a file into the node directory, is in `references/campaign-mode.md` *Nodes*.

### A review with no verdict is a failed review

- **Seen 2026-12-16** (lab-ladder E4): a code reviewer (`opencode-go/deepseek-v4.1-flash`, effort max) ended part-way with exit 0 twice in n2-reduce slice 1 (reports of 519 and 88 bytes, which E4 records) and once in n3-checks slice 1 (331 bytes, which E4 does not and that slice's review event under `validation/n3-checks/` does), and the toolkit recorded all three as completed reviews; only the child PM's reading showed they were cut short, and 19 minutes went on the first two.
- **Built the same day** in `pm_lib/review.py`, the layer that records a commission: a report that exits 0 without a verdict (`report_verdict`: a `Verdict` label, with an optional section number and the qualifiers reviewers add, with PASS WITH RISKS, PASS, FAIL or BLOCKED on its line or in its section up to the next heading, the last one standing; block quotes, fenced code (a fence holding the report itself is read) and the template's slash-separated list of choices skipped; in a code review a label qualified `authorization` or `drift audit` is another report's gate and does not count; checked against lab-ladder's 26 distinct slice-review reports, 20 accepted, the 6 rejected all cut short or empty) is a `review-failed` event of the new class `incomplete`, beside `empty`, so a wait may clear it, it earns one same-seat retry and then the `--fallback` seat, and the leaderboard counts it by class. It is a verdict-presence check only, kept permissive because a false rejection (a complete review sent to retry, a mandatory review unrecordable) costs more than a false acceptance: a drift audit states its verdict first, so one cut off after its gate passes it, prose inside a verdict section that withholds a verdict ("I cannot report PASS until they do") passes too, and a report's being complete or right is PM's reading. The reviewer prompt says a report without a verdict is recorded as failed and may be commissioned again, and a reviewer that cannot review says so with the reason and states a verdict only where its skill has one for that case. The orchestrator's `SECTION:`/`state=incomplete` contract was not extended to these launches: `review` shares no code with the orchestrator, and the two skills' output is Markdown headings, so a second contract would be a second source of truth.

### `stop-child` lists the processes that outlive the child

- **Seen 2026-12-16** (lab-ladder, the post-campaign review, node n3-checks): a unit test's stand-in process and its parent, started inside the node's sandbox, ran for 22 hours after the node was stopped and its worktree and sandbox temp directory removed; nothing the toolkit records names such a process.
- **Built the same day** in `pm_lib/campaign.py` (`find_leftover_processes`): after everything else `stop-child` scans `ps` for processes whose command line names the node worktree or the child's sandbox temp dir as a whole path, excluding itself and its ancestors, and prints each (pid, start time, command) as left running, or `none found`, or that the scan could not be made. It signals nothing and leaves the exit status alone: the scan is a heuristic over command-line text, and whether a match is the child's is the CM's call.

### A task-node helper in the toolkit

- **Proposed and held 2026-12-25** (phase-g toolkit review): `pm.py task-node`, the read-only task node's counterpart of `review-plan`: it builds the orchestrator request from the node's task file and inline files, opens the context with the brief's `## Exclusions` and a no-delete rule, runs the delegate and records the report, so the Exclusions reach every task-node seat by construction. The evidence: phase-g wrote `tools/task_node.py` (139 lines) in its dossier; an earlier helper omitted the Exclusions and one delegate read another campaign's results (E2), and a plan reviewer ran `rm` because `review-plan`'s prompt did not carry the rule (`review-plan` now carries both: `pm_lib/plan_review.py`). Two task seats started in the same moment also failed at `delegate_jobs.py init`, a race in the orchestrator's `current` pointer that is fixed (see the changelog). It was held as one campaign's helper, whose shape (which files are inlined, where the report goes, the artifact root) is campaign-specific, to be revisited when a second campaign wrote the same helper or an omission reached a seat again.
- **Built 2026-12-26** as `pm.py task-node` (`pm_lib/task_node.py`), after sage26-v112 wrote the same helper (`tools/task_node.py`, 132 lines): it opens the request with the brief's `## Exclusions` under the wording `review-plan` uses, forbids deleting or moving anything, runs one read-only delegate and records the request, policy, status and report, asking for no report format (`references/campaign-mode.md` *Nodes*).
- **History:** 2026-12-25 proposed (phase-g toolkit review) and held; 2026-12-26 sage26-v112 wrote the same helper (`tools/task_node.py`, 132 lines), so the condition is met; built.
