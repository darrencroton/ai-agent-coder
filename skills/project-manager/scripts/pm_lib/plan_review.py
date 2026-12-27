"""`pm.py review-plan`: one plan-review round of a campaign node, through the orchestrator.

The Campaign Manager (CM) reviews every node plan with a read-only delegate
before the node launches, round by round until the review comes back clean.
This module composes each round's orchestrator policy and request from the
node directory (the label and slice shapes, the plan's digest binding, which
product files may go in `files`, and the carry-forward of the last reported
round's report and the CM's dispositions), launches it, and records the
round under `<node dir>/reviews/round-<N>/`, a directory never reused.

It decides nothing. The `RESULT:` line it prints is the reviewer's, quoted (less Markdown
emphasis); the clean-or-revise reading, whether a finding is right, and the
dispositions written for the next round are the CM's judgement (VISION
principle 2). What it does check is the evidence shape it hands back: a round whose delegate
did not end `completed` (failed, timed out, stalled, interrupted or broke its
`SECTION:` contract), or returned an empty report or one without exactly one
`RESULT: clean` or `RESULT: revise` line before its first `SECTION:` is an
error, so a broken round can never read as a review. A status sentence before
it is tolerated.

Every round is a fresh request rather than an orchestrator continuation: the
prior report and dispositions travel inline in `context`, which needs no
captured session and works the same on every harness. The orchestrator is
run as a subprocess, never imported (see the package docstring): its run
state goes under the `ORCHESTRATOR_ARTIFACT_ROOT` override, `--results` or
`<round dir>/orchestrator/` by default, which lies inside the dossier
repository, so the dossier git-ignores `nodes/*/reviews/*/orchestrator/`
(`launch-child` refuses a node directory with untracked files).

`task-node` (`task_node`) launches its delegate through this module's
`run_delegate`, which also stops a delegate that would otherwise run on
(timed out, stalled, or the command interrupted), and gives it the Exclusions
under the same wording (`exclusions_block`, `NO_DELETE_CONSTRAINT`, `READ_NOTHING_EXCLUDED`).
"""

from __future__ import annotations

import json
import re
import signal
import subprocess
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from . import PmError
from . import git_ops
from . import plan as plan_mod
from . import sandbox
from . import sessions

# The orchestrator's launcher, found by a path relative to this file as
# `code_metrics` finds `health.py`. Module-level so a test can point it at a
# stand-in script.
_DELEGATE_JOBS = Path(__file__).resolve().parents[3] / "orchestrator" / "scripts" / "delegate_jobs.py"

_ARTIFACT_ROOT_ENV = "ORCHESTRATOR_ARTIFACT_ROOT"

REVIEWS_DIR = "reviews"
# The first file `run_delegate` writes into a record.
POLICY_FILE = "delegate-policy.json"
_ROUND_RE = re.compile(r"^round-(\d+)$")

# A backstop against a reviewer that hangs, as `review --timeout` is: sized so
# only a stuck process reaches it.
DEFAULT_TIMEOUT_SECONDS = 3600.0

# How much of a failed step's output an error quotes.
_TAIL_CHARS = 2000

# A `## D<n>: <title>` entry in decisions.md runs to the next level-2 heading
# outside a fenced code block.
_DECISION_HEADING_RE = re.compile(r"^## D(\d+):", re.MULTILINE)
_LEVEL2_HEADING_RE = re.compile(r"^## ", re.MULTILINE)
_DECISION_CITE_RE = re.compile(r"\bD(\d+)\b")
_RESULT_RE = re.compile(r"^RESULT: (clean|revise)(?=[.;]?(?:\s|$))")
# The orchestrator's section rule (skills/orchestrator/scripts/delegate_jobs.py SECTION_RE), applied to an
# emphasis-free, stripped line: a `# SECTION:` heading ends the head as a plain one does.
_SECTION_RE = re.compile(r"^(?:#+\s*)?SECTION:")
_EMPHASIS = str.maketrans("", "", "*_`")
# The orchestrator's label shape allows only lowercase letters, digits and
# hyphens in each part.
LABEL_UNSAFE_RE = re.compile(r"[^a-z0-9]+")


