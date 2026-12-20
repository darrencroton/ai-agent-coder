# OpenCode CLI Reference

These mechanics are for OpenCode v2 (tested against 2.6.3); v1's `--dir`, `--variant`, and `opencode models <provider> --verbose` no longer exist.

## Eligibility

OpenCode is eligible as Developer or delegate, in either access mode, regardless of whether its configured model is local, self-hosted, or hosted. The user, plan, or launcher chooses the role, model, and effort. This reference does not rank models.

## Read-only delegate launch

Write schema-v3 policy/request JSON as documented in [delegate-contract.md](delegate-contract.md), then use `delegate_jobs.py launch`. The launcher owns `opencode run`, prompt placement, the model and effort, agent choice, auto approval, the session id, and capture. The repository is the delegate's working directory, which the launcher fixes to the policy's `repo_path`.

Read-only command shape:

```text
opencode run <prompt> [-m <provider/model>[#<effort>]] --session ses_<uuid> --agent plan --auto --standalone
```

Direct testing established that `--agent plan --auto` is the unattended read-only configuration. The plan agent denies edit tools (except under OpenCode's own `~/.opencode/plan/`), but shell execution remains available and is constrained by the read-only prompt. Enforcement is therefore partial. `--auto` prevents a headless approval hang; it does not convert the delegate into an editor.

`--standalone` matters: without it, `opencode run` is only a client of OpenCode's shared background service, and the agent's tools run inside that service — outside the launched process, so outside any sandbox around it, and under configuration the service loaded when it started. With it, the agent runs in a private server that is a child of the launch, and `cancel` stops it with the rest of the process tree.

## Read-write delegate launch

Only valid against a policy whose `required_access` includes `read-write`. The launcher selects `--agent build` instead of `--agent plan`:

```text
opencode run <prompt> [-m <provider/model>[#<effort>]] --session ses_<uuid> --agent build --auto --standalone
```

`build` is OpenCode's primary agent; `opencode debug agents` reports it with an unconditional `allow` rule for every action, i.e. no built-in restriction on tool use. Enforcement of the request's `authorized_surface` is therefore entirely prompt-based — there is no mechanical write boundary for this harness in either access mode. `--auto` remains required to avoid a headless approval hang; it does not add any restriction on what `build` may touch.

## Lifecycle

A first launch names its own session: `--session` creates the session under the id given when none exists, so the id is launch-bound, as Claude's and Copilot's are. Activity comes from that session's rows in OpenCode's SQLite store (`~/.local/share/opencode/opencode.db`, tables `session_v2`, `session_message`, `session_part`), with captured output as the fallback. Cold local models can be quiet; silence alone is not a hang while the process is healthy. A cancelled delegate's session can be left marked busy in the store; the delegate's own status, not the store, says it ended.

Use `delegate_jobs.py activity`, `wait`, `extract`, and `cancel`. Captured stdout holds only the final answer (progress and tool output go to stderr), so `extract` reads it directly. A validated continuation composes `opencode run --session <captured-id>` from a fresh same-run request with `parent_label` and an advancing `-rN` label. The shared parent-identity and policy rules are defined in [delegate-contract.md](delegate-contract.md#validated-continuation); do not invoke raw resume commands. Because the id is reserved at launch and `--session` creates a session it does not find, an OpenCode continuation also requires the parent's own prompt to be in the stored session; a parent stopped before OpenCode stored it cannot be continued (`continuation-session-unavailable`): launch a fresh delegate instead. A delegate never inherits `OPENCODE_CONFIG_CONTENT` from its launcher, so one launched from inside an OpenCode seat gets its request's model, not the seat's.

## Configuration

Discover exact model identifiers from the caller's OpenCode configuration or `opencode models`; do not guess. Pass explicit model choices through without capability ranking. Effort is the model's variant, sent as `-m <provider/model>#<effort>`, so a non-default effort needs an explicit model and is refused at launch without one. OpenCode itself refuses a model or variant it does not offer: the delegate fails at once with `Model unavailable` or `Variant unavailable` in its captured stderr. A variant OpenCode lists can still be refused by the provider's server (an OpenAI-compatible provider gets generic variant names that its model may not accept); that too fails the delegate rather than running at another effort.
