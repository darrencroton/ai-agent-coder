"""`campaign-preflight`: the mechanical half of a campaign's reconcile.

Everything a Campaign Manager (CM) or an owner can check about a campaign
before any session exists, read from the dossier's `brief.md` and the
product repository, with no run and no token. The CM runs it first at every
reconcile, with the owner's digest; the owner runs it before the first
launch. Each check passes, fails with what to do, or is a note for a human
(harness trust cannot be checked from here). A failure is a question to the
owner, never something the CM fixes in the dossier. The pin lines it reads
are the ones `references/dossier-template.md` shows.

Owner mode (`owner=True`, `--owner`) is the owner's pre-launch reading of the
same checks. What is merely not done yet (the dossier's repository and first
commit, its changed owner files, the integration branch and checkout, the
node worktree parent and the results root, the dossier's own ignore rules, and
ref packing off when a sandbox is pinned) is a `todo`, a `Check` that carries
the action `--commit` runs, instead of a failure; the checks that
read the integration head read the pinned base while the branch is absent;
and an uncommitted owner file does not put the owner's files in doubt. Every
other check, and every check without `owner`, is as strict as ever, and the
todos are appended in the order their actions must run, the dossier's commit
last. `read_launcher` reads the campaign launcher the owner fills, so the
owner types no path or harness.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePosixPath

from . import PmError
from . import budget
from . import campaign
from . import git_ops
from . import profiles
from . import sandbox

# A placeholder is any `<…>` outside a code span, or, inside one, an
# UPPER_CASE token or one with whitespace: `campaign/<id>/<node>` is campaign
# vocabulary, `<SPEND_LIMIT>` and `<spend limit>` are blanks the owner left.
ANGLE = re.compile(r"<[^<>\n]+>")
CODE_SPAN = re.compile(r"```.*?```|`[^`\n]*`", re.S)
SHA256 = re.compile(r"SHA-256 `([0-9a-f]{64})`")
BASE = re.compile(r"^\s*-\s+[^\n]*?campaign base: `([^`]+)` at `([0-9a-f]{7,40})`", re.IGNORECASE | re.M)
BACKTICKED = re.compile(r"`([^`]+)`")
# A pin line: `<name>` … SHA-256 `<digest>`, the name being the last code span
# before the digest. A list item opening "Previous" is history, not a pin
# (the rule `_pin_line` applies to the policy pin).
PIN_LINE = re.compile(r"`([^`\n]+)`[^`\n]*?SHA-256 `([0-9a-f]{64})`")
HISTORICAL_ITEM = re.compile(r"^\s*-\s+previous\b", re.I)
# The dossier template's `- Campaign toolkit: <checkout path> at `<commit>``.
TOOLKIT_PIN = re.compile(r"^\s*-\s+campaign toolkit:[^\n]*?`([0-9a-f]{7,40})`", re.I | re.M)
TOOLKIT_LINE = re.compile(r"^\s*-\s+campaign toolkit:", re.I | re.M)
# The owner's files: brief.md always; the others only when present (the
# brief's own sections say whether each is required).
OWNER_FILES = ("brief.md", "setup.sh", sandbox.DOSSIER_POLICY_NAME)


@dataclass
class Check:
    name: str
    passed: bool | None  # None: a note for a human, or a todo (see `action`); neither pass nor fail
    detail: str = ""  # a failure's fix; a todo's description of its action
    action: Callable[[], None] | None = None  # a todo: what `--commit` runs to close the gap


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def placeholders(brief: str) -> list[str]:
    found = set(ANGLE.findall(CODE_SPAN.sub("", brief)))
    for span in CODE_SPAN.findall(brief):
        for token in ANGLE.findall(span):
            inner = token[1:-1]
            if re.fullmatch(r"[A-Z][A-Z0-9_]*", inner) or re.search(r"\s", inner):
                found.add(token)
    return sorted(found)


def _pin_line(text: str, label: str, following: int = 2) -> str:
    """The list item `- <label>:` plus the next few lines (a pin may wrap);
    "" when no such item exists. The label must open the item, so a
    historical `- Previous <label>:` entry is not read as the pin."""
    lines = text.splitlines()
    pattern = re.compile(rf"^\s*-\s+{re.escape(label)}:", re.I)
    for index, line in enumerate(lines):
        if pattern.match(line):
            return "\n".join(lines[index : index + 1 + following])
    return ""


def _section(text: str, heading: str) -> str | None:
    match = re.search(rf"^##\s+{re.escape(heading)}\s*$(.*?)(?=^##\s|\Z)", text, re.M | re.S | re.I)
    return match.group(1) if match else None


def _generic_pins(brief: str, dedicated: set[str]) -> list[tuple[str, str]]:
    """(name, SHA-256) for every pin line of the brief that no dedicated check
    reads: every `` `<name>` … SHA-256 `<digest>` `` line except the lines in
    `dedicated` (the policy file's, `setup.sh`'s and `sandbox.json`'s, which
    have their own checks) and a historical (`Previous …`) item."""
    pins: list[tuple[str, str]] = []
    for line in brief.splitlines():
        if line in dedicated or HISTORICAL_ITEM.match(line):
            continue
        match = PIN_LINE.search(line)
        if match:
            pins.append((match.group(1), match.group(2)))
    return pins


def _dedicated_pins(brief: str) -> set[str]:
    """The pin lines the dedicated checks read: the policy file's, and the first pin line of the
    `Worktree setup` and `Sandbox` sections (`setup.sh`'s and `sandbox.json`'s), each identified by
    its line, so the generic pass skips exactly those lines and checks every other pin."""
    lines: set[str] = set()
    policy_line = _pin_line(brief, "Protected-paths policy file", 0)
    if policy_line:
        lines.add(policy_line)
    for heading in ("Worktree setup", "Sandbox"):
        section = _section(brief, heading) or ""
        first = next((line for line in section.splitlines() if SHA256.search(line)), None)
        if first is not None:
            lines.add(first)
    return lines


def _pinned_file_bytes(name: str, dossier: Path, repo: Path, head: str) -> tuple[bytes, str] | None:
    """(content, where it was found) for a pinned file: the dossier first, then
    the integration head; None when neither holds it. A name that leaves the
    dossier is looked for at the head only."""
    candidate = (dossier / name).resolve()
    if candidate.is_relative_to(dossier) and candidate.is_file():
        return candidate.read_bytes(), "the dossier"
    if head:
        blob = git_ops.git_bytes(repo, "cat-file", "blob", f"{head}:{name}")
        if blob is not None:
            return blob, "the integration head"
    return None


def _tracking(dossier: Path, name: str) -> tuple[str, str]:
    """How `name` stands in the dossier's repository: "untracked", "changed"
    (differs from the last commit), "clean", or "error" with git's message.
    The name is a literal path, never a pathspec (`runner[1].sh` is not a glob)."""
    if git_ops.git_result(dossier, "--literal-pathspecs", "ls-files", "--error-unmatch", name)[0] != 0:
        return "untracked", ""
    code, status, err = git_ops.git_result(dossier, "--literal-pathspecs", "status", "--porcelain", "--", name)
    if code != 0:
        return "error", err.strip() or "unknown error"
    return ("changed" if status.strip() else "clean"), ""


def _listed_by_status(dossier: Path, name: str) -> bool:
    """Whether `git status` lists `name` as untracked or changed: an ignored file is not listed, so it is
    never a file a commit could take. A git failure counts as listed, for the commit to report."""
    code, status, _ = git_ops.git_result(
        dossier, *OWN_RULES_ONLY, "--literal-pathspecs", "status", "--porcelain", "--", name
    )
    return code != 0 or bool(status.strip())


def _dossier_pin_files(brief: str, dossier: Path) -> list[str]:
    """The generic pins that resolve to a file inside the dossier: owner files
    beside `brief.md` and `setup.sh`, committed with them."""
    inside = []
    for name, _pinned in _generic_pins(brief, _dedicated_pins(brief)):
        candidate = (dossier / name).resolve()
        if candidate.is_relative_to(dossier) and candidate.is_file():
            inside.append(name)
    return inside


# The settings that keep host-side git from packing a repository's refs: `git gc --auto` reads the
# first, and the `pack-refs` task of `git maintenance run --auto` (which `git pull`, `fetch` and
# `merge` trigger) reads only the second.
REF_PACKING_KEYS = ("gc.packRefs", "maintenance.pack-refs.enabled")
# The owner's global excludes file (`*.log`, `*.gz`, …) does not apply to the dossier, so its own
# `.gitignore` (and its `.git/info/exclude`) decide what the record leaves out.
OWN_RULES_ONLY = ("-c", f"core.excludesFile={os.devnull}")


def _first_commit_listing(dossier: Path, *, is_repository: bool) -> tuple[int, list[str], str]:
    """(git's exit code, the sorted file names, git's stderr) for the first
    commit: what `git add -A --dry-run` says it will stage, with the dossier's
    own ignore rules alone applied (`OWN_RULES_ONLY`) and nothing staged, plus
    what an earlier, failed first commit already staged (the dry run does not list it). Before `git
    init`, the dry run is against a scratch repository over the dossier's tree."""
    already_staged: set[str] = set()
    if is_repository:
        code, listing, err = git_ops.git_result(dossier, *OWN_RULES_ONLY, "add", "-A", "--dry-run")
        already_staged = set(git_ops.git_result(dossier, "diff", "--cached", "--name-only")[1].splitlines())
    else:
        with tempfile.TemporaryDirectory(prefix="pm-preflight-") as scratch:
            git_ops.git(Path(scratch), "init", "-q")
            code, listing, err = git_ops.git_result(
                dossier,
                *OWN_RULES_ONLY,
                "--git-dir",
                str(Path(scratch) / ".git"),
                "--work-tree",
                str(dossier),
                "add",
                "-A",
                "--dry-run",
            )
    added = {line[4:].strip("'") for line in listing.splitlines() if line.startswith("add ")}
    return code, sorted(added | already_staged), err


