"""Plan parsing, check-plan, eligibility, and mechanical risk derivation."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import PmError
from .git_ops import has_glob, is_protected_path, normalize_authorized_entry

REQUIRED_SECTIONS: tuple[str, ...] = (
    "Intended Change",
    "Acceptance Criteria",
    "Authorized Surface",
    "Explicit Non-Goals",
    "Risk Flags",
    "Validation Plan",
    "Rollback Path",
)

# Slice statuses (lite-2) that mark a slice as no longer eligible to run.
_COMPLETED_SLICE_STATUSES = {"accepted", "attested"}

# check-plan lint vocabulary. PM's dependency/license/side-effect stop
# conditions are heuristic (pane markers, prompt prohibitions), not diff
# inspection: a silent dependency edit inside an authorized surface would
# pass the file-authorization floor. The compensating control is plan-level
# — keep these files out of unattended authorized surfaces or approval-gate
# the slice — so check-plan warns when an authorized entry looks dependency-
# or license-shaped. Basenames are matched case-insensitively.
_DEPENDENCY_SURFACE_BASENAMES = {
    "package.json",
    "pipfile",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "cargo.toml",
    "go.mod",
    "go.sum",
    "gemfile",
    "composer.json",
    "environment.yml",
    "environment.yaml",
    "flake.nix",
}
_DEPENDENCY_SURFACE_PREFIXES = ("requirements",)
_DEPENDENCY_SURFACE_SUFFIXES = (".lock", "-lock.json", "-lock.yaml", "-lock.yml")
_LICENSE_SURFACE_PREFIXES = ("license", "copying", "notice", "patents")
# These recursive globs match every repository-relative path under the
# segment-aware authorization matcher.
_BROAD_SURFACE_ENTRIES = {"**", "**/*"}
_TOP_LEVEL_ONLY_SURFACE_ENTRIES = {"*"}

_DIFFICULTIES = frozenset({"easy", "moderate", "hard"})
_CHECKBOX_RE = re.compile(r"^\s*- \[[ xX]\]", flags=re.MULTILINE)
# A heading match ends on its own line (`[ \t\r]*$`, never `\s*$`): the text
# after it is cut from the match's end, and `\s*` would run on through blank
# lines, and through a fenced block once masking has blanked it.
_SLICE_HEADING_RE = re.compile(r"^## Slice\s+(?P<number>\d+):\s*(?P<title>.+?)[ \t\r]*$", flags=re.MULTILINE)
_SECTION_HEADING_RE = re.compile(r"^### (?P<name>.+?)[ \t\r]*$", flags=re.MULTILINE)
_LEVEL2_HEADING_RE = re.compile(r"^## (?P<title>.*)$", flags=re.MULTILINE)
_SLICE_LIKE_HEADING_RE = re.compile(
    r"^[ ]{0,3}#{1,6}\s+Slice(?:\s|:|\d|$)[^\n]*$",
    flags=re.IGNORECASE | re.MULTILINE,
)
_SLICE_BATCH_HEADING_RE = re.compile(r"^[ ]{0,3}#{1,6}\s+Slice Batches\b", flags=re.IGNORECASE | re.MULTILINE)
_BATCH_BULLET_RE = re.compile(r"^\s*-\s*Batch\s+\S+\s*:\s*Slices?\b", flags=re.MULTILINE)


def _bullet_values(text: str) -> list[str]:
    values: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("- "):
            value = stripped[2:].strip()
            if value and value.lower() not in ("none", "none."):
                values.append(value)
    return values


@dataclass(frozen=True)
class PlanSlice:
    number: int
    title: str
    body: str
    sections: dict[str, str]

    @property
    def slice_id(self) -> str:
        return f"Slice {self.number}"

    @property
    def missing_sections(self) -> list[str]:
        return [section for section in REQUIRED_SECTIONS if not self.sections.get(section, "").strip()]

    def _unfenced(self, section: str) -> str:
        """Section `section` with its fenced code blocks blanked. The
        mechanical readers use it, so a file list, flag line or checkbox
        inside a fence is an example and never the slice's own."""
        return mask_fenced_blocks(self.sections.get(section, ""))[0]

    @property
    def authorized_files(self) -> list[str]:
        section = self._unfenced("Authorized Surface")
        # Capture the lines under "Files allowed to change:", stopping at the
        # next column-0 bullet (a sibling such as "Functions/... allowed to
        # change: none.", or any stray top-level bullet). Sub-bullets (the
        # actual file entries) are indented and so pass the negative
        # lookahead; a stray sibling bullet at column 0 stops the capture
        # before it can be mistaken for an authorized file.
        match = re.search(
            r"Files allowed to change:[^\n]*\n(?P<body>(?:(?!-)[^\n]*\n?)*)",
            section,
        )
        if not match:
            return []
        return _bullet_values(match.group("body"))

    def _risk_flag(self, label: str) -> str | None:
        """The normalized answer to one "Risk Flags" line, or None if absent.

        Only a label that opens its line (after any bullet marker) counts, so
        a label quoted inside another flag's free text (a `Difficulty:` within
        `Recommended Developer:`) is never read as that flag. Callers compare
        the answer exactly. A prefix test (startswith("no")) would fail open:
        "not yet decided", "none", and "not required — ask first" all begin
        with "no".
        """
        match = re.search(
            rf"^\s*(?:[-*+]\s*)?{label}\s*:\s*(?P<value>[^\n]+)",
            self._unfenced("Risk Flags"),
            flags=re.IGNORECASE | re.MULTILINE,
        )
        return match.group("value").strip().lower().rstrip(".") if match else None

    @property
    def approval_needed(self) -> bool | None:
        """True/False for an unambiguous yes/no; None when the flag is absent
        or unclear, which callers treat as blocking, never as approvable."""
        return {"yes": True, "no": False}.get(self._risk_flag("Approval needed before implementation"))

    @property
    def independent_audit_required(self) -> bool:
        # Unlike approval_needed, this fails closed to *off*: absent, blank,
        # or anything not an exact "yes" leaves the opt-in gate unarmed.
        return self._risk_flag("Independent audit required") == "yes"

    @property
    def difficulty(self) -> str | None:
        """The slice's rated difficulty, or None unless exactly easy/moderate/hard."""
        value = self._risk_flag("Difficulty")
        return value if value in _DIFFICULTIES else None

    @property
    def criteria_total(self) -> int:
        """Count of `- [ ]` / `- [x]` checkbox lines in "Acceptance Criteria",
        outside fenced code blocks (an example checkbox is not a criterion)."""
        return len(_CHECKBOX_RE.findall(self._unfenced("Acceptance Criteria")))

    @property
    def risky_surfaces_clear(self) -> bool:
        return self._risk_flag("Risky surfaces touched") == "none"

    @property
    def risk_reasons(self) -> list[str]:
        """The flag lines that raise the slice's risk; empty when it is standard.

        The risky-surfaces line quotes the value as read and normalised, so
        prose after `none` (which reads as touched) is visible to the operator. A long
        value is cut for display only; the derivation sees all of it.
        """
        reasons = []
        if self.approval_needed is True:
            reasons.append("Approval needed before implementation: yes")
        if self.independent_audit_required:
            reasons.append("Independent audit required: yes")
        if not self.risky_surfaces_clear:
            value = self._risk_flag("Risky surfaces touched")
            if value is None:
                reasons.append("Risky surfaces touched: line missing")
            else:
                shown = value if len(value) <= 60 else value[:60] + "..."
                reasons.append(f"Risky surfaces touched: {shown!r}")
        return reasons

    @property
    def plan_risk(self) -> str:
        """Mechanical, immutable risk derivation.

        Elevated iff approval is explicitly required, independent audit is
        required, or any risky surface is declared touched (including when
        the line is missing or unclear — silence is not "none"). This
        derivation happens once, at parse time; later stages record it in
        state and may only raise it, never lower it.
        """
        return "elevated" if self.risk_reasons else "standard"


