"""Protected behaviours: tmux session lifecycle and the dialog-marker guard.

`scan_dialog_markers`, `session_name`, and the env-token assertion run without
tmux. Everything that drives a real pane is gated with
`@unittest.skipUnless(shutil.which("tmux"), ...)` and drives a tiny fake
harness shell script — no real coding CLI is ever launched.

`scan_dialog_markers` carries both positive fixtures (one per marker class) and
the negative ones that stop it over-firing: an informational sub-100% usage
warning, a conditional "if you hit your limit", and a marker embedded in an
unrelated word.
"""

from __future__ import annotations

import itertools
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

# Imported for its side effect as much as its helper: pm_test_helpers pins
# PM_TMUX_SOCKET, so both the code under test and the direct tmux calls below
# drive this process's private tmux server rather than the caller's.
from pm_test_helpers import TEST_TMUX_SOCKET, tmux_argv, write_fake_harness

from pm_lib import PmError
from pm_lib import TypedNotSubmitted
from pm_lib import sessions

_HAS_TMUX = shutil.which("tmux") is not None


# --- scan_dialog_markers: no tmux required ----------------------------------

# As Claude Code 2.1.358 draws it; the first option is the default.
ACCOUNT_DIALOG = """\
  This session belongs to another account

  Started as    a@example.org (Org)
  Logged in as  b@example.org (Org)

  ❯ Exit Claude Code
    Change login
    Copy to b@example.org (Org) and continue
    Continue, and don't ask again for a@example.org (Org) → b@example.org (Org)
"""


class TestScanDialogMarkersPositiveFixtures(unittest.TestCase):
    def test_trust_prompt_markers(self) -> None:
        for marker in sessions.TRUST_PROMPT_MARKERS:
            with self.subTest(marker=marker):
                result = sessions.scan_dialog_markers(f"{marker}?")
                self.assertTrue(result["present"])
                self.assertIn("trust_prompt", result["kinds"])

    def test_qwen_folder_trust_dialog(self) -> None:
        """Pinned to the observed string, not to the marker tuple: qwen's dialog
        defaults to "Trust folder", so a phrasing the tuple stops covering would
        be confirmed by the launch injection's Enter rather than merely missed."""
        result = sessions.scan_dialog_markers("Do you trust this folder?\n> 1. Trust folder\n  2. Don't trust")
        self.assertTrue(result["present"])
        self.assertIn("trust_prompt", result["kinds"])

    def test_claude_code_safety_check_dialog(self) -> None:
        """Pinned to the observed screen of Claude Code 2.1.319, whose default
        is the exit: an unrecognized one ends the session on the launch
        pointer's Enter, leaving no transcript and no pane to read."""
        screen = (
            "Quick safety check: Is this a project you created or one you trust? (Like your\n"
            "own code, a well-known open source project, or work from your team).\n"
            "❯ No, exit\n  Yes, I trust this folder\nEnter to confirm · Esc to cancel"
        )
        result = sessions.scan_dialog_markers(screen)
        self.assertTrue(result["present"])
        self.assertIn("trust_prompt", result["kinds"])

    def test_approval_prompt(self) -> None:
        result = sessions.scan_dialog_markers("Do you want to proceed?")
        self.assertTrue(result["present"])
        self.assertIn("approval_prompt", result["kinds"])

    def test_qwen_manual_approval_prompt(self) -> None:
        result = sessions.scan_dialog_markers("This action requires manual approval before continuing")
        self.assertTrue(result["present"])
        self.assertIn("approval_prompt", result["kinds"])

    def test_credential_prompt(self) -> None:
        result = sessions.scan_dialog_markers("Enter API key to continue")
        self.assertTrue(result["present"])
        self.assertIn("credential_prompt", result["kinds"])

    def test_hyphenated_marker_matches_flush_against_other_characters(self) -> None:
        """ "two-factor" is a hyphenated phrase, not a bare word, so it keeps
        substring matching. Bounding it would lose a prompt a pane renders
        flush against padding — the same mid-token wrap case `-J` protects."""
        result = sessions.scan_dialog_markers("xxxTwo-factor authentication required")
        self.assertTrue(result["present"])
        self.assertIn("credential_prompt", result["kinds"])

    def test_permission_prompt(self) -> None:
        result = sessions.scan_dialog_markers("Grant permission to read this file?")
        self.assertTrue(result["present"])
        self.assertIn("permission_prompt", result["kinds"])

    def test_unquoted_marker_still_matches_bare_and_behind_box_drawing(self) -> None:
        """The quote exemption is only for a quote directly against the literal;
        a dialog is rendered bare or inside a TUI frame."""
        for text, kind in (
            ("Showing detailed transcript", "transcript_view"),
            ("│ Do you trust the files in this folder?", "trust_prompt"),
        ):
            with self.subTest(text=text):
                result = sessions.scan_dialog_markers(text)
                self.assertTrue(result["present"])
                self.assertIn(kind, result["kinds"])


