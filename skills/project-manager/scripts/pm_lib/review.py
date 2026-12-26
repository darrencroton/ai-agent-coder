"""The `review` command: commissioning an independent review of a pinned diff.

This module shares the five-tool roster with the Developer launch path but
not its code: reviews run one-shot/exec where the tool supports it, never the
Developer's interactive tmux TUI path, so the command table below is its own.
It shares no code with `skills/orchestrator/` and never imports from it.

The Reviewer is read-only by instruction and holds no acceptance authority;
PM reads the report and records the decision itself, in
`finalize --accept/--steer/--stop`. Review input is pinned, not live: the
diff and changed-files list are generated from `before_head..HEAD` at the
moment `review` runs, so a still-running or restarted Developer session
cannot race the reviewer.

A `review` call may make up to three commissions: a failed one is classed
from its stderr (`classify_failure`) and re-commissioned under a fixed,
bounded policy (`run_review`), so a usage limit or a capacity blip costs
the PM seat nothing but the wait.
"""

from __future__ import annotations

import errno
import os
import re
import shlex
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import PmError
from . import git_ops
from . import pm_paths
from . import plan as plan_mod
from . import profiles
from . import prompts
from . import sandbox
from . import sessions
from . import slice_ops
from . import state as state_mod

_STDERR_TAIL_CHARS = 4000
# `validation.md` is Developer-written and reaches the reviewer through argv,
# so it is bounded; the full file stays readable at its own path.
_VALIDATION_RECORD_MAX_CHARS = 20000
# Languages whose changes make the code-review skill's language-priorities
# resource relevant; the resource is dropped from the embedded bundle otherwise.
_PRIORITIES_REFERENCE = "scientific-and-language-priorities.md"
_PRIORITIES_SUFFIXES = frozenset(
    {".py", ".pyi", ".c", ".h", ".cc", ".cpp", ".cxx", ".hh", ".hpp", ".hxx"}
    | {".f", ".for", ".f77", ".f90", ".f95", ".f03", ".f08"}
)


# --- one-shot reviewer command composition (this module's own table) ---------


def compose_reviewer_command(
    tool: str,
    prompt: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    repo: Path,
    sandboxed: bool = False,
) -> list[str]:
    """Compose a one-shot reviewer invocation for `tool`. Unsupported tool
    names, and a non-default `effort` for qwen (whose tested one-shot command
    has no effort/reasoning flag), fail closed with `PmError` rather than
    silently dropping the request. opencode takes effort as the model's
    `#variant`, so it needs a model.

    `sandboxed` is true when the reviewer will run inside an `srt` sandbox,
    where no harness can start a sandbox of its own (nesting fails with exit
    71): Codex then runs at `danger-full-access`, Qwen without `--sandbox`,
    and Claude with its sandbox setting off. The OS boundary replaces the
    harness's; Copilot and OpenCode commands are the same either way."""
    repo_str = str(repo)

    if tool == "codex":
        command = ["codex", "exec", prompt]
        if model:
            command.extend(["-m", model])
        if effort:
            command.extend(["-c", f'model_reasoning_effort="{effort}"'])
        # The read-only sandbox is only a boundary while approvals cannot escalate
        # out of it, so the policy is pinned rather than inherited from the caller.
        # The sandbox is set through its config key to match the orchestrator's
        # codex profile, which must use the config form because `codex exec resume`
        # rejects `--sandbox`. Full rationale and the verifying evidence:
        # skills/orchestrator/references/codex.md. Inside `srt` the read-only
        # sandbox cannot start and fails every tool call, so the OS sandbox
        # around the reviewer is the boundary instead.
        sandbox_mode = "danger-full-access" if sandboxed else "read-only"
        command.extend(
            [
                "-c",
                f'sandbox_mode="{sandbox_mode}"',
                "-c",
                'approval_policy="never"',
                "--skip-git-repo-check",
                "-C",
                repo_str,
            ]
        )
        return command

    if tool == "claude":
        command = ["claude", "-p", prompt]
        if model:
            command.extend(["--model", model])
        if effort:
            command.extend(["--effort", effort])
        command.extend(["--permission-mode", "plan", "--output-format", "text", "--add-dir", repo_str])
        # Claude Code's own sandbox cannot start inside `srt`; switch it off
        # for this launch rather than let it fall back silently.
        if sandboxed:
            command.extend(["--settings", '{"sandbox":{"enabled":false}}'])
        return command

    if tool == "copilot":
        command = ["copilot"]
        if model:
            command.extend(["--model", model])
        if effort:
            command.extend(["--effort", effort])
        command.extend(["-p", prompt, "--allow-all", "--autopilot", "--silent", "--add-dir", repo_str])
        return command

    if tool == "opencode":
        # Effort is the model's `#variant`; the launch path verifies it.
        if effort and not model:
            raise PmError("an opencode reviewer effort is the model's #variant; name the model, or omit the effort")
        command = ["opencode", "run", prompt]
        if model:
            command.extend(["-m", f"{model}#{effort}" if effort else model])
        # The repository is the reviewer's working directory (see the launch);
        # `--standalone` keeps the agent under this process, inside any sandbox.
        command.extend(["--agent", "plan", "--auto", "--standalone"])
        return command

    if tool == "qwen":
        if effort:
            raise PmError(
                "qwen's tested one-shot review command has no effort/reasoning flag; "
                "omit --effort for this tool or choose the configured model explicitly"
            )
        command = ["qwen", "--prompt", prompt]
        if model:
            command.extend(["--model", model])
        # --yolo for the same reason the Developer seat carries it: without it
        # qwen gates every tool call on a confirmation a one-shot run cannot
        # answer, and the reviewer hangs until --timeout.
        command.append("--yolo")
        if not sandboxed:
            command.append("--sandbox")
        command.extend(["--output-format", "text"])
        return command

    raise PmError(
        f"no reviewer command profile is defined for {tool!r}; supported tools: codex, claude, copilot, opencode, qwen"
    )


def _build_reviewer_command(
    tool: str,
    prompt: str,
    *,
    model: str | None,
    effort: str | None,
    repo: Path,
    reviewer_command_override: str | None,
    sandboxed: bool = False,
) -> list[str]:
    # An override is run verbatim: `sandboxed` shapes only a composed command.
    if reviewer_command_override:
        return shlex.split(reviewer_command_override) + [prompt]
    return compose_reviewer_command(tool, prompt, model=model, effort=effort, repo=repo, sandboxed=sandboxed)


