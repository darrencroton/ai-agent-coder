"""`pm.py task-node`: one read-only task node of a campaign, through the orchestrator.

A task node is a reading (an investigation, an audit, a reader's brief) that
the Campaign Manager (CM) gives a read-only delegate. This module builds the
orchestrator policy and request from the CM's task file, opening the context
with the dossier brief's `## Exclusions`, inlines the files the CM names, runs
the delegate through `plan_review.run_delegate` and records it in a directory
of the dossier that was new or empty, claimed before the launch so that no
second invocation writes over it.

It reads nothing into the report. The command asks for no output format of its
own: the task file says what it wants, the report is whatever came back, and
judging it is the CM's (VISION principle 2). It succeeds only when the
orchestrator records the delegate `completed` with an answer read from its
standard output or its session record; everything else is an error, so a run
that failed, timed out, stalled, was interrupted or came back empty can never
read as a finished reading.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Sequence

from . import PmError
from . import plan_review
from . import sandbox

# The orchestrator's run root inside the record; a dossier ignores `.orchestrator/`.
_ARTIFACT_DIR = ".orchestrator"

# The orchestrator requires the field. It names no `SECTION:`, so no output
# contract is set: the task file says what it wants.
_EXPECTED_OUTPUT = "What the TASK above asks for, in the form that task asks for it."

# The `extract` sources that are answers. Any other, its stderr among them, is
# not one: a warning or a progress log there is no reading.
_ANSWER_SOURCES = frozenset({"outfile", "claude_session", "codex_session"})


def build_task_node(
    *,
    record: Path,
    dossier: Path,
    repo: Path,
    seat: tuple[str, str, str | None],
    task: Path,
    inline: Sequence[Path],
    files: Sequence[str],
    skills: Sequence[str],
    artifact_root: Path,
) -> tuple[dict, dict]:
    """The orchestrator policy and request for the task node recorded at `record`.

    Reads only; launches nothing. The task file's digest is bound twice over:
    the request carries the digest of the bytes its task text was read from,
    and the policy's `plan_path` names the file, which the orchestrator hashes
    at launch and compares.
    """
    exclusions, excluded = plan_review.brief_exclusions(dossier, "a task node")
    if sandbox._same(repo, dossier):
        excluded = []  # the paths are the product repository's, and the delegate is given the dossier
    files = [name.strip() for name in files]  # as the orchestrator reads them
    for name in files:
        _refuse_excluded(name, repo, excluded, "--file")
    task_path = task.expanduser().resolve()
    _refuse_excluded(task_path, repo, excluded, "--task")
    task_text, task_sha256 = _read_input(task_path, "task file")
    if not task_text.strip():
        raise PmError(f"the task file is empty: {task_path}")
    blocks = [plan_review.exclusions_block(exclusions)]
    for entry in inline:
        path = entry.expanduser().resolve()
        _refuse_excluded(path, repo, excluded, "--inline")
        text, sha256 = _read_input(path, "inline file")
        blocks.append(_inline_block(f"{path} (SHA-256 {sha256})", text))

    tool, model, effort = seat
    slug = plan_review.LABEL_UNSAFE_RE.sub("-", record.name.lower()).strip("-")
    label = "-".join(part for part in ("01", tool, slug, "task-node") if part)
    slice_id = f"{record.name}-task-node"

    policy = {
        "schema_version": 3,
        "run_id": f"{dossier.name}-task-node",
        "slice_id": slice_id,
        "plan_path": str(task_path),
        "repo_path": str(repo),
        "delegate_artifact_root": str(artifact_root),
        "required_tools": [tool],
        "required_model": model,
        "required_effort": effort or "default",
        "required_access": ["read-only"],
    }
    request = {
        "schema_version": 3,
        "label": label,
        "slice_id": slice_id,
        "plan_sha256": task_sha256,
        "tool": tool,
        "model": model,
        "effort": effort or "default",
        "access": "read-only",
        "task": task_text,
        "context": "\n\n".join(blocks),
        "required_skills": list(skills),
        "files": list(files),
        "constraints": [
            "Read only: do not edit, create or write any file, and do not build, test or commit.",
            plan_review.NO_DELETE_CONSTRAINT,
            f"{plan_review.READ_NOTHING_EXCLUDED}, or by any other route.",
        ],
        "expected_output": _EXPECTED_OUTPUT,
    }
    return policy, request


def run_task_node(
    *,
    record: Path,
    repo: Path,
    seat: tuple[str, str, str | None],
    task: Path,
    inline: Sequence[Path] = (),
    files: Sequence[str] = (),
    skills: Sequence[str] = (),
    results: Path | None = None,
    timeout: float = plan_review.DEFAULT_TIMEOUT_SECONDS,
) -> Path:
    """Run one task node, record it in `record`, and return the report's path.

    Everything refused here is refused before anything is launched. After the
    launch, anything but a `completed` delegate with an answer is a PmError
    saying which; whatever came back is already in `report.md`.
    """
    record = record.expanduser().resolve()
    dossier = _dossier_for(record)
    repo = repo.expanduser().resolve()
    if not repo.is_dir():
        raise PmError(f"product repository does not exist: {repo}")
    artifact_root = results.expanduser().resolve() if results else record / _ARTIFACT_DIR
    policy, request = build_task_node(
        record=record,
        dossier=dossier,
        repo=repo,
        seat=seat,
        task=task,
        inline=inline,
        files=files,
        skills=skills,
        artifact_root=artifact_root,
    )

    record.mkdir(parents=True, exist_ok=True)
    # Two invocations can both have found `record` empty; only the one that
    # creates its first file goes on.
    try:
        (record / plan_review.POLICY_FILE).open("x").close()
    except FileExistsError:
        raise _taken(record) from None
    where = f"task-node ({record})"
    run = plan_review.run_delegate(
        record=record,
        policy=policy,
        request=request,
        artifact_root=artifact_root,
        timeout=timeout,
        prefix="task-node",
        where=where,
    )
    if run.cause:
        raise PmError(f"{where}: {run.stopped(timeout)}{run.kept}")
    # `wait` gave up, and the delegate had finished by the time it was asked.
    if not run.finished and run.state == "completed":
        raise PmError(f"{where}: the delegate timed out after {timeout:g}s and then finished{run.kept}")
    # The request declares no SECTION: contract, so the orchestrator calls a
    # clean exit `incomplete` only when it printed nothing.
    no_answer = run.source not in _ANSWER_SOURCES or not run.report_text.strip()
    if run.state == "incomplete" or (run.state == "completed" and no_answer):
        if not run.report.exists():
            raise PmError(f"{where}: the run is empty, the delegate reported nothing; no report came back")
        raise PmError(
            f"{where}: the run is empty, nothing came on the delegate's standard output (state={run.state}); "
            f"what was recovered instead (source {run.source}) is at {run.report}"
        )
    # `wait` exits 0 for a `cancelled` delegate that returned 0, so only the
    # recorded state says whether a run finished.
    if run.state != "completed":
        outcome = "failed" if run.state == "failed" else "did not complete"
        raise PmError(f"{where}: the delegate {outcome} (state={run.state}, returncode={run.returncode}){run.kept}")
    return run.report


def _refuse_excluded(path: Path | str, repo: Path, excluded: list[str], option: str) -> None:
    exclusion = sandbox.excluding_path(path, repo, excluded)
    if exclusion is not None:
        raise PmError(f"{option} {path} is excluded by the brief's `product: {exclusion}`, so no delegate is given it")


def _dossier_for(record: Path) -> Path:
    """The dossier `record` is to be written in: its git top level.

    PmError when `record` is a file or a non-empty directory, or lies in no
    git repository. `record` need not exist yet, so the repository is asked
    about its nearest existing ancestor.
    """
    existing = next(path for path in (record, *record.parents) if path.exists())
    if not existing.is_dir():
        raise PmError(f"--record needs a new or empty directory, and {existing} is not a directory")
    if existing == record and any(record.iterdir()):
        raise _taken(record)
    dossier = sandbox._git_toplevel(existing)
    if dossier is None:
        raise PmError(f"--record {record} lies in no git repository; a campaign dossier is one")
    return dossier


def _taken(record: Path) -> PmError:
    return PmError(f"--record {record} is not empty; an earlier record is never overwritten, so name a new one")


def _inline_block(title: str, text: str) -> str:
    """One inlined file, fenced like `plan_review._block` but with its text kept exactly.

    `title` carries the digest of the whole file, so nothing is trimmed; a
    newline is added before the closing fence only when the file lacks one.
    """
    newline = "" if text.endswith("\n") else "\n"
    return f"===== BEGIN {title} =====\n{text}{newline}===== END {title} ====="


def _read_input(path: Path, what: str) -> tuple[str, str]:
    """The text of a UTF-8 input file and the SHA-256 of the bytes it was read from."""
    try:
        data = path.read_bytes()
        return data.decode("utf-8"), hashlib.sha256(data).hexdigest()
    except (OSError, UnicodeDecodeError) as exc:
        raise PmError(f"the {what} could not be read as UTF-8: {path} ({exc})") from exc
