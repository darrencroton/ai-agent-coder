"""Campaign-mode child PM control: launch, watch, answer and stop.

A Campaign Manager (CM) runs one ordinary child PM per node plan, in the
node's own git worktree and in a tmux session on a private socket. The four
commands here (`launch-child`, `wait-child`, `answer-child`, `stop-child`)
are that loop's mechanics and nothing more: none takes a run token, none
writes PM run state, and each decides nothing — whether a child's run is
good is the CM's reading of its report and the node diff.

Everything a command needs to find the child again lives in the launch
manifest, `<worktree>/.pm/campaign/child.json`, which `launch_child` writes
the moment the session exists. The child's own channels sit beside it: the
CM question file and its numbered answers, the completion file, the pane
captures, the launcher copy and the brief's Exclusions text.

Each command points `PM_TMUX_SOCKET` at the child's socket for its own
`sessions` calls (which read it through `sessions.tmux_argv`) and restores
the caller's value before returning, so an in-process caller keeps its own
server. The tmux calls that name their socket directly are
`sessions.list_sessions_on`, `sessions.kill_server` and the server
environment pair `sessions.set_server_environment`/`server_environment`.

The manifest is child-writable, so the server it names is not trusted to be
the child's: `launch-child` marks the server at launch and `stop-child` kills
only a server carrying this worktree's mark (see `stop_child`).

`stop-child --archive` also captures the stopped child into the dossier and
a results root (`archive`) and then removes the node worktree, keeping its
branch, so nothing the child left is lost with it.

With `--sandbox`, the child's server runs under `srt` (see `sandbox`), so the
child PM and everything it starts are confined to the policy derived for its
worktree. The host-only control directory `<common git dir>/pm-sandbox/<socket>/`
holds that policy, the operator's attach policy and the server's record;
`stop-child` finds it from the worktree and the socket, never from a path the
manifest names, and tears it down with the server.

A child's `run.json` files are read here without a token, so what they say
is unverified: `wait-child` and `stop-child` print it labelled as such, as a
cross-check on the child's own completion file, never as a fact.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from . import PmError
from . import TypedNotSubmitted
from . import archive as archive_mod
from . import budget as budget_mod
from . import git_ops
from . import ledger as ledger_mod
from . import pm_paths
from . import profiles
from . import prompts
from . import sandbox as sandbox_mod
from . import sessions
from . import slice_ops
from . import state as state_mod

_WAIT_POLL_SECONDS = 2.0
_TAIL_LINES = 40

_SOCKET_ENV_VAR = "PM_TMUX_SOCKET"
# Required in every manifest, in this order. A sandboxed child's manifest
# also carries a `sandbox` block after these (policy, policy_sha256, socket,
# control_dir), for the reader's convenience only: nothing here trusts a path
# it names.
_MANIFEST_FIELDS = ("socket", "session", "branch", "base", "worktree", "launcher", "launched_at")
# The files `launch-child --sandbox` writes in the control directory.
_POLICY_FILE = "policy.json"
_ATTACH_POLICY_FILE = "attach-policy.json"
_SRT_LOG_FILE = "srt.log"
# tmux rejects `.` and `:` in a session name, and a `-t` target containing
# `.` parses as window.pane, so a branch is reduced to this set for names.
_NAME_UNSAFE_RE = re.compile(r"[^A-Za-z0-9_-]")
# tmux puts a `-L` socket at `/private/tmp/tmux-<uid>/<name>` on macOS, where
# a Unix socket path is limited to 104 bytes: an 84-character name fails with
# "File name too long". The branch component is cut so the default socket
# (`pm-child-<b>-<6 hex>`, 48 characters at most) fits, and an explicit name
# is capped with room to spare for a long uid or temporary directory.
_NAME_COMPONENT_MAX = 32
_SOCKET_NAME_MAX = 64
# What a child's server may host: its own `campaign-*` session and the
# `pm-*` Developer sessions the child launches. Anything else is a bystander.
_OWNED_SESSION_RE = re.compile(r"^(campaign|pm)-")
# Matches `cm-answer-<n>.md`; `answer-child --redeliver` re-sends the highest `<n>`.
# Anchored at both ends, so a `cm-answer-<n>-followup-<k>.md` is not an answer.
_ANSWER_FILE_RE = re.compile(r"^cm-answer-(\d+)\.md$")
# Matches `cm-answer-<n>-followup-<k>.md`; `answer-child --follow-up` numbers its next from these.
_FOLLOWUP_FILE_RE = re.compile(r"^cm-answer-(\d+)-followup-(\d+)\.md$")
# Matches `cm-note-<k>.md`; `answer-child --note` numbers its next from these.
_NOTE_FILE_RE = re.compile(r"^cm-note-(\d+)\.md$")
# The server-environment mark `launch-child` sets on a child's server: the
# worktree it was launched for. `stop-child` kills no server without it.
_OWNER_ENV_VAR = "PM_CHILD_WORKTREE"


# --- Paths and names -----------------------------------------------------------


def campaign_dir(worktree: Path) -> Path:
    """`<worktree>/.pm/campaign/`: the manifest and every child channel file.

    The directory is in the sandbox-writable `.pm/` tree, so every host read
    and write of a file in it goes through `pm_paths`' guarded helpers
    (`read_pm_text`, `write_pm_text`, `pm_file_present`, ...), which refuse a
    planted symlink or hard link; see that module's docstring.
    """
    return slice_ops.pm_dir(worktree) / "campaign"


def manifest_path(worktree: Path) -> Path:
    return campaign_dir(worktree) / "child.json"


def name_component(branch: str) -> str:
    """`branch` with every character outside `[A-Za-z0-9_-]` replaced by `-`."""
    return _NAME_UNSAFE_RE.sub("-", branch)


def child_names(branch: str, suffix: str, socket: str | None = None) -> tuple[str, str]:
    """(session, socket) for a child on `branch` with hex `suffix`.

    The session is `campaign-<b>-<suffix>`, deliberately outside `pm-*`, the
    shape the unscoped `stop --scavenge` sweep kills. The socket is `socket`
    when given, else `pm-child-<b>-<suffix>`: one server per child, so two
    nodes or two repositories never share one. `<b>` is `name_component`
    cut to 32 characters (see `_NAME_COMPONENT_MAX`); the random suffix
    still tells apart two branches that share a long prefix.
    """
    component = name_component(branch)[:_NAME_COMPONENT_MAX]
    return f"campaign-{component}-{suffix}", socket or f"pm-child-{component}-{suffix}"


def check_socket_name(socket: str, *, what: str) -> None:
    """Refuse a socket name that is blank, contains whitespace or `/`, is
    `default`, or is longer than 64 characters.

    A blank name would leave `PM_TMUX_SOCKET` effectively unset, and
    `default` names the unscoped default server outright: either puts the
    child on the operator's own server, which `stop-child`'s `kill-server`
    would then destroy. A longer name risks the socket path limit (see
    `_SOCKET_NAME_MAX`).
    """
    if not socket.strip():
        raise PmError(f"{what} must be non-blank")
    if any(character.isspace() for character in socket):
        raise PmError(f"{what} must not contain whitespace: {socket!r}")
    if "/" in socket:
        raise PmError(f"{what} must not contain '/': {socket!r}")
    if socket == "default":
        raise PmError(f"{what} must not be 'default', the unscoped tmux server the operator's own sessions use")
    if len(socket) > _SOCKET_NAME_MAX:
        raise PmError(
            f"{what} must be at most {_SOCKET_NAME_MAX} characters (a tmux socket path is length-limited), "
            f"got {len(socket)}: {socket!r}"
        )


def _tmux_socket(socket: str) -> AbstractContextManager[None]:
    """Point `PM_TMUX_SOCKET` at `socket` for the block (see `sessions.scoped_environ`)."""
    return sessions.scoped_environ(_SOCKET_ENV_VAR, socket)


def load_manifest(worktree: Path) -> dict[str, Any]:
    """The launch manifest; PmError naming the file when it is missing,
    unreadable, malformed, or carries a socket `launch-child` would refuse."""
    path = manifest_path(worktree)
    try:
        data = json.loads(pm_paths.read_pm_text(worktree, path))
    except (OSError, PmError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise PmError(f"child manifest could not be read: {path} ({exc})") from exc
    if not isinstance(data, dict):
        raise PmError(f"child manifest is not a JSON object: {path}")
    missing = [key for key in _MANIFEST_FIELDS if not isinstance(data.get(key), str) or not data[key]]
    if missing:
        raise PmError(f"child manifest lacks a non-empty string for {', '.join(missing)}: {path}")
    check_socket_name(data["socket"], what=f"child manifest socket in {path}")
    return data


# --- Tokenless run reads --------------------------------------------------------


@dataclass
class ChildRun:
    """One `run.json` under the child worktree's state root, read without a
    token: `status` is `unreadable` when the file cannot be read or parsed."""

    run_id: str
    status: str
    stop_reason: str | None = None
    reviewer_pgids: list[int] = field(default_factory=list)


def read_child_runs(worktree: Path) -> list[ChildRun]:
    """Every run under the worktree's state root, by run directory name.

    PmError only when the state root itself cannot be located: the worktree
    is gone, or is not the root of a git worktree — git would otherwise find
    an enclosing repository and this would read that repository's runs. An
    individual unreadable file is a `ChildRun` with status `unreadable`,
    never an error.
    """
    toplevel = git_ops.resolve_repo(worktree)
    if toplevel != worktree.resolve():
        raise PmError(f"{worktree} is not the root of a git worktree (git resolves it to {toplevel})")
    root = state_mod.state_root(worktree)
    runs: list[ChildRun] = []
    for run_json in sorted(root.glob("*/run.json")):
        run_id = run_json.parent.name
        try:
            data = json.loads(run_json.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError, RecursionError):
            runs.append(ChildRun(run_id=run_id, status="unreadable"))
            continue
        if not isinstance(data, dict):
            runs.append(ChildRun(run_id=run_id, status="unreadable"))
            continue
        current = data.get("current_slice")
        pgids = current.get("reviewer_pids") if isinstance(current, dict) else None
        runs.append(
            ChildRun(
                run_id=run_id,
                status=str(data.get("status")),
                stop_reason=data.get("stop_reason") if isinstance(data.get("stop_reason"), str) else None,
                reviewer_pgids=[pgid for pgid in pgids if isinstance(pgid, int)] if isinstance(pgids, list) else [],
            )
        )
    return runs


def _runs_or_error(worktree: Path) -> tuple[list[ChildRun], str | None]:
    """`read_child_runs`, or no runs and why: a report on a child never fails
    because the child's state root cannot be read."""
    try:
        return read_child_runs(worktree), None
    except (PmError, OSError) as exc:
        return [], str(exc)


# --- launch-child ---------------------------------------------------------------


@dataclass
class LaunchChildOutcome:
    session: str
    socket: str
    worktree: Path
    launcher: Path
    branch: str
    base: str
    # The command the operator watches the child with: a plain `tmux attach`,
    # or for a sandboxed child the same attach run under the attach policy.
    watch: str
    # Set for a sandboxed child: the host-only control directory.
    control_dir: Path | None = None
    # What `sandbox.load_pinned_policy` warned about, for the caller to print.
    sandbox_warnings: list[str] = field(default_factory=list)
    # The new worktree's own git directory (where its run state lives), and the
    # launcher's node directory with the dossier HEAD it was clean at (None
    # when the launcher lies in no repository).
    git_dir: Path | None = None
    node_dir: Path | None = None
    dossier_commit: str | None = None
    # `budget.launch_budget`: the plan-node budget this launch counts against.
    budget_lines: list[str] = field(default_factory=list)