def _result_line(report: str) -> str:
    """The report's `RESULT: clean|revise` line, stripped of emphasis, or "".

    Markdown emphasis and code markers (`*`, `_`, backtick) are dropped from
    every line first: reviewers bold the result (`**RESULT: revise**`), and a
    literal reading would fail the round for what is plainly a result. Only
    lines before the first `SECTION:` (or `# SECTION:`) are read, so a status sentence ahead of
    the result line is passed over and a result quoted inside the findings
    never counts. Fail closed: exactly one line there may start with
    `RESULT:`, and it must be `clean` or `revise`.
    """
    head = []
    for raw in report.splitlines():
        line = raw.translate(_EMPHASIS).strip()
        if _SECTION_RE.match(line):
            break
        head.append(line)
    results = [line for line in head if line.startswith("RESULT:")]
    return results[0] if len(results) == 1 and _RESULT_RE.match(results[0]) else ""


# How a delegate launched from here is told what the brief's Exclusions bind it
# to; `review-plan` and `task-node` share the wording.
NO_DELETE_CONSTRAINT = "Delete or move nothing, not even a scratch file of your own: no rm, unlink or mv."
READ_NOTHING_EXCLUDED = (
    "Read nothing the campaign's Exclusions at the top of the context name, in any checkout, directory or git history"
)

# The plan-review template's constraints and output contract
# (skills/orchestrator/references/templates.md, *Plan review*), adapted to a
# fresh request per round: the dispositions section answers the previous
# round from the context rather than from a resumed session.
_EXPECTED_OUTPUT = (
    "First line RESULT: clean or RESULT: revise. SECTION: FINDINGS lists items labelled FIX (the plan must "
    "change) or NOTE (optional), each naming the plan section it concerns and the change in one line. "
    "SECTION: DISPOSITIONS lists each earlier-round finding and whether it is resolved (rounds after the "
    "first). SECTION: OPEN_QUESTIONS. Use - none for an empty section."
)


@dataclass(frozen=True)
class ReviewRound:
    """What `review_plan` hands back for the CLI to print."""

    round_dir: Path
    label: str
    result_line: str
    report: Path


@dataclass(frozen=True)
class DelegateRun:
    """What one `run_delegate` launch came back with. The caller words any failure."""

    finished: bool  # `wait` exited 0
    state: str | None
    returncode: int | None
    report: Path  # written only when something came back
    report_text: str
    source: str | None  # where `extract` read `report_text`; None when it read nothing
    failure_class: str | None  # the orchestrator's reading of a harness notice, `limit` or `auth`
    cause: str  # why the delegate was told to stop: "timeout", "stall" or "interruption"; "" when it was not
    cancel_failure: str  # why that cancel did not take; "" when it did, or none was needed

    @property
    def kept(self) -> str:
        """The clause a failure message ends with: any failure class, and where what came back is."""
        classed = f"; failure_class={self.failure_class}" if self.failure_class else ""
        return classed + (f"; the report is at {self.report}" if self.report.exists() else "; no report came back")

    def stopped(self, timeout: float) -> str:
        """Why the delegate was told to stop and how that went, for a run with a `cause`."""
        what = {
            "timeout": f"the delegate timed out after {timeout:g}s",
            "stall": "the delegate stalled (its wrapper died without recording an exit)",
            "interruption": "the command was interrupted",
        }[self.cause]
        if self.cancel_failure:
            return f"{what} and cancelling it failed, so it may still be running ({self.cancel_failure})"
        if self.cause == "timeout":
            return f"{what} and was cancelled"
        if self.cause == "stall":
            # `cancel` signals only a process it can identify, and leaves the state as it was when it found none.
            left = "no process of it was found to cancel" if self.state == "stalled" else "what was left was cancelled"
            return f"{what}; {left}"
        if self.state == "completed":
            return f"{what}; the delegate had already finished"
        return f"{what} and the delegate was cancelled"


