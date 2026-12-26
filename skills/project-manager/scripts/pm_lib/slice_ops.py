"""Command orchestration for the slice lifecycle.

Wires the pieces other `pm_lib` modules provide — `state`, `plan`,
`git_ops`, `sessions`, `profiles`, `prompts` — into per-command sequences.
Most of it decides nothing semantic: `init`/`status`/`approve`/
`start-slice`/`observe`/`send` and bare `finalize` only mutate state through
the token-authenticated `state` module, drive tmux through `sessions`, or
read git/filesystem facts through `git_ops`.

Semantic judgement enters in `finalize_accept` / `finalize_steer` /
`finalize_stop` only: each is an explicit, recorded act the PM agent takes
through the CLI (never inferred from evidence alone), gated by the floor
(never waivable) and, on elevated slices, by review freshness. Assessment
text assembles facts around the PM's own reasoning; it never invents it.

Host code here opens paths under the sandbox-writable `.pm/` tree only
through `pm_paths`, whose module docstring is the rule's home.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from . import IntegrityError, PmError, TypedNotSubmitted
from . import code_metrics
from . import git_ops
from . import plan as plan_mod
from . import pm_paths
from . import profiles
from . import prompts
from . import sandbox
from . import sessions
from . import state as state_mod
from .floor import FloorReport, evaluate_floor

_SLICE_ID_RE = re.compile(r"^Slice\s+(?P<number>\d+)$")

# Artifact rotation / observe polling.
_OBSERVE_POLL_SECONDS = 2.0
_OBSERVE_TAIL_LINES = 40
_OBSERVE_QUESTION_LINES = 40
_OBSERVE_QUESTION_BYTES = 4096
# How much of a question file is read at all: the caps above apply to the
# excerpt, and this one keeps an oversized file out of memory.
_QUESTION_READ_BYTES = 65536

# Controller-owned notes.md tripwire: a hard cap kept as a non-fatal warning,
# since a runaway notes file silently degrades every later Developer prompt.
_NOTES_SIZE_CAP_BYTES = 512 * 1024
# Branches a run must never land on by *implicit* default (an explicit
# --branch main is still honoured): per-slice commits piling onto a shared
# default branch.
_PROTECTED_DEFAULT_BRANCHES = frozenset({"main", "master"})

# The stop_reason recorded on attempt-budget exhaustion. Load-bearing: the
# exhaustion guard below matches on it, which is what makes the budget a
# genuine terminal stop rather than a status note — after exhaustion, only
# `finalize --stop` (record the story) and `stop` remain available.
_BUDGET_EXHAUSTED_REASON = "attempt budget exhausted"


def _notes_cap_warning(size: int) -> str | None:
    """The non-fatal over-cap warning for a notes.md of `size` bytes, or None."""
    if size <= _NOTES_SIZE_CAP_BYTES:
        return None
    return (
        f"notes.md is {size} bytes, over the {_NOTES_SIZE_CAP_BYTES}-byte (512 KiB) cap; "
        "a runaway notes file silently degrades every later Developer prompt — curate it down"
    )


def _refuse_if_budget_exhausted(state: dict[str, Any]) -> None:
    if state.get("status") == "needs-human" and state.get("stop_reason") == _BUDGET_EXHAUSTED_REASON:
        raise PmError(
            "attempt budget exhausted for the current slice; record the outcome with "
            "finalize --stop (or stop the run) — steering, sending, and acceptance are closed"
        )


def _require_judged(
    repo: Path,
    run_dir: Path,
    token: str,
    state: dict[str, Any],
    slice_id: str,
    *,
    ratcheted: bool,
) -> None:
    """The judgment gate on every exit from a Developer submission.

    Refuses (`PmError`, naming every gap) unless the current submission of
    `slice_id` is fully judged (`judgments.current_submission_gaps`). Callers
    invoke it after the risk ratchet and any budget kill, before any
    evidence, rotation or session change. A refusal persists state only when
    this command applied a `--risk elevated` ratchet, so the ratchet and its
    `risk-raise` event stay consistent; otherwise it writes nothing, and can
    never overwrite a judgment or review recorded concurrently. The same
    holds when the gate cannot be evaluated at all (a `PmError` such as a
    malformed event log): the ratchet is persisted, then the error re-raised.
    """
    from . import judgments

    try:
        # A malformed event log is a named error (exit 2), never a traceback.
        gaps = judgments.current_submission_gaps(state, judgments.read_events_or_raise(run_dir), repo, slice_id)
        if gaps:
            raise PmError(f"refused: the current submission of {slice_id} is unjudged — " + "; ".join(gaps))
    except PmError:
        if ratcheted:
            state_mod.save_state(run_dir, state, token)
        raise


# --- Path helpers ------------------------------------------------------------


def pm_dir(repo: Path) -> Path:
    return repo / ".pm"


def campaign_exclusions_path(repo: Path) -> Path:
    """`<repo>/.pm/campaign/exclusions.md`, the brief's Exclusions text `launch-child` leaves for `init_run`."""
    return pm_dir(repo) / "campaign" / "exclusions.md"


def runs_root(repo: Path) -> Path:
    return pm_dir(repo) / "runs"


def run_artifact_dir(repo: Path, run_id: str) -> Path:
    return runs_root(repo) / run_id


def notes_path(repo: Path, run_id: str) -> Path:
    return run_artifact_dir(repo, run_id) / "notes.md"


def slice_number(slice_id: str) -> int:
    match = _SLICE_ID_RE.match(slice_id)
    if not match:
        raise PmError(f"slice id {slice_id!r} is not in the expected 'Slice <N>' shape")
    return int(match.group("number"))


def slice_relative_dir(slice_id: str) -> str:
    """The `slices/slice-NNN` path segment shared by artifact dirs and mirrors."""
    return f"slices/slice-{slice_number(slice_id):03d}"


def slice_artifact_dir(repo: Path, run_id: str, slice_id: str) -> Path:
    return run_artifact_dir(repo, run_id) / slice_relative_dir(slice_id)


def write_pm_gitignore(repo: Path) -> None:
    """A self-ignoring `.pm/.gitignore` (a bare `*`) so the artifact tree never
    needs individual entries in the repository's own `.gitignore`. Written
    through `pm_paths.write_pm_text`, like every host write under `.pm/`."""
    pm_paths.write_pm_text(repo, pm_dir(repo) / ".gitignore", "*\n")


# --- Controller-owned originals + mirrors -------------------------------------
#
# PM-authored artifacts (notes.md, run-report.md,
# assessment.md, review reports) have their AUTHORITATIVE ORIGINAL under the
# run's state dir (outside the worktree, alongside run.json) and are MIRRORED
# into `.pm/` for human reading. Nothing is ever read back from the mirror for
# control decisions — only these write helpers touch the mirror side.


def notes_original_path(run_dir: Path) -> Path:
    return run_dir / "notes.md"


def slice_state_dir(run_dir: Path, slice_id: str) -> Path:
    return run_dir / slice_relative_dir(slice_id)


def mirror_artifact(repo: Path, run_dir: Path, run_id: str, relative_path: str) -> Path:
    """Copy an already-written ORIGINAL (under `run_dir`) to its `.pm/`
    mirror location, creating any missing mirror directories (this is what
    lets the report/mirror tree regenerate correctly after `.pm/` has been
    deleted entirely). The mirror side is written through `pm_paths.write_pm_bytes`,
    so a symlink planted in `.pm/` is refused (PmError), never followed.
    Returns the original path."""
    original = run_dir / relative_path
    mirror = run_artifact_dir(repo, run_id) / relative_path
    pm_paths.write_pm_bytes(repo, mirror, original.read_bytes())
    return original


def write_controller_artifact(repo: Path, run_dir: Path, run_id: str, relative_path: str, content: str) -> Path:
    """Write a PM-authored controller-owned artifact: the ORIGINAL under
    `run_dir`, then its `.pm/` mirror. Returns the original path."""
    original = run_dir / relative_path
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_text(content, encoding="utf-8")
    return mirror_artifact(repo, run_dir, run_id, relative_path)


def write_notes(repo: Path, run_dir: Path, run_id: str, *, text: str, mode: str) -> tuple[Path, str | None]:
    """Update the run notes safely: write the AUTHORITATIVE original under the
    run state dir, then re-mirror into `.pm/` (`write_controller_artifact`).

    This is the only sanctioned writer of `notes.md`. The `.pm/` mirror is
    regenerate-only, so a direct hand-edit to it is silently clobbered by the
    next `start-slice` re-mirror; routing every notes update through here
    removes that footgun. `mode` is "append" (add `text` as a new trailing
    block, separated by a blank line) or "set" (replace the whole file).
    Returns the original path and an optional over-cap warning.
    """
    if not text.strip():
        raise PmError("notes text must be non-empty (nothing to append or set)")
    original = notes_original_path(run_dir)
    if mode == "append":
        existing = original.read_text(encoding="utf-8") if original.exists() else ""
        if existing.strip():
            if not existing.endswith("\n"):
                existing += "\n"
            content = f"{existing}\n{text.rstrip()}\n"
        else:
            content = f"{text.rstrip()}\n"
    elif mode == "set":
        content = f"{text.rstrip()}\n"
    else:
        raise PmError(f"unknown notes mode: {mode!r}")
    write_controller_artifact(repo, run_dir, run_id, "notes.md", content)
    return original, _notes_cap_warning(original.stat().st_size)


def regenerate_report(repo: Path, run_dir: Path, state: dict[str, Any]) -> Path:
    """Regenerate `run-report.md` from controller-owned data alone and
    write its original + mirror. Needs no token: this writes a plain file,
    never `run.json`."""
    events = state_mod.read_events(run_dir)
    text = state_mod.render_run_report(state, events, run_dir)
    return write_controller_artifact(repo, run_dir, state["run_id"], "run-report.md", text)


# --- Shared state access ------------------------------------------------------


def repo_from_cwd(cwd: Path) -> Path:
    return git_ops.resolve_repo(cwd)


def load_writable_state(run_dir: Path, token: str) -> dict[str, Any]:
    """Load + MAC-verify state for a mutating command.

    An integrity failure is terminal by construction: the unauthenticated
    run.json is deliberately NOT rewritten or re-signed — re-signing would
    turn attacker-controlled bytes (say, a Developer marking its own slice
    accepted) into MAC-valid state. Left unsigned, every future mutating
    command keeps failing closed on the same IntegrityError, the tampered
    file survives as evidence, and recovery is the operator's decision
    (start a new run). Only the append-only event log records the
    detection, since events carry no authority.
    """
    try:
        return state_mod.load_state(run_dir, token)
    except IntegrityError as exc:
        try:
            state_mod.append_event(run_dir, "stop", note=f"state integrity check failed: {exc}")
        except PmError:
            pass
        raise


def slice_entry(state: dict[str, Any], slice_id: str) -> dict[str, Any] | None:
    for entry in state.get("slices", []):
        if isinstance(entry, dict) and entry.get("id") == slice_id:
            return entry
    return None


# --- Risk ratchet -------------------------------------------------------------


def apply_risk_ratchet(entry: dict[str, Any], current: dict[str, Any] | None, *, risk_flag: str | None) -> bool:
    """Raise a slice entry's (and, when given, the live current_slice's)
    `risk` to "elevated". `plan_risk` is never touched anywhere — it is the
    plan parser's immutable fact; the ratchet only ever raises the
    separate, mutable `risk` field, and a plan-elevated slice already
    satisfies "stays elevated" without any action here.

    Returns True iff `risk_flag` was supplied and valid, so the caller
    knows to log a `risk-raise` event. Raises `PmError` for any value other
    than "elevated" — the ratchet only ever raises, never lowers.
    """
    if risk_flag is None:
        return False
    if risk_flag != "elevated":
        raise PmError("risk can only be raised: pass --risk elevated (or omit --risk); it can never be lowered")
    entry["risk"] = "elevated"
    if current is not None:
        current["risk"] = "elevated"
    return True


# --- init ---------------------------------------------------------------------


@dataclass
class InitResult:
    run_id: str
    run_dir: Path
    token: str
    state: dict[str, Any]
    slices: list[plan_mod.PlanSlice]
    branch: str
    # What `sandbox.load_pinned_policy` warned about, for the caller to print.
    sandbox_warnings: list[str] = field(default_factory=list)