def _resolve_tool(state: dict[str, Any], tool_arg: str | None, *, has_override: bool) -> str:
    if tool_arg:
        return tool_arg
    # A per-slice override recorded by `start-slice --reviewer-tools` wins
    # over the run-level reviewer configuration.
    current = state.get("current_slice") or {}
    launch = current.get("launch") or {}
    slice_tools = launch.get("reviewer_tools") or []
    if slice_tools:
        return slice_tools[0]
    tools = (state.get("reviewer") or {}).get("tools") or []
    if tools:
        return tools[0]
    if has_override:
        return "custom"
    raise PmError(
        "no reviewer tool configured: pass --tool, configure reviewer.tools at init, or use --reviewer-command"
    )


def _fresh_drift_audit_report(
    repo: Path, run_dir: Path, run_id: str, entry: dict[str, Any] | None, head: str, grant_count: int
) -> tuple[dict[str, Any], str] | None:
    """A fresh drift review record and reviewer-readable report path, or None.

    Freshness reuses `slice_ops.is_review_fresh` — the same rule that decides
    whether an elevated slice's mandatory reviews still hold — so a report
    superseded by a later tree change, or by a grant recorded after it was
    commissioned, is never presented as current. The reviewer is pointed at the `.pm/`
    mirror, which sits inside the repository it is scoped to read, but only
    after re-copying the hash-verified original over it: freshness
    authenticates the controller original, so handing over a mirror that was
    not just written from it would let anything with write access to the
    gitignored mirror substitute a different report.
    """
    for review in reversed((entry or {}).get("reviews") or []):
        if review.get("skill") != "drift-audit" or not slice_ops.is_review_fresh(review, head, grant_count):
            continue
        original = Path(str(review.get("artifact")))
        try:
            relative = original.relative_to(run_dir)
        except ValueError:
            return review, str(original)
        slice_ops.mirror_artifact(repo, run_dir, run_id, str(relative))
        return review, str(slice_ops.run_artifact_dir(repo, run_id) / relative)
    return None


def _commission_origin(run_dir: Path, slice_id: str) -> dict[str, Any]:
    """Return the launch/relaunch/steer event that defines this review's attempt.

    The event-log index is in the parsed valid-event sequence returned by
    ``read_events``. New commissions refuse without this provenance rather
    than guessing from a budget counter that can reset after a stop.
    """
    events = state_mod.read_events(run_dir)
    for index in range(len(events) - 1, -1, -1):
        event = events[index]
        if event.get("slice") == slice_id and event.get("kind") in {"launch", "relaunch", "steer"}:
            return {"index": index, "kind": event["kind"], "slice": slice_id}
    raise PmError(f"cannot commission {slice_id}: no launch, relaunch, or steer event records its current attempt")


def _reference_filter(changed_files: list[str]) -> Callable[[Path], bool]:
    """Predicate for `prompts.compile_skill_bundle`: every linked skill file is
    kept except the language-priorities one, which is kept only when the pinned
    diff touches C, C++, Fortran or Python."""
    relevant = any(Path(name).suffix.lower() in _PRIORITIES_SUFFIXES for name in changed_files)
    return lambda path: relevant or path.name != _PRIORITIES_REFERENCE


def _read_validation_record(repo: Path, artifact_dir: Path) -> str | None:
    """The Developer's `validation.md` for this slice, or None when absent.

    Read through the `.pm/` guard (`pm_paths`): the directory is Developer-writable,
    so a planted link there is refused (PmError), never followed."""
    path = artifact_dir / "validation.md"
    try:
        text = pm_paths.read_pm_text(repo, path, errors="replace").strip()
    except FileNotFoundError:
        return None
    if len(text) > _VALIDATION_RECORD_MAX_CHARS:
        text = f"{text[:_VALIDATION_RECORD_MAX_CHARS]}\n[truncated; the full file is at {path}]"
    return text or None


def _tail(path: Path, max_chars: int = _STDERR_TAIL_CHARS) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-max_chars:]


# --- failure classes ------------------------------------------------------
#
# Why a commission failed decides whether trying again can help: a wait may
# clear a capacity failure, a timeout, an empty or incomplete report or an exit nothing
# recognised, but never a spent usage limit or an expired login, which only
# another seat gets past. `FAILURE_CLASSES` is also the leaderboard's display
# order; any other `review-failed` reason (`exit <N>`) is unclassified there.

FAILURE_CLASSES = ("limit", "auth", "capacity", "timeout", "empty", "incomplete")
# The classes no wait clears: they skip the same-seat retry.
_NO_WAIT_CLASSES = frozenset({"limit", "auth"})
# Seconds before a seat is tried again after a failure a wait may clear. A
# module constant rather than an option, so tests can set it to 0.
RETRY_WAIT_SECONDS = 60

# Phrases the harnesses print when they fail for a reason outside the review,
# matched case-insensitively over the last `_CLASSIFY_TAIL_CHARS` of stderr
# only: a harness's failure notice is a line or two at the end, while codex
# streams its whole working transcript to stderr, and a review of code that
# touches logins or status codes must not be read as a login failure. The
# phrases are the harnesses' own notice wordings, not bare words. The limit
# and auth tables have a textually identical copy in
# skills/orchestrator/scripts/delegate_jobs.py: pm_lib may not import from
# the orchestrator, nor it from pm_lib, so the two are kept in step by hand
# and by a test there.
_CLASSIFY_TAIL_CHARS = 1000
_LIMIT_PATTERNS = (
    r"usage[ _-]?limit",
    r"rate[ _-]?limit",
    r"insufficient_quota",
    r"quota exceeded",
    r"too many requests",
    r"\b429\b",
)
_AUTH_PATTERNS = (
    r"unauthori[sz]ed",
    r"\b401\b",
    r"authentication (?:failed|error|required)",
    r"not logged in",
    r"please log ?in",
    r"oauth token",
    r"token (?:has )?expired",
    r"invalid api key",
)
_CAPACITY_PATTERNS = (
    r"overloaded",
    r"at capacity",
    r"\b503\b",
    r"\b529\b",
    r"service unavailable",
    r"temporarily unavailable",
    r"try again later",
    r"connection reset",
)
_FAILURE_PATTERNS = tuple(
    (name, re.compile("|".join(patterns), re.IGNORECASE))
    for name, patterns in (("limit", _LIMIT_PATTERNS), ("auth", _AUTH_PATTERNS), ("capacity", _CAPACITY_PATTERNS))
)