@dataclass
class _ChildLaunch:
    """What `launch_child`'s preconditions resolved, for the steps that create things."""

    repo: Path
    branch: str
    base_commit: str
    worktree: Path
    prompt_bytes: bytes
    command: str
    executable: str
    expected_model_display: str | None
    session: str
    socket: str
    setup: Path | None
    # The setup script's bytes as read and hashed: what runs (`run_setup_script`).
    setup_bytes: bytes = b""
    # Set only for a sandboxed launch (`--sandbox`): the base policy's real
    # path, its parsed content and SHA-256, its warnings, the `srt` version,
    # the control directory, and the launcher's directory (a derived read).
    sandbox: Path | None = None
    base_policy: dict[str, Any] | None = None
    policy_sha256: str | None = None
    sandbox_warnings: list[str] = field(default_factory=list)
    srt_version: str | None = None
    control_dir: Path | None = None
    launcher_dir: Path | None = None
    # The launcher's directory and the dossier HEAD, when it lies in a repository.
    node_dir: Path | None = None
    dossier_commit: str | None = None
    # The brief's `product:` exclusions (`sandbox.brief_product_exclusions`), and
    # its whole Exclusions text for the child's seats (`none` under no brief).
    exclusions: list[str] = field(default_factory=list)
    exclusions_text: str = "none"
    # The campaign's ledger directory the child writes (`--ledger-dir`),
    # resolved, with its identity and the campaign directories it was checked
    # against (`_recheck_ledger_dir`); the budget lines this launch prints and
    # the owner's raise it names.
    ledger_dir: Path | None = None
    ledger_identity: tuple[int, int] | None = None
    ledger_campaign_dirs: dict[str, Path] = field(default_factory=dict)
    budget_lines: list[str] = field(default_factory=list)
    budget_raise: str | None = None


# A worktree setup script that has not finished in this long is hung, and a
# hung setup would otherwise hang the Campaign Manager's launch forever.
SETUP_TIMEOUT_SECONDS = 600


def _left_behind(branch: str, worktree: Path) -> str:
    return (
        f"branch {branch} and worktree {worktree} are left behind; remove them by hand "
        f"(git worktree remove {worktree}; git branch -D {branch})"
    )


def launch_child(
    *,
    repo: Path,
    base: str,
    branch: str,
    worktree: Path,
    prompt_file: Path,
    harness: str,
    model: str | None = None,
    effort: str | None = None,
    socket: str | None = None,
    harness_command: str | None = None,
    setup: Path | None = None,
    sandbox: Path | None = None,
    ledger_dir: Path | None = None,
    host: str | None = None,
    budget_raise: str | None = None,
) -> LaunchChildOutcome:
    """Create the node branch and worktree, then launch a child PM in tmux.

    Every precondition is checked before anything is created, among them
    that no tmux server on the chosen socket hosts a session. Then
    `git worktree add -b <branch> <worktree> <base commit>`, `/HANDOFF.md` in
    the git exclude file the worktree reads (verified with `git
    check-ignore`), the self-ignoring `.pm/.gitignore`, `.pm/campaign/` and
    a byte copy of the prompt file as `launcher.md`, with the brief's
    `## Exclusions` text beside it as `exclusions.md` (the literal `none`
    under no brief), which the child's `init` freezes; then, when the
    launcher's dossier brief names `product:` exclusions, a sparse checkout
    that removes them from the worktree (`apply_exclusions`); then `setup`,
    when given, runs as `sh` on the bytes read and hashed at the check (see
    `run_setup_script`) inside the new worktree with its output
    kept in `.pm/campaign/setup.log`, so a product's git-ignored scaffolding
    (data links, a virtualenv link) is in place before any session starts
    there, and a non-zero exit or a hang fails the launch, as does an
    excluded path the script recreated (`refuse_excluded_paths`); then the
    session starts as `start_slice` starts a Developer's, its server is
    marked as this child's (`PM_CHILD_WORKTREE`), the manifest is written,
    readiness is awaited, and the one-line child launch pointer is injected.

    With `sandbox`, an `srt` base policy, the server is sandboxed: after
    `setup` and before the session, the control directory and the per-run
    temp directory are created, the effective policy (`pm_inside`, the
    launcher's directory readable) and the attach policy are derived and
    written there, the server is started under `srt` and verified by its
    probes (the effective policy also denies each product exclusion at any
    depth), and its record is written; the session is then created through
    that server, the manifest gains a `sandbox` block, and `watch` runs the
    attach under the attach policy. When the launcher's dossier brief pins a
    policy (`## Sandbox`), `sandbox` is required and must match the pin.

    The campaign's own records: when the launcher's dossier brief declares a
    worktree setup script (`## Worktree setup` names `setup.sh`), `--setup`
    is required and must be that file (its SHA-256 the brief's pin). The
    brief must name the ledger directory of this host (`host`, a remote host
    by the brief's name for it, else the Campaign Manager's:
    `sandbox.brief_ledger_dir`), `ledger_dir` must be that directory, and it
    must pass `sandbox.ledger_dir_refusals` here and again where a sandboxed
    launch grants it (`sandbox.derive_policy`). The child runs with
    `PM_LEDGER_DIR` set to it, and a sandboxed child's ledger write grant is
    that directory alone, its reads of the shared ledger directories denied;
    another campaign's own directory elsewhere stays the owner's `denyRead`
    entry. Without a brief, `ledger_dir`, `host` and `budget_raise` are
    refused. The brief must have a `## Exclusions` section that is not empty
    (`- none` will do), since every seat's prompt carries it. The brief's
    `- Plan-node budgets:` line, with the node branches launched, gives the
    `budget:` lines in the outcome (`budget.launch_budget`); a launch that
    would pass a limit is refused unless `budget_raise` names the owner's
    raise in `decisions.md` (`budget.check_owner_raise`), which the manifest
    then records.

    The launcher's directory (the node directory of the dossier) must be
    committed: when it lies in a git repository, uncommitted or untracked files
    there refuse the launch, naming them, and the manifest records that
    directory and the dossier HEAD (`node_dir`, `dossier_commit`). A launcher
    in no repository records both as null and is not refused.

    There is no rollback: a failure after the worktree exists names the
    branch and worktree left behind for the CM to remove by hand, and a
    failure after the session started also captures the pane to `pane.txt`
    when it can, kills the child's private server (which may already host
    Developers the child launched), reports whether that kill was confirmed,
    and keeps any manifest written, so `stop-child` can be re-run against it.
    A sandboxed server is torn down instead (`sandbox.stop_server`: the
    server, its temp and its control directories) wherever a failure after
    it started would kill it; a failure before it started removes only the
    directories this launch created (see `_start_child_session`).
    """
    # Two launches counting the same campaign's budget at once could both take its last slot, so the count
    # and the branch it counts are made under one lock.
    with _campaign_lock(repo, branch):
        launch = _check_launch_preconditions(
            repo=repo,
            base=base,
            branch=branch,
            worktree=worktree,
            prompt_file=prompt_file,
            harness=harness,
            model=model,
            effort=effort,
            socket=socket,
            harness_command=harness_command,
            setup=setup,
            sandbox=sandbox,
            ledger_dir=ledger_dir,
            host=host,
            budget_raise=budget_raise,
        )
        launcher = _create_node_worktree(launch)
    left_behind = _left_behind(launch.branch, launch.worktree)
    apply_exclusions(launch.worktree, launch.exclusions, left_behind=left_behind)
    _run_worktree_setup(launch)
    refuse_excluded_paths(launch.worktree, launch.exclusions, left_behind=left_behind)
    _start_child_session(launch, launcher)
    # `-t` is the point: a bare `attach` lands on the most recent session,
    # usually a Developer rather than the child PM. A sandboxed server is
    # attached to only from inside the attach policy, where a command a pane
    # makes the client run (`detach-client -E`) can write nothing.
    watch = f"tmux -L {shlex.quote(launch.socket)} attach -t {shlex.quote(launch.session)}"
    if launch.control_dir is not None:
        watch = f"{shlex.join(sandbox_mod.launcher_argv(launch.control_dir / _ATTACH_POLICY_FILE))} {watch}"
    return LaunchChildOutcome(
        git_dir=git_ops.worktree_git_dir(launch.worktree),
        node_dir=launch.node_dir,
        dossier_commit=launch.dossier_commit,
        session=launch.session,
        socket=launch.socket,
        worktree=launch.worktree,
        launcher=launcher,
        branch=launch.branch,
        base=launch.base_commit,
        watch=watch,
        control_dir=launch.control_dir,
        sandbox_warnings=launch.sandbox_warnings,
        budget_lines=launch.budget_lines,
    )