class TestScanDialogMarkersNegativeFixtures(unittest.TestCase):
    def test_claude_code_weekly_limit_banner_is_not_a_dialog(self) -> None:
        """The verbatim banner that stopped a real run. A usage window is an
        operational recovery decision (docs/VISION.md), so PM reads it from the
        pane and decides — waiting out the reset is often the right call, and a
        scan that stopped the run could not offer that."""
        for text in (
            "You've reached 85% of your weekly limit - resets at 12am (Australia/Melbourne)",
            "Weekly usage limit reached. Try again next week.",
            "Subscription plan limit exhausted. Upgrade billing to continue.",
        ):
            with self.subTest(text=text):
                result = sessions.scan_dialog_markers(text)
                self.assertFalse(result["present"])
                self.assertEqual(result["kinds"], [])

    def test_domain_vocabulary_is_not_a_dialog(self) -> None:
        """release/publish/deploy/plan/credit are ordinary words in a repository
        that ships software. The retired side-effect and billing regexes fired
        on every line below; a real harness confirmation renders through its
        TUI's own dialog text instead, which the literal markers hold."""
        for text in (
            "Update the release notes for this change?",
            "Does the release config need a new flag?",
            "Confirm the release checklist entries",
            "slice 3 has a rate limit cap of 5 requests",
            "Plan: add credits limit to billing module",
        ):
            with self.subTest(text=text):
                result = sessions.scan_dialog_markers(text)
                self.assertFalse(result["present"])
                self.assertEqual(result["kinds"], [])

    def test_bare_word_marker_inside_an_unrelated_word_is_not_stopping(self) -> None:
        """A one-word marker matches on boundaries: "MFA" inside a temp path is
        not a credential prompt, and a false marker refuses every send and ends
        `observe --wait` early."""
        result = sessions.scan_dialog_markers("PM_TMPDIR=/tmp/tmpq8mfa2z1/fake.sh")
        self.assertFalse(result["present"])
        self.assertEqual(result["kinds"], [])

    def test_quoted_marker_is_a_command_echo_not_a_dialog(self) -> None:
        """A child PM acknowledged a marker with `observe --seen-marker "…"`;
        that command line, in the child's own pane, ended `wait-child` on its
        own echo. Quoted marker text (the command, the toolkit's `dialog
        marker:` line, prose) is never a dialog a harness renders."""
        for text in (
            'python3 pm.py observe --seen-marker "Showing detailed transcript"',
            "dialog marker: transcript_view (matched 'Showing detailed transcript')",
            "ran `Showing detailed transcript` earlier",
            "“Showing detailed transcript”",
        ):
            with self.subTest(text=text):
                result = sessions.scan_dialog_markers(text)
                self.assertFalse(result["present"])
                self.assertEqual(result["kinds"], [])

    def test_permission_denied_outcome_is_not_a_prompt(self) -> None:
        """An operation that already failed is not a prompt waiting on a human.
        A slice whose own test asserts an unwritable directory puts this phrase
        in the pane, and a false marker there refuses the steer that would fix
        it."""
        for text in (
            "bash: /etc/shadow: Permission denied",
            "'... is not writable: could not create a probe file there: Permission denied'",
        ):
            with self.subTest(text=text):
                result = sessions.scan_dialog_markers(text)
                self.assertFalse(result["present"])
                self.assertEqual(result["kinds"], [])

    def test_the_account_dialog_is_a_marker_and_its_lasting_notice_is_not(self) -> None:
        """The notice stays on the pane after the dialog is answered: as a marker
        it would refuse every later send to a session that is working again."""
        boxed = "\n".join(f"│ {line:<78} │" for line in ACCOUNT_DIALOG.splitlines())
        confirmation = (
            "  Continue this session as b@example.org (Org)?\n"
            "  Continuing this conversation in a new account shares its history, including\n"
            "  the files that Claude read, with that account.\n    Continue\n  ❯ Go Back"
        )
        for text in (ACCOUNT_DIALOG, boxed, confirmation):
            with self.subTest(text=text):
                self.assertEqual(sessions.scan_dialog_markers(text)["kinds"], ["account_prompt"])
        notice = (
            "∷ This session belongs to another account, so nothing was sent. Send a\n"
            "  message to choose which account to use.\n❯ carry on\n⏺ Working."
        )
        for text in (notice, "I will continue this session as planned."):
            with self.subTest(text=text):
                self.assertFalse(sessions.scan_dialog_markers(text)["present"])

    def test_empty_text_is_not_stopping(self) -> None:
        result = sessions.scan_dialog_markers("")
        self.assertFalse(result["present"])
        self.assertEqual(result["kinds"], [])
        self.assertEqual(result["markers"], [])


class TestPostTypingRefusalWithholdsTheEnter(unittest.TestCase):
    """Both injection paths, on the window between typing and the first Enter.

    Asserting only that `TypedNotSubmitted` is raised is not enough: moving the
    scan to *after* the first `C-m` would still raise it, while the dialog had
    already been answered — the precise harm these scans exist to prevent. So
    each case asserts that no `C-m` reached tmux at all. Fully mocked, because
    the behaviour under test is the ORDER of a scan against a keystroke, not
    anything a real pane contributes; a 1s race would be flaky and prove less.
    """

    def _run(self, call):
        clear = {"present": False, "kinds": [], "markers": []}
        dialog = sessions.scan_dialog_markers("Enter API key to continue")
        sent: list[tuple[str, ...]] = []

        def record(*args, **kwargs):
            argv = tuple(args[0]) if args and isinstance(args[0], list) else tuple(args)
            sent.append(argv)
            return subprocess.CompletedProcess(args=list(argv), returncode=0, stdout="", stderr="")

        observations = [
            sessions.PaneObservation(capture="clear pane", dialog_markers=clear),
            sessions.PaneObservation(capture="Enter API key to continue", dialog_markers=dialog),
        ]
        with (
            mock.patch.object(sessions, "scan_visible_pane", side_effect=observations),
            mock.patch.object(sessions, "session_exists", return_value=True),
            mock.patch.object(sessions, "_tmux_or_raise", side_effect=record),
            mock.patch.object(sessions, "_run_tmux", side_effect=record),
            mock.patch.object(sessions.time, "sleep"),
        ):
            with self.assertRaises(TypedNotSubmitted) as ctx:
                call()
        return sent, str(ctx.exception)

    def test_send_line_types_but_never_presses_enter(self) -> None:
        sent, message = self._run(lambda: sessions.send_line("pm-mocked", "please continue"))
        self.assertTrue(
            any("please continue" in part for argv in sent for part in argv),
            "the line should have been typed before the dialog was noticed",
        )
        self.assertFalse(
            [argv for argv in sent if "C-m" in argv], f"no Enter may be sent once a dialog is visible; got {sent!r}"
        )
        self.assertIn("credential_prompt", message)
        self.assertIn("typed but unsubmitted", message)
        self.assertIn("do not retry", message)

    def test_send_prompt_types_but_never_presses_enter(self) -> None:
        sent, message = self._run(lambda: sessions.send_prompt("pm-mocked", "read your contract at /x/prompt.md"))
        self.assertFalse(
            [argv for argv in sent if "C-m" in argv], f"no Enter may be sent once a dialog is visible; got {sent!r}"
        )
        self.assertIn("credential_prompt", message)


