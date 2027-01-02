# Contributing

This repository is an autonomy system first (see [`docs/VISION.md`](docs/VISION.md)); its parts are reusable skills. Changes are judged against the vision's principles — most often *one source of truth per contract*, *mechanise the floor; judge the rest*, *minimise the whole system*, and *an honest threat model, stated where it matters*.

## Vision Governance

`docs/VISION.md` is deliberately timeless and authoritative. A change that contradicts it needs either a revert or a deliberate, explicit vision revision in the same change — never a silent divergence. When a document and the vision disagree, the vision wins until it is revised.

## Source-of-Truth Map

Each contract lives in exactly one place; everything else points at it. Before editing guidance, check you are editing its home:

| Contract | Home |
|---|---|
| Why the repo exists, principles, personas, autonomy ladder | `docs/VISION.md` |
| Human-facing skill index, the modes and how to choose one, glossary | `README.md` (top level) |
| Mode A launcher (one launcher; its `Supervision:` line selects the checkpointed or autonomous usage) and the Mode B launcher | `skills/implementation-plan/SKILL.md` → "Next Chat Prompt Format" |
| PM operating contract | `skills/project-manager/SKILL.md` → "Workflow" |
| Handoff resume prompt | Derived from the Mode A launcher per `skills/handoff/SKILL.md` — never restated |
| Plan format and machine-consumed fields | `skills/implementation-plan/SKILL.md` |
| PM charter, floor facts, and always-stop rules | `skills/project-manager/SKILL.md` → "Charter", "The floor", "Always stop" |
| PM trust model and known limits | `skills/project-manager/README.md` → "Trust model, honestly" |
| Run-state layout and authority model | `skills/project-manager/references/run-state.md` |
| Protected-paths policy file contract | `skills/project-manager/references/run-state.md` |
| Campaign-mode (Mode C) operating contract, including remote hosts, and the campaign and site agent launchers | `skills/project-manager/references/campaign-mode.md` |
| What each campaign command does mechanically | `skills/project-manager/references/campaign-commands.md` |
| Dossier layout and templates | `skills/project-manager/references/dossier-template.md` |
| Sandbox contract (the boundary, what enforces what, limitations, base-policy refusals and warnings, derived policies, example policy, per-harness facts) | `skills/project-manager/references/sandbox.md` |
| Guarded `.pm/` access rule | `skills/project-manager/scripts/pm_lib/pm_paths.py` module docstring |
| Developer and Reviewer prompt contracts | `skills/project-manager/references/developer-prompt.md`, `…/reviewer-prompt.md` |
| Harness profile table | `skills/project-manager/scripts/pm_lib/profiles.py` |
| Delegate request contract and access-mode semantics | `skills/orchestrator/references/delegate-contract.md` |
| Code-health evidence bundle, metric semantics, and interpretation boundary | `skills/code-health/SKILL.md`; `skills/code-health/references/methodology.md` |
| Per-harness CLI capabilities | `skills/orchestrator/references/<harness>.md` |
| Contract-defect handling (a frozen contract that is self-contradictory) | `skills/drift-audit/SKILL.md` → "Contract Defects Are Not Drift" |
| Privacy and artifact sensitivity | `skills/project-manager/README.md` → "Privacy & sensitive artifacts" |
| Maintainer guides | `skills/orchestrator/README.md`; `skills/project-manager/README.md` → "Maintainer map" |

Each skill's `SKILL.md` is the source of truth for its own triggers, workflow, and output format; the top-level README only indexes them.

## Tests

- Project Manager: `python3 -m unittest discover -s skills/project-manager/tests -p 'test_*.py'`. Tests needing `tmux` self-skip when it is absent, and the sandbox tests that start a real server (`requires_srt`) self-skip without a sandbox runtime (`srt` on macOS; on Linux, a host `scripts/linux_sandbox.py check` accepts), as on CI's runner, so run them on a Mac with `srt` and on a Linux host with bubblewrap and Landlock ABI 6 before changing the sandbox; no test needs a real coding CLI (runtime tests inject fake harnesses). Module layout: `skills/project-manager/README.md` → "Maintainer map".
- The PM modules are independent and safe to run in parallel, which is roughly 2.5x faster than the serial discover above:
  `cd skills/project-manager/tests && for m in test_*.py; do python3 -m unittest "${m%.py}" & done; wait`
  Each test process pins its own tmux server (`PM_TMUX_SOCKET=pm-tests-<pid>`), so parallel runs cannot collide with each other — or with the tmux sessions you are working in. Never point the suite at the default tmux server, and never run a bare `tmux kill-server`: both reach the operator's own sessions.
- Prefer trigger-gated fake harnesses over fixed delays. A launch takes several seconds (readiness settle plus two 1 s injection settles), so a delay timed from launch both races that and has to be padded until it is slow as well. `pm_test_helpers` provides the shared builders; put a fixture used by more than one module there rather than copying it.
- Orchestrator: `python3 -m unittest discover -s skills/orchestrator/tests -p 'test_*.py'`.
- Lint: `python3 -m unittest discover -s skills/lint/tests -p 'test_*.py'`.
- Code Health: `python3 -m unittest discover -s skills/code-health/tests -p 'test_*.py'`. `project-manager`'s `code_metrics` imports `health.py` by path and depends on `SourceFile`, `language_for`, `category_for`, `line_counts` and `python_structure`, so run the project-manager suite after changing any of them.
- Dashboard: `python3 -m unittest discover -s skills/dashboard/tests -p 'test_*.py'`. It publishes to bare repositories in a temporary directory and uses no network.
- CI runs all five suites, compile checks, the no-baggage greps, and doc-link reachability on every push and pull request using the minimum supported PM runtime, Python 3.13. Keep them green; never weaken a failing test to make it pass — a failing test is evidence of a real problem.
- New behavior lands with a regression test pinned beside it. Keep tests boundary-focused rather than permutation-heavy.

## Change Conventions

- **Fail closed by default.** Ambiguity stops a run; new paths must not accept work from narration, pane text, or hints.
- **Fix the owning layer.** Root-cause first; strengthen the contract layer that owns the problem (one definition, all harnesses) rather than patching a symptom where it appeared. Do not migrate slice Developer responsibilities into PM.
- **Replace, don't shadow.** When a stronger deterministic contract replaces an older path, remove the obsolete path and update tests and docs in the same change.
- **Be honest about enforcement.** Every documented guarantee names its layer: mechanical, evidence-checked, or heuristic. Overclaiming is a defect.
- **Never bypass hooks** (`--no-verify` is off the table); fix the issue and commit again.
- **Archive, don't delete.** Superseded files move to `archive/` (gitignored) rather than being removed outright.
- **Commit messages** carry a short imperative summary plus a body listing every changed file with its reason, grouped logically.

## Releases

Releases follow SemVer. The stable contract, from v1.0.0, is the skills, the PM CLI, and the plan format: a breaking change to one of them takes a major version. The campaign brief and dossier formats are outside it: they may change in a minor version, with a changelog entry.

To release, update `CHANGELOG.md` (Keep a Changelog format) and the version and date in `CITATION.cff` in one change on `main`, tag it, and publish a GitHub release from the tag. Zenodo archives published releases, not bare tags.