def _campaign_lock(repo: Path, branch: str) -> AbstractContextManager[None]:
    """For a node branch `campaign/<id>/<node>`, the advisory lock `<common git dir>/pm-campaign-<id>.lock`
    (`state._advisory_lock`), which `launch_child` holds from the budget count through the branch's creation;
    for any other branch, nothing."""
    parts = branch.split("/")
    if len(parts) != 3 or parts[0] != "campaign" or not parts[1] or parts[1] in (".", ".."):
        return nullcontext()
    common = Path(git_ops.git(git_ops.resolve_repo(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"))
    return state_mod._advisory_lock(common / f"pm-campaign-{parts[1]}.lock")


def _check_launch_preconditions(
    *,
    repo: Path,
    base: str,
    branch: str,
    worktree: Path,
    prompt_file: Path,
    harness: str,
    model: str | None,
    effort: str | None,
    socket: str | None,
    harness_command: str | None,
    setup: Path | None = None,
    sandbox: Path | None = None,
    ledger_dir: Path | None = None,
    host: str | None = None,
    budget_raise: str | None = None,
) -> _ChildLaunch:
    """Every refusal `launch_child` makes before anything is created: the
    inputs first (the dossier brief's sandbox pin, setup pin, ledger directory
    and product exclusions and the base policy among them), then the environment (tmux, the harness executable, the socket's
    server, for a sandboxed launch `srt` and the platform, the socket's
    sandbox control directory for every launch, and for a sandboxed launch
    its temp directory)."""
    repo = git_ops.resolve_repo(repo)
    returncode, stdout, stderr = git_ops.git_result(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    if returncode != 0 or not stdout.strip():
        detail = stderr.strip()
        raise PmError(f"--base {base!r} does not resolve to a commit in {repo}" + (f": {detail}" if detail else ""))
    base_commit = stdout.strip()
    # A tracked HANDOFF.md cannot be hidden by an exclude line, so the child
    # PM's own handoff would be a modification in its node diff.
    if git_ops.git_result(repo, "cat-file", "-e", f"{base_commit}:HANDOFF.md")[0] == 0:
        raise PmError("the base commit tracks HANDOFF.md; a child PM's handoff must be an untracked file")
    returncode, _stdout, _stderr = git_ops.git_result(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    if returncode == 0:
        raise PmError(f"branch {branch!r} already exists in {repo}; a child launches on a new branch")
    # Checked before resolving: a dangling symlink resolves to its missing
    # target, and both tests would then pass on a path that exists.
    expanded = worktree.expanduser()
    if expanded.exists() or expanded.is_symlink():
        raise PmError(f"worktree path already exists: {expanded}")
    worktree = expanded.resolve()
    try:
        prompt_bytes = prompt_file.read_bytes()
        prompt_text = prompt_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PmError(f"prompt file could not be read: {prompt_file} ({exc})") from exc
    if not prompt_text.strip():
        raise PmError(f"prompt file is blank: {prompt_file}")
    setup_sha256: str | None = None
    setup_bytes = b""
    if setup is not None:
        setup = setup.expanduser()
        try:
            setup_bytes = setup.read_bytes()
        except OSError as exc:
            raise PmError(f"setup script could not be read: {setup} ({exc})") from exc
        problem = setup_script_problem(setup_bytes)
        if problem is not None:
            raise PmError(f"setup script {problem}: {setup}")
        setup_sha256 = hashlib.sha256(setup_bytes).hexdigest()
        setup = setup.resolve()
    # The launcher's dossier brief: when it pins a sandbox policy, the launch
    # must be sandboxed under exactly that file, so a CM cannot forget it;
    # likewise its worktree setup script and its ledger directory; its
    # `product:` exclusions are removed from the worktree below.
    brief = sandbox_mod.find_brief(prompt_file)
    pin: str | None = None
    setup_pin: str | None = None
    brief_ledger: Path | None = None
    ledger_identity: tuple[int, int] | None = None
    ledger_campaign_dirs: dict[str, Path] = {}
    exclusions: list[str] = []
    exclusions_text: str | None = "none"
    budget = budget_mod.LaunchBudget()
    if brief is not None:
        try:
            brief_text = brief.read_text(encoding="utf-8")
            pin = sandbox_mod.brief_sandbox_pin(brief_text)
            setup_pin = sandbox_mod.brief_setup_pin(brief_text)
            brief_ledger = sandbox_mod.brief_ledger_dir(brief_text, host)
            exclusions = sandbox_mod.brief_product_exclusions(brief_text)
            exclusions_text = sandbox_mod.brief_exclusions_text(brief_text)
        except (OSError, UnicodeDecodeError) as exc:
            raise PmError(f"the launcher's dossier brief could not be read: {brief} ({exc})") from exc
        except PmError as exc:
            raise PmError(f"{exc} (in {brief})") from exc
    if not exclusions_text:
        raise PmError(
            f"the launcher's dossier brief {brief} has no ## Exclusions section, or an empty one; every seat's prompt "
            "carries it, so a brief that excludes nothing says `- none`"
        )
    if sandbox is not None:
        blinded = sandbox_mod.blinded_reads(
            exclusions, worktree=worktree, node_dir=prompt_file.expanduser().resolve().parent, repo=repo
        )
        if blinded:
            raise PmError(f"{blinded} (in {brief})")
    node_dir, dossier_commit = _committed_node_dir(prompt_file)
    if setup_pin is not None:
        if setup is None:
            raise PmError(
                f"the launcher's dossier brief {brief} declares a worktree setup script, SHA-256 `{setup_pin}`; "
                "launch with --setup naming that file, since a node worktree without it lacks the campaign's scaffolding"
            )
        if setup_sha256 != setup_pin:
            raise PmError(
                f"--setup {setup} has SHA-256 {setup_sha256}, but the launcher's dossier brief {brief} pins "
                f"`{setup_pin}`; launch with the pinned script"
            )
    if brief is None:
        for flag, value in (("--ledger-dir", ledger_dir), ("--host", host), ("--budget-raise", budget_raise)):
            if value is not None:
                raise PmError(f"{flag} is given, but the launcher lies under no dossier brief to check it against")
    else:
        ledger_dir = _campaign_ledger_dir(brief, brief_ledger, ledger_dir, host, repo=repo, worktree=worktree)
        budget = budget_mod.launch_budget(
            repo=repo, branch=branch, brief_text=brief_text, work=brief.parent / "work.md"
        )
        if budget_raise is not None:
            budget_mod.check_owner_raise(brief.parent, budget_raise)
            budget = budget_mod.LaunchBudget(
                [*budget.lines, f"budget: the owner's raise {budget_raise} (decisions.md) is recorded in the manifest"],
                budget.exceeded,
            )
        elif budget.exceeded:
            raise PmError(
                f"this launch would pass the brief's plan-node limit ({', '.join(budget.exceeded)}): "
                + "; ".join(line.removeprefix("WARNING: ") for line in budget.lines)
                + "; bring it to the owner, and once their raise is recorded in decisions.md (Actor: owner), launch "
                "with --budget-raise D<n> naming it"
            )
        # The one thing made before the refusals below: an empty directory, so the sandbox's write grant
        # (which names it) and the child's first ledger write find it. From here the launch uses the directory
        # as resolved now, and `_recheck_ledger_dir` refuses it if that has changed by the session's start.
        try:
            ledger_dir.mkdir(parents=True, exist_ok=True)
            ledger_dir = Path(os.path.realpath(ledger_dir))
            status = os.stat(ledger_dir)
        except OSError as exc:
            raise PmError(f"--ledger-dir {ledger_dir} could not be created: {exc}") from exc
        ledger_identity = (status.st_dev, status.st_ino)
        ledger_campaign_dirs = {"the dossier": brief.parent, "the product repository": repo}
    if pin is not None and sandbox is None:
        raise PmError(
            f"the launcher's dossier brief {brief} pins a sandbox policy, SHA-256 `{pin}`; launch with --sandbox "
            "naming that file"
        )
    base_policy: dict[str, Any] | None = None
    policy_sha256: str | None = None
    sandbox_warnings: list[str] = []
    if sandbox is not None:
        sandbox = sandbox.expanduser()
        # The policy the server will run under is the one hashed (and pinned): one read.
        base_policy, sandbox_warnings, policy_sha256 = sandbox_mod.load_pinned_policy(sandbox)
        if pin is not None and policy_sha256 != pin:
            raise PmError(
                f"--sandbox {sandbox} has SHA-256 {policy_sha256}, but the launcher's dossier brief {brief} pins "
                f"`{pin}`; launch with the pinned policy"
            )
        sandbox = sandbox.resolve()
        if ledger_dir is not None:
            # On Linux the shared ledgers' denies need the directories to exist: made, or refused, before
            # anything of the launch is created.
            sandbox_mod.prepare_shared_ledger_dirs()
    # `is not None`, not truthiness: an explicit blank override is refused as
    # a blank command below rather than silently replaced by the composed one.
    if harness_command is None and harness not in profiles.SUPPORTED_HARNESSES:
        supported = ", ".join(profiles.SUPPORTED_HARNESSES)
        raise PmError(f"--harness {harness!r} is not supported (one of {supported}), and no --harness-command is given")
    if socket is not None:
        check_socket_name(socket, what="--socket")

    if shutil.which("tmux") is None:
        raise PmError("tmux is required to launch a child; install it")
    command, expected_model_display = profiles.launch_command(
        harness,
        override=harness_command,
        model=model,
        effort=effort,
        sandboxed=sandbox is not None or sandbox_mod.inside_sandbox(),  # its own, or an outer one around the CM
    )
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        raise PmError(f"harness command could not be parsed: {command!r} ({exc})") from exc
    if not argv:
        raise PmError("harness command is blank")
    executable = profiles.command_executable(argv)
    if shutil.which(executable) is None:
        raise PmError(f"harness executable not found on PATH: {executable}")

    session, socket = child_names(branch, secrets.token_hex(3), socket)
    # The server must be private to this child: stop-child and the launch
    # failure guard kill it whole, so joining a live one — the caller's own,
    # another child's — would destroy sessions this child does not own. A
    # server that cannot be listed (an over-long socket path, say) raises
    # here: a pass would be a guess.
    existing = sessions.list_sessions_on(socket)
    if existing:
        raise PmError(
            f"tmux server {socket} already hosts {len(existing)} session(s); a child needs a private server "
            "(omit --socket, or name one with no server)"
        )
    srt_version: str | None = None
    if base_policy is not None:
        # `check_binaries` refuses first when srt is absent.
        sandbox_mod.check_binaries(base_policy)
        srt_version = sandbox_mod.srt_version()
        sandbox_mod.require_platform()
        # An empty server passes the session check above, but srt cannot
        # start a sandboxed one beside it.
        if sessions.server_running(socket, timeout=sandbox_mod.START_DEADLINE_SECONDS):
            raise PmError(f"a tmux server already answers on socket {socket!r}; a sandboxed child needs a new one")
    # A control directory for the socket, left by an earlier sandboxed child,
    # is refused for an unsandboxed launch too: stop-child would take this
    # child for a sandboxed one and check it against that record. A socket
    # name the sandbox refuses can have none, and only a sandboxed launch
    # needs one.
    common = Path(git_ops.git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    control_dir: Path | None
    try:
        control_dir = sandbox_mod.control_dir(common, socket)
    except PmError:
        if base_policy is not None:
            raise
        control_dir = None
    if control_dir is not None and os.path.lexists(control_dir):
        raise PmError(
            f"sandbox control dir already exists: {control_dir}; stop-child of the child on socket {socket} "
            "removes it, or remove it by hand once no server runs there"
        )
    if base_policy is None:
        control_dir = None
    else:
        tmpdir = sandbox_mod.run_tmpdir(socket)
        if os.path.lexists(tmpdir):
            raise PmError(f"sandbox temp dir already exists: {tmpdir}; another child may own socket {socket}")
    return _ChildLaunch(
        repo=repo,
        branch=branch,
        base_commit=base_commit,
        worktree=worktree,
        prompt_bytes=prompt_bytes,
        command=command,
        executable=executable,
        expected_model_display=expected_model_display,
        session=session,
        socket=socket,
        setup=setup,
        setup_bytes=setup_bytes,
        sandbox=sandbox,
        base_policy=base_policy,
        policy_sha256=policy_sha256,
        sandbox_warnings=sandbox_warnings,
        srt_version=srt_version,
        control_dir=control_dir,
        launcher_dir=prompt_file.expanduser().resolve().parent,
        node_dir=node_dir,
        dossier_commit=dossier_commit,
        exclusions=exclusions,
        exclusions_text=exclusions_text,
        ledger_dir=ledger_dir,
        ledger_identity=ledger_identity,
        ledger_campaign_dirs=ledger_campaign_dirs,
        budget_lines=budget.lines,
        budget_raise=budget_raise,
    )


def _campaign_ledger_dir(
    brief: Path, named: Path | None, given: Path | None, host: str | None, *, repo: Path, worktree: Path
) -> Path:
    """The campaign's ledger directory for a launch under `brief`: `given` (`--ledger-dir`), which must be
    `named`, the brief's line for `host` (`sandbox.brief_ledger_dir`), and pass `sandbox.ledger_dir_refusals`
    against the dossier, the product repository and the node worktree (the brief's node worktree parent and
    results root are `campaign-preflight`'s to check). PmError otherwise, before anything is created."""
    label = "Ledger directory" if host is None else f"{host} ledger directory"
    if named is None:
        raise PmError(
            f"the launcher's dossier brief {brief} names no `- {label}:`; a campaign brief names the directory its "
            "children write their ledger files to (references/dossier-template.md)"
        )
    if given is None or given.expanduser() != named:
        raise PmError(
            f"the launcher's dossier brief {brief} names the ledger directory {named} for "
            + (f"host {host}" if host else "this host")
            + "; launch with --ledger-dir "
            + ("set to it" if given is None else f"set to it, not {given}")
            + ", so the child's records stay with this campaign's"
        )
    refusals = sandbox_mod.ledger_dir_refusals(
        named,
        {
            "the dossier": brief.parent,
            "the product repository": repo,
            "the node worktree": worktree,
        },
    )
    if refusals:
        raise PmError(f"the campaign's ledger directory {named} is refused: {'; '.join(refusals)}")
    return named


def _recheck_ledger_dir(launch: _ChildLaunch) -> None:
    """PmError when the launch's ledger directory, resolved and identified at the preconditions, no longer
    resolves to the same directory: setup ran on the host in between, and the child is given, and a sandboxed
    child granted, the path checked then."""
    if launch.ledger_dir is None:
        return
    try:
        status = os.stat(launch.ledger_dir)
        same = Path(os.path.realpath(launch.ledger_dir)) == launch.ledger_dir
    except OSError:
        same = False
    if not same or (status.st_dev, status.st_ino) != launch.ledger_identity:
        raise PmError(
            f"the campaign's ledger directory {launch.ledger_dir} changed after it was checked (setup ran in "
            f"between); {_left_behind(launch.branch, launch.worktree)}"
        )


def _committed_node_dir(prompt_file: Path) -> tuple[Path | None, str | None]:
    """`(node dir, dossier HEAD)` for a launcher whose directory is committed.

    The node directory is the launcher's own directory. `(None, None)` when it
    lies in no git repository (git's exit 128, "not a git repository"); every
    other git failure raises, because a broken repository must not read as none.
    PmError naming the files when the directory holds uncommitted or untracked
    ones: the plan the child is given must be the plan on record.
    """
    node_dir = prompt_file.expanduser().resolve().parent
    # `LC_ALL=C`: the "not a git repository" text below must not be localised.
    code, _top, err = git_ops.git_result(node_dir, "rev-parse", "--show-toplevel", env={"LC_ALL": "C"})
    if code == 128 and "not a git repository" in err:
        return None, None
    if code != 0:
        raise PmError(
            f"git could not say which repository {node_dir} lies in (exit {code}): {err.strip() or 'no output'}; "
            "refusing to read it as no repository"
        )
    git_ops.refuse_gitlinks(node_dir)
    code, status, err = git_ops.git_result(
        node_dir, "status", "--short", "--untracked-files=all", "--no-renames", "--", "."
    )
    if code != 0:
        raise PmError(f"git status of {node_dir} failed: {err.strip() or status.strip() or 'no output'}")
    dirty = [line for line in status.splitlines() if line.strip()]
    if dirty:
        raise PmError(
            f"the launcher's node directory {node_dir} has uncommitted or untracked files; commit them before "
            "launching, so the child's plan is the recorded one: " + "; ".join(dirty)
        )
    # `status` never lists an ignored file, so the launcher itself must be tracked.
    code, _out, err = git_ops.git_result(node_dir, "ls-files", "--error-unmatch", "--", prompt_file.name)
    if code != 0:
        raise PmError(
            f"the launcher {prompt_file} is not tracked in its repository (ignored, or never added); commit it "
            f"before launching, so the child's plan is the recorded one: {err.strip() or 'no output'}"
        )
    return node_dir, git_ops.git_head(node_dir)


def _create_node_worktree(launch: _ChildLaunch) -> Path:
    """The node worktree and its campaign files; returns the launcher path.
    From here every failure names what is left behind."""
    branch, worktree = launch.branch, launch.worktree
    try:
        git_ops.git(launch.repo, "worktree", "add", "-b", branch, str(worktree), launch.base_commit)
    except PmError as exc:
        # git normally leaves nothing behind on failure; say so when it did.
        leftovers = []
        if git_ops.git_result(launch.repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")[0] == 0:
            leftovers.append(f"branch {branch} exists (git branch -D {branch})")
        if worktree.exists():
            leftovers.append(f"path {worktree} exists (git worktree remove {worktree}, or remove it by hand)")
        partial = f"; left behind: {'; '.join(leftovers)}" if leftovers else ""
        raise PmError(f"git worktree add failed: {exc}{partial}") from exc
    directory = campaign_dir(worktree)
    launcher = directory / "launcher.md"
    try:
        _exclude_handoff(worktree)
        slice_ops.write_pm_gitignore(worktree)
        pm_paths.write_pm_bytes(worktree, launcher, launch.prompt_bytes)
        pm_paths.write_pm_text(worktree, slice_ops.campaign_exclusions_path(worktree), launch.exclusions_text)
    except (OSError, PmError) as exc:
        raise PmError(f"child setup failed ({exc}); {_left_behind(branch, worktree)}") from exc
    return launcher


def sparse_patterns(exclusions: Sequence[str]) -> list[str]:
    """The non-cone sparse patterns that remove a brief's product `exclusions`: `/*`, then one `!/<path>`
    each. `apply_exclusions` sets them and `campaign-preflight` judges and prints them."""
    return ["/*", *(f"!/{path}" for path in exclusions)]


def apply_exclusions(worktree: Path, exclusions: Sequence[str], *, left_behind: str) -> None:
    """Remove a brief's product `exclusions` from `worktree`, when there are
    any, by a non-cone sparse checkout (`sparse_patterns`), then require the
    worktree clean, as setup is; a failure raises `PmError` ending in
    `left_behind`. `campaign-preflight`'s setup trial runs the same code, so
    what it checks is what a launch will do.

    A path the checkout skips is absent from disk, never shown as deleted by
    `git status` or `git diff` (the index marks it skip-worktree), and left
    out of what `lint` and `code-health` copy to the temp dir; an OS read
    denial alone does none of that. In a linked worktree git records the
    sparse state in the worktree's `config.worktree` and sets
    `extensions.worktreeConfig` in the product repository's shared config,
    which outlasts the campaign."""
    if not exclusions:
        return
    patterns = sparse_patterns(exclusions)
    try:
        git_ops.git(worktree, "sparse-checkout", "set", "--no-cone", "--", *patterns)
        dirty = git_ops.meaningful_status_lines(git_ops.git_status_text(worktree))
    except PmError as exc:
        raise PmError(f"the sparse checkout of the brief's exclusions failed ({exc}); {left_behind}") from exc
    if dirty:
        raise PmError(
            f"the sparse checkout of the brief's exclusions left the worktree dirty outside .pm/ ({'; '.join(dirty)}); "
            f"{left_behind}"
        )


def refuse_excluded_paths(worktree: Path, exclusions: Sequence[str], *, left_behind: str) -> None:
    """`PmError` ending in `left_behind` when an excluded path exists in
    `worktree` after setup: the sparse checkout removed it, so the owner's
    setup script made it again, which is a conflict in the brief for the
    owner to resolve. A recreated file identical to the committed one leaves
    `git status` clean (git then clears its skip-worktree bit), so the path
    itself is checked."""
    present = [path for path in exclusions if os.path.lexists(worktree / path)]
    if present:
        raise PmError(
            f"the brief excludes {', '.join(present)}, but the worktree holds it after setup (the setup script "
            f"recreated what the sparse checkout removed); a question to the owner; {left_behind}"
        )


def _run_worktree_setup(launch: _ChildLaunch) -> None:
    """Run the launch's setup script, if any, inside the new worktree.

    `sh` on the script's bytes as read and hashed at the check
    (`run_setup_script`), with the worktree as its working directory, the caller's
    environment less `sessions.SEAT_ENV_DROPPED`, and its own process group; its stdout
    and stderr go straight to `.pm/campaign/setup.log`, so the wait depends
    on the shell exiting and never on a pipe closing, and a log that cannot
    be opened fails the launch before the script runs, because the log is
    the only evidence of what ran. On a timeout (`SETUP_TIMEOUT_SECONDS`),
    or any interruption of the wait, everything still in the script's
    process group is killed before the error propagates; a process that left
    the group is outside this reach, and the message says so. A non-zero
    exit, a timeout, a failure to run at all, or a worktree the script left
    dirty outside `.pm/` (an untracked or modified file a child's own
    clean-worktree check would refuse) fails the launch before any session
    exists, naming the branch and worktree left behind. A job the script
    leaves running in the background after exiting 0 is not killed and is
    outside the dirty check, so a setup script must wait for everything it
    starts.
    """
    if launch.setup is None:
        return
    run_setup_script(
        launch.setup,
        launch.setup_bytes,
        launch.worktree,
        log=campaign_dir(launch.worktree) / "setup.log",
        left_behind=_left_behind(launch.branch, launch.worktree),
    )


def setup_script_problem(content: bytes) -> str | None:
    """Why `content` cannot be a worktree setup script, or None: it must be UTF-8 text with no NUL byte and
    not blank. `launch-child` and `campaign-preflight`'s trial both refuse by it, so a script passes the
    trial exactly when a launch will take it."""
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        return f"is not UTF-8 text ({exc})"
    if "\0" in text:
        return "holds a NUL byte"
    return None if text.strip() else "is blank"


def run_setup_script(script: Path, content: bytes, worktree: Path, *, log: Path, left_behind: str) -> None:
    """Run the setup script `script` inside `worktree` as `_run_worktree_setup` describes:
    output to `log`, own process group, no `sessions.SEAT_ENV_DROPPED`, killed on timeout
    or interruption, and a failure, a timeout or a dirty worktree afterwards
    raises `PmError` ending in `left_behind`. `campaign-preflight` runs the
    same code in a throwaway worktree, so what it checks is what a launch
    will do.

    What runs is `content`, the bytes the caller read and hashed, never
    `script` read again: they go to an anonymous temporary file (unlinked at
    creation, readable by this user alone) passed to `sh` as an open
    descriptor, and `sh -c '. /dev/fd/<n>' <script>` reads them there, so a
    replacement of `script` after its pin was checked cannot run, `$0` names
    `script`, stdin is inherited, no size limit applies, and the script's text
    is in no process's arguments."""
    env = sessions.seat_environ()
    try:
        copy = tempfile.TemporaryFile()
        copy.write(content)
        copy.flush()
        copy.seek(0)
    except OSError as exc:
        raise PmError(f"worktree setup {script} could not be prepared to run ({exc}); {left_behind}") from exc
    try:
        handle = log.open("w", encoding="utf-8")
    except OSError as exc:
        copy.close()
        raise PmError(f"worktree setup log could not be opened at {log} ({exc}); {left_behind}") from exc
    with handle, copy:
        # At least 3, so the redirection of stdout and stderr cannot replace it when this process started with
        # one of them closed and the temporary file took its number.
        try:
            descriptor = fcntl.fcntl(copy.fileno(), fcntl.F_DUPFD_CLOEXEC, 3)
        except OSError as exc:
            raise PmError(f"worktree setup {script} could not be prepared to run ({exc}); {left_behind}") from exc
        try:
            process = subprocess.Popen(
                ["sh", "-c", f". /dev/fd/{descriptor}", str(script)],
                pass_fds=(descriptor,),
                cwd=worktree,
                env=env,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        except OSError as exc:
            raise PmError(f"worktree setup {script} could not run ({exc}); {left_behind}") from exc
        finally:
            os.close(descriptor)
        try:
            returncode = _wait_for_setup(process)
        except subprocess.TimeoutExpired:
            _kill_process_group(process.pid)
            process.wait()
            raise PmError(
                f"worktree setup {script} did not finish in {SETUP_TIMEOUT_SECONDS}s; everything still in its process "
                f"group was killed, and a process that left the group may still be running (output in {log}); "
                f"{left_behind}"
            ) from None
        except BaseException:
            # An interrupt or any other failure of the wait: never leave the
            # script's group running behind a launcher that has gone.
            _kill_process_group(process.pid)
            process.wait()
            raise
    if returncode != 0:
        tail = log_tail(log)
        detail = f": {' | '.join(tail)}" if tail else ""
        raise PmError(f"worktree setup {script} exited {returncode}{detail} (full output in {log}); {left_behind}")
    try:
        dirty = git_ops.meaningful_status_lines(git_ops.git_status_text(worktree))
    except PmError as exc:
        raise PmError(f"worktree setup ran but git status failed afterwards ({exc}); {left_behind}") from exc
    if dirty:
        raise PmError(
            f"worktree setup {script} left the worktree dirty outside .pm/ ({'; '.join(dirty)}); a child PM refuses to "
            f"start on a dirty worktree, so setup must create only git-ignored files; {left_behind}"
        )


def _wait_for_setup(process: subprocess.Popen) -> int:
    """Wait for the setup shell to exit; separate so a test can interrupt the wait."""
    return process.wait(timeout=SETUP_TIMEOUT_SECONDS)


def _kill_process_group(pid: int) -> None:
    """Kill the process group `pid` leads; a group already gone is not an error."""
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def log_tail(log: Path, lines: int = 3) -> list[str]:
    try:
        return log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-lines:]
    except OSError:
        return []


def _exclude_handoff(worktree: Path) -> None:
    """Add `/HANDOFF.md` to the git exclude file `worktree` reads, unless a
    `HANDOFF.md` or `/HANDOFF.md` line is already there, then verify with
    `git check-ignore` that the worktree's root HANDOFF.md is ignored.

    The child PM keeps a HANDOFF.md in its worktree root; untracked and not
    ignored, it is a `??` status line, which fails floor fact 7 at every
    `finalize`. In a linked worktree `.git` is a file, so the path comes from
    git: there it is the main repository's `info/exclude`, shared by every
    worktree and kept after the campaign. Hence the anchored line: an
    unanchored one would hide a `HANDOFF.md` at any depth from the floor, in
    every worktree, for good. A `.gitignore` negation (`!HANDOFF.md`)
    outranks the exclude file, so the line alone proves nothing; the check
    does.
    """
    path = Path(git_ops.git(worktree, "rev-parse", "--git-path", "info/exclude"))
    if not path.is_absolute():
        path = worktree / path
    try:
        existing = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        existing = ""
    lines = existing.splitlines()
    if "HANDOFF.md" not in lines and "/HANDOFF.md" not in lines:
        path.parent.mkdir(parents=True, exist_ok=True)
        separator = "\n" if existing and not existing.endswith("\n") else ""
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{separator}/HANDOFF.md\n")
    if git_ops.git_result(worktree, "check-ignore", "-q", "HANDOFF.md")[0] != 0:
        raise PmError(
            f"HANDOFF.md is not ignored in {worktree} even after the exclude line (an ignore rule overrides it); "
            "a child PM's handoff would fail floor fact 7"
        )


def _start_child_session(launch: _ChildLaunch, launcher: Path) -> None:
    """Start the child's session, mark its server as this child's, write the
    manifest, await readiness and inject the launch pointer.

    For a sandboxed launch the server comes first: the control and temp
    directories, the effective and attach policies written to the control
    directory, the server started under `srt` and verified, the record
    written; the session is then created through that server, so it can
    exist nowhere else. A control directory that appeared after the
    preconditions checked for it belongs to a rival launch on the same
    socket: the launch is refused and nothing of it is touched. Once this
    launch has created the control directory it owns the socket (a rival
    fails at its own creation), and from then on every failure tears down
    what this launch created before it propagates: `sandbox.stop_server`
    once the server has started (it is this launch's own, by
    `start_server`'s refusal of a socket already answering); before that,
    the directories it created and, when `start_server` was interrupted
    before returning (it raises PmError only after killing what it
    started), any server answering on the socket.
    """
    branch, worktree, session, socket = launch.branch, launch.worktree, launch.session, launch.socket
    _recheck_ledger_dir(launch)
    directory = campaign_dir(worktree)
    env = {
        "PM_TMUX_SOCKET": socket,
        "PM_CM_QUESTION_PATH": str(directory / "cm-question.md"),
        "PM_CHILD_RESULT_PATH": str(directory / "child-result.json"),
    }
    if launch.ledger_dir is not None:
        env[ledger_mod.LEDGER_DIR_ENV_VAR] = str(launch.ledger_dir)
    manifest = {
        "socket": socket,
        "session": session,
        "branch": branch,
        "base": launch.base_commit,
        "worktree": str(worktree),
        "launcher": str(launcher),
    }
    control = launch.control_dir
    # What this launch created, and so may remove: the control directory
    # once its `mkdir` succeeded, the temp dir once `make_tmpdir` returned.
    control_created = False
    tmpdir: Path | None = None
    # True while `start_server` may have started `srt` without returning its pid.
    server_pending = False
    srt_pid: int | None = None

    def sandbox_teardown() -> str:
        """Undo the sandbox's server and directories, as far as this launch
        created them; return what happened, for the failure message. Never
        raises."""
        if control is None:
            return ""
        try:
            if srt_pid is not None:
                record = {"srt_pid": srt_pid, "tmpdir": str(tmpdir), "control": str(control)}
                outcome = sandbox_mod.stop_server(socket=socket, record=record)
                remaining = outcome.remaining
                killed = "was killed" if remaining == [] else f"still lists sessions: {', '.join(remaining)}"
                return f"; the sandboxed tmux server {socket} {killed}; {'; '.join(outcome.notes)}"
            notes = []
            if server_pending:
                # The socket is this launch's, so a server answering there is
                # the one the interrupted `srt` started.
                if sessions.server_running(socket, timeout=sandbox_mod.START_DEADLINE_SECONDS):
                    remaining = sessions.kill_server(socket)
                    killed = "was killed" if remaining == [] else f"still lists sessions: {', '.join(remaining)}"
                    notes.append(f"the tmux server the interrupted start left on socket {socket} {killed}")
                else:
                    notes.append(
                        f"no tmux server answered on socket {socket} after the interrupted start; check by hand that "
                        f"no srt is still starting one (pgrep -f {shlex.quote(f'tmux -L {socket}')})"
                    )
            if tmpdir is not None and sandbox_mod.remove_tmpdir(tmpdir):
                notes.append(f"removed sandbox temp dir {tmpdir}")
            if control_created and os.path.lexists(control):
                shutil.rmtree(control)
                notes.append(f"removed sandbox control dir {control}")
            return f"; {'; '.join(notes)}" if notes else ""
        except BaseException as exc:
            # Cleanup must never replace the failure it is cleaning up after.
            return (
                f"; the sandbox teardown failed ({exc}): check tmux -L {socket}, and remove "
                f"{tmpdir or 'the sandbox temp dir'} and {control} by hand"
            )

    if control is not None and launch.base_policy is not None:
        # The control directory is the host's alone: every derived policy
        # denies its root, so nothing inside the sandbox can write a policy a
        # later host-launched srt would read.
        try:
            control.mkdir(parents=True)
        except FileExistsError:
            raise PmError(
                f"sandbox control dir already exists: {control}; another launch on socket {socket} created it after "
                f"this launch's checks, and it was left untouched; {_left_behind(branch, worktree)}"
            ) from None
        except OSError as exc:
            raise PmError(
                f"child sandbox did not start (could not create {control}: {exc}); {_left_behind(branch, worktree)}"
            ) from exc
        control_created = True
        try:
            tmpdir = sandbox_mod.make_tmpdir(socket)
            control_root = control.parent  # <common git dir>/pm-sandbox, which every policy denies
            policy = sandbox_mod.derive_policy(
                launch.base_policy,
                worktree=worktree,
                branch=branch,
                socket=socket,
                tmpdir=tmpdir,
                control_root=control_root,
                pm_inside=True,
                extra_read=[launch.launcher_dir] if launch.launcher_dir is not None else [],
                exclusions=launch.exclusions,
                ledger_dir=launch.ledger_dir,
                campaign_dirs=launch.ledger_campaign_dirs,
            )
            sandbox_mod.check_binaries(policy)
            attach = sandbox_mod.derive_attach_policy(launch.base_policy, socket=socket, control_root=control_root)
            policy_path = control / _POLICY_FILE
            policy_path.write_text(json.dumps(policy, indent=2) + "\n", encoding="utf-8")
            (control / _ATTACH_POLICY_FILE).write_text(json.dumps(attach, indent=2) + "\n", encoding="utf-8")
            started_at = state_mod.utc_now_iso()
            server_pending = True
            try:
                srt_pid, server_pid = sandbox_mod.start_server(
                    socket=socket,
                    policy_path=policy_path,
                    worktree=worktree,
                    tmpdir=tmpdir,
                    log_path=control / _SRT_LOG_FILE,
                )
            except PmError:
                # `start_server` kills what it started before raising one.
                server_pending = False
                raise
            server_pending = False
            sandbox_mod.verify_server(socket=socket, worktree=worktree)
            sandbox_mod.write_record(
                control,
                worktree=str(worktree),
                branch=branch,
                socket=socket,
                tmpdir=str(tmpdir),
                policy=str(launch.sandbox),
                policy_sha256=launch.policy_sha256,
                srt_version=launch.srt_version,
                srt_pid=srt_pid,
                server_pid=server_pid,
                started_at=started_at,
            )
        except BaseException as exc:
            teardown = sandbox_teardown()
            if not isinstance(exc, Exception):
                # An interrupt propagates as itself, carrying what was torn down.
                exc.add_note(f"child sandbox did not start{teardown}; {_left_behind(branch, worktree)}")
                raise
            raise PmError(f"child sandbox did not start ({exc}){teardown}; {_left_behind(branch, worktree)}") from exc

    with _tmux_socket(socket):
        try:
            if control is None:
                sessions.start_session(session, worktree, launch.command, env)
            else:
                sessions.start_session_via_server(socket, session, worktree, launch.command, env)
        except PmError as exc:
            teardown = sandbox_teardown()
            raise PmError(f"child session did not start ({exc}){teardown}; {_left_behind(branch, worktree)}") from exc
        except BaseException as exc:
            # An interrupt or an unexpected error still takes a sandbox down.
            teardown = sandbox_teardown()
            if teardown:
                exc.add_note(f"child session did not start{teardown}; {_left_behind(branch, worktree)}")
            raise
        # The session is live from here. The server is marked as this child's
        # before anything else (stop-child kills only a server carrying the
        # mark), then the manifest is written; any failure after this kills
        # the whole private server, keeping any manifest for stop-child.
        try:
            sessions.set_server_environment(socket, _OWNER_ENV_VAR, str(worktree))
            manifest["launched_at"] = state_mod.utc_now_iso()
            manifest["dossier_commit"] = launch.dossier_commit
            manifest["node_dir"] = str(launch.node_dir) if launch.node_dir is not None else None
            manifest["exclusions"] = list(launch.exclusions)
            if launch.ledger_dir is not None:
                manifest["ledger_dir"] = str(launch.ledger_dir)
            if launch.budget_raise is not None:
                manifest["budget_raise"] = launch.budget_raise
            if control is not None:
                manifest["sandbox"] = {
                    "policy": str(launch.sandbox),
                    "policy_sha256": launch.policy_sha256,
                    "socket": socket,
                    "control_dir": str(control),
                }
            pm_paths.write_pm_text(worktree, manifest_path(worktree), json.dumps(manifest, indent=2) + "\n")
            sessions.wait_until_ready(session, launch.executable, expected_model_display=launch.expected_model_display)
            sessions.send_prompt(session, prompts.render_child_launch_pointer(launcher))
        except BaseException as exc:
            # Best-effort cleanup that must never replace the failure it is
            # cleaning up after. The pane is captured first: it holds the
            # dialog or error that made the launch fail.
            pane_path = directory / "pane.txt"
            try:
                pm_paths.write_pm_text(worktree, pane_path, sessions.capture_text(session))
                pane_note = f"its pane was captured to {pane_path}"
            except BaseException as capture_exc:
                pane_note = f"its pane could not be captured to {pane_path} ({capture_exc})"
            if control is not None:
                # A sandboxed server goes with its temp and control directories.
                teardown = sandbox_teardown()
                if not isinstance(exc, Exception):
                    exc.add_note(
                        f"child launch failed after its session started; {pane_note}{teardown}; "
                        f"{_left_behind(branch, worktree)}"
                    )
                    raise
                raise PmError(
                    f"child launch failed after its session started ({exc}); {pane_note}{teardown}; "
                    f"{_left_behind(branch, worktree)}"
                ) from exc
            try:
                remaining: list[str] | None = sessions.kill_server(socket)
            except BaseException:
                remaining = None
            if not isinstance(exc, Exception):
                raise
            killed = "was killed" if remaining == [] else "could not be confirmed killed"
            raise PmError(
                f"child launch failed after its session started ({exc}); {pane_note}; the tmux server {socket} "
                f"{killed}; {_left_behind(branch, worktree)}"
            ) from exc


# --- wait-child -----------------------------------------------------------------


@dataclass
class WaitChildOutcome:
    session: str
    running: bool
    result_present: bool
    result_status: str | None
    question_present: bool
    question_text: str | None
    dialog_markers: dict[str, Any]
    tail: str
    elapsed_seconds: float
    # True when a requested wait elapsed with no session-death, result,
    # question, or dialog-marker signal.
    no_signal: bool
    runs: list[ChildRun]
    # Why the run list is empty when it could not be read at all.
    runs_error: str | None = None
    pane_live_error: str | None = None


def _result_status(worktree: Path, path: Path) -> str | None:
    try:
        data = json.loads(pm_paths.read_pm_text(worktree, path))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    status = data.get("status") if isinstance(data, dict) else None
    return status if isinstance(status, str) else None


def wait_child(worktree: Path, *, wait: float | None = None, seen_markers: Sequence[str] = ()) -> WaitChildOutcome:
    """`observe`'s loop for a child, without run state: evidence, never a decision.

    Polls every two seconds, writing the visible pane to `pane-live.txt` on
    each poll, and returns early only on session death, `child-result.json`
    or `cm-question.md` appearing, or a dialog marker on the visible pane —
    never on a pane change, which a working TUI produces constantly. A marker
    whose matched literal equals one of `seen_markers` does not end the wait
    (any other marker does) but is still reported on return. Without `wait` it
    polls once. Once the manifest has loaded nothing here raises
    for an ordinary failure: a read that fails is reported in the outcome
    instead. The one exception is a symlink, hard link or non-regular file
    planted under `.pm/` at `child-result.json` or `cm-question.md`: the
    guarded probe (`pm_paths.pm_file_present`) raises PmError naming it,
    because a path the sandbox can write must not be read through a link.
    """
    worktree = worktree.expanduser().resolve()
    manifest = load_manifest(worktree)
    session = manifest["session"]
    directory = campaign_dir(worktree)
    pane_live_path = directory / "pane-live.txt"
    result_path = directory / "child-result.json"
    question_path = directory / "cm-question.md"
    try:
        capture = pm_paths.read_pm_text(worktree, pane_live_path, errors="replace")
    except (OSError, PmError):
        capture = ""
    pane_live_error: str | None = None

    with _tmux_socket(manifest["socket"]):
        start = time.monotonic()
        deadline = start + wait if wait else None
        while True:
            observation = sessions.scan_visible_pane(session)
            if observation.capture is not None:
                # A dead session or failed capture provides no new screen;
                # the last good capture stays as the evidence.
                capture = observation.capture
                try:
                    pm_paths.write_pm_text(worktree, pane_live_path, capture)
                    pane_live_error = None
                except (OSError, PmError) as exc:
                    pane_live_error = str(exc)
            dialog_markers = observation.dialog_markers
            running = sessions.session_exists(session)
            if (
                sessions.unseen_markers(dialog_markers, seen_markers)
                or not running
                or pm_paths.pm_file_present(worktree, result_path)
                or pm_paths.pm_file_present(worktree, question_path)
            ):
                break
            remaining = deadline - time.monotonic() if deadline is not None else 0.0
            if remaining <= 0:
                break
            time.sleep(min(_WAIT_POLL_SECONDS, remaining))
        elapsed_seconds = time.monotonic() - start

    result_present = pm_paths.pm_file_present(worktree, result_path)
    question_present = pm_paths.pm_file_present(worktree, question_path)
    no_signal = (
        bool(wait)
        and running
        and not result_present
        and not question_present
        and not sessions.unseen_markers(dialog_markers, seen_markers)
    )
    runs, runs_error = _runs_or_error(worktree)
    return WaitChildOutcome(
        session=session,
        running=running,
        result_present=result_present,
        result_status=_result_status(worktree, result_path) if result_present else None,
        question_present=question_present,
        question_text=slice_ops.read_question_head(worktree, question_path) if question_present else None,
        dialog_markers=dialog_markers,
        tail="\n".join(capture.splitlines()[-_TAIL_LINES:]),
        elapsed_seconds=elapsed_seconds,
        no_signal=no_signal,
        runs=runs,
        runs_error=runs_error,
        pane_live_error=pane_live_error,
    )


# --- answer-child ---------------------------------------------------------------


@dataclass
class AnswerChildOutcome:
    # The file the pointer names: the answer, the follow-up or the note.
    answer_path: Path
    # None for a note, which answers no question.
    question_archived_path: Path | None = None
    # The answer a follow-up or a re-send belongs to; None for a note.
    answer_number: int | None = None
    # False when the pane did not change after the pointer's Enter (see `sessions.Delivery`).
    delivered: bool = True


def answer_child(
    worktree: Path,
    *,
    text: str | None = None,
    redeliver: bool = False,
    follow_up: str | None = None,
    note: str | None = None,
) -> AnswerChildOutcome:
    """Deliver the CM's answer to the child's open `cm-question.md`, re-send the last one, follow it up, or send a note.

    With `text`: refused, before any file is touched, with no live session, no
    open question, a completion file already present, or blank text. Delivery
    is `slice_ops.deliver_answer` with the `cm-` prefix — the helper behind
    `pm answer`, with its numbering and its failure handling.

    With `redeliver` (and no other mode): re-sends the pointer for the
    highest-numbered `cm-answer-<n>.md` through `sessions.send_line` and writes
    nothing. Refused with no live session, an open `cm-question.md` (a newer
    question the answer does not address), a completion file, or no answer file.

    With `follow_up` (and no other mode): a further message to a question
    already answered, for a child that acted on a partial answer. One answer
    per question is the contract, so the message is a new file,
    `cm-answer-<n>-followup-<k>.md`, never a second `cm-answer-<n>.md`; it
    leaves `--redeliver` and the answer numbering alone. Refused, before any
    file is touched, with no live session, an open `cm-question.md` (answer it
    with `text`), a completion file, blank text, or no answer to follow up.
    A follow-up that did not land is sent again as another `follow_up`, not
    with `redeliver`, which re-sends the answer and not the follow-ups.

    With `note` (and no other mode): a message that answers no question, for a
    child that is waiting on something that will not signal. It is a new file,
    `cm-note-<k>.md`, numbered apart from the answers, and the pointer names
    it. Refused, before any file is touched, with no live session, an open
    `cm-question.md` (answer it with `text`), a completion file, or blank text.
    """
    if [text is not None, redeliver, follow_up is not None, note is not None].count(True) != 1:
        raise PmError(
            "answer-child takes exactly one of --text (answer the open question), --redeliver, --follow-up and --note"
        )
    worktree = worktree.expanduser().resolve()
    manifest = load_manifest(worktree)
    session = manifest["session"]
    directory = campaign_dir(worktree)
    question_path = directory / "cm-question.md"
    result_path = directory / "child-result.json"
    with _tmux_socket(manifest["socket"]):
        if not sessions.session_exists(session):
            raise PmError(f"no live child session {session} on tmux server {manifest['socket']}")
        if redeliver:
            return _redeliver_answer(worktree, directory, session)
        if follow_up is not None:
            return _follow_up_answer(worktree, directory, session, follow_up)
        if note is not None:
            return _note_child(worktree, directory, session, note)
        assert text is not None
        if not pm_paths.pm_file_present(worktree, question_path):
            raise PmError(f"no open child question: {question_path} does not exist")
        _refuse_if_child_finished(worktree, result_path)
        if not text.strip():
            raise PmError("--text answer must be non-empty (there is nothing to deliver)")
        answer_path, archived_path, number, delivery = slice_ops.deliver_answer(
            worktree, directory, "cm-", session, text
        )
    return AnswerChildOutcome(
        answer_path=answer_path,
        question_archived_path=archived_path,
        answer_number=number,
        delivered=bool(delivery.confirmed),
    )


def _refuse_if_child_finished(worktree: Path, result_path: Path) -> None:
    if pm_paths.pm_file_present(worktree, result_path):
        raise PmError(
            f"the child has written its completion file ({result_path}); a message cannot reach a finished run"
        )


def _redeliver_answer(worktree: Path, directory: Path, session: str) -> AnswerChildOutcome:
    """Re-send the pointer for the highest-numbered answer; `answer_child` has checked the session."""
    question_path = directory / "cm-question.md"
    if pm_paths.pm_file_present(worktree, question_path):
        raise PmError(
            f"{question_path} is open: a newer question is waiting for an answer, not a re-send of the last one"
        )
    _refuse_if_child_finished(worktree, directory / "child-result.json")
    matches = (_ANSWER_FILE_RE.match(path.name) for path in directory.glob("cm-answer-*.md"))
    numbers = [int(match.group(1)) for match in matches if match]
    if not numbers:
        raise PmError(f"no answer to re-send: {directory} holds no cm-answer-<n>.md")
    number = max(numbers)
    answer_path = directory / f"cm-answer-{number}.md"
    if not pm_paths.pm_file_present(worktree, answer_path):
        raise PmError(f"no answer to re-send: {answer_path} is not a regular file")
    delivery = sessions.send_line(session, prompts.render_answer_pointer(answer_path))
    return AnswerChildOutcome(
        answer_path=answer_path,
        question_archived_path=directory / f"cm-question-{number}.md",
        answer_number=number,
        delivered=bool(delivery.confirmed),
    )


def _follow_up_answer(worktree: Path, directory: Path, session: str, text: str) -> AnswerChildOutcome:
    """Write and send a follow-up to the highest-numbered answer; `answer_child` has checked the session."""
    question_path = directory / "cm-question.md"
    if pm_paths.pm_file_present(worktree, question_path):
        raise PmError(
            f"{question_path} is open: a new question is waiting, answer it with --text rather than a follow-up"
        )
    _refuse_if_child_finished(worktree, directory / "child-result.json")
    if not text.strip():
        raise PmError("--follow-up text must be non-empty (there is nothing to deliver)")
    names = [path.name for path in directory.glob("cm-answer-*.md")]
    answers = [int(match.group(1)) for match in map(_ANSWER_FILE_RE.match, names) if match]
    if not answers:
        raise PmError(f"no answer to follow up: {directory} holds no cm-answer-<n>.md")
    number = max(answers)
    if not pm_paths.pm_file_present(worktree, directory / f"cm-answer-{number}.md"):
        raise PmError(f"no answer to follow up: {directory / f'cm-answer-{number}.md'} is not a regular file")
    followups = [
        int(match.group(2)) for match in map(_FOLLOWUP_FILE_RE.match, names) if match and int(match.group(1)) == number
    ]
    follow_up_path = directory / f"cm-answer-{number}-followup-{max(followups, default=0) + 1}.md"
    pointer = prompts.render_answer_pointer(follow_up_path)
    delivery = _write_and_send_pointer(worktree, session, follow_up_path, text, pointer, "follow-up")
    return AnswerChildOutcome(
        answer_path=follow_up_path,
        question_archived_path=directory / f"cm-question-{number}.md",
        answer_number=number,
        delivered=bool(delivery.confirmed),
    )


def _write_and_send_pointer(
    worktree: Path, session: str, path: Path, text: str, pointer: str, label: str
) -> sessions.Delivery:
    """Write `text` exclusively to `path`, then send `pointer` (one line naming it) into the child's session.

    `label` names the kind of file in the numbering error. A pointer typed but
    not submitted keeps the file, which the typed line names; any other send
    failure removes it, so its number stays free.
    """
    try:
        pm_paths.write_pm_text(worktree, path, text, exclusive=True)
    except FileExistsError as exc:
        raise PmError(f"{path} already exists; the {label} numbering is off — read the files by hand") from exc
    try:
        return sessions.send_line(session, pointer)
    except TypedNotSubmitted:
        # The pointer is typed in the child's input line: removing the file it
        # names would leave it dangling (the rule `deliver_answer` follows).
        raise
    except PmError:
        # Nothing was typed, so the file points nowhere the child will look;
        # removing it keeps the next number free.
        path.unlink(missing_ok=True)
        raise


def _note_child(worktree: Path, directory: Path, session: str, text: str) -> AnswerChildOutcome:
    """Write and send a note to the child; `answer_child` has checked the session."""
    question_path = directory / "cm-question.md"
    if pm_paths.pm_file_present(worktree, question_path):
        raise PmError(f"{question_path} is open: a question is waiting, answer it with --text rather than a note")
    _refuse_if_child_finished(worktree, directory / "child-result.json")
    if not text.strip():
        raise PmError("--note text must be non-empty (there is nothing to deliver)")
    names = [path.name for path in directory.glob("cm-note-*.md")]
    notes = [int(match.group(1)) for match in map(_NOTE_FILE_RE.match, names) if match]
    note_path = directory / f"cm-note-{max(notes, default=0) + 1}.md"
    delivery = _write_and_send_pointer(
        worktree, session, note_path, text, prompts.render_note_pointer(note_path), "note"
    )
    return AnswerChildOutcome(answer_path=note_path, delivered=bool(delivery.confirmed))


# --- stop-child -----------------------------------------------------------------


@dataclass(frozen=True)
class LeftoverProcess:
    pid: int
    started: str
    command: str


_PS_TIMEOUT_SECONDS = 10
_PS_COMMAND = ["ps", "-axww", "-o", "pid=,ppid=,lstart=,command="]
# `pid ppid lstart command`, `lstart` being five words as in "Tue Dec 15 19:40:12 2026".
_PS_ROW_RE = re.compile(r"^\s*([0-9]+)\s+([0-9]+)\s+(\S+\s+\S+\s+\S+\s+\S+\s+\S+)\s+(.*)$", re.ASCII)


def find_leftover_processes(paths: Sequence[str]) -> tuple[list[LeftoverProcess], str | None]:
    """The processes whose command line names one of `paths`, and why the
    scan could not be made (None when it was).

    A heuristic, and the only layer here: a process that outlives its child
    (a test's stand-in step, say) has left no record the toolkit holds, so the
    process table is searched for the node worktree's path and the sandbox
    temp dir's. A path
    counts only as a whole path (not a prefix of a longer name), so one node's
    path does not name another's. This process and its ancestors are never
    listed, since the shell that ran `stop-child` names the worktree too.
    Nothing is signalled: whether a match is the child's is the CM's call.
    Fails soft: a `ps` that is missing, denied or hangs gives an error text,
    never an exception.
    """
    if not paths:
        return [], None
    try:
        done = subprocess.run(
            _PS_COMMAND,
            capture_output=True,
            text=True,
            # Any process on the machine may hold a byte that is not text.
            errors="replace",
            timeout=_PS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], f"ps could not be run: {exc}"
    if done.returncode != 0:
        return [], f"ps exited {done.returncode}: {(done.stderr.strip() or 'no output')[:200]}"
    rows: dict[int, tuple[int, str, str]] = {}
    for line in done.stdout.splitlines():
        row = _PS_ROW_RE.match(line)
        if row is not None:
            rows[int(row.group(1))] = (int(row.group(2)), row.group(3), row.group(4))
    if not rows:
        return [], "ps listed no process"
    excluded: set[int] = set()
    pid = os.getpid()
    while pid in rows and pid not in excluded:
        excluded.add(pid)
        pid = rows[pid][0]
    excluded.add(os.getpid())
    # A whole path: it opens the text, follows white space, a quote, `=`, `:` or the `\012` that `ps` prints
    # for a newline, and is not followed by a character that goes on to name another directory (`wt-2`,
    # `wt+audit`, `wt.bak`, `wt_old`). A comma after it is left to the heuristic: `wt,audit/` matches.
    pattern = re.compile(
        "|".join(f"(?:^|(?<=[\\s'\":=])|(?<=\\\\012)){re.escape(path)}(?![\\w.+-])" for path in dict.fromkeys(paths)),
        re.MULTILINE,
    )
    found = [
        LeftoverProcess(pid=pid, started=started, command=command)
        for pid, (_ppid, started, command) in sorted(rows.items())
        if pid not in excluded and pattern.search(command)
    ]
    return found, None


@dataclass
class StopChildOutcome:
    session: str
    socket: str
    was_running: bool
    pane_path: Path
    # True when the session was gone and an earlier `pane.txt` was kept.
    pane_kept: bool
    # Set when the pane capture itself could not be written.
    pane_error: str | None
    reviewer_pgids: list[int]
    # True when the re-probe after the kill found no server on the socket;
    # otherwise `remaining` holds the sessions still listed there.
    server_gone: bool
    remaining: list[str]
    runs_error: str | None = None
    # Set when the post-kill probe failed: the kill is then unconfirmed, and
    # `server_gone` is False with `remaining` empty.
    kill_error: str | None = None
    # For a sandboxed child: what the teardown found and did (`sandbox.tear_down`),
    # and why it did not run or failed, when it did not complete.
    sandbox_teardown: sandbox_mod.TeardownOutcome | None = None
    sandbox_error: str | None = None
    # With `--archive`: the archive's lines (`archive.ArchiveOutcome.lines`,
    # the steps that completed, also when it stopped part-way), why it did not
    # complete, and the worktree removal that follows a complete archive and
    # teardown. `branch` is the node branch, which the removal keeps.
    archive_requested: bool = False
    archive_lines: list[str] = field(default_factory=list)
    archive_error: str | None = None
    branch: str | None = None
    worktree_removed: Path | None = None
    worktree_error: str | None = None
    # Processes still running whose command line names the node worktree or,
    # for a sandboxed child, its temp dir (`find_leftover_processes`), what
    # was searched for in words, and why the scan could not be made.
    leftover: list[LeftoverProcess] = field(default_factory=list)
    leftover_scope: str = "the node worktree"
    leftover_error: str | None = None

    @property
    def archive_completed(self) -> bool:
        """True without `--archive`; with it, only when the archive completed
        and the worktree was removed (and pruned)."""
        if not self.archive_requested:
            return True
        return self.archive_error is None and self.worktree_error is None and self.worktree_removed is not None

    @property
    def sandbox_notes(self) -> list[str]:
        """One line per teardown step (`TeardownOutcome.notes`), for printing."""
        return self.sandbox_teardown.notes if self.sandbox_teardown is not None else []

    @property
    def sandbox_stopped(self) -> bool:
        """False when a sandbox teardown was skipped or failed, or left
        anything up (`TeardownOutcome.left`: a session, `srt`, the control
        directory). A temp dir left under another `TMPDIR` is not among them,
        as in a Mode B run end: a retry under this `TMPDIR` cannot remove it,
        so its note names it for the operator."""
        teardown = self.sandbox_teardown
        if self.sandbox_error is not None:
            return False
        return teardown is None or not teardown.left


def stop_child(worktree: Path, archive: Path | None = None) -> StopChildOutcome:
    """Capture the child's full pane, report its recorded reviewers, kill its
    private tmux server and tear down its sandbox, if it has one; a sandbox
    left up makes `stop-child` exit non-zero. Safe to re-run: with the
    session already gone, an existing `pane.txt` is kept rather than
    overwritten, and nothing here needs the server to have been running.

    With `archive`, a results root, the stopped child is archived
    (`archive.archive_child`) once its server is confirmed gone and before
    the sandbox teardown, which would remove the sandbox temp dir the
    archive copies (the record's temp dir, else `sandbox.run_tmpdir` of the
    socket, when it exists). An archive that does not complete is recorded
    on the outcome, the teardown is then skipped so that temp dir survives
    for a re-run, and the worktree is kept. After a complete archive and a
    complete teardown, the worktree is removed with `git worktree remove
    --force` from the product repository (the archive's removal rule is
    what permits `--force`), then `git worktree prune` drops any stale
    entry a product gate left; the node branch is kept.

    The manifest sits in the child's own worktree, so the server it names is
    checked rather than trusted, before anything is captured or killed.
    Ownership is proved by the launch-time server mark: a live server whose
    `PM_CHILD_WORKTREE` is not this worktree (or is unset) is refused, which
    covers a reused socket now hosting a different child's server. The mark
    is `launch-child`'s `PM_CHILD_WORKTREE=<worktree>` in the server's global
    environment (mechanical), so it belongs to the server, not to the child's
    session: it outlives that session, and a dead child's orphaned `pm-*`
    Developers can still be cleaned up. It guards against stale manifests and
    reused sockets, not against a hostile child: every session on the server
    can read and rewrite it (it is a worktree path, not a secret). A server with no sessions and no
    mark is already gone, and the kill below is a no-op. After that, a
    server hosting any session not named `campaign-*` or `pm-*` — an
    operator's own, say — is refused too, and so is one that cannot be
    listed or whose mark cannot be read.

    Reviewers the child commissioned run in their own process groups,
    outside its tmux server, so `kill-server` does not reach them; their
    group ids are read tokenlessly from the child's `run.json` files and
    returned for a by-hand check. Nothing here signals them.

    A sandboxed child is one whose manifest has a `sandbox` block, or whose
    control directory exists. That directory is derived, never read from the
    manifest: `<common git dir of the worktree>/pm-sandbox/<socket>`. A child
    with no `sandbox` block whose socket name the sandbox refuses (a control
    character, say) can never have been sandboxed, and is stopped as an
    unsandboxed one. The record in the control directory is host-written
    (nothing inside the sandbox can write under the control root), so one
    naming another worktree or socket, which is what a manifest pointed at
    another child's socket meets, is refused before anything is captured or
    killed. After a confirmed kill the sandbox goes through `sandbox.tear_down`,
    the teardown a Mode B run end shares: the recorded `srt` waited for, the
    record's temp directory and the control directory removed, and the
    control root once nothing else is left in it. With no record (an earlier
    stop removed it, or a launch never wrote it) the sandbox is torn down
    from what `launch-child` created, the temp dir `make_tmpdir` names and
    the control directory, each reported gone when it already is; such a
    control directory is checked by the server mark alone. The control
    directory and its record are kept while a session is listed or `srt`
    still runs, so a re-run sees what is left and exits non-zero until it
    has gone. A record's temp dir under another `TMPDIR` is left in place
    with a note and does not make the stop exit non-zero, as in a Mode B
    run end: the control directory goes, so a re-run under the record's
    `TMPDIR` removes the temp dir, while one under this `TMPDIR` finds no
    record and cannot see it; the note asks the operator. A control
    directory whose record cannot be read is checked by the server mark
    alone, the server captured and killed as usual, and the directory left
    in place, with the command that removes it by hand.

    Last, once the kill, the archive and the teardown are done, the process
    table is scanned (`find_leftover_processes`) for processes whose command
    line names the worktree or the sandbox temp dir, and they are returned
    for the CM to judge; none is signalled and the stop's exit status ignores
    the scan.
    """
    given = worktree.expanduser()
    worktree = given.resolve()
    manifest = load_manifest(worktree)
    session = manifest["session"]
    socket = manifest["socket"]
    try:
        common: Path | None = Path(
            git_ops.git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
        ).resolve()
        common_error = None
    except PmError as exc:
        common, common_error = None, str(exc)
    control: Path | None = None
    if common is not None:
        try:
            control = sandbox_mod.control_dir(common, socket)
        except PmError:
            # A socket name the sandbox refuses can never have been sandboxed.
            if "sandbox" in manifest:
                raise
    sandboxed = "sandbox" in manifest or (control is not None and os.path.lexists(control))
    record: dict[str, Any] | None = None
    # Set when the control directory exists but holds no readable record.
    record_error: str | None = None
    if sandboxed:
        if control is None:
            raise PmError(
                f"the child's manifest records a sandbox, but its control directory cannot be derived from {worktree} "
                f"({common_error}); refusing to kill the server"
            )
        if os.path.lexists(control / sandbox_mod.RECORD_NAME):
            try:
                record = sandbox_mod.read_record(control)
            except PmError as exc:
                # Nothing to check here, so the server mark below is the
                # ownership proof, and nothing is removed.
                record_error = str(exc)
            if record is not None and (record.get("worktree") != str(worktree) or record.get("socket") != socket):
                remedy = ""
                if "sandbox" not in manifest:
                    remedy = (
                        f"; this child's manifest records no sandbox, so {control} is left by an earlier sandboxed "
                        f"child on socket {socket}: once no server of that child runs there, remove it by hand "
                        f"(rm -rf {shlex.quote(str(control))}) and re-run stop-child"
                    )
                raise PmError(
                    f"the sandbox record in {control} names worktree {record.get('worktree')!r} on socket "
                    f"{record.get('socket')!r}, not {worktree} on {socket}; refusing to kill the server{remedy}"
                )
    listed = sessions.list_sessions_on(socket)
    owner = sessions.server_environment(socket, _OWNER_ENV_VAR, timeout=sandbox_mod.PROBE_TIMEOUT_SECONDS)
    if (listed or owner is not None) and owner != str(worktree):
        raise PmError(
            f"tmux server {socket} was not launched for {worktree} (it carries "
            f"{_OWNER_ENV_VAR}={owner if owner is not None else 'nothing'}); refusing to kill the server"
        )
    bystanders = [name for name in listed if not _OWNED_SESSION_RE.match(name)]
    if bystanders:
        raise PmError(
            f"tmux server {socket} hosts sessions this child does not own: {', '.join(bystanders)}; "
            "refusing to kill the server"
        )
    # What a process that outlived the child would name: the worktree and, for
    # a sandboxed child, its temp dir, each as given and as resolved.
    leftover_paths = _spellings(worktree, given)
    leftover_scope = "the node worktree"
    if sandboxed:
        tmpdir = _archive_tmpdir(socket, record)
        if tmpdir is None:
            try:
                tmpdir = sandbox_mod.run_tmpdir(socket)
            except (PmError, OSError):
                tmpdir = None
        if tmpdir is not None:
            leftover_paths += _spellings(tmpdir)
            leftover_scope += " or its sandbox temp dir"
    pane_path = campaign_dir(worktree) / "pane.txt"
    pane_error: str | None = None
    # Bound before the try: a refused pane.txt raises from the presence check.
    pane_kept = False
    with _tmux_socket(socket):
        was_running = sessions.session_exists(session)
        # A re-run against a server already gone would overwrite the first
        # stop's capture with capture_text's placeholder; keep the evidence.
        # A refused (planted-link) pane.txt is reported as the capture's
        # error, never allowed to abort the stop before the server is killed.
        try:
            pane_kept = not was_running and pm_paths.pm_file_present(worktree, pane_path)
            if not pane_kept:
                pm_paths.write_pm_text(worktree, pane_path, sessions.capture_text(session))
        except (OSError, PmError) as exc:
            pane_error = str(exc)
    runs, runs_error = _runs_or_error(worktree)
    pgids = sorted({pgid for run in runs for pgid in run.reviewer_pgids})
    kill_error: str | None = None
    try:
        remaining = sessions.kill_server(socket)
    except PmError as exc:
        # The reviewer groups above are already read; do not lose them.
        kill_error = str(exc)
        remaining = []
    server_gone = kill_error is None and not remaining
    archive_lines: list[str] = []
    archive_error: str | None = None
    if archive is not None:
        if not server_gone:
            archive_error = "the server was not confirmed gone, so nothing was archived; re-run stop-child"
        else:
            try:
                archived = archive_mod.archive_child(worktree, manifest, archive, _archive_tmpdir(socket, record))
                archive_lines = archived.lines
            except archive_mod.ArchiveIncomplete as exc:
                archive_lines, archive_error = exc.outcome.lines, str(exc)
            except (PmError, OSError) as exc:
                archive_error = str(exc)
    teardown: sandbox_mod.TeardownOutcome | None = None
    sandbox_error: str | None = None
    if sandboxed and control is not None:
        if archive_error is not None:
            sandbox_error = (
                "skipped: the archive did not complete, so the sandbox temp dir and "
                f"{control} were kept for a re-run of stop-child --archive"
            )
        elif not server_gone:
            sandbox_error = (
                f"the server was not confirmed gone, so its sandbox temp dir and {control} were left in place; "
                "re-run stop-child"
            )
        elif record_error is not None:
            sandbox_error = (
                f"no readable sandbox record in {control} ({record_error}), so nothing of the sandbox was removed; "
                f"once no server runs on socket {socket}, remove it by hand: rm -rf {shlex.quote(str(control))}"
            )
        else:
            try:
                teardown = sandbox_mod.tear_down(socket=socket, control=control, record=record)
            except (PmError, OSError) as exc:
                sandbox_error = str(exc)
    worktree_removed: Path | None = None
    worktree_error: str | None = None
    if archive is not None and archive_error is None:
        if sandbox_error is not None or (teardown is not None and teardown.left):
            worktree_error = "the sandbox was not torn down, so the worktree was kept; re-run stop-child --archive"
        else:
            worktree_removed, worktree_error = _remove_worktree(worktree)
    # Last, so what the teardown and the kill ended is not listed.
    leftover, leftover_error = find_leftover_processes(leftover_paths)
    return StopChildOutcome(
        session=session,
        socket=socket,
        was_running=was_running,
        pane_path=pane_path,
        pane_kept=pane_kept,
        pane_error=pane_error,
        reviewer_pgids=pgids,
        server_gone=server_gone,
        remaining=remaining,
        runs_error=runs_error,
        kill_error=kill_error,
        sandbox_teardown=teardown,
        sandbox_error=sandbox_error,
        archive_requested=archive is not None,
        archive_lines=archive_lines,
        archive_error=archive_error,
        branch=manifest["branch"],
        worktree_removed=worktree_removed,
        worktree_error=worktree_error,
        leftover=leftover,
        leftover_scope=leftover_scope,
        leftover_error=leftover_error,
    )


def _spellings(*paths: Path) -> list[str]:
    """Each absolute path as given and as resolved, once, with macOS's
    `/private` alias (`/var/folders/...` and `/private/var/folders/...`, `/tmp/...`)
    added only where it names the same directory, so `/private/work/x` never
    searches for `/work/x` and Linux gains no alias. A relative spelling (`.`)
    is never searched: it names no directory a command line could be told apart by."""
    found: dict[str, None] = {}
    for path in paths:
        for spelling in (str(path), str(path.resolve())):
            if not os.path.isabs(spelling) or spelling == "/":
                continue
            found[spelling] = None
            if spelling.startswith("/private/"):
                alias = spelling.removeprefix("/private")
            elif spelling.startswith(("/var/", "/tmp/", "/etc/")):
                alias = "/private" + spelling
            else:
                continue
            if os.path.realpath(alias) == os.path.realpath(spelling):
                found[alias] = None
    return list(found)


def _archive_tmpdir(socket: str, record: dict[str, Any] | None) -> Path | None:
    """The sandbox temp dir to archive: the host-written record's, else the
    one `launch-child` would have made for `socket` (`sandbox.run_tmpdir`)
    when it exists; None when neither names one (an unsandboxed child)."""
    if record is not None and isinstance(record.get("tmpdir"), str) and record["tmpdir"]:
        return Path(record["tmpdir"])
    try:
        tmpdir = sandbox_mod.run_tmpdir(socket)
    except (PmError, OSError):
        return None
    return tmpdir if os.path.lexists(tmpdir) else None


def _remove_worktree(worktree: Path) -> tuple[Path | None, str | None]:
    """`git worktree remove --force <worktree>`, then `git worktree prune`,
    both run in the product repository's main worktree (the first entry
    `git worktree list` gives), never in the worktree being removed; the
    branch is kept. (removed worktree or None, why not or None); a prune
    that fails after the removal is reported, with the worktree named as
    removed."""
    code, listing, err = git_ops.git_result(worktree, "worktree", "list", "--porcelain")
    first = listing.splitlines()[0] if code == 0 and listing else ""
    if not first.startswith("worktree "):
        return None, f"the product repository could not be found from {worktree}: {err.strip() or 'no worktree list'}"
    repo = Path(first.removeprefix("worktree "))
    code, _out, err = git_ops.git_result(repo, "worktree", "remove", "--force", str(worktree))
    if code != 0:
        return None, f"git worktree remove --force {worktree} failed: {err.strip() or 'no output'}"
    code, _out, err = git_ops.git_result(repo, "worktree", "prune")
    if code != 0:
        return worktree, f"git worktree prune in {repo} failed: {err.strip() or 'no output'}"
    return worktree, None
