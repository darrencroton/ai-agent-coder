"""Template rendering for the Developer and Reviewer prompts.

The only prompt-shaping logic in the package lives here. Every other module
that needs rendered prompt text calls into this one — no inline prompt
fragments in `slice_ops.py`, `review.py`, or anywhere else. Templates are not
owned by this module: they live in ``references/developer-prompt.md`` and
``references/reviewer-prompt.md`` as single fenced ```md blocks, so wording
can be edited without touching code.

`compile_skill_bundle` independently implements the transitive skill-bundle
embedding that ``skills/orchestrator/`` also performs; this module shares no
code with it and never imports from it.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import PmError
from .plan import PlanSlice
from .plan import format_grant

# skills/project-manager/scripts/pm_lib/prompts.py -> parents[2] is
# skills/project-manager/, so references/ sits alongside scripts/.
_DEFAULT_REFERENCE_PATH = Path(__file__).resolve().parents[2] / "references" / "developer-prompt.md"
_DEFAULT_REVIEWER_REFERENCE_PATH = Path(__file__).resolve().parents[2] / "references" / "reviewer-prompt.md"
# ... -> parents[3] is skills/, the root every skill package lives under.
_DEFAULT_SKILLS_ROOT = Path(__file__).resolve().parents[3]

_MD_FENCE_RE = re.compile(r"```md\n(?P<body>.*?)\n```", re.DOTALL)
_MARKDOWN_LINK_RE = re.compile(r"\[[^\]]*\]\((?P<target>[^)]+)\)")
_HEADING_RE = re.compile(r"^#{1,6} .*$", re.MULTILINE)
# The paragraph of a prompt template that renders only for a seat inside an
# `srt` sandbox. A match runs from a line that is exactly `[sandboxed]`
# through a line that is exactly `[/sandboxed]` and the blank line that must
# follow it; `body` is the text between the two marker lines. Unsandboxed,
# the whole match is removed, so the render is exactly the template without
# it; sandboxed, it is replaced by `body` and that blank line. The wording
# stays in the template, like every other prompt line.
_SANDBOX_BLOCK_RE = re.compile(r"^\[sandboxed\]\n(?P<body>.*?)\n\[/sandboxed\]\n\n", re.DOTALL | re.MULTILINE)
# A block body holding either marker, even a slightly malformed one such as
# `[/sandboxed ]`, means the pattern ran past a closer it did not recognise
# and swallowed the prose of the next block; and a marker, exact or
# malformed, left anywhere after the substitution belongs to a block the
# pattern could not match (a stray space or prefix, no blank line after it),
# whose paragraph would otherwise reach the seat unannounced or with its
# markers. `_apply_sandbox_block` refuses both.
_SANDBOX_MARKER_PREFIX_RE = re.compile(r"\[/?sandboxed")

_STEER_MESSAGE_HEADING = "## Steer Message Template"
_LAUNCH_POINTER_HEADING = "## Launch Pointer"
_ANSWER_POINTER_HEADING = "## Answer Pointer"
_NOTE_POINTER_HEADING = "## Note Pointer"
_CHILD_LAUNCH_POINTER_HEADING = "## Child Launch Pointer"


def _section_text(text: str, heading: str | None) -> str:
    """The slice of `text` scoped to `heading`.

    `heading` is None for the file's leading section (from the top through
    the line just before the second heading, or the whole file when there
    is at most one heading) — this is what keeps `load_template`'s existing
    single-block callers (the developer and reviewer prompt templates)
    working unchanged as more sections are added to the same file. A named
    `heading` (matched verbatim, e.g. "## Steer Message Template") returns
    the text between that heading line and the next heading or end of file;
    PmError if no heading matches exactly.
    """
    headings = list(_HEADING_RE.finditer(text))
    if heading is None:
        if len(headings) <= 1:
            return text
        return text[: headings[1].start()]
    for index, match in enumerate(headings):
        if match.group(0).strip() == heading:
            end = headings[index + 1].start() if index + 1 < len(headings) else len(text)
            return text[match.end() : end]
    raise PmError(f"heading {heading!r} not found")


def load_template(reference_path: Path | None = None, *, heading: str | None = None) -> str:
    """Extract the single ```md fenced block from `reference_path`, scoped
    to `heading` (the file's leading section when `heading` is None).

    PmError, naming the file, when the block is absent or there is more
    than one within that scope — a reference file's section is expected to
    carry exactly one rendered prompt, not a menu of alternatives.
    """
    path = reference_path or _DEFAULT_REFERENCE_PATH
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PmError(f"developer prompt template could not be read: {path} ({exc})") from exc

    section = _section_text(text, heading)
    matches = _MD_FENCE_RE.findall(section)
    scope = f"heading {heading!r} of" if heading else "developer prompt template"
    if not matches:
        raise PmError(f"no fenced ```md block found in {scope}: {path}")
    if len(matches) > 1:
        raise PmError(f"more than one fenced ```md block found in {scope}: {path}")
    return matches[0]


