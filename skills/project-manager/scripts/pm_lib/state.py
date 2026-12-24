"""Lite-1 single-copy authenticated state.

Authoritative state lives at ``<worktree_git_dir>/pm/<run-id>/`` — outside
the worktree, so a Developer session editing tracked files cannot touch it
directly. A run capability token (minted once at creation, never written to
disk in the clear) authenticates every mutating write with an HMAC; a read
that supplies the token verifies that HMAC first and treats any failure as
an integrity stop (``IntegrityError``), never as a retryable condition.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from . import IntegrityError, PmError
from .git_ops import git_common_dir_name, worktree_git_dir
from .plan import format_grant

SCHEMA = "lite-2"
RUN_STATUSES = {"active", "needs-human", "complete", "stopped"}
SLICE_STATUSES = {"accepted", "attested", "stopped"}
# The `data.by` of the `stop` event `stop-child` appends to a child's `events.jsonl` when
# it ends a run the child never stopped (it holds no token, so it cannot sign `run.json`).
STOPPED_BY_STOP_CHILD = "stop-child"
RISK_LEVELS = {"standard", "elevated"}

_LOCK_TIMEOUT_SECONDS = 5.0
_LOCK_POLL_SECONDS = 0.05


def utc_now_iso() -> str:
    """The single UTC timestamp format every PM record uses."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def state_root(repo: Path) -> Path:
    return worktree_git_dir(repo) / "pm"


RUN_ID_NONCE_BYTES = 3


def new_run_id(existing: Iterable[str] | None = None) -> str:
    """`<UTC timestamp>-<random nonce>` run id; on collision against
    `existing`, append -2, -3, ...

    The nonce is what makes the id unique, and it is not optional. The
    timestamp alone has one-second resolution, and the `existing` check can
    only see run directories under ONE state root — while every linked
    worktree deliberately gets its own root. Two runs started in the same
    second in two worktrees (or two repositories) therefore could not see
    each other, and produced the same id and, through
    `sessions.session_name`, the same tmux session name on a server that is
    global to the machine — so one run could observe, steer, or kill the
    other's Developer session. A PID would not fix this: PIDs are reused,
    and a tmux session outlives the controller process that created it.

    With no `existing` set given, collision checking is the caller's
    responsibility (create_run performs it against the run directories
    already present under state_root).
    """
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = f"{stamp}-{secrets.token_hex(RUN_ID_NONCE_BYTES)}"
    if not existing:
        return base
    taken = set(existing)
    if base not in taken:
        return base
    suffix = 2
    while f"{base}-{suffix}" in taken:
        suffix += 1
    return f"{base}-{suffix}"


def mint_token() -> str:
    return secrets.token_hex(32)


