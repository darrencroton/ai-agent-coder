"""`pm.py task-node`: one read-only task node of a campaign, through the orchestrator.

A task node is a reading (an investigation, an audit, a reader's brief) that
the Campaign Manager (CM) gives a read-only delegate. This module builds the
orchestrator policy and request from the CM's task file, opening the context
with the dossier brief's `## Exclusions`, inlines the files the CM names, runs
the delegate through `plan_review.run_delegate` and records it in a directory
of the dossier that was new or empty.

It reads nothing into the report. The command asks for no output format of its
own: the task file says what it wants, the report is whatever came back, and
judging it is the CM's (VISION principle 2). A run that failed, timed out or
came back empty is an error, so it can never read as a finished reading.
"""

from __future__ import annotations

import hashlib
import re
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

# The orchestrator's label shape allows only lowercase letters, digits and
# hyphens in each part.
_LABEL_UNSAFE_RE = re.compile(r"[^a-z0-9]+")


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
    exclusions = plan_review._brief_exclusions(dossier, "a task node")
    task_path = task.expanduser().resolve()
    task_text, task_sha256 = _read_input(task_path, "task file")
    if not task_text.strip():
        raise PmError(f"the task file is empty: {task_path}")
    blocks = [plan_review.exclusions_block(exclusions)]
    for entry in inline:
        path = entry.expanduser().resolve()
        text, sha256 = _read_input(path, "inline file")
        blocks.append(plan_review._block(f"{path} (SHA-256 {sha256})", text))

    tool, model, effort = seat
    slug = _LABEL_UNSAFE_RE.sub("-", record.name.lower()).strip("-")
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

    Everything refused here is refused before `record` is made or anything is
    launched. After the launch a delegate that failed, timed out or reported
    nothing is a PmError saying which; whatever came back is already in
    `report.md`.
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
    if run.cancel_failure:
        raise PmError(
            f"{where}: the delegate timed out after {timeout:g}s and cancelling it failed, so it may still be "
            f"running ({run.cancel_failure}){run.kept}"
        )
    if run.cancelled:
        raise PmError(f"{where}: the delegate timed out after {timeout:g}s and was cancelled{run.kept}")
    # The request declares no SECTION: contract, so the orchestrator calls a
    # clean exit `incomplete` only when the delegate reported nothing.
    if run.state == "incomplete" or (run.finished and not run.report_text.strip()):
        raise PmError(f"{where}: the run is empty, the delegate reported nothing{run.kept}")
    if not run.finished:
        raise PmError(f"{where}: the delegate failed (state={run.state}, returncode={run.returncode}){run.kept}")
    return run.report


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
        raise PmError(f"--record {record} is not empty; an earlier record is never overwritten, so name a new one")
    dossier = sandbox._git_toplevel(existing)
    if dossier is None:
        raise PmError(f"--record {record} lies in no git repository; a campaign dossier is one")
    return dossier


def _read_input(path: Path, what: str) -> tuple[str, str]:
    """The text of a UTF-8 input file and the SHA-256 of the bytes it was read from."""
    try:
        data = path.read_bytes()
        return data.decode("utf-8"), hashlib.sha256(data).hexdigest()
    except (OSError, UnicodeDecodeError) as exc:
        raise PmError(f"the {what} could not be read as UTF-8: {path} ({exc})") from exc
