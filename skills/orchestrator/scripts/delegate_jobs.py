#!/usr/bin/env python3
"""Validate, launch, and manage tracked delegate runs for the orchestrator skill.

Delegate artifacts are written to .orchestrator/runs/ in the current project
by default (override with ORCHESTRATOR_ARTIFACT_ROOT). Provides per-run
directories, semantic contract validation, deterministic harness composition,
manifest tracking, status, activity, cancel, and extract commands. A delegate
may be read-only (investigation, drift-audit, code-review) or read-write (a
bounded implementation task); see delegate_contract.py for the access-mode
contract.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from delegate_contract import (
    ContractIssue,
    DelegateContractError,
    DELEGATE_PROFILES,
    LABEL_RE,
    codex_sandbox_profile,
    compose_delegate_command,
    load_json_object,
    render_delegate_prompt,
    sha256_path,
    validate_contract,
)
from delegate_sessions import (
    codex_session_id_from_launch_output,
    configured_session_id,
    extract_session_text,
    infer_tool_name,
    looks_like_codex_exec_transcript,
    opencode_prompt_stored,
    option_values,
    resolve_claude_session_path,
    resolve_launch_session,
    resolve_session_path,
    session_activity,
    whole_claude_answer,
)


ARTIFACT_ROOT_ENV = "ORCHESTRATOR_ARTIFACT_ROOT"
STATE_DIR_NAME = ".orchestrator"
RUN_SCHEMA_VERSION = 3
RUNS_DIR_NAME = "runs"
MANIFEST_NAME = "manifest.json"
MANIFEST_LOCK_NAME = ".manifest.lock"
# Match line-based SECTION headers even when a model prefixes them with Markdown.
SECTION_RE = re.compile(r"^\s*(?:#+\s*)?SECTION:\s*([A-Za-z0-9_ -]+)\s*$", re.MULTILINE)
CONTINUATION_SUFFIX_RE = re.compile(r"-r(\d+)$")

# Phrases a harness prints when it stops for a usage limit or a login failure
# rather than doing the work, matched case-insensitively. A deliberate copy of
# the limit and auth tables in skills/project-manager/scripts/pm_lib/review.py:
# that package may not import from this skill, nor this skill from it, so the
# two stay textually identical by hand and by a test (test_delegate_contract).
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
_HARNESS_FAILURE_PATTERNS = (
    ("limit", re.compile("|".join(_LIMIT_PATTERNS), re.IGNORECASE)),
    ("auth", re.compile("|".join(_AUTH_PATTERNS), re.IGNORECASE)),
)
# A harness's limit or login notice is a line or two. Longer output is the
# delegate's own work, which may well discuss rate limits or logins (a review
# of authentication code does), so it is never read as a harness failure.
_HARNESS_NOTICE_MAX_CHARS = 1000


class DelegateJobsError(RuntimeError):
    """Raised for expected operational errors."""


def artifact_root_override() -> Path | None:
    override = os.environ.get(ARTIFACT_ROOT_ENV, "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return None


def existing_state_dir(start: Path | None = None) -> Path | None:
    base = (start or Path.cwd()).expanduser().resolve()
    for candidate in (base, *base.parents):
        state_dir = candidate / STATE_DIR_NAME
        if state_dir.exists():
            return state_dir
    return None


def default_state_dir(start: Path | None = None) -> Path:
    override = artifact_root_override()
    if override is not None:
        return override
    existing = existing_state_dir(start)
    if existing is not None:
        return existing
    return ((start or Path.cwd()).expanduser().resolve() / STATE_DIR_NAME)


def default_root(start: Path | None = None) -> Path:
    override = artifact_root_override()
    if override is not None:
        return override
    return default_state_dir(start) / RUNS_DIR_NAME


def state_dir_from_run_dir(path: Path) -> Path | None:
    resolved = path.expanduser().resolve()
    override = artifact_root_override()
    if override is not None:
        try:
            resolved.relative_to(override)
        except ValueError:
            return None
        return override
    for parent in resolved.parents:
        if parent.name != RUNS_DIR_NAME:
            continue
        state_dir = parent.parent
        if state_dir.name == STATE_DIR_NAME:
            return state_dir
    return None


def resolve_run_dir(arg: str) -> Path:
    """Resolve --run-dir; 'current' follows the .orchestrator/current symlink."""
    if arg == "current":
        current_link = default_state_dir() / "current"
        if not current_link.exists():
            raise DelegateJobsError("No current run: .orchestrator/current symlink not found.")
        return current_link.resolve()
    return Path(arg).expanduser().resolve()


def ensure_managed_run_dir(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    state_dir = state_dir_from_run_dir(resolved)
    if state_dir is None:
        managed_root = default_root()
        raise DelegateJobsError(
            f"Run directory must live under helper-managed artifact root {managed_root}. "
            f"Set {ARTIFACT_ROOT_ENV} to override the root."
        )
    return resolved


def iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def process_running(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def process_identity(pid: int) -> str | None:
    """Return the stable process start time used to reject a reused PID.

    The command string is deliberately excluded: a freshly forked child may
    cross ``exec`` between two observations while retaining the same PID and
    start time.
    """
    if not process_running(pid):
        return None
    result = subprocess.run(
        ["ps", "-p", str(pid), "-o", "lstart="],
        check=False,
        capture_output=True,
        text=True,
    )
    identity = result.stdout.strip()
    return identity if result.returncode == 0 and identity else None


def tracked_wrapper_running(entry: dict[str, Any]) -> bool:
    """Confirm a manifest pid still belongs to this helper before signalling it."""
    pid = int(entry.get("pid", 0))
    if not process_running(pid):
        return False
    result = subprocess.run(
        ["ps", "-p", str(pid), "-o", "command="],
        check=False,
        capture_output=True,
        text=True,
    )
    command = result.stdout.strip()
    status_file = str(entry.get("status_file") or "")
    return result.returncode == 0 and str(Path(__file__).resolve()) in command and "_runner" in command and status_file in command


def tracked_child_running(entry: dict[str, Any]) -> bool:
    """Confirm the recorded child still has the identity captured at launch."""
    status_file = Path(str(entry.get("status_file") or ""))
    status = read_json(status_file) if status_file.is_file() else {}
    child_pid = int(status.get("child_pid") or 0)
    expected_identity = status.get("child_identity")
    return (
        child_pid > 0
        and isinstance(expected_identity, str)
        and bool(expected_identity)
        and process_identity(child_pid) == expected_identity
    )


def signal_tracked_child(entry: dict[str, Any], requested_signal: int) -> bool:
    """Signal only the child whose launch identity is preserved in status."""
    if not tracked_child_running(entry):
        return False
    status = read_json(Path(str(entry["status_file"])))
    child_pid = int(status["child_pid"])
    try:
        if os.getpgid(child_pid) == child_pid:
            os.killpg(child_pid, requested_signal)
        else:
            os.kill(child_pid, requested_signal)
    except ProcessLookupError:
        return False
    return True


# How long `kill_leftover_group` goes on signalling a group with a live member.
GROUP_KILL_WAIT_SECONDS = 2.0


def tracked_child_group(entry: dict[str, Any]) -> tuple[int, str] | None:
    """(pgid, launch identity) of the process group the tracked child leads, or
    None when the child cannot be identified as this delegate's."""
    if not tracked_child_running(entry):
        return None
    status = read_json(Path(str(entry["status_file"])))
    child_pid = int(status.get("child_pid") or 0)
    try:
        if child_pid <= 0 or os.getpgid(child_pid) != child_pid:
            return None
    except ProcessLookupError:
        return None
    return child_pid, str(status["child_identity"])