def token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextmanager
def _advisory_lock(lock_path: Path) -> Iterator[None]:
    """Non-blocking advisory lock with bounded retry.

    A stale lock is reported, never stolen or deleted — the caller decides
    whether to wait longer or investigate the process holding it.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "a+")
    try:
        deadline = time.monotonic() + _LOCK_TIMEOUT_SECONDS
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise PmError(
                        f"could not acquire the PM state lock at {lock_path} within "
                        f"{_LOCK_TIMEOUT_SECONDS:.0f}s; another PM process may be holding it — "
                        "do not delete the lock file"
                    ) from None
                time.sleep(_LOCK_POLL_SECONDS)
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


# The OLD value `ledger tag --model-tag untagged=NEW` uses to select identities
# with no model tag; reserved so a supplied tag can never be mistaken for the
# absence of one.
UNTAGGED = "untagged"


def tag_value(raw: str | None, *, flag: str) -> str | None:
    """A model or run tag as given to `flag`, stripped; None when the flag is absent.

    A tag is a one-line label the ledger groups and filters by, so an empty,
    whitespace-only or multi-line value is refused rather than stored, as is
    the reserved `UNTAGGED` label (`ledger tag` uses it to select an absent
    tag) and a value containing `=` (the rename separator of `ledger tag`).
    """
    if raw is None:
        return None
    tag = raw.strip()
    if not tag or "\n" in tag or "\r" in tag:
        raise PmError(f"{flag} must be one non-blank line of text (got {raw!r})")
    if tag == UNTAGGED:
        raise PmError(f"{flag} cannot be {UNTAGGED!r}: `ledger tag` uses it to select an absent tag")
    if "=" in tag:
        raise PmError(f"{flag} cannot contain '=': it separates OLD=NEW in `ledger tag`")
    return tag


def _validate_shape(state: dict[str, Any]) -> None:
    """Validate only the fields PM reads; unknown extra fields are tolerated untouched."""
    schema = state.get("schema")
    if schema != SCHEMA:
        raise PmError(
            f"run state schema {schema!r} is not supported by this toolkit version "
            f"(expected {SCHEMA!r}); this toolkit does not migrate state — use a matching toolkit version"
        )
    status = state.get("status")
    if status not in RUN_STATUSES:
        raise PmError(f"run state has an invalid status: {status!r}")
    plan = state.get("plan")
    if not isinstance(plan, dict) or not plan.get("sha256"):
        raise PmError("run state is missing plan.sha256")
    # Protected paths are an authorization field, so a malformed list fails
    # closed here; `"protected_paths" in policy` (not `.get(...) is not None`)
    # so a JSON `null` is refused too, as for `grants` below. A policy without
    # the key (a run from before protected paths existed) enforces nothing.
    policy = state.get("policy")
    if isinstance(policy, dict) and "protected_paths" in policy:
        protected = policy["protected_paths"]
        if not isinstance(protected, list):
            raise PmError("run state policy has a non-list 'protected_paths' field")
        for item in protected:
            if not isinstance(item, str) or not item.strip():
                raise PmError(
                    f"run state policy has a protected path that is not a non-empty string: {item!r}; "
                    "protected paths restrict writes, so a malformed one fails closed"
                )
    slices = state.get("slices")
    if not isinstance(slices, list):
        raise PmError("run state 'slices' field must be a list")
    for entry in slices:
        if not isinstance(entry, dict) or not entry.get("id"):
            raise PmError("run state has a slice entry without an id")
        entry_status = entry.get("status")
        if entry_status is not None and entry_status not in SLICE_STATUSES:
            raise PmError(f"run state slice {entry.get('id')!r} has an invalid status: {entry_status!r}")
        for field in ("risk", "plan_risk"):
            value = entry.get(field)
            if value is not None and value not in RISK_LEVELS:
                raise PmError(f"run state slice {entry.get('id')!r} has an invalid {field}: {value!r}")
        # `"grants" in entry` (not `entry.get("grants") is not None`): a JSON
        # `null` passes the latter unnoticed, and `grant`'s own
        # `entry.setdefault("grants", [])` then finds the key already present
        # (as None) and returns it unchanged — an authorization field must
        # fail closed here, not surface as an AttributeError on `.append`.
        if "grants" in entry and not isinstance(entry["grants"], list):
            raise PmError(f"run state slice {entry.get('id')!r} has a non-list 'grants' field")
        if "review_judgments" in entry and not isinstance(entry["review_judgments"], list):
            raise PmError(f"run state slice {entry.get('id')!r} has a non-list 'review_judgments' field")
        if "developer_judgments" in entry and not isinstance(entry["developer_judgments"], list):
            raise PmError(f"run state slice {entry.get('id')!r} has a non-list 'developer_judgments' field")
        for grant in entry.get("grants") or []:
            if not isinstance(grant, dict) or not str(grant.get("path") or "").strip():
                raise PmError(
                    f"run state slice {entry.get('id')!r} has a surface grant without a path; "
                    "grants authorize writes, so a malformed one fails closed"
                )


def create_run(
    repo: Path,
    *,
    plan_path: Path,
    plan_sha256: str,
    slice_count: int,
    branch: str,
    harness: dict[str, Any],
    reviewer: dict[str, Any],
    policy: dict[str, Any],
    slices: list[dict[str, Any]],
    run_id: str | None = None,
    run_tag: str | None = None,
    pm_model: str | None = None,
) -> tuple[dict[str, Any], str, Path]:
    """Mint a token, build the lite-2 state dict, create the run dir, write it.

    `slices` is the pre-built slice-entry list; the caller derives each
    entry's status (None for pending, "attested" for operator-attested prior
    completion) and risk fields from the parsed plan.
    """
    root = state_root(repo)
    if run_id is None:
        existing = {child.name for child in root.iterdir() if child.is_dir()} if root.exists() else set()
        run_id = new_run_id(existing)
    run_dir = root / run_id
    if run_dir.exists():
        raise PmError(f"PM run directory already exists: {run_dir}")

    token = mint_token()
    now = utc_now_iso()
    state: dict[str, Any] = {
        "schema": SCHEMA,
        "run_id": run_id,
        "created_at": now,
        "updated_at": now,
        "status": "active",
        "repo": str(repo),
        "repo_name": git_common_dir_name(repo),
        "branch": branch,
        "run_tag": run_tag,
        "pm_model": pm_model,
        "plan": {"path": str(plan_path), "sha256": plan_sha256, "slice_count": slice_count},
        "harness": harness,
        "reviewer": reviewer,
        "policy": policy,
        "auth": {"token_sha256": token_sha256(token)},
        "current_slice": None,
        "slices": slices,
        "approvals": {},
        "stop_reason": None,
        # Optional, added by `init --sandbox` (Mode B) and absent otherwise:
        # "sandbox": {"policy", "policy_sha256", "socket": "pm-run-<run id>",
        # "control_dir": "<common git dir>/pm-sandbox/<socket>"}.
    }
    _validate_shape(state)

    run_dir.mkdir(parents=True, exist_ok=False)
    try:
        save_state(run_dir, state, token)
        (run_dir / "events.jsonl").touch(exist_ok=True)
        set_current(repo, run_id)
    except BaseException:
        # Creation is not atomic across multiple files; a failure partway
        # through should not leave a half-initialized run masquerading as
        # a real one on disk. Best-effort cleanup, not a hard guarantee.
        for child in sorted(run_dir.glob("*"), reverse=True):
            try:
                child.unlink()
            except OSError:
                pass
        try:
            run_dir.rmdir()
        except OSError:
            pass
        raise
    return state, token, run_dir


def save_state(run_dir: Path, state: dict[str, Any], token: str) -> None:
    """Verify the token, bump updated_at, write run.json and its MAC atomically."""
    payload = _state_payload(state, token)
    with _advisory_lock(run_dir / ".lock"):
        _write_state_payload(run_dir, payload, token)


def _state_payload(state: dict[str, Any], token: str) -> bytes:
    if token_sha256(token) != state.get("auth", {}).get("token_sha256"):
        raise PmError("run capability token does not match this run's state")
    state = dict(state)
    state["updated_at"] = utc_now_iso()
    _validate_shape(state)
    return (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _write_state_payload(run_dir: Path, payload: bytes, token: str) -> None:
    _atomic_write_bytes(run_dir / "run.json", payload)
    mac = hmac.new(token.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    _atomic_write_bytes(run_dir / "run.json.mac", (mac + "\n").encode("utf-8"))


@contextmanager
def locked_update(run_dir: Path, token: str) -> Iterator[dict[str, Any]]:
    """Yield verified state under its lock, then save the mutation."""
    with _advisory_lock(run_dir / ".lock"):
        try:
            state = _load_state_unlocked(run_dir, token)
        except IntegrityError as exc:
            # append_event would reacquire this non-reentrant lock.
            try:
                _append_event_unlocked(run_dir, "stop", note=f"state integrity check failed: {exc}")
            except OSError:
                pass  # never mask the integrity failure with an I/O error
            raise
        yield state
        _write_state_payload(run_dir, _state_payload(state, token), token)


def load_state(run_dir: Path, token: str | None = None) -> dict[str, Any]:
    """Load run.json, optionally MAC-verified.

    Without a token, only shape validation runs (read-only commands).
    With a token: the token is checked against `auth.token_sha256` first —
    a wrong token is a plain PmError, distinct from a tampered/unverifiable
    state, which is an IntegrityError. Only once the token is confirmed
    correct is the MAC checked against the actual file bytes; a mismatch
    there (or a missing MAC file) means the state itself was written or
    edited by something that didn't hold the token, i.e. tampered.
    Callers that mutate state MUST pass the token.
    """
    # Checked before locking: _advisory_lock creates run_dir and .lock, which
    # would make a later create_run for this id refuse an existing directory.
    run_json = run_dir / "run.json"
    if not run_json.exists():
        raise PmError(f"run state not found: {run_json}")
    if token is None:
        return _load_state_unlocked(run_dir, token)
    # Verified reads take the same advisory lock the writer holds:
    # save_state replaces run.json and its MAC as two files, so an
    # unlocked reader could pair new JSON with the old MAC and report a
    # false — and terminal — integrity breach.
    with _advisory_lock(run_dir / ".lock"):
        return _load_state_unlocked(run_dir, token)


def _load_state_unlocked(run_dir: Path, token: str | None) -> dict[str, Any]:
    """Load and validate state without acquiring the state lock."""
    run_json = run_dir / "run.json"
    if not run_json.exists():
        raise PmError(f"run state not found: {run_json}")

    payload = run_json.read_bytes()
    recorded_mac = None
    if token is not None:
        mac_path = run_dir / "run.json.mac"
        recorded_mac = mac_path.read_text(encoding="utf-8").strip() if mac_path.exists() else None

    try:
        state = json.loads(payload.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise PmError(f"run state is not valid JSON: {run_json} ({exc})") from exc

    if token is not None:
        auth = state.get("auth")
        recorded_hash = auth.get("token_sha256") if isinstance(auth, dict) else None
        if recorded_hash != token_sha256(token):
            raise PmError("run capability token does not match this run's state")
        if recorded_mac is None:
            raise IntegrityError(f"run state MAC missing: {run_dir / 'run.json.mac'}")
        expected = hmac.new(token.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, recorded_mac):
            raise IntegrityError(f"run state failed MAC verification: {run_json}")

    _validate_shape(state)
    return state


def verify_state_mac(run_dir: Path, token: str) -> None:
    """Explicit MAC check, independent of loading. Raises IntegrityError on any mismatch.

    Locked for the same reason as the verified-read path in load_state: the
    JSON and its MAC are two files, and only the lock makes them a pair.
    """
    run_json = run_dir / "run.json"
    if not run_json.exists():
        raise PmError(f"run state not found: {run_json}")
    with _advisory_lock(run_dir / ".lock"):
        mac_path = run_dir / "run.json.mac"
        if not mac_path.exists():
            raise IntegrityError(f"run state MAC missing: {mac_path}")
        payload = run_json.read_bytes()
        recorded_mac = mac_path.read_text(encoding="utf-8").strip()
    expected = hmac.new(token.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, recorded_mac):
        raise IntegrityError(f"run state failed MAC verification: {run_json}")


def append_event(
    run_dir: Path,
    kind: str,
    *,
    slice_id: str | None = None,
    note: str = "",
    evidence: str | None = None,
    data: dict[str, Any] | None = None,
) -> None:
    """Append one JSON line to events.jsonl. Never rewrites run.json.

    `data` is a structured payload written verbatim under the `data` key; its
    values must be JSON-serialisable. Like `evidence`, it is omitted when None.
    """
    with _advisory_lock(run_dir / ".lock"):
        _append_event_unlocked(run_dir, kind, slice_id=slice_id, note=note, evidence=evidence, data=data)


def _append_event_unlocked(
    run_dir: Path,
    kind: str,
    *,
    slice_id: str | None = None,
    note: str = "",
    evidence: str | None = None,
    data: dict[str, Any] | None = None,
) -> None:
    """Append one event without acquiring the state lock."""
    event: dict[str, Any] = {"ts": utc_now_iso(), "kind": kind, "slice": slice_id, "note": note}
    if evidence is not None:
        event["evidence"] = evidence
    if data is not None:
        event["data"] = data
    with open(run_dir / "events.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, sort_keys=True) + "\n")


def read_events(run_dir: Path) -> list[dict[str, Any]]:
    path = run_dir / "events.jsonl"
    if not path.exists():
        return []
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        event = json.loads(line)
        # A corrupted or hand-edited log can hold a bare array or scalar; every
        # caller treats entries as mappings, so skip anything else here rather
        # than let `.get()` raise several frames away.
        if isinstance(event, dict):
            events.append(event)
    return events


def resolve_run_dir(repo: Path, run_id: str | None = None) -> Path:
    """Explicit id wins; else the `current` pointer. Missing pointer/dir raises PmError."""
    root = state_root(repo)
    if run_id is None:
        pointer = root / "current"
        if not pointer.exists():
            raise PmError(f"no current PM run recorded under {root}; pass --run explicitly or start a run with init")
        run_id = pointer.read_text(encoding="utf-8").strip()
        if not run_id:
            raise PmError(f"current run pointer at {pointer} is empty; pass --run explicitly")
    run_dir = root / run_id
    if not run_dir.is_dir():
        raise PmError(f"PM run {run_id!r} not found under {root}")
    return run_dir


def set_current(repo: Path, run_id: str) -> None:
    root = state_root(repo)
    root.mkdir(parents=True, exist_ok=True)
    pointer = root / "current"
    _atomic_write_bytes(pointer, run_id.encode("utf-8"))


def parse_event_ts(raw: Any) -> datetime | None:
    """Parse one event `ts` into a tz-aware UTC datetime, or None.

    The one timestamp reader for the event log: `run_elapsed` and the ledger
    rows both go through it, so a stamp that one rejects the other rejects
    too. Non-strings and unparsable strings are None.
    """
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    # Offset-naive values are malformed here, not merely imprecise: mixing
    # them with the aware stamps `append_event` writes makes comparisons raise
    # TypeError, and interpreting them alone would silently adopt the host's
    # local zone and make every derived figure machine-dependent.
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def run_elapsed(events: list[dict[str, Any]]) -> tuple[str, str, str] | None:
    """Return `(first_ts, last_ts, duration)` spanned by the run's events.

    Total run time is derived here, once, rather than left to whoever writes
    the closing report: the event log already timestamps `init` through the
    final decision, so a PM should never be hand-parsing `events.jsonl` to
    answer "how long did this take". Returns None when no event carries a
    parseable timestamp, so a malformed log degrades to an honest "unknown"
    instead of a fabricated figure.
    """
    stamps = [parsed for parsed in (parse_event_ts(event.get("ts")) for event in events) if parsed is not None]
    if not stamps:
        return None
    first, last = min(stamps), max(stamps)
    total = int(round((last - first).total_seconds()))
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        duration = f"{hours}h {minutes}m {seconds}s"
    elif minutes:
        duration = f"{minutes}m {seconds}s"
    else:
        duration = f"{seconds}s"
    return (
        first.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        last.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        duration,
    )


def _developers_line(events: list[dict[str, Any]]) -> str | None:
    """The report's line naming every Developer identity the run launched, in first-use order.

    The `Harness` line is what `init` was given; a relaunch under `--tool`/`--model` changes the identity, and
    each `launch` and `relaunch` event records the one it used. None when no launch recorded an identity.
    """
    seen: list[str] = []
    for event in events:
        developer = (event.get("data") or {}).get("developer") if event.get("kind") in {"launch", "relaunch"} else None
        if not isinstance(developer, dict):
            continue
        model = developer.get("model")
        label = f"{developer.get('tool')}/{model}" if model else str(developer.get("tool"))
        label += f" effort={developer.get('effort') if developer.get('effort') is not None else 'unknown'}"
        if label not in seen:
            seen.append(label)
    return f"- Developers (launched): {', '.join(seen)}" if seen else None


def _reviewer_line(state: dict[str, Any]) -> str:
    """The report's reviewer line, derived from the reviews state recorded.

    The run-level `reviewer` block holds only what `init` was told, and
    `review --tool/--model` overrides it per commission — so a panel run, or
    one whose reviewer was swapped mid-run, leaves that block stale or empty
    while the report presented it as the run's configuration. Only a review
    that produced a report is recorded (`review.py` raises before the state
    write on timeout or non-zero exit), hence "completed" rather than
    "commissioned".
    """
    completed: list[str] = []
    for entry in state.get("slices") or []:
        for review in entry.get("reviews") or []:
            model = review.get("model")
            label = f"{review.get('tool')}/{model}" if model else str(review.get("tool"))
            if label not in completed:
                completed.append(label)
    if completed:
        return f"- Reviewers (completed): {', '.join(completed)}"

    default = state.get("reviewer") or {}
    tools = ", ".join(default.get("tools") or [])
    # `--reviewer-model`/`--reviewer-effort` are accepted independently of
    # `--reviewer-tools` and still apply to a `review --tool …`, so either one
    # alone is a configured default.
    if not (tools or default.get("model") or default.get("effort")):
        return "- Reviewers: none completed; no run default configured"
    return (
        f"- Reviewers (run default, none completed): {tools or 'no tool'} "
        f"model={default.get('model')} effort={default.get('effort')}"
    )


def render_run_report(state: dict[str, Any], events: list[dict[str, Any]], run_dir: Path) -> str:
    """Render `run-report.md` from controller-owned data alone.

    Reads only `state`, `events`, and each PM-authored ORIGINAL under
    `run_dir` (per-slice `assessment.md`)
    — never from the `.pm/` mirror. This is what makes the report regenerate
    correctly with `.pm/` deleted entirely: the caller
    (`slice_ops.regenerate_report`) writes this text to the original and
    mirrors it, but nothing in this function itself touches `.pm/`.
    """
    lines: list[str] = []
    run_id = state.get("run_id")
    plan_info = state.get("plan") or {}
    harness_info = state.get("harness") or {}
    policy_info = state.get("policy") or {}
    plan_sha = (plan_info.get("sha256") or "")[:12]

    lines.append(f"# PM Run Report: {run_id}")
    lines.append("")
    lines.append(f"- Repo: {state.get('repo')}")
    lines.append(f"- Branch: {state.get('branch')}")
    if state.get("run_tag") is not None:
        lines.append(f"- Run tag: {state['run_tag']}")
    if state.get("pm_model") is not None:
        lines.append(f"- PM model: {state['pm_model']}")
    lines.append(f"- Plan: {plan_info.get('path')} (sha256 {plan_sha}…)")
    sandbox_info = state.get("sandbox")
    if isinstance(sandbox_info, dict):
        # The line `status` prints for a sandboxed run, capitalised like its neighbours.
        lines.append(
            f"- Sandbox: {sandbox_info.get('policy')} (sha256 {(sandbox_info.get('policy_sha256') or '')[:12]}) "
            f"socket {sandbox_info.get('socket')}"
        )
    lines.append(
        f"- Harness: {harness_info.get('name')} model={harness_info.get('model')} effort={harness_info.get('effort')}"
    )
    developers = _developers_line(events)
    if developers:
        lines.append(developers)
    # Reviewer and budget are the run's other two comparability controls. The
    # budget mirrors the enforcement default so the report cannot state one the
    # toolkit would not apply.
    lines.append(_reviewer_line(state))
    lines.append(f"- Attempt budget: {policy_info.get('max_attempts', 10)} per slice")
    lines.append(f"- Status: {state.get('status')}")
    lines.append(f"- Stop reason: {state.get('stop_reason')}")
    # Endpoints accompany the duration so the figure is self-auditing: a reader
    # (or a PM asked to double-check it) can verify the span without reopening
    # the event log.
    elapsed = run_elapsed(events)
    if elapsed is None:
        lines.append("- Total run time: unknown (no timestamped events)")
    else:
        first_ts, last_ts, duration = elapsed
        lines.append(f"- Total run time: {duration} ({first_ts} → {last_ts}, first to last recorded event)")
    lines.append("")

    lines.append("## Slices")
    lines.append("")
    lines.append("| id | title | risk | status | steers/relaunches | commit | decision |")
    lines.append("|---|---|---|---|---|---|---|")
    slices = state.get("slices") or []
    for entry in slices:
        risk = entry.get("risk")
        plan_risk = entry.get("plan_risk")
        risk_display = risk if risk == plan_risk or not plan_risk else f"{risk} (plan: {plan_risk})"
        commit = entry.get("commit")
        commit_short = commit[:10] if commit else "-"
        lines.append(
            f"| {entry.get('id')} | {entry.get('title')} | {risk_display} | "
            f"{entry.get('status') or 'pending'} | {entry.get('attempts', 0)} | {commit_short} | "
            f"{entry.get('decision') or ''} |"
        )
    lines.append("")

    lines.append("## Reviewer Judgments")
    lines.append("")
    lines.extend(_render_reviewer_judgments(state, events, slices))
    lines.append("")

    lines.append("## Developer Judgments")
    lines.append("")
    lines.extend(_render_developer_judgments(state, events, slices))
    lines.append("")

    lines.append("## Assessments")
    any_assessment = False
    for entry in slices:
        assessment_path = entry.get("assessment")
        if not assessment_path:
            continue
        any_assessment = True
        lines.append("")
        lines.append(f"### {entry.get('id')}: {entry.get('title')}")
        lines.append("")
        try:
            assessment_text = Path(assessment_path).read_text(encoding="utf-8").rstrip()
        except OSError as exc:
            lines.append(f"(assessment could not be read: {exc})")
        else:
            if entry.get("status") == "accepted":
                assessment_text = _with_active_criteria(assessment_text, entry, events)
            lines.append(assessment_text)
    if not any_assessment:
        lines.append("")
        lines.append("(no slice has been accepted or stopped yet)")
    lines.append("")

    lines.append("## Approvals")
    approvals = state.get("approvals") or {}
    if approvals:
        for slice_id, record in approvals.items():
            lines.append(f"- {slice_id}: {record.get('reason')} (at {record.get('at')})")
    else:
        lines.append("(none)")
    lines.append("")

    lines.append("## Surface Grants")
    any_grant = False
    for entry in slices:
        for grant in entry.get("grants") or []:
            any_grant = True
            lines.append(f"- {entry.get('id')}: {format_grant(grant)}")
    if not any_grant:
        lines.append("(none)")
    lines.append("")

    lines.append("## Evidence")
    mirror_dir = Path(str(state.get("repo") or "")) / ".pm" / "runs" / str(run_id)
    lines.append(f"- State dir: {run_dir}")
    lines.append(f"- Mirror dir: {mirror_dir}")
    lines.append(f"- Events recorded: {len(events)}")
    lines.append("")

    return "\n".join(lines)


def _with_active_criteria(text: str, entry: dict[str, Any], events: list[dict[str, Any]]) -> str:
    """An accepted slice's assessment `text`, its criteria line agreeing with the active Developer judgment.

    `finalize --accept` writes `Criteria met: N of M (...)` under `Commit:`,
    or no line when every criterion was met, from the judgment active then. A
    `judge-developer` correction made after the accept supersedes that
    judgment, and the report, which lists both judgments, must not then print
    the superseded count as the slice's. The file stays the accept-time
    record; when its count (none recorded: all met) is not the active
    judgment's, the report shows the active count and names that judgment. A
    judgment that records no count (`unavailable`) leaves the text as written.
    """
    from . import judgments

    judgment = judgments.latest_developer_judgment(entry, events)
    met = judgment.get("criteria_met") if judgment else None
    total = entry.get("criteria_total")
    lines = text.split("\n")
    commit = next((index for index, line in enumerate(lines) if line.startswith("Commit: ")), None)
    if judgment is None or type(met) is not int or type(total) is not int or commit is None:
        return text
    recorded = commit + 1 < len(lines) and lines[commit + 1].startswith("Criteria met: ")
    if recorded:
        agrees = lines[commit + 1].startswith(f"Criteria met: {met} of {total} ")
    else:
        agrees = met >= total
    if agrees:
        return text
    active = f"Criteria met: {met} of {total} (active Developer judgment {judgment.get('judgment_id')})"
    if recorded:
        lines[commit + 1] = active
    else:
        lines.insert(commit + 1, active)
    return "\n".join(lines)


def _judgment_attempt_label(judgment: dict[str, Any], entry: dict[str, Any], events: list[dict[str, Any]]) -> str:
    """Best-effort human attempt label from a stored commission origin."""
    review_ids = (
        judgment.get("review_ids")
        if judgment.get("status") == "unavailable"
        else [judgment.get("review_id")]
        if "review_id" in judgment
        else list(judgment.get("order") or [])
    )
    reviews = {review.get("review_id"): review for review in entry.get("reviews") or [] if isinstance(review, dict)}
    origins = [reviews.get(review_id, {}).get("origin_event") for review_id in review_ids]
    origin = origins[0] if origins and all(item == origins[0] for item in origins) else None
    return _origin_attempt_label(origin, entry, events)


def _origin_attempt_label(origin: Any, entry: dict[str, Any], events: list[dict[str, Any]]) -> str:
    """Return a verified human attempt number for one stored origin event."""
    if not isinstance(origin, dict) or type(origin.get("index")) is not int:
        return "unknown"
    index = origin["index"]
    if index < 0 or index >= len(events):
        return "unknown"
    event = events[index]
    if event.get("slice") != entry.get("id") or event.get("kind") != origin.get("kind"):
        return "unknown"
    return str(
        sum(
            event.get("slice") == entry.get("id") and event.get("kind") in {"launch", "relaunch", "steer"}
            for event in events[: index + 1]
        )
        or "unknown"
    )


def _review_display(review_id: Any, reviews: dict[str, dict[str, Any]]) -> str:
    review = reviews.get(review_id)
    if review is None:
        return str(review_id)
    model = review.get("model") or "unknown model"
    effort = review.get("effort") if review.get("effort") is not None else "unknown"
    suffix = f"/{model} effort={effort}"
    return f"{review_id} ({review.get('tool')}{suffix})"


def _render_reviewer_judgments(
    state: dict[str, Any], events: list[dict[str, Any]], slices: list[dict[str, Any]]
) -> list[str]:
    """Compact report section derived only from signed structured records."""
    from . import judgments

    lines: list[str] = []
    any_record = False
    for entry in slices:
        reviews = {
            review.get("review_id"): review
            for review in entry.get("reviews") or []
            if isinstance(review, dict) and isinstance(review.get("review_id"), str)
        }
        superseded = {
            item.get("supersedes")
            for item in entry.get("review_judgments") or []
            if isinstance(item, dict) and isinstance(item.get("supersedes"), str)
        }
        for judgment in entry.get("review_judgments") or []:
            if not isinstance(judgment, dict):
                continue
            any_record = True
            label = judgment.get("judgment_id", "unknown")
            prefix = f"- {entry.get('id')} attempt {_judgment_attempt_label(judgment, entry, events)} {label}: "
            if label in superseded:
                prefix += "superseded "
            assessment = judgments.assessment_of(judgment)
            if judgment.get("status") == "unavailable":
                detail = f"{judgment.get('skill')} {assessment} unavailable for " + ", ".join(
                    _review_display(review_id, reviews) for review_id in judgment.get("review_ids") or []
                )
            elif assessment == "rating":
                review_id = judgment.get("review_id")
                label_text = "drift" if judgment.get("skill") == "drift-audit" else "code"
                detail = f"{label_text} {_review_display(review_id, reviews)} score {judgment.get('score')}"
            else:
                close = set(judgment.get("close") or [])
                order = ""
                for position, review_id in enumerate(judgment.get("order") or []):
                    if position:
                        order += " ≈ " if review_id in close else " > "
                    order += _review_display(review_id, reviews)
                detail = f"code panel {order}"
            lines.append(prefix + detail + f" — {judgment.get('reason', '')}")
    missing = judgments.unjudged_review_ids(state)
    if missing:
        any_record = True
        lines.append("- Unjudged: " + ", ".join(f"{slice_id}/{review_id}" for slice_id, review_id in missing))
    unranked = judgments.unranked_code_review_ids(state)
    if unranked:
        any_record = True
        lines.append(
            "- Code panels without an order: "
            + ", ".join(f"{slice_id}/{review_id}" for slice_id, review_id in unranked)
        )
    if not any_record:
        lines.append("(none; no stable review judgments recorded)")
    return lines


def _developer_display(developer: dict[str, Any]) -> str:
    tool = developer.get("tool") or "unknown tool"
    model = developer.get("model") or "unknown model"
    effort = developer.get("effort") if developer.get("effort") is not None else "unknown"
    tag = f" tag={developer['model_tag']}" if developer.get("model_tag") is not None else ""
    return f"{tool}/{model} effort={effort}{tag}"


def _developer_counts(judgment: dict[str, Any], entry: dict[str, Any]) -> str:
    """`criteria M/T, defects P0 n P1 n P2 n P3 n` for a scored Developer judgment.

    `T` is the slice entry's `criteria_total`; any missing value renders as `?`.
    """

    def shown(value: Any) -> str:
        return "?" if value is None else str(value)

    defects = judgment.get("defects") if isinstance(judgment.get("defects"), dict) else {}
    counts = " ".join(f"{key} {shown(defects.get(key))}" for key in ("P0", "P1", "P2", "P3"))
    return f"criteria {shown(judgment.get('criteria_met'))}/{shown(entry.get('criteria_total'))}, defects {counts}"


def _render_developer_judgments(
    state: dict[str, Any], events: list[dict[str, Any]], slices: list[dict[str, Any]]
) -> list[str]:
    """Compact report section derived only from signed structured records."""
    from . import judgments

    lines: list[str] = []
    any_record = False
    for entry in slices:
        records = [item for item in entry.get("developer_judgments") or [] if isinstance(item, dict)]
        superseded = {item.get("supersedes") for item in records if isinstance(item.get("supersedes"), str)}
        for judgment in records:
            any_record = True
            label = judgment.get("judgment_id", "unknown")
            origin = (judgment.get("submission") or {}).get("origin_event")
            attempt = _origin_attempt_label(origin, entry, events)
            prefix = f"- {entry.get('id')} attempt {attempt} {label}: "
            if label in superseded:
                prefix += "superseded "
            developer = judgment.get("developer") if isinstance(judgment.get("developer"), dict) else {}
            if judgment.get("status") == "unavailable":
                detail = f"developer {_developer_display(developer)} unavailable"
            else:
                detail = (
                    f"developer {_developer_display(developer)} score {judgment.get('score')}, "
                    + _developer_counts(judgment, entry)
                )
            lines.append(prefix + detail + f" — {judgment.get('reason', '')}")
    missing = judgments.unjudged_developer_origins(state, events)
    if missing:
        any_record = True
        lines.append(
            "- Unjudged: " + ", ".join(f"{slice_id}/event-{index} ({kind})" for slice_id, index, kind in missing)
        )
    if not any_record:
        lines.append("(none; no developer judgments recorded)")
    return lines