# The verdict a review report states, as `code-review` (a `## Verdict` section) and `drift-audit` (a
# `- Verdict:` line in its gate) ask for it. The label opens a line stripped of Markdown emphasis,
# list and heading marks, with an optional section number and the qualifiers reviewers add
# (`Authorization verdict`, `Code Review Verdict`).
_VERDICT_WORD = r"PASS WITH RISKS|PASS|FAIL|BLOCKED"
_VERDICT_LABEL_RE = re.compile(
    r"^(?:\d+(?:\.\d+)*[.)]?\s+)?(?P<qualifiers>(?:(?:final|overall|authorization|drift audit|review|code review)\s+)*)"
    r"verdict\b",
    re.IGNORECASE,
)
# A verdict leads its text (`Verdict: Pass with risks`, in any case) or is written in capitals.
_VERDICT_LEADING_RE = re.compile(rf"^[\s:.=\-\u2013\u2014]*({_VERDICT_WORD})\b", re.IGNORECASE)
_VERDICT_CAPITALS_RE = re.compile(rf"\b({_VERDICT_WORD})\b")
# The skill's own template line offers every verdict as a slash-separated choice directly after the label.
_VERDICT_CHOICES_RE = re.compile(
    rf"^[\s:.=\-\u2013\u2014]*(?:{_VERDICT_WORD})(?:\s*/\s*(?:{_VERDICT_WORD}))+\b", re.IGNORECASE
)
_FENCE_RE = re.compile(r"^(```+|~~~+)\s*(\S*)")
_HEADING_RE = re.compile(r"^#{1,6}\s")
_MARKUP = str.maketrans("", "", "*_`")


def _readable_lines(report: str) -> list[str]:
    """The report's stripped lines less block quotes and fenced code, except a
    fence that holds the report itself (a `md` or `markdown` fence, or one with
    a Markdown heading in it), which is read as the text it is."""
    lines = report.splitlines()
    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        fence = _FENCE_RE.match(line)
        if fence is None:
            if not line.startswith(">"):
                out.append(line)
            index += 1
            continue
        end = index + 1
        while end < len(lines) and not lines[end].strip().startswith(fence.group(1)[:3]):
            end += 1
        body = [row.strip() for row in lines[index + 1 : end]]
        if fence.group(2).lower() in ("md", "markdown") or any(_HEADING_RE.match(row) for row in body):
            out.extend(row for row in body if not row.startswith(">"))
        index = end + 1
    return out


def report_verdict(report: str, *, skill: str | None = None) -> str | None:
    """The verdict a review report states (the last one), or None when it states none.

    The caller decides only on presence (a report with none is a failed
    commission); the value is also stored with the review and shown to PM,
    as information quoted from the report that no floor fact or command
    decides on. It is a heuristic reading, so the report is the authority.
    A line opens with a `Verdict` label (`_VERDICT_LABEL_RE`)
    and, on that line after the label or on any line of its section up to
    the next heading, a verdict stands: PASS WITH RISKS, PASS, FAIL or
    BLOCKED, leading the text in any case or written in capitals. Block
    quotes and fenced code are not read (a fence that holds the report
    itself is), and the template's slash-separated list of choices is not a
    verdict. In a `code-review`, a label qualified by `authorization` or
    `drift audit` is another report's gate and does not count; in a
    `drift-audit` it is the verdict.

    A false rejection costs more than a false acceptance, so what cannot be
    decided cleanly is accepted. Known residuals: prose in a verdict section
    that withholds a verdict ("I cannot report PASS until they do"), a drift
    audit cut off after its gate, and a code review cut off after a bare
    `Verdict:` line in its Authorization Status. PM reads the report either way.
    """
    found: str | None = None
    lines = _readable_lines(report)
    for index, line in enumerate(lines):
        text = line.translate(_MARKUP).lstrip("#-+ \t")
        match = _VERDICT_LABEL_RE.match(text)
        if match is None:
            continue
        qualifiers = match.group("qualifiers").lower()
        if skill == "code-review" and ("authorization" in qualifiers or "drift audit" in qualifiers):
            continue
        section = [text[match.end() :]]
        for later in lines[index + 1 :]:
            if later.startswith("#"):
                break
            section.append(later.translate(_MARKUP).lstrip("-+ \t"))
        for candidate in section:
            if _VERDICT_CHOICES_RE.match(candidate):
                continue
            hit = _VERDICT_LEADING_RE.match(candidate) or _VERDICT_CAPITALS_RE.search(candidate)
            if hit is not None:
                found = hit.group(1).upper()
                break
    return found


def classify_failure(
    stderr_text: str, *, timed_out: bool, returncode: int | None, empty: bool, incomplete: bool = False
) -> str:
    """The class of one failed commission: one of `FAILURE_CLASSES`, or
    `exit <N>` when nothing recognised it.

    A heuristic over harness text, not a fact the harness reports: no
    harness gives a machine-readable failure cause, so the stderr tail is
    searched for a usage limit, then a login failure, then a capacity
    failure, and only then does the process outcome decide. Text comes first
    because a reviewer that hits a limit can also run on until it times out
    or exit 0 having written nothing or stopped part-way, and the limit is
    what a wait cannot clear. A wrong class costs at most one retry: a same-seat retry that
    could not help, or one that was skipped.
    """
    tail = stderr_text[-_CLASSIFY_TAIL_CHARS:]
    for name, pattern in _FAILURE_PATTERNS:
        if pattern.search(tail):
            return name
    if timed_out:
        return "timeout"
    if empty:
        return "empty"
    if incomplete:
        return "incomplete"
    return f"exit {returncode}"