class TestGuardCaptureFailureWithholdsTheEnter(unittest.TestCase):
    """A failed safety capture is unknown, never a clear pane."""

    def _run(self, call, capture_codes: list[int]) -> list[tuple[str, ...]]:
        codes = iter(capture_codes)
        sent: list[tuple[str, ...]] = []

        def fake_tmux(*args):
            if args[0] == "capture-pane":
                code = next(codes)
                return subprocess.CompletedProcess(
                    args=list(args), returncode=code, stdout="clear pane" if code == 0 else "", stderr="capture failed"
                )
            sent.append(tuple(args))
            return subprocess.CompletedProcess(args=list(args), returncode=0, stdout="", stderr="")

        with (
            mock.patch.object(sessions, "_run_tmux", side_effect=fake_tmux),
            mock.patch.object(sessions, "session_exists", return_value=True),
            mock.patch.object(sessions.time, "sleep"),
        ):
            with self.assertRaises(PmError) as ctx:
                call()
        self.assertIn("safety capture failed", str(ctx.exception))
        self.assertFalse([argv for argv in sent if "C-m" in argv], sent)
        if len(capture_codes) > 1:
            self.assertIsInstance(ctx.exception, TypedNotSubmitted)
            self.assertIn("do not retry", str(ctx.exception))
        return sent

    def test_pretyping_capture_failure_sends_nothing(self) -> None:
        for call in (
            lambda: sessions.send_line("pm-mocked", "please continue"),
            lambda: sessions.send_prompt("pm-mocked", "read your contract at /x/prompt.md"),
        ):
            with self.subTest(call=call):
                self.assertEqual(self._run(call, [1]), [])

    def test_presubmit_capture_failure_leaves_only_typed_text(self) -> None:
        for call in (
            lambda: sessions.send_line("pm-mocked", "please continue"),
            lambda: sessions.send_prompt("pm-mocked", "read your contract at /x/prompt.md"),
        ):
            with self.subTest(call=call):
                sent = self._run(call, [0, 1])
                self.assertTrue(any("-l" in argv for argv in sent), sent)

    def test_second_submit_capture_failure_withholds_only_the_redundant_enter(self) -> None:
        for call in (
            lambda: sessions.send_line("pm-mocked", "please continue"),
            lambda: sessions.send_prompt("pm-mocked", "read your contract at /x/prompt.md"),
        ):
            with self.subTest(call=call):
                # send_line takes a fourth capture, the delivery check after its second Enter.
                codes = iter([0, 0, 1, 0])
                sent: list[tuple[str, ...]] = []

                def fake_tmux(*args, _codes=codes, _sent=sent):
                    if args[0] == "capture-pane":
                        code = next(_codes)
                        return subprocess.CompletedProcess(
                            args=list(args),
                            returncode=code,
                            stdout="clear pane" if code == 0 else "",
                            stderr="capture failed",
                        )
                    _sent.append(tuple(args))
                    return subprocess.CompletedProcess(args=list(args), returncode=0, stdout="", stderr="")

                with (
                    mock.patch.object(sessions, "_run_tmux", side_effect=fake_tmux),
                    mock.patch.object(sessions, "session_exists", return_value=True),
                    mock.patch.object(sessions.time, "sleep"),
                ):
                    call()

                self.assertEqual(sum("C-m" in argv for argv in sent), 1, sent)


class TestDeliveryAfterEnter(unittest.TestCase):
    """`send_line`'s delivery is confirmed only by a changed visible pane."""

    def _send(self, captures: list[tuple[int, str]]) -> sessions.Delivery:
        codes = iter(captures)

        def fake_tmux(*args):
            if args[0] == "capture-pane":
                code, text = next(codes)
                return subprocess.CompletedProcess(args=list(args), returncode=code, stdout=text, stderr="")
            return subprocess.CompletedProcess(args=list(args), returncode=0, stdout="", stderr="")

        with (
            mock.patch.object(sessions, "_run_tmux", side_effect=fake_tmux),
            mock.patch.object(sessions, "session_exists", return_value=True),
            mock.patch.object(sessions.time, "sleep"),
        ):
            return sessions.send_line("pm-mocked", "please continue")

    def test_a_changed_pane_confirms_and_an_unchanged_one_does_not(self) -> None:
        self.assertTrue(self._send([(0, "before"), (0, "before"), (0, "before"), (0, "after")]).confirmed)
        self.assertFalse(self._send([(0, "before"), (0, "before"), (0, "before"), (0, "before")]).confirmed)

    def test_a_final_capture_that_fails_is_unconfirmed(self) -> None:
        self.assertFalse(self._send([(0, "before"), (0, "before"), (0, "before"), (1, "")]).confirmed)


class TestSendPromptToleratesFastFinishBeforePresubmitScan(unittest.TestCase):
    """A harness that finishes and exits between the pointer send and the
    pre-Enter safety scan is a normal completion, not a dialog PM cannot see:
    `send_prompt` must return quietly rather than raising `TypedNotSubmitted`.
    `send_line` keeps no such exemption — it refuses outright, before ever
    typing, once the session is confirmed gone; callers treat a `send_line`
    return as delivery, so there is no "typed but the harness raced us"
    outcome to tolerate the way `send_prompt`'s advisory pointer allows."""

    def test_send_prompt_returns_quietly_when_session_is_gone(self) -> None:
        codes = iter([0, 1])
        sent: list[tuple[str, ...]] = []

        def fake_tmux(*args):
            if args[0] == "capture-pane":
                code = next(codes)
                return subprocess.CompletedProcess(
                    args=list(args),
                    returncode=code,
                    stdout="clear pane" if code == 0 else "",
                    stderr="no server running",
                )
            sent.append(tuple(args))
            return subprocess.CompletedProcess(args=list(args), returncode=0, stdout="", stderr="")

        with (
            mock.patch.object(sessions, "_run_tmux", side_effect=fake_tmux),
            mock.patch.object(sessions, "session_exists", return_value=False),
            mock.patch.object(sessions.time, "sleep"),
        ):
            sessions.send_prompt("pm-mocked", "read your contract at /x/prompt.md")

        self.assertFalse([argv for argv in sent if "C-m" in argv], sent)
        self.assertTrue(any("-l" in argv for argv in sent), sent)

    def test_send_line_refuses_outright_when_session_is_gone(self) -> None:
        with (
            mock.patch.object(sessions, "_run_tmux") as fake,
            mock.patch.object(sessions, "session_exists", return_value=False),
            mock.patch.object(sessions.time, "sleep"),
        ):
            with self.assertRaises(PmError) as ctx:
                sessions.send_line("pm-mocked", "please continue")

        self.assertNotIsInstance(ctx.exception, TypedNotSubmitted)
        fake.assert_not_called()


class TestSubmitFailurePreservesTypedState(unittest.TestCase):
    def test_send_line_reports_typed_not_submitted_when_first_enter_fails(self) -> None:
        clear = sessions.PaneObservation(
            capture="clear pane",
            dialog_markers={"present": False, "kinds": [], "markers": []},
        )
        sends: list[tuple[str, ...]] = []

        def fake_send(args, message):
            sends.append(tuple(args))
            if "C-m" in args:
                raise PmError(message)

        with (
            mock.patch.object(sessions, "scan_visible_pane", return_value=clear),
            mock.patch.object(sessions, "session_exists", return_value=True),
            mock.patch.object(sessions, "_tmux_or_raise", side_effect=fake_send),
            mock.patch.object(sessions.time, "sleep"),
        ):
            with self.assertRaises(TypedNotSubmitted) as ctx:
                sessions.send_line("pm-mocked", "please continue")

        self.assertTrue(any("-l" in argv for argv in sends), sends)
        self.assertEqual(sum("C-m" in argv for argv in sends), 1, sends)
        self.assertIn("typed but unsubmitted", str(ctx.exception))
        self.assertIn("do not retry", str(ctx.exception))