def plan_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def duplicate_slice_numbers(slices: list[PlanSlice]) -> list[int]:
    counts: dict[int, int] = {}
    for plan_slice in slices:
        counts[plan_slice.number] = counts.get(plan_slice.number, 0) + 1
    return sorted(number for number, count in counts.items() if count > 1)


def verify_plan_unchanged(state: dict[str, Any], plan_path: Path) -> None:
    """Fail closed if the plan file changed since the run was initialized.

    A "frozen" contract that is silently re-read on every slice is not
    frozen: editing the plan mid-run (renumbering slices, widening a
    surface, flipping an approval flag) would otherwise be honored on the
    next slice.
    """
    recorded = state.get("plan", {}).get("sha256")
    if not recorded:
        raise PmError("run state has no frozen plan digest; start a new run")
    current = plan_digest(plan_path)
    if current != recorded:
        raise PmError(
            "plan file changed since this run was initialized "
            f"(recorded sha256 {recorded[:12]}…, current {current[:12]}…); "
            "start a new run for a revised plan"
        )


def parse_plan(path: Path) -> list[PlanSlice]:
    """The plan's slices, in file order.

    Headings are found in the text with fenced code blocks blanked, so a
    line inside a fence (the `## main...origin/main` that opens `git status
    -sb` output, a quoted `### ` label) neither ends a slice or section nor
    starts one. Masking keeps every offset, so bodies and sections are cut
    from the original text and reach a seat verbatim, fences included.
    """
    text = path.read_text(encoding="utf-8")
    masked, _unclosed = mask_fenced_blocks(text)
    headers = list(_SLICE_HEADING_RE.finditer(masked))
    slices: list[PlanSlice] = []
    for index, header in enumerate(headers):
        start = header.end()
        end_candidates = []
        if index + 1 < len(headers):
            end_candidates.append(headers[index + 1].start())
        next_non_slice_heading = re.search(r"^## (?!Slice\s+\d+:).+$", masked[start:], flags=re.MULTILINE)
        if next_non_slice_heading:
            end_candidates.append(start + next_non_slice_heading.start())
        end = min(end_candidates) if end_candidates else len(text)
        body = text[start:end].strip()
        sections = parse_sections(body)
        slices.append(
            PlanSlice(
                number=int(header.group("number")),
                title=header.group("title").strip(),
                body=body,
                sections=sections,
            )
        )
    return slices