def _next_commission_seq(slice_dir: Path, recorded_reviews: int) -> int:
    """Next collision-free artifact sequence for a commissioned review.

    `recorded_reviews` alone undercounts: a reviewer that times out or exits
    non-zero never gets a review record, so a retry would reuse its number and
    overwrite the artifacts proving what that attempt was commissioned with.
    Any `review-<n>-*` file already present therefore raises the floor, whether
    or not the attempt it belongs to succeeded.
    """
    highest = recorded_reviews
    try:
        existing = list(slice_dir.iterdir())
    except FileNotFoundError:
        # No artifacts yet: the first commission for this slice.
        existing = []
    except OSError as exc:
        # Fail CLOSED. Treating an unreadable directory as empty would restore
        # the very collision this function exists to prevent: a failed
        # commission records no review, so the fallback would reuse its
        # sequence and overwrite the prompt proving what it was told — while a
        # known pathname stays writable even when listing is denied.
        raise PmError(
            f"cannot enumerate existing review artifacts in {slice_dir} ({exc}); "
            "refusing to commission a review that could overwrite a previous "
            "attempt's evidence"
        ) from exc
    for path in existing:
        parts = path.name.split("-", 2)
        if len(parts) < 3 or parts[0] != "review":
            continue
        try:
            highest = max(highest, int(parts[1]))
        except ValueError:
            continue
    return highest + 1


def _claim_commission_seq(slice_dir: Path, recorded_reviews: int, skill: str, tool: str) -> tuple[int, Path]:
    """Atomically claim the next sequence via its stderr artifact.

    Scanning then writing raced: concurrent commissions picked the same
    sequence and the loser overwrote the winner's evidence.
    """
    with state_mod._advisory_lock(slice_dir / ".commission.lock"):
        seq = _next_commission_seq(slice_dir, recorded_reviews)
        while True:
            stderr_path = slice_dir / f"review-{seq}-{skill}-{tool}-stderr.txt"
            try:
                os.close(os.open(stderr_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666))
                return seq, stderr_path
            except FileExistsError:
                seq += 1


# --- the review command --------------------------------------------------


@dataclass
class ReviewOutcome:
    slice_id: str
    skill: str
    tool: str
    model: str | None
    effort: str | None
    model_tag: str | None
    review_id: str
    head: str
    before_head: str | None
    diff_path: Path
    changed_files: list[str] = field(default_factory=list)
    artifact_path: Path | None = None
    sha256: str = ""
    # True whenever `--reviewer-command` built this commission: `tool` alone
    # cannot signal this (an operator can still pass a real `--tool` name
    # alongside the override), so without this a fully composed,
    # inventory-verified commission and an unverifiable override sharing the
    # same (tool, model, effort) would be indistinguishable identity-wise.
    command_override: bool = False
    # The verdict the report states, as `report_verdict` reads it. Shown to PM, never decided on.
    verdict: str | None = None


@dataclass(frozen=True)
class _Seat:
    """One reviewer configuration, resolved and checked before any commission.

    `effort` is what goes on the command line and `recorded_effort` what the
    records carry (see `_resolve_seat`). `override` is `--reviewer-command`,
    which only the primary seat ever runs: a fallback is a named harness, so
    it is always composed from its own profile and recorded as such.
    """

    tool: str
    model: str | None
    effort: str | None
    recorded_effort: str | None
    override: str | None = None

    def label(self) -> str:
        words = " ".join(part for part in (self.tool, self.model, self.effort) if part)
        return f"{words} (--reviewer-command)" if self.override else words


def _resolve_seat(
    repo: Path, tool: str, model: str | None, effort: str | None, *, explicit_effort: bool, override: str | None
) -> _Seat:
    """Resolve one seat and run its refusals before anything is written, so a
    fallback that could never run refuses up front, not after the primary
    has failed."""
    # Checked here, not in compose_reviewer_command, which stays pure and
    # I/O-free. opencode is the only tool whose effort flag needs verifying
    # against the model; the others take effort verbatim or refuse it.
    if tool == "opencode" and effort and not override:
        effort = profiles.resolve_opencode_variant(model, effort, explicit=explicit_effort)
    if not override:
        # Composed with a stand-in prompt only for its refusals: a tool with
        # no profile, or an effort qwen cannot take.
        compose_reviewer_command(tool, "", model=model, effort=effort, repo=repo)
    # `effort` (possibly None) is what goes on the command line. What gets
    # RECORDED is a distinct value on the COMPOSED path only: an omitted
    # effort there is a known, repeatable fact -- ran at the harness/model's
    # own default -- never an unattributed null. Under `--reviewer-command`
    # there is no harness profile in play, so pm_lib cannot know what an
    # omitted effort means to the wrapper; that stays an honest null rather
    # than an invented "default".
    recorded_effort = effort if override else (effort or "default")
    return _Seat(tool=tool, model=model, effort=effort, recorded_effort=recorded_effort, override=override)


@dataclass(frozen=True)
class _Pinned:
    """What every commission of one `review` call shares, checked or derived
    once before the first: the pinned range and its diff, and everything the
    prompt is rendered from. Each commission still claims its own sequence
    and writes its own diff copy, prompt, report and stderr."""

    repo: Path
    run_dir: Path
    token: str
    run_id: str
    slice_id: str
    skill: str
    model_tag: str | None
    timeout: float | None
    pm_adjudications: str | None
    before_head: str | None
    reviewed_head: str
    slice_dir: Path
    recorded_reviews: int
    diff_text: str
    diff_error: str | None
    changed_files: list[str]
    plan_slice: plan_mod.PlanSlice
    plan_path: str
    commissioned_grants: list[dict[str, Any]]
    exclusions: str | None
    drift_record: tuple[dict[str, Any], str] | None
    origin_event: dict[str, Any]
    sandboxed: bool
    reviewer_wrap: tuple[Path, str] | None


@dataclass(frozen=True)
class FailedCommission:
    """One commission that produced no usable report.

    `failure_class` is `classify_failure`'s answer and the `review-failed`
    event's `reason`; `message` is the advice for its cause, carried into the
    error `run_review` raises when no commission succeeds.
    """

    review_id: str
    seat: _Seat
    failure_class: str
    stderr_path: Path
    message: str


