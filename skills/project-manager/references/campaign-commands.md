# Campaign Commands

What each campaign command does mechanically: what it takes, what it does, what it refuses, what a failure leaves and how it exits. When and why the Campaign Manager (CM) runs them is in [campaign-mode.md](campaign-mode.md); the short index of every command is the [README](../README.md#cli).

All commands are `python3 skills/project-manager/scripts/pm.py <command> …`. The commands here take paths, and need no run and no token.

- [launch-child](#launch-child)
- [wait-child](#wait-child)
- [answer-child](#answer-child)
- [stop-child](#stop-child)
- [campaign-preflight](#campaign-preflight)
- [dossier](#dossier)
- [What review-plan and task-node share](#what-review-plan-and-task-node-share)
- [review-plan](#review-plan)
- [task-node](#task-node)

## launch-child

Creates a node branch and worktree and launches a child PM there.

```sh
launch-child --repo R --base REF --branch B --worktree PATH --prompt-file FILE --harness H
  [--model M] [--effort E] [--socket NAME] [--harness-command CMD] [--setup FILE]
  [--sandbox FILE] [--ledger-dir DIR] [--host NAME] [--budget-raise D<n>]
```

### What it does, in order

1. Creates node branch `B` at the commit `REF` names, as a new linked worktree at `PATH`.
2. Appends the root-anchored line `/HANDOFF.md` to the worktree's git exclude file (`git rev-parse --git-path info/exclude`, which in a linked worktree is the product repository's `info/exclude`, so the line persists after the campaign) when neither `HANDOFF.md` nor `/HANDOFF.md` is already listed, then verifies with `git check-ignore` that the root HANDOFF.md is ignored, so the child PM's HANDOFF.md cannot fail floor fact 7. When an ignore rule overrides the exclusion (a committed `!HANDOFF.md`, say) the launch fails at setup.
3. Copies the prompt file to `PATH/.pm/campaign/launcher.md`.
4. Writes the dossier brief's `## Exclusions` text as written to `PATH/.pm/campaign/exclusions.md` (the literal `none` for a launcher under no brief); the child's `init` freezes it for every Developer and reviewer prompt.
5. Removes each `product:` path of the brief's *Exclusions* from the new worktree by a non-cone sparse checkout.
6. Runs `--setup`, when given: `sh` reads the bytes read and hashed at the check from an anonymous temporary file, with `$0` the script's path, inside the new worktree, in its own process group and without `PM_RUN_TOKEN`, output kept in `PATH/.pm/campaign/setup.log`. A non-zero exit, a ten-minute hang (which kills everything still in the script's process group) or a worktree left dirty outside `.pm/` fails the launch before any session exists, naming the branch and worktree left behind.
7. Refuses the launch, naming the branch and worktree left behind, when the worktree still holds a `product:` path after `--setup`.
8. Launches the child PM in a tmux session named `campaign-<b>-<hex>` on its own private socket (`--socket`, default `pm-child-<b>-<hex>`, where `<b>` is the branch with every character outside `[A-Za-z0-9_-]` replaced by `-` and cut to 32 characters). As soon as the session exists, its tmux server is marked with `PM_CHILD_WORKTREE=<worktree>` in its global environment (the ownership mark [`stop-child`](#stop-child) verifies) and the manifest `PATH/.pm/campaign/child.json` is written; its keys, `dossier_commit` and `node_dir` among them, are in [run-state.md](run-state.md).
9. Injects a one-line pointer to the launcher.

The child's environment carries `PM_TMUX_SOCKET` (so the Developers it launches share that server), `PM_CM_QUESTION_PATH` and `PM_CHILD_RESULT_PATH`, never `PM_RUN_TOKEN`.

### What it refuses before creating the branch or worktree

The Exclusions, setup-pin and budget refusals come first. The command then makes the campaign's ledger directory, empty, when it is absent (and on Linux, for a sandboxed launch, the shared ledger directories), so a later refusal in this list can leave those behind.

- An unresolvable repository or base.
- A base commit that tracks HANDOFF.md (a child PM's handoff must be untracked).
- An existing branch or path.
- An unreadable or blank prompt file.
- An unsupported harness without `--harness-command`, or a command that does not compose.
- A `--socket` that is blank, contains whitespace or `/`, is longer than 64 characters, or is `default` (the operator's own unscoped server).
- A socket (explicit or default) whose tmux server already hosts a session or cannot be listed (any tmux error other than no server on that socket), since `stop-child` kills the whole server.
- `tmux` or the harness executable not on `PATH`.
- With `--sandbox` on macOS, a `product:` path of the brief that would hide something the child must read, because the sandbox denies that name at any depth ([sandbox.md](sandbox.md#what-the-toolkit-adds-the-three-derived-policies)). What is protected: in the node worktree, `.pm/campaign/launcher.md`, `.pm/campaign/exclusions.md` and `.pm/runs`; the node directory's `plan.md` and `policy.json`; in the product repository's common git dir, `config`, `objects`, `refs` and the child's run state; in the toolkit checkout, `skills/project-manager/scripts/pm.py`, `scripts/pm_lib` and `references`; and, outside every grant, the Python interpreter and its library, `git` and `tmux`. An ordinary name such as `scripts`, `config`, `campaign`, `bin` or `lib` is therefore refused; the fix is a more specific path in the brief.
- A prompt file whose directory (`nodes/<node>/`) is inside a git repository and holds uncommitted or untracked files (the refusal names them; a prompt file in no repository is not checked).
- What the dossier brief requires (below).

### What the dossier brief governs

- `## Exclusions` must exist and not be empty (`- none` is accepted), and its product exclusions must be written as [dossier-template.md](dossier-template.md) gives them, or the launch is refused before anything is created, naming the brief.
- When `## Worktree setup` declares `setup.sh`, `--setup` is required and must be the pinned file.
- The brief must name this host's ledger directory (with `--host NAME`, that remote host's), and `--ledger-dir` must be it. The rules for that directory, the child's `PM_LEDGER_DIR` and what a sandboxed child may write and read there are in [campaign-mode.md](campaign-mode.md#launching-and-watching-a-child) *One ledger per campaign*.
- The `- Plan-node budgets:` line gives the `budget:` lines printed after the launch, a `WARNING:` when the launch reaches a limit, and a refusal when it would pass one without `--budget-raise D<n>`; how the count is made, what that option must name and where it is recorded are in [campaign-mode.md](campaign-mode.md#the-loop-and-its-rules) *Budgets*.
- When `## Sandbox` pins a policy, `--sandbox` is required and must match the pin's SHA-256.
- `--ledger-dir`, `--host` and `--budget-raise` are refused for a launcher under no dossier brief.

### Sandbox

With `--sandbox FILE`, after `--setup` the child's tmux server is started under `srt` (on Linux, the toolkit's own launcher) with the policy derived from that base policy and verified with two probes, and the child's session is created through it. The manifest gains a `sandbox` block, policy warnings print as `WARNING:` lines, and the `watch:` line becomes the attach-policy form, the only safe way to attach to a sandboxed child (operator discipline). The boundary, the refusals and the platforms are in [sandbox.md](sandbox.md): see [*The boundary*](sandbox.md#the-boundary) and [*Mode C*](sandbox.md#mode-c-a-sandboxed-campaign).

### What a later failure leaves

A failure after anything is created names the branch and worktree left behind; remove them by hand with `git worktree remove` and `git branch -D`. Once the session has started, cleanup is best effort: the command captures the child's pane to `.pm/campaign/pane.txt` when it can, kills the server, reports whether the kill was confirmed, and keeps any `child.json` already written.

### Output

- `watch: tmux -L <socket> attach -t <session>` (a bare `attach` lands on the most recent session, usually a Developer).
- `git dir: <absolute git dir of the new worktree>` (its last component is the worktree's registry name).
- `node dir: <path> at dossier commit <sha>`.
- The `budget:` lines, under a brief.

## wait-child

Evidence on the child PM, never a decision.

```sh
wait-child --worktree PATH [--wait N] [--seen-marker TEXT …]
```

### What it prints

- Liveness.
- `result present: True (status=…; unverified: written by the child)` for `child-result.json`.
- An open `cm-question.md`, between `--- question ---` and `--- end question ---` lines, each line prefixed with `|` and a space and stripped of C0 control characters other than tab, capped at 40 lines and 4096 bytes with a truncation marker line.
- Any dialog marker on the visible pane.
- One `child run <id>: status=… stop_reason=… (unverified: tokenless read)` line per `run.json` under the worktree's state root (`status=unreadable` for a bad file).
- The 40-line tail of the visible pane, which each poll also writes to `.pm/campaign/pane-live.txt`.

### Waiting

A wait polls every 2 seconds and returns early only on session death, the result file, the question file or a dialog marker, never on a pane change. A marker directly preceded by a quote character is a command echo or quoted prose, not a dialog, and never ends a wait. `--seen-marker TEXT` (repeatable) exempts a marker whose matched literal equals the text from ending the wait, as for `observe`; the marker is still printed on return.

### Exit code

Exits 0 once the manifest loads, with one exception: a planted symlink, hard link or non-regular file at `child-result.json` or `cm-question.md` is a refusal (exit 2, a `PmError`; toolkit check, `pm_paths`).

## answer-child

Sends text to a child PM: the answer to its open question, or a further message.

```sh
answer-child --worktree PATH (--text TEXT | --redeliver | --follow-up TEXT | --note TEXT)
```

### `--text`: answer the open question

As `answer` does for a Developer: writes `cm-answer-<n>.md` verbatim, archives the question as `cm-question-<n>.md`, and sends the one-line answer pointer behind `send`'s dialog guard.

- Refused with no live child session, no open `cm-question.md`, `child-result.json` present, or blank text.
- On `TypedNotSubmitted` both files stay in place. On any other send failure the question is restored (never over a fresh `cm-question.md`), the answer file is removed and any cleanup leftover is named in the error.
- A confirmed answer prints `delivery: confirmed`; when the pane did not change after Enter it prints `delivery: unconfirmed`.

### `--redeliver`: send the pointer again

Token-free and writes nothing: re-sends the pointer to the highest-numbered answer, once the CM has re-checked with `observe` or `wait-child` that the child did not react. Refused with an open `cm-question.md`, with `child-result.json` present, or with no `cm-answer-<n>.md` to re-send.

### `--follow-up TEXT`: more on a question already answered

For a child that acted on a partial answer: writes `cm-answer-<n>-followup-<k>.md` verbatim and sends the same pointer. Refused with no answer yet, an open `cm-question.md` (use `--text`), `child-result.json` present, or blank text. One that did not land is sent again with another `--follow-up`.

### `--note TEXT`: a message that answers no question

For a child waiting on something that will not signal: writes `cm-note-<k>.md` verbatim and sends a one-line pointer that says a note never widens the contract. Refused with no live session, an open `cm-question.md` (use `--text`), `child-result.json` present, or blank text.

## stop-child

Ends a child PM and its Developer sessions, and with `--archive` keeps its record and removes its worktree.

```sh
stop-child --worktree PATH --reason TEXT [--archive PATH]
```

### What it does, in order

1. Captures the child's full pane to `.pm/campaign/pane.txt` (for a dead pane, the placeholder `capture_text` returns).
2. Prints any reviewer process groups the child's `run.json` files record (read without a token). They run outside the child's tmux server, so verify and kill them by hand: `stop-child` never signals them.
3. Kills the child's tmux server, which ends the child and every Developer session on it, and prints the reason for the CM to record. It prints `killed tmux server <socket>` only when a re-probe confirms no server remains (and then removes the server's socket file, best effort, since tmux itself never does); otherwise it prints `tmux server <socket> still has sessions: …` and exits 2.
4. With `--archive`, archives the child (below).
5. For a sandboxed child, tears the sandbox down, and exits 2 when it cannot. What it removes and prints is in [campaign-mode.md](campaign-mode.md#sandbox) *Sandbox*, and the exit conditions and retry rules are in [sandbox.md](sandbox.md#teardown) *Teardown*.
6. With `--archive`, removes the worktree with `git worktree remove --force` and `git worktree prune`, keeping the branch, and prints `worktree removed: <path> (branch <b> kept)`.
7. Scans the process table (`ps`) for processes still running whose command line names the node worktree or the child's sandbox temp dir, which nothing else records once their parent has gone, and prints each (pid, start time, command) as left running, or `none found`, or that the scan could not be made when `ps` is denied. This is a heuristic over command-line text that signals nothing and does not change the exit status.

### What it refuses, killing nothing (exit 2)

The manifest is child-writable, so ownership is checked against the server itself: `launch-child` marks the child's server with `PM_CHILD_WORKTREE=<worktree>`, and it is refused when:

- a live server lacks this worktree's mark (one launched for another worktree, such as a later child's on a reused socket). This is mechanical; the mark guards against stale manifests and reused sockets, not a hostile child, since any process on that server can rewrite it;
- the manifest's socket is `default`;
- the server hosts any session not named `campaign-*` or `pm-*` (a bystander, such as an operator's own session).

The mark belongs to the server, so it outlives the child's own session, and a dead child's orphaned `pm-*` Developers can still be cleaned up. The command is safe to re-run: with the session already gone, an earlier `pane.txt` is kept.

### `--archive PATH`

`PATH` is a results root, created if absent and refused inside the worktree or the sandbox temp dir, which are removed after it. Once the server is gone and before the sandbox teardown, the child is archived into the dossier's `validation/<node>/`, and the brief's git-ignored output directories and the sandbox temp dir are copied to `PATH/<node>/`, one `archive:` line printed per step. An incomplete archive prints `archive: not completed (<reason>)`, keeps the worktree and the sandbox temp dir, and exits 2. What is captured, in what order, and the removal rule are in [campaign-mode.md](campaign-mode.md#the-loop-and-its-rules) *Cleanup*.

## campaign-preflight

The mechanical half of the CM's reconcile: the checks the CM makes at every start and the owner makes before the first launch, from the brief's pins and the product repository.

```sh
campaign-preflight
  (--launcher FILE | --dossier PATH --repo PATH --integration-branch NAME [--worktree PATH] [--harness NAME …])
  [--digest HEX | --owner [--commit]] [--host NAME]
```

The CM always passes `--digest`, and never `--owner` or `--commit`; `--owner` and `--commit` are the owner's.

### `--launcher FILE`

It replaces `--dossier`, `--repo`, `--integration-branch`, `--worktree` and `--harness`, and given together with any of them is refused. From the filled [campaign launcher](campaign-mode.md#the-campaign-launcher) it reads:

- `Dossier`, `Product repo` (the integration checkout, which it passes as `--worktree`), `Integration branch` and `Created from`. The repository checks run against `Product repo`, or against `Created from` while `Product repo` does not exist.
- The harnesses, from the `Child PM`, `Child seats`, `Task-node delegate`, `Plan reviewer` and `Acceptance auditor` lines: each a standalone word that is a supported harness name (`claude-sonnet-5-5` and `opencode-go/…` are model ids, not harnesses).

It refuses a launcher inside the dossier (the CM writes the dossier, and the digest the owner supplies must not sit where it writes), a missing or repeated line, a path that is not absolute, a value still holding `<…>` (the one `Brief digest:` line may be blank or hold the placeholder) and a seat line naming no harness.

### What it checks

The dossier:

- A git repository of its own, outside the product, whose local `core.excludesFile` is the null device, so that the owner's global excludes file does not apply and its own `.gitignore` decides what the record leaves out.
- `brief.md` and `setup.sh` committed and unchanged.
- `brief.md` with no `<placeholder>` left outside campaign vocabulary, and matching `--digest`.

The product repository:

- The integration branch exists, descends from the brief's pinned campaign base and tracks no HANDOFF.md at its head.
- The integration checkout, when given, belongs to the repository, sits at that head, is clean and holds none of the brief's `product:` paths: each is off disk at the checkout's top level, and its sparse patterns are of the form preflight sets (non-cone, `/*` first, only `!` patterns after it, one of them `!/<path>` or `!/<a directory above it>`). Anything else is a `FAIL`: for patterns of another form, with the `git sparse-checkout` command that replaces them and drops any other patterns the checkout had; a copy left on disk is the owner's to remove, preflight never changing an existing checkout. Inside an outer sandbox without `extensions.worktreeConfig` that one failure stands in for this check.

The brief:

- `brief.md` is valid UTF-8, and its `## Exclusions` section is present, not empty (`- none` accepted) and read as `launch-child` reads it.
- The committed policy file's SHA-256 matches its pin, hashed from the blob's bytes.
- `setup.sh` is present, non-blank and matches its SHA-256; it is then run in a throwaway detached worktree of the integration head with the code `launch-child --setup` uses, which must leave the tree clean, and only once the checks on whether the owner's files can be trusted have passed (the dossier's, the digest's and its place outside the product, among those before it); the sandbox and other pins are checked after it.
- The other pins, the toolkit pin and the ledger directory are described in [campaign-mode.md](campaign-mode.md#the-dossier) *The dossier* and [*One ledger per campaign*](campaign-mode.md#launching-and-watching-a-child).

The directories:

- The node worktree parent: absolute, present, writable.
- The brief's results root (`- Results root:` under *Allowed paths*): absolute, present, writable, and overlapping, as real paths, neither the dossier, the node worktree parent nor the integration checkout when given. This is an early warning only, since `stop-child --archive`'s own overlap guard stays authoritative.

The sandbox, from the brief's `## Sandbox` section:

- On macOS, under a pinned sandbox, a `product:` path that [`launch-child`](#launch-child) would refuse as hiding something the child must read is a `FAIL`.
- `ok sandbox: none` when it is absent or `none`.
- Otherwise `sandbox.json` tracked and unchanged, matching its pin, a valid base policy with each warning a `note`, the host's sandbox runtime available (`srt <version> on PATH` on macOS), and `ref packing is off in <repo>` (`gc.packRefs` and `maintenance.pack-refs.enabled` both `false`), a `todo` with `--owner`; cause and repair are in [sandbox.md](sandbox.md#troubleshooting) *Troubleshooting*.

The tools:

- `tmux` and each `--harness` on `PATH`.
- Harness trust is a note, since only a human can see the dialog. It says that a harness that asks per linked worktree (Claude Code does) shows one for each new node worktree, and the CM adds those entries only under the permission its launcher gives or has it ask for ([sandbox.md](sandbox.md#troubleshooting) *Troubleshooting*).
- A set `VIRTUAL_ENV` is a note too, since every seat inherits it (start the CM from a shell without the product's virtualenv).

### Output and exit codes

One `ok`, `todo`, `FAIL` (with what to do) or `note` line per check. Any `FAIL` exits 1; otherwise it exits 0. The closing line, for the CM:

- `N check(s) failed; every failure is a question to the owner`;
- `all checks passed`, with `; no owner digest was compared` when none was.

For the owner (`--owner`):

- `N problem(s); fix the FAIL lines and run it again`;
- `ready: read brief.md once more as the contract, then run this command again with --commit` when only todos remain;
- `all checks passed; brief digest <hex>` when nothing is left.

### `--owner`

The owner's pre-launch reading, refused with `--digest`, with no setup and no commit beyond the setup trial. What is merely not done yet prints as `todo` with the action `--commit` will take, and every other check is as strict as without it. The todos:

- A dossier that is not a git repository and lies inside none (`git init`, then `core.excludesFile` set to the null device).
- A dossier repository whose local `core.excludesFile` is not the null device.
- A dossier with no commit yet: one todo, listing the files the first commit will stage (`git add -A` with the dossier's own `.gitignore` alone applied), in place of the tracking `FAIL`s.
- After its first commit, an untracked or changed `brief.md`, `setup.sh`, `sandbox.json` or dossier file a pin line names: one todo naming them.
- An absent integration branch. The checks that read its head's tree (the tracked HANDOFF.md, policy file, exclusions, generic pins and setup trial) read the pinned base instead, which must already be a commit with the policy file committed, else a `FAIL`.
- An absent integration checkout.
- An absent node worktree parent, results root or ledger directory (and on Linux, under a pinned sandbox, an absent shared ledger directory).
- Under a pinned sandbox, `gc.packRefs` or `maintenance.pack-refs.enabled` not `false`.

An uncommitted or changed owner file does not put the owner's files in doubt, so the setup trial runs before the first commit; a digest mismatch or a `setup.sh` not matching its pin still does. A pin mismatch then reads as the owner's action: update the pin to the printed SHA-256, or restore the file; for the toolkit pin, re-pin to the full commit after reading what changed, or check out the pinned commit.

### `--commit`

Needs `--owner`, so it is refused without it and with `--digest`. It first runs the owner's reading and, on any `FAIL`, prints it and exits 1 with nothing done. Otherwise it takes each todo's action in this order, printing a `done` line for each. A failing git command (most often no `user.email`) is printed as git gives it and exits 1, leaving the earlier steps done.

1. `git init` of the dossier.
2. `git config core.excludesFile /dev/null` in it (new, or an existing repository without it).
3. The integration branch created at the pinned base when absent (`git branch <branch> <base>`), and its checkout (`git worktree add <checkout> <branch>`, then the sparse checkout `launch-child` makes, without the brief's `product:` paths). History still holds them, and outside a sandbox a search in any other full checkout of the product is bound by the prompt text alone.
4. The node worktree parent, the results root and the ledger directories.
5. `git config gc.packRefs false` and `git config maintenance.pack-refs.enabled false`, when the brief pins a sandbox.
6. The dossier's commit. The first is `git add -A` as `Brief: <dossier name>`; later commits stage and commit by path only the owner files that changed (`git add -- <files>`, `git commit -- <files>`), so a new owner file is included and nothing the CM has staged or modified is swept in, and nothing to commit is not an error.

It never touches a checkout path that already exists. It then runs the check again without `--owner` and with the committed brief's digest (the command the CM runs at its first reconcile), and only if that passes prints `brief digest <hex>` and, with `--launcher`, replaces the value on the file's one `Brief digest:` line and says so. Running it again with nothing to do repeats that check and write.

### `--host NAME`

The run a remote host's site agent makes there ([campaign-mode.md](campaign-mode.md#remote-hosts) *Remote hosts*). The node worktree parent, results root and ledger directory are read from that host's `- <NAME> node worktree parent:`, `- <NAME> results root:` and `- <NAME> ledger directory:` lines in the brief's `## Remote hosts` section; every other check is unchanged. It is refused with `--owner` (so with `--commit`) or `--launcher`, which belong to the CM's host.

## dossier

The dossier's mechanical writes, and one read, so the CM never numbers or stamps by hand.

```sh
dossier add-decision --dossier PATH --title T --actor CM|owner --decision T --grounds T --permission T
dossier add-evidence --dossier PATH --title T --finding T --source T --sha T --uncertainty T
dossier set-head --dossier PATH --node ID --head SHA
dossier counts --dossier PATH [--repo PATH --diff BASE..HEAD]
```

Every value is one line, and the Markdown stays the only record.

### `add-decision`, `add-evidence`

Append a `## D<n>:` or `## E<n>:` entry to `decisions.md` or `evidence.md` (created when missing) with the next number, one more than the highest in the file, and a UTC `- At:` line, and print `D<n>: recorded` (`E<n>:` for evidence). An entry already there with the same title and field values (`At` aside) is not written again and prints `D<n>: already recorded`.

### `set-head`

Rewrites only the `Head SHA` cell of the row whose `Id` is `--node` in the table under `work.md`'s `## Nodes` heading (every other byte stays). Refuses a head that is not a full 40-hex SHA, and a missing table, column or row.

### `counts`

Writes nothing. It prints, as fixed sorted text lines, the counts a findings report quotes:

- `work.md`'s Nodes rows by Kind. An `Id` and `Kind` column are required, and a Kind outside `change`, `evidence`, `task` or a repeated Id is refused.
- Each node's plan-review rounds (`nodes/<node>/reviews/round-<N>/`) and their summed `status.json` `started_at`→`finished_at` seconds. A round with no finished `status.json` (no file, or no `finished_at`, as a `review-plan` that was killed or failed before the delegate ended leaves) counts and is shown untimed.
- One line per archived child run `validation/<node>/state/<run>/` (`run.json`'s status, stop reason and summed `steers/relaunches`, and the span of `events.jsonl`'s timestamps, shown `untimed` when it has none), with the totals, runs by status and untimed counts.
- The open `cm-question.md` and archived `cm-question-<N>.md` files per node.
- With `--repo` and `--diff`, `git diff --numstat --no-renames` of a two-revision `BASE..HEAD` range, each end resolved to a commit (text files, lines added and deleted, by extension, with binary files on their own line).

It reads only files the toolkit writes or defines, and exits 2, naming the file, on any it cannot read or parse, so a count is never a silent zero.

## What review-plan and task-node share

Both run one read-only delegate through the orchestrator's `delegate_jobs.py`, as a subprocess.

The request:

- Its context opens with the brief's `## Exclusions` text under one wording, which tells the delegate that a path on the `CM only:` line is excluded for it too. A dossier whose brief has no such section, or whose product exclusions `launch-child` would refuse, is refused before anything is launched.
- No file at or below one of the brief's `product:` paths, compared after resolving symbolic links, is handed to the delegate: `review-plan` leaves such a surface file out, and `task-node` refuses such a `--task`, `--file` or `--inline` before launching (with `--repo <dossier>` nothing is compared: the paths are the product repository's).
- Its constraints forbid deleting or moving any file and reading what the Exclusions name. The toolkit puts them in the request (mechanical); that the delegate keeps to them is a prompt rule, and how far the harness enforces read-only is the orchestrator's access-mode contract.
- The whole prompt, embedded skills included, travels in the harness's command line, so one that is too long fails at launch, saying so (128 KB on Linux, about 1 MB on macOS). `review-plan` spends about 35 KB of it before the plan, its cited decisions, and the last round's report and dispositions.

The record, beside whatever each command adds:

- `request.json`, `delegate-policy.json`, `status.json` and, when anything came back, `report.md`.
- `status.json` is written straight after the launch (state `running`) and again at the end, so a command killed outright still leaves the delegate's label, pid and output file on record. The delegate then runs on.

Stopping the delegate:

- It is cancelled when it times out, when it is `stalled` (its wrapper died) and when the command receives SIGINT, SIGTERM or SIGHUP between the launch and the end of the run. A signal ignored on entry, as under `nohup`, stays ignored.
- A cancel that fails is reported, and the delegate may still be running. A stall whose process cannot be found is reported as such: nothing was cancelled.
- A failure to record the status cancels the delegate too.

Failure:

- A stopped delegate, a failing step, or any final state but `completed` exits 2, saying which, with whatever came back still in `report.md`.
- A usage-limit or login notice the orchestrator recognised is named in the message (`failure_class`).

## review-plan

Runs the next plan-review round of a node ([what it shares with `task-node`](#what-review-plan-and-task-node-share)).

```sh
review-plan --node PATH --repo PATH --seat "TOOL MODEL [EFFORT]" [--results PATH] [--timeout N]
```

`PATH` for `--node` is the node directory, `<dossier>/nodes/<node>`.

### The request

- Built from the node directory, read-only, embedding `implementation-plan`.
- From the node's plan, its policy file, the `decisions.md` entries the plan cites, the product files its surface names, and the last completed round's report and `dispositions.md`.
- How it is composed is in the module docstring of `scripts/pm_lib/plan_review.py`.

### What it records and prints

The round is recorded under `nodes/<node>/reviews/round-<N>/`; a round directory is never reused. The orchestrator's run goes under `--results`, else a git-ignored directory in the round. It prints `round:`, `label:`, the report's `RESULT:` line and `report:`.

### What fails it (exit 2)

Beyond the shared failures: an empty report, or a report without exactly one `RESULT: clean` or `RESULT: revise` line before its first `SECTION:` (a status sentence ahead of it and Markdown emphasis around the line, as `**RESULT: revise**`, are tolerated). Whatever came back is still in `report.md`.

It decides nothing: reading the report, and writing `dispositions.md` into the round for the next one, are the CM's.

## task-node

Runs one read-only task node ([what it shares with `review-plan`](#what-review-plan-and-task-node-share)).

```sh
task-node --record DIR --repo PATH --seat "TOOL MODEL [EFFORT]" --task FILE
  [--inline FILE]… [--file REPO-RELATIVE]… [--skill NAME]… [--results PATH] [--timeout N]
```

### What it refuses before launching anything

- A `--record` directory that is not new or empty, or not inside a dossier (the dossier being its git top level), so no earlier record is overwritten.
- A dossier whose brief `review-plan` would refuse, or a `--task`, `--file` or `--inline` under a `product:` path ([shared](#what-review-plan-and-task-node-share)).

### The request

- Read-only. The task file's text is its task, as written, with its digest bound.
- After the Exclusions, its context holds each `--inline` file whole, under its path and SHA-256.
- Its constraints also forbid writing any file (a prompt rule).
- It passes on every `--file` and `--skill`, and sets no output format.

### What it records

The record files are written to `DIR`. The orchestrator's run goes under `--results`, else `DIR/.orchestrator/`, which a dossier git-ignores.

### Output and exit codes

It prints `report:` and judges nothing. It succeeds only when the orchestrator records the delegate `completed` (mechanical). Beyond the shared failures, it exits 2 when the delegate finished only after the wait had timed out, or the run came back empty (nothing but stderr counts as empty).