class TestScanDialogMarkersWrapping(unittest.TestCase):
    def test_credential_prompt_wrapped_across_lines_still_matches(self) -> None:
        wrapped = "Enter API\nkey to continue"
        result = sessions.scan_dialog_markers(wrapped)
        self.assertTrue(result["present"])
        self.assertIn("credential_prompt", result["kinds"])


@unittest.skipUnless(_HAS_TMUX, "tmux is required to drive a real pane")
class TestVisiblePaneExcludesScrollback(unittest.TestCase):
    """The scoping the whole change turns on: the keystroke guard reads the
    VISIBLE pane, `pane_text` keeps full scrollback for evidence.

    A dialog answered and scrolled away an hour ago is not a dialog awaiting
    input, but it stays in `pane_text`'s 32k lines forever — and a guard that
    saw it there refused every `send` and `finalize --steer` for the rest of
    the session. Pinned to a short window so the marker is provably pushed off
    screen, since without a forced scroll this passes either way."""

    def test_marker_scrolled_off_screen_is_absent_from_the_visible_pane(self) -> None:
        session = "pm-test-visible-s01a0"
        subprocess.run(
            tmux_argv(
                "new-session",
                "-d",
                "-s",
                session,
                "-x",
                "80",
                "-y",
                "5",
                "sh -c 'echo Enter API key to continue; "
                "for i in 1 2 3 4 5 6 7 8 9 10; do echo filler-$i; done; sleep 30'",
            ),
            check=True,
            capture_output=True,
        )
        self.addCleanup(sessions.force_stop, session)
        subprocess.run(
            tmux_argv("set-option", "-t", session, "window-size", "manual"), check=False, capture_output=True
        )
        # tmux 3.2 sizes a detached window to its default (80x24) whatever -x/-y
        # say; resizing once the size is manual pins the 5 rows on every version.
        subprocess.run(
            tmux_argv("resize-window", "-t", session, "-x", "80", "-y", "5"), check=False, capture_output=True
        )

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and "filler-10" not in sessions.pane_text(session):
            time.sleep(0.1)

        # Scrollback still holds it — that is what evidence capture wants.
        self.assertIn("Enter API key", sessions.pane_text(session))
        # The guard's view does not, so it does not refuse.
        self.assertNotIn("Enter API key", sessions.visible_pane_text(session))
        self.assertFalse(sessions.scan_visible_pane(session).dialog_markers["present"])


@unittest.skipUnless(_HAS_TMUX, "tmux is required to drive a real pane")
class TestPaneTextRejoinsHardWraps(unittest.TestCase):
    """The capture half of the same guard: whitespace normalization cannot
    repair a marker tmux split MID-TOKEN at the pane edge ("Ente"/"r API
    key" normalizes to "Ente r API key"), so `pane_text` must pass `-J`.
    Driven at a pinned 20-column width because the defect is width-
    dependent: without a forced wrap point this would pass either way."""

    def test_marker_split_mid_token_by_pane_width_is_detected(self) -> None:
        session = "pm-test-hardwrap-s01a0"
        padding = "x" * 19  # pushes the wrap boundary inside "Enter"
        subprocess.run(
            tmux_argv(
                "new-session",
                "-d",
                "-s",
                session,
                "-x",
                "20",
                "-y",
                "10",
                f"sh -c 'printf \"{padding}Enter API key to continue\\n\"; sleep 30'",
            ),
            check=True,
            capture_output=True,
        )
        self.addCleanup(sessions.force_stop, session)
        # The default `window-size` option is "latest", which resizes a
        # window to match the server's most recently active client -
        # silently overriding the -x/-y pin above whenever another tmux
        # client is attached elsewhere on the same server. Pin the window
        # to manual sizing so the 20-column wrap point this test depends
        # on actually holds.
        subprocess.run(
            tmux_argv("set-window-option", "-t", session, "window-size", "manual"),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            tmux_argv("resize-window", "-t", session, "-x", "20", "-y", "10"),
            check=True,
            capture_output=True,
        )

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and "continue" not in sessions.pane_text(session):
            time.sleep(0.2)

        # The fixture must still be adversarial: an unjoined capture splits
        # the marker, so this test cannot silently stop pinning anything.
        unjoined = subprocess.run(
            tmux_argv("capture-pane", "-p", "-t", session), capture_output=True, text=True, check=True
        ).stdout
        self.assertNotIn("Enter API key", unjoined)

        joined = sessions.pane_text(session)
        self.assertIn("Enter API key", joined)
        result = sessions.scan_dialog_markers(joined)
        self.assertTrue(result["present"])
        self.assertIn("credential_prompt", result["kinds"])


# --- session_name: no tmux required ------------------------------------------


class TestKillProcessGroup(unittest.TestCase):
    def test_signals_again_until_the_group_is_gone(self) -> None:
        """The first signal is delivered but misses a member (a fork in progress on macOS)."""
        answers = [None, None, ProcessLookupError()]
        with mock.patch.object(sessions.os, "killpg", side_effect=answers) as killpg:
            sessions.kill_process_group(4321)
        self.assertEqual(killpg.call_args_list, [mock.call(4321, signal.SIGKILL)] * 3)

    def test_gives_up_on_a_group_that_never_goes(self) -> None:
        with (
            mock.patch.object(sessions.os, "killpg") as killpg,
            mock.patch.object(sessions, "GROUP_KILL_WAIT_SECONDS", 0.05),
        ):
            sessions.kill_process_group(4321)
        self.assertGreater(killpg.call_count, 1)


class TestSessionName(unittest.TestCase):
    def test_starts_with_pm_run_id_prefix(self) -> None:
        name = sessions.session_name("20260718T090000Z", 3, 1)
        self.assertTrue(name.startswith("pm-20260718T090000Z"))

    def test_shape_is_stable(self) -> None:
        self.assertEqual(sessions.session_name("run-a", 1, 0), "pm-run-a-s01a0")
        self.assertEqual(sessions.session_name("run-a", 12, 2), "pm-run-a-s12a2")


# --- env-token assertion: no tmux required -----------------------------------


class TestStartSessionEnvTokenAssertion(unittest.TestCase):
    def test_pm_run_token_in_env_raises(self) -> None:
        with self.assertRaises(PmError):
            sessions.start_session("pm-test-s01a0", Path("/tmp"), "echo hi", {"PM_RUN_TOKEN": "should-never-be-here"})


# --- tmux-gated behaviour ------------------------------------------------


@unittest.skipUnless(_HAS_TMUX, "tmux is required for session lifecycle tests")
class TmuxSessionTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name)
        self._sessions: list[str] = []
        self.addCleanup(self._cleanup_sessions)

    def _cleanup_sessions(self) -> None:
        for name in self._sessions:
            sessions.force_stop(name)

    def _start(self, name: str, command: str, env: dict[str, str] | None = None) -> None:
        self._sessions.append(name)
        sessions.start_session(name, self.repo, command, env or {})

    def _wait_for(self, predicate, timeout: float = 10.0, interval: float = 0.2) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(interval)
        return predicate()