def _render_grant_lines(grants: list[dict[str, Any]] | None) -> str:
    """One line per recorded PM surface grant, or the literal `none`.

    `none` (not an empty string) so a template that always shows the field
    reads honestly when nothing was granted.
    """
    if not grants:
        return "none"
    return "\n".join(f"- {format_grant(grant)}" for grant in grants)


def _render(template: str, path: Path, what: str, **fields: Any) -> str:
    """`template.format(**fields)`, turning a template authoring error into a
    PmError that names the file and the fix."""
    try:
        return template.format(**fields)
    except (KeyError, IndexError, ValueError) as exc:
        raise PmError(
            f"{what} template {path} has an unresolved or stray brace "
            f"({exc}); escape literal '{{' / '}}' as '{{{{' / '}}}}' per the template's editing note"
        ) from exc


def _apply_sandbox_block(source: str, path: Path, label: str, sandboxed: bool) -> str:
    """Resolve the template's `[sandboxed]` paragraphs for one render.

    Returns `source` with every matched block replaced by its body (when
    `sandboxed`) or removed. Refuses, in both modes and naming `path`, a
    template whose markers do not pair up: a match whose body holds another
    marker (a malformed closer let the non-greedy pattern swallow the prose
    between two blocks) or a marker, exact or malformed (`[sandboxed ]`),
    left after the substitution. Refuses a
    sandboxed render of a template with no block or an empty one, since the
    session would run inside a boundary it was never told about. `label`
    names the template in the error text.
    """
    matches = list(_SANDBOX_BLOCK_RE.finditer(source))
    template = _SANDBOX_BLOCK_RE.sub(r"\g<body>\n\n" if sandboxed else "", source)
    if any(_SANDBOX_MARKER_PREFIX_RE.search(match.group("body")) for match in matches) or (
        _SANDBOX_MARKER_PREFIX_RE.search(template)
    ):
        raise PmError(f"{label} template has a malformed [sandboxed] block: {path}")
    if sandboxed and not (matches and all(match.group("body").strip() for match in matches)):
        raise PmError(f"{label} template has an empty or no [sandboxed] paragraph for a sandboxed render: {path}")
    return template


