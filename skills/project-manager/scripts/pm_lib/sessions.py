"""tmux session lifecycle: launch, readiness, injection, capture, liveness.

This module owns *all* tmux and harness-process contact — no other module in
this package shells out to tmux, with two exceptions in `sandbox`: the
sandboxed server itself, which `srt` wraps, and the `display-message` that
reads that server's pid. It never judges anything beyond the
interactive-dialog marker scan (`scan_dialog_markers`), which is pure text parsing
guarding PM's own keystrokes in `send_prompt`/`send_line` and reported as a
signal by `observe`. It is not a floor fact: whether a visible message means
the run must stop is the PM agent's reading, not this module's.

No injection path here sends more than one line into a pane: both `send_prompt`
and `send_line` refuse a newline, so multi-line content only ever reaches a
session as a file the pointer names. Neither bounds a line's length: the
newline refusal defeats paste splitting outright, while truncation is only
defeated by pointers staying far below any observed input limit — a guarantee
of practice, not of code. See `send_prompt` for both failure modes.

The readiness banners and dialog-marker strings are field observations of
external tools; the code around them is independent.
"""

from __future__ import annotations

import functools
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, NamedTuple

from . import PmError
from . import TypedNotSubmitted

# --- Dialog markers ---------------------------------------------------------

# Directory-trust / folder-trust dialogs from the interactive TUIs. If any of
# these is on screen when PM is about to submit, a blind Enter would confirm
# it (for example auto-trusting a directory) — exactly the kind of side
# effect PM must not cause.
TRUST_PROMPT_MARKERS: tuple[str, ...] = (
    "Do you trust the contents of this directory",
    "Do you trust the files in this folder",
    "Do you trust the files in this directory",
    # Qwen's phrasing, and its dialog defaults to "Trust folder" — an
    # unrecognized one would be confirmed by the launch injection's Enter.
    "Do you trust this folder",
    # Claude Code 2.1.319's phrasing ("Quick safety check: Is this a project
    # you created or one you trust?", options "No, exit" and "Yes, I trust
    # this folder"). Its default is the exit, so an unrecognized one ended
    # the session on the launch pointer's Enter, with no transcript and no
    # pane left to read; found by the first sandboxed Claude child launched
    # under that version.
    "Is this a project you created or one you trust",
    "Yes, I trust this folder",
)

_LITERAL_MARKERS: dict[str, tuple[str, ...]] = {
    "trust_prompt": TRUST_PROMPT_MARKERS,
    "approval_prompt": (
        "Do you want to proceed?",
        "Approve this action",
        "Allow this command",
        "Allow execution of",
        "Waiting for user confirmation",
        "requires approval",
        "requires manual approval",
        "approval required",
    ),
    "credential_prompt": (
        "Enter API key",
        "Enter password",
        "Enter your password",
        "Login required",
        "Please log in",
        "Sign in to continue",
        "MFA",
        "two-factor",
    ),
    # Prompt-shaped phrases only: an outcome like "Permission denied" is not a
    # prompt and fires on a slice's own test evidence.
    "permission_prompt": (
        "Grant permission",
        "requires permission",
        "allow access",
    ),
    # Claude Code asks this when the signed-in account has changed since the
    # session began, and its first option is "Exit Claude Code": the second Enter
    # ended two Developers. These are its last option and the text of the
    # confirmation that follows, not its title, which the notice that stays on
    # the pane afterwards repeats ("… another account, so nothing was sent").
    "account_prompt": (
        "Continue, and don't ask again for",
        "Continuing this conversation in a new account",
    ),
    # Claude Code's transcript view (Ctrl+O) replaces the input box, so a line
    # typed into it goes nowhere and its Enter does not submit.
    "transcript_view": ("Showing detailed transcript",),
}


@functools.lru_cache(maxsize=None)
def _literal_marker_re(marker: str) -> re.Pattern[str]:
    """A marker that is one bare word matches on boundaries; all others stay
    substrings.

    "MFA" as a substring matched inside unrelated words — any pane showing a
    path like `/tmp/tmpq8mfa2z1/` scanned as a credential prompt, and a false
    marker refuses every send and ends `observe --wait` early. Everything else keeps substring matching so a real prompt
    a pane renders flush against other characters ("xxxEnter API key", the
    mid-token wrap case) still matches; the accepted cost is that negated
    prose can match too ("no approval required", "disallow access"), which
    fails toward stopping and is the safer direction here.

    The test is a pure word token, not the absence of spaces: "two-factor" is
    a hyphenated phrase, and bounding it would lose "xxxTwo-factor".

    An occurrence directly preceded by a quote character (`"`, `'`, a
    backtick, or a curly opening quote) never matches. On a pane, quoted
    marker text is not a dialog a harness renders: it is a command echo
    (`observe --seen-marker "Showing detailed transcript"`, visible in the
    child's own pane), the toolkit's `dialog marker: ... (matched '...')` line
    printed there, or prose quoting a marker. A child PM acknowledging a
    marker by running that command ended `wait-child` on the echo of the
    command itself. The scan lowercases and whitespace-normalises first, so
    in every such echo the quote sits directly against the literal. The
    rule is a heuristic about how the harnesses render: every dialog seen so
    far is bare or behind box-drawing characters, which still match, and a
    harness that rendered a quote directly before a marker would be missed.
    """
    body = re.escape(marker.lower())
    unquoted = "(?<![\"'`‘“])"
    if not marker.isalnum():
        return re.compile(unquoted + body)
    return re.compile(rf"{unquoted}\b{body}\b")


