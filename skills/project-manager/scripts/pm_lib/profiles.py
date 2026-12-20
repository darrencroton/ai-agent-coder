"""Harness launch profiles: composed commands and model-inventory queries.

The recorded marker/readiness strings, base commands, and flags are observed
operational data; the code composing them is independent.

There is exactly one composed path — this module's profile table — plus an
explicit ``--harness-command`` override at the CLI layer for fake harnesses
and unsupported setups. This module does not implement that override; it only
composes the profile-table path and fails closed for any harness name outside
the table.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from typing import Any, Iterator

from . import PmError
from .sessions import seat_environ

SUPPORTED_HARNESSES: tuple[str, ...] = ("codex", "claude", "copilot", "opencode", "qwen")

# Every base command carries its harness's fullest autonomy flag: a PM
# Developer seat runs unattended, so any residual approval prompt is a silent
# stall. Containment is the operator's sandbox around the whole run, not the
# harness's own permission mode.
#
# `sandboxed_args` are appended when the seat runs inside an `srt` sandbox. A
# Seatbelt-sandboxed process cannot apply a second sandbox profile (exit 71),
# so Claude's own sandbox is switched off there rather than left to fail.
# Codex's is already bypassed by its base command; inside `srt` it gets
# `--no-daemon`, because its shared app-server daemon takes a lock the sandbox
# denies.
HARNESS_PROFILES: dict[str, dict[str, Any]] = {
    "codex": {
        "base_command": ["codex", "--no-alt-screen", "--dangerously-bypass-approvals-and-sandbox"],
        "model_flag": "-m",
        "effort_config_key": "model_reasoning_effort",
        "sandboxed_args": ["--no-daemon"],
    },
    "claude": {
        "base_command": ["claude", "--permission-mode", "bypassPermissions"],
        "model_flag": "--model",
        "effort_flag": "--effort",
        "session_id_flag": "--session-id",
        "sandboxed_args": ["--settings", '{"sandbox":{"enabled":false}}'],
    },
    "copilot": {
        # --allow-all is --allow-all-tools plus paths and URLs.
        "base_command": ["copilot", "--allow-all", "--autopilot"],
        "model_flag": "--model",
        "effort_flag": "--effort",
    },
    "opencode": {
        # `--standalone` runs the agent in a private server under this process,
        # not in the shared background service, so the seat's environment and
        # sandbox reach its tools and its inline configuration is read.
        "base_command": ["opencode", "--standalone", "--auto"],
        # The TUI has no model flag: the model, with effort as its `#variant`,
        # is inline configuration in this variable (see compose_command).
        "model_env": "OPENCODE_CONFIG_CONTENT",
        # The inventory for this directory, from a private server (see
        # _opencode_inventory_server), which loads providers asynchronously,
        # so query_model_identity polls it.
        "model_inventory_command": [
            "opencode",
            "api",
            "--server",
            "{server}",
            "model.list",
            "--param",
            "location[directory]={directory}",
        ],
    },
    "qwen": {
        # Bare qwen defaults to classifier-gated Auto mode, which blocks on a
        # confirmation whenever the classifier is unavailable.
        "base_command": ["qwen", "--yolo"],
        "model_flag": "-m",
        # Qwen Code's interactive command exposes no reasoning-effort flag.
        # An effort request therefore fails closed through _append_effort.
    },
}


def _unknown_harness_error(harness: str) -> PmError:
    supported = ", ".join(SUPPORTED_HARNESSES)
    return PmError(f"no PM harness profile is defined for {harness!r}; supported harnesses: {supported}")


def _append_model(command: list[str], profile: dict[str, Any], model: str | None) -> None:
    if not model:
        return
    command.extend([profile["model_flag"], model])


def _append_effort(command: list[str], profile: dict[str, Any], effort: str | None, harness: str) -> None:
    if not effort:
        return
    effort_flag = profile.get("effort_flag")
    effort_config_key = profile.get("effort_config_key")
    if effort_flag:
        command.extend([effort_flag, effort])
        return
    if effort_config_key:
        command.extend(["-c", f'{effort_config_key}="{effort}"'])
        return
    raise PmError(
        f"harness profile {harness!r} has no effort override for its interactive launch command; "
        "omit --effort for this harness"
    )


def compose_command(
    harness: str,
    *,
    model: str | None = None,
    effort: str | None = None,
    session_id: str | None = None,
    sandboxed: bool = False,
) -> str:
    """Compose one harness's launch command from the profile table.

    Only the claude profile applies ``session_id`` (its transcript-capture
    flag). Passing it for a different harness is silently a no-op rather than
    an error: the caller composes per-slice, and not every harness has an
    equivalent flag.

    ``sandboxed`` appends the profile's ``sandboxed_args``, last, when the
    seat will run inside an `srt` sandbox; a profile without them is
    unchanged.

    A profile with a ``model_env`` (opencode) takes the model, and effort as
    its ``#variant``, as inline JSON configuration in that variable, which the
    command sets with a leading shell assignment; ``command_executable``
    finds the program past it.
    """
    profile = HARNESS_PROFILES.get(harness)
    if profile is None:
        raise _unknown_harness_error(harness)

    command = list(profile["base_command"])
    env_prefix = ""
    if profile.get("model_env"):
        if effort and not model:
            raise PmError(
                f"harness {harness!r} takes effort as the model's #variant; name the model with --model, "
                "or omit --effort"
            )
        if model:
            config = json.dumps({"model": f"{model}#{effort}" if effort else model})
            env_prefix = f"{profile['model_env']}={shlex.quote(config)} "
    else:
        _append_model(command, profile, model)
        _append_effort(command, profile, effort, harness)

    if harness == "claude" and session_id:
        command.extend([profile["session_id_flag"], session_id])

    if sandboxed:
        command.extend(profile.get("sandboxed_args", ()))

    return env_prefix + shlex.join(command)


_ENV_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def command_executable(argv: list[str]) -> str:
    """The program a shell command line runs: its first word after any
    leading ``NAME=value`` assignments (as the opencode profile composes)."""
    return next((word for word in argv if not _ENV_ASSIGNMENT.match(word)), "")


def launch_command(
    harness: str | None,
    *,
    override: str | None,
    model: str | None,
    effort: str | None,
    sandboxed: bool = False,
) -> tuple[str, str | None]:
    """The command to launch and the model display name readiness must see.

    One definition for every launcher (a slice's Developer, a campaign child).
    An `override` that is not None is the command verbatim and skips the
    inventory query, so the display name is None. Otherwise the command is
    composed from the profile; claude gets a fresh session id (its
    transcript-capture flag), and opencode with a model gets the display name
    its inventory declares, which the readiness check matches against the
    banner — a failed query raises rather than launching an unverified model.
    `sandboxed` reaches `compose_command` only: an override is never edited.
    """
    if override is not None:
        return override, None
    expected_model_display: str | None = None
    if harness == "opencode" and model:
        identity = query_model_identity(harness, model)
        expected_model_display = identity["display_name"]
        if effort:
            # Refused before the seat starts, not as a session that fails in
            # the pane after launch.
            _check_opencode_variant(model, effort, identity["variants"], explicit=True)
    session_id = str(uuid.uuid4()) if harness == "claude" else None
    command = compose_command(harness, model=model, effort=effort, session_id=session_id, sandboxed=sandboxed)
    return command, expected_model_display


OPENCODE_INVENTORY_WAIT_SECONDS = 10.0
OPENCODE_SERVER_START_SECONDS = 15.0
_SERVER_URL_RE = re.compile(r'"url"\s*:\s*"(http://[^"]+)"')


@contextmanager
def _opencode_inventory_server() -> Iterator[tuple[str, dict[str, str]]]:
    """A private `opencode serve --stdio` on loopback for one inventory query:
    yields its URL and the environment that reaches it (with the password set
    here). It exits when its stdin closes — on exit from this block, or when
    this process dies however it dies — so it cannot outlive the query.

    Private, not OpenCode's shared background service: a sandboxed PM must not
    be able to read that service's password (the service runs outside the
    sandbox), the service keeps whatever configuration it started with, and a
    service this query started would outlive it. The seat environment keeps
    the PM run token out of it all the same.
    """
    env = {**seat_environ(), "OPENCODE_PASSWORD": secrets.token_urlsafe(24)}
    # Append mode: the server's writes land at the end whatever this reader seeks.
    with tempfile.TemporaryFile("a+") as log:
        try:
            server = subprocess.Popen(
                ["opencode", "serve", "--stdio", "--hostname", "127.0.0.1", "--port", "0"],
                stdin=subprocess.PIPE,
                stdout=log,
                stderr=subprocess.STDOUT,
                env=env,
            )
        except OSError as exc:  # opencode missing or not executable
            raise PmError(f"opencode model inventory server could not start: {exc}") from exc
        try:
            deadline = time.monotonic() + OPENCODE_SERVER_START_SECONDS
            while True:
                log.seek(0)
                output = log.read()
                listening = _SERVER_URL_RE.search(output)
                if listening:
                    break
                if server.poll() is not None or time.monotonic() >= deadline:
                    last = output.strip().splitlines()[-1:] or [f"exit {server.returncode}"]
                    raise PmError(f"opencode model inventory server did not start: {last[0]}")
                time.sleep(0.1)
            yield listening.group(1), env
        finally:
            server.stdin.close()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


def query_model_identity(harness: str, model: str) -> dict[str, Any] | None:
    """Resolve an exact model id through a harness-owned inventory when available.

    ``None`` means the profile has no queryable inventory contract (codex,
    claude, copilot, qwen). A configured inventory (opencode) is fail-closed: a
    failed query, a model id absent from the inventory, or unparsable/empty
    display-name metadata all raise ``PmError`` rather than letting the
    harness silently select a different model. The returned ``variants`` serve
    the same purpose for reasoning effort (see ``resolve_opencode_variant``).

    The inventory is the one OpenCode serves for the current directory, from
    a private server (``_opencode_inventory_server``). OpenCode loads a
    directory's providers asynchronously — a first query can list none, or
    all but one — so an absent model is re-queried until
    ``OPENCODE_INVENTORY_WAIT_SECONDS`` pass before it counts as absent.
    """
    profile = HARNESS_PROFILES.get(harness)
    if profile is None:
        raise _unknown_harness_error(harness)
    command_template = profile.get("model_inventory_command")
    if not command_template:
        return None

    provider, _, model_id = model.partition("/")
    with _opencode_inventory_server() as (server, env):
        command = [str(part).format(server=server, directory=os.getcwd()) for part in command_template]
        metadata = _poll_inventory(harness, model, provider, model_id, command, env)

    name = metadata.get("name")
    if not isinstance(name, str) or not name.strip():
        raise PmError(f"{harness} model metadata has no display name for {model!r}")
    variants = metadata.get("variants")
    return {
        "requested": model,
        "resolved_id": model,
        "display_name": name.strip(),
        "inventory_command": shlex.join(command),
        # Reasoning-effort names this model declares, sent as the model's
        # `#variant`. Empty tuple means the model declares none.
        "variants": tuple(sorted(v["id"] for v in variants if isinstance(v, dict) and isinstance(v.get("id"), str)))
        if isinstance(variants, list)
        else (),
    }


def _poll_inventory(
    harness: str, model: str, provider: str, model_id: str, command: list[str], env: dict[str, str]
) -> dict[str, Any]:
    """Query until `model` is listed or ``OPENCODE_INVENTORY_WAIT_SECONDS`` pass."""
    deadline = time.monotonic() + OPENCODE_INVENTORY_WAIT_SECONDS
    while True:
        try:
            result = subprocess.run(command, check=False, text=True, capture_output=True, env=env)
        except OSError as exc:  # harness missing or not executable
            raise PmError(f"{harness} model inventory query could not run: {exc}") from exc
        if result.returncode != 0:
            detail = (result.stderr or "").strip() or (result.stdout or "").strip() or f"exit {result.returncode}"
            raise PmError(f"{harness} model inventory query failed: {detail}")
        try:
            listed = json.loads(result.stdout)["data"]
            metadata = next(
                (entry for entry in listed if entry.get("providerID") == provider and entry.get("id") == model_id),
                None,
            )
        except (json.JSONDecodeError, TypeError, KeyError, AttributeError) as exc:
            raise PmError(f"could not parse {harness} model inventory for {model!r}") from exc
        if metadata is not None:
            return metadata
        if time.monotonic() >= deadline:
            raise PmError(
                f"requested {harness} model {model!r} is not present in the harness model inventory; "
                "use the exact configured model id"
            )
        time.sleep(0.5)


def resolve_opencode_variant(model: str | None, variant: str, *, explicit: bool) -> str | None:
    """Resolve the opencode `#variant` to send, or fail closed.

    Checked against the inventory before launch, so a bad request is refused
    before any reviewer starts rather than as a failed review.

    A model with no declared variants has exactly one way it runs, so an
    inherited (non-``explicit``) request resolves to ``None`` — no variant
    sent, caller records "default". An ``explicit`` request against such a
    model fails closed: honouring it is impossible, and dropping it silently
    would misreport the effort the work ran at.
    """
    if not model:
        raise PmError(
            "a non-default opencode effort needs an explicit model: the effort is sent as the "
            "model's #variant, which is per-model and cannot be verified without one"
        )
    supported = query_model_identity("opencode", model)["variants"]
    return _check_opencode_variant(model, variant, supported, explicit=explicit)


def _check_opencode_variant(model: str, variant: str, supported: tuple[str, ...], *, explicit: bool) -> str | None:
    if not supported:
        if explicit:
            raise PmError(
                f"opencode model {model!r} declares no effort variants; it runs only at its "
                f"default effort, so --effort {variant!r} cannot be honoured. Omit --effort for "
                "this model, or choose a model that declares variants."
            )
        return None
    if variant not in supported:
        offered = ", ".join(supported)
        raise PmError(
            f"opencode model {model!r} does not offer variant {variant!r} (offers: {offered}); "
            "choose an offered variant, or omit --effort"
        )
    return variant


def parse_reviewer_tools(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(tool.strip().lower() for tool in value.split(",") if tool.strip())