def render_developer_prompt(
    plan_slice: PlanSlice,
    *,
    plan_path: Path,
    artifact_dir: Path,
    notes_path: Path,
    result_path: Path,
    before_head: str | None = None,
    granted_surface: list[dict[str, Any]] | None = None,
    question_path: Path | None = None,
    exclusions: str | None = None,
    reference_path: Path | None = None,
    skills_root: Path | None = None,
    sandboxed: bool = False,
) -> str:
    """Render the Developer prompt for one slice launch.

    Section texts (`intended_change`, `acceptance_criteria`, …) come from
    `plan_slice.sections` verbatim, with only trailing whitespace stripped —
    the plan author's wording and formatting is not otherwise touched.

    `lint_script` is resolved to an absolute path here rather than left as a
    bare `lint.py` in the template: a Developer given an unrunnable command
    substitutes a plausible one, and the observed substitution
    (`ruff check --diff HEAD`, which treats the ref as a path, lints nothing
    and exits 0) recorded a false pass in `validation.md`.

    `lint_base` is interpolated for the same reason: the template used to
    hardcode `--base HEAD`, which is correct only until the Developer commits.
    The slice's `before_head` is correct on every attempt.

    `question_path` is where the Developer writes a question for PM; it
    defaults to `question.md` in `artifact_dir`, the path `start_slice` also
    exports as `PM_QUESTION_PATH`.

    `exclusions` is the campaign's Exclusions text frozen in run state, or
    None for the template's literal `none`. It is substituted as a value after
    the `[sandboxed]` paragraphs are resolved, so braces and marker lines in it
    are plain text. The wording that binds the seat to it is the template's.

    `sandboxed` keeps the template's `[sandboxed]` paragraph (what an `srt`
    sandbox denies the session); otherwise it is removed. A sandboxed render
    of a template without one raises `PmError` rather than silently omitting
    the boundary the session runs inside, as does one whose paragraph is
    empty, and so does any render that leaves a marker behind (a malformed
    block).
    """
    template_path = reference_path or _DEFAULT_REFERENCE_PATH
    source = load_template(template_path)
    template = _apply_sandbox_block(source, template_path, "developer prompt", sandboxed)
    sections = plan_slice.sections
    lint_script = (skills_root or _DEFAULT_SKILLS_ROOT) / "lint" / "scripts" / "lint.py"
    fields: dict[str, Any] = {
        "lint_script": str(lint_script),
        # Absent before_head means no commit to diff against; HEAD is then correct.
        "lint_base": before_head or "HEAD",
        "plan_path": str(plan_path),
        "slice_id": plan_slice.slice_id,
        "slice_title": plan_slice.title,
        "artifact_dir": str(artifact_dir),
        "notes_path": str(notes_path),
        "result_path": str(result_path),
        "question_path": str(question_path or artifact_dir / "question.md"),
        "intended_change": sections.get("Intended Change", "").rstrip(),
        "acceptance_criteria": sections.get("Acceptance Criteria", "").rstrip(),
        "authorized_surface": sections.get("Authorized Surface", "").rstrip(),
        "granted_surface": _render_grant_lines(granted_surface),
        "explicit_non_goals": sections.get("Explicit Non-Goals", "").rstrip(),
        "risk_flags": sections.get("Risk Flags", "").rstrip(),
        "validation_plan": sections.get("Validation Plan", "").rstrip(),
        "rollback_path": sections.get("Rollback Path", "").rstrip(),
        "exclusions": exclusions or "none",
    }
    return _render(template, template_path, "developer prompt", **fields)


def render_launch_pointer(prompt_path: Path, *, reference_path: Path | None = None) -> str:
    """Render the one-line launch pointer that tells a fresh Developer
    session to read its full contract from `prompt_path`.

    The complete frozen contract is written to `prompt_path` in the slice
    artifact directory; only this short pointer is injected into the
    session, so delivery never depends on a harness TUI accepting a multi-KB
    paste — some silently truncate one. Sourced from the "## Launch Pointer"
    section of `references/developer-prompt.md` so the wording lives in
    exactly one place. The result must be a single line — a newline would be
    rejected by `sessions.send_prompt`.
    """
    path = reference_path or _DEFAULT_REFERENCE_PATH
    template = load_template(path, heading=_LAUNCH_POINTER_HEADING)
    return _render(template, path, "launch pointer", prompt_path=str(prompt_path))


def render_steer_pointer(correction_path: Path, *, reference_path: Path | None = None) -> str:
    """Render the one-line steer pointer that tells a live Developer session
    to read a `finalize --steer` correction from `correction_path`.

    The correction is written verbatim to `correction_path` for the same
    reason the launch contract is (see `render_launch_pointer`): it can be
    long and multi-line, and no harness TUI is trusted with such a paste.
    Wording is sourced from the "## Steer Message Template" section of
    `references/developer-prompt.md` so it lives in exactly one place. The
    result must be one line — `sessions.send_line` rejects a newline.
    """
    path = reference_path or _DEFAULT_REFERENCE_PATH
    template = load_template(path, heading=_STEER_MESSAGE_HEADING)
    return _render(template, path, "steer message", correction_path=str(correction_path))