def next_round(node_dir: Path) -> int:
    """One more than the highest `reviews/round-<N>` in the node directory, 1 when none."""
    reviews = node_dir / REVIEWS_DIR
    numbers = [
        int(match.group(1))
        for child in (reviews.iterdir() if reviews.is_dir() else ())
        if child.is_dir() and (match := _ROUND_RE.match(child.name))
    ]
    return max(numbers, default=0) + 1


def round_dir(node_dir: Path, number: int) -> Path:
    return node_dir / REVIEWS_DIR / f"round-{number}"


def _last_reported_round(node_dir: Path, before: int) -> Path | None:
    """The highest `round-<N>` below `before` whose delegate ended `completed`
    (its recorded `status.json`) and whose `report.md` has a result line
    (`_result_line`), or None: a failed round keeps whatever came back as its
    report, so neither a report nor a result line alone makes a round one to
    disposition."""
    for number in range(before - 1, 0, -1):
        candidate = round_dir(node_dir, number)
        try:
            status = json.loads((candidate / "status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        report = _read_optional(candidate / "report.md")
        if isinstance(status, dict) and status.get("state") == "completed" and _result_line(report or ""):
            return candidate
    return None


def build_round(
    *,
    node_dir: Path,
    dossier: Path,
    repo: Path,
    seat: tuple[str, str, str | None],
    number: int,
    artifact_root: Path,
) -> tuple[dict, dict]:
    """The orchestrator policy and request for round `number` of the node at `node_dir`.

    Reads only; launches nothing, so it is testable on its own. The plan and
    the node's protected-paths policy are inlined in `context` because they
    live in the dossier, outside the product repository, and the orchestrator
    refuses a `files` entry outside it; the plan's digest is still bound,
    through the policy's `plan_path`, which the orchestrator hashes at launch.
    """
    node = node_dir.name
    plan_path = node_dir / "plan.md"
    policy_path = node_dir / "policy.json"
    for required in (plan_path, policy_path):
        if not required.is_file():
            raise PmError(f"the node directory has no {required.name}: {required}")
    plan_text = plan_path.read_text(encoding="utf-8")
    exclusions, excluded = brief_exclusions(dossier)
    tool, model, effort = seat
    slug = LABEL_UNSAFE_RE.sub("-", node.lower()).strip("-")
    if not slug:
        raise PmError(f"node name {node!r} has no letter or digit to build an orchestrator label from")
    # Each round is its own run directory, so the label need only name the
    # round; an `-r<N>` suffix would read as the orchestrator's continuation
    # marker, which a fresh request is not.
    label = f"01-{tool}-{slug}-plan-review-round{number}"
    slice_id = f"{node}-plan-review"

    policy = {
        "schema_version": 3,
        "run_id": f"{dossier.name}-{node}-plan-review",
        "slice_id": slice_id,
        "plan_path": str(plan_path.resolve()),
        "repo_path": str(repo),
        "delegate_artifact_root": str(artifact_root),
        "required_tools": [tool],
        "required_model": model,
        "required_effort": effort or "default",
        "required_access": ["read-only"],
    }

    # The round carried forward is the newest one that produced a report: a
    # failed round keeps its directory (it is never reused) but has nothing
    # to disposition, and skipping it would tell the reviewer "none" and
    # lose the CM's dispositions of the last good round.
    previous = _last_reported_round(node_dir, number)
    prior = previous.name if previous else "previous round"
    prior_report = _read_optional(previous / "report.md") if previous else None
    prior_dispositions = _read_optional(previous / "dispositions.md") if previous else None
    if previous is None:
        task = f"Round {number}: review the {node} plan (inlined)."
    else:
        task = f"Round {number}: review the revised {node} plan (inlined) and disposition each {prior} finding."
    dispositioned = f"those the {prior} dispositions in the context settle" if prior_dispositions else "none"
    context = "\n\n".join(
        [
            exclusions_block(exclusions),
            f"Node {node}, plan review round {number}. The plan lives in the campaign dossier, outside the "
            "product repository, so it is inlined here rather than listed in files; its SHA-256 is bound by "
            "the delegate policy's plan_path.",
            _block(f"nodes/{node}/plan.md", plan_text),
            "The node's protected-paths policy: every entry of the plan's authorized surface must stay "
            "disjoint from every protected path it lists.",
            _block(f"nodes/{node}/policy.json", policy_path.read_text(encoding="utf-8")),
            _block("decisions.md entries the plan cites", _cited_decisions(plan_text, dossier) or "none"),
            _block(f"{prior} report", prior_report or "none"),
            _block(f"{prior} dispositions (the Campaign Manager's)", prior_dispositions or "none"),
        ]
    )
    request = {
        "schema_version": 3,
        "label": label,
        "slice_id": slice_id,
        "tool": tool,
        "model": model,
        "effort": effort or "default",
        "access": "read-only",
        "task": task,
        "context": context,
        "required_skills": ["implementation-plan"],
        "files": _surface_files(plan_path, repo, excluded),
        "constraints": [
            "Review the plan only; do not review or propose code.",
            "Do not build, run make or tests, or write any file.",
            NO_DELETE_CONSTRAINT,
            f"{READ_NOTHING_EXCLUDED}, and search no filesystem path outside the repository you are in and the "
            "files given.",
            "Cite the plan section for every finding and path:line for any claim about the product.",
            f"Do not re-raise these dispositioned items: {dispositioned}.",
        ],
        "expected_output": _EXPECTED_OUTPUT,
    }
    return policy, request


def review_plan(
    *,
    node: Path,
    repo: Path,
    seat: tuple[str, str, str | None],
    results: Path | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> ReviewRound:
    """Run the next plan-review round of the node at `node` and record it.

    Fails closed on every step: a non-zero exit of any orchestrator step, a
    delegate that had to be stopped (`run_delegate`), a `wait` that fails, any
    final state but `completed` (`wait` exits 0 for some that are not), an
    empty report, or one without exactly one `RESULT: clean` or
    `RESULT: revise` line before its first `SECTION:`. Whatever came back is
    still written to `report.md` first, so the CM can read it. The result is
    quoted, never interpreted.
    """
    node_dir = node.expanduser().resolve()
    if not node_dir.is_dir():
        raise PmError(f"node directory does not exist: {node_dir}")
    repo = repo.expanduser().resolve()
    if not repo.is_dir():
        raise PmError(f"product repository does not exist: {repo}")
    dossier = sandbox._git_toplevel(node_dir)
    if dossier is None:
        raise PmError(f"the node directory {node_dir} lies in no git repository; a campaign dossier is one")
    number = next_round(node_dir)
    this_round = round_dir(node_dir, number)
    artifact_root = results.expanduser().resolve() if results else this_round / "orchestrator"
    policy, request = build_round(
        node_dir=node_dir, dossier=dossier, repo=repo, seat=seat, number=number, artifact_root=artifact_root
    )

    this_round.mkdir(parents=True, exist_ok=False)
    where = f"review-plan round {number} ({this_round})"
    run = run_delegate(
        record=this_round,
        policy=policy,
        request=request,
        artifact_root=artifact_root,
        timeout=timeout,
        prefix="review-plan",
        where=where,
    )
    if run.cause:
        raise PmError(f"{where}: {run.stopped(timeout)}{run.kept}")
    if not run.finished or run.state != "completed":
        raise PmError(
            f"{where}: the delegate did not finish cleanly (state={run.state}, returncode={run.returncode}){run.kept}"
        )
    if not run.report_text.strip():
        raise PmError(f"{where}: the delegate's report is empty")
    result_line = _result_line(run.report_text)
    if not result_line:
        first = next(line.strip() for line in run.report_text.splitlines() if line.strip())
        raise PmError(
            f"{where}: the report has no single RESULT: clean or RESULT: revise line before its first SECTION: "
            f"(it opens {first[:80]!r}){run.kept}"
        )
    return ReviewRound(round_dir=this_round, label=request["label"], result_line=result_line, report=run.report)


def run_delegate(
    *,
    record: Path,
    policy: dict,
    request: dict,
    artifact_root: Path,
    timeout: float,
    prefix: str,
    where: str,
) -> DelegateRun:
    """Launch `request` under `policy` through the orchestrator and record it in `record`.

    Writes `delegate-policy.json` and `request.json` into the existing
    directory `record`, then runs init, launch, status, wait, cancel (only
    when the delegate has to be stopped), status and extract, with the
    orchestrator's run state under `artifact_root`, and records `status.json`
    and, when anything came back, `report.md` beside them. `status.json` is
    written straight after the launch too, so that a record whose command was
    killed outright still names the delegate's label, pid and output file.

    The delegate runs detached, so it is cancelled when `wait` gave up on it
    (`timeout`), when it is `stalled` (its wrapper died, and it may still be
    running) and when the command is told to stop between the launch and the
    end of the wait (`_interruptions`).

    A failing init, launch or status (the delegate is then cancelled, best
    effort), and a failing extract of a `completed` delegate, raise PmError; so
    does a signal that took the launch step down. A delegate that failed, was stopped or reported nothing does
    not: what happened is returned for the caller to judge and word. Any other
    state can end with no output at all, which `extract` reports as an error.
    """
    policy_file = record / POLICY_FILE
    request_file = record / "request.json"
    for path, payload in ((policy_file, policy), (request_file, request)):
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    label = request["label"]
    env = {**sessions.seat_environ(), _ARTIFACT_ROOT_ENV: str(artifact_root)}

    def step(name: str, *args: str, check: bool = True, started=None) -> subprocess.CompletedProcess:
        # A session of its own: a signal sent to this command's process group
        # must not take down the launch or the cancel that deals with it.
        with subprocess.Popen(
            [sys.executable, str(_DELEGATE_JOBS), name, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            cwd=record,
            start_new_session=True,
        ) as process:
            if started:
                started(process)
            stdout, stderr = process.communicate()
        completed = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
        if check and completed.returncode != 0:
            raise PmError(f"{where}: {_step_failure(name, completed)}")
        return completed

    def record_status() -> dict:
        status = _status(step, run_dir, label)
        # The composed command carries the whole rendered prompt (tens of
        # kilobytes); the request is recorded beside it and the orchestrator's
        # run directory keeps the command, so the status record omits it.
        recorded = {key: value for key, value in status.items() if key != "command"}
        (record / "status.json").write_text(json.dumps(recorded, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return status

    run_lines = step("init", "--prefix", prefix).stdout.strip().splitlines()
    if not run_lines:
        raise PmError(f"{where}: delegate_jobs.py init printed no run directory")
    run_dir = run_lines[-1]
    selected = ("--run-dir", run_dir, "--label", label)

    with _interruptions() as interruption:
        launch = ("--run-dir", run_dir, "--policy", str(policy_file), "--request", str(request_file))
        launched = step("launch", *launch, check=False)
        if launched.returncode != 0:
            failure = _step_failure("launch", launched)
            if not interruption.received and launched.returncode >= 0:
                raise PmError(f"{where}: {failure}")
            # A signal ended the launch step itself: stop whatever it got as far as starting.
            cancel = step("cancel", *selected, check=False)
            outcome = "" if cancel.returncode == 0 else f"; {_step_failure('cancel', cancel)}"
            what = "the command was interrupted during the launch" if interruption.received else "the launch was killed"
            raise PmError(f"{where}: {what}: {failure}{outcome}")
        try:
            record_status()
            waited = step("wait", *selected, "--timeout", f"{timeout:g}", check=False, started=interruption.watch)
            interrupted = interruption.received
            status = record_status()
        except (PmError, OSError) as exc:
            # Whether it still runs is unknown, and nothing after this would stop it.
            cancel = step("cancel", *selected, check=False)
            if cancel.returncode == 0:
                raise
            raise PmError(f"{exc}; {_step_failure('cancel', cancel)}, so the delegate may still be running") from exc
        if interrupted:
            cause = "interruption"
        elif status.get("state") == "stalled":
            cause = "stall"
        elif waited.returncode != 0 and status.get("running"):
            cause = "timeout"
        else:
            cause = ""
        cancel_failure = ""
        if cause:
            cancel = step("cancel", *selected, check=False)
            status = record_status()
            if cancel.returncode != 0:
                cancel_failure = _step_failure("cancel", cancel)
            elif status.get("running"):
                cancel_failure = "it is still running after delegate_jobs.py cancel"

        extracted = step("extract", *selected, "--json", check=status.get("state") == "completed")
        report_text, source = "", None
        if extracted.returncode == 0:
            try:
                result = json.loads(extracted.stdout)
                report_text, source = result["text"], result["source"]
            except (ValueError, TypeError, KeyError):
                raise PmError(
                    f"{where}: delegate_jobs.py extract gave no readable result: {_tail(extracted)}"
                ) from None
        report = record / "report.md"
        if report_text.strip():
            report.write_text(report_text.rstrip() + "\n", encoding="utf-8")
    return DelegateRun(
        finished=waited.returncode == 0,
        state=status.get("state"),
        returncode=status.get("returncode"),
        report=report,
        report_text=report_text,
        source=source,
        failure_class=status.get("failure_class"),
        cause=cause,
        cancel_failure=cancel_failure,
    )


class _Interruption:
    """Whether the command has been told to stop, and the `wait` step to end when it is."""

    def __init__(self) -> None:
        self.received = False
        self._waiting: subprocess.Popen | None = None

    def __call__(self, signum, frame) -> None:
        self.received = True
        self._end_wait()

    def watch(self, waiting: subprocess.Popen) -> None:
        self._waiting = waiting
        self._end_wait()

    def _end_wait(self) -> None:
        if self.received and self._waiting is not None:
            self._waiting.kill()


@contextmanager
def _interruptions() -> Iterator[_Interruption]:
    """Note SIGINT, SIGTERM and SIGHUP while the block runs, instead of dying of them.

    A signal ignored on entry (as under nohup) stays ignored, the previous
    handlers come back on leaving, and outside the main thread, where handlers
    cannot be set, nothing is changed.
    """
    interruption = _Interruption()
    previous = {}
    try:
        if threading.current_thread() is threading.main_thread():
            for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                if signal.getsignal(signum) not in (signal.SIG_IGN, None):
                    previous[signum] = signal.signal(signum, interruption)
        yield interruption
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _status(step, run_dir: str, label: str) -> dict:
    completed = step("status", "--run-dir", run_dir, "--label", label, "--json")
    try:
        entries = json.loads(completed.stdout)
        return next(entry for entry in entries if entry.get("label") == label)
    except (ValueError, TypeError, AttributeError, StopIteration):
        raise PmError(f"delegate_jobs.py status gave no readable entry for {label}: {_tail(completed)}") from None


def exclusions_block(exclusions: str) -> str:
    """The brief's Exclusions text as written, under the wording a delegate's context opens with."""
    return (
        "THE CAMPAIGN'S EXCLUSIONS (brief.md, copied as written; they bind you: read nothing they name, by any "
        "route, a filesystem search or git history included). A path on their `CM only:` line is excluded for you "
        "too: that exception is the Campaign Manager's alone.\n\n" + exclusions
    )


def brief_exclusions(dossier: Path, carrier: str = "a plan review") -> tuple[str, list[str]]:
    """The dossier brief's `## Exclusions` text, which every delegate's context opens with,
    and the product paths it names.

    Fails closed: a dossier with no brief, or a brief with no such section, is refused, since a
    delegate commissioned without the exclusions is one that was never told them. `carrier`
    names what was being commissioned in that refusal.
    """
    brief = dossier / sandbox.BRIEF_NAME
    try:
        brief_text = brief.read_text(encoding="utf-8")
        text = sandbox.brief_exclusions_text(brief_text)
        excluded = sandbox.brief_product_exclusions(brief_text)
    except (OSError, UnicodeDecodeError) as exc:
        raise PmError(f"the dossier's brief could not be read: {brief} ({exc})") from exc
    except PmError as exc:
        raise PmError(f"{exc} (in {brief})") from exc
    if not text:
        raise PmError(f"the dossier's brief {brief} has no ## Exclusions section; {carrier} carries it")
    return text, excluded


def _cited_decisions(plan_text: str, dossier: Path) -> str:
    """The text of every `decisions.md` entry the plan cites by `D<n>`, in number order.

    An entry the plan cites that the file lacks (or a missing file) is
    skipped: the reviewer judges the plan with what the record holds, and an
    unresolvable citation is itself something it can report.
    """
    cited = {int(number) for number in _DECISION_CITE_RE.findall(plan_text)}
    decisions = _read_optional(dossier / "decisions.md")
    if not cited or decisions is None:
        return ""
    entries = []
    # An unclosed fence would blank every later entry, so the file is then
    # read literally, as it was before fences were recognised.
    masked, unclosed = plan_mod.mask_fenced_blocks(decisions)
    if unclosed:
        masked = decisions
    for heading in _DECISION_HEADING_RE.finditer(masked):
        if int(heading.group(1)) not in cited:
            continue
        following = _LEVEL2_HEADING_RE.search(masked, heading.end())
        entries.append(decisions[heading.start() : following.start() if following else len(decisions)].strip())
    return "\n\n".join(entries)


def _surface_files(plan_path: Path, repo: Path, excluded: list[str]) -> list[str]:
    """The product files the plan's authorized surfaces name that exist now.

    The orchestrator refuses a `files` entry that is missing or outside the
    repository, and a plan names files it will create, so only existing
    regular files beneath `repo` are kept; a glob or subtree names no single
    file and is skipped, as is one at or below an `excluded` product path.
    """
    files: list[str] = []
    for plan_slice in plan_mod.parse_plan(plan_path):
        for raw in plan_slice.authorized_files:
            entry = git_ops.normalize_authorized_entry(raw)
            if not entry or entry.endswith("/") or git_ops.has_glob(entry):
                continue
            resolved = (repo / entry).resolve()
            try:
                relative = resolved.relative_to(repo).as_posix()
            except ValueError:
                continue
            if resolved.is_file() and relative not in files and not sandbox.excluding_path(entry, repo, excluded):
                files.append(relative)
    return files


def _block(title: str, text: str) -> str:
    """One inlined document, fenced by lines no Markdown fence in it can close."""
    return f"===== BEGIN {title} =====\n{text.rstrip()}\n===== END {title} ====="


def _read_optional(path: Path) -> str | None:
    return path.read_text(encoding="utf-8") if path.is_file() else None


def _step_failure(name: str, completed: subprocess.CompletedProcess) -> str:
    return f"delegate_jobs.py {name} exited {completed.returncode}: {_tail(completed)}"


def _tail(completed: subprocess.CompletedProcess) -> str:
    text = (completed.stderr or "").strip() or (completed.stdout or "").strip()
    return text[-_TAIL_CHARS:] or "no output"