def scan_dialog_markers(text: str) -> dict[str, Any]:
    """The interactive-dialog marker scan that guards PM's own keystrokes.

    Whitespace-normalizes and lowercases, then looks for the literal dialog
    strings above. A prompt wrapped across terminal rows still matches because
    capture rejoins wrapped lines first (`pane_text`); this normalization alone
    would not rescue a marker split mid-token.

    Deliberately narrow, and deliberately not a stop-condition oracle. Two
    keyword families used to live here and were removed: usage-limit regexes
    that stopped a run on Claude Code's informational "You've reached 85% of
    your weekly limit", and an external-side-effect regex that fired on
    ordinary domain prose ("Update the release notes for this change?").
    Both were trying to reach a semantic conclusion — that a human is being
    asked something — from keyword matching on a rendered TUI. That is the PM
    agent's reading of the pane, recorded in its assessment. What is left are
    the literal dialog strings the harnesses actually render, which is what a
    blind Enter could answer.
    """
    normalized = re.sub(r"\s+", " ", text or "")
    lowered = normalized.lower()
    matches: dict[str, Any] = {"present": False, "kinds": [], "markers": []}

    for kind, markers in _LITERAL_MARKERS.items():
        for marker in markers:
            if _literal_marker_re(marker).search(lowered):
                matches["present"] = True
                if kind not in matches["kinds"]:
                    matches["kinds"].append(kind)
                matches["markers"].append(marker)

    return matches


def dialog_marker_detail(dialog_markers: dict[str, Any]) -> str:
    """Kinds plus the matched strings — a refusal that names only its kinds
    leaves PM guessing which line of the pane it objected to, and so unable to
    tell a real dialog from a false match."""
    kinds = ", ".join(dialog_markers["kinds"])
    markers = "; ".join(repr(marker) for marker in dialog_markers["markers"])
    return f"{kinds} (matched {markers})" if markers else kinds


def unseen_markers(dialog_markers: dict[str, Any], seen: Iterable[str]) -> list[str]:
    """The matched marker literals not named in `seen` (compared exactly).

    `observe`/`wait-child --seen-marker TEXT` is how a supervisor says a marker
    on a static screen is one it has read and judged; only the others end a wait.
    """
    seen_texts = set(seen)
    return [marker for marker in dialog_markers["markers"] if marker not in seen_texts]


# --- tmux process plumbing --------------------------------------------------


def tmux_argv(*args: str) -> list[str]:
    """The `tmux` argv to run, honouring the `PM_TMUX_SOCKET` server override.

    Unset (the default), PM uses the caller's default tmux server, so an
    operator can `tmux attach` to a Developer session in the usual way. Set,
    every PM tmux call is confined to that named server via `-L`.

    `-L` is the reliable spelling: `TMUX_TMPDIR` is ignored whenever `$TMUX`
    is already set, which is exactly the case when PM itself runs inside
    tmux — so a run that believed it was isolated would silently operate on
    the caller's real server, where a session sweep can destroy the
    operator's own windows.
    """
    socket = os.environ.get("PM_TMUX_SOCKET", "").strip()
    return ["tmux", *(("-L", socket) if socket else ()), *args]


def _run_tmux(*args: str) -> subprocess.CompletedProcess:
    argv = tmux_argv(*args)
    try:
        return subprocess.run(argv, check=False, text=True, capture_output=True)
    except OSError:
        return subprocess.CompletedProcess(args=argv, returncode=127, stdout="", stderr="tmux not found")


def _tmux_or_raise(args: list[str], error_prefix: str) -> subprocess.CompletedProcess:
    result = _run_tmux(*args)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise PmError(f"{error_prefix}: {detail}" if detail else error_prefix)
    return result


def session_name(run_id: str, slice_number: int, attempt: int) -> str:
    """`pm-<run_id>-s<NN>a<N>` — `sessions_for_run` recovers a run's sessions."""
    return f"pm-{run_id}-s{slice_number:02d}a{attempt}"


def sessions_for_run(run_id: str) -> list[str]:
    """Live sessions belonging to exactly `run_id`.

    Matched against the full `session_name` shape rather than by string
    prefix. A `pm-<run_id>` prefix test is not equivalent: run `X` would
    also match run `X-2`'s sessions, and `-2` is precisely the suffix
    `state.new_run_id` appends on a local id collision — so reaping one run
    could kill a different, live run's Developer session.
    """
    pattern = re.compile(rf"^pm-{re.escape(run_id)}-s\d+a\d+$")
    return [name for name in _session_names() if pattern.match(name)]


