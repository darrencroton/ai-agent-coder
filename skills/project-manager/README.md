# Project Manager — Operator Guide

In Mode B the Project Manager runs a frozen implementation plan autonomously under a supervising PM agent: one fresh Developer session per slice, a mechanical floor of seven non-waivable checks, a recorded PM assessment for every decided slice, independent reviews commissioned by PM where risk warrants, and a durable audit trail. The PM's operating contract is [SKILL.md](SKILL.md); this file covers the toolkit, layout, privacy, how an owner starts a campaign (Mode C), and two model-free setup checks.

## Launcher

To start a Mode B run, paste the Mode B launcher in `implementation-plan`'s SKILL.md → "Next Chat Prompt Format" — its only copy, beside the Mode A launcher — into a fresh PM-capable session. Plans written with that skill end with it already filled in.

## Campaign mode (Mode C)

A Campaign Manager is a PM seat in campaign mode (Mode C): it turns an owner-approved `brief.md` into a validated outcome across many small node plans, each supervised by an ordinary child PM in its own worktree. Its operating contract and the campaign launcher, its only copy, are in [references/campaign-mode.md](references/campaign-mode.md); the dossier it keeps is templated in [references/dossier-template.md](references/dossier-template.md), and what each campaign command does is in [references/campaign-commands.md](references/campaign-commands.md). The toolkit touchpoints:

- `--policy FILE` on `check-plan` and `init`: a protected-paths policy file. A plan surface that reaches one of its entries is refused at plan time and at `init`, and `grant` refuses a path under one; floor fact 5 refuses acceptance of a slice that changes one, which is mechanical but sees Git-visible files only. A plain entry naming a directory covers everything below it. Commits a child inherits from a stopped head, and the Campaign Manager's own merges, are outside fact 5, so they are the Campaign Manager's judgement.
- `campaign-preflight` (see [CLI](#cli)): the checks a Campaign Manager makes first at every reconcile and an owner makes before the first launch, from the brief's pins and the product repository, with no run token. The owner runs it in two steps: `--owner` reports what is merely not done yet as `todo`, and `--commit` does those todos, commits the dossier, checks again as the Campaign Manager will and writes the brief's digest into the launcher file.
- A private tmux socket per child (`--socket`, default `pm-child-<b>-<hex>` with `<b>` cut to 32 characters), shared by the child PM and every Developer it launches, so `stop-child` ends the child and its Developer sessions together and a human can `tmux -L <socket> attach` to watch both.
- The question channel: a child PM writes `.pm/campaign/cm-question.md`, `wait-child` returns on it, and `answer-child` answers it, as `observe` and `answer` do for a Developer's `question.md`; `answer-child --note` sends the child a message when there is no question to answer.
- An optional OS sandbox (`--sandbox FILE` on `launch-child`, and on `init` for Mode B; `srt` on macOS, the toolkit's own `scripts/linux_sandbox.py` on Linux, with Slurm job submission on HPC hosts): the child's tmux server, and everything it starts, runs under the owner's pinned policy. [references/sandbox.md](references/sandbox.md) is its operator's guide and contract.

### Start a campaign

The owner's runbook; everything after the start is the Campaign Manager's, as [references/campaign-mode.md](references/campaign-mode.md) says. First, the steps no command does for you, once per product or machine:

1. Commit a protected-paths policy file in the product repository, on the campaign base the brief pins (`{"schema": 1, "protected_paths": [...]}`; a plain entry naming a directory covers its subtree), and record its SHA-256 (`shasum -a 256 <path>`) for the brief.
2. Trust the node worktree parent directory the brief names in every harness the campaign uses, so a new worktree launches without a trust dialog; a harness that asks per linked worktree rather than per parent (Claude Code 2.1.319 does) needs each node worktree path trusted before its launch, see [references/sandbox.md](references/sandbox.md) *Troubleshooting*.
3. To sandbox the children, write the `srt` base policy as [references/sandbox.md](references/sandbox.md) *Producing your policy* says, put it in the dossier as `sandbox.json` (step 1 below), and pin its SHA-256 in the brief's `## Sandbox` section; otherwise write `- none` there. `campaign-preflight` checks the pin, and `launch-child` refuses an unsandboxed launch while it is in place (both mechanical toolkit checks).
4. Install `implementation-plan` and `orchestrator` beside `project-manager` in the Campaign Manager's harness: it writes node plans with the first and runs plan reviews and task nodes through the second.
5. Run [Verify campaign mode](#verify-campaign-mode-no-real-model-2-minutes) once on this machine.

Then, for each campaign:

1. Write the dossier from [references/dossier-template.md](references/dossier-template.md), in a directory outside the product repository: `brief.md`, `work.md`, `evidence.md`, `decisions.md` and the template's `.gitignore`, which keeps the orchestrator's run directories out of the commit. The brief's `Results root` line names the directory `stop-child --archive` copies each node's outputs to, outside the product repository, the dossier and the node worktree parent. When node worktrees need git-ignored scaffolding (data links, a virtualenv link), write it as `setup.sh` there too and pin its SHA-256 in the brief's *Worktree setup* section, and add the `sandbox.json` of one-time step 3 when you sandbox. The dossier needs no git repository yet.
2. Copy the campaign launcher from [references/campaign-mode.md](references/campaign-mode.md) into a file beside the dossier, not inside it (`campaign-preflight` refuses that), and fill in everything but the digest, including `Created from`, any existing checkout of the product repository.
3. Run `python3 <toolkit>/skills/project-manager/scripts/pm.py campaign-preflight --owner --launcher <launcher file>`. It performs no setup and no commit: what is merely not done yet prints as `todo`, with what `--commit` will do about it, and a real problem prints as `FAIL` with its fix. Fix every `FAIL` and run it again; when only `todo`s remain it ends `ready` and exits 0. Read `brief.md` once more as the contract: approving it is the owner's act, and the next step freezes it.
4. Run the same command with `--commit`. It creates the integration checkout at the campaign base (sparse, without the brief's `product:` paths) and the directories, commits the dossier, checks again exactly as the Campaign Manager will at its first reconcile, and only if that passes writes the brief's digest into the launcher file. It commits with your git identity (`user.name` and `user.email` must be set; git's own error is printed otherwise). Running it again is safe, but after the first commit it commits whatever the owner files then hold and writes a new digest, re-freezing the brief: run `--owner` alone first and read its todo, which names every file `--commit` would commit.
5. Start the Campaign Manager from a shell without the product's virtualenv (every seat inherits it), in the dossier, with the launcher file as its prompt. For Claude Code: `claude --model <full model id> --effort <level> "$(cat <launcher file>)"`; any other harness works by pasting the file's contents. A restart is the same step from the same shell: the Campaign Manager reconciles from the dossier, and for a sandboxed child the sandbox temp dir lives under that shell's `TMPDIR`, so a `stop-child` run under another `TMPDIR` leaves it behind.

A campaign-specific owner note holds only what this runbook cannot: why the campaign exists, its order among others, the brief's choices worth the owner's eye, and what is untested. It links here for the procedure instead of restating it.

## Requirements

- Python ≥ 3.13 (`PurePosixPath.full_match` drives authorized-surface matching; `pm.py` refuses older interpreters)
- `git` 2.31 or newer (`init` records the repository name with `git rev-parse --path-format=absolute`), and 2.35 or newer for a campaign whose brief has `product:` paths (the first release whose `git sparse-checkout set` takes `--no-cone`); `tmux`
- At least one supported coding CLI for the Developer seat: `codex`, `claude`, `copilot`, `opencode`, or `qwen` (or any command via `--harness-command`)
- Optionally a reviewer CLI (`codex`, `claude`, `copilot`, `opencode`, `qwen`) for PM-commissioned reviews
- A repository without submodules: repositories with submodules (gitlinks) are not supported, and every host-side `status` on a repository a sandbox can write refuses them (toolkit check; `campaign-preflight`'s `status` on the dossier, which the toolkit grants no sandbox a write to, is the one exception), because `git status` executes a submodule's configuration on the host; see [references/sandbox.md](references/sandbox.md)
- Optionally, for a sandboxed run (`init --sandbox`, `launch-child --sandbox`): on Linux, bubblewrap and a kernel with Landlock ABI 6 (`python3 -I scripts/linux_sandbox.py check` says); on macOS, Anthropic's `srt` (`npm install -g @anthropic-ai/sandbox-runtime`) on `PATH`, Node 22.12 or newer to run it, and ripgrep, which `srt`'s README lists for macOS; see [references/sandbox.md](references/sandbox.md)

All five supported harnesses are equally eligible for either seat; the operator chooses what fits the plan. Profiles encode factual CLI differences only, and the two seats differ because they launch different commands. Qwen exposes no interactive effort override, so `--effort` fails closed for its Developer seat rather than being silently ignored. OpenCode takes effort as the model's variant (`provider/model#effort`), in both seats, so it needs a named model; PM checks the variant against the model's inventory before launching, refusing an unsupported variant, an unnamed model, or an unreadable inventory. OpenCode's TUI has no model flag, so the Developer seat's model goes in as inline configuration (`OPENCODE_CONFIG_CONTENT`), and readiness waits until the TUI shows that model before the prompt goes in. Every OpenCode launch adds `--standalone`, so the agent runs in a private server under the seat (inside its sandbox) rather than in OpenCode's shared background service.

Every **Developer** seat launches at its harness's fullest autonomy (codex `--dangerously-bypass-approvals-and-sandbox`, claude `--permission-mode bypassPermissions`, copilot `--allow-all`, opencode `--auto`, qwen `--yolo`). An unattended Developer has nobody to answer a permission prompt, so a prompt is a silent stall, not a safety feature. Reviewer seats are the deliberate exception: a reviewer emits a report rather than edits, so in an unsandboxed run codex, claude, and opencode reviewers keep their read-only modes. Inside a sandbox a harness's own sandbox cannot start, so `review` turns it off (Codex at `danger-full-access`, Claude Code's sandbox disabled); there a Mode B reviewer is kept read-only by the OS reviewer policy, and a Mode C reviewer is as the Mode C reviewer caveat in [references/sandbox.md](references/sandbox.md) says (see its *What enforces what* table).

**Run PM inside real process and filesystem isolation** — a container or VM, or the optional sandbox around the run's tmux server ([references/sandbox.md](references/sandbox.md)), which confines what the processes the run launches can write and reach. The harnesses no longer constrain what a Developer can touch outside the repository, and the floor cannot see it either (see *Trust model*), so a separate checkout is not containment: nothing stops a Developer reaching the rest of the host.

## CLI

All commands: `python3 skills/project-manager/scripts/pm.py <command> …`, run from inside the target repository (except `check-plan`/`init` and the campaign commands, which take paths). The campaign commands are only indexed here; what each does is in [references/campaign-commands.md](references/campaign-commands.md). Mutating commands need the run capability token (`--token` or `PM_RUN_TOKEN` in your environment).

| Command | Purpose |
|---|---|
| `check-plan --plan P [--repo R] [--policy FILE]` | "Is this plan runnable?" — errors fail closed (and end the output, so no summary follows an `ERROR:` line); otherwise it prints each slice's derived risk and why (`Slice 1: risk elevated (Risky surfaces touched: 'none. the slice adds one report')`, the value as normalised and cut at 60 characters, which shows that prose after `none` reads as touched), then lists the plan's sections outside every slice, which reach no seat; also runs automatically at init. `--policy` names a protected-paths policy file (see [run-state.md](references/run-state.md)): an authorized entry reaching a protected path is an error. `--repo` must be a git repository: it is resolved to the repository toplevel with `git rev-parse`, as `init` does, so a subdirectory works; a plan named `plan.md` at `<dossier>/nodes/<node>/` with `<dossier>/brief.md` present (a campaign node plan) also gets one `WARNING` naming each existing backtick-quoted file under the dossier but outside `nodes/<node>/` (a sandboxed child reads only its own node directory), skipping one that also exists in the node directory or in `--repo`; `--policy` without `--repo` prints `WARNING: --policy without --repo: the policy file is not checked for self-protection` (a warning never changes the exit code; plan defects still exit 2) |
| `init --repo R --plan P --harness H [--model M] [--effort E] [--model-tag TEXT] [--run-tag TEXT] [--pm-model TEXT] [--branch B \| --create-branch B] [--attest "Slice 1,…"] [--max-attempts N] [--reviewer-tools T,…] [--reviewer-model M] [--reviewer-effort E] [--harness-command CMD] [--policy FILE] [--sandbox FILE]` | set up the run; freezes the plan digest; prints the token once (refuses main/master by implicit default — pass `--branch`/`--create-branch`). Pass full model ids (for example `claude-opus-5-5`), never aliases: the ledger groups exact strings and an alias's meaning drifts. `--model-tag` is the run's default Developer tag, `--run-tag` labels the whole run and `--pm-model` names the model in the PM seat, which the run report and the leaderboard print because every (PM) column is that model's judgment (see [Ledger](#ledger)); a tag is trimmed, and a blank or multi-line tag, one containing `=`, or the reserved `untagged` is refused. `--policy FILE` freezes a protected-paths policy file's entries into run state: `init` refuses a plan whose authorized surface reaches one (as `check-plan --policy` does), `grant` refuses one, and floor fact 5 fails on a change to one; the file is never re-read. `init` also freezes a campaign child's `.pm/campaign/exclusions.md` into run state, and refuses a child's worktree without a readable one ([references/run-state.md](references/run-state.md) *Exclusions*), and prints the frozen text's SHA-256. `--sandbox FILE` (macOS with `srt` on `PATH`, or Linux) makes the run sandboxed: it validates the `srt` base policy and derives the run's policies, refusing one that defeats the boundary before any run directory or branch exists (`--create-branch` leaves none), records it in `run.json` with its SHA-256 and the run's socket `pm-run-<run id>`, writes the derived policies and record to the run's control directory, and prints `sandbox: control dir <path>` before the token line and `export PM_TMUX_SOCKET=pm-run-<run id>` after it; every command that drives the run's tmux server refuses until that export is in place ([references/sandbox.md](references/sandbox.md) *Mode B: a sandboxed run* lists them), `start-slice` runs the Developers on that server under `srt`, `review` wraps each reviewer in its own `srt`, and the run end tears the server down. See [references/sandbox.md](references/sandbox.md) for the refusals, the derived policies and the teardown. |
| `status [--report] [--run ID]` | where are we? prints the run's `recorded event span` (last recorded activity, not wall-clock now — `status` logs no event); `--report` regenerates `run-report.md`, whose header carries total run time with its endpoints |
| `approve --slice ID --reason TEXT` | record a **human** approval for a plan-gated slice |
| `grant --slice ID --path PATH --evidence TEXT [--run ID] [--token T]` | extend the in-flight slice's effective authorized surface by one exact file path on recorded evidence; ratchets the slice to elevated **and stales every review already recorded for it**, so both mandatory reviews must be re-commissioned after the last grant. Refused, not warned, on a directory, glob, or dependency/lockfile/license/whole-repo-shaped path — isolate those into their own approval-gated slice |
| `start-slice [--model M] [--effort E] [--model-tag TEXT] [--risk elevated] [--reviewer-tools T,…] [--harness-command CMD]` | launch (or relaunch) the next eligible slice in a fresh tmux session (`--model-tag` overrides `init`'s for this launch only; a later launch without it falls back to the run default); a relaunch of a live slice, including resume after `stop`, is refused by the judgment gate until the current submission is judged (see [SKILL.md](SKILL.md#developer-and-reviewer-judgments)). Pass full model ids (for example `claude-opus-5-5`), never aliases: the ledger groups exact strings and an alias's meaning drifts. |
| `observe [--wait N] [--seen-marker TEXT …]` | evidence: liveness, pane tail, result presence, and any interactive-dialog marker on the **visible** pane; a wait returns early only on session death, `result.json` appearing, `question.md` (the Developer's open question) appearing, or such a marker (never a mere pane change; a marker directly preceded by a quote character is a command echo or quoted prose, not a dialog, and never ends a wait), and reports elapsed wait time. An open question's text is printed between `--- question ---` and `--- end question ---` lines, each line prefixed with `\|` and a space and stripped of C0 control characters other than tab, capped at 40 lines and 4096 bytes with a truncation marker line. The marker is a signal for PM to weigh, not a verdict — see [SKILL.md](SKILL.md) *Reading the pane*. `--seen-marker TEXT` (repeatable) names a dialog marker's matched literal that no longer ends the wait, because PM has read it and it is part of the pane's ordinary output; it is still printed on return, and any other marker ends the wait as before |
| `send --text T --reason R` | one-line nudge into the live session (refused while an interactive dialog marker is on the visible pane, so a blind Enter cannot answer a real dialog; a pre-typing refusal may be re-issued once ordinary output clears, but `TypedNotSubmitted` means the line is already in the input and must not be re-issued). Ends with `delivery: confirmed \| unconfirmed` (whether the visible pane changed after the Enter). Costs nothing |
| `answer --text TEXT [--run ID] [--token T]` | answer the Developer's open question (`question.md` in the slice artifact directory, which `observe --wait` returns on): writes `answer-<n>.md` with the text verbatim, archives the question as `question-<n>.md`, and sends a one-line pointer to the answer into the live session behind `send`'s dialog guard. Costs nothing, ends with the `delivery:` line, and records an `answer` event with the full text (`{delivery: "unconfirmed"}` when the pane did not change). Refused when no question is open, once `result.json` exists (use `finalize --steer`), with no live session, on blank text, and after the attempt budget is exhausted. On `TypedNotSubmitted` both files stay in place and the `answer` event is still appended, marked `delivered: false`; on any other send failure the question is restored (never over a fresh `question.md`), the answer file is removed, and any cleanup leftover is named in the error |
| `finalize` | run the seven-fact floor, collect evidence, and print the captured pane tail (decides nothing) |
| `finalize --accept "reasoning" \| --steer "correction" \| --stop "reason" --cause plan\|developer\|environment [--risk elevated]` | PM's recorded decision; accept requires a passing floor (+ both fresh reviews when elevated) and prints the pane tail, since the acceptance reasoning must state what it showed; steer costs an attempt. All three are refused by the judgment gate, naming every gap, until the current submission has a current Developer judgment, a rating for every intact review of it, and an order for every code panel (see [SKILL.md](SKILL.md#developer-and-reviewer-judgments)) |
| `review --slice ID --skill drift-audit\|code-review [--tool T] [--model M] [--effort E] [--model-tag TEXT] [--timeout N] [--fallback "T M [E]"] [--adjudicated TEXT …] [--adjudicated-file PATH]` | commission an independent review pinned to `before_head..HEAD` (`--tool` ∈ codex/claude/copilot/opencode/qwen); prints the report path, stderr path, and reviewer process-group id at launch, before waiting. Blocks until the reviewer exits; a timeout, a non-zero exit, an empty (or whitespace-only) report or a report with no verdict (no `Verdict` label, as `code-review` and `drift-audit` write it, with PASS, PASS WITH RISKS, FAIL or BLOCKED in its section: a reviewer that stopped part-way and exited 0; a verdict-presence check only, kept permissive because a false rejection costs more than a false acceptance: a drift audit cut off after its gate passes it, and so does prose that withholds a verdict inside a verdict section, or a bare `Verdict:` line in a code review's Authorization Status; in a code review a verdict labelled `authorization` or `drift audit` is another report's gate and does not count; PM reads the report) is a failed review, recorded as `review-failed` with its class (`limit`, `auth`, `capacity`, `timeout`, `empty`, `incomplete` for the missing verdict, or `exit <N>`, read heuristically from the reviewer's stderr) and no review. A failure a wait may clear is re-commissioned once on the same seat after 60 s; then, or at once for a usage limit or login failure, the review goes once to the `--fallback` seat (one quoted `"<tool> <model> [<effort>]"`) when one was given, so a call makes at most three commissions and fails, listing each one's class and stderr, only when all have failed; `--timeout` (default 3600s) kills its process group and fails closed, as a backstop against a hang rather than a cadence — raise it for a slow cold local model. Pass full model ids (for example `claude-opus-5-5`), never aliases: the ledger groups exact strings and an alias's meaning drifts. A recorded review's stated verdict is printed (`verdict: …`), stored with it and listed beside it in the assessment: it is information quoted from the report, never a gate. `--model-tag` labels this commission's Reviewer configuration in the ledger. `--adjudicated` (repeatable) names rulings PM already settled so a reviewer stops re-raising them — it bounds attention only, still gets a full dissenting finding from a reviewer that disagrees, and the rendered prompt is persisted for audit. `--adjudicated-file PATH` reads the same kind of ruling one per line (blank/`#` lines skipped) and combines with any `--adjudicated` flags, file lines first — reuse one file byte-for-byte across a panel's commissions instead of retyping a ruling per call, since `judge-reviews`' panel comparison refuses a ranking the moment two commissions' adjudication text differs by even a word |
| `judge-reviews --file INPUT [--run ID] [--token T]` | record PM's 0–2 rating for a drift or code report (with an optional `confirmed` count of defects PM confirmed in it), or a separate code-panel order/ties in signed state; see [references/review-judgments.md](references/review-judgments.md) |
| `judge-developer --file INPUT [--run ID] [--token T]` | record PM's 0–2 rating for the current Developer submission before its decision, retaining submission identity and evidence context; corrections explicitly supersede earlier judgments |
| `notes --append TEXT \| --set TEXT [--run ID]` | update the run's curated `notes.md` — writes the state-dir original then re-mirrors; never hand-edit the `.pm/` mirror |
| `stop --reason R [--slice-status stopped] [--scavenge]` | end the run preserving evidence; `--scavenge` sweeps sessions even with state destroyed, but with no run id and state that cannot be read it kills every `pm-*` session on the tmux server, including a live Developer's, so it is for a run whose state is gone, never for cleanup inside another run |
| `launch-child --repo R --base REF --branch B --worktree PATH --prompt-file FILE --harness H […]` | campaign mode: create a node branch and worktree and launch a child PM there. [Full contract](references/campaign-commands.md#launch-child). |
| `campaign-preflight (--launcher FILE \| --dossier PATH --repo PATH --integration-branch NAME […]) [--digest HEX \| --owner [--commit]] [--host NAME]` | campaign mode: the mechanical half of reconcile, for the Campaign Manager at every start and the owner before the first launch. Exits 1 on any `FAIL`. [Full contract](references/campaign-commands.md#campaign-preflight). |
| `wait-child --worktree PATH [--wait N] [--seen-marker TEXT …]` | campaign mode: evidence on the child PM, never a decision. Exits 0 once the manifest loads, unless a signal file is planted (exit 2). [Full contract](references/campaign-commands.md#wait-child). |
| `answer-child --worktree PATH (--text TEXT \| --redeliver \| --follow-up TEXT \| --note TEXT)` | campaign mode: answer the child PM's open question, or send it a further message. [Full contract](references/campaign-commands.md#answer-child). |
| `stop-child --worktree PATH --reason TEXT [--archive PATH]` | campaign mode: end a child PM and its Developer sessions; with `--archive`, keep its record and remove its worktree. Exits 2 on a refusal, a surviving server, or an incomplete teardown or archive. [Full contract](references/campaign-commands.md#stop-child). |
| `dossier add-decision\|add-evidence\|set-head\|counts --dossier PATH …` | campaign mode: the dossier's mechanical writes, and one read, so the Campaign Manager never numbers or stamps by hand. [Full contract](references/campaign-commands.md#dossier). |
| `review-plan --node PATH --repo PATH --seat "TOOL MODEL [EFFORT]" [--results PATH] [--timeout N]` | campaign mode: run the next plan-review round of a node through the orchestrator. [Full contract](references/campaign-commands.md#review-plan). |
| `task-node --record DIR --repo PATH --seat "TOOL MODEL [EFFORT]" --task FILE […]` | campaign mode: run one read-only task node through the orchestrator. [Full contract](references/campaign-commands.md#task-node). |
| `ledger render [--out PATH] [--run-tag TEXT …] [--model-tag TEXT …]` | render every per-run ledger file under the ledger directory (every `<host>/*.json`) into one markdown leaderboard, by default `leaderboard.md` in the ledger directory; `--run-tag` (repeatable) keeps only runs carrying one of the tags, and `--model-tag` (repeatable) shows only the rows whose identity carries one of the model tags, recorded or given by the owner's `model-tags.json`, every figure staying the full board's, writing `leaderboard-<tags joined by +>.md` when filtered; needs no run and no token; exits 2 when there are no files, no run carries any of the given run tags, or no row carries any of the given model tags, naming the directory searched |
| `ledger tag RUN_ID [--run-tag TEXT] [--pm-model TEXT] [--model-tag OLD=NEW …]` | retag a finished run's per-run ledger files in place, every host copy at once: `--run-tag` sets the run tag, `--pm-model` the PM model, and each `--model-tag` (repeatable; all renames apply together, so a swap works) renames a model tag on every Developer and review, `untagged` as OLD selecting those with no tag; needs at least one flag, no run and no token; refuses before writing anything on an unknown run, an OLD that matches nothing, a malformed form or a host folder it cannot list, and restores the copies already rewritten if a write fails. See [references/model-ledger.md](references/model-ledger.md) |

The attempt budget defaults to 10 per slice — the initial launch plus ten steers or relaunches. Lower it at `init` (`--max-attempts N`) for a strong Developer model where you want autonomy measured tightly; a slice that needs more than 10 rounds is itself the finding, and the human should see it rather than have more budget granted. Weak or unproven Developer models fail by exhausting the budget, not by shipping bad code. `status` and `finalize` print attempts against the ceiling so the PM can pace steering decisions without reading `run.json`.

Exit codes: 0 success; 1 = a `finalize` refusal — a floor fact failed, or `--accept` was refused for another recorded reason (e.g. a missing or stale mandatory review on an elevated slice), or a `campaign-preflight` that printed a `FAIL`; 2 = error/refusal, or the judgment gate (integrity failures are prefixed `INTEGRITY:` and are terminal — start a new run).

If a harness displays a directory-trust or permission prompt, the PM stops and leaves that approval to the human. The human may configure trust through the harness's own supported mechanism, then rerun `start-slice`; the PM must not acknowledge the dialog with `tmux send-keys` or change user-global harness configuration itself, with one exception: a directory-trust entry the human has permitted it in advance to add for a path it knows it will need (and, at a campaign's close, to remove), which its launcher gives or has it ask for as a first duty (the entry's shape is in [references/sandbox.md](references/sandbox.md) *Troubleshooting*). Autonomy flags do not clear a folder-trust dialog — Copilot still asks on a folder it has not been told to remember — so that one stays a human decision.

## Optional: the poll guard (Claude Code PM seat)

`hooks/pm-poll-guard.py` is an optional cost guard for a PM seat running in Claude Code. A PM session backgrounds long commands — a Developer wait, a commissioned review, a test run — then goes looking to see whether they finished. Claude Code already re-invokes the agent when a background command exits, so the looking is redundant, and each look costs a full model round-trip that resends the entire conversation. These are harness calls, not PM commands, so the toolkit itself cannot see or bound them; the guard has to live in the harness.

It denies two shapes, one per tool. Both require `.pm/` in the session's working directory, so nothing outside a PM run is affected, and it fails open on any unexpected input or error — it bounds spend, and can never strand a run.

**`Read`** — a re-read byte-identical to the file's previous read: provably no new information. The first read of a file, and any read returning new content, still pass. The path must match Claude Code's scratchpad task-output layout (`.../claude-<uid>/<project>/<session-uuid>/tasks/<id>.output`), which a repository's own `tasks/` directory cannot.

**`Bash`** — a **backgrounded** command that waits and then inspects a PM artifact. Backgrounding it is itself the waste: it schedules a second completion notification for a target that already has one coming. The forms it refuses are hand-rolled waiters:

```sh
until [ -s .../tasks/<id>.output ]; do sleep 30; done; ...
until grep -qi "^## Verdict" .git/pm/<run-id>/slices/slice-002/review-4-drift-audit-opencode.md; do sleep 60; done
until [ -f .pm/runs/<run-id>/slices/slice-003/result.json ]; do sleep 60; done
```

The rule keys on the wait and the target, never on the inspector — the inspectors vary (`grep`, `cat`, `head`, `git log`, `test`, `tail`, `ls`), so an allowlist of "reading" commands would miss most of them. Commands invoking `pm.py` are exempt: `observe --wait` and `review` are the toolkit's own legitimate waiters, and `review` launches the very reviewer it waits on.

A **foreground** wait is always allowed. It blocks the turn but spawns no extra wake, and it is the right tool when no notification is genuinely coming — after a session resume, say. The deny message says so, so the escape hatch is always one edit away.

Install:

```sh
cp skills/project-manager/hooks/pm-poll-guard.py ~/.claude/hooks/
```

then add to `~/.claude/settings.json` (merging with any existing `hooks` block):

```json
"hooks": {
  "PreToolUse": [
    {
      "matcher": "Read",
      "hooks": [
        { "type": "command", "command": "python3 ~/.claude/hooks/pm-poll-guard.py", "timeout": 10 }
      ]
    },
    {
      "matcher": "Bash",
      "hooks": [
        { "type": "command", "command": "python3 ~/.claude/hooks/pm-poll-guard.py", "timeout": 10 }
      ]
    }
  ]
}
```

Installing only the `Read` matcher is supported and still worth doing; the `Bash` matcher is what closes the hand-rolled-waiter route around it. Use an absolute path if your harness does not expand `~`. The guard keeps a per-session digest stamp under `~/.claude/hooks/.pm-poll-guard/`; delete that directory any time. Other harnesses in the PM seat have no equivalent, and the run works without the guard — it costs more.

### The pane is PM's read, not a fact

No floor fact examines the pane, so the toolkit's job is to make PM's own read unavoidable and its result durable: `finalize` prints the captured tail on every path that records an assessment — the bare evidence run, `--accept`, and `--stop` — and [SKILL.md](SKILL.md) requires the acceptance reasoning to state what it showed. That sentence in `assessment.md` is the audit trace — a PM that skipped the read is visible in the record instead of merely unmeasured. Deliberately absent is any check that the reasoning *mentions* the pane: scanning PM's prose for a keyword would be the same defect as the fact this replaced.

The one scan that remains guards PM's own keystrokes, and is not a verdict on the run. `send_prompt`/`send_line` send text, then Enter, then a second Enter after a settle — and if the first Enter surfaces a trust or credential dialog, the second would answer it. That window is sub-second and inside one call, so no PM turn can interpose and it has to be code. It matches literal dialog strings on the **visible** pane only, names what it matched, and is not overridable: a marker literal cannot distinguish a log line from a real dialog, so no comparison is allowed to authorize a keystroke. A failed safety capture also refuses the Enter instead of reading as a clear pane. If a false match happens before typing, visible-pane scoping lets ordinary output scroll away and PM re-issue; after `TypedNotSubmitted`, the text is already in the input and the safe routes are relaunch, stop, or human cleanup — never a blind retry.

### What the toolkit does instead of guarding

Wait *length* is the PM's judgement, not the hook's business, so the toolkit advises rather than refuses: when `observe --wait` elapses with no session-death, result, `question.md` (the Developer's open question), or dialog-marker signal, it prints a note suggesting a longer wait or an action instead. It never changes the exit code. The wasteful pattern is repeating a too-short wait rather than re-polling an answered question, so the note nudges toward waiting once, longer.

## Layout: who owns what

- **`<git-dir>/pm/<run-id>/`** — authoritative state (`run.json`, HMAC-authenticated) and every PM-authored original (assessments, reviews, notes, report — plain files, protected by living outside the worktree, not by the MAC). See [references/run-state.md](references/run-state.md).
- **`<repo>/.pm/runs/<run-id>/`** — the human-facing mirror of PM artifacts plus Developer-authored evidence (`result.json`, `validation.md`, pane captures, diffs, prompts). Self-ignoring via `.pm/.gitignore`; the host's reads and writes there are guarded against planted links ([references/run-state.md](references/run-state.md)). The boundary, precisely: PM's records and decisions live in the controller originals and are never read back from this mirror — but Developer-authored evidence here (`result.json`, `validation.md`) *is* input to the floor and to PM's assessment. Vandalizing it damages the Developer's own case and fails the slice closed (floor fact 4); it can never forge an acceptance or alter PM state.
- Per slice: `prompt.md` (the rendered authorization), `steer-attempt-<n>.md` (each `finalize --steer` correction, verbatim — PM injects only a one-line pointer to it, so a long or multi-line correction cannot be truncated or split by a harness TUI), `pane-live.txt`/`pane.txt`, `status-before/after.txt`, `diff.patch`, `validation.md`, `result.json`, `question.md` (the Developer's open question, which rotates into `attempt-<n>/` with the attempt that asked it), `question-<n>.md` and `answer-<n>.md` (each answered question and `pm answer`'s verbatim answer, numbered across the slice), `attempt-<n>/` for superseded launches, `assessment.md` + `review-*.md` mirrors, and `review-*-prompt.md` — the exact prompt each reviewer was commissioned with, so any PM adjudication that narrowed a review is visible to the human rather than inferable only from what the report omits.

## Ledger

Each run writes one ledger file, `ledger/<host>/<run-id>.json` beside this README or under `PM_LEDGER_DIR` (an absolute path outside the supervised repository; the test helpers and the walkthrough below always set it, so trial runs never reach the real ledger). The file is derived from signed state after every command that carries the run token, is never edited by hand except through `ledger tag`, and a failed write is loud but never blocks a command. `ledger render` turns every run's file, from every host, into one leaderboard. How the models are scored, what the columns mean, tags, sharing a ledger between machines and the common situations are in [references/model-ledger.md](references/model-ledger.md); the file shape is in [references/run-state.md](references/run-state.md).

## Trust model, honestly

Mechanical and non-waivable: the seven floor facts (frozen plan digest; repo/branch identity; recorded approvals; result presence/identity; changed files ⊆ effective surface (frozen plan surface + recorded grants), and no change to a frozen protected path; commit ancestry and branch head; clean worktree). Every one is a property of repository state. Everything semantic — is the change good, is the evidence sufficient, does what the pane shows mean this run must stop — is the PM agent's recorded judgement; read the assessments.

Known limits, inherited and stated: the floor sees final Git-visible worktree state only (ignored files, Git hooks/metadata, write-then-revert effects, and anything a Developer writes outside the repository escape it — containment is your sandbox around the run, not the harness); dependency/license/side-effect stops rest on the Developer contract's explicit prohibition (`references/developer-prompt.md`), plan-level surface exclusion, and the operator's sandbox, with PM's pane read catching only a harness that actually prompts — and Developer seats launch at full autonomy, so often none does; role authority is capability-token-raised, not OS-enforced — Developer sessions launch with `PM_RUN_TOKEN` unset and a tmux server PM starts never carries it in its global environment, but a same-user process that steals the token or subverts the PM agent is outside the threat model; `attested` slices are operator narration; PM-seat quality is load-bearing — a weak model in the PM seat weakens the judgement layer itself.

With a sandbox (`init --sandbox`, `launch-child --sandbox`), the containment line moves from "your sandbox around the run" to the OS boundary [references/sandbox.md](references/sandbox.md) describes: writes outside the effective policy's grants (the derived and operator-granted paths, plus `srt`'s implicit `~/.npm/_logs` and `~/.claude/debug`), reads of the operator's `denyRead` paths, and egress to unlisted hosts are refused by the kernel and `srt`'s proxy for every process the run's tmux server starts. What stays outside it: reads not on the operator's `denyRead` list, which stay allowed; what a harness sends to its model provider; the host-side PM, Campaign Manager, setup script and task delegates, which run unsandboxed; and whether the operator's grants are sensible. That file's enforcement table and limitations name the layer for each, and the rest of what stays outside.

## Privacy & sensitive artifacts

Everything stays local; the toolkit phones nowhere. A campaign whose brief names remote hosts is the exception its owner chooses: node branches and archived runs, panes included, are pushed to the brief's transfer remotes (a pane may show the child's run token, which nothing accepts by then: the archive ends by removing the node worktree and its run state), and site agent messages cross the brief's channel ([references/campaign-mode.md](references/campaign-mode.md) *Remote hosts*). Captured artifacts can contain secrets your repo or shell exposed:

| Artifact | May contain |
|---|---|
| `pane*.txt` | anything printed in-session: code, env values, echoed secrets |
| harness-side transcripts (e.g. Claude Code's own session files — the toolkit passes `--session-id` but does not copy them into `.pm/`) | full session content, stored under the harness's home directory |
| `diff.patch`, `review-*.md`, `review-*-prompt.md` | repository code, including sensitive files inside the surface; the prompt copies also embed the plan's slice contract and the review skill's bundle |
| `validation.md`, `result.json` | command output the Developer chose to record |
| `prompt.md`, `steer-attempt-<n>.md` | the plan's slice contract, a campaign's Exclusions text (which names the owner's private paths; `review-*-prompt.md` and `run.json` hold it too), and whatever PM wrote into a correction |
| `.pm/campaign/pane*.txt`, `.pm/campaign/launcher.md`, `.pm/campaign/exclusions.md` (in a campaign child's worktree) | the child PM's pane, which shows its own `PM_RUN_TOKEN=` line from its `init` (authorizing only that child's run state), whatever the Campaign Manager wrote into the launcher, and the brief's Exclusions text, which names the paths the owner keeps private |
| `validation/<node>/` in a campaign dossier (copies of a child's pane, questions, answers and `child-result.json`) | the same content as the originals; the pane shows the child's `PM_RUN_TOKEN=` line, a low exposure because that run's state root is deleted with the worktree |

Clean up with your normal tools when a run is done; `.pm/` and `<git-dir>/pm/` are plain directories. Never commit `.pm/` (it self-ignores) and never share the run token — it authorizes state writes.

## Verify your setup (no real model, ~1 minute)

From an empty scratch directory (in an interactive zsh, the macOS default, run `setopt interactive_comments` first, or the `#` comments are read as arguments):

```sh
git init -q -b main trial && cd trial && git commit --allow-empty -q -m base
cat > ../trial-plan.md <<'PLAN'
## Slice 1: hello file

### Intended Change
- Create hello.txt containing "hello".

### Acceptance Criteria
- Outputs: hello.txt with the single word hello
- [ ] hello.txt contains the single word hello

### Authorized Surface
- Files allowed to change:
  - hello.txt

### Explicit Non-Goals
- Nothing else.

### Risk Flags
- Risky surfaces touched: none
- Approval needed before implementation: no
- Difficulty: easy

### Validation Plan
- Commands to run: cat hello.txt

### Rollback Path
- Revert the commit.
PLAN
cat > ../fake-dev.sh <<'FAKE'
#!/bin/sh
echo "fake developer starting"; sleep 3
echo hello > hello.txt && git add hello.txt
git -c user.name=dev -c user.email=dev@local commit -q -m "Slice 1: hello file"
echo "ran: cat hello.txt -> $(cat hello.txt)" > "$PM_SLICE_ARTIFACT_DIR/validation.md"
printf '{"slice":"%s","status":"done","summary":"created hello.txt","notes":"trial run; nothing to carry forward"}\n' "$PM_SLICE_ID" > "$PM_RESULT_PATH"
cat -
FAKE
PM=<path-to>/skills/project-manager/scripts/pm.py
python3 $PM init --repo . --plan ../trial-plan.md --harness fake --create-branch pm-trial --harness-command "sh ../fake-dev.sh"
export PM_RUN_TOKEN=<the token line init printed>
export PM_LEDGER_DIR=$PWD/../trial-ledger   # keep the trial out of the real ledger
export PM_TMUX_SOCKET=pm-trial   # a private tmux server, so nothing here can touch a real run
python3 $PM start-slice
python3 $PM observe --wait 30
python3 $PM finalize                       # expect: seven PASS lines
cat > ../developer-judgment.json <<'JUDGE'
{"schema_version": 1, "slice": "Slice 1", "origin_event_index": 1, "score": 2, "criteria_met": 1,
 "defects": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
 "reason": "Trial slice: hello.txt matches the contract and the floor passed 7/7."}
JUDGE
python3 $PM judge-developer --file ../developer-judgment.json   # origin_event_index: the launch event status names; criteria_met: a count (this plan has one criterion)
python3 $PM finalize --accept "Trial slice: diff creates hello.txt exactly per contract; validation output shows the expected content; floor 7/7; pane tail clear, no dialog or usage message."
python3 $PM status --report                # then read .pm/runs/<id>/run-report.md
```

You should see the floor pass 7/7, the acceptance land with an assessment, a run report you can read end-to-end, and the run's ledger file under `../trial-ledger/<host>/`. End the trial with `python3 $PM stop --reason cleanup`, which kills only this run's own sessions (it matches the run's id, never the `pm-` prefix), and then `tmux -L pm-trial kill-server` to remove the private tmux server.

## Verify campaign mode (no real model, ~2 minutes)

A model-free check of the child commands, a protected instrument, a brief's product exclusion, the dossier commands and the archive; the child PM is a fake. From an empty scratch directory (in an interactive zsh, the macOS default, run `setopt interactive_comments` first, or the `#` comments are read as arguments):

```sh
PM=<path-to>/skills/project-manager/scripts/pm.py
git init -q -b main product && cd product
mkdir instruments secret && echo 'print("T1")' > instruments/check_t1.py && echo 'no seat reads this' > secret/notes.md
echo '{"schema": 1, "protected_paths": ["instruments/"]}' > campaign-policy.json
printf 'output/\n' > .gitignore
git add -A && git commit -q -m "instrument, policy and an excluded path"
cd .. && git init -q -b main dossier && mkdir -p dossier/nodes/n1   # the dossier: a brief, and a node whose launcher is the fake's prompt
LEDGER=$PWD/ledger   # the brief and launch-child must name the same path
printf '# Brief: t\n## Allowed paths\n- Git-ignored output directories: `output/`\n- Ledger directory: `%s`\n## Sandbox\n- none\n## Exclusions\n- product: secret\n' "$LEDGER" > dossier/brief.md
{ echo '## Slice 1: edit the instrument'   # a node plan whose surface reaches the instrument
  for s in "Intended Change" "Explicit Non-Goals" "Validation Plan" "Rollback Path"; do printf '### %s\n- n/a\n' "$s"; done
  printf '### Acceptance Criteria\n- [ ] edited\n### Authorized Surface\n- Files allowed to change:\n  - instruments/check_t1.py\n'
  printf '### Risk Flags\n- Risky surfaces touched: none\n- Approval needed before implementation: no\n- Difficulty: easy\n'; } > dossier/nodes/n1/plan.md
cp dossier/nodes/n1/plan.md dossier/nodes/n1/launcher.md
cat > fake-child.sh <<'FAKE'
echo "fake child PM"; ls secret; sleep 3; echo "T1 first, or T2? I suggest T1." > "$PM_CM_QUESTION_PATH"
until [ -e "${PM_CM_QUESTION_PATH%/*}/cm-answer-1.md" ]; do sleep 1; done
mkdir -p output/n1 && echo "measured" > output/n1/result.txt
echo '{"status":"complete","run_id":null,"summary":"fake child done"}' > "$PM_CHILD_RESULT_PATH"
sleep 3600
FAKE
(cd dossier && git add -A && git commit -q -m "brief and node n1")   # launch-child refuses an uncommitted node directory
cd product
python3 $PM check-plan --plan ../dossier/nodes/n1/plan.md --repo . --policy campaign-policy.json   # expect: exit 2, ERROR ... reaches protected path 'instruments/'
launch=$(python3 $PM launch-child --repo . --base main --branch campaign/t/n1 --worktree ../n1 --prompt-file ../dossier/nodes/n1/launcher.md --harness fake --harness-command "sh ../fake-child.sh" --ledger-dir "$LEDGER")
echo "$launch"; SOCK=$(echo "$launch" | grep -o 'socket=[^ ]*' | head -1 | cut -d= -f2)   # the socket, from the launch line (a sandboxed launch prints extra lines); to watch an unsandboxed child, tmux -L $SOCK attach
ls ../n1/secret; git -C ../n1 status --short                # expect: No such file or directory, and a clean status (the sparse checkout)
python3 $PM wait-child --worktree ../n1 --wait 30      # expect: question present: yes
python3 $PM dossier add-decision --dossier ../dossier --title "n1 order" --actor CM --decision "T1 first" --grounds "the brief's order" --permission "Reading a defective plan; brief Targets"   # expect: D1: recorded
python3 $PM answer-child --worktree ../n1 --text "T1 first."
python3 $PM wait-child --worktree ../n1 --wait 30      # expect: result present: True (status=complete)
python3 $PM stop-child --worktree ../n1 --reason "trial done" --archive ../results   # expect: archive lines, then worktree removed: ... (branch campaign/t/n1 kept)
tmux -L $SOCK ls                                       # expect: no server running
ls ../dossier/validation/n1 ../results/n1/output/n1     # expect: campaign/ and the three capture files; result.txt
```

The policy file protects itself too, so `check-plan` reports `protected paths: 2`. Remove the scratch directory by hand; the node branch lives in its `product` repository.

Optional, with `claude` on `PATH` and credentials: the one thing the fake child cannot test is a real harness reacting to an answer. Launch a real one-slice child from the same fixture plan (`--harness claude`, a full model id, and a one-slice plan whose launcher tells the child to ask one question through `cm-question.md` before it starts), let it ask, answer it with `answer-child`, and confirm that the command prints `delivery: confirmed` and that the child's pane shows it acting on the answer. A `delivery: unconfirmed` line, or a pane that did not react, is the failure the stub suite cannot see; `answer-child --redeliver` is the recovery. Stop the child with `stop-child` and remove the scratch directory by hand.

## Maintainer map

`scripts/pm.py` (entry) → `pm_lib/`: `cli` (parsing/dispatch) · `plan` (parser, lint, risk derivation) · `state` (lite-2 authenticated state, events, report) · `git_ops` (facts + surface matching) · `floor` (the seven facts) · `sessions` (all tmux contact + interactive-dialog markers) · `profiles` (harness table) · `slice_ops` (command orchestration) · `review` (PM-commissioned reviewers) · `judgments` (signed Developer/reviewer ratings and panel comparisons) · `code_metrics` (line and complexity deltas stored at accept, via code-health) · `ledger` (per-window rows and the per-run ledger file) · `leaderboard` (reads every per-run file into the markdown leaderboard, and retags a finished run's files) · `prompts` (template rendering) · `preflight` (campaign-preflight's checks) · `dossier` (decision and evidence numbering, node head stamps) · `plan_review` (the plan-review round through the orchestrator, and the delegate run it shares) · `task_node` (the read-only task node) · `campaign` (child PM launch, watch, answer and stop) · `archive` (`stop-child --archive`'s capture of a stopped child before its worktree is removed). Tests in `tests/` use fake harnesses via `--harness-command`; tmux-dependent tests skip when tmux is absent. `pm_test_helpers` owns the shared fixtures — `PlanTestCase` (plain temp directory), `PmTestCase` (adds a git repo), `TmuxRunTestCase` (adds the session reaper and `init`/wait helpers), and the fake-harness builders — and pins `PM_TMUX_SOCKET` and `PM_LEDGER_DIR` so each test process drives its own tmux server and writes its own ledger, and it prepends a directory of stub `codex`, `claude`, `copilot`, `opencode` and `qwen` executables to `PATH` so no test can launch a real coding CLI. Modules are independent and safe to run in parallel.