def _commission(pinned: _Pinned, seat: _Seat) -> ReviewOutcome | FailedCommission:
    """Run one commission on `seat`: claim its sequence, launch and wait on the
    reviewer, and record either the review or a `review-failed` event.

    A reviewer failure is returned, never raised, so `run_review` can decide
    what follows it. PmError is raised only for what is not one: a reviewer
    reaped by a PM decision, or a commission that could not be set up.
    """
    repo, run_dir, token, run_id = pinned.repo, pinned.run_dir, pinned.token, pinned.run_id
    slice_id, skill, timeout = pinned.slice_id, pinned.skill, pinned.timeout
    # Failed commissions also reserve their artifact sequence: they record no
    # review, so numbering from `len(reviews)` alone would overwrite them.
    seq, stderr_path = _claim_commission_seq(pinned.slice_dir, pinned.recorded_reviews, skill, seat.tool)

    # Per-commission, so a later commission cannot replace the pinned diff a
    # running reviewer has not opened yet. The pinned diff lives under the run
    # dir (`.git/pm/...`, host-only), not `.pm/`, so a plain write is correct;
    # the error sidecar sits beside it.
    diff_path = pinned.slice_dir / f"review-{seq}-{skill}-{seat.tool}.patch"
    diff_path.write_text(pinned.diff_text, encoding="utf-8")
    if pinned.diff_error is not None:
        (diff_path.parent / "git-diff-error.txt").write_text(pinned.diff_error, encoding="utf-8")

    sections = pinned.plan_slice.sections
    drift_record = pinned.drift_record
    prompt_text = prompts.render_reviewer_prompt(
        # Never handed to a drift audit itself: a second audit of the same
        # commit must stay independent of the first one's verdict.
        drift_audit_report=drift_record[1] if drift_record else None,
        pm_adjudications=pinned.pm_adjudications,
        pm_surface_grants=pinned.commissioned_grants,
        exclusions=pinned.exclusions,
        skill_name=skill,
        repo=str(repo),
        slice_id=slice_id,
        slice_title=pinned.plan_slice.title,
        plan_path=pinned.plan_path,
        before_head=pinned.before_head,
        reviewed_head=pinned.reviewed_head,
        diff_path=str(diff_path),
        changed_files=pinned.changed_files,
        intended_change=sections.get("Intended Change", "").rstrip(),
        acceptance_criteria=sections.get("Acceptance Criteria", "").rstrip(),
        authorized_surface=sections.get("Authorized Surface", "").rstrip(),
        explicit_non_goals=sections.get("Explicit Non-Goals", "").rstrip(),
        risk_flags=sections.get("Risk Flags", "").rstrip(),
        validation_plan=sections.get("Validation Plan", "").rstrip(),
        validation_record=_read_validation_record(repo, slice_ops.slice_artifact_dir(repo, run_id, slice_id)),
        include_reference=_reference_filter(pinned.changed_files),
        sandboxed=pinned.sandboxed,
    )

    command = _build_reviewer_command(
        seat.tool,
        prompt_text,
        model=seat.model,
        effort=seat.effort,
        repo=repo,
        reviewer_command_override=seat.override,
        sandboxed=pinned.sandboxed,
    )

    report_relative = f"{slice_ops.slice_relative_dir(slice_id)}/review-{seq}-{skill}-{seat.tool}.md"
    report_original = run_dir / report_relative
    report_original.parent.mkdir(parents=True, exist_ok=True)

    # The rendered prompt is the only record of what this reviewer was told,
    # including any PM adjudications that narrowed where it spent attention.
    # Written BEFORE the reviewer runs so a timeout, crash, or non-zero exit
    # still leaves the commission auditable rather than only its silence.
    # Derived from the report's own path so the two can never diverge.
    prompt_relative = report_relative[: -len(".md")] + "-prompt.md"
    slice_ops.write_controller_artifact(repo, run_dir, run_id, prompt_relative, prompt_text)

    # The reviewer process must not inherit the PM run capability token from
    # the controller's exported environment: the token is the controller's
    # alone, and SKILL.md forbids it in any Reviewer session. Nor does it
    # inherit the supervising session's own variables (`SEAT_ENV_DROPPED`).
    reviewer_env = sessions.seat_environ()

    # The wrap checked in `run_review` is applied here, at launch, so nothing
    # recorded about the commission sees it. `srt` starts in this new session
    # as its group leader and the reviewer shares that group, so the
    # timeout's killpg below still reaches every process.
    popen_command = command
    if pinned.reviewer_wrap is not None:
        policy_path, tmpdir = pinned.reviewer_wrap
        popen_command = sandbox.wrap_command(policy_path, command, tmpdir=tmpdir)

    with open(report_original, "wb") as stdout_handle, open(stderr_path, "wb") as stderr_handle:
        try:
            process = subprocess.Popen(
                # stdin=DEVNULL: `codex exec` blocks on inherited stdin ("Reading
                # additional input from stdin...") and the hang looks like a slow model.
                popen_command,
                cwd=str(repo),
                stdout=stdout_handle,
                stderr=stderr_handle,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                env=reviewer_env,
            )
        except OSError as exc:
            if exc.errno != errno.E2BIG:
                raise
            # Raised, not returned as a failure: a retry or a fallback seat would be sent the same prompt.
            raise PmError(
                "the reviewer's prompt is too long for this host's command line, which carries it: "
                f"{len(prompt_text.encode('utf-8'))} bytes, where Linux takes 128 KB in one argument and macOS about "
                f"1 MB in all. See what fills it in {run_dir / prompt_relative}. Shorten the adjudications; the "
                "plan is frozen, so a shorter slice needs a new run"
            ) from None
        # start_new_session=True makes the child its own process-group
        # leader, so its pgid equals its pid at creation time — no
        # getpgid() race against a fast-exiting process.
        pgid = process.pid
        launched_at = state_mod.utc_now_iso()
        # Persist before waiting so `stop` can reap every parallel reviewer.
        with state_mod.locked_update(run_dir, token) as live_state:
            live_current = live_state.get("current_slice")
            if live_current is not None:
                live_current["reviewer_pids"] = [*(live_current.get("reviewer_pids") or []), pgid]
        # Printed before the (possibly long) wait begins — a slow-but-alive
        # local reviewer and a hung one are otherwise indistinguishable from
        # the PM seat.
        print(
            f"reviewer launched: pgid={pgid} report={report_original} stderr={stderr_path}",
            flush=True,
        )
        # Durable counterpart of the line above: lets a later reader tell how
        # long a reviewer ran, and that one was started even if it never finishes.
        state_mod.append_event(
            run_dir,
            "review-launched",
            slice_id=slice_id,
            note=f"{skill} via {seat.tool}",
            data={
                "skill": skill,
                "tool": seat.tool,
                "model": seat.model,
                "effort": seat.recorded_effort,
                "sequence": seq,
                "pgid": pgid,
            },
        )
        timed_out = False
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)  # grace for a clean exit; return value unused
            except subprocess.TimeoutExpired:
                pass
            # Unconditional: a descendant that ignores SIGTERM would survive
            # if SIGKILL only ran when the leader-wait above also timed out
            # (the leader can exit on SIGTERM while a child lingers).
            sessions.kill_process_group(pgid, process)
            returncode = process.wait()

    # Reload and clear the recorded pgid FIRST, on every exit path: the
    # process has exited, so a failed review must not leave a stale
    # process-group id behind for a later `stop` to SIGKILL after PID reuse.
    # (Re-reading also avoids relying on the in-memory state staying
    # accurate across the potentially long subprocess wait above.)
    # Persisted BEFORE any fallible post-processing (mirror/hash below): if
    # either raises, the cleared pgid must already be on disk so a later
    # `stop` cannot SIGKILL a reused pgid recorded as still-live.
    failed = timed_out or returncode != 0
    reaped = False
    with state_mod.locked_update(run_dir, token) as state:
        current = state.get("current_slice")
        # A failed reviewer whose pgid is no longer recorded was reaped by a
        # PM decision (`stop`, `finalize --accept`/`--stop`), which clears
        # `reviewer_pids` before killing the group; that is PM's choice, not
        # the reviewer's failure. Decided before the filter below removes
        # the pgid, and only for failed exits: a reviewer that exited 0 is
        # recorded as a review (or, with an empty report, failed on that
        # ground below) whatever `reviewer_pids` holds.
        if failed:
            reaped = current is None or pgid not in (current.get("reviewer_pids") or [])
        if current is not None and current.get("reviewer_pids"):
            current["reviewer_pids"] = [pid for pid in current["reviewer_pids"] if pid != pgid]

    if reaped:
        raise PmError(f"reviewer was reaped by a PM decision (process group {pgid}); not recorded as a failure")

    # A reviewer that exits 0 having written nothing (one died mid-investigation
    # in the shakedown) is a failed review, not a blank one that would satisfy
    # the freshness check; so is one that stopped part-way (lab-ladder: reports
    # of 519 and 88 bytes, exit 0) and so holds no verdict. Each is read like a
    # non-zero exit, via its stderr.
    report_text = "" if failed else report_original.read_text(encoding="utf-8", errors="replace")
    empty = not failed and not report_text.strip()
    verdict = None if failed or empty else report_verdict(report_text, skill=skill)
    incomplete = not failed and not empty and verdict is None
    if failed or empty or incomplete:
        stderr_tail = _tail(stderr_path)
        failure_class = classify_failure(
            stderr_tail, timed_out=timed_out, returncode=returncode, empty=empty, incomplete=incomplete
        )
        data: dict[str, Any] = {
            "skill": skill,
            "tool": seat.tool,
            "model": seat.model,
            "effort": seat.recorded_effort,
            "command_override": bool(seat.override),
            "model_tag": pinned.model_tag,
            "origin_event_index": pinned.origin_event["index"],
            "reason": failure_class,
        }
        if timed_out:
            note = f"{skill} via {seat.tool} timed out after {timeout:g}s; reviewer process group killed"
            message = (
                f"timed out after {timeout:g}s and was killed (process group {pgid}); "
                "this is not proof of a hang — a slow cold local model may just need a longer --timeout, "
                "so re-commission with a larger --timeout to retry"
            )
        elif failed:
            note = f"{skill} via {seat.tool} exited {returncode}"
            # The class replaced the old `exit <N>` reason; the code itself is kept.
            data["exit_code"] = returncode
            message = f"reviewer command failed (exit {returncode}): {stderr_tail}"
        elif empty:
            note = f"{skill} via {seat.tool} exited 0 with an empty report"
            message = "exited 0 but wrote an empty report: read its stderr, then re-commission the review"
        else:
            note = f"{skill} via {seat.tool} exited 0 with a report that holds no verdict"
            message = (
                f"exited 0 but its report holds no verdict, so it may have stopped part-way: read the report "
                f"({report_original}) and its stderr, then re-commission the review"
            )
        state_mod.append_event(run_dir, "review-failed", slice_id=slice_id, note=note, data=data)
        return FailedCommission(
            review_id=f"review-{seq}",
            seat=seat,
            failure_class=failure_class,
            stderr_path=stderr_path,
            message=message,
        )

    report_original = slice_ops.mirror_artifact(repo, run_dir, run_id, report_relative)
    sha256 = slice_ops.sha256_file(report_original)

    # Locked: preserve reviews completed concurrently.
    with state_mod.locked_update(run_dir, token) as state:
        entry = slice_ops.slice_entry(state, slice_id)
        if entry is not None:
            entry["reviews"] = [
                *(entry.get("reviews") or []),
                {
                    "skill": skill,
                    "tool": seat.tool,
                    "model": seat.model,
                    "effort": seat.recorded_effort,
                    "command_override": bool(seat.override),
                    "model_tag": pinned.model_tag,
                    "review_id": f"review-{seq}",
                    "head": pinned.reviewed_head,
                    "before_head": pinned.before_head,
                    "artifact": str(report_original),
                    "sha256": sha256,
                    "verdict": verdict,
                    "launched_at": launched_at,
                    "at": state_mod.utc_now_iso(),
                    # How many surface grants this reviewer's prompt showed.
                    # `is_review_fresh` stales the review as soon as the slice
                    # carries a different number, so a grant landing mid-review
                    # cannot be papered over by a later completion stamp.
                    "grants_seen": len(pinned.commissioned_grants),
                    "origin_event": pinned.origin_event,
                    "review_context": {
                        "pm_adjudications": pinned.pm_adjudications,
                        "drift_review": (
                            {
                                "review_id": drift_record[0].get("review_id"),
                                "artifact": drift_record[0].get("artifact"),
                                "sha256": drift_record[0].get("sha256"),
                            }
                            if drift_record
                            else None
                        ),
                    },
                },
            ]
    state_mod.append_event(
        run_dir, "review", slice_id=slice_id, note=f"{skill} via {seat.tool}", evidence=str(report_original)
    )

    return ReviewOutcome(
        slice_id=slice_id,
        skill=skill,
        tool=seat.tool,
        model=seat.model,
        effort=seat.recorded_effort,
        model_tag=pinned.model_tag,
        command_override=bool(seat.override),
        review_id=f"review-{seq}",
        head=pinned.reviewed_head,
        before_head=pinned.before_head,
        diff_path=diff_path,
        changed_files=pinned.changed_files,
        artifact_path=report_original,
        sha256=sha256,
        verdict=verdict,
    )