# A supervising session's identity and messaging credentials must not reach a
# seat it launches: the PM run capability token, and the identity and
# messaging variables Claude Code sets in its own subprocesses. Its behaviour
# defaults (`GIT_EDITOR`, `COREPACK_ENABLE_AUTO_PIN`,
# `NoDefaultCurrentDirectoryInExePath`) and the configuration variables an
# owner sets (`CLAUDE_CODE_USE_BEDROCK`) are deliberately not listed, so they
# still reach seats.
SEAT_ENV_DROPPED = (
    "PM_RUN_TOKEN",
    "CLAUDECODE",
    "CLAUDE_PID",
    "AI_AGENT",
    "CLAUDE_EFFORT",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_BRIDGE_SESSION_ID",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_CODE_SESSION_ATTENDED",
    "CLAUDE_CODE_MESSAGING_SOCKET",
    "CLAUDE_CODE_MESSAGING_TOKEN",
    # The inline configuration that pins an OpenCode seat's model: scoped to
    # that seat, whose own command sets it again after the unset, never
    # inherited by the seats and reviewers an OpenCode child PM launches.
    "OPENCODE_CONFIG_CONTENT",
)


def seat_environ() -> dict[str, str]:
    """This process's environment less `SEAT_ENV_DROPPED`: what a seat's
    process is started with."""
    return {name: value for name, value in os.environ.items() if name not in SEAT_ENV_DROPPED}


@contextmanager
def scoped_seat_environ() -> Iterator[None]:
    """Remove every `SEAT_ENV_DROPPED` name from this process's environment
    for the block; put back the values it removed on the way out, whatever the
    block raised."""
    previous = {name: os.environ[name] for name in SEAT_ENV_DROPPED if name in os.environ}
    try:
        for name in previous:
            del os.environ[name]
        yield
    finally:
        os.environ.update(previous)


@contextmanager
def scoped_environ(name: str, value: str | None) -> Iterator[None]:
    """Set `name` to `value` (unset it when `value` is None) for the block;
    restore the caller's value (or its absence) on the way out, whatever the
    block raised."""
    previous = os.environ.get(name)
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = previous


def start_session(session: str, repo: Path, command: str, env: dict[str, str]) -> None:
    """`tmux new-session -d -s <session> -c <repo> "unset <SEAT_ENV_DROPPED>; <env-prefix> <command>"`.

    Env values are shell-quoted. The Developer session's environment must
    never carry the PM run capability token — asserted defensively for the
    explicit map in `_new_session_args` — nor the supervising session's own
    variables (`SEAT_ENV_DROPPED`), AND those are stripped from the inherited
    environment: a tmux session inherits the server's (ultimately the
    controller's) environment, so an exported PM_RUN_TOKEN would otherwise
    be visible inside every Developer session. The `unset` runs in the
    session's own shell first.

    That `unset` does not reach the server's *global* environment, which tmux
    seeds from the process that starts a new server: an exported token would
    stay readable from inside the session via `tmux show-environment -g`. So
    the `new-session` call itself runs with those names removed from this
    process's environment.
    """
    args = _new_session_args(session, repo, command, env)
    if not shutil.which("tmux"):
        raise PmError("tmux is required for runtime execution")
    with scoped_seat_environ():
        _tmux_or_raise(args, "tmux start failed")


def _new_session_args(session: str, repo: Path, command: str, env: dict[str, str]) -> list[str]:
    """The `new-session` arguments `start_session` and
    `start_session_via_server` both issue: the session's shell runs
    `unset <SEAT_ENV_DROPPED>; <env-prefix> <command>`, with env values
    shell-quoted. Refuses an explicit PM_RUN_TOKEN in `env`."""
    if "PM_RUN_TOKEN" in env:
        raise PmError("session environment must never contain PM_RUN_TOKEN")
    env_prefix = " ".join(f"{key}={shlex.quote(value)}" for key, value in env.items())
    payload = f"{env_prefix} {command}".strip() if env_prefix else command
    shell_command = f"unset {' '.join(SEAT_ENV_DROPPED)}; {payload}"
    return ["new-session", "-d", "-s", session, "-c", str(repo), shell_command]


def start_session_via_server(socket: str, session: str, repo: Path, command: str, env: dict[str, str]) -> None:
    """`start_session`'s `new-session`, issued *through* the server on
    `socket`: `tmux -L <socket> run-shell '<tmux -L <socket> new-session ...>'`.

    The `new-session` client then runs inside that server, as one of its
    jobs, so the session is created there and nowhere else: `run-shell`
    against a socket with no server fails and starts nothing, where a bare
    `new-session` would start a fresh server. That is the property a
    sandboxed server needs, since a replacement started by a host client
    would be unsandboxed. A bare `new-session` is never issued here.

    The session's shell command and the `PM_RUN_TOKEN` handling are exactly
    `start_session`'s (see `_new_session_args`); the run-shell client also
    runs with `SEAT_ENV_DROPPED` removed from this process's environment. The socket
    is the argument, never `PM_TMUX_SOCKET` (see `kill_server`). PmError
    when `run-shell` fails, quoting what tmux or the job printed.
    """
    args = _new_session_args(session, repo, command, env)
    if not shutil.which("tmux"):
        raise PmError("tmux is required for runtime execution")
    with scoped_seat_environ():
        returncode, output = run_shell(socket, shlex.join(["tmux", "-L", socket, *args]))
    if returncode != 0:
        detail = output.strip()
        message = f"tmux start through the server on socket {socket!r} failed"
        raise PmError(f"{message}: {detail}" if detail else message)