class TestStartSessionAndBasicLifecycle(TmuxSessionTestCase):
    def test_start_session_creates_a_live_session(self) -> None:
        name = "pm-test-lifecycle-s01a0"
        self._start(name, "bash -c 'echo hello; sleep 5'")
        self.assertTrue(self._wait_for(lambda: sessions.session_exists(name)))

    def test_force_stop_kills_the_session(self) -> None:
        name = "pm-test-forcestop-s01a0"
        self._start(name, "bash -c 'sleep 30'")
        self.assertTrue(self._wait_for(lambda: sessions.session_exists(name)))
        sessions.force_stop(name)
        self.assertTrue(self._wait_for(lambda: not sessions.session_exists(name)))

    def test_sessions_for_run_finds_every_slice_and_attempt_of_that_run(self) -> None:
        run_id = "pm-test-run-sweep"
        name_a = sessions.session_name(run_id, 1, 0)
        name_b = sessions.session_name(run_id, 2, 3)
        self._start(name_a, "bash -c 'sleep 30'")
        self._start(name_b, "bash -c 'sleep 30'")
        self.assertTrue(self._wait_for(lambda: sessions.session_exists(name_a) and sessions.session_exists(name_b)))
        found = sessions.sessions_for_run(run_id)
        self.assertIn(name_a, found)
        self.assertIn(name_b, found)

    def test_sessions_for_run_does_not_match_a_run_whose_id_extends_this_one(self) -> None:
        """`pm-<run_id>` as a string prefix cannot tell run `X` from run `X-2`,
        and `-2` is exactly the suffix `state.new_run_id` appends on a local id
        collision. Reaping (`start-slice`) and stopping both sweep by run, so a
        prefix match there would kill a different, live run's Developer
        session."""
        run_id = "pm-test-run-boundary"
        mine = sessions.session_name(run_id, 1, 0)
        theirs = sessions.session_name(f"{run_id}-2", 1, 0)
        self._start(mine, "bash -c 'sleep 30'")
        self._start(theirs, "bash -c 'sleep 30'")
        self.assertTrue(self._wait_for(lambda: sessions.session_exists(mine) and sessions.session_exists(theirs)))

        self.assertEqual(sessions.sessions_for_run(run_id), [mine])
        self.assertEqual(sessions.sessions_for_run(f"{run_id}-2"), [theirs])

    def test_sessions_for_run_ignores_unrelated_session_names(self) -> None:
        run_id = "pm-test-run-unrelated"
        mine = sessions.session_name(run_id, 1, 0)
        stray = f"pm-{run_id}-not-a-slice-session"
        self._start(mine, "bash -c 'sleep 30'")
        self._start(stray, "bash -c 'sleep 30'")
        self.assertTrue(self._wait_for(lambda: sessions.session_exists(mine) and sessions.session_exists(stray)))
        self.assertEqual(sessions.sessions_for_run(run_id), [mine])

    def test_capture_text_returns_pane_text(self) -> None:
        name = "pm-test-capture-s01a0"
        self._start(name, "bash -c 'echo CAPTURE_MARKER_TEXT; sleep 5'")
        self.assertTrue(self._wait_for(lambda: "CAPTURE_MARKER_TEXT" in sessions.pane_text(name)))
        self.assertIn("CAPTURE_MARKER_TEXT", sessions.capture_text(name))

    def test_capture_text_returns_placeholder_for_dead_session(self) -> None:
        self.assertTrue(sessions.capture_text("pm-test-does-not-exist-s01a0").strip())

    def test_detect_activity_returns_the_latest_capture(self) -> None:
        name = "pm-test-activity-s01a0"
        self._start(name, "bash -c 'sleep 1; echo NEW_ACTIVITY_LINE; sleep 5'")
        self.assertTrue(self._wait_for(lambda: sessions.session_exists(name)))
        result = sessions.detect_activity(name)
        self.assertTrue(result["running"])
        self.assertTrue(
            self._wait_for(lambda: "NEW_ACTIVITY_LINE" in (sessions.detect_activity(name)["capture"] or ""))
        )


class TestSendPrompt(TmuxSessionTestCase):
    def test_send_prompt_submits_the_pointer_not_just_types_it(self) -> None:
        name = "pm-test-sendprompt-s01a0"
        # Echoes SUBMITTED:<line> only after reading a newline, so the marker
        # proves the pointer was actually submitted (an Enter landed), not
        # merely echoed by the tty as it would be with a bare `cat -`.
        self._start(name, "sh -c 'read line; echo SUBMITTED:$line; sleep 30'")
        self.assertTrue(self._wait_for(lambda: sessions.session_exists(name)))

        sessions.send_prompt(name, "read your contract at /x/prompt.md POINTER_MARKER_XYZ")

        self.assertTrue(
            self._wait_for(
                lambda: "SUBMITTED:" in sessions.pane_text(name) and "POINTER_MARKER_XYZ" in sessions.pane_text(name)
            )
        )

    def test_send_prompt_withholds_second_enter_when_a_dialog_marker_appears(self) -> None:
        name = "pm-test-sendprompt-rescan-s01a0"
        # After reading the pointer (first Enter), the harness reveals a
        # credential prompt, then does a TIMED read for a second line: it
        # prints GOT_SECOND_ENTER if one arrives, NO_SECOND_ENTER if it times
        # out. The settle-and-rescan must withhold the second Enter, so
        # NO_SECOND_ENTER is the expected positive outcome. Waiting for that
        # sentinel — rather than asserting absence immediately — makes the
        # check race-robust: a broken impl that DID send the second Enter
        # would print GOT_SECOND_ENTER before the timeout instead.
        self._start(
            name,
            "bash -c 'read a; echo Enter API key to continue; "
            "if read -t 3 b; then echo GOT_SECOND_ENTER; else echo NO_SECOND_ENTER; fi; sleep 30'",
        )
        self.assertTrue(self._wait_for(lambda: sessions.session_exists(name)))

        sessions.send_prompt(name, "read your contract at /x/prompt.md")

        self.assertTrue(self._wait_for(lambda: "NO_SECOND_ENTER" in sessions.pane_text(name), timeout=8.0))
        self.assertNotIn("GOT_SECOND_ENTER", sessions.pane_text(name))

    def test_send_prompt_refuses_multiline_pointer(self) -> None:
        # A newline would mean the multi-KB contract leaked into the launch
        # message instead of the prompt.md file it must point to.
        with self.assertRaises(PmError):
            sessions.send_prompt("pm-test-doesnt-matter-s01a0", "line one\nline two")