def parse_sections(body: str) -> dict[str, str]:
    masked, _unclosed = mask_fenced_blocks(body)
    matches = list(_SECTION_HEADING_RE.finditer(masked))
    sections: dict[str, str] = {}
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        sections[match.group("name").strip()] = body[start:end].strip()
    return sections


def authorized_entry_error(entry: str) -> str | None:
    normalized = normalize_authorized_entry(entry)
    if not normalized:
        return f"entry {entry!r} is empty after normalization"
    if normalized.startswith("/"):
        return f"entry {normalized!r} is absolute; authorized paths must be repository-relative"
    if normalized.startswith("./"):
        return f"entry {normalized!r} has a redundant './' prefix that matches no git path"
    if "\\" in normalized:
        return f"entry {normalized!r} uses a backslash; authorized git paths must use '/' separators"
    if "//" in normalized:
        return f"entry {normalized!r} contains an empty path segment"
    # A backtick-wrapped entry has already had its path extracted, so
    # internal whitespace there is deliberate. Unwrapped whitespace is
    # almost always a trailing annotation ("README.md (new file)") that
    # would silently match no changed path at runtime.
    if any(ch.isspace() for ch in normalized) and not re.match(r"`[^`]+`", entry.strip()):
        return (
            f"entry {normalized!r} contains unwrapped whitespace, which matches no changed path; "
            "backtick-wrap the path itself (`path/to/file` (note)) so annotations are kept out of the match"
        )
    parts = normalized.rstrip("/").split("/")
    if any(part in {".", ".."} for part in parts):
        return f"entry {normalized!r} contains a '.' or '..' path segment that matches no authorized git path"
    return None


def surface_lint(entry: str) -> str | None:
    normalized = normalize_authorized_entry(entry)
    if not normalized:
        return None
    if normalized in _BROAD_SURFACE_ENTRIES:
        return f"entry {normalized!r} authorizes the entire repository, which defeats a frozen surface"
    if normalized in _TOP_LEVEL_ONLY_SURFACE_ENTRIES:
        return f"entry {normalized!r} matches top-level paths only; use '**/*' if recursive authorization is intended"
    basename = normalized.rstrip("/").rsplit("/", 1)[-1].lower()
    if (
        basename in _DEPENDENCY_SURFACE_BASENAMES
        or basename.startswith(_DEPENDENCY_SURFACE_PREFIXES)
        or basename.endswith(_DEPENDENCY_SURFACE_SUFFIXES)
    ):
        return (
            f"entry {normalized!r} looks dependency-shaped; PM's dependency stop is heuristic "
            "(pane markers, prompt prohibitions), not diff inspection — approval-gate this slice "
            "or keep dependency manifests out of unattended surfaces"
        )
    if basename.startswith(_LICENSE_SURFACE_PREFIXES):
        return (
            f"entry {normalized!r} looks license-shaped; license changes are a stop condition PM "
            "cannot mechanically inspect — approval-gate this slice or narrow the surface"
        )
    return None