def render_answer_pointer(answer_path: Path, *, reference_path: Path | None = None) -> str:
    """Render the one-line pointer that tells a live session to read its
    supervisor's answer to its question from `answer_path`.

    The answer is written verbatim to `answer_path` for the reason a steer
    correction is (see `render_steer_pointer`): it may be multi-line, and no
    harness TUI is trusted with such a paste. Wording is sourced from the
    "## Answer Pointer" section of `references/developer-prompt.md` so it
    lives in exactly one place. The result must be one line —
    `sessions.send_line` rejects a newline.
    """
    path = reference_path or _DEFAULT_REFERENCE_PATH
    template = load_template(path, heading=_ANSWER_POINTER_HEADING)
    return _render(template, path, "answer pointer", answer_path=str(answer_path))


def render_note_pointer(note_path: Path, *, reference_path: Path | None = None) -> str:
    """Render the one-line pointer that tells a live child PM session to read
    its Campaign Manager's note from `note_path`.

    The note is written verbatim to `note_path` for the reason an answer is
    (see `render_answer_pointer`): it may be multi-line, and no harness TUI is
    trusted with such a paste. Wording is sourced from the "## Note Pointer"
    section of `references/developer-prompt.md` so it lives in exactly one
    place. The result must be one line — `sessions.send_line` rejects a
    newline.
    """
    path = reference_path or _DEFAULT_REFERENCE_PATH
    template = load_template(path, heading=_NOTE_POINTER_HEADING)
    return _render(template, path, "note pointer", note_path=str(note_path))


def render_child_launch_pointer(launcher_path: Path, *, reference_path: Path | None = None) -> str:
    """Render the one-line pointer that tells a fresh child PM session to
    read its Campaign Manager's launcher from `launcher_path`.

    The child's counterpart of `render_launch_pointer`: `launch-child`
    copies the launcher to `launcher.md` in the child worktree's
    `.pm/campaign/` and injects only this line, for the same reason. Wording
    is sourced from the "## Child Launch Pointer" section of
    `references/developer-prompt.md` so it lives in exactly one place. The
    result must be one line — `sessions.send_prompt` rejects a newline.
    """
    path = reference_path or _DEFAULT_REFERENCE_PATH
    template = load_template(path, heading=_CHILD_LAUNCH_POINTER_HEADING)
    return _render(template, path, "child launch pointer", launcher_path=str(launcher_path))


# --- Transitive skill-bundle embedding --------------------------------------


def compile_skill_bundle(
    skill_name: str,
    *,
    skills_root: Path | None = None,
    include_reference: Callable[[Path], bool] | None = None,
) -> str:
    """Embed `skills/<skill_name>/SKILL.md` plus every locally-linked
    Markdown resource it transitively references, breadth-first.

    A `[text](target)` link is followed when: it is not a bare URL
    (contains no ``://``), it is not a pure in-page anchor (empty once its
    ``#fragment`` is stripped), and the resolved path's suffix is `.md`.
    Every followed file must resolve inside the skill's own directory — a
    link that escapes it (e.g. `../outside.md`) raises `PmError` naming the
    escaping path, checked before existence so an escape is never masked as
    a missing-file error. A missing linked file also raises `PmError`.
    Files are deduplicated (a diamond of links embeds its target once).
    `include_reference`, when given, is asked about each linked file (never
    `SKILL.md` itself) by its resolved path; a file it rejects is neither
    embedded nor followed, so a caller can leave out the resources that do not
    apply to the work at hand.

    Each file is rendered as a delimited block:
    ``BEGIN EMBEDDED SKILL FILE: <path>`` / content / ``END EMBEDDED SKILL
    FILE: <path>``, joined with a blank line between files.
    """
    root = skills_root or _DEFAULT_SKILLS_ROOT
    skill_dir = (root / skill_name).resolve()
    entry = (skill_dir / "SKILL.md").resolve()
    if not entry.is_file():
        raise PmError(f"skill {skill_name!r} has no SKILL.md at {entry}")

    pending: list[Path] = [entry]
    seen: set[Path] = set()
    rendered: list[str] = []
    while pending:
        path = pending.pop(0)
        if path in seen:
            continue
        seen.add(path)
        try:
            path.relative_to(skill_dir)
        except ValueError:
            raise PmError(
                f"skill resource referenced by {skill_name!r} escapes its own skill directory {skill_dir}: {path}"
            ) from None
        if not path.is_file():
            raise PmError(f"skill resource referenced by {skill_name!r} is missing: {path}")
        text = path.read_text(encoding="utf-8")
        rendered.append(f"BEGIN EMBEDDED SKILL FILE: {path}\n{text.rstrip()}\nEND EMBEDDED SKILL FILE: {path}")
        for match in _MARKDOWN_LINK_RE.finditer(text):
            target = match.group("target").split("#", 1)[0].strip()
            if not target or "://" in target:
                continue
            candidate = (path.parent / target).resolve()
            if candidate.suffix.lower() != ".md":
                continue
            if include_reference is not None and not include_reference(candidate):
                continue
            pending.append(candidate)
    return "\n\n".join(rendered)