def group_has_live_member(pgid: int) -> bool:
    """Whether the group holds a process that is not a zombie; True when `ps`
    cannot say. `killpg` alone cannot tell: it succeeds on Linux, and raises
    EPERM on macOS, for a group of dead members not yet reaped."""
    result = subprocess.run(["ps", "-A", "-o", "pgid=", "-o", "stat="], check=False, capture_output=True, text=True)
    if result.returncode != 0:
        return True
    rows = (line.split() for line in result.stdout.splitlines())
    return any(row[0] == str(pgid) and not row[1].startswith("Z") for row in rows if len(row) == 2)


def kill_leftover_group(pgid: int, identity: str) -> bool:
    """SIGKILL the group `pgid` until it has no live member, for at most
    `GROUP_KILL_WAIT_SECONDS`; False when one remains.

    The signal is repeated because on macOS one `killpg` can miss a child that
    a member is forking at that moment. The id cannot be reused while the group
    has a member, so a process with another identity under it means the group
    is gone, and it is not signalled.
    """
    deadline = time.monotonic() + GROUP_KILL_WAIT_SECONDS
    while True:
        if process_identity(pgid) not in (None, identity):
            return True
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            return True
        except OSError:
            pass  # EPERM: only dead members, or members that may not be signalled
        if not group_has_live_member(pgid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)


def kill_leftover_groups(groups: dict[str, tuple[int, str]]) -> dict[str, str]:
    """Kill what is left of each label's group; the labels with a survivor."""
    return {
        label: f"process group {pgid} still has a live member"
        for label, (pgid, identity) in groups.items()
        if not kill_leftover_group(pgid, identity)
    }


def mark_cancelled_entry(entry: dict[str, Any], *, forced: bool, returncode: int) -> None:
    """Persist a terminal cancellation after all tracked processes are gone."""
    status_file = Path(str(entry.get("status_file") or ""))
    status = read_json(status_file) if status_file.is_file() else {}
    write_json(
        status_file,
        {
            **status,
            "label": entry.get("label"),
            "state": "cancelled",
            "finished_at": iso_now(),
            "cancel_requested": True,
            "forced": forced,
            "returncode": status.get("returncode", returncode),
        },
    )