def directory_surface_lint(entry: str, repo: Path) -> str | None:
    normalized = normalize_authorized_entry(entry)
    if not normalized or normalized.endswith("/"):
        return None
    if has_glob(normalized):
        return None
    if (repo / normalized).is_dir():
        return (
            f"entry {normalized!r} names an existing directory but is written as a plain path. Git "
            "reports changed files, never directories, so this entry can match nothing at all — write "
            f"{normalized + '/'!r} to authorize the subtree as a write envelope, or name the individual "
            "files this slice changes"
        )
    return None


def mask_fenced_blocks(text: str) -> tuple[str, bool]:
    """Blank out fenced code blocks, preserving offsets and line structure.

    A fence line opens with three or more backticks or tildes at any
    indentation, so a fence inside a list item counts; it closes only on a
    line indented at most three columns past its opener, so a fence quoted
    inside a fenced example stays content. Returns the masked text and
    whether a fence was left unclosed. Every heading, section and field scan
    reads the masked text, so nothing inside a fence is machine-consumed;
    `plan_check_report` still refuses a slice-like heading inside a fence and
    an unclosed fence, because either may be planned work that the masking
    would hide.
    """
    masked_lines: list[str] = []
    fence: tuple[str, int, int] | None = None  # character, run length, indentation
    for line in text.split("\n"):
        stripped = line.lstrip(" \t")
        # In columns: a leading tab is four, so it cannot pass for a shallow indent.
        indent = len(line[: len(line) - len(stripped)].expandtabs(4))
        marker: tuple[str, int, str] | None = None
        if stripped[:3] in ("```", "~~~"):
            char = stripped[0]
            run = len(stripped) - len(stripped.lstrip(char))
            rest = stripped[run:].strip()
            # As in CommonMark, a backtick fence's info string holds no
            # backtick: a line that opens with inline code is not a fence.
            if char != "`" or "`" not in rest:
                marker = (char, run, rest)
        if fence is None:
            if marker:
                fence = (marker[0], marker[1], indent)
                masked_lines.append(" " * len(line))
            else:
                masked_lines.append(line)
        else:
            masked_lines.append(" " * len(line))
            closes = marker and marker[0] == fence[0] and marker[1] >= fence[1] and not marker[2]
            if closes and indent <= fence[2] + 3:
                fence = None
    return "\n".join(masked_lines), fence is not None


def literal_prefix(entry: str) -> str:
    """The literal directory part of one normalized authorized-surface entry.

    A plain path is its own prefix; a subtree `dir/` gives `dir`; a glob gives
    the `/`-joined segments before the first segment containing `*`, `?` or
    `[`, which is the empty string when the first segment is already a
    wildcard. The subtree test comes first, as in `git_ops.is_authorized_path`,
    because that matcher reads a trailing-slash entry as a literal prefix even
    when it contains a wildcard character.
    """
    if entry.endswith("/"):
        return entry.rstrip("/")
    literal: list[str] = []
    for segment in entry.split("/"):
        if has_glob(segment):
            break
        literal.append(segment)
    return "/".join(literal)


def protected_overlap(entry: str, protected: list[str]) -> str | None:
    """The first protected entry whose literal prefix overlaps `entry`'s.

    Two prefixes overlap when they are equal or one is a segment-wise prefix
    of the other (`a/b` covers `a/b/c` but not `a/bc`); an empty prefix
    overlaps everything. This deliberately over-refuses rather than computing
    exact glob intersections: a refused author fixes it by writing a literal
    directory disjoint from every protected path, while the floor's check on
    actual changed files stays exact.
    """
    entry_parts = _prefix_segments(literal_prefix(entry))
    for candidate in protected:
        candidate_parts = _prefix_segments(literal_prefix(candidate))
        shared = min(len(entry_parts), len(candidate_parts))
        if entry_parts[:shared] == candidate_parts[:shared]:
            return candidate
    return None