class TestSendLine(TmuxSessionTestCase):
    def test_send_line_refuses_on_visible_credential_prompt(self) -> None:
        name = "pm-test-sendline-credential-s01a0"
        self._start(name, "bash -c 'echo Enter API key to continue; sleep 5'")
        self.assertTrue(self._wait_for(lambda: "Enter API key" in sessions.pane_text(name)))

        with self.assertRaises(PmError) as ctx:
            sessions.send_line(name, "please continue")
        self.assertIn("credential_prompt", str(ctx.exception))

    def test_send_line_refuses_multiline_text(self) -> None:
        with self.assertRaises(PmError):
            sessions.send_line("pm-test-doesnt-matter-s01a0", "line one\nline two")

    def test_send_line_refuses_when_session_dead(self) -> None:
        with self.assertRaises(PmError):
            sessions.send_line("pm-test-definitely-not-running-s01a0", "hello")

    def test_send_line_withholds_second_enter_when_a_dialog_marker_appears(self) -> None:
        # The steer/nudge counterpart of the send_prompt case above: the first
        # Enter can itself surface a credential prompt, and a blind second
        # would answer it. NO_SECOND_ENTER is the expected positive outcome;
        # waiting for that sentinel keeps the check race-robust, since a
        # broken impl prints GOT_SECOND_ENTER before the timeout instead.
        name = "pm-test-sendline-rescan-s01a0"
        self._start(
            name,
            "bash -c 'read a; echo Enter API key to continue; "
            "if read -t 3 b; then echo GOT_SECOND_ENTER; else echo NO_SECOND_ENTER; fi; sleep 30'",
        )
        self.assertTrue(self._wait_for(lambda: sessions.session_exists(name)))

        sessions.send_line(name, "please continue")

        self.assertTrue(self._wait_for(lambda: "NO_SECOND_ENTER" in sessions.pane_text(name), timeout=8.0))
        self.assertNotIn("GOT_SECOND_ENTER", sessions.pane_text(name))


class TestSendLineDelivery(TmuxSessionTestCase):
    """`send_line`'s `Delivery`: the visible pane before the typing against the pane after the second Enter."""

    def test_a_line_the_pane_reacts_to_is_confirmed(self) -> None:
        name = "pm-test-sendline-confirmed-s01a0"
        self._start(name, "sh -c 'read line; echo SUBMITTED:$line; sleep 30'")
        self.assertTrue(self._wait_for(lambda: sessions.session_exists(name)))

        delivery = sessions.send_line(name, "please continue")

        self.assertTrue(delivery.confirmed)
        self.assertIn("SUBMITTED:please continue", sessions.pane_text(name))

    def test_a_pane_that_swallows_the_line_is_unconfirmed(self) -> None:
        name = "pm-test-sendline-swallowed-s01a0"
        # No tty echo and no reader: the keystrokes reach tmux, nothing on screen changes.
        self._start(name, "sh -c 'stty -echo; echo SWALLOWER_READY; sleep 30'")
        self.assertTrue(self._wait_for(lambda: "SWALLOWER_READY" in sessions.pane_text(name)))

        delivery = sessions.send_line(name, "please continue")

        self.assertFalse(delivery.confirmed)
        self.assertNotIn("please continue", sessions.pane_text(name))

    def test_the_transcript_view_is_a_blocking_marker_and_refuses_before_typing(self) -> None:
        name = "pm-test-sendline-transcript-s01a0"
        self._start(name, "sh -c 'echo Showing detailed transcript; sleep 30'")
        self.assertTrue(self._wait_for(lambda: "Showing detailed transcript" in sessions.pane_text(name)))

        markers = sessions.scan_visible_pane(name).dialog_markers
        self.assertEqual(markers["kinds"], ["transcript_view"])
        self.assertEqual(markers["markers"], ["Showing detailed transcript"])
        with self.assertRaises(PmError) as ctx:
            sessions.send_line(name, "please continue")
        self.assertNotIsInstance(ctx.exception, TypedNotSubmitted)
        self.assertIn("transcript_view", str(ctx.exception))
        self.assertNotIn("please continue", sessions.pane_text(name), "nothing may be typed into the transcript view")


class TestUnseenMarkers(unittest.TestCase):
    def test_only_markers_not_named_by_their_exact_literal_remain(self) -> None:
        found = sessions.scan_dialog_markers("Showing detailed transcript. Enter API key to continue")
        self.assertEqual(sessions.unseen_markers(found, []), ["Enter API key", "Showing detailed transcript"])
        self.assertEqual(sessions.unseen_markers(found, ["Showing detailed transcript"]), ["Enter API key"])
        self.assertEqual(sessions.unseen_markers(found, ["Showing detailed transcript", "Enter API key"]), [])
        # An exact literal, not a substring or another case.
        self.assertEqual(len(sessions.unseen_markers(found, ["showing detailed transcript", "Showing"])), 2)