def force_cancel_entry(entry: dict[str, Any]) -> None:
    """Kill both helper wrapper and its separately-sessioned child process."""
    permission_errors: list[str] = []
    try:
        signal_tracked_child(entry, signal.SIGKILL)
    except PermissionError as exc:
        permission_errors.append(f"child: {exc}")
    wrapper_pid = int(entry.get("pid", 0))
    if tracked_wrapper_running(entry):
        try:
            os.killpg(wrapper_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError as exc:
            permission_errors.append(f"wrapper: {exc}")
    if permission_errors:
        raise PermissionError("; ".join(permission_errors))
    mark_cancelled_entry(entry, forced=True, returncode=-signal.SIGKILL)


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    temp_path.replace(path)


def normalize_command(command: list[str]) -> list[str]:
    if command and command[0] == "--":
        return command[1:]
    return command


def normalize_section_name(name: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")




def validate_label(label: str) -> None:
    if LABEL_RE.fullmatch(label):
        return
    raise DelegateJobsError(
        "Delegate label must match <nn>-<tool>-<subtask-slug>[-rN] in lowercase kebab-case, "
        f"for example 01-codex-trace-login or 03-claude-review-plan-r1: {label}"
    )


def manifest_path(run_dir: Path) -> Path:
    return run_dir / MANIFEST_NAME


def manifest_lock_path(run_dir: Path) -> Path:
    return run_dir / MANIFEST_LOCK_NAME


@contextmanager
def hold_lock(lock_path: Path, description: str):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock_handle:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        except OSError as exc:
            raise DelegateJobsError(f"Unable to lock {description}: {lock_path.parent}") from exc
        try:
            yield
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def hold_manifest_lock(run_dir: Path):
    with hold_lock(manifest_lock_path(run_dir), f"manifest for run directory {run_dir}"):
        yield


def load_manifest(run_dir: Path) -> dict[str, Any]:
    path = manifest_path(run_dir)
    if not path.exists():
        raise DelegateJobsError(f"Run directory has no manifest: {run_dir}")
    manifest = read_json(path)
    if manifest.get("schema_version") != RUN_SCHEMA_VERSION:
        raise DelegateJobsError(
            f"Unsupported delegate run manifest schema: expected {RUN_SCHEMA_VERSION}, "
            f"got {manifest.get('schema_version')!r}. Start a new .orchestrator run."
        )
    return manifest


def save_manifest(run_dir: Path, manifest: dict[str, Any]) -> None:
    write_json(manifest_path(run_dir), manifest)


def backfill_session_ids(run_dir: Path, entries: list[dict[str, Any]]) -> None:
    """Persist a Codex session id the launch-time capture missed, in place.

    Codex prints its id in a start-up banner, which a cold start on a shared
    filesystem can delay past the launch wait. The banner is this launch's own
    output, so it is the only evidence trusted here: transcript correlation is
    not, because long after launch a later run with the same prompt could be
    the sole match. Call without holding the manifest lock.
    """
    for entry in entries:
        if entry.get("session_id") or entry.get("tool") != "codex" or entry.get("parent_session_id"):
            continue
        try:
            session_id = codex_session_id_from_launch_output(entry)
            # With an id known, the resolver accepts only that id's transcript.
            session_path = resolve_session_path(dict(entry, session_id=session_id)) if session_id else None
        except Exception as exc:
            # Discovery is additive evidence, exactly as at launch: never fatal.
            print(f"WARNING: session capture failed for {entry.get('label')}: {exc}", file=sys.stderr)
            continue
        if not session_id:
            continue
        with hold_manifest_lock(run_dir):
            manifest = load_manifest(run_dir)
            stored = manifest.get("delegates", {}).get(entry.get("label"))
            if stored is None:
                continue
            if not stored.get("session_id"):
                stored["session_id"] = session_id
                if session_path is not None:
                    stored["session_path"] = str(session_path)
                save_manifest(run_dir, manifest)
            # Report what the manifest holds, whoever wrote it.
            entry["session_id"] = stored["session_id"]
            if stored.get("session_path"):
                entry["session_path"] = stored["session_path"]


def ensure_manifest(run_dir: Path) -> dict[str, Any]:
    path = manifest_path(run_dir)
    if path.exists():
        return load_manifest(run_dir)
    manifest = {
        "schema_version": RUN_SCHEMA_VERSION,
        "created_at": iso_now(),
        "run_dir": str(run_dir),
        "delegates": {},
    }
    save_manifest(run_dir, manifest)
    return manifest


def derive_run_dir(root: Path, prefix: str) -> Path:
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
    return root / f"{prefix}-{stamp}-{os.getpid()}"


def delegate_status(entry: dict[str, Any]) -> dict[str, Any]:
    pid = int(entry.get("pid", 0))
    status_file = Path(entry["status_file"])
    outfile = Path(entry["outfile"])
    errfile = Path(entry["errfile"])
    status_payload = read_json(status_file) if status_file.exists() else {}
    status_state = status_payload.get("state")
    if status_state in {"completed", "cancelled", "failed"}:
        running = False
    else:
        running = process_running(pid)
    returncode = status_payload.get("returncode")
    if running:
        state = "running"
    elif status_state == "cancelled":
        state = "cancelled"
    elif returncode not in (None, 0):
        state = "failed"
    elif returncode == 0:
        state = status_state or "completed"
    elif status_state == "running":
        state = "stalled"
    elif not status_payload:
        # Process is dead and the wrapper never wrote a status file (or wrote
        # nothing readable): it died before recording anything, which is a
        # failure to report, not a "finished" completion.
        state = "failed"
    else:
        state = status_state or "finished"
    contract_met = None
    failure_class = None
    if state == "completed":
        output = primary_output_text(entry)
        contract_met = output_contract_met(output, entry)
        if contract_met is False:
            # A clean exit doesn't mean the declared output contract was met.
            state = "incomplete"
            failure_class = harness_failure_class(output)
        elif contract_met is None:
            # With no SECTION: contract to check, a clean exit is still not a
            # success when it reported nothing, or only a harness's own notice
            # that it stopped for a usage limit or a login.
            if not output.strip():
                state = "incomplete"
            else:
                failure_class = harness_failure_class(output)
                if failure_class is not None:
                    state = "failed"
    return {
        "label": entry["label"],
        "pid": pid,
        "tool": entry.get("tool"),
        "state": state,
        "running": running,
        "outfile": str(outfile),
        "outfile_exists": outfile.exists(),
        "outfile_size": outfile.stat().st_size if outfile.exists() else 0,
        "errfile": str(errfile),
        "errfile_exists": errfile.exists(),
        "errfile_size": errfile.stat().st_size if errfile.exists() else 0,
        "returncode": returncode,
        "started_at": entry.get("started_at"),
        "finished_at": status_payload.get("finished_at"),
        "command": entry.get("command", []),
        "session_id": entry.get("session_id"),
        "session_path": entry.get("session_path"),
        "contract_met": contract_met,
        "failure_class": failure_class,
    }


def harness_failure_class(text: str) -> str | None:
    """`limit` or `auth` when `text` reads as a harness's own notice that it
    stopped for a usage limit or a login, else None.

    A heuristic over harness text, not a fact the harness reports: none
    gives a machine-readable cause, and some exit 0 after printing one. Only
    a short output is read this way (`_HARNESS_NOTICE_MAX_CHARS`).
    """
    stripped = text.strip()
    if len(stripped) > _HARNESS_NOTICE_MAX_CHARS:
        return None
    for name, pattern in _HARNESS_FAILURE_PATTERNS:
        if pattern.search(stripped):
            return name
    return None


def find_section_blocks(text: str) -> list[tuple[str, int, int]]:
    matches = list(SECTION_RE.finditer(text))
    blocks: list[tuple[str, int, int]] = []
    for idx, match in enumerate(matches):
        start = match.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        blocks.append((normalize_section_name(match.group(1)), start, end))
    return blocks


def primary_output_text(entry: dict[str, Any]) -> str:
    """The cheap, non-session text a completed delegate's output would live in."""
    outfile = Path(entry["outfile"])
    if outfile.exists():
        text = outfile.read_text(encoding="utf-8", errors="replace")
        if text.strip():
            return text
    errfile = Path(entry["errfile"])
    if errfile.exists():
        return errfile.read_text(encoding="utf-8", errors="replace")
    return ""


def output_contract_met(text: str, entry: dict[str, Any]) -> bool | None:
    """True/False when the request declares a SECTION-based output contract; None when it declares none or can't be read."""
    launch_contract = entry.get("launch_contract")
    request_path = launch_contract.get("request_artifact") if isinstance(launch_contract, dict) else None
    if not request_path:
        return None
    try:
        path = Path(request_path)
        request = read_json(path) if path.exists() else None
    except (OSError, ValueError, TypeError):
        request = None
    if not isinstance(request, dict):
        return None
    if "SECTION:" not in (request.get("expected_output") or ""):
        return None
    return bool(find_section_blocks(text))


def extract_sections(text: str, names: list[str]) -> str:
    wanted = {normalize_section_name(name) for name in names}
    blocks = find_section_blocks(text)
    if not blocks:
        return text
    parts = [text[start:end].rstrip() for name, start, end in blocks if name in wanted]
    return "\n\n".join(part for part in parts if part).strip() or text


def helper_activity(entry: dict[str, Any], now: float) -> dict[str, Any]:
    candidates: list[tuple[float, str, Path]] = []
    for path_key in ("outfile", "errfile"):
        raw_path = entry.get(path_key)
        if not isinstance(raw_path, str) or not raw_path:
            continue
        path = Path(raw_path)
        if not path.exists():
            continue
        candidates.append((path.stat().st_mtime, path_key, path))
    if not candidates:
        return {}
    latest_mtime, source, path = max(candidates, key=lambda candidate: candidate[0])
    return {
        "activity_source": source,
        "last_activity_at": datetime.fromtimestamp(latest_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "last_activity_age_s": max(0, int(now - latest_mtime)),
        "last_activity_path": str(path),
    }


def extract_best_result(entry: dict[str, Any]) -> dict[str, str]:
    status_file = Path(entry["status_file"])
    status_payload = read_json(status_file) if status_file.exists() else {}
    outfile = Path(entry["outfile"])
    if outfile.exists() and outfile.stat().st_size > 0:
        out_text = outfile.read_text(encoding="utf-8", errors="replace")
        # Non-empty stdout that violates a declared contract falls through
        # to the session/errfile fallbacks below instead of short-circuiting here.
        if out_text.strip() and output_contract_met(out_text, entry) is not False:
            if entry.get("tool") == "codex" and status_payload.get("returncode") == 0 and looks_like_codex_exec_transcript(out_text):
                session_path = resolve_session_path(entry)
                if session_path is not None:
                    session_text = extract_session_text("codex", session_path)
                    if session_text:
                        return {
                            "source": "codex_session",
                            "source_path": str(session_path),
                            "text": session_text,
                        }
            return {
                "source": "outfile",
                "source_path": str(outfile),
                "text": out_text,
            }

    if entry.get("tool") in {"claude", "codex"} and status_payload.get("returncode") == 0:
        session_path = resolve_session_path(entry)
        if session_path is not None:
            session_text = extract_session_text(str(entry.get("tool")), session_path)
            if session_text:
                return {
                    "source": f"{entry.get('tool')}_session",
                    "source_path": str(session_path),
                    "text": session_text,
                }

    errfile = Path(entry["errfile"])
    if errfile.exists() and errfile.stat().st_size > 0:
        err_text = errfile.read_text(encoding="utf-8", errors="replace")
        blocks = find_section_blocks(err_text)
        if blocks:
            return {
                "source": "errfile_sections",
                "source_path": str(errfile),
                "text": err_text[blocks[-1][1] :].strip(),
            }
        result_idx = err_text.rfind("RESULT:")
        if result_idx != -1:
            return {
                "source": "errfile_result",
                "source_path": str(errfile),
                "text": err_text[result_idx:].strip(),
            }
        return {
            "source": "errfile",
            "source_path": str(errfile),
            "text": err_text,
        }

    raise DelegateJobsError(f"No output available for delegate {entry['label']}")


def command_init(args: argparse.Namespace) -> int:
    root = default_root()
    if args.root:
        requested_root = Path(args.root).expanduser().resolve()
        if requested_root != root:
            raise DelegateJobsError(
                f"Custom --root is no longer supported. Use {ARTIFACT_ROOT_ENV}={requested_root} "
                "to override the helper-managed artifact root."
            )
    run_dir = derive_run_dir(root, args.prefix)
    run_dir.mkdir(parents=True, exist_ok=False)
    ensure_manifest(run_dir)

    # The `current` pointer is replaced atomically: two `init`s started together would otherwise both
    # unlink it and one would fail creating the link. The last to replace it wins, as before.
    state_dir = default_state_dir()
    pending = state_dir / f".current.{os.getpid()}"
    if pending.is_symlink():
        pending.unlink()
    pending.symlink_to(run_dir.relative_to(state_dir))
    os.replace(pending, state_dir / "current")

    print(run_dir)
    return 0


def command_profiles(args: argparse.Namespace) -> int:
    del args
    profiles = {tool: dict(entry) for tool, entry in DELEGATE_PROFILES.items()}
    try:
        codex_profile = codex_sandbox_profile()
    except DelegateContractError as exc:
        print(json.dumps({"issues": [issue.as_dict() for issue in exc.issues]}, indent=2), file=sys.stderr)
        return 2
    if codex_profile == "sandbox-network":
        profiles["codex"] = {
            "read_only_enforcement": "prompt-enforced-workspace-confined",
            "read_write_enforcement": "mechanical-sandbox-workspace-write",
        }
    elif codex_profile == "outer-sandbox":
        profiles["codex"] = {
            "read_only_enforcement": "prompt-enforced-outer-sandbox",
            "read_write_enforcement": "outer-sandbox",
        }
    print(
        json.dumps(
            {"schema_version": RUN_SCHEMA_VERSION, "codex_sandbox": codex_profile, "profiles": profiles},
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def terminate_unpersisted_wrapper(pid: int, status_file: Path) -> None:
    """Best-effort teardown of a wrapper whose launch could not be persisted.

    Between ``Popen`` and the first durable manifest entry the wrapper owns a
    real process group that no manifest records, so ``cancel`` could never
    reach it. Ownership is proven the same way ``command_cancel`` proves it,
    and every failure here is swallowed: cleanup must never replace the launch
    error the caller is about to see.
    """
    probe = {"pid": pid, "status_file": str(status_file)}
    try:
        signal_tracked_child(probe, signal.SIGTERM)
    except (OSError, ValueError):
        pass
    try:
        if tracked_wrapper_running(probe):
            os.killpg(pid, signal.SIGTERM)
    except (OSError, ValueError):
        pass


def start_tracked_delegate(
    run_dir: Path,
    label: str,
    command: list[str],
    *,
    cwd: Path,
    launch_contract: dict[str, Any] | None = None,
    continuation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Start a validated delegate command and persist its durable evidence."""
    validate_label(label)
    tool_name = infer_tool_name(command)

    with hold_manifest_lock(run_dir):
        manifest = ensure_manifest(run_dir)
        if label in manifest["delegates"]:
            raise DelegateJobsError(f"Delegate label already exists in manifest: {label}")

        started_at = iso_now()
        outfile = run_dir / f"{label}-out.txt"
        errfile = run_dir / f"{label}-err.txt"
        status_file = run_dir / f"{label}-status.json"
        wrapper_cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            "_runner",
            "--label",
            label,
            "--status-file",
            str(status_file),
            "--stdout",
            str(outfile),
            "--stderr",
            str(errfile),
            "--cwd",
            str(cwd),
            "--",
            *command,
        ]
        try:
            process = subprocess.Popen(
                wrapper_cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except OSError as exc:
            if exc.errno != errno.E2BIG:
                raise
            longest = max(len(os.fsencode(part)) for part in command)
            raise DelegateJobsError(
                f"the delegate's prompt is too long for this host's command line, which carries it: {longest} bytes, "
                "where Linux takes 128 KB in one argument and macOS about 1 MB in all. Shorten what the request "
                "inlines, or name repository files in `files` for the delegate to read."
            ) from None
        try:
            initial_session_id = continuation.get("parent_session_id") if continuation else None
            if initial_session_id is None and tool_name in {"claude", "copilot", "opencode"}:
                initial_session_id = configured_session_id(command)

            manifest["delegates"][label] = {
                "label": label,
                "tool": tool_name,
                "pid": process.pid,
                "command": command,
                "outfile": str(outfile),
                "errfile": str(errfile),
                "status_file": str(status_file),
                "started_at": started_at,
                "cwd": str(cwd),
                "session_id": initial_session_id,
            }
            if continuation is not None:
                manifest["delegates"][label].update(
                    {
                        "parent_label": continuation["parent_label"],
                        "parent_session_id": continuation["parent_session_id"],
                        "continuation_index": continuation["continuation_index"],
                    }
                )
                parent_session_path = continuation.get("parent_session_path")
                if parent_session_path:
                    manifest["delegates"][label]["session_path"] = parent_session_path
            if launch_contract is not None:
                manifest["delegates"][label]["launch_contract"] = launch_contract
            save_manifest(run_dir, manifest)
        except BaseException:
            # The wrapper is running but nothing durable records it yet, so no
            # later command could find or stop it. Terminate it, then re-raise
            # the original failure unchanged.
            terminate_unpersisted_wrapper(process.pid, status_file)
            raise

    wait_seconds = 5.0 if tool_name in {"claude", "codex", "copilot", "opencode", "qwen"} else 0.0
    try:
        session_id, session_path = resolve_launch_session(manifest["delegates"][label], wait_seconds=wait_seconds)
    except Exception as exc:
        # Session discovery is additive evidence. A missing, unreadable, or
        # newly changed vendor store must not turn a successfully started
        # delegate into a launch failure. Settable ids remain launch-bound by
        # construction; post-launch ids fail closed to null.
        print(f"WARNING: session capture failed for {label} ({tool_name}): {exc}", file=sys.stderr)
        session_id, session_path = initial_session_id, None
    with hold_manifest_lock(run_dir):
        manifest = ensure_manifest(run_dir)
        delegate_entry = manifest["delegates"].get(label)
        if delegate_entry is not None:
            if delegate_entry.get("session_id") and delegate_entry["session_id"] != session_id:
                # A concurrent backfill already committed the banner id: it wins.
                session_id = delegate_entry["session_id"]
                stored_path = delegate_entry.get("session_path")
                session_path = Path(stored_path) if isinstance(stored_path, str) else None
            delegate_entry["session_id"] = session_id
            if session_path is not None:
                delegate_entry["session_path"] = str(session_path)
            save_manifest(run_dir, manifest)

    result = {
        "label": label,
        "pid": process.pid,
        "outfile": str(outfile),
        "errfile": str(errfile),
        "status_file": str(status_file),
        "run_dir": str(run_dir),
        "cwd": str(cwd),
        "session_id": session_id,
        "session_path": str(session_path) if session_path is not None else None,
    }
    if continuation is not None:
        result.update(
            {
                "parent_label": continuation["parent_label"],
                "parent_session_id": continuation["parent_session_id"],
                "continuation_index": continuation["continuation_index"],
            }
        )
    return result


def _feedback_paths(run_dir: Path, label: str) -> tuple[Path, Path]:
    return run_dir / f"{label}-request-feedback.json", run_dir / f"{label}-request-feedback.md"


def write_contract_feedback(run_dir: Path, label: str, exc: DelegateContractError) -> dict[str, Any]:
    payload = {
        "status": "rejected",
        "label": label,
        "issues": [issue.as_dict() for issue in exc.issues],
        "next_action": "Correct only the listed delegate-request fields, preserve the same slice contract, then run launch again.",
    }
    json_path, markdown_path = _feedback_paths(run_dir, label)
    write_json(json_path, payload)
    lines = [
        "# Delegate Request Rejected",
        "",
        "The delegate was not launched. Fix the request and retry; do not substitute a raw harness command.",
        "",
    ]
    for index, issue in enumerate(exc.issues, start=1):
        lines.extend(
            [
                f"## {index}. {issue.code}: `{issue.field}`",
                "",
                issue.message,
                "",
                f"Correction: {issue.correction}",
                "",
            ]
        )
    markdown_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return payload


def assert_codex_sandbox_usable(contract: dict[str, Any]) -> None:
    """Fail a Codex launch early if this host cannot start Codex's OS sandbox.

    Without this, every command a delegate runs fails inside the sandbox and the
    delegate still exits cleanly with a "blocked" report. It probes from the
    delegate's own directory and rejects only a failure that names the sandbox;
    anything else (missing codex, a Codex whose `sandbox` subcommand differs, a
    configuration error) fails open and the launch reports its own problem.
    """
    if contract["tool"] != "codex" or codex_sandbox_profile() != "mechanical":
        return
    try:
        result = subprocess.run(
            ["codex", "sandbox", "true"],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
            cwd=contract["repo_path"],
        )
    except (OSError, subprocess.TimeoutExpired):
        return
    output = (result.stderr or result.stdout or "").strip()
    if result.returncode == 0 or not re.search(r"bwrap|landlock|seatbelt|namespace failed", output, re.IGNORECASE):
        return
    raise DelegateContractError(
        [
            ContractIssue(
                "codex-sandbox-unavailable",
                "tool",
                f"Codex cannot start its OS sandbox on this host: {output or f'exit {result.returncode}'}",
                "Ask the host's administrator to enable the sandbox's namespaces, or set "
                "ORCHESTRATOR_CODEX_SANDBOX=sandbox-network in this host's shell profile (see "
                "references/codex.md for what that changes), or choose another tool.",
            )
        ]
    )


def resolve_continuation_parent(run_dir: Path, contract: dict[str, Any]) -> dict[str, Any] | None:
    """Validate and return lineage for an explicitly requested continuation."""
    parent_label = contract.get("parent_label")
    if parent_label is None:
        return None

    # validate_contract already rejects a parented label without an -rN suffix
    # (continuation-label-required) and always runs first, so the suffix is a
    # precondition here rather than a second check. Only the lineage comparison
    # below genuinely needs the manifest.
    child_match = CONTINUATION_SUFFIX_RE.search(contract["label"])
    assert child_match is not None, "validate_contract must reject a continuation label without an -rN suffix"
    child_root = contract["label"][: child_match.start()]

    # Give a parent whose session id was missed at launch one more lookup
    # before the checks below require it (backfill takes the lock itself).
    if manifest_path(run_dir).exists():
        known_parent = load_manifest(run_dir).get("delegates", {}).get(parent_label)
        if known_parent is not None:
            backfill_session_ids(run_dir, [known_parent])

    with hold_manifest_lock(run_dir):
        manifest = ensure_manifest(run_dir)
        parent = manifest.get("delegates", {}).get(parent_label)
        if parent is None:
            raise DelegateContractError(
                [
                    ContractIssue(
                        "continuation-parent-not-found",
                        "parent_label",
                        f"continuation parent {parent_label!r} does not exist in managed run {run_dir.name!r}",
                        "Name a prior delegate from this exact run; cross-run continuation is not allowed.",
                    )
                ]
            )

        parent_tool = parent.get("tool")
        if parent_tool != contract["tool"]:
            raise DelegateContractError(
                [
                    ContractIssue(
                        "continuation-tool-mismatch",
                        "parent_label",
                        f"continuation tool {contract['tool']!r} does not match parent tool {parent_tool!r}",
                        "Use the same harness as the parent session.",
                    )
                ]
            )

        try:
            parent_state = delegate_status(parent)["state"]
        except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
            raise DelegateContractError(
                [
                    ContractIssue(
                        "continuation-parent-malformed",
                        "parent_label",
                        f"continuation parent {parent_label!r} has malformed lifecycle metadata: {exc}",
                        "Repair or recreate the managed parent entry before continuing it.",
                    )
                ]
            ) from exc
        if parent_state not in {"completed", "cancelled", "failed", "incomplete"}:
            raise DelegateContractError(
                [
                    ContractIssue(
                        "continuation-parent-not-terminal",
                        "parent_label",
                        f"continuation parent {parent_label!r} is {parent_state!r}, not terminal",
                        "Wait for the parent to complete, fail, or be cancelled before continuing it.",
                    )
                ]
            )

        parent_session_id = parent.get("session_id")
        if not isinstance(parent_session_id, str) or not parent_session_id.strip():
            raise DelegateContractError(
                [
                    ContractIssue(
                        "continuation-session-unavailable",
                        "parent_label",
                        f"continuation parent {parent_label!r} has no captured session id",
                        "Use a parent with a launch-bound captured session id; never resume a global last session.",
                    )
                ]
            )
        # OpenCode's id is reserved at launch and `--session` creates a session
        # it does not find, so a parent stopped before OpenCode stored its
        # prompt would "continue" without that prompt's skills — as a fresh
        # session, or after only another launch's prompt in the same session.
        parent_command = parent.get("command")
        parent_prompt = parent_command[2] if isinstance(parent_command, list) and len(parent_command) > 2 else None
        if parent.get("tool") == "opencode" and not opencode_prompt_stored(parent_session_id.strip(), parent_prompt):
            raise DelegateContractError(
                [
                    ContractIssue(
                        "continuation-session-unavailable",
                        "parent_label",
                        f"OpenCode never stored continuation parent {parent_label!r}'s prompt",
                        "Launch a fresh delegate instead of a continuation.",
                    )
                ]
            )

        parent_match = CONTINUATION_SUFFIX_RE.search(parent_label)
        continuation_index = int(child_match.group(1))
        parent_root = parent_label[: parent_match.start()] if parent_match is not None else parent_label
        parent_index = int(parent_match.group(1)) if parent_match is not None else 0
        if child_root != parent_root:
            raise DelegateContractError(
                [
                    ContractIssue(
                        "continuation-lineage-mismatch",
                        "label",
                        f"continuation label {contract['label']!r} does not extend parent lineage {parent_label!r}",
                        f"Use a label beginning {parent_root!r} with an -rN suffix.",
                    )
                ]
            )
        if continuation_index <= parent_index:
            raise DelegateContractError(
                [
                    ContractIssue(
                        "continuation-lineage-order",
                        "label",
                        f"continuation suffix r{continuation_index} does not advance parent {parent_label!r}",
                        "Use an -rN suffix whose number is greater than the parent's continuation suffix.",
                    )
                ]
            )

        parent_contract = parent.get("launch_contract")
        parent_skills = parent_contract.get("required_skills") if isinstance(parent_contract, dict) else None
        return {
            "parent_label": parent_label,
            "parent_session_id": parent_session_id.strip(),
            # None when the parent recorded no skills (legacy entry): the caller then embeds.
            "parent_required_skills": parent_skills if isinstance(parent_skills, list) else None,
            "parent_session_path": parent.get("session_path") if isinstance(parent.get("session_path"), str) else None,
            "continuation_index": continuation_index,
        }


def command_launch(args: argparse.Namespace) -> int:
    run_dir = ensure_managed_run_dir(resolve_run_dir(args.run_dir))
    run_dir.mkdir(parents=True, exist_ok=True)
    request_path = Path(args.request).expanduser().resolve()
    policy_path = Path(args.policy).expanduser().resolve()
    label = "delegate-request"
    try:
        policy = load_json_object(policy_path, "policy")
        request = load_json_object(request_path, "request")
        if isinstance(request.get("label"), str) and LABEL_RE.fullmatch(request["label"].strip()):
            label = request["label"].strip()
        contract = validate_contract(policy, request, run_dir)
        label = contract["label"]
        assert_codex_sandbox_usable(contract)
        continuation = resolve_continuation_parent(run_dir, contract)
        # A resumed session already holds the parent's skill bundle; re-embed only when the skills differ.
        embed_skills = continuation is None or continuation["parent_required_skills"] != contract["required_skills"]
        prompt = render_delegate_prompt(contract, embed_skills=embed_skills)
        command = compose_delegate_command(
            contract,
            prompt,
            resume_session_id=continuation["parent_session_id"] if continuation else None,
        )
    except DelegateContractError as exc:
        payload = write_contract_feedback(run_dir, label, exc)
        print(json.dumps(payload, indent=2, sort_keys=True), file=sys.stderr)
        return 2

    contract_artifact = {
        "schema_version": RUN_SCHEMA_VERSION,
        "status": "pass",
        "policy_path": str(policy_path),
        "policy_sha256": sha256_path(policy_path),
        "request_path": str(request_path),
        "request_sha256": sha256_path(request_path),
        "slice_id": contract["slice_id"],
        "plan_sha256": contract["plan_sha256"],
        **({"plan_path": contract["plan_path"]} if "plan_path" in contract else {}),
        "tool": contract["tool"],
        "model": contract["model"],
        "effort": contract["effort"],
        "access": contract["access"],
        # Preserve the validated semantic purpose of the launch. PM uses this
        # to distinguish independent drift-audit evidence from code-review
        # evidence instead of accepting any successful delegate process as proof
        # that both gates were delegated, and to see exactly what surface a
        # read-write delegate was authorized to touch.
        "required_skills": list(contract["required_skills"]),
        "skills_embedded": embed_skills and bool(contract["required_skills"]),
        "authorized_surface": list(contract["authorized_surface"]),
        "non_goals": list(contract["non_goals"]),
        "repo_path": contract["repo_path"],
        "cwd": contract["repo_path"],
        # The sandbox profile this Codex delegate actually ran under, so its
        # access boundary is evidence rather than an assumption.
        **({"codex_sandbox": codex_sandbox_profile()} if contract["tool"] == "codex" else {}),
    }
    if continuation is not None:
        contract_artifact.update(
            {
                "parent_label": continuation["parent_label"],
                "parent_session_id": continuation["parent_session_id"],
                "continuation_index": continuation["continuation_index"],
            }
        )
    request_copy = run_dir / f"{label}-request.json"
    policy_copy = run_dir / f"{label}-policy.json"
    prompt_path = run_dir / f"{label}-prompt.md"
    launch_path = run_dir / f"{label}-launch.json"
    write_json(request_copy, request)
    write_json(policy_copy, policy)
    prompt_path.write_text(prompt, encoding="utf-8")
    write_json(launch_path, {**contract_artifact, "resolved_command": command})
    launch_contract = {
        **contract_artifact,
        "policy_artifact": str(policy_copy),
        "request_artifact": str(request_copy),
        "prompt_artifact": str(prompt_path),
        "launch_artifact": str(launch_path),
    }
    result = start_tracked_delegate(
        run_dir,
        label,
        command,
        cwd=Path(contract["repo_path"]),
        launch_contract=launch_contract,
        continuation=continuation,
    )
    print(json.dumps({**result, "launch_contract": launch_contract}, indent=2, sort_keys=True))
    return 0


def iter_selected_delegates(manifest: dict[str, Any], label: str | None) -> list[dict[str, Any]]:
    delegates = manifest.get("delegates", {})
    if label is None:
        return [delegates[key] for key in sorted(delegates)]
    if label not in delegates:
        raise DelegateJobsError(f"Unknown delegate label: {label}")
    return [delegates[label]]


def command_status(args: argparse.Namespace) -> int:
    run_dir = resolve_run_dir(args.run_dir)
    manifest = load_manifest(run_dir)
    entries = iter_selected_delegates(manifest, args.label)
    backfill_session_ids(run_dir, entries)
    statuses = [delegate_status(entry) for entry in entries]
    if args.json:
        print(json.dumps(statuses, indent=2, sort_keys=True))
        return 0
    for status in statuses:
        suffix = ""
        if status["returncode"] is not None:
            suffix = f" returncode={status['returncode']}"
        print(
            f"{status['label']}: state={status['state']} pid={status['pid']} "
            f"session_id={status['session_id'] or 'unavailable'} "
            f"out={status['outfile_size']}B err={status['errfile_size']}B{suffix}"
        )
    return 0


def command_activity(args: argparse.Namespace) -> int:
    run_dir = resolve_run_dir(args.run_dir)
    manifest = load_manifest(run_dir)
    entries = iter_selected_delegates(manifest, args.label)
    backfill_session_ids(run_dir, entries)
    now = time.time()
    activity_rows: list[dict[str, Any]] = []

    for entry in entries:
        status = delegate_status(entry)
        payload = {
            "label": status["label"],
            "state": status["state"],
            "running": status["running"],
            "tool": status["tool"],
            "session_id": status["session_id"],
            "outfile_size": status["outfile_size"],
            "errfile_size": status["errfile_size"],
        }

        session_path = resolve_session_path(entry)
        session_payload = (
            session_activity(
                str(entry.get("tool")),
                session_path,
                session_id=entry.get("session_id") if isinstance(entry.get("session_id"), str) else None,
            )
            if session_path is not None
            else {}
        )
        activity_payload = session_payload or helper_activity(entry, now)
        payload.update(activity_payload)
        if not session_payload:
            payload["session_path"] = None
        payload["healthy"] = (
            status["running"]
            and activity_payload.get("last_activity_age_s", args.max_idle + 1) <= args.max_idle
        )

        activity_rows.append(payload)

    if args.json:
        print(json.dumps(activity_rows, indent=2, sort_keys=True))
        return 0

    for payload in activity_rows:
        line = (
            f"{payload['label']}: state={payload['state']} healthy={'yes' if payload.get('healthy') else 'no'} "
            f"session_id={payload['session_id'] or 'unavailable'} "
            f"out={payload['outfile_size']}B err={payload['errfile_size']}B"
        )
        if payload.get("tool") in {"claude", "codex"} and payload.get("session_mtime_age_s") is not None:
            line += f" session_age={payload['session_mtime_age_s']}s"
        elif payload.get("last_activity_age_s") is not None:
            line += f" last_activity_age={payload['last_activity_age_s']}s"
        print(line)
        if payload.get("last_assistant_type"):
            detail = payload.get("last_assistant_detail")
            suffix = f":{detail}" if detail else ""
            print(f"  last_assistant={payload['last_assistant_type']}{suffix} at {payload['last_assistant_at']}")
        elif payload.get("last_event_type"):
            detail = payload.get("last_event_detail")
            suffix = f":{detail}" if detail else ""
            print(f"  last_event={payload['last_event_type']}{suffix} at {payload['last_event_at']}")
        elif payload.get("last_activity_at"):
            print(f"  last_activity_at={payload['last_activity_at']}")
        if payload.get("last_activity_path"):
            print(f"  helper_activity={payload['last_activity_path']}")
        if payload.get("session_path"):
            print(f"  session={payload['session_path']}")
    return 0


def command_wait(args: argparse.Namespace) -> int:
    run_dir = resolve_run_dir(args.run_dir)
    deadline = None if args.timeout is None else time.time() + args.timeout
    while True:
        manifest = load_manifest(run_dir)
        entries = iter_selected_delegates(manifest, args.label)
        statuses = [delegate_status(entry) for entry in entries]
        if not any(status["running"] for status in statuses):
            backfill_session_ids(run_dir, entries)
            statuses = [delegate_status(entry) for entry in entries]
            # A nonzero returncode is the usual failure signature, but a
            # wrapper that died before writing any status file has
            # returncode=None too (see delegate_status) - catch that via the
            # "failed" state so wait doesn't exit 0 for a dead-on-arrival job.
            # "incomplete" is a clean exit (returncode=0) whose output never
            # satisfied its declared SECTION: contract, or that declared none
            # and reported nothing - also not a success.
            failed = [
                status
                for status in statuses
                if status["returncode"] not in (None, 0) or status["state"] in {"failed", "incomplete"}
            ]
            if args.json:
                print(json.dumps(statuses, indent=2, sort_keys=True))
            else:
                for status in statuses:
                    print(f"{status['label']}: state={status['state']} returncode={status['returncode']}")
            return 1 if failed else 0
        if deadline is not None and time.time() >= deadline:
            if args.json:
                print(json.dumps(statuses, indent=2, sort_keys=True))
            else:
                for status in statuses:
                    print(f"{status['label']}: state={status['state']} pid={status['pid']}")
            return 1
        time.sleep(args.interval)


def command_extract(args: argparse.Namespace) -> int:
    manifest = load_manifest(resolve_run_dir(args.run_dir))
    entry = iter_selected_delegates(manifest, args.label)[0]
    result = extract_best_result(entry)
    text = result["text"]
    if args.sections:
        section_names = [part.strip() for part in args.sections.split(",") if part.strip()]
        if section_names:
            text = extract_sections(text, section_names)
    if args.json:
        print(
            json.dumps(
                {
                    "label": entry["label"],
                    "source": result["source"],
                    "source_path": result["source_path"],
                    "text": text.rstrip(),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(text.rstrip())
    return 0


def _raise_cancel_errors(errors: dict[str, str]) -> None:
    if errors:
        details = "; ".join(f"{label}: {detail}" for label, detail in sorted(errors.items()))
        raise DelegateJobsError(f"Unable to cancel every selected delegate: {details}")


def command_cancel(args: argparse.Namespace) -> int:
    run_dir = resolve_run_dir(args.run_dir)
    manifest = load_manifest(run_dir)
    entries = iter_selected_delegates(manifest, args.label)
    # A delegate launched into this run directory from here on is not this cancel's.
    selected = {str(entry["label"]) for entry in entries}

    requested_labels: set[str] = set()
    signal_errors: dict[str, str] = {}
    # Noted before any signal, while the leader can still be identified: a
    # member that ignores SIGTERM outlives it.
    groups: dict[str, tuple[int, str]] = {}
    for entry in entries:
        label = str(entry["label"])
        wrapper_running = tracked_wrapper_running(entry)
        child_running = tracked_child_running(entry)
        if wrapper_running or child_running:
            requested_labels.add(label)
        # Before the wrapper is signalled: it forwards SIGTERM to the child.
        group = tracked_child_group(entry) if child_running else None
        if group is not None:
            groups[label] = group
        if wrapper_running:
            try:
                os.kill(int(entry["pid"]), signal.SIGTERM)
            except PermissionError as exc:
                signal_errors[label] = f"wrapper SIGTERM denied: {exc}"
        if child_running:
            try:
                signal_tracked_child(entry, signal.SIGTERM)
            except PermissionError as exc:
                signal_errors[label] = f"child SIGTERM denied: {exc}"

    if not requested_labels:
        return 0

    deadline = time.time() + args.timeout
    while time.time() < deadline:
        manifest = load_manifest(run_dir)
        current_entries = [e for e in iter_selected_delegates(manifest, args.label) if str(e["label"]) in selected]
        if not any(tracked_wrapper_running(entry) or tracked_child_running(entry) for entry in current_entries):
            # A denied individual signal is not terminal if another owned
            # process completed cleanup and every tracked identity is gone.
            signal_errors.clear()
            signal_errors.update(kill_leftover_groups(groups))
            for entry in current_entries:
                if str(entry["label"]) in requested_labels and str(entry["label"]) not in signal_errors:
                    status_path = Path(str(entry["status_file"]))
                    status = read_json(status_path) if status_path.is_file() else {}
                    if status.get("state") not in {"completed", "cancelled", "failed"}:
                        mark_cancelled_entry(entry, forced=False, returncode=-signal.SIGTERM)
            statuses = [delegate_status(entry) for entry in current_entries]
            if args.json:
                print(json.dumps(statuses, indent=2, sort_keys=True))
            else:
                for status in statuses:
                    print(f"{status['label']}: state={status['state']} returncode={status['returncode']}")
            _raise_cancel_errors(signal_errors)
            return 0
        time.sleep(args.interval)

    manifest = load_manifest(run_dir)
    remaining = [e for e in iter_selected_delegates(manifest, args.label) if str(e["label"]) in selected]
    for entry in remaining:
        if tracked_wrapper_running(entry) or tracked_child_running(entry):
            label = str(entry["label"])
            try:
                force_cancel_entry(entry)
                signal_errors.pop(label, None)
            except PermissionError as exc:
                signal_errors[label] = f"SIGKILL denied: {exc}"
    signal_errors.update(kill_leftover_groups(groups))
    statuses = [delegate_status(entry) for entry in remaining]
    if args.json:
        print(json.dumps(statuses, indent=2, sort_keys=True))
    else:
        for status in statuses:
            print(f"{status['label']}: state={status['state']} pid={status['pid']}")
    _raise_cancel_errors(signal_errors)
    return 0 if not any(status["running"] for status in statuses) else 1


def complete_claude_output(command: list[str], stdout_path: Path) -> None:
    """Put back the beginning of an answer that `claude -p` printed only the end of.

    Best effort: whatever goes wrong, the output stays as it was printed, and
    the runner goes on to record the run's final status.
    """
    session = option_values(command, {"--resume"})
    try:
        path = resolve_claude_session_path({"command": command, "session_id": session[-1] if session else None})
        whole = whole_claude_answer(path, stdout_path.read_text(encoding="utf-8", errors="replace")) if path else None
        if whole is not None:
            completed = stdout_path.with_name(stdout_path.name + ".whole")
            completed.write_bytes((whole.rstrip() + "\n").encode("utf-8"))
            completed.replace(stdout_path)
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):  # no transcript, or a malformed one
        return


def command_runner(args: argparse.Namespace) -> int:
    command = normalize_command(args.command)
    if not command:
        raise DelegateJobsError("Runner requires a delegate command.")

    status_file = Path(args.status_file)
    stdout_path = Path(args.stdout)
    stderr_path = Path(args.stderr)
    status_file.parent.mkdir(parents=True, exist_ok=True)
    stdout_path.parent.mkdir(parents=True, exist_ok=True)
    stderr_path.parent.mkdir(parents=True, exist_ok=True)

    child: subprocess.Popen[bytes] | None = None
    cancel_requested = False

    def request_cancel(signum: int, frame: Any) -> None:
        del signum, frame
        nonlocal cancel_requested
        cancel_requested = True
        if child is None or child.poll() is not None:
            return
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            child.terminate()

    signal.signal(signal.SIGTERM, request_cancel)
    signal.signal(signal.SIGINT, request_cancel)

    with stdout_path.open("wb") as stdout_handle, stderr_path.open("wb") as stderr_handle:
        child = subprocess.Popen(
            command,
            cwd=args.cwd,
            # A launcher running inside an OpenCode seat carries that seat's
            # model pin (OPENCODE_CONFIG_CONTENT); a delegate's model is its
            # request's, never the launcher's.
            env={name: value for name, value in os.environ.items() if name != "OPENCODE_CONFIG_CONTENT"},
            stdin=subprocess.DEVNULL,
            stdout=stdout_handle,
            stderr=stderr_handle,
            close_fds=True,
            start_new_session=True,
        )
        write_json(
            status_file,
            {
                "label": args.label,
                "state": "running",
                "started_at": iso_now(),
                "child_pid": child.pid,
                "child_identity": process_identity(child.pid),
                "cwd": str(Path(args.cwd).resolve()),
            },
        )
        returncode = child.wait()
    if returncode == 0 and infer_tool_name(command) == "claude":
        complete_claude_output(command, stdout_path)
    child_identity = read_json(status_file).get("child_identity")
    final_state = "cancelled" if cancel_requested else ("completed" if returncode == 0 else "failed")
    write_json(
        status_file,
        {
            "label": args.label,
            "state": final_state,
            "started_at": read_json(status_file).get("started_at"),
            "finished_at": iso_now(),
            "child_pid": child.pid,
            "child_identity": child_identity,
            "cancel_requested": cancel_requested,
            "returncode": returncode,
            "cwd": str(Path(args.cwd).resolve()),
        },
    )
    return returncode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="delegate_jobs.py")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser(
        "init",
        help=(
            "Create a unique run directory under the helper-managed artifact root "
            f"(override with {ARTIFACT_ROOT_ENV})."
        ),
    )
    init_parser.add_argument("--root", help=argparse.SUPPRESS)
    init_parser.add_argument("--prefix", default="run")
    init_parser.set_defaults(func=command_init)

    profiles_parser = subparsers.add_parser(
        "profiles", help="Show delegate harness command mechanics and factual read-only/read-write enforcement."
    )
    profiles_parser.set_defaults(func=command_profiles)

    launch_parser = subparsers.add_parser(
        "launch",
        help="Validate a semantic delegate request against policy, compose the harness command, and start one tracked delegate.",
    )
    launch_parser.add_argument(
        "--run-dir",
        required=True,
        help=(
            "Per-run directory created by `init`; must live under the helper-managed "
            f"artifact root (override with {ARTIFACT_ROOT_ENV})."
        ),
    )
    launch_parser.add_argument("--policy", required=True, help="PM/Developer delegate-policy.json path.")
    launch_parser.add_argument("--request", required=True, help="Semantic delegate-request.json path.")
    launch_parser.set_defaults(func=command_launch)

    status_parser = subparsers.add_parser("status", help="Show delegate status.")
    status_parser.add_argument("--run-dir", required=True)
    status_parser.add_argument("--label")
    status_parser.add_argument("--json", action="store_true")
    status_parser.set_defaults(func=command_status)

    activity_parser = subparsers.add_parser("activity", help="Show lightweight delegate activity signals.")
    activity_parser.add_argument("--run-dir", required=True)
    activity_parser.add_argument("--label")
    activity_parser.add_argument("--max-idle", type=int, default=900)
    activity_parser.add_argument("--json", action="store_true")
    activity_parser.set_defaults(func=command_activity)

    wait_parser = subparsers.add_parser("wait", help="Wait for delegates to finish.")
    wait_parser.add_argument("--run-dir", required=True)
    wait_parser.add_argument("--label")
    wait_parser.add_argument("--timeout", type=float)
    wait_parser.add_argument("--interval", type=float, default=2.0)
    wait_parser.add_argument("--json", action="store_true")
    wait_parser.set_defaults(func=command_wait)

    extract_parser = subparsers.add_parser("extract", help="Read the best available delegate output.")
    extract_parser.add_argument("--run-dir", required=True)
    extract_parser.add_argument("--label", required=True)
    extract_parser.add_argument(
        "--sections",
        help="Comma-separated section names to extract from matching SECTION header lines. If omitted, print the whole final outfile.",
    )
    extract_parser.add_argument("--json", action="store_true", help="Print the extracted text plus its source metadata as JSON.")
    extract_parser.set_defaults(func=command_extract)

    cancel_parser = subparsers.add_parser("cancel", help="Ask tracked delegates to stop and wait for status to settle.")
    cancel_parser.add_argument("--run-dir", required=True)
    cancel_parser.add_argument("--label")
    cancel_parser.add_argument("--timeout", type=float, default=10.0)
    cancel_parser.add_argument("--interval", type=float, default=0.5)
    cancel_parser.add_argument("--json", action="store_true")
    cancel_parser.set_defaults(func=command_cancel)

    runner_parser = subparsers.add_parser("_runner", help=argparse.SUPPRESS)
    runner_parser.add_argument("--label", required=True)
    runner_parser.add_argument("--status-file", required=True)
    runner_parser.add_argument("--stdout", required=True)
    runner_parser.add_argument("--stderr", required=True)
    runner_parser.add_argument("--cwd", required=True)
    runner_parser.add_argument("command", nargs=argparse.REMAINDER)
    runner_parser.set_defaults(func=command_runner)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130
    except DelegateJobsError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