def _prefix_segments(prefix: str) -> list[str]:
    return prefix.split("/") if prefix else []


def load_policy(path: Path, *, repo: Path | None = None) -> dict[str, Any]:
    """Read a protected-paths policy file into its frozen form.

    The file is untrusted operator input: a UTF-8 JSON object whose optional
    `protected_paths` list holds authorized-surface entries (absent means
    none). Every other key, `schema` included, is ignored. Each entry must
    pass `authorized_entry_error` and have a non-empty `literal_prefix`, since
    an entry such as `**/*.py` would overlap every surface and leave no
    disjoint surface to write. A trailing-slash entry may not contain a
    wildcard: the matcher reads it as a literal prefix, so it would protect
    nothing. Entries are normalized and deduplicated in first-seen order. A
    plain entry naming a directory ("instruments", no slash) is legal: at
    `grant` and fact 5 `git_ops.is_protected_path` covers its subtree, in
    agreement with the segment-wise overlap test `protected_overlap` applies
    at plan time.

    With `repo` given, a policy file inside the repository protects itself:
    its repo-relative path is appended unless an entry already protects it
    as `git_ops.is_protected_path` reads entries (so a plain directory entry
    counts), and a later slice cannot loosen the policy by editing it. A
    symlinked policy file is refused: it would be protected at its target,
    not at the tracked link a later node could re-point. So is a path that
    reaches the file through a symlinked directory inside the repository
    (whether the link's target lies inside or outside it), for the same
    reason; a repository that itself sits under a symlinked directory (macOS
    `/tmp`) is fine, since the spelled path is measured from the ancestor
    that resolves to the repository. So, last, is an in-repository path containing
    a glob marker, which the matcher would read as a pattern and so protect
    nothing (`policy[1].json`).
    """
    if path.is_symlink():
        raise PmError(
            f"protected-paths policy file {str(path)!r}: is a symbolic link; name the real file so the "
            "protection lands on the path a later slice would edit"
        )
    resolved = path.resolve()
    label = f"protected-paths policy file {str(resolved)!r}"
    try:
        raw = resolved.read_bytes()
    except OSError as exc:
        raise PmError(f"{label}: cannot be read: {exc.strerror or exc}") from exc
    try:
        document = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise PmError(f"{label}: is not valid UTF-8: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise PmError(f"{label}: is not valid JSON: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        # The decoder's own limits: an integer literal longer than
        # sys.int_max_str_digits, or nesting deeper than the stack allows.
        raise PmError(f"{label}: cannot be decoded as JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise PmError(f"{label}: top-level value must be a JSON object, got {type(document).__name__}")

    raw_entries = document.get("protected_paths", [])
    if not isinstance(raw_entries, list):
        raise PmError(f"{label}: 'protected_paths' must be a list, got {type(raw_entries).__name__}")
    entries: list[str] = []
    for index, item in enumerate(raw_entries):
        if not isinstance(item, str) or not item.strip():
            raise PmError(f"{label}: 'protected_paths'[{index}] must be a non-empty string, got {item!r}")
        entry_error = authorized_entry_error(item)
        if entry_error:
            raise PmError(f"{label}: invalid protected path: {entry_error}")
        normalized = normalize_authorized_entry(item)
        if normalized.endswith("/") and has_glob(normalized):
            # The matcher reads a trailing-slash entry as a literal prefix, so
            # a wildcard inside one matches no real path and protects nothing.
            raise PmError(
                f"{label}: protected path {normalized!r} ends with '/' and contains a wildcard, so it matches "
                "no path and protects nothing; write a literal subtree such as 'src/' or a glob such as "
                "'src/**/*.py'"
            )
        if not literal_prefix(normalized):
            raise PmError(
                f"{label}: protected path {normalized!r} has no literal directory prefix, so it would "
                "overlap every authorized surface; begin it with a literal directory or name the file"
            )
        if normalized not in entries:
            entries.append(normalized)

    if repo is not None:
        resolved_repo = repo.resolve()
        try:
            relative = resolved.relative_to(resolved_repo).as_posix()
        except ValueError:
            relative = None
        # normpath, not resolve: it folds `..` without following links, so
        # this is the path as spelled. The repository may be reached through
        # a link itself (and the CLI passes it resolved), so the spelled
        # in-repository path starts at the outermost ancestor that resolves to
        # the repository; none means a policy named outside it.
        spelled_path = Path(os.path.normpath(path.absolute()))
        spelled = next(
            (
                spelled_path.relative_to(ancestor)
                for ancestor in reversed(spelled_path.parents)
                if ancestor.resolve() == resolved_repo
            ),
            None,
        )
        if spelled is not None and spelled.as_posix() != relative:
            target = repr(relative) if relative is not None else "outside the repository"
            raise PmError(
                f"{label}: {str(path)!r} reaches the file through a symlink inside the repository "
                f"({spelled.as_posix()!r} resolves to {target}); name the real path"
            )
        if relative is not None and has_glob(relative):
            raise PmError(
                f"{label}: its repo-relative path {relative!r} contains a glob character, so the matcher "
                "would read the self-protection entry as a pattern and protect nothing; rename the file"
            )
        if relative is not None and not is_protected_path(relative, entries):
            entries.append(relative)

    return {
        "path": str(resolved),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "protected_paths": entries,
    }


_BACKTICKED_RE = re.compile(r"`([^`\n]+)`")


def dossier_path_lint(text: str, plan_path: Path, repo: Path | None) -> list[str]:
    """At most one warning, naming the files a node plan quotes that a sandboxed child cannot read.

    Only a plan named `plan.md` at `<dossier>/nodes/<node>/`, where `<dossier>/brief.md` is a file, is a
    campaign node plan; any other plan gets none. A sandboxed child reads only its own node directory, so
    each distinct backtick-quoted existing file under the dossier but outside `nodes/<node>/` is named: an
    absolute path, or a relative path that does not also exist in the node directory or, when `repo` is
    given, in the repository (`README.md` is usually a product file). Directories and absent paths are not
    named: a plan names a directory to describe the dossier, not as an input.
    """
    node_dir = Path(os.path.realpath(plan_path)).parent
    dossier = node_dir.parent.parent
    if plan_path.name != "plan.md" or node_dir.parent.name != "nodes" or not (dossier / "brief.md").is_file():
        return []
    named: dict[Path, str] = {}
    for quoted in _BACKTICKED_RE.findall(text):
        token = quoted.strip().rstrip(".,;:!?)")
        if not token or re.search(r"[\s<>*]|://", token):
            continue
        target = Path(os.path.realpath(dossier / token))
        if not target.is_relative_to(dossier) or target.is_relative_to(node_dir) or not target.is_file():
            continue
        local = Path(os.path.realpath(node_dir / token))
        if not os.path.isabs(token) and (
            (local.is_file() and local.is_relative_to(node_dir)) or (repo is not None and (repo / token).exists())
        ):
            continue
        named.setdefault(target, token)
    if not named:
        return []
    return [
        f"dossier paths outside nodes/{node_dir.name}/, which a sandboxed child cannot read: "
        + ", ".join(f"`{token}`" for token in named.values())
        + "; copy what the child needs into the node directory or quote it inline"
    ]


def plan_check_report(path: Path, repo: Path | None = None, protected: list[str] | None = None) -> dict[str, Any]:
    """Whole-plan pre-run sanity check.

    Validates every slice contract up front so a plan defect surfaces before
    any harness launches, instead of mid-run at whichever slice carries it.
    Errors are conditions that would block a slice or hide work (missing
    sections, empty authorized surface, unclear approval flags, duplicate
    numbers, fenced or malformed slice headings, an unclosed fence). Warnings
    are lint for conditions PM cannot mechanically guard against mid-run
    (heuristic stop surfaces, Mode-A-only plan features, dossier paths a
    sandboxed campaign child cannot read). When `repo` is
    given, authorized entries are additionally linted against the worktree.
    When `protected` is given (normalized entries from `load_policy`), every
    valid authorized entry whose literal prefix overlaps a protected path is
    an error.
    `plan_level_sections` lists the level-2 headings outside fenced blocks
    that are not slice headings: text under them reaches no seat.
    """
    text = path.read_text(encoding="utf-8")
    slices = parse_plan(path)
    errors: list[str] = []
    warnings: list[str] = []
    approval_gated: list[str] = []
    slice_risks: list[dict[str, Any]] = []

    masked_text, unclosed_fence = mask_fenced_blocks(text)
    if unclosed_fence:
        errors.append(
            "plan contains an unclosed code fence, which makes heading detection ambiguous; "
            "close the fenced block before running"
        )
    for match in _SLICE_LIKE_HEADING_RE.finditer(text):
        heading = match.group(0)
        if _SLICE_BATCH_HEADING_RE.match(heading):
            continue
        if not masked_text[match.start() : match.end()].strip():
            errors.append(
                f"slice-like heading {heading!r} sits inside a fenced code block, where PM's parser reads "
                "nothing; reword it if it is an example, or fix the fence if it is planned work that would "
                "be silently skipped"
            )
            continue
        if not _SLICE_HEADING_RE.fullmatch(heading):
            errors.append(
                f"malformed slice heading {heading!r}; slice headings must be exactly "
                "'## Slice <N>: <name>' so planned work cannot be silently skipped"
            )

    if not slices:
        errors.append("plan contains no slices (no '## Slice <N>: <name>' headings found)")
    duplicates = duplicate_slice_numbers(slices)
    if duplicates:
        errors.append(
            "plan has duplicate slice numbers: "
            + ", ".join(str(number) for number in duplicates)
            + " (each slice number must be unique so completion tracking cannot silently skip work)"
        )

    for plan_slice in sorted(slices, key=lambda item: item.number):
        prefix = f"{plan_slice.slice_id} ({plan_slice.title})"
        missing = plan_slice.missing_sections
        if missing:
            errors.append(f"{prefix}: missing required sections: {', '.join(missing)}")
        authorized_files = plan_slice.authorized_files
        if not authorized_files:
            errors.append(f"{prefix}: authorized surface has no files allowed to change")
        else:
            for raw_entry in authorized_files:
                entry_error = authorized_entry_error(raw_entry)
                if entry_error:
                    errors.append(f"{prefix}: invalid authorized surface: {entry_error}")
                    continue
                if protected:
                    entry = normalize_authorized_entry(raw_entry)
                    hit = protected_overlap(entry, protected)
                    if hit is not None:
                        errors.append(
                            f"{prefix}: authorized entry {entry!r} reaches protected path {hit!r}; "
                            "give it a literal prefix disjoint from every protected path"
                        )
                lint = surface_lint(raw_entry)
                if lint:
                    warnings.append(f"{prefix}: {lint}")
                if repo is not None:
                    dir_lint = directory_surface_lint(raw_entry, repo)
                    if dir_lint:
                        warnings.append(f"{prefix}: {dir_lint}")
        approval = plan_slice.approval_needed
        if approval is None:
            errors.append(
                f"{prefix}: 'Approval needed before implementation:' must be exactly 'yes' or 'no' "
                "(an unclear value stops the run and cannot be approved away at runtime)"
            )
        elif approval:
            approval_gated.append(plan_slice.slice_id)
        # Shown before `init` freezes it: a slice's risk decides which reviews
        # are mandatory, and a misread flag is otherwise invisible until then.
        slice_risks.append(
            {"slice": plan_slice.slice_id, "risk": plan_slice.plan_risk, "reasons": plan_slice.risk_reasons}
        )
        if plan_slice.difficulty is None:
            errors.append(f"{prefix}: 'Difficulty:' must be exactly one of easy, moderate, hard")
        if plan_slice.criteria_total == 0:
            errors.append(f"{prefix}: 'Acceptance Criteria' must contain at least one '- [ ]' checkbox criterion")

    if _SLICE_BATCH_HEADING_RE.search(masked_text) or _BATCH_BULLET_RE.search(masked_text):
        warnings.append(
            "plan defines slice batches: batches bind in Mode A sessions only — PM (Mode B) runs "
            "atomic slices in plan order and ignores batch groupings"
        )

    warnings += dossier_path_lint(text, path, repo)

    plan_level_sections: list[str] = []
    for match in _LEVEL2_HEADING_RE.finditer(masked_text):
        title = match.group("title").strip()
        if title and not _SLICE_HEADING_RE.fullmatch(match.group(0)) and title not in plan_level_sections:
            plan_level_sections.append(title)

    return {
        "plan_path": str(path),
        "slice_count": len(slices),
        "errors": errors,
        "warnings": warnings,
        "approval_gated": approval_gated,
        "slice_risks": slice_risks,
        "plan_level_sections": plan_level_sections,
        "protected_count": len(protected or []),
    }


def next_slice(slices: list[PlanSlice], state: dict[str, Any]) -> PlanSlice | None:
    """First slice, in plan order, not already accepted or attested in state."""
    completed: set[str] = set()
    for entry in state.get("slices", []):
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        if str(entry.get("status", "")).lower() in _COMPLETED_SLICE_STATUSES:
            completed.add(str(entry["id"]))
    for plan_slice in sorted(slices, key=lambda item: item.number):
        if plan_slice.slice_id not in completed:
            return plan_slice
    return None


def eligibility(
    plan_slice: PlanSlice, approved_slice_ids: frozenset[str] | set[str] = frozenset()
) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    missing = plan_slice.missing_sections
    if missing:
        reasons.append(f"missing required sections: {', '.join(missing)}")
    authorized_files = plan_slice.authorized_files
    if not authorized_files:
        reasons.append("authorized surface has no files allowed to change")
    else:
        invalid_entries = [error for entry in authorized_files if (error := authorized_entry_error(entry))]
        if invalid_entries:
            reasons.append("invalid authorized surface: " + "; ".join(invalid_entries))
    approval = plan_slice.approval_needed
    if approval is True and plan_slice.slice_id not in approved_slice_ids:
        reasons.append("slice is approval-needed (record operator approval with the approve command to run it)")
    elif approval is None:
        # A recorded approval clears only an explicit `yes`. An unclear flag
        # is a planning defect, not an approval question, so it stays
        # blocking regardless of any recorded approval.
        reasons.append("approval-needed risk flag is missing or unclear")
    return not reasons, reasons


def plan_slice_by_id(slices: list[PlanSlice], slice_id: str) -> PlanSlice | None:
    for plan_slice in slices:
        if plan_slice.slice_id == slice_id:
            return plan_slice
    return None


def slice_grants(state: dict[str, Any], slice_id: str) -> list[dict[str, Any]]:
    """Recorded PM surface grants for one slice, in grant order.

    Malformed entries are skipped rather than raised on: `state._validate_shape`
    already refuses to load state whose grants are not well-formed, so anything
    reaching here is defensive.
    """
    for entry in state.get("slices", []):
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        if entry["id"] == slice_id:
            return [g for g in entry.get("grants") or [] if isinstance(g, dict) and str(g.get("path") or "").strip()]
    return []


def protected_paths(state: dict[str, Any]) -> list[str]:
    """The run's frozen protected paths, copied from the policy file at `init`.

    Tolerant: an absent or non-dict `policy`, or a policy without the key (a
    run initialized before protected paths existed), protects nothing.
    `state._validate_shape` already refuses a malformed list, so the entries
    reaching here are non-empty strings. The policy file itself is never
    re-read: what `init` froze is what the run enforces.
    """
    policy = state.get("policy")
    if not isinstance(policy, dict):
        return []
    return list(policy.get("protected_paths") or [])


def effective_authorized_files(plan_slice: PlanSlice, state: dict[str, Any]) -> list[str]:
    """The frozen plan surface plus every recorded PM grant path — the surface
    floor fact 5 actually checks.

    Grants only ever widen: the plan's own entries always come first and are
    never removed, so an effective surface can never be narrower than the
    frozen one. The plan FILE is untouched by a grant; fact 1's digest still
    holds byte-exactly.
    """
    return [*plan_slice.authorized_files, *(str(g["path"]).strip() for g in slice_grants(state, plan_slice.slice_id))]


def format_grant(grant: dict[str, Any]) -> str:
    """One human-readable line for one recorded grant, shared by the Developer
    prompt, the Reviewer prompt, the slice assessment, and the run report, so a
    grant reads identically wherever a human meets it. Evidence whitespace is
    collapsed because the prompt blocks sit above the frozen contract, where a
    multi-line item could imitate a later prompt section.
    """
    evidence = " ".join(str(grant.get("evidence") or "").split())
    return f"{grant.get('path')} — granted {grant.get('at')}: {evidence}"