def init_run(
    repo: Path,
    plan_path: Path,
    *,
    harness: str,
    model: str | None,
    effort: str | None,
    branch: str | None,
    create_branch: str | None,
    attest: str | None,
    max_attempts: int | None,
    reviewer_tools: str | None,
    reviewer_model: str | None,
    reviewer_effort: str | None,
    harness_command: str | None,
    model_tag: str | None,
    run_tag: str | None,
    pm_model: str | None,
    policy: dict[str, Any] | None = None,
    sandbox_policy: Path | None = None,
) -> InitResult:
    """Preflight, branch setup, and state/artifact creation for `init`.

    Callers are expected to have already run `plan.plan_check_report` and
    stopped on errors (this function assumes the plan is clean); it does
    not re-check the plan. `model_tag` (the run's default Developer tag),
    `run_tag` and `pm_model` (the model in the PM seat) are stored as given,
    already validated by `state.tag_value`.
    `policy` is `plan.load_policy`'s result (or None): its protected entries
    and source digest are frozen into run state here, and the policy file is
    never read again for the rest of the run. A campaign child's Exclusions
    are frozen the same way (`_read_campaign_exclusions`), which refuses
    before anything is created.

    `sandbox_policy`, an `srt` base policy, makes the run sandboxed (Mode B,
    see `sandbox`): the policy is validated, `srt` required and the three
    derived policies computed before anything is created, so a refusal
    leaves no run directory, control directory, temp dir or new branch. The run's socket
    is `pm-run-<run id>`; its control directory
    `<common git dir>/pm-sandbox/<socket>/` receives `policy.json` (the PM
    outside, the plan's directory readable), `reviewer-policy.json`,
    `attach-policy.json` and the record (no pids yet), the temp dir is
    created, and run state gains the MAC-protected `sandbox` block. The
    server is not started here: `start-slice` starts it. A failure at any
    step after the run directory exists, in the sandbox setup or in the
    steps every init ends with (the `.pm` gitignore, the artifact directory,
    the `init` event), removes the control and temp directories this call
    created and leaves the run directory, whose token was never printed.
    """
    if not _executable_exists("tmux"):
        raise PmError("tmux is required to run PM; install it before running init")
    exclusions = _read_campaign_exclusions(repo)

    sandbox_base: dict[str, Any] | None = None
    sandbox_warnings: list[str] = []
    if sandbox_policy is not None:
        sandbox_policy = sandbox_policy.expanduser()
        # The policy every later server start re-checks is the one hashed: one read.
        sandbox_base, sandbox_warnings, policy_sha256 = sandbox.load_pinned_policy(sandbox_policy)
        # Absolute, so a later command run from the repository finds it, but
        # recorded as given rather than resolved: the SHA-256 pin, re-checked
        # at every server start, is what holds a retargeted link to account.
        sandbox_policy = sandbox_policy.absolute()
        # `check_binaries` refuses first when srt is absent.
        sandbox.check_binaries(sandbox_base)
        srt_version = sandbox.srt_version()
        sandbox.require_platform()

    if harness_command is None and harness not in profiles.SUPPORTED_HARNESSES:
        supported = ", ".join(profiles.SUPPORTED_HARNESSES)
        raise PmError(
            f"no PM harness profile is defined for {harness!r} and no --harness-command override was "
            f"given; supported harnesses: {supported}"
        )

    if harness_command:
        candidate_executable = profiles.command_executable(shlex.split(harness_command))
    else:
        candidate_executable = profiles.HARNESS_PROFILES[harness]["base_command"][0]
    if not candidate_executable or not _executable_exists(candidate_executable):
        raise PmError(f"harness executable not found on PATH: {candidate_executable!r}")

    # The run id is chosen here, before anything exists, because a sandboxed
    # run's socket, control directory and temp dir are named after it.
    root = state_mod.state_root(repo)
    run_id = state_mod.new_run_id({child.name for child in root.iterdir() if child.is_dir()} if root.exists() else ())
    derived: dict[str, dict[str, Any]] = {}
    if sandbox_base is not None:
        # Derived, and so refused, before `--create-branch` creates a branch or
        # `--branch` checks one out: the branch is named by the arguments, or
        # is the current one (that resolution is read-only).
        planned_branch = create_branch or branch or _resolve_init_branch(repo, branch=None, create_branch=None)
        socket = f"{sandbox.RUN_SOCKET_PREFIX}{run_id}"
        common = Path(git_ops.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
        control = sandbox.control_dir(common, socket)
        planned_tmpdir = sandbox.run_tmpdir(socket)
        for path, what in ((control, "control dir"), (planned_tmpdir, "temp dir")):
            if os.path.lexists(path):
                raise PmError(f"sandbox {what} already exists: {path}; another run may own socket {socket}")
        derived = sandbox.derive_run_policies(
            sandbox_base,
            repo=repo,
            branch=planned_branch,
            socket=socket,
            tmpdir=planned_tmpdir,
            control_root=control.parent,  # <common git dir>/pm-sandbox, which every policy denies
            plan_dir=plan_path.parent,
        )

    resolved_branch = _resolve_init_branch(repo, branch=branch, create_branch=create_branch)
    # Required in every case, including after a branch switch and on the
    # "use the current branch" path, which has no earlier clean check.
    git_ops.require_clean_worktree(repo)

    slices = plan_mod.parse_plan(plan_path)
    known_ids = {plan_slice.slice_id for plan_slice in slices}
    attested_ids: set[str] = set()
    if attest:
        attested_ids = {piece.strip() for piece in attest.split(",") if piece.strip()}
        unknown = attested_ids - known_ids
        if unknown:
            raise PmError(f"--attest names unknown slice id(s): {', '.join(sorted(unknown))}")

    entries = [
        {
            "id": plan_slice.slice_id,
            "title": plan_slice.title,
            "status": "attested" if plan_slice.slice_id in attested_ids else None,
            "risk": plan_slice.plan_risk,
            "plan_risk": plan_slice.plan_risk,
            "difficulty": plan_slice.difficulty,
            "criteria_total": plan_slice.criteria_total,
            "commit": None,
            "attempts": 0,
        }
        for plan_slice in slices
    ]

    harness_block = {
        "name": harness,
        "model": model,
        "effort": effort,
        "model_tag": model_tag,
        "command_override": harness_command,
    }
    reviewer_block = {
        "tools": list(profiles.parse_reviewer_tools(reviewer_tools)),
        "model": reviewer_model,
        "effort": reviewer_effort,
    }
    policy_block = {
        "max_attempts": max_attempts if max_attempts is not None else 10,
        "protected_paths": policy["protected_paths"] if policy else [],
        "protected_paths_source": {"path": policy["path"], "sha256": policy["sha256"]} if policy else None,
    }

    note = (
        f"harness={harness} branch={resolved_branch} slices={len(slices)} "
        f"protected={len(policy_block['protected_paths'])}"
    )
    state, token, run_dir = state_mod.create_run(
        repo,
        plan_path=plan_path,
        plan_sha256=plan_mod.plan_digest(plan_path),
        slice_count=len(slices),
        branch=resolved_branch,
        harness=harness_block,
        reviewer=reviewer_block,
        policy=policy_block,
        slices=entries,
        run_id=run_id,
        run_tag=run_tag,
        pm_model=pm_model,
        exclusions=exclusions,
    )

    if sandbox_base is None:
        _finish_init(repo, run_dir, state["run_id"], note)
    else:
        # What this call created, and so may remove on failure.
        control_created = False
        tmpdir: Path | None = None
        try:
            try:
                control.mkdir(parents=True)
            except FileExistsError:
                raise PmError(f"sandbox control dir already exists: {control}; another run created it") from None
            control_created = True
            tmpdir = sandbox.make_tmpdir(socket)
            for name, content in derived.items():
                sandbox.write_control_file(control, name, content)
            sandbox.write_record(
                control,
                worktree=str(repo),
                branch=resolved_branch,
                socket=socket,
                tmpdir=str(tmpdir),
                policy=str(sandbox_policy),
                policy_sha256=policy_sha256,
                srt_version=srt_version,
                srt_pid=None,
                server_pid=None,
                started_at=None,
            )
            state["sandbox"] = {
                "policy": str(sandbox_policy),
                "policy_sha256": policy_sha256,
                "socket": socket,
                "control_dir": str(control),
            }
            state_mod.save_state(run_dir, state, token)
            _finish_init(repo, run_dir, state["run_id"], f"{note} sandbox={socket}")
        except BaseException as exc:
            # Cleanup must never replace the failure it is cleaning up after.
            removed: list[str] = []
            try:
                if tmpdir is not None and sandbox.remove_tmpdir(tmpdir):
                    removed.append(str(tmpdir))
                if control_created and os.path.lexists(control):
                    shutil.rmtree(control)
                    removed.append(str(control))
            except BaseException as cleanup_exc:
                removed.append(f"(cleanup failed: {cleanup_exc})")
            left = (
                f"sandboxed init failed after creating run directory {run_dir}, which is unusable (its token was "
                f"never printed); removed: {', '.join(removed) or 'nothing'}"
            )
            if not isinstance(exc, Exception):
                # An interrupt propagates as itself, carrying what was removed.
                exc.add_note(left)
                raise
            raise PmError(f"{exc}; {left}") from exc

    return InitResult(
        run_id=state["run_id"],
        run_dir=run_dir,
        token=token,
        state=state,
        slices=slices,
        branch=resolved_branch,
        sandbox_warnings=sandbox_warnings,
    )


def _read_campaign_exclusions(repo: Path) -> dict[str, str] | None:
    """The run-state `exclusions` block (`text` and its `sha256`) for a campaign child, None for any other run.

    A worktree is a campaign child's when `launch-child` left a launcher or an
    Exclusions file in it. The file is child-writable, so it is read here once
    and only the copy in run state is used afterwards. PmError naming the file
    when a child's worktree has none that can be read: its seats would
    otherwise never be told what the owner excluded.
    """
    path = campaign_exclusions_path(repo)
    try:
        data = pm_paths.read_pm_bytes(repo, path)
        text = data.decode("utf-8")
    except FileNotFoundError:
        if not pm_paths.pm_file_present(repo, path.parent / "launcher.md"):
            return None
        raise PmError(
            f"this worktree is a campaign child's, but {path} is missing; launch-child writes it from the brief's "
            "## Exclusions, and every seat's prompt carries it"
        ) from None
    except (OSError, UnicodeDecodeError) as exc:
        raise PmError(f"the campaign's exclusions could not be read: {path} ({exc})") from exc
    if not text.strip():
        raise PmError(
            f"the campaign's exclusions file is blank: {path}; launch-child writes `none` when there are none"
        )
    return {"text": text, "sha256": hashlib.sha256(data).hexdigest()}


def frozen_exclusions(state: dict[str, Any]) -> str | None:
    """The Exclusions text `init` froze, which both prompts render, or None for a run with none.

    An absent or null block (`init` found no `.pm/campaign/exclusions.md`, or
    the run is from before the key existed) is none; any other malformed one is a PmError, never read as
    "nothing is excluded".
    """
    block = state.get("exclusions")
    if block is None:
        return None
    text = block.get("text") if isinstance(block, dict) else None
    if not isinstance(text, str) or not text.strip():
        raise PmError("run state has an 'exclusions' block without its text")
    return text


def _finish_init(repo: Path, run_dir: Path, run_id: str, note: str) -> None:
    """`init`'s last steps once run state is saved: the `.pm` gitignore, the
    run's artifact directory and the `init` event."""
    write_pm_gitignore(repo)
    pm_paths.ensure_pm_dir(repo, run_artifact_dir(repo, run_id) / "slices")
    state_mod.append_event(run_dir, "init", note=note)


def _executable_exists(executable: str) -> bool:
    return shutil.which(executable) is not None


def _resolve_init_branch(repo: Path, *, branch: str | None, create_branch: str | None) -> str:
    if create_branch:
        git_ops.require_clean_worktree(repo)
        git_ops.git(repo, "checkout", "-b", create_branch)
        return create_branch
    if branch:
        git_ops.require_clean_worktree(repo)
        returncode, _stdout, _stderr = git_ops.git_result(repo, "rev-parse", "--verify", f"refs/heads/{branch}")
        if returncode != 0:
            raise PmError(f"branch {branch!r} does not exist; create it first or pass --create-branch")
        git_ops.git(repo, "checkout", branch)
        return branch
    current = git_ops.current_branch(repo)
    if current is None:
        raise PmError(
            "current HEAD is detached or the repository is unborn; pass --branch <existing> or "
            "--create-branch <new> so PM has a named branch to operate on"
        )
    if current in _PROTECTED_DEFAULT_BRANCHES:
        raise PmError(
            f"refusing to run PM on the default branch {current!r} by implicit default: every slice "
            f"commit would land directly on it. Pass --create-branch <new> for a dedicated run branch, "
            f"or --branch {current} to operate on it deliberately."
        )
    return current


# --- status ---------------------------------------------------------------


@dataclass
class StatusResult:
    state: dict[str, Any]
    slices: list[plan_mod.PlanSlice] | None
    plan_error: str | None
    next_slice_id: str | None
    next_slice_eligible: bool | None
    next_slice_reasons: list[str]
    current_session_alive: bool | None


def status(repo: Path, run_dir: Path, token: str | None = None) -> StatusResult:
    # Opportunistically MAC-verified when the controller's token is
    # available: the PM agent acts on status output between mutating
    # commands, so a tampered state should surface here, not one command
    # later. Tokenless (human) reads stay unverified, as documented.
    state = state_mod.load_state(run_dir, token)
    # A sandboxed run's session lives on its own server only, so the socket
    # refusal applies to tokenless (human) reads as well.
    sandbox.require_run_socket(state)
    plan_error: str | None = None
    slices: list[plan_mod.PlanSlice] | None = None
    try:
        slices = plan_mod.parse_plan(Path(state["plan"]["path"]))
    except OSError as exc:
        plan_error = str(exc)

    next_slice_id = None
    next_eligible: bool | None = None
    next_reasons: list[str] = []
    if slices is not None:
        approved_ids = frozenset((state.get("approvals") or {}).keys())
        next_plan_slice = plan_mod.next_slice(slices, state)
        if next_plan_slice is not None:
            next_slice_id = next_plan_slice.slice_id
            next_eligible, next_reasons = plan_mod.eligibility(next_plan_slice, approved_ids)

    current = state.get("current_slice")
    current_alive: bool | None = None
    if current and current.get("tmux_session"):
        current_alive = sessions.session_exists(current["tmux_session"])

    return StatusResult(
        state=state,
        slices=slices,
        plan_error=plan_error,
        next_slice_id=next_slice_id,
        next_slice_eligible=next_eligible,
        next_slice_reasons=next_reasons,
        current_session_alive=current_alive,
    )


# --- approve ----------------------------------------------------------------


def approve(repo: Path, run_dir: Path, token: str, *, slice_id: str, reason: str) -> dict[str, Any]:
    state = load_writable_state(run_dir, token)
    slices = plan_mod.parse_plan(Path(state["plan"]["path"]))
    plan_slice = plan_mod.plan_slice_by_id(slices, slice_id)
    if plan_slice is None:
        raise PmError(f"{slice_id} was not found in the plan")
    if plan_slice.approval_needed is not True:
        raise PmError(
            f"{slice_id} is not approval-gated (its Risk Flags 'Approval needed before implementation:' "
            f"line is {plan_slice.approval_needed!r}, not an explicit 'yes'); an unclear or absent flag "
            "is a planning defect that approval cannot clear"
        )
    approvals = dict(state.get("approvals") or {})
    approvals[slice_id] = {"at": state_mod.utc_now_iso(), "reason": reason}
    state["approvals"] = approvals
    state_mod.save_state(run_dir, state, token)
    state_mod.append_event(run_dir, "approve", slice_id=slice_id, note=reason)
    return state


# --- grant --------------------------------------------------------------------


@dataclass
class GrantOutcome:
    slice_id: str
    path: str
    elevated: bool  # True iff this grant raised the slice's risk
    grant_count: int  # grants now recorded on the slice


def grant(repo: Path, run_dir: Path, token: str, *, slice_id: str, path: str, evidence: str) -> GrantOutcome:
    """PM extends the slice's *effective* authorized surface by one path, on
    recorded repository evidence. The plan file is never touched — a grant
    lives only in run state, alongside the plan's own frozen entries.

    The grant ratchets the slice's risk to elevated, and — separately, and the
    load-bearing effect — stales every review already recorded for the slice
    (`is_review_fresh`), so both mandatory reviews must be re-commissioned
    after it. Without that, a slice already elevated would keep reviews whose
    prompts could not have named the grant, and the ratchet alone would
    require nothing new.

    A grant is not retroactive absolution: fact 5 still evaluates the *final*
    state against the effective surface at acceptance time. Nothing here proves
    the grant preceded the edit it authorizes — a reviewer never receives the
    event log, and the floor has no per-file timestamps. PM and the human can
    read grant-vs-commit ordering from the event log and git history; a
    reviewer can flag it only from repository evidence in front of it. That
    guarantee sits with judgement over evidence, not with a mechanism.
    """
    stripped_evidence = evidence.strip()
    if len(stripped_evidence) < _GRANT_EVIDENCE_MIN_CHARS:
        raise PmError(
            f"--evidence must be at least {_GRANT_EVIDENCE_MIN_CHARS} characters after stripping "
            "whitespace; the grant record is the accountability record for an authorization change, "
            "not a rubber stamp"
        )

    # A background reviewer records itself under `locked_update` between a
    # separate load-and-save's two writes, and `grant` runs mid-slice, often
    # right after a reviewer flagged something — the one command that
    # genuinely races a concurrently-recorded review. `locked_update` holds
    # the lock across the whole read-check-write, so no reviewer write can
    # land in that window and be reverted by this whole-snapshot write.
    with state_mod.locked_update(run_dir, token) as state:
        _refuse_if_budget_exhausted(state)

        current = state.get("current_slice")
        if not current or current.get("id") != slice_id:
            raise PmError(
                f"{slice_id} is not the current in-flight slice; a grant can only widen the surface of "
                f"the slice presently running (current: {current.get('id') if current else None})"
            )

        plan_path = Path(state["plan"]["path"])
        # Read only if the plan is still the frozen one: the plan is about to be
        # re-parsed for the redundancy check below, and a mid-run edit to it is
        # `start_slice`'s stop to record, not this command's.
        plan_mod.verify_plan_unchanged(state, plan_path)

        slices = plan_mod.parse_plan(plan_path)
        plan_slice = plan_mod.plan_slice_by_id(slices, slice_id)
        if plan_slice is None:
            raise PmError(f"{slice_id} was not found in the plan")

        entry = slice_entry(state, slice_id)
        if entry is None:
            raise PmError(f"{slice_id} is not present in the run's slice entries")

        entry_error = plan_mod.authorized_entry_error(path)
        if entry_error:
            raise PmError(f"invalid grant path: {entry_error}")

        normalized = git_ops.normalize_authorized_entry(path)

        # A grant authorizes one exact file path. PM's evidence is about one
        # discovered path, and a pattern authorizes files it has no evidence
        # for — it can also alias a surface the toolkit must refuse ('*.toml'
        # reaches pyproject.toml, 'config/' reaches config/package.json),
        # making the dangerous-surface refusal below evadable. Checked before
        # that refusal, on `normalized`, so no glob or directory spelling can
        # survive to be shape-inspected as if it were a single file.
        if normalized.endswith("/") or git_ops.has_glob(normalized):
            raise PmError(
                f"grant refused: {normalized!r} is a directory or glob, and a grant authorizes one exact "
                "file path. PM's evidence is about one discovered path, and a pattern authorizes files it "
                "has no evidence for — it can also alias a surface the toolkit must refuse ('*.toml' "
                "reaches pyproject.toml, 'config/' reaches config/package.json). Write write envelopes in "
                "the plan, where check-plan lints them and a human approved them; grant discovered files "
                "one at a time."
            )

        lint = plan_mod.surface_lint(path)
        if lint is not None:
            raise PmError(
                f"grant refused: {lint}; a grant cannot enter a surface PM cannot mechanically police — "
                "isolate it into its own approval-gated slice instead"
            )

        # A plain path naming a real directory matches only an identical changed
        # path, so it would authorize nothing beneath it while still ratcheting the
        # slice to elevated — the grant PM meant to make silently does nothing, and
        # fact 5 fails again on the same file. Refused rather than warned: a path
        # that is a directory in the worktree cannot also be the file PM meant.
        dir_lint = plan_mod.directory_surface_lint(path, repo)
        if dir_lint is not None:
            raise PmError(f"grant refused: {dir_lint}")

        # Protected paths were frozen from the policy file at `init` and are
        # read from run state only. Checked after the path-shape refusals
        # above (invalid entry, glob or directory, dependency/license/whole-repo
        # shape, existing directory), which keep their own messages, and
        # before the already-authorized refusal, so a protected path is never
        # reported as merely already authorized. `is_protected_path`, not
        # `is_authorized_path`: a plain entry naming a directory protects its
        # subtree, as the plan-time overlap check already treats it.
        if git_ops.is_protected_path(normalized, plan_mod.protected_paths(state)):
            raise PmError(
                f"grant refused: {normalized!r} is a protected path (policy frozen at init); no grant can reach it"
            )

        # A grant into a path already covered by the effective surface would still
        # ratchet the slice to elevated and mandate two reviews for nothing, so a
        # no-op is refused rather than silently recorded.
        if git_ops.is_authorized_path(normalized, plan_mod.effective_authorized_files(plan_slice, state)):
            raise PmError(f"{normalized!r} is already within the effective authorized surface; no grant is needed")

        grants = entry.setdefault("grants", [])
        grants.append({"path": normalized, "evidence": stripped_evidence, "at": state_mod.utc_now_iso()})

        was_elevated = entry.get("risk") == "elevated"
        apply_risk_ratchet(entry, current, risk_flag="elevated")
        grant_count = len(grants)

    # Outside the `with` block: `_advisory_lock` is not reentrant, and
    # `append_event` takes it itself, so calling it while `locked_update`
    # still held the lock would deadlock.
    first_line = stripped_evidence.splitlines()[0][:120]
    state_mod.append_event(run_dir, "grant", slice_id=slice_id, note=f"{normalized}: {first_line}")
    if not was_elevated:
        state_mod.append_event(
            run_dir, "risk-raise", slice_id=slice_id, note="risk raised to elevated by surface grant"
        )

    return GrantOutcome(slice_id=slice_id, path=normalized, elevated=not was_elevated, grant_count=grant_count)


# --- start-slice --------------------------------------------------------------


@dataclass
class StartSliceOutcome:
    kind: str  # all_complete | blocked | plan_changed | attempts_exhausted | launched | relaunched
    slice_id: str | None = None
    reasons: list[str] = field(default_factory=list)
    attempt: int | None = None
    session: str | None = None
    reaped: list[str] = field(default_factory=list)
    message: str = ""
    notes_warning: str | None = None
    # A sandboxed run: the socket of the server this launch started (None
    # when it was already running or the run is unsandboxed), and what the
    # all-complete teardown did (None when no teardown ran).
    server_started_on: str | None = None
    sandbox_notes: list[str] | None = None


def _latest_submission(run_dir: Path, slice_id: str) -> int:
    """The number of `slice_id`'s latest submission, -1 when it has none.

    Submissions are numbered from 0 by the slice's `launch`, `relaunch` and
    `steer` events, across every launch window. The attempt budget is not a
    substitute: a fresh launch of a slice `finalize --stop` ended restarts it
    at 0, so artifact names taken from it collide with the earlier window's.
    """
    from . import judgments

    return judgments.developer_origin_count(judgments.read_events_or_raise(run_dir), slice_id) - 1


def _rotate_prior_attempt(repo: Path, artifact_dir: Path, superseded_attempt: int) -> list[Path]:
    # `superseded_attempt` is the outgoing submission's number
    # (`_latest_submission`), so `attempt-<n>/` never names two submissions.
    #
    # `validation.md` rotates with the rest: it is Developer-authored evidence
    # PM assesses the attempt against, so a steer or relaunch that left the
    # prior attempt's copy in place would present stale evidence as this
    # attempt's own.
    #
    # Returns the archived paths (empty if there was nothing to rotate) so a
    # caller that later fails to deliver can restore exactly those files with
    # `_restore_rotated_attempt` — see finalize_steer.
    #
    # An open `question.md` rotates too: it belongs to the attempt that asked
    # it, and left in place it would read as the new attempt's question.
    # Answered questions (`question-<n>.md`) and their `answer-<n>.md` files
    # stay at the top level, numbered across the whole slice.
    #
    # Submission `n` can be archived twice: a launch or steer that rotated but
    # was never recorded (a typed-but-unsubmitted steer, a launch that failed)
    # leaves the number unconsumed, and `observe`, `finalize` and `stop` then
    # rewrite pane captures for the same submission. `rename` replaces an
    # existing name silently and an archived file is evidence, so a second set
    # goes to the first `attempt-<n>.<k>/` (k = 1, 2, ...) holding none of the
    # names, and nothing is overwritten or refused.
    #
    # Each candidate is created through `pm_paths.ensure_pm_dir` before it is
    # inspected, so a symlink planted at `attempt-<n>` (or above it) is refused
    # before anything moves rather than moving the files into whatever it points
    # at; `lexists` then counts a link planted at a name inside it as taken. The
    # renames themselves move names, never content, and `rename` does not
    # follow a leaf link.
    names = ("result.json", "pane.txt", "pane-live.txt", "validation.md", "question.md")
    present = [name for name in names if (artifact_dir / name).exists()]
    if not present:
        return []
    destination = artifact_dir / f"attempt-{superseded_attempt}"
    copy = 0
    while True:
        pm_paths.ensure_pm_dir(repo, destination)
        if not any(os.path.lexists(destination / name) for name in present):
            break
        copy += 1
        destination = artifact_dir / f"attempt-{superseded_attempt}.{copy}"
    for name in present:
        (artifact_dir / name).rename(destination / name)
    return [destination / name for name in present]


def _restore_rotated_attempt(artifact_dir: Path, archived: list[Path]) -> None:
    # Mirror image of `_rotate_prior_attempt`, for a caller that rotated
    # speculatively and then proved delivery never happened: moves the
    # `archived` files back to the top level. A no-op if rotation itself was
    # a no-op (archived == []).
    for source_path in archived:
        destination = artifact_dir / source_path.name
        try:
            # Hardlink-then-unlink instead of rename: os.link is atomic
            # against an existing destination (unlike exists()-then-rename),
            # so a fresh file the live session writes in this same window
            # (e.g. it finishes right as send_line's dead-session recheck
            # fires) can never be clobbered by the stale archived copy, and
            # `follow_symlinks=False` links a planted link as itself, never
            # the file it names. Best-effort: any failure here (including
            # that FileExistsError) must not mask the proven-undelivered
            # PmError being raised.
            os.link(source_path, destination, follow_symlinks=False)
            source_path.unlink()
        except OSError:
            continue


def start_slice(
    repo: Path,
    run_dir: Path,
    token: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    model_tag: str | None = None,
    reviewer_tools: str | None = None,
    harness_command: str | None = None,
    risk: str | None = None,
) -> StartSliceOutcome:
    """`start-slice`: launch (or relaunch) the next eligible slice's Developer.

    On a sandboxed run it refuses first, through `sandbox.require_run_socket`,
    unless `PM_TMUX_SOCKET` names the run's socket. Before anything of the
    launch is written it ensures the run's sandboxed server
    (`sandbox.ensure_run_server`: started and verified when absent, refused
    when the server on the socket is not this run's), and then creates the
    session through that server (`sessions.start_session_via_server`), never
    with a bare `new-session`; the outcome's `server_started_on` names the
    socket when this call started the server; after a `stop` removed the
    run's sandbox, that call rebuilds it first. An all-attested run is
    completed here, and a sandboxed one torn down (`sandbox.teardown_run`),
    its notes in `sandbox_notes`; on a run already complete the teardown is
    retried whenever anything of its sandbox is left, or its `sandbox-stopped`
    event was lost (`sandbox.sandbox_left`), so a teardown that failed at the
    run end can be finished. A teardown that fails raises PmError saying the
    run's completion is recorded.
    """
    state = load_writable_state(run_dir, token)
    sandbox.require_run_socket(state)
    run_id = state["run_id"]
    plan_path = Path(state["plan"]["path"])

    try:
        plan_mod.verify_plan_unchanged(state, plan_path)
    except PmError as exc:
        state["status"] = "needs-human"
        state["stop_reason"] = "plan file changed mid-run"
        state_mod.save_state(run_dir, state, token)
        state_mod.append_event(run_dir, "plan-changed", note=str(exc))
        return StartSliceOutcome(kind="plan_changed", message=str(exc))

    slices = plan_mod.parse_plan(plan_path)

    current = state.get("current_slice")
    relaunch = False
    plan_slice: plan_mod.PlanSlice | None = None
    if current and current.get("id"):
        entry = slice_entry(state, current["id"])
        if entry is not None and entry.get("status") not in ("accepted", "attested"):
            plan_slice = plan_mod.plan_slice_by_id(slices, current["id"])
            relaunch = plan_slice is not None

    if not relaunch:
        plan_slice = plan_mod.next_slice(slices, state)
        if plan_slice is None:
            # The run ends with a final state write and report regeneration,
            # so an all-attested run reaches completion here rather than
            # idling as "active" forever.
            sandbox_notes: list[str] | None = None
            completing = state.get("status") != "complete"
            if completing:
                state["status"] = "complete"
                state["stop_reason"] = None
                state_mod.save_state(run_dir, state, token)
                state_mod.append_event(run_dir, "complete", note="all slices accepted or attested")
            # The run end takes a sandboxed run's server down with it; on a run
            # already complete, a teardown that failed before is retried while
            # anything of the sandbox is left or its event is missing.
            if completing or sandbox.sandbox_left(state, repo=repo, run_dir=run_dir):
                try:
                    sandbox_notes = sandbox.teardown_run(
                        state, repo=repo, run_dir=run_dir, recorded="the run's completion is recorded"
                    )
                finally:
                    regenerate_report(repo, run_dir, state)
            return StartSliceOutcome(kind="all_complete", sandbox_notes=sandbox_notes)

    assert plan_slice is not None
    approved_ids = frozenset((state.get("approvals") or {}).keys())
    eligible, reasons = plan_mod.eligibility(plan_slice, approved_ids)
    if not eligible:
        return StartSliceOutcome(kind="blocked", slice_id=plan_slice.slice_id, reasons=reasons)

    current_branch = git_ops.current_branch(repo)
    if current_branch != state.get("branch"):
        raise PmError(
            f"current branch {current_branch!r} does not match the run's recorded branch "
            f"{state.get('branch')!r}; switch back before starting a slice"
        )
    if not relaunch:
        git_ops.require_clean_worktree(repo)

    entry = slice_entry(state, plan_slice.slice_id)
    if entry is None:
        raise PmError(f"{plan_slice.slice_id} is not present in the run's slice entries")

    if risk is not None:
        # `current` here (if any) belongs to whichever slice was previously
        # in flight, not necessarily this one; new_current is always built
        # fresh from entry["risk"] below, so mutating only the entry is
        # sufficient — nothing reads a stale `current["risk"]` afterward.
        apply_risk_ratchet(entry, None, risk_flag=risk)
        state_mod.append_event(
            run_dir, "risk-raise", slice_id=plan_slice.slice_id, note="operator-raised via start-slice --risk elevated"
        )

    policy = state.get("policy") or {}
    max_attempts = int(policy.get("max_attempts", 10))

    if relaunch:
        attempts = int(entry.get("attempts", 0)) + 1
        if attempts > max_attempts:
            # Exhaustion is a mandatory stop: kill the live session so
            # nothing keeps working past the budget; the slice stays current
            # so finalize --stop can record the full story.
            session = current.get("tmux_session") if current else None
            if session:
                sessions.force_stop(session)
            state["status"] = "needs-human"
            state["stop_reason"] = _BUDGET_EXHAUSTED_REASON
            state_mod.save_state(run_dir, state, token)
            state_mod.append_event(
                run_dir,
                "stop",
                slice_id=plan_slice.slice_id,
                note=_BUDGET_EXHAUSTED_REASON,
                data={"cause": "developer"},
            )
            return StartSliceOutcome(kind="attempts_exhausted", slice_id=plan_slice.slice_id)
        # A supplied --risk was ratcheted above: any other value raised there.
        _require_judged(repo, run_dir, token, state, plan_slice.slice_id, ratcheted=risk is not None)
    else:
        attempts = 0

    # A sandboxed run's server comes up (or is proven to be this run's) before
    # anything of the launch is rotated, reaped or written.
    run_socket: str | None = None
    server_started_on: str | None = None
    if sandbox.records_sandbox(state):
        run_socket = state["sandbox"]["socket"]
        if sandbox.ensure_run_server(state, repo=repo):
            server_started_on = run_socket

    artifact_dir = slice_artifact_dir(repo, run_id, plan_slice.slice_id)
    pm_paths.ensure_pm_dir(repo, artifact_dir)

    outgoing = max(_latest_submission(run_dir, plan_slice.slice_id), 0)

    reaped: list[str] = []
    for name in sessions.sessions_for_run(run_id):
        sessions.force_stop(name)
        reaped.append(name)

    # Every launch archives what the latest submission left at the top level,
    # not only a relaunch: a fresh launch of a slice `finalize --stop` ended
    # finds that stopped submission's files there, and its result.json would
    # end `observe --wait` at once and satisfy floor fact 4. After the reap,
    # so a live outgoing session cannot write its result.json between the
    # archive and its kill; `kill-session` does not wait for the pane's
    # process to exit, so a file written on its way out can still land after
    # this. Files present before any recorded submission belong to none and
    # are archived as attempt-0's.
    _rotate_prior_attempt(repo, artifact_dir, outgoing)

    if relaunch:
        before_head = current.get("before_head") if current else None
    else:
        before_head = git_ops.git_head(repo)
        pm_paths.write_pm_text(repo, artifact_dir / "status-before.txt", git_ops.git_status_text(repo))

    # Controller-owned notes.md: the PM agent curates the ORIGINAL (under
    # run_dir) via the `notes` command (write_notes) — start-slice's job here
    # is only to create it if absent, mirror it into `.pm/` (PM_NOTES_PATH
    # points at the mirror, since the Developer reads .pm/, never the state
    # dir) on every launch, and tripwire-warn (non-fatal) when the original
    # has grown past the cap.
    original_notes = notes_original_path(run_dir)
    if not original_notes.exists():
        original_notes.parent.mkdir(parents=True, exist_ok=True)
        original_notes.write_text("", encoding="utf-8")
    notes_warning = _notes_cap_warning(original_notes.stat().st_size)
    slice_notes_path = notes_path(repo, run_id)
    pm_paths.write_pm_bytes(repo, slice_notes_path, original_notes.read_bytes())

    result_path = artifact_dir / "result.json"
    question_path = artifact_dir / "question.md"
    # Inside a sandbox: inherited, when this PM already runs under `srt` (a
    # campaign child), or the run's own sandboxed server (Mode B).
    sandboxed = sandbox.inside_sandbox() or sandbox.records_sandbox(state)
    prompt_text = prompts.render_developer_prompt(
        plan_slice,
        plan_path=plan_path,
        artifact_dir=artifact_dir,
        notes_path=slice_notes_path,
        result_path=result_path,
        before_head=before_head,
        granted_surface=plan_mod.slice_grants(state, plan_slice.slice_id),
        question_path=question_path,
        exclusions=frozen_exclusions(state),
        sandboxed=sandboxed,
    )
    prompt_path = artifact_dir / "prompt.md"
    pm_paths.write_pm_text(repo, prompt_path, prompt_text)

    env = {
        "PM_SLICE_ARTIFACT_DIR": str(artifact_dir),
        "PM_PLAN_PATH": str(plan_path),
        "PM_SLICE_ID": plan_slice.slice_id,
        "PM_NOTES_PATH": str(slice_notes_path),
        "PM_RESULT_PATH": str(result_path),
        "PM_QUESTION_PATH": str(question_path),
    }

    harness_block = state.get("harness") or {}
    harness_name = harness_block.get("name")
    effective_override = harness_command or harness_block.get("command_override")
    launch_model = model or harness_block.get("model")
    launch_effort = effort or harness_block.get("effort")
    launch_model_tag = model_tag or harness_block.get("model_tag")

    command, expected_model_display = profiles.launch_command(
        harness_name,
        override=effective_override or None,
        model=launch_model,
        effort=launch_effort,
        sandboxed=sandboxed,
    )

    session_name = sessions.session_name(run_id, slice_number(plan_slice.slice_id), attempts)
    if run_socket is None:
        sessions.start_session(session_name, repo, command, env)
    else:
        # Through the server, never a bare new-session: with no server
        # answering it fails instead of starting an unsandboxed one.
        sessions.start_session_via_server(run_socket, session_name, repo, command, env)
    launch_executable = profiles.command_executable(shlex.split(command))
    # The session is live from here but is not recorded in `current_slice`
    # until `save_state` succeeds, so anything that raises anywhere in between
    # would otherwise strand a running Developer session that no state names —
    # invisible to `observe`, `finalize`, and `stop`'s recorded-session path.
    # Readiness and injection both fail closed on a trust prompt, a
    # credential/approval prompt, or a session that exits early, and the
    # persistence itself can fail on a full or read-only state dir, so this is
    # a reachable path, not a theoretical one. The guard therefore spans the
    # whole window rather than the launch handshake alone.
    try:
        sessions.wait_until_ready(session_name, launch_executable, expected_model_display=expected_model_display)
        sessions.send_prompt(session_name, prompts.render_launch_pointer(prompt_path))

        # `new_current` below discards the outgoing slice's recorded pgids.
        _reap_reviewers(run_dir, token, current if relaunch else None)

        now = state_mod.utc_now_iso()
        launch_kind = "relaunch" if relaunch else "launch"
        new_current: dict[str, Any] = {
            "id": plan_slice.slice_id,
            "artifact_dir": str(artifact_dir),
            "tmux_session": session_name,
            "before_head": before_head,
            "started_at": (current.get("started_at") if relaunch and current and current.get("started_at") else now),
            "attempts": attempts,
            "risk": entry.get("risk", plan_slice.plan_risk),
            "plan_risk": plan_slice.plan_risk,
            "reviewer_pids": [],
            "developer": {
                "tool": "custom" if effective_override else harness_name,
                "model": launch_model,
                # An omitted effort is a known, repeatable fact on the
                # COMPOSED path only -- ran at the harness/model's own
                # default. Under an override there is no harness profile in
                # play, so an omitted effort stays an honest null rather
                # than an invented "default". `launch_model` may still
                # legitimately be unset with no override (no model
                # configured at all).
                "effort": launch_effort if effective_override else (launch_effort or "default"),
                "model_tag": launch_model_tag,
            },
        }
        launch_overrides: dict[str, Any] = {
            key: value for key, value in (("model", model), ("effort", effort)) if value
        }
        if reviewer_tools:
            # review._resolve_tool prefers this per-slice record over the
            # run-level reviewer configuration.
            launch_overrides["reviewer_tools"] = list(profiles.parse_reviewer_tools(reviewer_tools))
        if launch_overrides:
            new_current["launch"] = launch_overrides

        state["current_slice"] = new_current
        entry["attempts"] = attempts
        # A successful launch reactivates a run that a human resumed after a
        # stop/needs-human pause; tampered state can never reach here (the MAC
        # check above fails closed before any launch).
        state["status"] = "active"
        # The origin event is appended BEFORE the state save: a saved
        # submission whose event append then failed would hide a live session
        # under the previous origin's judgment, whereas an event whose save
        # then failed is a visible phantom origin that is judged unavailable.
        note = f"attempt {attempts}"
        if reaped:
            note += f"; reaped stale sessions: {', '.join(reaped)}"
        state_mod.append_event(
            run_dir,
            launch_kind,
            slice_id=plan_slice.slice_id,
            note=note,
            evidence=str(prompt_path),
            data={"developer": new_current["developer"]},
        )
        state_mod.save_state(run_dir, state, token)
    except BaseException:
        # Best-effort cleanup that must never replace the failure it is
        # cleaning up after: the operator needs the trust prompt, credential
        # prompt, or write error that actually stopped the launch, not
        # whatever tmux said on the way out.
        try:
            sessions.force_stop(session_name)
        except BaseException:
            pass
        raise

    return StartSliceOutcome(
        kind="relaunched" if relaunch else "launched",
        slice_id=plan_slice.slice_id,
        attempt=attempts,
        session=session_name,
        reaped=reaped,
        notes_warning=notes_warning,
        server_started_on=server_started_on,
    )


# --- observe ------------------------------------------------------------------


@dataclass
class ObserveOutcome:
    has_current_slice: bool
    running: bool = False
    pane_changed: bool = False
    result_present: bool = False
    result_status: str | None = None
    dialog_markers: dict[str, Any] = field(default_factory=lambda: {"present": False, "kinds": [], "markers": []})
    tail: str = ""
    slice_id: str | None = None
    elapsed_seconds: float = 0.0
    # True when a requested wait elapsed with no session-death, result,
    # question, or dialog-marker signal — the caller should wait longer next
    # time, not re-ask.
    no_signal: bool = False
    # An open `question.md` in the slice artifact directory: the Developer is
    # waiting on `pm answer`. `question_text` is `read_question_head`'s bounded excerpt.
    question_present: bool = False
    question_text: str | None = None


def read_question_head(repo: Path, path: Path) -> str | None:
    """The head of a question file for PM's context, or None when unreadable.

    `path` is under `<repo>/.pm/` and is read through `pm_paths.read_pm_bytes`, so a
    planted symlink raises PmError (it is not "unreadable"); an absent or
    otherwise unreadable file is None.

    The file is Developer-written, so its size and line width are untrusted:
    at most `_OBSERVE_QUESTION_LINES` lines and `_OBSERVE_QUESTION_BYTES`
    bytes are returned, and a cut by either cap ends with a marker line stating
    what was shown, so a truncated question cannot pass for a whole one. The
    marker's line count is of the excerpt shown (a line cut by the byte cap
    counts), `M` is the file's, and `K` is the excerpt's bytes. Only the
    first `_QUESTION_READ_BYTES` of the file are read; past that `M` is a
    lower bound and the marker says `of at least M lines`.
    """
    try:
        raw = pm_paths.read_pm_bytes(repo, path, _QUESTION_READ_BYTES + 1)
    except OSError:
        return None
    read_whole = len(raw) <= _QUESTION_READ_BYTES
    lines = raw[:_QUESTION_READ_BYTES].decode("utf-8", errors="replace").splitlines()
    head = "\n".join(lines[:_OBSERVE_QUESTION_LINES])
    if read_whole and len(lines) <= _OBSERVE_QUESTION_LINES and len(head.encode("utf-8")) <= _OBSERVE_QUESTION_BYTES:
        return head
    # `ignore` drops a character the byte cap split, never the whole excerpt.
    shown = head.encode("utf-8")[:_OBSERVE_QUESTION_BYTES].decode("utf-8", errors="ignore")
    total = f"{len(lines)}" if read_whole else f"at least {len(lines)}"
    marker = (
        f"[question truncated: showing {len(shown.splitlines())} of {total} lines, {len(shown.encode('utf-8'))} bytes]"
    )
    return f"{shown}\n{marker}"


def observe(
    repo: Path,
    run_dir: Path,
    *,
    wait: float | None = None,
    token: str | None = None,
    seen_markers: Sequence[str] = (),
) -> ObserveOutcome:
    """Evidence of the live session's progress; with `wait`, polls until a signal.

    A dialog marker whose matched literal equals one of `seen_markers` does not
    end the wait (any other marker does); it is still reported on return.
    """
    # Same opportunistic verification as status(): see the comment there.
    state = state_mod.load_state(run_dir, token)
    current = state.get("current_slice")
    if not current or not current.get("tmux_session"):
        return ObserveOutcome(has_current_slice=False)

    session = current["tmux_session"]
    artifact_dir = Path(current["artifact_dir"])
    pane_live_path = artifact_dir / "pane-live.txt"
    try:
        previous_capture = pm_paths.read_pm_text(repo, pane_live_path, errors="replace")
    except FileNotFoundError:
        previous_capture = ""
    result_path = artifact_dir / "result.json"
    question_path = artifact_dir / "question.md"

    initial_running = sessions.session_exists(session)
    result_existed_before = pm_paths.pm_file_present(repo, result_path)
    question_existed_before = pm_paths.pm_file_present(repo, question_path)

    deadline = time.monotonic() + wait if wait else None
    wait_start = time.monotonic()
    activity = sessions.detect_activity(session)
    # A dead session or failed capture provides no new screen. Keep the last
    # good capture instead of turning absence into an empty pane and erasing
    # the evidence finalize falls back to after session exit.
    capture = activity["capture"] if activity["capture"] is not None else previous_capture
    # Wait exits early ONLY on a meaningful signal — session death, result.json
    # or question.md appearing, or a dialog marker on the visible pane — never
    # on a mere pane byte-change; TUI spinner/stream churn would otherwise
    # defeat the wait almost immediately.
    marker_observation: sessions.PaneObservation | None = None
    while deadline is not None and time.monotonic() < deadline:
        visible = sessions.scan_visible_pane(session)
        if sessions.unseen_markers(visible.dialog_markers, seen_markers):
            # Retain the marker and the exact screen that produced it. A second
            # capture could observe a redraw and recreate the old mismatch:
            # marker reported, but marker absent from the tail and pane-live.
            marker_observation = visible
            break
        if (
            not activity["running"]
            or pm_paths.pm_file_present(repo, result_path)
            or pm_paths.pm_file_present(repo, question_path)
        ):
            break
        time.sleep(_OBSERVE_POLL_SECONDS)
        activity = sessions.detect_activity(session)
        if activity["capture"] is not None:
            capture = activity["capture"]

    if marker_observation is None:
        final_visible = sessions.scan_visible_pane(session)
        if final_visible.dialog_markers["present"]:
            marker_observation = final_visible
    if marker_observation is not None:
        # A present marker necessarily came from a successful, non-None
        # capture. Use that same visible screen as both the reported tail and
        # the durable fallback rather than trying to reconstruct it later.
        assert marker_observation.capture is not None
        capture = marker_observation.capture

    # Re-read liveness after the last poll/marker observation without touching
    # the capture retained above.
    running = sessions.session_exists(session)
    elapsed_seconds = time.monotonic() - wait_start

    pane_changed = capture != previous_capture
    if pane_changed:
        pm_paths.write_pm_text(repo, pane_live_path, capture)

    result_present = pm_paths.pm_file_present(repo, result_path)
    result_status: str | None = None
    if result_present:
        try:
            data = json.loads(pm_paths.read_pm_text(repo, result_path))
            if isinstance(data, dict):
                result_status = data.get("status")
        except (OSError, json.JSONDecodeError):
            result_status = None

    question_present = pm_paths.pm_file_present(repo, question_path)
    question_text = read_question_head(repo, question_path) if question_present else None

    # Visible pane, not the scrollback `capture` above: an interactive dialog
    # is only actionable while it is on screen, and a dead session captures
    # nothing (so this reads clear, as it should).
    dialog_markers = (
        marker_observation.dialog_markers
        if marker_observation is not None
        else {"present": False, "kinds": [], "markers": []}
    )
    tail_lines = capture.splitlines()[-_OBSERVE_TAIL_LINES:]
    tail = "\n".join(tail_lines)

    liveness_changed = running != initial_running
    result_newly_appeared = result_present and not result_existed_before
    question_newly_appeared = question_present and not question_existed_before
    # A full requested wait that ended in none of the above is exactly the
    # pattern worth telling the caller about: re-asking at the same length
    # cannot return anything a longer wait would not have.
    no_signal = (
        bool(wait)
        and running
        and not result_present
        and not question_present
        and not sessions.unseen_markers(dialog_markers, seen_markers)
    )
    changed = pane_changed or liveness_changed or result_newly_appeared or question_newly_appeared
    if changed or no_signal:
        note = (
            f"pane_changed={pane_changed} liveness_changed={liveness_changed} "
            f"running={running} result_present={result_present} "
            f"question_present={question_present} elapsed={elapsed_seconds:.1f}s"
        )
        evidence = str(pane_live_path) if pane_changed else None
        try:
            state_mod.append_event(run_dir, "observe", slice_id=current.get("id"), note=note, evidence=evidence)
        except Exception:  # noqa: BLE001 - a no-signal trace must never cost the observation
            # The append is mandatory for a real change and best-effort for a
            # stable no-signal wait: that trace is nice-to-have, and it fires
            # on the busiest path, so lock contention or a write error must
            # never turn a completed wait into a failed observe.
            if changed:
                raise

    return ObserveOutcome(
        has_current_slice=True,
        running=running,
        pane_changed=pane_changed,
        result_present=result_present,
        result_status=result_status,
        dialog_markers=dialog_markers,
        tail=tail,
        slice_id=current.get("id"),
        elapsed_seconds=elapsed_seconds,
        no_signal=no_signal,
        question_present=question_present,
        question_text=question_text,
    )


# --- send ---------------------------------------------------------------------


def send(repo: Path, run_dir: Path, token: str, *, text: str, reason: str) -> sessions.Delivery:
    """Type one line into the live session; the returned delivery says whether the pane reacted."""
    state = load_writable_state(run_dir, token)
    _refuse_if_budget_exhausted(state)
    current = state.get("current_slice")
    session = current.get("tmux_session") if current else None
    if not current or not session or not sessions.session_exists(session):
        raise PmError("no live session — not driving a dead pane")
    delivery = sessions.send_line(session, text)
    data = None if delivery.confirmed else {"delivery": "unconfirmed"}
    state_mod.append_event(run_dir, "send", slice_id=current.get("id"), note=reason, data=data)
    return delivery


# --- answer -------------------------------------------------------------------


def _answer_paths(directory: Path, prefix: str) -> tuple[int, Path, Path, Path]:
    """`(n, question, answer, archived question)` for the next answer in `directory`."""
    number = len(list(directory.glob(f"{prefix}answer-*.md"))) + 1
    return (
        number,
        directory / f"{prefix}question.md",
        directory / f"{prefix}answer-{number}.md",
        directory / f"{prefix}question-{number}.md",
    )


def deliver_answer(
    repo: Path, directory: Path, prefix: str, session: str, text: str
) -> tuple[Path, Path, int, sessions.Delivery]:
    """Deliver a supervisor's answer to the open question in `directory`.

    `directory` is under `<repo>/.pm/`; the answer is written through
    `pm_paths.write_pm_text`, so a planted symlink on its path is refused (PmError).
    Writes `<prefix>answer-<n>.md` exclusively with `text` verbatim, where
    `n` is one more than the number of existing `<prefix>answer-*.md` files;
    renames `<prefix>question.md` to `<prefix>question-<n>.md`; then injects
    the one-line answer pointer into `session` through `sessions.send_line`,
    so the dialog guard applies. Returns the answer path, the archived
    question path, `n` and the send's `sessions.Delivery`.

    The caller checks that the question exists and that the session is live.
    On `TypedNotSubmitted` both files stay in place and the error propagates:
    the pointer is typed in the session's input line, so removing the file it
    names would leave a dangling pointer (the rule `finalize_steer` follows).
    On any other `PmError` from the send nothing was typed, so the question is
    linked back and the archived copy and answer file are removed, and the
    error propagates. The restore uses link-then-unlink, as
    `_restore_rotated_attempt` does (never following a link at the archived
    name), so a fresh `question.md` the Developer
    wrote in the window is never overwritten: the archived copy then stays.
    Whatever this cleanup could not undo is appended to the raised message
    rather than swallowed, because a stranded file makes the next `answer`
    fail on numbering.
    """
    number, question_path, answer_path, archived_path = _answer_paths(directory, prefix)
    if pm_paths.pm_file_present(repo, archived_path):
        raise PmError(f"{archived_path} already exists; the question and answer numbering disagree — read both by hand")
    try:
        pm_paths.write_pm_text(repo, answer_path, text, exclusive=True)
    except FileExistsError as exc:
        raise PmError(
            f"{answer_path} already exists; the question and answer numbering disagree — read both by hand"
        ) from exc
    try:
        question_path.rename(archived_path)
    except OSError as exc:
        answer_path.unlink(missing_ok=True)
        raise PmError(f"could not archive {question_path} as {archived_path}: {exc}") from exc
    try:
        delivery = sessions.send_line(session, prompts.render_answer_pointer(answer_path))
    except TypedNotSubmitted:
        raise
    except PmError as exc:
        left_behind: list[str] = []
        try:
            os.link(archived_path, question_path, follow_symlinks=False)
        except FileExistsError:
            left_behind.append(f"{archived_path} kept because a new {question_path} was written meanwhile")
        except OSError as link_exc:
            left_behind.append(f"{archived_path} could not be restored to {question_path}: {link_exc}")
        else:
            try:
                archived_path.unlink()
            except OSError as unlink_exc:
                left_behind.append(f"{archived_path} could not be removed after the restore: {unlink_exc}")
        try:
            answer_path.unlink(missing_ok=True)
        except OSError as unlink_exc:
            left_behind.append(f"{answer_path} could not be removed: {unlink_exc}")
        if left_behind:
            raise PmError(f"{exc}; left behind: {'; '.join(left_behind)}") from exc
        raise
    return answer_path, archived_path, number, delivery


@dataclass
class AnswerOutcome:
    slice_id: str
    answer_path: Path
    question_archived_path: Path
    answer_number: int
    # False when the pane did not change after the pointer's Enter (see `sessions.Delivery`).
    delivered: bool = True


def answer(repo: Path, run_dir: Path, token: str, *, text: str) -> AnswerOutcome:
    """`answer --text`: deliver PM's answer to the Developer's open question.

    Free and recorded: no attempt is charged, no state is saved, and the
    judgment gate does not apply, because an answer is not an exit from a
    submission. The `answer` event's note carries the full answer verbatim
    and is the durable record; `answer-<n>.md` sits in the Developer-writable
    `.pm/` directory, so it is a delivery artifact, not a second source of
    truth. A pointer typed but not submitted (`TypedNotSubmitted`) is recorded
    the same way with `delivered` False before the error propagates, since
    that answer would otherwise exist only in the Developer-writable file.
    """
    state = load_writable_state(run_dir, token)
    _refuse_if_budget_exhausted(state)
    current = state.get("current_slice")
    if not current or not current.get("id"):
        raise PmError("no current slice to answer")
    slice_id = current["id"]
    if not text.strip():
        raise PmError("--text answer must be non-empty (there is nothing to deliver)")
    artifact_dir = Path(current["artifact_dir"])
    question_path = artifact_dir / "question.md"
    if not pm_paths.pm_file_present(repo, question_path):
        raise PmError(f"no open question for {slice_id}: {question_path} does not exist")
    if pm_paths.pm_file_present(repo, artifact_dir / "result.json"):
        raise PmError(
            f"{slice_id}'s submission is in (result.json exists); an answer cannot reach it — "
            "assess it with finalize, and deliver a correction with finalize --steer"
        )
    session = current.get("tmux_session")
    if not session or not sessions.session_exists(session):
        raise PmError(f"no live session to answer for {slice_id} — relaunch with start-slice")

    # Named before the delivery: once the answer file exists the next free
    # number has moved on, and the undelivered event below needs this one.
    _number, _question, pending_answer, pending_archive = _answer_paths(artifact_dir, "")
    try:
        answer_path, archived_path, number, delivery = deliver_answer(repo, artifact_dir, "", session, text)
    except TypedNotSubmitted:
        # The pointer is typed and names the answer file, but that file is
        # Developer-writable; this event is the durable record.
        state_mod.append_event(
            run_dir,
            "answer",
            slice_id=slice_id,
            note=text,
            evidence=str(pending_answer),
            data={"question": pending_archive.name, "delivered": False},
        )
        raise
    state_mod.append_event(
        run_dir,
        "answer",
        slice_id=slice_id,
        note=text,
        evidence=str(answer_path),
        data={"question": archived_path.name, **({} if delivery.confirmed else {"delivery": "unconfirmed"})},
    )
    return AnswerOutcome(
        slice_id=slice_id,
        answer_path=answer_path,
        question_archived_path=archived_path,
        answer_number=number,
        delivered=bool(delivery.confirmed),
    )


# --- finalize -------------------------------------------------------------
#
# Bare `finalize` (this section's first function) runs the floor and collects
# evidence; it decides nothing. The three decision paths below —
# `finalize_accept` / `finalize_steer` / `finalize_stop` — are where
# acceptance lives: the floor is mechanical and non-waivable, but
# accept/steer/stop are PM's own recorded acts, never inferred from evidence.


@dataclass
class FinalizeOutcome:
    report: FloorReport
    artifact_dir: Path
    pane_path: Path
    status_before_path: Path
    status_after_path: Path
    diff_path: Path
    result_path: Path
    slice_id: str
    attempts: int = 0
    max_attempts: int = 0


_ACCEPT_REASONING_MIN_CHARS = 40
# Deliberately the same figure as the accept minimum: a grant is an
# authorization decision, and its evidence is the accountability record for it.
_GRANT_EVIDENCE_MIN_CHARS = 40
_REQUIRED_ELEVATED_REVIEW_SKILLS = ("code-review", "drift-audit")


def _floor_note(report: FloorReport) -> str:
    """The one-line floor summary recorded on every `floor` event."""
    if report.passed:
        return f"{len(report.facts)}/{len(report.facts)} passed"
    return "failed: " + ", ".join(fact.name for fact in report.facts if not fact.passed)


def _collect_finalize_evidence(
    repo: Path, state: dict[str, Any], current: dict[str, Any], *, tolerate_pane_error: bool = False
) -> tuple[FloorReport, Path, str | None]:
    """Shared by bare `finalize` and every decision path: capture pane +
    status-after + diff evidence under the slice's artifact dir, then
    evaluate the seven-fact floor. Never mutates or saves state. Returns
    (floor report, artifact dir, pane error).

    The pane capture is evidence for the PM agent to read, not an input to
    the floor: whether a visible prompt or usage banner means this run must
    stop is its judgement, recorded in the assessment. A capture that fails
    (PmError or OSError: a link planted at pane.txt or pane-live.txt is
    refused by the guard) raises, unless `tolerate_pane_error` (`finalize
    --stop`, which must not be blocked by its pane evidence): then it is
    returned as the pane error, None otherwise."""
    slice_id = current["id"]
    artifact_dir = Path(current["artifact_dir"])
    session = current.get("tmux_session")
    pane_error: str | None = None
    try:
        if session and sessions.session_exists(session):
            pane_text = sessions.pane_text(session)
        else:
            # Falls back to the last screen `observe` recorded. The Developer
            # session has normally already exited by finalize — it writes
            # result.json and stops — so capturing only a live pane left pane.txt
            # empty in the common case, which is exactly when PM is required to
            # say what the pane showed.
            # Read through the guard: a symlink planted at pane-live.txt must not
            # turn this host read into a read of a file the sandbox is denied,
            # which the copy into pane.txt would then hand back to it.
            try:
                pane_text = pm_paths.read_pm_text(repo, artifact_dir / "pane-live.txt", errors="replace")
            except FileNotFoundError:
                pane_text = ""
        pm_paths.write_pm_text(repo, artifact_dir / "pane.txt", pane_text)
    except (PmError, OSError) as exc:
        if not tolerate_pane_error:
            raise
        pane_error = str(exc)
    pm_paths.write_pm_text(repo, artifact_dir / "status-after.txt", git_ops.git_status_text(repo))

    after_head = git_ops.git_head(repo)
    diff_text, diff_error = git_ops.git_diff_text(repo, current.get("before_head"), after_head)
    pm_paths.write_pm_text(repo, artifact_dir / "diff.patch", diff_text)
    if diff_error is not None:
        pm_paths.write_pm_text(repo, artifact_dir / "git-diff-error.txt", diff_error)

    slices = plan_mod.parse_plan(Path(state["plan"]["path"]))
    report = evaluate_floor(repo, state, slices, slice_id, artifact_dir=artifact_dir)
    return report, artifact_dir, pane_error


def finalize(repo: Path, run_dir: Path, token: str, *, risk: str | None = None) -> FinalizeOutcome:
    state = load_writable_state(run_dir, token)
    current = state.get("current_slice")
    if not current:
        raise PmError("no current slice to finalize")
    slice_id = current["id"]

    if risk is not None:
        entry = slice_entry(state, slice_id)
        if entry is None:
            raise PmError(f"{slice_id} is not present in the run's slice entries")
        if apply_risk_ratchet(entry, current, risk_flag=risk):
            state_mod.append_event(
                run_dir, "risk-raise", slice_id=slice_id, note="risk raised via bare finalize --risk elevated"
            )

    report, artifact_dir, _pane_error = _collect_finalize_evidence(repo, state, current)

    state_mod.append_event(
        run_dir,
        "floor",
        slice_id=slice_id,
        note=_floor_note(report),
        evidence=str(artifact_dir),
        data=report.failure_data(),
    )
    # updated_at bump (and, when --risk was given, the ratchet) only — no
    # other semantic field changes in bare finalize.
    state_mod.save_state(run_dir, state, token)

    return FinalizeOutcome(
        report=report,
        artifact_dir=artifact_dir,
        pane_path=artifact_dir / "pane.txt",
        status_before_path=artifact_dir / "status-before.txt",
        status_after_path=artifact_dir / "status-after.txt",
        diff_path=artifact_dir / "diff.patch",
        result_path=artifact_dir / "result.json",
        slice_id=slice_id,
        attempts=int(current.get("attempts", 0)),
        max_attempts=int((state.get("policy") or {}).get("max_attempts", 10)),
    )


# --- finalize decision paths: assessment rendering helpers --------------------


def sha256_file(path: Path) -> str:
    """The digest recorded with, and re-checked against, every review artifact."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def is_review_fresh(review: dict[str, Any], head: str | None, grant_count: int) -> bool:
    """A review is fresh for `head` iff it was recorded against exactly this
    HEAD, was commissioned against the slice's current set of surface grants,
    and its artifact still exists with a matching sha256 (design §5: any tree
    change after a mandatory review invalidates it — and so does any
    authorization change).

    `grant_count` is how many grants the slice carries now; a review records
    how many its own prompt was rendered from (`grants_seen`), so the
    comparison asks exactly the right question — did this reviewer see every
    grant that exists? Grants are append-only, so that count is a monotonic
    authorization revision and no clock is involved. Deliberately not a
    timestamp: a review's stamp is written when it *completes*, which cannot
    answer whether its prompt showed a given grant.

    `grant_count` is deliberately NOT defaulted: a caller that omitted it would
    silently accept a review the grants should have staled, and this predicate
    gates acceptance.
    """
    if not isinstance(review, dict) or head is None or review.get("head") != head:
        return False
    seen = review.get("grants_seen")
    if type(seen) is not int or seen != grant_count:
        return False
    artifact = review.get("artifact")
    if not artifact or not Path(artifact).is_file():
        return False
    return review.get("sha256") == sha256_file(Path(artifact))


def _fresh_reviews_for_head(
    reviews: list[dict[str, Any]], head: str | None, grant_count: int
) -> dict[str, dict[str, Any]]:
    fresh: dict[str, dict[str, Any]] = {}
    for review in reviews:
        if is_review_fresh(review, head, grant_count):
            skill = review.get("skill")
            if skill:
                fresh[skill] = review
    return fresh


def _reviews_consulted_text(
    reviews: list[dict[str, Any]], head: str | None, effective_risk: str, grant_count: int
) -> str:
    if not reviews:
        return "PM assessment only (standard risk)" if effective_risk != "elevated" else "(no reviews recorded)"
    lines: list[str] = []
    for review in reviews:
        stale = (
            ""
            if is_review_fresh(review, head, grant_count)
            else " [SUPERSEDED - stale for current HEAD or a later surface grant]"
        )
        # Absent from a review recorded before the key existed.
        verdict = f" (stated verdict: {review['verdict']})" if review.get("verdict") else ""
        lines.append(
            f"- {review.get('skill')}/{review.get('tool')} @ {review.get('head')} -> "
            f"{review.get('artifact')}{verdict}{stale}"
        )
    return "\n".join(lines)


def _grants_text(grants: list[dict[str, Any]]) -> str:
    if not grants:
        return "(none)"
    return "\n".join(f"- {plan_mod.format_grant(record)}" for record in grants)


def _attempts_summary(run_dir: Path, slice_id: str, attempts: int) -> str:
    events = state_mod.read_events(run_dir)
    steer_events = [event for event in events if event.get("kind") == "steer" and event.get("slice") == slice_id]
    # `attempts` is 0 on the first launch, so it counts steers and relaunches, not submissions; the
    # judgments number submissions from 1 and this line says which it is.
    lines = [f"Steers/relaunches: {attempts}"]
    if steer_events:
        lines.append(f"Steer interventions: {len(steer_events)}")
        for event in steer_events:
            lines.append(f"  - {event.get('ts')}:")
            note_lines = str(event.get("note") or "").splitlines() or [""]
            for note_line in note_lines:
                lines.append(f"      {note_line}")
    return "\n".join(lines)


def _render_assessment(
    entry: dict[str, Any],
    report: FloorReport,
    *,
    reasoning: str,
    decision: str,
    head: str | None,
    reviews_text: str,
    attempts_summary: str,
    grants_text: str,
    criteria_note: str | None = None,
) -> str:
    lines = [
        f"# Assessment: {entry.get('id')} - {entry.get('title')}",
        "",
        f"Decision: {decision}",
        f"Timestamp: {state_mod.utc_now_iso()}",
        f"Commit: {head}",
    ]
    if criteria_note:
        lines.append(criteria_note[0].upper() + criteria_note[1:])
    lines += [
        "",
        "## Floor",
        "",
    ]
    for fact in report.facts:
        status = "PASS" if fact.passed else "FAIL"
        lines.append(f"{fact.number}. {fact.name}: {status} - {fact.detail}")
    risk = entry.get("risk")
    plan_risk = entry.get("plan_risk")
    source = "plan-declared" if risk == plan_risk else "PM-raised (ratchet)"
    lines += [
        "",
        "## Risk",
        f"Level: {risk} (source: {source}; plan_risk={plan_risk})",
        "",
        "## Surface grants",
        grants_text,
        "",
        "## Reviews consulted",
        reviews_text,
        "",
        "## Attempts / interventions",
        attempts_summary,
        "",
        "## PM reasoning",
        reasoning,
        "",
    ]
    return "\n".join(lines)


# --- finalize --accept ---------------------------------------------------


@dataclass
class AcceptOutcome:
    kind: str  # accepted | floor_failed | reviews_stale
    slice_id: str
    report: FloorReport
    pane_path: Path
    assessment_path: Path | None = None
    message: str = ""
    code_warning: str | None = None
    # What the run-end sandbox teardown did (None when none ran).
    sandbox_notes: list[str] | None = None
    # `criteria met: N of M (...)` when the accept took a submission that met fewer criteria than the slice has.
    criteria_note: str | None = None


def finalize_accept(repo: Path, run_dir: Path, token: str, *, reasoning: str, risk: str | None = None) -> AcceptOutcome:
    """`finalize --accept "reasoning"`.

    The floor is re-run in full and is never waivable. On a passing floor,
    an elevated slice additionally requires both a drift-audit and a
    code-review entry recorded fresh against the current HEAD before
    acceptance is recorded.

    On a sandboxed run it refuses first, through `sandbox.require_run_socket`,
    unless `PM_TMUX_SOCKET` names the run's socket. The accept that completes
    the run also tears the run's sandbox down (`sandbox.teardown_run`: the
    server, its temp and control directories, a `sandbox-stopped` event) and
    returns what that did in `sandbox_notes`. A teardown that fails there
    leaves the slice accepted and the run complete, and raises PmError saying
    so; the next `start-slice` retries it.
    """
    from . import judgments

    stripped_reasoning = reasoning.strip()
    if len(stripped_reasoning) < _ACCEPT_REASONING_MIN_CHARS:
        raise PmError(
            f"--accept reasoning must be at least {_ACCEPT_REASONING_MIN_CHARS} characters after "
            "stripping whitespace; the assessment is the accountability record, not a rubber stamp"
        )

    state = load_writable_state(run_dir, token)
    sandbox.require_run_socket(state)
    _refuse_if_budget_exhausted(state)
    current = state.get("current_slice")
    if not current:
        raise PmError("no current slice to finalize")
    slice_id = current["id"]
    entry = slice_entry(state, slice_id)
    if entry is None:
        raise PmError(f"{slice_id} is not present in the run's slice entries")

    ratcheted = apply_risk_ratchet(entry, current, risk_flag=risk)
    if ratcheted:
        state_mod.append_event(run_dir, "risk-raise", slice_id=slice_id, note=stripped_reasoning.splitlines()[0][:120])
    _require_judged(repo, run_dir, token, state, slice_id, ratcheted=ratcheted)

    report, artifact_dir, _pane_error = _collect_finalize_evidence(repo, state, current)
    state_mod.append_event(
        run_dir,
        "floor",
        slice_id=slice_id,
        note=_floor_note(report),
        evidence=str(artifact_dir),
        data=report.failure_data(),
    )

    if not report.passed:
        state_mod.save_state(run_dir, state, token)
        failed_names = ", ".join(fact.name for fact in report.facts if not fact.passed)
        return AcceptOutcome(
            kind="floor_failed",
            slice_id=slice_id,
            report=report,
            message=f"floor failed for {slice_id}: {failed_names}; nothing accepted",
            pane_path=artifact_dir / "pane.txt",
        )

    effective_risk = entry.get("risk") or "standard"
    reviews = list(entry.get("reviews") or [])
    head = git_ops.git_head(repo)
    # A grant changes the authorization the reviews were judging, and neither
    # reviewer's prompt could have named a grant recorded after it ran, so a
    # grant stales a review exactly as a tree change does (is_review_fresh).
    grant_count = len(plan_mod.slice_grants(state, slice_id))

    if effective_risk == "elevated":
        fresh = _fresh_reviews_for_head(reviews, head, grant_count)
        missing = sorted(set(_REQUIRED_ELEVATED_REVIEW_SKILLS) - set(fresh.keys()))
        if missing:
            state_mod.save_state(run_dir, state, token)
            return AcceptOutcome(
                kind="reviews_stale",
                slice_id=slice_id,
                report=report,
                message=(
                    f"acceptance refused: missing or stale review(s) for {', '.join(missing)} "
                    f"against HEAD {head}; re-run review --skill <name> against the current HEAD"
                ),
                pane_path=artifact_dir / "pane.txt",
            )

    # Git is read here, once per accepted slice, and never again by the ledger.
    code = entry["code"] = code_metrics.code_block(repo, current.get("before_head"), head)
    code_warning = code.get("error") or (
        None if code.get("complexity") is not None else f"complexity not measured: {code.get('complexity_reason')}"
    )

    reviews_text = _reviews_consulted_text(reviews, head, effective_risk, grant_count)
    attempts_summary = _attempts_summary(run_dir, slice_id, current.get("attempts", entry.get("attempts", 0)))
    grants_text = _grants_text(plan_mod.slice_grants(state, slice_id))
    criteria_note = judgments.criteria_note(entry, judgments.read_events_or_raise(run_dir))
    assessment_text = _render_assessment(
        entry,
        report,
        reasoning=stripped_reasoning,
        decision="ACCEPTED",
        head=head,
        reviews_text=reviews_text,
        attempts_summary=attempts_summary,
        grants_text=grants_text,
        criteria_note=criteria_note,
    )
    assessment_relative = f"{slice_relative_dir(slice_id)}/assessment.md"
    assessment_original = write_controller_artifact(
        repo, run_dir, state["run_id"], assessment_relative, assessment_text
    )

    # In full: the decision is the run report's and the ledger's one-line record of why the slice was accepted.
    first_line = stripped_reasoning.splitlines()[0]
    entry["status"] = "accepted"
    entry["commit"] = head
    entry["decision"] = first_line
    entry["assessment"] = str(assessment_original)
    entry["summary"] = first_line

    session = current.get("tmux_session")
    _reap_reviewers(run_dir, token, current)
    state["current_slice"] = None
    if session:
        sessions.force_stop(session)

    # Accepting the final undecided slice finishes the run: the state write
    # below is the final one and the report regeneration is the closing act.
    slices = plan_mod.parse_plan(Path(state["plan"]["path"]))
    run_complete = plan_mod.next_slice(slices, state) is None
    if run_complete:
        state["status"] = "complete"
        state["stop_reason"] = None

    state_mod.save_state(run_dir, state, token)
    state_mod.append_event(run_dir, "accept", slice_id=slice_id, note=first_line, evidence=str(assessment_original))
    sandbox_notes: list[str] | None = None
    try:
        if run_complete:
            state_mod.append_event(run_dir, "complete", note="all slices accepted or attested")
            # The run end takes a sandboxed run's server down with it.
            sandbox_notes = sandbox.teardown_run(
                state,
                repo=repo,
                run_dir=run_dir,
                recorded=f"the acceptance of {slice_id} and the run's completion are recorded",
            )
    finally:
        regenerate_report(repo, run_dir, state)

    return AcceptOutcome(
        kind="accepted",
        slice_id=slice_id,
        report=report,
        assessment_path=assessment_original,
        message=f"{slice_id} accepted",
        pane_path=artifact_dir / "pane.txt",
        code_warning=code_warning,
        sandbox_notes=sandbox_notes,
        criteria_note=criteria_note,
    )


# --- finalize --steer ------------------------------------------------------


@dataclass
class SteerOutcome:
    kind: str  # steered | budget_exhausted
    slice_id: str
    attempts: int | None = None
    message: str = ""
    correction_path: Path | None = None
    # True unless the pane was unchanged after the pointer's Enter (sessions.Delivery).
    delivered: bool = True


def finalize_steer(repo: Path, run_dir: Path, token: str, *, correction: str, risk: str | None = None) -> SteerOutcome:
    """`finalize --steer "correction"`: a corrective nudge into the LIVE
    session, counted against the same attempt budget as a relaunch."""
    # Checked before any state is touched, exactly as `finalize_accept`
    # checks its minimum: a blank correction spends an attempt to type
    # nothing into the Developer's session, which is worse than refusing.
    if not correction.strip():
        raise PmError("--steer correction must be non-empty (there is nothing to deliver)")

    state = load_writable_state(run_dir, token)
    _refuse_if_budget_exhausted(state)
    current = state.get("current_slice")
    if not current:
        raise PmError("no current slice to steer")
    slice_id = current["id"]
    session = current.get("tmux_session")
    if not session or not sessions.session_exists(session):
        raise PmError(f"no live session to steer for {slice_id} — relaunch with start-slice")
    entry = slice_entry(state, slice_id)
    if entry is None:
        raise PmError(f"{slice_id} is not present in the run's slice entries")

    # Stripped copy used only to decide "is this blank" and to summarize the
    # risk-raise event's own note; the correction delivered to the session
    # and recorded on the steer event below stays exactly as given — a
    # verbatim correction can legitimately start or end with meaningful
    # whitespace (e.g. an indented code block).
    stripped_correction = correction.strip()
    ratcheted = apply_risk_ratchet(entry, current, risk_flag=risk)
    if ratcheted:
        note = stripped_correction.splitlines()[0][:120] if stripped_correction else "risk raised via finalize --steer"
        state_mod.append_event(run_dir, "risk-raise", slice_id=slice_id, note=note)

    # Increment FIRST, then decide: a candidate attempt count over budget
    # is never persisted, matching start_slice's relaunch-exhaustion path.
    attempts = int(current.get("attempts", 0)) + 1
    policy = state.get("policy") or {}
    max_attempts = int(policy.get("max_attempts", 10))
    if attempts > max_attempts:
        # Mandatory stop, as in start_slice's exhaustion path: the live
        # session is killed, not left running past the budget.
        sessions.force_stop(session)
        state["status"] = "needs-human"
        state["stop_reason"] = _BUDGET_EXHAUSTED_REASON
        state_mod.save_state(run_dir, state, token)
        state_mod.append_event(
            run_dir,
            "stop",
            slice_id=slice_id,
            note=_BUDGET_EXHAUSTED_REASON,
            data={"cause": "developer"},
        )
        return SteerOutcome(
            kind="budget_exhausted", slice_id=slice_id, message="attempt budget exhausted; steer refused"
        )
    _require_judged(repo, run_dir, token, state, slice_id, ratcheted=ratcheted)

    current["attempts"] = attempts
    entry["attempts"] = attempts

    # Rotate the prior attempt's completion signal into attempt-<n>/ exactly
    # as a relaunch does (start_slice), so a steered session can never be
    # mistaken for complete on the pre-steer result.json — observe --wait,
    # which breaks the instant result.json exists, would otherwise return
    # immediately on stale evidence.
    # This must stay BEFORE the send below: rotating after delivery would
    # race the live session, which may write its fresh post-steer result
    # before we rotate — archiving the NEW result instead of the stale one.
    # If the send below raises with nothing typed, the except PmError block
    # restores the rotation so the slice isn't left with no live result.
    # TypedNotSubmitted is excluded from that restore: delivery is still
    # possible there (a human could clear the dialog and submit the typed
    # line later), so restoring would risk the same race this ordering
    # exists to avoid.
    artifact_dir = Path(current["artifact_dir"])
    outgoing = _latest_submission(run_dir, slice_id)
    rotated = _rotate_prior_attempt(repo, artifact_dir, outgoing)

    # File plus one-line pointer, the split `start_slice` uses for prompt.md:
    # no harness TUI is trusted with long multi-line input (sessions.send_prompt).
    #
    # Named for the submission this steer opens (`_latest_submission`), not
    # the attempt budget, which restarts in a new launch window.
    #
    # Exclusive create, so a retry reusing a number whose steer was never
    # recorded (`save_state` or the event append failed after the send) can
    # never rewrite a correction already pointed at.
    # Unlinked when the send raises, which normally means nothing was typed;
    # a failed submit leaves it typed-but-unsubmitted, and a cleanup that
    # fails leaves the file. So a collision means delivery is *uncertain*,
    # not proven — hence a stop for a human rather than either default.
    correction_path = artifact_dir / f"steer-attempt-{outgoing + 1}.md"
    try:
        try:
            pm_paths.write_pm_text(repo, correction_path, correction, exclusive=True)
        except FileExistsError as exc:
            raise PmError(
                f"{correction_path} already exists: a correction was written under this number but its "
                "steer was never recorded, so whether the Developer received it is unknown. Read "
                "that file and the pane, then decide as a human — accept, stop, or relaunch; this will "
                "not overwrite it"
            ) from exc
        try:
            delivery = sessions.send_line(session, prompts.render_steer_pointer(correction_path))
        except TypedNotSubmitted:
            # Deliberately NOT unlinked: the pointer to this file is sitting typed
            # in the Developer's input line, so deleting it would leave the pane
            # naming a file that no longer exists — and if the dialog is dismissed
            # and that line submitted, the Developer reads a dangling pointer.
            raise
        except PmError:
            try:
                correction_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    except TypedNotSubmitted:
        raise
    except PmError:
        _restore_rotated_attempt(artifact_dir, rotated)
        raise

    state_mod.save_state(run_dir, state, token)
    # The note carries the complete verbatim correction and stays the
    # authoritative record; `correction_path` is a delivery artifact, not a
    # second source of truth, so no evidence path is recorded.
    state_mod.append_event(
        run_dir,
        "steer",
        slice_id=slice_id,
        note=correction,
        data=None if delivery.confirmed else {"delivery": "unconfirmed"},
    )

    return SteerOutcome(
        kind="steered",
        slice_id=slice_id,
        attempts=attempts,
        message=f"steered {slice_id} (attempt {attempts})",
        correction_path=correction_path,
        delivered=delivery.confirmed,
    )


# --- finalize --stop --------------------------------------------------------


@dataclass
class StopDecisionOutcome:
    slice_id: str
    assessment_path: Path
    report: FloorReport
    # A stop records an assessment, so it gets the same pane evidence an
    # acceptance does — often more relevant, since the pane is frequently why.
    pane_path: Path
    # Why the pane was not captured (a refused pane.txt, say), when it was not.
    pane_error: str | None = None


def finalize_stop(
    repo: Path,
    run_dir: Path,
    token: str,
    *,
    reason: str,
    cause: str,
    risk: str | None = None,
) -> StopDecisionOutcome:
    """`finalize --stop "reason" --cause <cause>`: records exactly what
    happened, floor passing or not — that is the point of a stop record.

    `cause` (`plan`, `developer` or `environment`, restricted by the CLI's
    `--cause` choices) is stored only as `data.cause` on the `slice-stop`
    event, never on the slice entry or in the assessment.
    """
    # A stop is an accountability record like an acceptance, so a blank
    # reason is refused rather than written into the assessment as an empty
    # decision line. No minimum length: the honest reason for some stops
    # really is short ("floor fact 5 failed").
    if not reason.strip():
        raise PmError("--stop reason must be non-empty (the stop record is the accountability record)")

    state = load_writable_state(run_dir, token)
    current = state.get("current_slice")
    if not current:
        raise PmError("no current slice to stop")
    slice_id = current["id"]
    entry = slice_entry(state, slice_id)
    if entry is None:
        raise PmError(f"{slice_id} is not present in the run's slice entries")

    stripped_reason = reason.strip()
    ratcheted = apply_risk_ratchet(entry, current, risk_flag=risk)
    if ratcheted:
        note = stripped_reason.splitlines()[0][:120] if stripped_reason else "risk raised via finalize --stop"
        state_mod.append_event(run_dir, "risk-raise", slice_id=slice_id, note=note)
    _require_judged(repo, run_dir, token, state, slice_id, ratcheted=ratcheted)

    report, artifact_dir, pane_error = _collect_finalize_evidence(repo, state, current, tolerate_pane_error=True)
    state_mod.append_event(
        run_dir,
        "floor",
        slice_id=slice_id,
        note=_floor_note(report),
        evidence=str(artifact_dir),
        data=report.failure_data(),
    )

    head = git_ops.git_head(repo)
    reviews = list(entry.get("reviews") or [])
    grant_count = len(plan_mod.slice_grants(state, slice_id))
    reviews_text = _reviews_consulted_text(reviews, head, entry.get("risk") or "standard", grant_count)
    attempts_summary = _attempts_summary(run_dir, slice_id, current.get("attempts", entry.get("attempts", 0)))
    grants_text = _grants_text(plan_mod.slice_grants(state, slice_id))
    assessment_text = _render_assessment(
        entry,
        report,
        reasoning=stripped_reason,
        decision="STOPPED",
        head=head,
        reviews_text=reviews_text,
        attempts_summary=attempts_summary,
        grants_text=grants_text,
    )
    assessment_relative = f"{slice_relative_dir(slice_id)}/assessment.md"
    assessment_original = write_controller_artifact(
        repo, run_dir, state["run_id"], assessment_relative, assessment_text
    )

    first_line = stripped_reason.splitlines()[0][:120] if stripped_reason else ""
    entry["status"] = "stopped"
    entry["decision"] = first_line
    entry["assessment"] = str(assessment_original)
    entry["summary"] = first_line

    session = current.get("tmux_session")
    if session:
        sessions.force_stop(session)
    _reap_reviewers(run_dir, token, current)

    state["status"] = "needs-human"
    state["stop_reason"] = reason
    state["current_slice"] = None

    state_mod.save_state(run_dir, state, token)
    state_mod.append_event(
        run_dir,
        "slice-stop",
        slice_id=slice_id,
        note=first_line,
        evidence=str(assessment_original),
        data={"cause": cause},
    )
    regenerate_report(repo, run_dir, state)

    return StopDecisionOutcome(
        slice_id=slice_id,
        assessment_path=assessment_original,
        report=report,
        pane_path=artifact_dir / "pane.txt",
        pane_error=pane_error,
    )


# --- stop -----------------------------------------------------------------


def _reap_reviewers(run_dir: Path, token: str, current: dict[str, Any] | None) -> None:
    """Kill the reviewer process groups persisted for the current slice; forget them.

    Every path that ends or replaces `current_slice` must call this: dropping
    the pgids without killing them strands a reviewer running against a
    checkout nobody is holding still, with nothing able to find it again.

    The cleared `reviewer_pids` is persisted under the state lock BEFORE any
    process group is killed. A killed `pm review` wakes at once and decides
    whether its failed exit was a PM reap by reading the persisted
    `reviewer_pids`; persisting only with the caller's later `save_state`
    would let it see its own pgid still recorded and log the reap as a
    `review-failed` commission.

    Only the pgids on disk under the lock are killed, never the caller's
    snapshot: a reviewer that registered is there and one that deregistered
    is gone, so a snapshot pgid absent from disk belongs to a reviewer that
    has exited, and its pgid may since have been reused by an unrelated
    process.

    The lock can time out (PmError) after a caller's irreversible steps (an
    assessment write, a session kill), leaving a partly applied decision that
    a retried finalize completes.
    """
    if not current:
        return
    pgids: list[int] = []
    with state_mod.locked_update(run_dir, token) as locked_state:
        locked_current = locked_state.get("current_slice")
        if locked_current is not None:
            pgids = list(locked_current.get("reviewer_pids") or [])
            locked_current["reviewer_pids"] = []
    for pgid in pgids:
        _kill_reviewer_pgid(pgid)
    current["reviewer_pids"] = []


def _kill_reviewer_pgid(pgid: int) -> None:
    """killpg, tolerating a process group that is already gone (ESRCH) or
    unreachable (EPERM) — a hung reviewer that stop reaps."""
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


class StopTeardownError(PmError):
    """`stop` recorded the stop (state saved, event appended), but the
    sandbox teardown after it failed: what is left of the run's sandbox must
    still be torn down."""


@dataclass
class StopOutcome:
    run_id: str
    killed: list[str]
    # What the sandbox teardown did (None for an unsandboxed run).
    sandbox_notes: list[str] | None = None
    # Why the pane was not captured (a refused pane.txt, say), when it was not.
    pane_error: str | None = None


def stop(
    repo: Path,
    run_dir: Path,
    token: str,
    *,
    reason: str,
    slice_status: str | None = None,
) -> StopOutcome:
    """`stop`: end the run, capturing the pane and killing its sessions.

    On a sandboxed run it refuses first, through `sandbox.require_run_socket`,
    unless `PM_TMUX_SOCKET` names the run's socket; once the stop is recorded
    it tears the run's sandbox down (`sandbox.teardown_run`: the server, its
    temp and control directories, a `sandbox-stopped` event) and returns
    what that did in `sandbox_notes`; a teardown that fails (PmError or
    OSError) raises `StopTeardownError`, a PmError, so a caller can tell a
    recorded stop from one refused before it was recorded.

    A pane capture that cannot be written (PmError or OSError: a link
    planted at pane.txt is refused by the guard) is returned in `pane_error`
    and never blocks the stop, as in `campaign.stop_child`.
    """
    state = load_writable_state(run_dir, token)
    sandbox.require_run_socket(state)
    run_id = state["run_id"]
    current = state.get("current_slice")

    pane_error: str | None = None
    if current and current.get("artifact_dir"):
        artifact_dir = Path(current["artifact_dir"])
        session = current.get("tmux_session")
        pane_text = sessions.pane_text(session) if session else ""
        try:
            pm_paths.write_pm_text(repo, artifact_dir / "pane.txt", pane_text)
        except (PmError, OSError) as exc:
            pane_error = str(exc)

    # Applies whenever state is readable, including the
    # --scavenge-with-readable-state path (cli.py routes that through here).
    if current:
        _reap_reviewers(run_dir, token, current)

    killed: list[str] = []
    for name in sessions.sessions_for_run(run_id):
        sessions.force_stop(name)
        killed.append(name)

    if state.get("status") != "complete":
        state["status"] = "stopped"
    state["stop_reason"] = reason
    applied_status: str | None = None
    if slice_status and current and current.get("id"):
        entry = slice_entry(state, current["id"])
        if entry is not None:
            entry["status"] = applied_status = slice_status

    state_mod.save_state(run_dir, state, token)
    state_mod.append_event(
        run_dir,
        "stop",
        slice_id=current.get("id") if current else None,
        note=reason,
        evidence=", ".join(killed) if killed else None,
        # The slice status set here is a fact born in this command, so the
        # ledger reads it from the event, never from the mutable entry.
        data={"slice_status": applied_status} if applied_status else None,
    )
    # The run end takes a sandboxed run's server down with it.
    try:
        sandbox_notes = sandbox.teardown_run(state, repo=repo, run_dir=run_dir, recorded="the stop is recorded")
    except (PmError, OSError) as exc:
        raise StopTeardownError(str(exc)) from exc
    finally:
        regenerate_report(repo, run_dir, state)
    return StopOutcome(run_id=run_id, killed=killed, sandbox_notes=sandbox_notes, pane_error=pane_error)


def stop_scavenge_sweep(*, run_id: str | None) -> list[str]:
    """State-independent tmux sweep for `stop --scavenge` when state cannot be
    trusted or read at all. Narrows to the given run id's sessions when one
    is known; otherwise sweeps every PM session regardless of run."""
    names = sessions.sessions_for_run(run_id) if run_id else sessions.sessions_with_prefix("pm-")
    killed: list[str] = []
    for name in names:
        sessions.force_stop(name)
        killed.append(name)
    return killed