def render_reviewer_prompt(
    *,
    skill_name: str,
    repo: str,
    slice_id: str,
    slice_title: str,
    plan_path: str,
    before_head: str | None,
    reviewed_head: str,
    diff_path: str,
    changed_files: list[str],
    intended_change: str,
    acceptance_criteria: str,
    authorized_surface: str,
    explicit_non_goals: str,
    risk_flags: str,
    validation_plan: str,
    validation_record: str | None = None,
    include_reference: Callable[[Path], bool] | None = None,
    drift_audit_report: str | None = None,
    pm_adjudications: str | None = None,
    pm_surface_grants: list[dict[str, Any]] | None = None,
    exclusions: str | None = None,
    reference_path: Path | None = None,
    skills_root: Path | None = None,
    sandboxed: bool = False,
) -> str:
    """Render the Reviewer prompt for one commissioned review.

    Embeds the named skill's complete transitive bundle
    (`compile_skill_bundle`) so the review contract survives a harness with
    no skill loader of its own. `drift_audit_report` is the readable path to a
    drift-audit report already recorded fresh against this exact range, or None
    for the template's literal `none` — the authorization wording itself lives
    in the template, not here.

    `pm_adjudications` is PM's curated list of rulings already settled earlier
    in the run, or None for the template's literal `none`. It bounds reviewer
    attention only; the template — not this module — carries the wording that
    forbids treating it as widening scope or as licence to suppress dissent.

    `pm_surface_grants` is the run's recorded PM surface grants for this
    slice, or None for the template's literal `none`. Rendered through the
    same `_render_grant_lines` helper `render_developer_prompt` uses, so the
    Developer and the Reviewer read one identical list of what was granted.

    `exclusions` is the text `render_developer_prompt` takes, rendered the same
    way.

    `validation_plan` is the slice's *Validation Plan* text, as the Developer
    reads it. `validation_record` is the Developer's own `validation.md`, or
    None for the template's literal `none`; the template's heading calls it
    evidence pointers, not a verdict. `include_reference` narrows the embedded
    bundle's linked files (see `compile_skill_bundle`).

    `sandboxed` keeps the template's `[sandboxed]` paragraph, as for
    `render_developer_prompt`, and raises the same way when it is missing.
    """
    template_path = reference_path or _DEFAULT_REVIEWER_REFERENCE_PATH
    source = load_template(template_path)
    template = _apply_sandbox_block(source, template_path, "reviewer prompt", sandboxed)
    skill_bundle = compile_skill_bundle(skill_name, skills_root=skills_root, include_reference=include_reference)
    changed_files_text = "\n".join(f"  - {path}" for path in changed_files) if changed_files else "  - (none)"
    fields: dict[str, Any] = {
        "skill_name": skill_name,
        "repo": repo,
        "slice_id": slice_id,
        "slice_title": slice_title,
        "plan_path": plan_path,
        "before_head": before_head or "(none — first commit of the run)",
        "reviewed_head": reviewed_head,
        "diff_path": diff_path,
        "changed_files": changed_files_text,
        "drift_audit_report": drift_audit_report or "none",
        "pm_adjudications": pm_adjudications or "none",
        "pm_surface_grants": _render_grant_lines(pm_surface_grants),
        "intended_change": intended_change,
        "acceptance_criteria": acceptance_criteria,
        "authorized_surface": authorized_surface,
        "explicit_non_goals": explicit_non_goals,
        "risk_flags": risk_flags,
        "validation_plan": validation_plan or "none",
        "exclusions": exclusions or "none",
        "validation_record": validation_record or "none",
        "skill_bundle": skill_bundle,
    }
    return _render(template, template_path, "reviewer prompt", **fields)