def _overlaps(first: Path, second: Path) -> bool:
    """Whether either path is, or lies inside, the other, as real paths."""
    one, two = Path(os.path.realpath(first)), Path(os.path.realpath(second))
    return one.is_relative_to(two) or two.is_relative_to(one)


# The actions a `todo` carries: each runs one step of `--commit` and raises
# PmError, carrying git's own message, when it fails.
def _init_dossier(dossier: Path) -> None:
    git_ops.git(dossier, "init", "-q")
    _ignore_only_own_rules(dossier)


def _ignore_only_own_rules(dossier: Path) -> None:
    git_ops.git(dossier, "config", "core.excludesFile", os.devnull)


def _create_branch(repo: Path, branch: str, base: str) -> None:
    git_ops.git(repo, "branch", branch, base)


def _add_checkout(repo: Path, checkout: Path, branch: str, exclusions: list[str]) -> None:
    """Create the integration checkout without the brief's product `exclusions`, as `launch-child` makes a
    node worktree (`campaign.apply_exclusions`)."""
    git_ops.git(repo, "worktree", "add", "-q", str(checkout), branch)
    remove = shlex.join(["git", "-C", str(repo), "worktree", "remove", "--force", str(checkout)])
    campaign.apply_exclusions(
        checkout,
        exclusions,
        left_behind=f"the checkout {checkout} is left behind; remove it with `{remove}`, then run --commit again",
    )


def _sparse_command(checkout: Path, exclusions: list[str]) -> str:
    """The shell command that gives `checkout`, an absolute path, the sparse patterns
    `campaign.apply_exclusions` sets."""
    command = ["git", "-C", str(checkout), "sparse-checkout", "set", "--no-cone", "--"]
    return shlex.join([*command, *campaign.sparse_patterns(exclusions)])


def _not_excluded(checkout: Path, exclusions: list[str]) -> list[str]:
    """The `exclusions` that `checkout`'s sparse patterns do not exclude in the form preflight sets: a
    non-cone sparse checkout whose first pattern is `/*`, whose every other pattern is a `!` one, and one of
    them `!/<path>` or `!/<a directory above it>`. Any other pattern set, whatever git would make of it,
    fails. The patterns file is compared as text, and nothing is written."""

    def read(*args: str) -> str:
        return git_ops.git_result(checkout, *args)[1].strip()

    sparse, cone = (
        read("config", "--type=bool", "--get", key) == "true"
        for key in ("core.sparseCheckout", "core.sparseCheckoutCone")
    )
    patterns = Path(read("rev-parse", "--path-format=absolute", "--git-path", "info/sparse-checkout"))
    if not sparse or cone or not patterns.exists():
        return exclusions
    text = patterns.read_bytes().decode("utf-8", "surrogateescape")
    lines = [line for line in text.split("\n") if line and not line.startswith("#")]
    if lines[:1] != ["/*"] or not all(line.startswith("!") for line in lines[1:]):
        return exclusions
    negated = set(lines[1:])
    return [
        path
        for path in exclusions
        # The last of a relative path's parents is `.`, which is no pattern of this form.
        if negated.isdisjoint(f"!/{name}" for name in [path, *list(PurePosixPath(path).parents)[:-1]])
    ]


def _excluded_path_problem(checkout: Path, exclusions: list[str]) -> str | None:
    """What is wrong with how the existing checkout holding `checkout` excludes the brief's product paths,
    and what to do; None when each is off disk at its top level and excluded by its sparse patterns. Changes
    nothing."""
    top = Path(git_ops.git_result(checkout, "rev-parse", "--show-toplevel")[1].removesuffix("\n"))
    present = [path for path in exclusions if os.path.lexists(top / path)]
    problems: list[str] = []
    try:
        open_paths = _not_excluded(top, exclusions)
    except OSError as exc:
        problems.append(
            f"its sparse patterns could not be read to check that they exclude {', '.join(exclusions)}: {exc}"
        )
    else:
        if open_paths:
            problems.append(
                f"the sparse patterns are not of the form preflight sets to exclude {', '.join(open_paths)}: run "
                f"`{_sparse_command(top, exclusions)}`, which drops any other patterns the checkout had"
            )
    if present:
        problems.append(
            f"on disk: {', '.join(present)}; a copy left there is the owner's to remove (preflight changes no "
            "existing checkout)"
        )
    return "; ".join(problems) or None