def _pane_capture(session: str, *, visible: bool, required: bool = False) -> str | None:
    args = ["capture-pane", "-p", "-J"]
    if not visible:
        args += ["-S", "-32768"]
    result = _run_tmux(*args, "-t", session)
    if result.returncode == 0:
        return result.stdout
    if required:
        detail = (result.stderr or result.stdout or "").strip()
        message = "tmux visible-pane safety capture failed"
        raise PmError(f"{message}: {detail}" if detail else message)
    return None


def pane_text(session: str) -> str:
    """`capture-pane -p -J -S -32768`; empty string on any failure.

    `-J` rejoins lines tmux hard-wrapped at the pane width. Without it a
    marker split mid-token ("Ente" / "r API key to continue") survives
    `scan_dialog_markers`' whitespace normalization as "Ente r API key" and
    matches nothing, making marker detection depend on pane width.
    """
    return _pane_capture(session, visible=False) or ""


def visible_pane_text(session: str) -> str:
    """`capture-pane -p -J` — the visible pane only, no scrollback.

    What the keystroke guard needs to know is whether a dialog is on screen
    *now*, so history is not merely unnecessary here but wrong: a trust
    dialog answered an hour ago still sits inside `pane_text`'s 32k lines,
    and scanning those refused every later send for the life of the session.
    Full scrollback stays the right capture for evidence (`capture_text`).
    """
    return _pane_capture(session, visible=True) or ""


@dataclass(frozen=True)
class PaneObservation:
    """One visible-pane read and the markers parsed from that exact screen.

    ``capture=None`` means tmux could not provide a screen. Safety callers use
    ``required=True`` and receive ``PmError`` instead; observation callers may
    keep their last good capture without mistaking failure for an empty pane.
    """

    capture: str | None
    dialog_markers: dict[str, Any]


def scan_visible_pane(session: str, *, required: bool = False) -> PaneObservation:
    """Capture and parse the visible pane once.

    ``required=True`` is the keystroke-safety contract: failure to inspect the
    pane raises instead of being interpreted as a clear screen.
    """
    capture = _pane_capture(session, visible=True, required=required)
    return PaneObservation(capture=capture, dialog_markers=scan_dialog_markers(capture or ""))


def capture_text(session: str) -> str:
    """Full-scrollback pane text of `session`, or an explanatory placeholder when unavailable.

    Returns the text instead of writing it: the callers' destinations sit in
    the sandbox-writable `.pm/` tree, which host code writes only through
    `pm_paths.write_pm_text`.
    """
    if not shutil.which("tmux"):
        return "tmux was unavailable during capture\n"
    result = _run_tmux("capture-pane", "-p", "-J", "-S", "-32768", "-t", session)
    if result.returncode == 0:
        return result.stdout
    return "tmux pane was unavailable during capture\n"


def session_exists(session: str) -> bool:
    if not shutil.which("tmux"):
        return False
    return _run_tmux("has-session", "-t", session).returncode == 0


def _session_names() -> list[str]:
    if not shutil.which("tmux"):
        return []
    result = _run_tmux("list-sessions", "-F", "#{session_name}")
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def sessions_with_prefix(prefix: str) -> list[str]:
    """Prefix sweep, for the state-independent `stop --scavenge` bare `pm-`
    case only. Prefer `sessions_for_run` whenever a run id is known: a
    prefix cannot tell run `X` from run `X-2`."""
    return [name for name in _session_names() if name.startswith(prefix)]


def detect_activity(session: str) -> dict[str, Any]:
    if not session_exists(session):
        return {"running": False, "capture": None}
    return {"running": True, "capture": _pane_capture(session, visible=False)}


def request_stop(session: str) -> None:
    if session_exists(session):
        _run_tmux("send-keys", "-t", session, "C-c")


def force_stop(session: str) -> None:
    if session_exists(session):
        _run_tmux("kill-session", "-t", session)


# How long `kill_process_group` goes on signalling a group that still answers.
GROUP_KILL_WAIT_SECONDS = 2.0


def kill_process_group(pgid: int, leader: subprocess.Popen | None = None) -> None:
    """SIGKILL the process group `pgid` until no member is left, for at most
    `GROUP_KILL_WAIT_SECONDS`.

    One `killpg` is not enough: on macOS it can miss a child that a member is
    forking at that moment, which then lives on in the group. The id cannot be
    reused while the group has a member, so repeating the signal is safe. Pass
    `leader` when the caller started the group's leader, so it is reaped here:
    an unreaped leader keeps the group in being (`killpg` then succeeds on
    Linux and raises EPERM on macOS).
    """
    deadline = time.monotonic() + GROUP_KILL_WAIT_SECONDS
    while True:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except OSError:
            pass  # EPERM: dead members not yet reaped, or a group that is not ours
        if leader is not None:
            leader.poll()
        if time.monotonic() >= deadline:
            return
        time.sleep(0.01)


