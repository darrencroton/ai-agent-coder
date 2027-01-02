# Campaign Dossier Template

The layout of a campaign dossier and a template for each of its files. This is a template only: the rules that govern every file (who writes it, when, and what the Campaign Manager does with it) are in [campaign-mode.md](campaign-mode.md), and nothing here restates them. Keep the backticked pin lines in the shape shown (the campaign base, the campaign toolkit's commit, the node worktree parent, the results root, and each pinned file with its SHA-256 digest: the policy file, `setup.sh`, `sandbox.json` and every owner script): `campaign-preflight` reads them.

## Layout

```text
<dossier>/                      a git repository of its own, outside the product repository
  brief.md                      the owner's brief
  .gitignore                    keeps the orchestrator's run directories out of the dossier
  setup.sh                      the owner's worktree setup script, when brief.md's Worktree setup names one
  sandbox.json                  the owner's srt base policy, when brief.md's Sandbox section names one
  work.md                       now, and the node table
  evidence.md                   findings, one entry each
  decisions.md                  decisions, one entry each
  nodes/<node>/plan.md          the committed node plan
  nodes/<node>/policy.json      the committed per-child protected-paths policy file
  nodes/<node>/launcher.md      the filled Mode B launcher the child is launched from
  nodes/<node>/reviews/round-<N>/  one review-plan round: delegate-policy.json, request.json, report.md, status.json, and the CM's dispositions.md (its orchestrator/ run directory git-ignored)
  validation/<node>/            one directory per node: its archived run and, for an evidence node, its receipt
  retrospective.md              the campaign's retrospective, written at acceptance
```

## `.gitignore`

```text
.orchestrator/
nodes/*/reviews/*/orchestrator/
.DS_Store
```

`campaign-preflight` sets the repository's `core.excludesFile` to the null device, so the owner's global excludes file does not apply and this `.gitignore` decides what the record leaves out; list here only what the record never needs (editor and system droppings such as `.DS_Store`), never a pattern that could match a file the record cites.

## `brief.md`

```md
# Brief: <campaign id>

## Goal
<one paragraph: the outcome the campaign delivers>

## Targets
| Target | Done when | Tolerance | Measured by | Who supplies the evidence |
|---|---|---|---|---|
| T1 | <stated, checkable condition> | <allowed deviation> | <instrument, or the evidence node that measures it> | <the CM alone \| the owner's eyes \| the owner's hands> |

## Pinned references
- Campaign base: `<integration branch's starting branch>` at `<SHA>`
- Campaign toolkit: <checkout path> at `<commit>`
- <reference>: <repository or path> at <SHA>
- <method toolkit, if nodes load one>: <checkout path> at <commit>; the skills or reader briefs nodes may load (not checked by `campaign-preflight`: the CM reads them at this commit)
- Toolchain: <compiler and linker versions every build checks against this pin, held by the owner switching off their automatic updates for the campaign's length; none if no node builds>
- <owner script>: `<file>` in this dossier, SHA-256 `<digest of the file, from shasum -a 256>`, copied byte for byte into each node that runs it
- Previous <what it pinned>: `<file>`, SHA-256 `<superseded digest>` (optional history of a re-pin; `campaign-preflight` checks every other pin line and skips an item that opens with `Previous`)

## Allowed paths
- <product path the campaign may change>
- Instrument paths: <product paths that become protected once their controls pass; none>
- Node worktree parent: `<absolute directory the owner has trusted in each harness>`
- Results root: `<absolute directory outside the product repository, the dossier and the node worktree parent; stop-child --archive copies each node's outputs there>`
- Ledger directory: `<required: absolute directory outside the product repository, the dossier, the node worktree parent, the results root and the toolkit checkout, written alone with nothing after the closing backtick; this campaign's child PMs write their per-run ledger files there: launch-child --ledger-dir takes it>`
- Protected-paths policy file: `<path in the product repository>`, SHA-256 `<digest of the file, from shasum -a 256>` (see [campaign-mode.md](campaign-mode.md) *Launching and watching a child*)
- Git-ignored output directories: <product directories, comma-separated, or none; stop-child --archive copies each to the results root before the node worktree is removed>

## Reserved decision classes
- <class>: <what the class covers>

## Worktree setup
- <none, or: `setup.sh` in this dossier, SHA-256 `<digest of the file, from shasum -a 256>`, run by launch-child --setup in every node worktree before its session starts; what it links or creates, all of it git-ignored and none of it a product change>

## Sandbox
- <none, or: `sandbox.json` in this dossier, SHA-256 `<digest of the file, from shasum -a 256>`, the srt base policy every child runs under (see [sandbox.md](sandbox.md)); the section is either that pin line or `- none` alone. Before pinning it, run the product under it on every host, launched as the campaign will launch it (sandbox.md *Producing your policy*, step 8): MPI, for one, fails under a default policy>

## Remote hosts
- <none, or for each host other than the Campaign Manager's (see [campaign-mode.md](campaign-mode.md) *Remote hosts*):>
- Host `<name>`: <what runs there and why; the campaign launcher's Site agents line gives its site agent's address>
- <name> product checkout: `<absolute path on that host>`
- <name> dossier clone: `<absolute path on that host>`
- <name> node worktree parent: `<absolute directory on that host, trusted in each harness there>`
- <name> results root: `<absolute directory on that host>`
- <name> ledger directory: `<absolute directory on that host, written alone; launch-child --host <name> --ledger-dir takes it there>`
- Message channel: <how the Campaign Manager and the site agents message each other>; ACK window <duration>; resends <N>
- Transfer remotes: product `<remote URL>`, dossier `<remote URL>`; the pushes permitted: <the integration branch and `campaign/<id>/…` branches of the product, the dossier's branch and its archive branches, or narrower>

## Dashboard
- <none, or a public web page that the Campaign Manager keeps with the `dashboard` skill: its name, the clone it is published from, how often it is updated, and anything to leave out. This permits publishing that page, and no other push>

## Budgets
- Plan-node budgets: campaign <N>; <target> <n>; <target> <n>
- Node budget per target: <N>; task nodes <count | do not count>; a ratchet target's budget is its planned integration heads plus one
- Campaign-wide: <N> nodes; <spend limit>
- Child attempt budget: <N> (the --max-attempts each child PM's init uses)
- max_parallel: 1

## Exclusions
- product: <path in the product repository no seat may read; launch-child removes it from every node worktree by sparse checkout; a sandbox also denies it at any depth on macOS only (sandbox.md)>
- <any other path no seat may read>
- CM only: <paths the Campaign Manager alone may read, or none; every other seat is excluded from them>
- <the owner's choice, or omit this line: no seat deletes a file (no rm, git clean or move to /dev/null); a file that must go is moved aside>
```

`## Exclusions` is required: `launch-child` refuses a brief without it or with nothing in it, so a brief that excludes nothing says `- none`. Its whole text, as written, reaches every seat's prompt ([campaign-mode.md](campaign-mode.md) *Nodes*), so a rule every seat must follow, like the no-delete bullet, belongs there. That bullet is a prompt rule: nothing detects or blocks a deletion. A product exclusion is only a list item opening `product:`; so that no path is silently left in, a line that opens like one without being one (`1. product: x`, `**product:** x`, `product paths: x`), a second `## Exclusions` heading and a section that ends inside a code fence are refused.

A rehearsal needs nothing new: it is a copy of the dossier with its own campaign id, and its own branch, directories and ledger as far as the owner wants them apart. Whether the real campaign may read the rehearsal's outputs is the owner's line in *Exclusions*.

The `- Plan-node budgets:` line is the one `launch-child` reads, so it holds only `name number` entries separated by `;`: `campaign` is the campaign-wide limit of plan nodes (change and evidence nodes, counted from the node branches launched), and a target name is the first word of the `Target` cell of its nodes' rows in `work.md`; the lines beside it say what each limit counts, and each launch prints where it stands ([campaign-mode.md](campaign-mode.md) *The loop and its rules*, *Budgets*). Every branch under `campaign/<id>/` counts as a plan node, so the integration branch and any other branch the campaign keeps go elsewhere (`campaign-preflight` fails an integration branch there).

For a documentation target in the Targets table, each measured statement names its record (the receipt or evidence entry) as it is written, so the acceptance claims read is a lookup.

A target that sets a verdict threshold on a finite sample says, in the brief or the sign-off package, the chance a correct method passes it at the planned sample size, and the cost of a multi-step instrument sequence is priced from a pilot of the whole sequence ([campaign-mode.md](campaign-mode.md) *Validation*). A target whose findings quote numbers says which of them need a controlled instrument: those a target or verdict rests on. The campaign's own record (run times, review rounds, questions, change sizes) is quoted from `pm dossier counts`, so a brief that makes every quoted number an instrument makes each of those one too ([campaign-mode.md](campaign-mode.md) *Trust before use*). A brief whose verdicts rest on confirming runs names the data they hold out (*A holdout stays unseen*). A target that compares runs compares their outputs by content; a build product's digest is an object of proof only when the build product itself is the claim. A brief may grant the Campaign Manager standing authority for natural or obvious choices; [campaign-mode.md](campaign-mode.md) *Purpose and authority* gives its bounds and how a use is recorded.

## `work.md`

```md
# Work: <campaign id>

## Now
- In flight: <node ids, or none>
- Next action: <one line>
- Blockers: <none, or each with the node it blocks>
- Open questions: <none, or each question to the owner in the shape campaign-mode.md *Questions to the owner* gives>
- Watching: <for each node in flight, the `watch:` line launch-child printed, or none>

## Nodes
| Id | Kind | Host | Objective | Target | Dependencies | Surface | Resources | Status | Base SHA | Head SHA |
|---|---|---|---|---|---|---|---|---|---|---|
| N1 | change \| evidence \| task | <local, or a host brief.md's Remote hosts section names> | <one line> | T1 | <node ids, or none> | <authorized entries> | <exclusive resources, or none> | <status> | <SHA> | <SHA> |

## Budgets
- Campaign: <the last launch's `budget:` line for the campaign, or none yet>
- <target>: <the last launch's `budget:` line for the target>
- Other limits: <each other limit brief.md's Budgets section sets, with what is used, or none>

## Side records
- <what the owner asked for>: <where it is written, or not written>
```

One line per record the owner asks for during the campaign, added when the ask is made: the brief is the owner's and digest-frozen, so a mid-campaign ask cannot go there, and a record with no node, receipt or table row would otherwise fall through.

## `evidence.md`

```md
## E<n>: <short title>
- At: <UTC time, written by pm.py dossier>
- Finding: <what was found>
- Source: <file:line>
- SHA read at: <SHA>
- Uncertainty: <what could make this wrong>
```

## `decisions.md`

```md
## D<n>: <short title>
- At: <UTC time, written by pm.py dossier>
- Actor: <CM | owner>
- Decision: <what was decided>
- Grounds: <the evidence it rests on>
- Permission used: <the brief.md section and line that permits it; the owner ruling already recorded here (D<n>); or, for a CM decision, *Reading a defective plan* and the brief clause read>
```

An approval of rules quotes them. An approval never summarises the rule it approves, because a later reader, an auditor included, takes the summary for the rule:

```md
## D<n>: <approval of nodes/<node>/plan.md>
- At: <UTC time, written by pm.py dossier>
- Actor: owner
- Decision: approved nodes/<node>/plan.md at SHA-256 `<digest of the plan>`, whose rules read: "<the rule, in the plan's own words>"
- Grounds: <the evidence it rests on>
- Permission used: <the brief.md reserved class that makes this approval the owner's>
```

## `validation/`

```text
validation/<node>/              stop-child --archive writes everything here but artifacts/ and receipt.md, which are the CM's
  HANDOFF.md                    the child PM's handoff
  campaign/                     the worktree's .pm/campaign/ (launcher copy, manifest, questions and answers, pane captures, child-result.json)
  runs/<run-id>/                the worktree's .pm/runs/<run-id>/
  state/<run-id>/               the state root <worktree-git-dir>/pm/<run-id>/ (run.json, events.jsonl, the assessments)
  staged.patch                  the worktree's staged changes (see campaign-mode.md *Cleanup* for the capture order)
  status.txt                    the worktree's uncommitted-file list
  diff.patch                    the worktree's uncommitted work, binary-safe
  artifacts/                    the files an evidence node's receipt hashes
  receipt.md                    an evidence node's receipt
```

The receipt shape:

```md
# Receipt: <node> for <target>
- Measured product SHA: <SHA>
- Instrument version: <version or SHA>
- Configuration: <configuration>
- Toolchain: <the versions the node's build recorded, for a node that builds>
- Command: <command>
- Outcome: pass | fail | error
- Artifact hashes: <artifact>: <sha256> (a copy is in artifacts/), or <artifact>: not retained
- Report: campaign-reports/<node>.md at <the commit that adds it>
```

## Receipt criteria

The acceptance-criteria lines an evidence slice uses with [evidence-runner.sh](evidence-runner.sh), which the CM copies to `nodes/<node>/run.sh` and adapts:

```md
- [ ] The Developer checked the runner's SHA-256 against the plan's pin before running it, and recorded the check.
- [ ] The runner ran once, from the node worktree root, and exited 0, as its `<output dir>.exit` record says; `shasum -a 256 -c manifest.sha256` in the output directory reports every listed file OK, N of N.
- [ ] The report quotes each step's `.status` verbatim and the tail of each named log verbatim.
- [ ] The measured SHA in `context.txt` is distinct from the commit that adds the report.
- [ ] A runner exit of 2 is recorded as such, the measurement is not used, and the run stops.
```