def _make_directory(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PmError(f"could not create {path}: {exc}") from exc


def _disable_ref_packing(repo: Path) -> None:
    for key in REF_PACKING_KEYS:
        git_ops.git(repo, "config", key, "false")


def _commit_owner_files(dossier: Path, files: list[str] | None) -> None:
    """The dossier's owner commit. `files` None is the first commit, which
    takes everything the `.gitignore` leaves (`git add -A`); afterwards only
    the named owner files are staged and committed, by literal path, so nothing
    else the CM has staged or modified is swept in, and a file staged then
    restored is no commit. The identity is git's own."""
    if files is None:
        git_ops.git(dossier, "add", "-A")
        git_ops.git(dossier, "commit", "-q", "-m", f"Brief: {dossier.name}")
        return
    git_ops.git(dossier, "--literal-pathspecs", "add", "--", *files)
    if git_ops.git_result(dossier, "--literal-pathspecs", "diff", "--cached", "--quiet", "--", *files)[0] != 0:
        git_ops.git(
            dossier, "--literal-pathspecs", "commit", "-q", "-m", f"Brief: update {', '.join(files)}", "--", *files
        )


class _Report:
    """The checks so far, in order, and whether this is the owner's reading."""

    def __init__(self, *, owner: bool) -> None:
        self.owner = owner
        self.checks: list[Check] = []

    def ok(self, name: str) -> None:
        self.checks.append(Check(name, True))

    def fail(self, name: str, detail: str) -> None:
        self.checks.append(Check(name, False, detail))

    def note(self, name: str) -> None:
        self.checks.append(Check(name, None))

    def todo(self, name: str, detail: str, action: Callable[[], None]) -> None:
        """A gap `--commit` closes (owner mode only)."""
        self.checks.append(Check(name, None, detail, action))

    def pin_fix(self, actual: str, cm_text: str) -> str:
        """What to do about a pin mismatch: the owner's action, or the CM's question to the owner."""
        return f"update the pin in brief.md to `{actual}`, or restore the pinned file" if self.owner else cm_text

    def directory(self, label: str, path: Path) -> None:
        name = f"{label} {path} exists and is writable"
        if path.is_dir() and os.access(path, os.W_OK):
            self.ok(name)
        elif self.owner and not os.path.lexists(path):
            self.todo(name, f"mkdir -p {path}", partial(_make_directory, path))
        else:
            self.fail(name, f"mkdir -p {path}")


@dataclass(frozen=True)
class _Exclusions:
    """The brief's product exclusions, read once for every check that depends on them."""

    paths: list[str]
    error: str | None  # why the brief's lines cannot be read; `paths` is then empty
    worktree_config_missing: bool  # inside a sandbox, with paths to exclude and no extensions.worktreeConfig


def campaign_preflight(
    *,
    dossier: Path,
    repo: Path,
    integration_branch: str,
    worktree: Path | None = None,
    digest: str | None = None,
    harnesses: tuple[str, ...] = (),
    owner: bool = False,
    host: str | None = None,
) -> list[Check]:
    """The mechanical half of reconcile. With `host`, the check a remote host's
    site agent runs there: the node worktree parent, the results root and the
    ledger directory are that host's lines in the brief's `## Remote hosts`
    section (`- <host> node worktree parent:`, `- <host> results root:`,
    `- <host> ledger directory:`), and every other check is the same."""
    report = _Report(owner=owner)
    dossier = dossier.expanduser().resolve()
    brief_path = dossier / "brief.md"
    if not brief_path.is_file():
        raise PmError(f"no brief.md in {dossier}")
    try:
        brief = brief_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PmError(f"the dossier's brief could not be read: {brief_path} ({exc})") from exc

    # `integrity` is false once the owner's files or the digest are in doubt; the setup trial reads it.
    # `commit_todo` is appended last: its action runs last.
    integrity, commit_todo = _check_dossier(report, dossier, brief)
    _check_placeholders(report, brief)
    integrity &= _check_digest(report, brief_path, digest)

    # The product repository and its integration branch.
    try:
        repo = git_ops.resolve_repo(repo)
    except PmError as exc:
        report.fail("product repository", str(exc))
        return report.checks
    integrity &= _check_dossier_outside_repo(report, dossier, repo)
    head = _commit_id(repo, f"refs/heads/{integration_branch}")
    base_match = BASE.search(brief)
    base = _commit_id(repo, f"{base_match.group(2)}^{{commit}}") if base_match else ""
    # The tree the head-reading checks below read: the head, or in owner mode
    # the base the absent branch will be created at.
    tree = head or (base if owner else "")
    _check_integration_branch(report, repo, integration_branch, head=head, base=base)
    _check_no_handoff(report, repo, tree)
    _check_campaign_base(report, repo, integration_branch, base_match, head=head, base=base)

    # The setup trial applies the exclusions as a launch does; their own check is reported further down.
    exclusions = _read_exclusions(brief, repo)
    if worktree is not None:
        _check_integration_checkout(report, repo, worktree, integration_branch, exclusions, head=head, tree=tree)
    _check_policy_file(report, repo, brief, tree)
    _check_worktree_config(report, repo, exclusions)
    _check_worktree_setup(report, dossier, brief, repo, tree, exclusions, integrity=integrity)
    sandbox_pinned = _check_sandbox_policy(report, dossier, brief)
    _check_exclusions(report, repo, brief, tree, exclusions)
    _check_output_directories(report, brief)
    _check_generic_pins(report, dossier, repo, brief, tree)
    _check_toolkit_pin(report, brief)

    parent_dir = _check_node_worktree_parent(report, brief, host)
    if sandbox_pinned and exclusions.paths:
        _check_sandbox_reads(report, dossier, repo, parent_dir, exclusions.paths)
    results_dir = _check_results_root(report, brief, host, dossier=dossier, parent_dir=parent_dir, worktree=worktree)
    _check_ledger_directory(
        report,
        brief,
        host,
        dossier=dossier,
        repo=repo,
        parent_dir=parent_dir,
        results_dir=results_dir,
        worktree=worktree,
        sandbox_pinned=sandbox_pinned,
    )

    _check_plan_budgets(report, brief)
    _check_virtualenv(report)
    _check_tools(report, repo, harnesses, sandbox_pinned=sandbox_pinned)
    if commit_todo is not None:
        report.checks.append(commit_todo)
    return report.checks


def _check_dossier(report: _Report, dossier: Path, brief: str) -> tuple[bool, Check | None]:
    """The dossier: its own git repository, with the owner's files committed
    and unchanged. The CM's files (work.md, evidence.md, …) may be dirty.
    In owner mode a repository not made yet, a first commit not made yet and
    owner files not yet committed are todos, and the last two do not put the
    owner's files in doubt: nothing has been committed to be in doubt about.

    Returns whether the owner's files are beyond doubt, and the commit todo the
    caller appends after every other check."""
    code, top, _ = git_ops.git_result(dossier, "rev-parse", "--show-toplevel")
    is_repository = code == 0 and Path(top.strip()).resolve() == dossier
    integrity = True
    first_commit = False
    if is_repository:
        report.ok("dossier is its own git repository")
        _check_dossier_ignores(report, dossier)
        first_commit = report.owner and git_ops.git_head(dossier) is None
    elif report.owner and code != 0:
        report.todo(
            "dossier is its own git repository",
            f"git -C {dossier} init, then git -C {dossier} config core.excludesFile {os.devnull}",
            partial(_init_dossier, dossier),
        )
        first_commit = True
    else:
        report.fail(
            "dossier is its own git repository",
            f"git -C {dossier} init (the dossier is a repository of its own, outside the product)",
        )
        integrity = False
    if first_commit:
        return integrity, _first_commit_todo(report, dossier, is_repository=is_repository)
    if is_repository:
        return _check_owner_files(report, dossier, brief)
    return integrity, None


def _check_dossier_ignores(report: _Report, dossier: Path) -> None:
    name = "dossier ignores no file through a global excludes file"
    action = f"git -C {dossier} config core.excludesFile {os.devnull}"
    reason = "the owner's global excludes file does not apply, so the dossier's own .gitignore decides what the record leaves out"
    if git_ops.git_result(dossier, "config", "--local", "--get", "core.excludesFile")[1].strip() == os.devnull:
        report.ok(name)
    elif report.owner:
        report.todo(name, f"{action} ({reason})", partial(_ignore_only_own_rules, dossier))
    else:
        report.fail(name, f"{action}; {reason}")


def _first_commit_todo(report: _Report, dossier: Path, *, is_repository: bool) -> Check | None:
    """The todo for the dossier's first commit; None, with a failure reported, when it cannot be staged."""
    code, staged, err = _first_commit_listing(dossier, is_repository=is_repository)
    if code != 0:
        report.fail("the dossier's first commit can be staged", f"git add -A --dry-run failed: {err.strip()}")
        return None
    more = ", …" if len(staged) > 10 else ""
    return Check(
        "dossier has a first commit",
        None,
        f"git add -A, then commit as `Brief: {dossier.name}`: {len(staged)} file(s): {', '.join(staged[:10])}{more}",
        partial(_commit_owner_files, dossier, None),
    )


def _check_owner_files(report: _Report, dossier: Path, brief: str) -> tuple[bool, Check | None]:
    """Each owner file present is tracked and unchanged; returns as `_check_dossier` does."""
    integrity = True
    unsettled: list[str] = []
    for name in OWNER_FILES:
        if name != "brief.md" and not (dossier / name).exists():
            continue
        state, git_error = _tracking(dossier, name)
        if state == "untracked" and report.owner:
            unsettled.append(name)
        elif state == "untracked":
            report.fail(f"{name} is tracked in the dossier", f"git -C {dossier} add {name} and commit")
            integrity = False
        elif state == "error":
            report.fail(f"{name} is committed and unchanged", f"git status failed in the dossier: {git_error}")
            integrity = False
        elif state == "changed" and report.owner:
            unsettled.append(name)
        elif state == "changed":
            report.fail(
                f"{name} is committed and unchanged",
                f"{name} differs from the dossier's last commit; commit it, then take the digest again",
            )
            integrity = False
        else:
            report.ok(f"{name} is committed and unchanged")
    if not report.owner:
        return integrity, None
    unsettled += [
        name
        for name in _dossier_pin_files(brief, dossier)
        if name not in unsettled and _listed_by_status(dossier, name)
    ]
    if not unsettled:
        return integrity, None
    return integrity, Check(
        "dossier's owner files are committed and unchanged",
        None,
        f"commit {', '.join(unsettled)} (staged and committed by path; nothing else is swept in)",
        partial(_commit_owner_files, dossier, unsettled),
    )


def _check_placeholders(report: _Report, brief: str) -> None:
    missing = placeholders(brief)
    if missing:
        report.fail("brief.md has no placeholders", "fill " + ", ".join(missing) + " in brief.md")
    else:
        report.ok("brief.md has no placeholders")


def _check_digest(report: _Report, brief_path: Path, digest: str | None) -> bool:
    """False when the brief is not the one the owner took the digest of."""
    actual_digest = sha256_of(brief_path)
    if digest is None:
        report.note(f"brief digest {actual_digest}: no owner digest given to compare (the CM always passes one)")
    elif digest.lower() == actual_digest:
        report.ok("brief.md matches the owner's digest")
    else:
        report.fail(
            "brief.md matches the owner's digest", f"the brief's digest is {actual_digest}; stop and ask the owner"
        )
        return False
    return True


def _check_dossier_outside_repo(report: _Report, dossier: Path, repo: Path) -> bool:
    if dossier == repo or dossier.is_relative_to(repo):
        report.fail(
            "dossier is outside the product repository",
            "the dossier is a repository of its own; move it out of the product tree",
        )
        return False
    report.ok("dossier is outside the product repository")
    return True


def _commit_id(repo: Path, revision: str) -> str:
    """The full SHA `revision` names in `repo`; "" when it names none."""
    code, resolved, _ = git_ops.git_result(repo, "rev-parse", "--verify", "--quiet", revision)
    return resolved.strip() if code == 0 else ""


def _check_integration_branch(report: _Report, repo: Path, branch: str, *, head: str, base: str) -> None:
    # A name git would take as an option, or refuse, is no branch to schedule.
    name_code, _, name_error = (
        git_ops.git_result(repo, "check-ref-format", "--branch", branch) if not head and report.owner else (0, "", "")
    )
    if re.fullmatch(r"campaign/[^/]+/.+", branch):
        report.fail(
            f"integration branch {branch} is not under campaign/<id>/",
            "every branch there counts as a plan node against the brief's budgets (launch-child); name it elsewhere",
        )
    if name_code != 0:
        report.fail(f"integration branch {branch} is a valid branch name", name_error.strip() or "git refuses it")
    elif not head and report.owner and base:
        report.todo(
            f"integration branch {branch} exists in {repo}",
            f"git -C {repo} branch {branch} {base[:12]} (the campaign base)",
            partial(_create_branch, repo, branch, base),
        )
    elif not head:
        report.fail(
            f"integration branch {branch} exists in {repo}",
            "create it at the campaign base: git worktree add -b <branch> <checkout> <base>",
        )
    else:
        report.ok(f"integration branch {branch} at {head[:12]}")


def _check_no_handoff(report: _Report, repo: Path, tree: str) -> None:
    if not tree:
        return
    if git_ops.git_result(repo, "cat-file", "-e", f"{tree}:HANDOFF.md")[0] == 0:
        report.fail(
            "integration head does not track HANDOFF.md",
            "launch-child refuses a base that tracks HANDOFF.md; untrack it on the integration branch",
        )
    else:
        report.ok("integration head does not track HANDOFF.md")


def _check_campaign_base(
    report: _Report, repo: Path, branch: str, base_match: re.Match[str] | None, *, head: str, base: str
) -> None:
    if not base_match:
        report.fail(
            "brief pins a campaign base", "add `- Campaign base: `<branch>` at `<SHA>`` under Pinned references"
        )
    elif not base:
        report.fail(
            f"campaign base {base_match.group(2)} resolves", "the pinned base is not a commit in the product repository"
        )
    else:
        report.ok(f"campaign base {base[:12]} resolves")
        if head:
            if git_ops.git_result(repo, "merge-base", "--is-ancestor", base, head)[0] == 0:
                report.ok("integration head descends from the base")
            else:
                report.fail(
                    "integration head descends from the base",
                    f"{branch} is not built on {base[:12]}; re-pin the base or reset the branch",
                )


def _read_exclusions(brief: str, repo: Path) -> _Exclusions:
    paths: list[str] = []
    error: str | None = None
    try:
        paths = sandbox.brief_product_exclusions(brief)
    except PmError as exc:
        error = str(exc)
    missing = bool(paths) and sandbox.inside_sandbox()
    if missing:
        local = git_ops.git_result(repo, "config", "--local", "--type=bool", "--get", "extensions.worktreeConfig")
        missing = local[1].strip() != "true"
    return _Exclusions(paths, error, missing)


def _check_integration_checkout(
    report: _Report,
    repo: Path,
    worktree: Path,
    branch: str,
    exclusions: _Exclusions,
    *,
    head: str,
    tree: str,
) -> None:
    wt = worktree.expanduser()
    if report.owner and tree and not os.path.lexists(wt):
        # `git -C <repo> worktree add` reads a relative path against the repository, not this shell.
        wt = wt.absolute()
        report.todo(
            f"integration checkout {wt} exists",
            f"git -C {repo} worktree add {wt} {branch}"
            + (f", sparse, without {', '.join(exclusions.paths)}" if exclusions.paths else ""),
            partial(_add_checkout, repo, wt, branch, exclusions.paths),
        )
    elif not wt.is_dir():
        # As above: the two commands must name the same directory wherever they are run.
        wt = wt.absolute()
        add = shlex.join(["git", "-C", str(repo), "worktree", "add"]) + " "
        add += shlex.join([str(wt), branch]) if head else f"-b {shlex.join([branch, str(wt)])} <base>"
        report.fail(
            f"integration checkout {wt} exists",
            f"{add}, then `{_sparse_command(wt, exclusions.paths)}`" if exclusions.paths else add,
        )
    else:
        _check_existing_checkout(report, repo, wt, branch, exclusions, head=head)


def _check_existing_checkout(
    report: _Report, repo: Path, wt: Path, branch: str, exclusions: _Exclusions, *, head: str
) -> None:
    common = git_ops.git_result(wt, "rev-parse", "--path-format=absolute", "--git-common-dir")[1].strip()
    repo_common = git_ops.git_result(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")[1].strip()
    if not common or Path(common).resolve() != Path(repo_common).resolve():
        report.fail(f"integration checkout {wt} belongs to {repo}", "it is a different repository or clone")
        return
    on = git_ops.current_branch(wt)
    wt_head = git_ops.git_head(wt)
    name = f"integration checkout {wt} is on {branch} at its head"
    if on == branch and wt_head == head:
        report.ok(name)
    else:
        report.fail(name, f"it is on {on or 'a detached head'} at {(wt_head or '')[:12]}")
    dirty = git_ops.meaningful_status_lines(git_ops.git_status_text(wt))
    if dirty:
        report.fail("integration checkout is clean", "; ".join(dirty[:5]))
    else:
        report.ok("integration checkout is clean")
    # Without extensions.worktreeConfig inside a sandbox no sparse checkout can be set: that is
    # reported once, by `_check_worktree_config`.
    if exclusions.paths and not exclusions.worktree_config_missing:
        name = f"integration checkout {wt} holds no excluded path"
        problem = _excluded_path_problem(wt, exclusions.paths)
        if problem is None:
            report.ok(name)
        else:
            report.fail(name, problem)


def _check_policy_file(report: _Report, repo: Path, brief: str, tree: str) -> None:
    """The protected-paths policy file, as committed at the integration head (the base, in owner mode, until
    the branch exists)."""
    policy_text = _pin_line(brief, "Protected-paths policy file")
    policy_path = BACKTICKED.search(policy_text.split("SHA-256")[0]) if policy_text else None
    policy_sha = SHA256.search(policy_text) if policy_text else None
    if not policy_path or not policy_sha:
        report.fail("brief pins the policy file", "write `- Protected-paths policy file: `<path>`, SHA-256 `<digest>``")
    elif tree:
        blob = git_ops.git_bytes(repo, "cat-file", "blob", f"{tree}:{policy_path.group(1)}")
        if blob is None:
            report.fail(
                f"policy file {policy_path.group(1)} is committed at the integration head",
                "commit it in the product repository",
            )
        elif hashlib.sha256(blob).hexdigest() == policy_sha.group(1):
            report.ok("policy file at the integration head matches its pin")
        else:
            report.fail(
                "policy file at the integration head matches its pin",
                report.pin_fix(
                    hashlib.sha256(blob).hexdigest(),
                    "the committed file differs from the brief's SHA-256; a changed policy is a question to the owner",
                ),
            )


def _check_worktree_config(report: _Report, repo: Path, exclusions: _Exclusions) -> None:
    """A campaign run inside an outer sandbox (agent-sandbox, say): the sparse checkout that applies the
    exclusions (launch-child's and the setup trial's) sets extensions.worktreeConfig in the repository's
    own config, which such a sandbox keeps read-only, so it is set once outside. Git reads extensions
    from the repository's config only."""
    if exclusions.paths and sandbox.inside_sandbox():
        name = f"extensions.worktreeConfig is on in {repo}"
        if not exclusions.worktree_config_missing:
            report.ok(name)
        else:
            report.fail(
                name,
                f"run `git -C {repo} config extensions.worktreeConfig true` outside the sandbox: the sparse "
                "checkout that applies the exclusions needs it, and the repository's config is read-only inside",
            )


def _check_worktree_setup(
    report: _Report,
    dossier: Path,
    brief: str,
    repo: Path,
    tree: str,
    exclusions: _Exclusions,
    *,
    integrity: bool,
) -> None:
    """The owner's worktree setup script, if the brief names one, and its trial run."""
    setup_section = _section(brief, "Worktree setup")
    if setup_section is None:
        report.fail(
            "brief has a Worktree setup section",
            "add `## Worktree setup` naming `setup.sh` with its SHA-256, or `none`",
        )
    elif "setup.sh" in setup_section:
        setup_path = dossier / "setup.sh"
        setup_pin = SHA256.search(setup_section)
        # Read once: the bytes hashed are the bytes the trial runs (`campaign.run_setup_script`).
        setup_bytes = setup_path.read_bytes() if setup_path.is_file() else b""
        setup_sha256 = hashlib.sha256(setup_bytes).hexdigest()
        if not setup_path.is_file():
            report.fail("setup.sh is in the dossier", "the brief names it; commit it beside brief.md")
        elif not setup_pin:
            report.fail("setup.sh is pinned", "add its SHA-256 to the Worktree setup section")
        elif setup_sha256 != setup_pin.group(1):
            report.fail(
                "setup.sh matches its pin",
                f"its SHA-256 is {setup_sha256}; "
                + report.pin_fix(setup_sha256, "a changed script is a question to the owner"),
            )
        elif (problem := campaign.setup_script_problem(setup_bytes)) is not None:
            report.fail("setup.sh is a script launch-child takes", f"it {problem}; launch-child refuses it")
        else:
            report.ok("setup.sh matches its pin")
            _check_setup_trial(report, repo, tree, setup_path, setup_bytes, exclusions, integrity=integrity)
    elif "none" not in setup_section.lower():
        report.fail("Worktree setup names setup.sh or none", "the section is present but names neither")
    else:
        report.ok("Worktree setup: none")


def _check_setup_trial(
    report: _Report,
    repo: Path,
    tree: str,
    setup_path: Path,
    setup_bytes: bytes,
    exclusions: _Exclusions,
    *,
    integrity: bool,
) -> None:
    """Run the trial, or say why the script is not run."""
    if not tree:
        report.fail("setup.sh trial", "no integration head to run it against")
    elif not integrity:
        report.fail(
            "setup.sh trial",
            "skipped: the brief or the owner's files failed their checks above, and an unverified script is never run",
        )
    elif exclusions.worktree_config_missing:
        report.fail("setup.sh trial", "skipped: its sparse checkout needs extensions.worktreeConfig (see above)")
    elif exclusions.error is not None:
        report.fail(
            "setup.sh trial",
            "skipped: the brief's Exclusions cannot be read (see below), so the trial could not apply them "
            "as a launch would",
        )
    else:
        report.checks.append(_trial_setup(repo, tree, setup_path, setup_bytes, exclusions.paths))


def _check_sandbox_policy(report: _Report, dossier: Path, brief: str) -> bool:
    """The owner's sandbox policy, if the brief pins one; returns whether it does. A pin is checked
    against the file, and the file against what launch-child will refuse."""
    try:
        sandbox_pin = sandbox.brief_sandbox_pin(brief)
    except PmError as exc:
        report.fail("brief's Sandbox section names sandbox.json or none", str(exc))
        return False
    if sandbox_pin is None:
        report.ok("sandbox: none")
        return False
    policy_file = dossier / sandbox.DOSSIER_POLICY_NAME
    read_error: str | None = None
    try:
        policy_sha256 = sha256_of(policy_file) if policy_file.is_file() else None
    except OSError as exc:
        policy_sha256, read_error = None, str(exc)
    if read_error is not None:
        report.fail(
            "sandbox.json is readable",
            f"it could not be read ({read_error}); make it readable to this user "
            f"(chmod u+r {policy_file}), then run campaign-preflight again",
        )
    elif policy_sha256 is None:
        report.fail("sandbox.json is in the dossier", "the brief's Sandbox section pins it; commit it beside brief.md")
    elif policy_sha256 != sandbox_pin:
        report.fail(
            "sandbox.json matches its pin",
            f"its SHA-256 is {policy_sha256}; "
            + report.pin_fix(policy_sha256, "a changed policy is a question to the owner"),
        )
    else:
        report.ok("sandbox.json matches its pin")
        _check_policy_launches(report, policy_file, sandbox_pin)
    return True


def _check_policy_launches(report: _Report, policy_file: Path, sandbox_pin: str) -> None:
    """What launch-child would refuse in the pinned policy, or on this host."""
    try:
        policy, warnings, _sha256 = sandbox.load_pinned_policy(policy_file, sandbox_pin)
    except PmError as exc:
        report.fail(
            "sandbox.json is a valid sandbox policy",
            f"{exc}; the owner corrects the policy, commits it and re-pins its SHA-256",
        )
        return
    report.ok("sandbox.json is a valid sandbox policy")
    for warning in warnings:
        report.note(warning)
    # The rest of what launch-child refuses before creating
    # anything; an absent runtime is the `sandbox runtime` check's.
    if sandbox.runtime_missing() is None:
        try:
            sandbox.check_binaries(policy)
        except PmError as exc:
            report.fail("sandbox.json passes launch-child's srt checks", f"{exc}; launch-child refuses it")
        else:
            report.ok("sandbox.json passes launch-child's srt checks")
    try:
        sandbox.require_platform()
    except PmError as exc:
        report.fail("sandboxing is supported on this host", f"{exc}; launch-child refuses a sandboxed launch here")


def _check_exclusions(report: _Report, repo: Path, brief: str, tree: str, exclusions: _Exclusions) -> None:
    """The product paths launch-child removes from every node worktree. One
    absent from the head is probably a typo, but an excluded path may
    legitimately not exist yet, so it is a note for a human."""
    if exclusions.error is not None:
        report.fail(
            "brief's Exclusions product: lines name product paths",
            f"{exclusions.error}; launch-child refuses this brief",
        )
    elif not sandbox.brief_exclusions_text(brief):
        report.fail(
            "brief has an Exclusions section that is not empty",
            "add `## Exclusions`, with `- none` when nothing is excluded; launch-child refuses this brief",
        )
    else:
        paths = exclusions.paths
        if paths:
            report.ok(f"exclusions: {len(paths)} product path(s)")
        elif sandbox._NONE_ONLY.fullmatch(sandbox.brief_exclusions_text(brief)):
            report.ok("exclusions: none")
        else:
            report.ok("exclusions: 0 product paths; the section's text reaches the seats as a prompt rule only")
        for path in paths:
            report.note(f"exclusions: {sandbox.exclusion_note(path)}")
            if tree and git_ops.git_result(repo, "cat-file", "-e", f"{tree}:{path}")[0] != 0:
                report.note(
                    f"exclusions: product path {path} is not in the integration head's tree; a typo, or a path"
                    " that does not exist yet"
                )


def _check_output_directories(report: _Report, brief: str) -> None:
    """The output directories stop-child --archive copies before it removes a
    worktree: a line that does not parse would otherwise be found at the
    first archive, after a node has run."""
    try:
        output_dirs = sandbox.brief_output_directories(brief)
    except PmError as exc:
        report.fail("brief's Git-ignored output directories line names product directories", str(exc))
        return
    if output_dirs is None:
        report.fail(
            "brief names its git-ignored output directories",
            "add `- Git-ignored output directories: <directories>` or `none` under Allowed paths; without it the"
            " archive copies nothing before a node worktree is removed",
        )
    else:
        report.ok(f"output directories: {', '.join(output_dirs)}" if output_dirs else "output directories: none")


def _check_generic_pins(report: _Report, dossier: Path, repo: Path, brief: str, tree: str) -> None:
    """Every other file the brief pins by SHA-256, in the dossier or at the head."""
    for name, pinned in _generic_pins(brief, _dedicated_pins(brief)):
        found = _pinned_file_bytes(name, dossier, repo, tree)
        if found is None:
            report.fail(
                f"pinned file {name} is in the dossier or at the integration head",
                "the brief pins it by SHA-256 but it is in neither; commit it, or correct the brief",
            )
        elif hashlib.sha256(found[0]).hexdigest() != pinned:
            actual = hashlib.sha256(found[0]).hexdigest()
            report.fail(
                f"pinned file {name} matches its pin",
                f"its SHA-256 in {found[1]} is {actual}; "
                + report.pin_fix(actual, "a changed pinned file is a question to the owner"),
            )
        else:
            report.ok(f"pinned file {name} matches its pin (in {found[1]})")


def _check_toolkit_pin(report: _Report, brief: str) -> None:
    """The toolkit checkout, when the brief pins one."""
    toolkit_pin = TOOLKIT_PIN.search(brief)
    if not toolkit_pin and not TOOLKIT_LINE.search(brief):
        report.note(
            "brief does not pin the campaign toolkit: its checkout is unpinned, so a changed toolkit goes unseen"
        )
    elif not toolkit_pin or len(toolkit_pin.group(1)) != 40:
        report.fail(
            "brief pins the campaign toolkit by its full commit",
            f"the Campaign toolkit line carries `{toolkit_pin.group(1) if toolkit_pin else 'no readable commit'}`; "
            "write the full 40-hex commit in backticks",
        )
    else:
        toolkit_head = git_ops.git_head(sandbox.toolkit_root())
        if toolkit_head == toolkit_pin.group(1):
            report.ok(f"toolkit checkout HEAD is its pinned commit {toolkit_head[:12]}")
        else:
            repin = (
                f"re-pin the Campaign toolkit line to `{toolkit_head}` after reading what changed, "
                "or check out the pinned commit"
                if report.owner and toolkit_head
                else "check out the pinned commit, or ask the owner to re-pin"
            )
            report.fail(
                "toolkit checkout is at its pinned commit",
                f"the toolkit is at {(toolkit_head or 'no readable commit')[:12]}, the brief pins "
                f"{toolkit_pin.group(1)[:12]}; {repin}",
            )


def _paths_section(brief: str, host: str | None) -> tuple[str, str]:
    """(text, section name) holding the directory lines: on a remote host they are
    that host's, in the Remote hosts section."""
    if host is None:
        return brief, "Allowed paths"
    return _section(brief, "Remote hosts") or "", "Remote hosts"


def _check_node_worktree_parent(report: _Report, brief: str, host: str | None) -> Path | None:
    """The node worktree parent; returns it as the brief names it, None when it names none."""
    paths_text, section_name = _paths_section(brief, host)
    parent_label = "Node worktree parent" if host is None else f"{host} node worktree parent"
    parent_text = _pin_line(paths_text, parent_label, 0)
    parent = BACKTICKED.search(parent_text) if parent_text else None
    if not parent:
        report.fail(
            f"brief names host {host}'s node worktree parent" if host else "brief names the node worktree parent",
            f"write `- {parent_label}: `<absolute dir>`` under {section_name}",
        )
        return None
    parent_dir = Path(parent.group(1)).expanduser()
    if not parent_dir.is_absolute():
        report.fail(f"node worktree parent {parent_dir} is absolute", "name the directory by its absolute path")
    else:
        report.directory("node worktree parent", parent_dir)
    report.note(
        f"trust: a harness that asks per linked worktree (Claude Code does) shows a trust dialog for each new node"
        f" worktree under {parent_dir}; the {'site agent' if host else 'CM'} adds those entries only under the permission"
        " its launcher gives or has it ask for (references/sandbox.md Troubleshooting)"
    )
    return parent_dir


def _check_sandbox_reads(
    report: _Report, dossier: Path, repo: Path, parent_dir: Path | None, exclusions: list[str]
) -> None:
    # No node is named yet: a placeholder stands for its worktree and its dossier directory.
    worktrees = Path(os.path.realpath(parent_dir)) if parent_dir and parent_dir.is_absolute() else Path("/")
    blinded = sandbox.blinded_reads(
        exclusions, worktree=worktrees / "<node>", node_dir=dossier / "nodes" / "<node>", repo=repo
    )
    name = "brief's product exclusions leave a sandboxed child what it must read"
    if blinded:
        report.fail(name, f"{blinded}; launch-child refuses it")
    else:
        report.ok(name)


def _check_results_root(
    report: _Report, brief: str, host: str | None, *, dossier: Path, parent_dir: Path | None, worktree: Path | None
) -> Path | None:
    """The results root `stop-child --archive` writes each node's outputs to; returns it as the brief names it,
    None when it names none."""
    paths_text, section_name = _paths_section(brief, host)
    results_label = "Results root" if host is None else f"{host} results root"
    results_text = _pin_line(paths_text, results_label, 0)
    results = BACKTICKED.search(results_text) if results_text else None
    if not results:
        report.fail(
            f"brief names host {host}'s results root" if host else "brief names the results root",
            f"add `- {results_label}: `<absolute directory>`` under {section_name}; stop-child --archive "
            "writes each node's outputs there",
        )
        return None
    results_dir = Path(results.group(1)).expanduser()
    if not results_dir.is_absolute():
        report.fail(f"results root {results_dir} is absolute", "name the directory by its absolute path")
        return results_dir
    others = {"the dossier": dossier}
    if parent_dir is not None and parent_dir.is_absolute():
        others["the node worktree parent"] = parent_dir
    if worktree is not None:
        others["the integration checkout"] = worktree.expanduser()
    overlapped = [what for what, other in others.items() if _overlaps(results_dir, other)]
    name = f"results root {results_dir} is separate from the campaign's own directories"
    if overlapped:
        report.fail(name, f"it overlaps {', '.join(overlapped)}; name a directory outside all of them")
    else:
        report.ok(name)
    report.directory("results root", results_dir)
    return results_dir


def _check_ledger_directory(
    report: _Report,
    brief: str,
    host: str | None,
    *,
    dossier: Path,
    repo: Path,
    parent_dir: Path | None,
    results_dir: Path | None,
    worktree: Path | None,
    sandbox_pinned: bool,
) -> None:
    """This campaign's ledger directory, where its children's per-run ledger files go (`launch-child
    --ledger-dir`): required, read and checked by the functions `launch-child` uses."""
    _, section_name = _paths_section(brief, host)
    ledger_label = "Ledger directory" if host is None else f"{host} ledger directory"
    try:
        ledger_dir = sandbox.brief_ledger_dir(brief, host)
    except PmError as exc:
        report.fail(f"brief's {ledger_label} line is one absolute path in backticks", str(exc))
        return
    if ledger_dir is None:
        report.fail(
            f"brief names host {host}'s ledger directory" if host else "brief names the ledger directory",
            f"add `- {ledger_label}: `<absolute directory>`` under {section_name}; every child writes its "
            "ledger files there, and launch-child refuses a brief without it",
        )
        return
    refusals = sandbox.ledger_dir_refusals(
        ledger_dir,
        {
            "the dossier": dossier,
            "the node worktree parent": parent_dir,
            "the results root": results_dir,
            "the product repository": repo,
            "the integration checkout": worktree.expanduser() if worktree is not None else None,
        },
    )
    name = f"ledger directory {ledger_dir} is separate from the campaign's own directories and the shared ledgers"
    if refusals:
        report.fail(name, f"{'; '.join(refusals)}; name a directory outside all of them")
    else:
        report.ok(name)
    report.directory("ledger directory", ledger_dir)
    # A sandboxed child is denied the shared ledgers, and on Linux that deny needs them to exist.
    if sandbox_pinned:
        for shared in sandbox.missing_shared_ledger_dirs():
            report.directory("shared ledger directory", shared)


def _check_plan_budgets(report: _Report, brief: str) -> None:
    """The plan-node budgets `launch-child` reports against (budget.py)."""
    try:
        if budget.brief_plan_budgets(brief) is None:
            report.note(
                "the brief has no `- Plan-node budgets:` line, so launch-child reports no budget; see references/dossier-template.md"
            )
        else:
            report.ok("the brief's Plan-node budgets line is readable")
    except PmError as exc:
        report.fail("the brief's Plan-node budgets line is readable", str(exc))


def _check_virtualenv(report: _Report) -> None:
    if os.environ.get("VIRTUAL_ENV"):
        report.note(
            f"VIRTUAL_ENV={os.environ['VIRTUAL_ENV']} is set and every seat inherits it; "
            "start the CM from a shell without the product's virtualenv"
        )


def _check_tools(report: _Report, repo: Path, harnesses: tuple[str, ...], *, sandbox_pinned: bool) -> None:
    """The tools on this machine, and with a pinned sandbox the runtime and the repository setting it needs."""
    if shutil.which("tmux"):
        report.ok("tmux on PATH")
    else:
        report.fail("tmux on PATH", "install tmux")
    if sandbox_pinned:
        try:
            report.ok(f"sandbox runtime: {sandbox.srt_version()}")
        except PmError as exc:
            report.fail(
                "sandbox runtime available", f"{exc}; the brief pins a sandbox, and launch-child refuses it without one"
            )
        _check_ref_packing(report, repo)
    for harness in harnesses:
        if shutil.which(harness):
            report.ok(f"harness {harness} on PATH")
        else:
            report.fail(f"harness {harness} on PATH", "install it or change the seats")


def _check_ref_packing(report: _Report, repo: Path) -> None:
    # A sandboxed child in a linked worktree may write only the literal files of its own
    # branch ref. A ref pack (host-side `git gc --auto`, or the `pack-refs` task of the
    # `git maintenance run --auto` that `git pull`, `fetch` and `merge` trigger) prunes the
    # empty `refs/heads/<…>/` directory that ref needs, and the child's next commit then
    # fails; the repository's config is shared by every worktree, so the two settings cover
    # the campaign. Only an explicit `git pack-refs` or `git maintenance run --task=pack-refs` still
    # packs.
    name = f"ref packing is off in {repo}"
    action = "; ".join(f"git -C {repo} config {key} false" for key in REF_PACKING_KEYS)
    if all(
        git_ops.git_result(repo, "config", "--type=bool", "--get", key)[1].strip() == "false"
        for key in REF_PACKING_KEYS
    ):
        report.ok(name)
    elif report.owner:
        report.todo(
            name,
            f"{action} (a ref pack removes the directory a sandboxed child's branch ref needs)",
            partial(_disable_ref_packing, repo),
        )
    else:
        report.fail(name, f"{action}; a ref pack removes the directory a sandboxed child's branch ref needs")


def _trial_setup(repo: Path, head: str, setup_path: Path, setup_bytes: bytes, exclusions: list[str]) -> Check:
    """Run the setup script in a throwaway detached worktree of the integration
    head with the code `launch-child --setup` uses, then remove the worktree:
    the brief's product `exclusions` are removed by the same sparse checkout
    first, and an excluded path the script recreates fails the trial as it
    would the launch. `setup_bytes` is the script as read and hashed, which
    runs, not whatever `setup_path` holds by then. The log is read before
    removal, so a failure carries its tail."""
    name = "setup.sh runs in a fresh worktree and leaves it clean"
    temp = Path(tempfile.mkdtemp(prefix="pm-preflight-"))
    trial = temp / "worktree"
    log = temp / "setup.log"
    left_behind = "(trial worktree removed)"
    try:
        code, _, err = git_ops.git_result(repo, "worktree", "add", "--detach", "-q", str(trial), head)
        if code != 0:
            return Check(name, False, f"could not add a trial worktree: {err.strip()}")
        try:
            campaign.apply_exclusions(trial, exclusions, left_behind=left_behind)
            campaign.run_setup_script(setup_path, setup_bytes, trial, log=log, left_behind=left_behind)
            campaign.refuse_excluded_paths(trial, exclusions, left_behind=left_behind)
            result = Check(name, True)
        except PmError as exc:
            tail = " | ".join(campaign.log_tail(log, 10)) or "(no output)"
            result = Check(name, False, f"{exc}; log tail: {tail}")
    finally:
        # Only the trial is touched: a repo-wide `git worktree prune` would
        # also drop the registration of any node worktree whose volume is
        # not mounted at this moment.
        git_ops.git_result(repo, "worktree", "remove", "--force", str(trial))
        shutil.rmtree(temp, ignore_errors=True)
        if temp.exists() or str(trial) in git_ops.git_result(repo, "worktree", "list", "--porcelain")[1]:
            result = Check(
                name,
                False,
                f"the trial worktree {trial} could not be removed; remove it by hand (git worktree remove --force {trial})",
            )
    return result


# The campaign launcher (`references/campaign-mode.md`, *The campaign launcher*): `Key: value` lines.
LAUNCHER_PATHS = ("Dossier", "Product repo", "Created from")
LAUNCHER_SEATS = ("Child PM", "Child seats", "Task-node delegate", "Plan reviewer", "Acceptance auditor")
# A harness named on a seat line is a standalone word: `claude-sonnet-5-5` and `opencode-go/x` are model ids.
HARNESS_WORD = re.compile(rf"(?<![\w/-])(?:{'|'.join(map(re.escape, profiles.SUPPORTED_HARNESSES))})(?![\w/-])")


@dataclass(frozen=True)
class PreflightInputs:
    """Where the campaign's files are and which harnesses its seats use: the explicit options, or what
    `read_launcher` takes from the owner's launcher file in their place."""

    dossier: Path
    repo: Path  # the product repository to read: Product repo when it exists, else Created from
    worktree: Path | None  # the integration checkout: Product repo
    integration_branch: str
    harnesses: tuple[str, ...]


def _launcher_line(key: str) -> re.Pattern[str]:
    """The launcher's `<key>:` line: group 1 the key and its separator, group 2 the value."""
    return re.compile(rf"^([ \t]*{re.escape(key)}:[ \t]*)([^\r\n]*)", re.M)


def read_launcher(path: Path) -> PreflightInputs:
    """Read the paths, integration branch and seat harnesses from the launcher
    file `path` (the filled template, fence or no fence). A missing or
    repeated line, a value still holding `<…>`, a path that is not absolute,
    a seat line naming no harness, or a file inside the dossier (the CM writes
    the dossier, and the owner's digest must not sit where it writes) is a
    PmError naming it. The `Brief digest:` line must appear exactly once but
    may be blank or a placeholder: `--commit` fills it in."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PmError(f"cannot read the launcher {path}: {exc}") from exc

    def value(key: str, *, filled: bool = True) -> str:
        found = _launcher_line(key).findall(text)
        if len(found) != 1:
            raise PmError(f"the launcher {path} must have exactly one `{key}:` line, it has {len(found)}")
        result = found[0][1].strip()
        if filled and (not result or ANGLE.search(result)):
            raise PmError(f"the launcher {path}: fill in `{key}:` (it holds {result or 'nothing'!r})")
        return result

    value("Brief digest", filled=False)
    paths: dict[str, Path] = {}
    for key in LAUNCHER_PATHS:
        paths[key] = Path(value(key)).expanduser()
        if not paths[key].is_absolute():
            raise PmError(f"the launcher {path}: `{key}:` must be an absolute path, it is {paths[key]}")
    branch = value("Integration branch")
    harnesses: list[str] = []
    for key in LAUNCHER_SEATS:
        named = HARNESS_WORD.findall(value(key))
        if not named:
            supported = ", ".join(profiles.SUPPORTED_HARNESSES)
            raise PmError(f"the launcher {path}: `{key}:` names none of the supported harnesses ({supported})")
        harnesses += dict.fromkeys(name for name in named if name not in harnesses)
    dossier = paths["Dossier"]
    if Path(os.path.realpath(path)).is_relative_to(Path(os.path.realpath(dossier))):
        raise PmError(f"the launcher {path} lies inside the dossier {dossier}; keep it beside the dossier")
    product = paths["Product repo"]
    return PreflightInputs(
        dossier=dossier,
        repo=product if product.is_dir() else paths["Created from"],
        worktree=product,
        integration_branch=branch,
        harnesses=tuple(harnesses),
    )


def write_launcher_digest(path: Path, digest: str) -> None:
    """Replace the value on the launcher's one `Brief digest:` line and nothing else, byte for byte."""
    text = path.read_bytes().decode("utf-8")
    updated, count = _launcher_line("Brief digest").subn(lambda match: match.group(1) + digest, text)
    if count != 1:
        raise PmError(f"the launcher {path} must have exactly one `Brief digest:` line, it has {count}")
    path.write_bytes(updated.encode("utf-8"))