class TestStartSessionStripsInheritedToken(TmuxSessionTestCase):
    def test_start_session_strips_inherited_run_token(self) -> None:
        # Two distinct ways a token could leak into a Developer session's
        # inherited environment: (1) the controller PROCESS's own
        # os.environ at the moment it shells out to tmux, and (2) the
        # long-running tmux SERVER's own global environment, which a new
        # session forked into an *already-running* server inherits instead
        # of the calling process's current os.environ (verified: a bare
        # os.environ mutation is invisible to a session created in an
        # already-running default-socket server). Both are seeded here so
        # this test actually exercises start_session's "unset
        # PM_RUN_TOKEN;" prefix rather than passing vacuously because the
        # var was never inherited in the first place.
        previous_env = os.environ.get("PM_RUN_TOKEN")
        os.environ["PM_RUN_TOKEN"] = "secret-inherit-test"

        def _restore_env() -> None:
            if previous_env is None:
                os.environ.pop("PM_RUN_TOKEN", None)
            else:
                os.environ["PM_RUN_TOKEN"] = previous_env

        self.addCleanup(_restore_env)

        # Scoped to this process's private tmux server (pm_test_helpers pins
        # PM_TMUX_SOCKET), so seeding a SERVER-global variable cannot reach the
        # caller's own tmux server. Restore whatever the variable was rather
        # than unconditionally unsetting it: `-gu` on a shared server would
        # silently delete a value the suite did not set.
        previous_server_env = subprocess.run(
            tmux_argv("show-environment", "-g", "PM_RUN_TOKEN"),
            check=False,
            capture_output=True,
            text=True,
        )
        had_server_env = previous_server_env.returncode == 0 and "=" in previous_server_env.stdout
        previous_server_value = previous_server_env.stdout.strip().split("=", 1)[1] if had_server_env else None

        def _restore_server_env() -> None:
            if previous_server_value is None:
                subprocess.run(
                    tmux_argv("set-environment", "-gu", "PM_RUN_TOKEN"),
                    check=False,
                    capture_output=True,
                )
            else:
                subprocess.run(
                    tmux_argv("set-environment", "-g", "PM_RUN_TOKEN", previous_server_value),
                    check=False,
                    capture_output=True,
                )

        subprocess.run(
            tmux_argv("set-environment", "-g", "PM_RUN_TOKEN", "secret-inherit-test"),
            check=False,
            capture_output=True,
        )
        self.addCleanup(_restore_server_env)

        script_path = self.repo / "fake_harness.sh"
        write_fake_harness(script_path, 'echo "TOKEN_IS=${PM_RUN_TOKEN:-ABSENT}"\nsleep 15')

        name = "pm-test-striptoken-s01a0"
        self._start(name, str(script_path), {})
        self.assertTrue(self._wait_for(lambda: "TOKEN_IS=" in sessions.pane_text(name)))
        self.assertIn("TOKEN_IS=ABSENT", sessions.pane_text(name))

    def test_start_session_keeps_run_token_out_of_a_new_servers_global_environment(self) -> None:
        # tmux seeds a NEW server's global environment from the process that
        # starts it, so a fresh socket is the case the `unset` in the session
        # shell cannot cover: `show-environment -g` from inside the session
        # would print the token.
        socket = f"{TEST_TMUX_SOCKET}-token"
        self.addCleanup(sessions.kill_server, socket)
        token = "secret-fresh-server-token"
        messaging = "secret-fresh-server-messaging"
        with (
            sessions.scoped_environ("PM_RUN_TOKEN", token),
            sessions.scoped_environ("CLAUDE_CODE_MESSAGING_TOKEN", messaging),
            sessions.scoped_environ("PM_TMUX_SOCKET", socket),
        ):
            sessions.start_session("pm-test-freshtoken-s01a0", self.repo, "bash -c 'sleep 15'", {})
            self.assertEqual(os.environ["PM_RUN_TOKEN"], token)
            self.assertEqual(os.environ["CLAUDE_CODE_MESSAGING_TOKEN"], messaging)
        shown = subprocess.run(
            ["tmux", "-L", socket, "show-environment", "-g"],
            check=False,
            capture_output=True,
            text=True,
        )
        output = shown.stdout + shown.stderr
        for secret in (token, messaging):
            self.assertNotIn(secret, output)
        for name in ("PM_RUN_TOKEN=", "CLAUDE_CODE_MESSAGING_TOKEN="):
            self.assertNotIn(name, output)


class TestScopedEnviron(unittest.TestCase):
    def test_sets_and_restores_the_callers_value_even_when_the_block_raises(self) -> None:
        with mock.patch.dict(os.environ, {"PM_TEST_SCOPED": "before"}):
            with self.assertRaises(RuntimeError):
                with sessions.scoped_environ("PM_TEST_SCOPED", "during"):
                    self.assertEqual(os.environ["PM_TEST_SCOPED"], "during")
                    raise RuntimeError("boom")
            self.assertEqual(os.environ["PM_TEST_SCOPED"], "before")

    def test_none_unsets_for_the_block_and_restores_absence(self) -> None:
        with mock.patch.dict(os.environ, {"PM_TEST_SCOPED": "before"}):
            with sessions.scoped_environ("PM_TEST_SCOPED", None):
                self.assertNotIn("PM_TEST_SCOPED", os.environ)
            self.assertEqual(os.environ["PM_TEST_SCOPED"], "before")
        with mock.patch.dict(os.environ):
            os.environ.pop("PM_TEST_SCOPED", None)
            with sessions.scoped_environ("PM_TEST_SCOPED", "during"):
                self.assertEqual(os.environ["PM_TEST_SCOPED"], "during")
            self.assertNotIn("PM_TEST_SCOPED", os.environ)


class TestKillServerResult(unittest.TestCase):
    def test_kills_the_given_socket_not_the_environments_and_returns_what_is_still_listed(self) -> None:
        results = [
            subprocess.CompletedProcess([], 1, "", "kill failed"),
            subprocess.CompletedProcess([], 0, "pm-x-s01a0\n", ""),
        ]
        with (
            mock.patch.dict(os.environ, {"PM_TMUX_SOCKET": "some-other-server"}),
            mock.patch.object(sessions.subprocess, "run", side_effect=results) as run,
            mock.patch.object(sessions, "_socket_identity", return_value=(1, 2)),
            mock.patch.object(sessions, "_remove_socket_file") as remove,
        ):
            self.assertEqual(sessions.kill_server("pm-child-node-abcdef"), ["pm-x-s01a0"])
        self.assertEqual(run.call_args_list[0].args[0], ["tmux", "-L", "pm-child-node-abcdef", "kill-server"])
        # Sessions remain, so the socket file (if any) is the live server's.
        remove.assert_not_called()

    def test_a_missing_tmux_binary_means_no_server_remains(self) -> None:
        with mock.patch.object(sessions.subprocess, "run", side_effect=FileNotFoundError("tmux")):
            self.assertEqual(sessions.kill_server("pm-child-node-abcdef"), [])

    def test_any_other_failure_to_run_the_kill_raises_naming_the_socket(self) -> None:
        # Nothing was killed or probed, so `[]` would claim a server gone.
        with mock.patch.object(sessions.subprocess, "run", side_effect=PermissionError("denied")) as run:
            with self.assertRaises(PmError) as ctx:
                sessions.kill_server("pm-child-node-abcdef")
        self.assertIn("'pm-child-node-abcdef'", str(ctx.exception))
        self.assertIn("denied", str(ctx.exception))
        run.assert_called_once()

    def test_a_server_exiting_under_the_re_probe_means_no_server_remains(self) -> None:
        # tmux's usual reply to a probe sent right after kill-server.
        results = [
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 1, "", "server exited unexpectedly\n"),
        ]
        with mock.patch.object(sessions.subprocess, "run", side_effect=results):
            self.assertEqual(sessions.kill_server("pm-child-node-abcdef"), [])

    @unittest.skipUnless(_HAS_TMUX, "tmux is required")
    def test_a_never_started_socket_has_no_server_remaining(self) -> None:
        self.assertEqual(sessions.kill_server(f"{TEST_TMUX_SOCKET}-kill-never-started"), [])

    @unittest.skipUnless(_HAS_TMUX, "tmux is required")
    def test_a_confirmed_kill_removes_the_socket_file_tmux_leaves_behind(self) -> None:
        # tmux 3.5a never unlinks a `-L` socket file, so without this every
        # private server PM starts leaves a stale file in tmux-<uid>/.
        socket = f"{TEST_TMUX_SOCKET}-unlink"
        self.addCleanup(sessions.kill_server, socket)
        with sessions.scoped_environ("PM_TMUX_SOCKET", socket):
            sessions.start_session("pm-test-unlink-s01a0", Path(tempfile.gettempdir()), "bash -c 'sleep 15'", {})
        path = sessions.socket_path(socket)
        self.assertTrue(path.is_socket(), path)
        self.assertEqual(sessions.kill_server(socket), [])
        self.assertFalse(path.exists(), path)