def _failures_text(failures: list[FailedCommission]) -> str:
    return "\n".join(
        f"- {failure.review_id} on {failure.seat.label()}: {failure.failure_class} "
        f"(stderr: {failure.stderr_path}); {failure.message}"
        for failure in failures
    )


def _require_still_current(
    run_dir: Path, token: str, slice_id: str, failures: list[FailedCommission], *, repo: Path, reviewed_head: str
) -> None:
    """Refuse a re-commission once the run has moved on without it.

    A retry starts up to `RETRY_WAIT_SECONDS` after the failure it follows,
    long enough for a `finalize` or `stop` to land in between; a reviewer
    launched after either would review a slice no longer in flight.
    """
    state = slice_ops.load_writable_state(run_dir, token)
    current = state.get("current_slice") or {}
    if state.get("status") == "stopped" or current.get("id") != slice_id:
        raise PmError(
            f"{slice_id} is no longer the current in-flight slice of a live run; "
            "not re-commissioning its review. Commissions so far:\n" + _failures_text(failures)
        )
    # The pinned range and the tree the reviewer reads must still be the ones
    # the first commission checked: a retry starts up to a timeout and a wait
    # later, long enough for a Developer to commit or dirty the tree.
    if git_ops.git_head(repo) != reviewed_head:
        raise PmError(
            f"HEAD has moved past the reviewed head {reviewed_head}; not re-commissioning a review of a range "
            "that is no longer the live one. Commissions so far:\n" + _failures_text(failures)
        )
    dirty = git_ops.meaningful_status_lines(git_ops.git_status_text(repo))
    if dirty:
        raise PmError(
            "worktree is dirty outside .pm/ — a re-commission must run against the pinned committed tree: "
            + "; ".join(dirty)
            + "\nCommissions so far:\n"
            + _failures_text(failures)
        )