def socket_path(socket: str) -> Path:
    """Where tmux puts the `-L <socket>` server's socket file:
    `$TMUX_TMPDIR` (or `/tmp`) `/tmux-<uid>/<socket>`."""
    return Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}" / socket


def _socket_identity(socket: str) -> tuple[int, int] | None:
    """(st_dev, st_ino) of the socket file for `socket`, or None when there is
    no socket inode at that path."""
    try:
        info = socket_path(socket).lstat()
    except OSError:
        return None
    return (info.st_dev, info.st_ino) if stat.S_ISSOCK(info.st_mode) else None


def _remove_socket_file(socket: str, identity: tuple[int, int]) -> None:
    """Remove the dead server's socket file, best effort.

    tmux never unlinks a `-L` socket file (verified on tmux 3.5a: not on
    `kill-server`, not when the last session ends), so every private server
    PM or its test suite starts would otherwise leave a stale file in
    `tmux-<uid>/` for good. Only called once the re-probe says no server
    runs on `socket`, and only when the inode is still the one seen before
    the kill: a server started under the same name in between keeps its
    socket (bar the instant between that check and the unlink, which the
    unique per-child and per-test socket names make moot). A file that is
    already gone, or cannot be removed, is not an error: the kill is what
    mattered.
    """
    if _socket_identity(socket) != identity:
        return
    try:
        socket_path(socket).unlink()
    except OSError:
        pass


def kill_server(socket: str) -> list[str]:
    """`tmux -L <socket> kill-server`: end the named private server and every
    session on it; returns the sessions still listed on `socket` afterwards,
    so `[]` means no server remains, and the dead server's socket file is
    then removed, best effort (see `_remove_socket_file`).

    The socket is the argument, never `PM_TMUX_SOCKET`: a campaign child's
    server is named in its manifest, and the caller's own override must not
    redirect this kill to a different server — least of all to the unscoped
    default one, which `tmux_argv` falls back to when the variable is unset.
    The kill's own exit status says nothing (it is non-zero both when there
    was no server and when the kill failed), so the result is a re-probe
    through `list_sessions_on`, with its error semantics: a probe that fails
    other than by finding no server raises PmError. A missing tmux binary
    returns `[]`, since no server can exist without one; any other failure to
    run the kill (a PermissionError, say) raises PmError, because nothing was
    killed or probed and `[]` would claim a server gone.
    """
    identity = _socket_identity(socket)
    try:
        subprocess.run(["tmux", "-L", socket, "kill-server"], check=False, text=True, capture_output=True)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise PmError(f"could not kill the tmux server on socket {socket!r}: {exc}") from exc
    remaining = list_sessions_on(socket)
    if not remaining and identity is not None:
        _remove_socket_file(socket, identity)
    return remaining


def _no_server(detail: str) -> bool:
    """tmux's ways of saying no server runs on a socket: a stale socket file
    ("no server running"), none at all ("No such file or directory"), or a
    server that exited while answering ("server exited unexpectedly") — the
    usual reply to a probe sent right after `kill-server` (verified on tmux
    3.5a), and a server with no sessions left either way."""
    return any(
        phrase in detail for phrase in ("no server running", "No such file or directory", "server exited unexpectedly")
    )