class TestServerEnvironment(unittest.TestCase):
    @unittest.skipUnless(_HAS_TMUX, "tmux is required")
    def test_a_value_set_on_a_fresh_server_reads_back_and_a_never_started_socket_reads_none(self) -> None:
        socket = f"{TEST_TMUX_SOCKET}-env"
        self.addCleanup(sessions.kill_server, socket)
        with sessions.scoped_environ("PM_TMUX_SOCKET", socket):
            sessions.start_session("pm-test-env-s01a0", Path(tempfile.gettempdir()), "bash -c 'sleep 15'", {})
        self.assertIsNone(sessions.server_environment(socket, "PM_TEST_MARK"))
        sessions.set_server_environment(socket, "PM_TEST_MARK", "/a b/c=d")
        self.assertEqual(sessions.server_environment(socket, "PM_TEST_MARK"), "/a b/c=d")
        self.assertIsNone(sessions.server_environment(f"{TEST_TMUX_SOCKET}-env-never-started", "PM_TEST_MARK"))

    def test_a_removed_variable_reads_none(self) -> None:
        removed = subprocess.CompletedProcess([], 0, "-PM_TEST_MARK\n", "")
        with mock.patch.object(sessions.subprocess, "run", return_value=removed):
            self.assertIsNone(sessions.server_environment("pm-child-node-abcdef", "PM_TEST_MARK"))


@unittest.skipUnless(_HAS_TMUX, "tmux is required")
class TestListSessionsOn(unittest.TestCase):
    def test_a_socket_with_no_server_lists_nothing(self) -> None:
        self.assertEqual(sessions.list_sessions_on(f"{TEST_TMUX_SOCKET}-list-never-started"), [])

    def test_an_over_long_socket_name_raises_naming_the_socket_and_tmuxs_complaint(self) -> None:
        # Verified on tmux 3.5a: the socket path exceeds sun_path, so tmux
        # reports "File name too long" rather than "no server running".
        # sun_path is 104 bytes on macOS and 108 on Linux; Linux's
        # `/tmp/tmux-<uid>/` leaves room for about 89 characters and macOS's
        # `/private/tmp/tmux-<uid>/` about 76, so 84 overflows only on macOS.
        # 120 overflows both.
        socket = "x" * 120
        with self.assertRaises(PmError) as ctx:
            sessions.list_sessions_on(socket)
        self.assertIn(socket, str(ctx.exception))
        self.assertIn("File name too long", str(ctx.exception))

    def test_lists_the_sessions_of_the_named_server_not_the_environments(self) -> None:
        socket = f"{TEST_TMUX_SOCKET}-list-live"
        self.addCleanup(sessions.kill_server, socket)
        with sessions.scoped_environ("PM_TMUX_SOCKET", socket):
            sessions.start_session("pm-test-listed-s01a0", Path(tempfile.gettempdir()), "bash -c 'sleep 15'", {})
        self.assertEqual(sessions.list_sessions_on(socket), ["pm-test-listed-s01a0"])
        self.assertNotIn("pm-test-listed-s01a0", sessions.list_sessions_on(f"{TEST_TMUX_SOCKET}-list-other"))


class TestListSessionsOnWithoutTmux(unittest.TestCase):
    def test_a_missing_tmux_binary_raises(self) -> None:
        with mock.patch.object(sessions.subprocess, "run", side_effect=FileNotFoundError("tmux")):
            with self.assertRaises(PmError) as ctx:
                sessions.list_sessions_on("pm-child-node-abcdef")
        self.assertIn("pm-child-node-abcdef", str(ctx.exception))


class TestSendPromptCredentialGuard(TmuxSessionTestCase):
    def test_send_prompt_refuses_into_visible_credential_prompt(self) -> None:
        name = "pm-test-sendprompt-credential-s01a0"
        self._start(name, "bash -c 'echo Enter API key to continue; sleep 30'")
        self.assertTrue(self._wait_for(lambda: "Enter API key" in sessions.pane_text(name)))

        with self.assertRaises(PmError) as ctx:
            sessions.send_prompt(name, "read your contract at /x/prompt.md")
        self.assertIn("credential", str(ctx.exception).lower())


class TestWaitUntilReady(TmuxSessionTestCase):
    def test_stable_pane_readiness_returns_once_output_settles(self) -> None:
        name = "pm-test-readiness-stable-s01a0"
        self._start(name, "bash -c 'echo READY_BANNER_TEXT; sleep 8'")
        # "fakeharness" has no banner-keyed dispatch, so this exercises the
        # generic stable-pane heuristic directly.
        sessions.wait_until_ready(name, "fakeharness", deadline_seconds=6.0)
        self.assertIn("READY_BANNER_TEXT", sessions.pane_text(name))

    def test_exited_session_raises(self) -> None:
        name = "pm-test-readiness-exited-s01a0"
        self._start(name, "bash -c 'exit 0'")
        with self.assertRaises(PmError) as ctx:
            sessions.wait_until_ready(name, "fakeharness", deadline_seconds=5.0)
        self.assertIn("exited", str(ctx.exception))


class TestOpencodeReadinessWaitsForTheRequestedModel(unittest.TestCase):
    """OpenCode's TUI shows its banner with a default model until the
    requested model's provider has loaded, so the requested model is part of
    readiness, not a one-shot check made the moment the banner appears."""

    BANNER = 'Ask anything… "Fix a TODO"\n'

    def _wait(self, **pane_text) -> None:
        with (
            mock.patch.object(sessions, "session_exists", return_value=True),
            mock.patch.object(sessions, "pane_text", **pane_text),
            mock.patch.object(sessions.time, "sleep"),
        ):
            sessions.wait_until_ready("s", "opencode", expected_model_display="ADACS Model", deadline_seconds=60.0)

    def test_ready_once_the_requested_model_replaces_the_default(self) -> None:
        placeholder = self.BANNER + "Build auto · GLM Fast OpenCode"
        loaded = self.BANNER + "Build auto · ADACS  Model ADACS · high"
        self._wait(side_effect=[placeholder, placeholder, loaded, loaded])

    def test_a_model_that_never_appears_is_refused(self) -> None:
        placeholder = self.BANNER + "Build auto · GLM Fast OpenCode"
        # A clock that moves 5 s per reading runs both readiness loops out.
        with mock.patch.object(sessions.time, "monotonic", side_effect=itertools.count(0.0, 5.0)):
            with self.assertRaises(PmError) as ctx:
                self._wait(return_value=placeholder)
        self.assertIn("refusing possible silent fallback", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
