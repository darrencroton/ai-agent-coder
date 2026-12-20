# Codex CLI Reference

## Eligibility

Codex is eligible as Developer or delegate, in either access mode. The user, plan, or launcher chooses the role, model, and effort. This reference does not rank its capability.

## Read-only delegate launch

Write schema-v3 policy/request JSON as documented in [delegate-contract.md](delegate-contract.md), then use `delegate_jobs.py launch`. The launcher owns `codex exec`, model/reasoning flags, sandbox, repository directory, prompt, and capture.

Read-only command shape:

```text
codex exec <prompt> [-m <model>] [-c model_reasoning_effort="<effort>"] -c sandbox_mode="read-only" -c approval_policy="never" --skip-git-repo-check -C <repo>
```

The read-only sandbox is the strongest mechanical read-only boundary among the current profiles. This is an enforcement fact, not a suitability ranking. The same no-edit, no-mutation, no-commit, and no-redelegation prompt applies.

That boundary holds only while approvals cannot escalate out of the sandbox, so the launcher pins `approval_policy="never"` rather than inheriting the caller's policy. Under an `on-request` policy — a common setting in a personal `~/.codex/config.toml` — a delegate whose command is blocked by the sandbox may request escalated permissions, and an automated approvals reviewer can grant them with no human present. Verified against codex-cli 0.145.0: under `on-request` a `read-only` delegate escalated and wrote a file outside the repository; under `never` the same command was refused and the sandbox held.

Inside codex's read-only sandbox the Xcode `git` shim cannot write its cache, so expect `xcrun_db` EPERM noise or call `/Library/Developer/CommandLineTools/usr/bin/git` directly; heredocs fail there too.

## Read-write delegate launch

Only valid against a policy whose `required_access` includes `read-write`. The launcher composes the same base command with `sandbox_mode="workspace-write"` instead of `read-only`:

```text
codex exec <prompt> [-m <model>] [-c model_reasoning_effort="<effort>"] -c sandbox_mode="workspace-write" -c approval_policy="never" --skip-git-repo-check -C <repo>
```

The pinned `approval_policy="never"` also removes any interactive approval loop that could stall an unattended delegate: a sandbox-blocked command fails and is returned to the model instead of waiting on an approval a headless run cannot supply. A smoke test in this repository confirmed a `workspace-write` run creates and corrects a file end-to-end unattended. The `workspace-write` sandbox mechanically confines filesystem writes to the working directory, `/tmp`, and `$TMPDIR` — the strongest mechanical write boundary among the current profiles — and the launcher pins `sandbox_workspace_write.writable_roots=[]` so a host's own extra writable roots in its Codex config are not inherited by the delegate (verified: without the pin a configured root was writable). It does not mechanically restrict writes to the request's specific `authorized_surface`; that finer-grained boundary is prompt-enforced and is meant to be checked afterward with drift-audit against the actual diff.

## Per-host sandbox profile

The default sandbox needs a network namespace, which some hosts do not grant (for example a shared cluster node with `user.max_net_namespaces = 0`, where every sandboxed command fails with `bwrap: Creating new namespace failed`). Such a delegate still exits cleanly with a "blocked" report, so before launching with the default profile the launcher probes `codex sandbox true` from the repository and rejects the launch with `codex-sandbox-unavailable` if the failure names the sandbox. Any other probe failure fails open and the launch reports its own problem.

The remedy is a per-host choice, never an automatic fallback: set `ORCHESTRATOR_CODEX_SANDBOX=sandbox-network` in that host's shell profile (the default is `mechanical`). Both access modes then run with `sandbox_mode="workspace-write"`, `sandbox_workspace_write.network_access=true`, `sandbox_workspace_write.writable_roots=[]` (so a host's own extra writable roots are not inherited) and the same pinned `approval_policy="never"`. That skips the network namespace and nothing else: writes stay confined to the working directory, `/tmp` and `$TMPDIR` (verified: a write to the home directory is refused), and escalation stays closed. Two differences from the default: the delegate has network access, and a read-only delegate runs in the `workspace-write` sandbox, so its no-edit rule is prompt-enforced — check the Developer's own `git status` and diff after a read-only Codex delegate. `delegate_jobs.py profiles` reports the profile in force and the launch artifact records it as `codex_sandbox`. Running Codex with no sandbox (`danger-full-access`) is deliberately not offered: with nothing to escalate out of, `on-request` approvals and the approvals reviewer have little to gate. Use the default wherever the sandbox works.

Inside an OS sandbox that confines the whole process tree (`srt`, or a tool such as agent-sandbox; both set `SANDBOX_RUNTIME=1`), Codex's own sandbox cannot start, so the launcher chooses a third profile, `outer-sandbox`, whatever `ORCHESTRATOR_CODEX_SANDBOX` says. It requires the confinement itself, not just the variable (on Linux a seccomp filter inside a user namespace, on macOS a Seatbelt profile), so a stale `SANDBOX_RUNTIME=1` outside a sandbox changes nothing. Under it: both access modes run with `sandbox_mode="danger-full-access"` and the pinned `approval_policy="never"`, skip the probe, and are confined by the sandbox around them. A read-only delegate's no-edit rule is then prompt-enforced, and a read-write delegate's writes are bounded by the outer sandbox, not the working directory.

## Lifecycle

Codex does not accept a caller-set session ID at first launch. The helper captures one only from the `session id:` banner in launch output (current `codex exec` prints it to stderr, so both captured streams are read) or a rollout JSONL record correlated by prompt, repository, and start time; unresolved ownership remains `null`. A cold start can outlast the launch-time capture, so a `null` ID is recovered from the banner alone by `status`, `activity`, `wait` and the continuation check, and saved; a known ID only ever selects its own rollout file, never a correlated one. Owned transcript activity and assistant output drive health and extraction, with captured output as the fallback. Preserve vendor transcript fields such as `role: assistant`; they are external transcript schema, not orchestrator roles.

Use `delegate_jobs.py activity`, `wait`, `extract`, and `cancel`. A validated continuation composes `codex exec resume <captured-id>` from a fresh same-run request with `parent_label` and an advancing `-rN` label. The shared parent-identity and policy rules are defined in [delegate-contract.md](delegate-contract.md#validated-continuation); do not invoke raw resume commands.

Continuation command shape:

```text
codex exec resume <captured-id> <prompt> [-m <model>] [-c model_reasoning_effort="<effort>"] -c sandbox_mode="<mode>" -c approval_policy="never" --skip-git-repo-check
```

`codex exec resume` has a smaller flag set than `codex exec`: it rejects `--sandbox` and `-C` outright, and composing either fails the launch before the delegate starts. This is why both launch paths express the sandbox through `sandbox_mode` — one spelling that both subcommands accept. Dropping `-C` costs nothing, because the launcher already starts every delegate process in the policy repository.

A continuation is sandboxed by its own request's access mode, not by whatever its parent ran under: the pinned `sandbox_mode` overrides the resumed session's recorded value, verified in both directions against codex-cli 0.145.0. On the default profile a `read-only` continuation of a `read-write` parent is therefore genuinely read-only, and needs no refusal; under `sandbox-network` (see above) every continuation runs in `workspace-write` and read-only is prompt-enforced.

## Authentication and configuration

Use the caller-supplied Codex environment and authentication. Do not redirect `CODEX_HOME` or invent credentials. Explicit model/effort values are passed through without ranking; report unsupported selections as launch failures.