def list_sessions_on(socket: str) -> list[str]:
    """Session names on the server named `socket`; [] when no such server runs.

    The socket is the argument, never `PM_TMUX_SOCKET` (see `kill_server`).
    Unlike `_session_names`, which reads any failure as "nothing there", this
    separates the two cases that matter to a pre-launch occupancy check: tmux
    reporting no server (an absent socket file, or a stale one) is an empty
    answer (see `_no_server`), while any other failure — an over-long socket
    path ("File name too long") or a missing tmux binary — raises, because the check could not look
    and a pass would be a guess.
    """
    argv = ["tmux", "-L", socket, "list-sessions", "-F", "#{session_name}"]
    try:
        result = subprocess.run(argv, check=False, text=True, capture_output=True)
    except OSError as exc:
        raise PmError(f"could not list sessions on tmux socket {socket!r}: tmux not found ({exc})") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        if _no_server(detail):
            return []
        raise PmError(f"could not list sessions on tmux socket {socket!r}: {detail or 'tmux failed'}")
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def server_running(socket: str, timeout: float | None = None) -> bool:
    """Whether a server answers on `socket`, with or without sessions:
    `tmux -L <socket> display-message -p '#{pid}'` succeeds.

    `list_sessions_on` cannot tell an empty server from no server (both list
    nothing), which is why this asks the server for its pid instead. False
    on tmux's no-server replies (see `_no_server`); any other failure,
    including a missing tmux binary or, with `timeout` (seconds), no reply in
    time, raises PmError, because the check could not look. The socket is
    the argument, never `PM_TMUX_SOCKET`.
    """
    argv = ["tmux", "-L", socket, "display-message", "-p", "#{pid}"]
    try:
        result = subprocess.run(argv, check=False, text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise PmError(f"could not probe tmux socket {socket!r}: no reply within {timeout:g} s") from None
    except OSError as exc:
        raise PmError(f"could not probe tmux socket {socket!r}: tmux not found ({exc})") from exc
    if result.returncode == 0:
        return True
    detail = (result.stderr or result.stdout or "").strip()
    if _no_server(detail):
        return False
    raise PmError(f"could not probe tmux socket {socket!r}: {detail or 'tmux failed'}")


def run_shell(socket: str, command: str, timeout: float | None = None) -> tuple[int, str]:
    """`tmux -L <socket> run-shell <command>`: run the shell `command` as a
    job of the server on `socket`, in that server's environment and under
    whatever restrictions the server runs with. Returns `(returncode,
    output)`, stdout and stderr together, decoded as UTF-8 with any invalid
    byte replaced.

    tmux expands formats in a `run-shell` command, so every `#` is doubled
    first: `command` runs as written, never as `#{...}` expansions. On tmux
    3.5a the return code is the command's own exit status. Against a socket
    with no server it is non-zero and no server is started (`run-shell`
    never starts one). Raises PmError only when tmux itself cannot be run
    or, with `timeout` (seconds), when it has not returned in time. The
    socket is the argument, never `PM_TMUX_SOCKET`.
    """
    argv = ["tmux", "-L", socket, "run-shell", command.replace("#", "##")]
    try:
        result = subprocess.run(
            argv,
            check=False,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise PmError(f"command on tmux socket {socket!r} did not return within {timeout:g} s") from None
    except OSError as exc:
        raise PmError(f"could not run a command on tmux socket {socket!r}: tmux not found ({exc})") from exc
    return result.returncode, result.stdout or ""


def set_server_environment(socket: str, name: str, value: str) -> None:
    """`tmux -L <socket> set-environment -g <name> <value>`; PmError on failure.

    The socket is the argument, never `PM_TMUX_SOCKET` (see `kill_server`).
    Any process that can reach the socket can rewrite a value set here, so
    it records who set it up, not who may change it.
    """
    argv = ["tmux", "-L", socket, "set-environment", "-g", name, value]
    try:
        result = subprocess.run(argv, check=False, text=True, capture_output=True)
    except OSError as exc:
        raise PmError(f"could not set {name} on tmux socket {socket!r}: tmux not found ({exc})") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise PmError(f"could not set {name} on tmux socket {socket!r}: {detail or 'tmux failed'}")


def server_environment(socket: str, name: str, timeout: float | None = None) -> str | None:
    """The value of `name` in the global environment of the server on
    `socket`, read with `tmux -L <socket> show-environment -g <name>`.

    None when the variable is unset (tmux prints `-NAME` for a removed one
    and fails with "unknown variable" for one never set), when no server
    runs on `socket`, or when tmux is missing — in each case no server
    carries the value. Any other failure, including, with `timeout`
    (seconds), no reply in time, raises PmError: the caller is proving
    ownership, and an unreadable answer is not "unset".
    """
    argv = ["tmux", "-L", socket, "show-environment", "-g", name]
    try:
        result = subprocess.run(argv, check=False, text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise PmError(f"could not read {name} on tmux socket {socket!r}: no reply within {timeout:g} s") from None
    except OSError:
        return None
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        if _no_server(detail) or detail.startswith("unknown variable"):
            return None
        raise PmError(f"could not read {name} on tmux socket {socket!r}: {detail or 'tmux failed'}")
    line = result.stdout.rstrip("\n")
    prefix = f"{name}="
    return line[len(prefix) :] if line.startswith(prefix) else None


# --- Readiness -------------------------------------------------------------


def _raise_on_trust_prompt(executable: str, capture: str) -> None:
    result = scan_dialog_markers(capture)
    if "trust_prompt" in result["kinds"]:
        raise PmError(
            f"{executable} directory trust prompt blocked unattended launch; trust the repo before running PM"
        )


def _wait_stable_pane_ready(session: str, executable: str, deadline: float) -> None:
    """Readiness inferred from the TUI finishing its draw: a non-empty pane unchanged
    across a short window. Reaching the deadline is non-fatal: send_prompt's
    settle-and-double-submit discipline is the backstop."""
    previous = ""
    stable_since: float | None = None
    while time.monotonic() < deadline:
        if not session_exists(session):
            raise PmError(f"{executable} session exited before the prompt could be sent")
        capture = pane_text(session)
        _raise_on_trust_prompt(executable, capture)
        if capture.strip() and capture == previous:
            if stable_since is None:
                stable_since = time.monotonic()
            elif time.monotonic() - stable_since >= 1.5:
                time.sleep(0.5)
                return
        else:
            stable_since = None
        previous = capture
        time.sleep(0.25)


def _wait_banner_ready(session: str, executable: str, is_ready: Callable[[str], bool], banner_deadline: float) -> None:
    """Banner-keyed readiness with a stable-pane fallback (banner strings are
    version-fragile; a reworded banner must not turn every launch into a hard
    failure)."""
    while time.monotonic() < banner_deadline:
        if not session_exists(session):
            raise PmError(f"{executable} session exited before the prompt could be sent")
        capture = pane_text(session)
        _raise_on_trust_prompt(executable, capture)
        if is_ready(capture):
            time.sleep(0.5)
            return
        time.sleep(0.25)
    _wait_stable_pane_ready(session, executable, time.monotonic() + 10.0)


def _shows_model(capture: str, expected_model_display: str | None) -> bool:
    """Whitespace-normalized, case-insensitive containment of the display name."""
    expected = re.sub(r"\s+", " ", expected_model_display or "").strip().lower()
    return not expected or expected in re.sub(r"\s+", " ", capture).lower()


def _verify_opencode_model_display(session: str, expected_model_display: str) -> None:
    """Fail closed when OpenCode's resolved TUI model differs from inventory metadata."""
    if not _shows_model(pane_text(session), expected_model_display):
        raise PmError(
            "opencode did not display the requested model identity before prompt injection: "
            f"expected {expected_model_display!r}; refusing possible silent fallback"
        )


def wait_until_ready(
    session: str,
    harness_executable: str,
    *,
    expected_model_display: str | None = None,
    deadline_seconds: float = 60.0,
) -> None:
    """Dispatch readiness detection on the harness executable's basename.

    codex: banner "OpenAI Codex" + "›", with stable-pane fallback.
    opencode: banner "Ask anything" and, when `expected_model_display` is
    given, that display name (whitespace-normalized, case-insensitive) — the
    TUI shows a default model until the requested one's provider has loaded,
    so both are waited for — with stable-pane fallback, then a final check of
    the display name: PmError on absence ("refusing possible silent fallback").
    claude/copilot/anything else: stable-pane heuristic only.
    Every readiness poll checks the trust-prompt markers and fails closed on
    them; a session that exits during the wait raises PmError.
    """
    executable = Path(harness_executable).name if harness_executable else ""
    banner_deadline = time.monotonic() + deadline_seconds
    if executable == "codex":
        _wait_banner_ready(
            session, "codex", lambda capture: "OpenAI Codex" in capture and "›" in capture, banner_deadline
        )
    elif executable == "opencode":
        _wait_banner_ready(
            session,
            "opencode",
            lambda capture: "Ask anything" in capture and _shows_model(capture, expected_model_display),
            banner_deadline,
        )
        if expected_model_display:
            _verify_opencode_model_display(session, expected_model_display)
    else:
        _wait_stable_pane_ready(session, executable or "harness", time.monotonic() + deadline_seconds)


# --- Injection ---------------------------------------------------------------


def send_prompt(session: str, pointer: str) -> None:
    """Deliver the one-line launch pointer, then settle-and-double-C-m.

    `pointer` is the short "read your contract at <path>" line rendered by
    `prompts.render_launch_pointer`; the full multi-KB contract lives in the
    `prompt.md` file it names, not in this message. Pasting the whole contract
    instead is unsafe twice over: some harness TUIs silently truncate a paste
    at a fixed input-buffer size (~3 KB), leaving the Developer without its
    validation plan, workflow, or hard rules; and opencode's TUI loses
    bracketed-paste state when a paste spans more than one OS read, taking
    embedded newlines as Enter presses and submitting one message as several
    fragments. A single line sent as literal keystrokes has nothing to
    misread, and the short pointer stays far below any observed input
    limit — a guarantee of practice, not of code.

    Refuses outright when any dialog marker is visible in the pane, both
    before typing and again immediately before the Enter — the initial
    injection is a send like any other, and submitting anything blind into a
    credential/approval/trust dialog would answer it. Refuses a
    newline: the pointer must stay a single `send-keys -l` line.

    A single C-m right after the send can be consumed finalizing the line
    instead of submitting it, so a second is sent after the TUI settles — but
    only after re-scanning the pane, so a credential/approval/side-effect
    prompt the first C-m may have surfaced is never blindly answered by the
    second (when one C-m already submitted, withholding the second is
    harmless). The pre-Enter safety scan itself tolerates the same thing: a
    session that no longer exists by then is a fast-finishing harness, not an
    unreadable pane a dialog could be hiding in, so it is treated as the
    normal completion path below rather than a send_prompt failure. Both C-m
    sends tolerate it too.
    """
    if "\n" in pointer or "\r" in pointer:
        raise PmError("launch pointer must be a single line; the contract itself goes in the prompt.md file it names")
    dialog_markers = scan_visible_pane(session, required=True).dialog_markers
    if dialog_markers["present"]:
        raise PmError(
            "refusing to inject the slice launch pointer into a visible dialog: "
            + dialog_marker_detail(dialog_markers)
            + "; trust/authenticate the harness before launching, then start the slice again"
        )
    _tmux_or_raise(["send-keys", "-t", session, "-l", "--", pointer], "tmux launch pointer send failed")
    time.sleep(1.0)
    # Same settle window as `send_line`'s: a trust or credential dialog can
    # draw itself during this second, and the Enter below would confirm it.
    # A session that has already exited by now is a fast-finishing harness —
    # a normal completion, not a safety failure — so a capture failure caused
    # by the session's own absence is tolerated; anything else on a
    # still-live session fails closed.
    try:
        pre_submit = scan_visible_pane(session, required=True).dialog_markers
    except PmError as exc:
        if not session_exists(session):
            return
        raise TypedNotSubmitted(
            f"{exc}; the launch pointer is typed but unsubmitted — do not retry into this session; relaunch"
        ) from exc
    if pre_submit["present"]:
        raise TypedNotSubmitted(
            "a dialog appeared while the launch pointer was being typed; refusing to submit into it: "
            + dialog_marker_detail(pre_submit)
            + " (the pointer is typed but unsubmitted; do not retry into this session — relaunch after reading the pane)"
        )
    _run_tmux("send-keys", "-t", session, "C-m")
    time.sleep(1.0)
    if session_exists(session):
        second_submit = scan_visible_pane(session)
        if second_submit.capture is not None and not second_submit.dialog_markers["present"]:
            _run_tmux("send-keys", "-t", session, "C-m")


class Delivery(NamedTuple):
    """What `send_line` can say about a line it submitted.

    `confirmed` is False when the visible pane was byte-identical before the
    typing and after the second Enter, or could not be captured afterwards: the
    keystrokes went to tmux, but nothing on screen is known to have reacted, so
    the line may have been swallowed. It is evidence, not proof either way: an
    echo alone changes the pane, and a pane that redraws to the same bytes reads
    unchanged.
    """

    confirmed: bool


def send_line(session: str, text: str) -> Delivery:
    """A single steering line — a free `send` nudge or a `finalize --steer`
    correction pointer: refuses newlines, a dead session, and a visible
    dialog marker; otherwise `send-keys -l -- <text>` then double-C-m.

    The dialog scan is not overridable. A marker literal is not a dialog
    identity — `Enter API key` in a test log and a real credential dialog scan
    identically — so no comparison may authorize a keystroke this function is
    about to send blind. A pre-typing false match clears with ordinary output
    and may then be re-issued. A post-typing refusal raises
    `TypedNotSubmitted`; that line must not be duplicated by a retry, so the
    safe routes are relaunch or human input cleanup.

    The first C-m is checked, unlike `send_prompt`'s: callers treat a return
    as delivery, and a pane exiting before it leaves the text typed but never
    submitted. The second is withheld when the pane has died or shows any
    marker — the first C-m can itself surface a credential/approval/trust
    prompt, and a blind second would answer it. Withholding is safe: if the
    first already submitted, the second was redundant.

    Returns a `Delivery`: the visible pane captured before the typing is
    compared with one captured a second after the second Enter; identical bytes,
    or no capture at all (the session ended on the line), are `confirmed=False`.
    """
    if "\n" in text or "\r" in text:
        raise PmError("send text must be a single line; write multi-line content to a file and send a one-line pointer")
    if not session_exists(session):
        raise PmError(f"tmux session is not running: {session}")
    before = scan_visible_pane(session, required=True)
    dialog_markers = before.dialog_markers
    if dialog_markers["present"]:
        raise PmError(
            "refusing to send into a dialog on screen: "
            + dialog_marker_detail(dialog_markers)
            + "; if this is ordinary output rather than a dialog it clears as the pane scrolls, so"
            " re-issue after the next observe — a marker that persists on a static screen is a"
            " relaunch or a stop"
        )
    _tmux_or_raise(["send-keys", "-t", session, "-l", "--", text], "tmux literal send failed")
    time.sleep(1.0)
    # Re-scanned immediately before the Enter, not only before the typing: the
    # settle above is a full second in which an asynchronous dialog can draw
    # itself over a pane that was clear when this call began, and it is the
    # Enter — never the typing — that would answer it.
    try:
        pre_submit = scan_visible_pane(session, required=True).dialog_markers
    except PmError as exc:
        raise TypedNotSubmitted(
            f"{exc}; the text is typed but unsubmitted — do not retry into this session; "
            "relaunch or have a human clear the input"
        ) from exc
    if pre_submit["present"]:
        raise TypedNotSubmitted(
            "a dialog appeared while the line was being typed; refusing to submit into it: "
            + dialog_marker_detail(pre_submit)
            + " (the text is typed but unsubmitted; do not retry into this session — relaunch or have a human clear the input)"
        )
    try:
        _tmux_or_raise(["send-keys", "-t", session, "C-m"], "tmux submit failed")
    except PmError as exc:
        raise TypedNotSubmitted(
            f"{exc}; the text is typed but unsubmitted — do not retry into this session; "
            "relaunch or have a human clear the input"
        ) from exc
    time.sleep(1.0)
    if session_exists(session):
        second_submit = scan_visible_pane(session)
        if second_submit.capture is not None and not second_submit.dialog_markers["present"]:
            _run_tmux("send-keys", "-t", session, "C-m")
    time.sleep(1.0)
    after = scan_visible_pane(session).capture
    return Delivery(confirmed=after is not None and after != before.capture)