def run_review(
    repo: Path,
    run_dir: Path,
    token: str,
    *,
    slice_id: str,
    skill: str,
    tool: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    model_tag: str | None = None,
    reviewer_command: str | None = None,
    timeout: float | None = None,
    pm_adjudications: str | None = None,
    fallback: tuple[str, str | None, str | None] | None = None,
) -> ReviewOutcome:
    """Commission one independent review against the slice's pinned range,
    re-commissioning a bounded number of times when the reviewer fails.

    Reviews pin to the LIVE range: `slice_id` must be the run's current
    in-flight slice, and HEAD must have advanced past `before_head` — an
    already-current or unreviewable range refuses outright (PmError) rather
    than silently reviewing nothing. Those checks, the tree, the sandbox
    prerequisites, the plan and both seats are checked once, before the
    first commission.

    A failed commission (timeout, non-zero exit, an empty report or one with no verdict) is classed by
    `classify_failure` and recorded as a `review-failed` event; what follows
    it is fixed, never chosen per call. A failure a wait may clear
    (`capacity`, `timeout`, `empty`, `incomplete`, or an unclassified `exit <N>`) earns one
    more commission on the same seat after `RETRY_WAIT_SECONDS`; a `limit` or
    `auth` failure, which no wait clears, skips that retry. Whatever is still
    failing then gets one commission on `fallback` (tool, model, effort),
    when one was given. So a call makes at most three commissions, each with
    its own sequence, `review-launched` event and record, and one line is
    printed per failure naming its class and the next step. A re-commission
    is refused once the slice is no longer in flight or the run has stopped.
    When every commission fails, one PmError lists each with its class,
    stderr path and the advice for its cause.

    `timeout` bounds the wait on each reviewer subprocess; on expiry the
    process group is killed and that commission fails. This function itself
    requires it to be passed (None means an unbounded wait); the CLI never
    omits it, applying a one-hour default so an unattended run always
    regains control from a stuck reviewer. A legitimately slow cold local
    model is handled with a larger explicit `--timeout`.

    `pm_adjudications` is PM-authored free text naming rulings already settled
    in this run, so a reviewer stops re-raising them. It is the only
    PM-authored prose the reviewer ever sees, which is precisely why the
    rendered prompt is persisted beside the report: a channel that can narrow
    what a reviewer reports must leave the human an audit trail of what it
    was told.

    `reviewer_command` replaces the primary seat's command only; a fallback
    is a named harness and is always composed from its own profile.

    A reviewer runs inside a sandbox when this PM already does
    (`SANDBOX_RUNTIME=1`) or the run records one: its command and prompt are
    then the sandboxed variants, which leave the boundary to the OS. A run
    that records a sandbox always has its reviewer wrapped in `srt` with the
    control directory's reviewer policy at `Popen` time, after everything
    recorded about the commission is built, even when this PM itself runs
    inside a sandbox: a nested `srt` fails closed (exit 71) rather than the
    inherited sandbox standing in for the run's. That wrap fails closed: a
    control directory outside the one place a host-written one can be, a
    missing reviewer policy, a record naming no temp dir (the refusal names
    which), or no `srt` on PATH raises PmError before any commission
    artifact is written rather than running the reviewer unwrapped.
    """
    state = slice_ops.load_writable_state(run_dir, token)
    # Like every other command of a sandboxed run: never against another server.
    sandbox.require_run_socket(state)
    current = state.get("current_slice")
    if not current or current.get("id") != slice_id:
        raise PmError(
            f"{slice_id} is not the current in-flight slice; reviews pin to the live range "
            f"(current: {current.get('id') if current else None})"
        )

    before_head = current.get("before_head")
    reviewed_head = git_ops.git_head(repo)
    if not reviewed_head:
        raise PmError("HEAD could not be resolved; nothing to review")
    if reviewed_head == before_head:
        raise PmError(f"HEAD has not advanced past before_head ({before_head}); nothing to review")

    # The reviewer reads the live checkout, so the tree must actually BE the
    # pinned committed state when the review starts. A dirty tree means the
    # reviewer would judge uncommitted work the range does not cover — refuse
    # rather than silently review the wrong tree.
    dirty = git_ops.meaningful_status_lines(git_ops.git_status_text(repo))
    if dirty:
        raise PmError(
            "worktree is dirty outside .pm/ — a review must run against the pinned committed tree; "
            "quiesce the Developer session and commit or restore before commissioning: " + "; ".join(dirty)
        )

    # A run that records a sandbox runs its reviewer under `srt` with the
    # host-written reviewer policy: read-only on the repository and with no
    # route to the Developer server. Its prerequisites are checked here,
    # before any commission artifact exists, so a refusal leaves none behind
    # to raise the next commission's sequence; the wrap is applied at launch.
    reviewer_wrap: tuple[Path, str] | None = None
    if sandbox.records_sandbox(state):
        _block, _socket, control = sandbox.run_sandbox(state, repo)
        policy_path = control / sandbox.REVIEWER_POLICY_NAME
        tmpdir = sandbox.read_record(control).get("tmpdir")
        missing = []
        if not policy_path.is_file():
            missing.append(f"its reviewer policy {policy_path} is missing")
        if not isinstance(tmpdir, str) or not tmpdir:
            missing.append(f"its record {control / sandbox.RECORD_NAME} names no temp dir")
        if missing:
            raise PmError(
                f"this run records a sandbox, but {' and '.join(missing)}; "
                "refusing to run the reviewer outside the sandbox"
            )
        missing = sandbox.runtime_missing()
        if missing:
            raise PmError(missing)
        reviewer_wrap = (policy_path, tmpdir)

    run_id = state["run_id"]
    plan_slices = plan_mod.parse_plan(Path(state["plan"]["path"]))
    plan_slice = plan_mod.plan_slice_by_id(plan_slices, slice_id)
    if plan_slice is None:
        raise PmError(f"{slice_id} was not found in the parsed plan")

    original_slice_dir = slice_ops.slice_state_dir(run_dir, slice_id)
    original_slice_dir.mkdir(parents=True, exist_ok=True)

    resolved_tool = _resolve_tool(state, tool, has_override=bool(reviewer_command))
    reviewer_block = state.get("reviewer") or {}
    primary = _resolve_seat(
        repo,
        resolved_tool,
        model or reviewer_block.get("model"),
        effort or reviewer_block.get("effort"),
        explicit_effort=bool(effort),
        override=reviewer_command,
    )
    fallback_seat = None
    if fallback is not None:
        fallback_tool, fallback_model, fallback_effort = fallback
        # Named on the command line, so its effort is an explicit request.
        fallback_seat = _resolve_seat(
            repo, fallback_tool, fallback_model, fallback_effort, explicit_effort=True, override=None
        )

    entry = slice_ops.slice_entry(state, slice_id)
    if entry is None:
        raise PmError(f"{slice_id} is not present in the run's slice entries")

    diff_text, diff_error = git_ops.git_diff_text(repo, before_head, reviewed_head)
    if before_head and before_head != reviewed_head:
        changed_files = sorted(
            path for path in git_ops.git(repo, "diff", "--name-only", before_head, reviewed_head).splitlines() if path
        )
    else:
        changed_files = sorted(
            path for path in git_ops.git(repo, "show", "--name-only", "--format=", reviewed_head).splitlines() if path
        )

    # Read once, so the grants rendered into the prompt and the count recorded
    # with the finished review are provably the same set. That count is what
    # `slice_ops.is_review_fresh` compares against the slice's current grants:
    # a review is only fresh while its own prompt showed every grant that
    # exists, which is a property of COMMISSION time, not of when the reviewer
    # happened to finish.
    commissioned_grants = plan_mod.slice_grants(state, slice_id)

    pinned = _Pinned(
        repo=repo,
        run_dir=run_dir,
        token=token,
        run_id=run_id,
        slice_id=slice_id,
        skill=skill,
        model_tag=model_tag,
        timeout=timeout,
        pm_adjudications=pm_adjudications,
        before_head=before_head,
        reviewed_head=reviewed_head,
        slice_dir=original_slice_dir,
        recorded_reviews=len(entry.get("reviews") or []),
        diff_text=diff_text,
        diff_error=diff_error,
        changed_files=changed_files,
        plan_slice=plan_slice,
        plan_path=str(state["plan"]["path"]),
        commissioned_grants=commissioned_grants,
        exclusions=slice_ops.frozen_exclusions(state),
        drift_record=(
            None
            if skill == "drift-audit"
            else _fresh_drift_audit_report(repo, run_dir, run_id, entry, reviewed_head, len(commissioned_grants))
        ),
        origin_event=_commission_origin(run_dir, slice_id),
        # The reviewer runs inside a sandbox either way: inherited, when this
        # PM already runs under `srt` (a campaign child), or wrapped at
        # launch, when the run records a sandbox of its own (Mode B).
        sandboxed=sandbox.inside_sandbox() or sandbox.records_sandbox(state),
        reviewer_wrap=reviewer_wrap,
    )

    failures: list[FailedCommission] = []
    seat, retried, on_fallback = primary, False, False
    while True:
        result = _commission(pinned, seat)
        if isinstance(result, ReviewOutcome):
            return result
        failures.append(result)
        if not retried and not on_fallback and result.failure_class not in _NO_WAIT_CLASSES:
            next_seat, step = seat, f"retrying the same seat after {RETRY_WAIT_SECONDS:g} s"
        elif fallback_seat is not None and not on_fallback:
            next_seat, step = fallback_seat, f"falling back to {fallback_seat.label()}"
        else:
            next_seat, step = None, None
        print(
            f"reviewer failed: {result.review_id} on {seat.label()}: {result.failure_class}"
            + (f"; {step}" if step else ""),
            flush=True,
        )
        if next_seat is None:
            raise PmError(f"every reviewer commission failed ({len(failures)}):\n" + _failures_text(failures))
        if next_seat is seat:
            retried = True
            time.sleep(RETRY_WAIT_SECONDS)
        else:
            on_fallback = True
        _require_still_current(run_dir, token, slice_id, failures, repo=repo, reviewed_head=reviewed_head)
        seat = next_seat
