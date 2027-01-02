from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock


SCRIPT_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPT_DIR))

import delegate_sessions


def make_opencode_store(
    path: Path, session_id: str, updated_ms: int, parts=(), *, prompt: str = "prompt"
) -> None:
    """Add one stored session, with its user prompt, to an OpenCode v2 session
    store reduced to the columns the helper reads. Each part is (message_id,
    role, time_updated, part_type, data); a message's `type` is its role."""
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS session_v2 (id TEXT PRIMARY KEY, time_updated INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS session_message (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL, type TEXT NOT NULL, data TEXT NOT NULL DEFAULT '{}'
        );
        CREATE TABLE IF NOT EXISTS session_part (
            message_id TEXT NOT NULL, session_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
            type TEXT NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY (message_id, ordinal)
        );
        """
    )
    connection.execute("INSERT OR IGNORE INTO session_v2 VALUES (?, ?)", (session_id, updated_ms))
    connection.execute(
        "INSERT OR IGNORE INTO session_message VALUES (?, ?, ?, ?)",
        (f"{session_id}:{prompt}", session_id, "user", json.dumps({"text": prompt})),
    )
    for ordinal, (message_id, role, time_updated, part_type, data) in enumerate(parts):
        connection.execute(
            "INSERT OR IGNORE INTO session_message (id, session_id, type) VALUES (?, ?, ?)",
            (message_id, session_id, role),
        )
        connection.execute(
            "INSERT INTO session_part VALUES (?, ?, ?, ?, ?, ?)",
            (message_id, session_id, ordinal, part_type, time_updated, data),
        )
    connection.commit()
    connection.close()


class DelegateSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write_rows(self, name: str, rows: list[dict]) -> Path:
        path = self.root / name
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        return path

    def test_session_activity_uses_one_payload_shape_for_claude_and_codex(self):
        claude_path = self.write_rows(
            "claude.jsonl",
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-07-13T00:00:00Z",
                    "message": {"content": [{"type": "tool_use", "name": "Read"}]},
                },
                {"type": "user", "timestamp": "2026-07-13T00:00:01Z", "message": {"content": []}},
            ],
        )
        session_id = "12345678-1234-1234-1234-123456789abc"
        codex_path = self.write_rows(
            f"rollout-{session_id}.jsonl",
            [
                {
                    "type": "response_item",
                    "timestamp": "2026-07-13T00:00:00Z",
                    "payload": {"type": "function_call", "name": "exec_command"},
                },
                {
                    "type": "response_item",
                    "timestamp": "2026-07-13T00:00:01Z",
                    "payload": {"type": "function_call_output"},
                },
            ],
        )

        claude = delegate_sessions.session_activity("claude", claude_path)
        codex = delegate_sessions.session_activity("codex", codex_path)

        common_keys = {
            "session_path",
            "session_mtime_at",
            "session_mtime_age_s",
            "session_size",
            "last_event_at",
            "last_event_type",
            "last_event_age_s",
            "last_assistant_at",
            "last_assistant_type",
            "last_assistant_detail",
            "last_assistant_age_s",
        }
        self.assertTrue(common_keys.issubset(claude))
        self.assertTrue(common_keys.issubset(codex))
        self.assertEqual(claude["last_event_type"], "user")
        self.assertEqual(claude["last_assistant_type"], "assistant.tool_use")
        self.assertEqual(claude["last_assistant_detail"], "Read")
        self.assertEqual(codex["last_event_type"], "tool.output")
        self.assertEqual(codex["last_assistant_type"], "assistant.function_call")
        self.assertEqual(codex["last_assistant_detail"], "exec_command")
        self.assertEqual(codex["session_id"], session_id)
        self.assertEqual(claude["activity_source"], "session_transcript")
        self.assertEqual(codex["activity_source"], "session_transcript")
        self.assertIn("last_activity_age_s", claude)
        self.assertIn("last_activity_age_s", codex)

    def test_session_activity_is_populated_for_copilot_opencode_and_qwen(self):
        session_id = "12345678-1234-1234-1234-123456789abc"
        copilot_path = self.root / session_id / "events.jsonl"
        copilot_path.parent.mkdir()
        copilot_path.write_text(
            json.dumps(
                {
                    "type": "assistant.message",
                    "timestamp": "2026-07-13T00:00:00Z",
                    "data": {"content": "Copilot answer"},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        qwen_path = self.write_rows(
            f"{session_id}.jsonl",
            [
                {
                    "type": "assistant",
                    "timestamp": "2026-07-13T00:00:00Z",
                    "message": None,
                },
                {
                    "type": "assistant",
                    "timestamp": "2026-07-13T00:00:01Z",
                    "message": {"parts": [{"functionCall": {"name": "read_file"}}]},
                }
            ],
        )
        database = self.root / "opencode.db"
        updated_ms = int(time.time() * 1000)
        make_opencode_store(
            database,
            "ses_owned",
            updated_ms - 10_000,
            [("msg_1", "assistant", updated_ms, "tool", json.dumps({"type": "tool", "name": "read"}))],
        )

        copilot = delegate_sessions.session_activity("copilot", copilot_path)
        opencode = delegate_sessions.session_activity("opencode", database, session_id="ses_owned")
        qwen = delegate_sessions.session_activity("qwen", qwen_path)

        for activity in (copilot, opencode, qwen):
            self.assertTrue(activity)
            self.assertIn("activity_source", activity)
            self.assertIn("last_activity_at", activity)
            self.assertIn("last_activity_age_s", activity)
        self.assertEqual(copilot["last_assistant_type"], "assistant.message")
        self.assertEqual(opencode["activity_source"], "session_store")
        self.assertLessEqual(opencode["last_activity_age_s"], 1)
        self.assertEqual(opencode["last_assistant_type"], "assistant.tool")
        self.assertEqual(opencode["last_assistant_detail"], "read")
        self.assertEqual(qwen["last_assistant_type"], "assistant.function_call")

        # Undecodable part data costs only the tool-name detail: role and
        # kind come from typed columns.
        connection = sqlite3.connect(database)
        connection.execute(
            "INSERT INTO session_message (id, session_id, type) VALUES (?, ?, ?)", ("msg_bad", "ses_owned", "assistant")
        )
        connection.execute(
            "INSERT INTO session_part VALUES (?, ?, ?, ?, ?, ?)",
            ("msg_bad", "ses_owned", 0, "tool", updated_ms + 1, "{not-json"),
        )
        connection.commit()
        connection.close()
        malformed_safe = delegate_sessions.session_activity("opencode", database, session_id="ses_owned")
        self.assertEqual(malformed_safe["last_assistant_type"], "assistant.tool")
        self.assertNotIn("last_assistant_detail", malformed_safe)

    def test_unknown_tool_has_no_session_fallback(self):
        path = self.write_rows("unknown.jsonl", [])
        self.assertEqual(delegate_sessions.session_activity("other", path), {})
        self.assertIsNone(delegate_sessions.extract_session_text("other", path))

    def test_claude_activity_tracks_bare_assistant_row(self):
        path = self.write_rows(
            "claude-bare-assistant.jsonl",
            [{"type": "assistant", "timestamp": "2026-07-13T00:00:00Z", "message": {}}],
        )

        activity = delegate_sessions.session_activity("claude", path)

        self.assertEqual(activity["last_event_type"], "assistant")
        self.assertEqual(activity["last_assistant_type"], "assistant")
        self.assertNotIn("last_assistant_detail", activity)

    def test_extract_session_text_reads_latest_vendor_answer(self):
        claude_path = self.write_rows(
            "claude-answer.jsonl",
            [
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "older"}]}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "latest Claude"}]}},
            ],
        )
        codex_path = self.write_rows(
            "codex-answer.jsonl",
            [
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "older"}],
                    },
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "latest Codex"}],
                    },
                },
            ],
        )
        self.assertEqual(delegate_sessions.extract_session_text("claude", claude_path), "latest Claude")
        self.assertEqual(delegate_sessions.extract_session_text("codex", codex_path), "latest Codex")

    @staticmethod
    def claude_message(ident: str, stop: str, *content: dict, **row) -> list[dict]:
        """A message as the transcript holds it: one row for each piece of content."""
        return [
            {"type": "assistant", **row, "message": {"id": ident, "stop_reason": stop, "content": [item]}}
            for item in content
        ]

    def test_an_answer_cut_at_the_output_limit_is_joined(self):
        text = lambda words: {"type": "text", "text": words}  # noqa: E731
        tool = {"type": "tool_use", "name": "Read", "input": {}}
        thinking = {"type": "thinking", "thinking": ""}
        go_on = [{"type": "user", "isMeta": True, "message": {"content": "Output token limit hit."}}]
        message = self.claude_message
        aside = message("s", "end_turn", text("A subagent's words."), isSidechain=True)
        end = message("c", "end_turn", thinking, text(" of a sentence.\n"))
        cases = {
            "three parts": (
                message("a", "max_tokens", thinking, text("# Title\nThe mid"))
                + go_on
                + aside
                + message("b", "max_tokens", text("dle"))
                + go_on
                + end,
                "# Title\nThe middle of a sentence.\n",
            ),
            "one part": (message("a", "end_turn", text("Earlier turn.")) + end, None),
            "a cut before a tool call is not the answer": (
                message("a", "max_tokens", text("I look."), tool) + end,
                None,
            ),
            "text beside a last tool call": (
                message("a", "max_tokens", text("x")) + message("c", "tool_use", text(" of a sentence."), tool),
                None,
            ),
            "only the end of the last message was printed": (
                message("a", "max_tokens", text("x")) + message("c", "end_turn", text("y of a sentence.")),
                None,
            ),
            "the turn before was cut, and then resumed": (
                message("a", "max_tokens", text("x")) + [{"type": "user", "message": {"content": "Again."}}] + end,
                None,
            ),
            "a later row of a cut message has no stop reason": (
                message("a", "max_tokens", text("In the middle")) + message("a", None, thinking) + go_on + end,
                "In the middle of a sentence.\n",
            ),
            "a last message with no stop reason": (
                message("a", "max_tokens", text("x")) + message("c", None, text(" of a sentence.")),
                None,
            ),
            "empty": ([], None),
        }
        for name, (rows, expected) in cases.items():
            with self.subTest(name):
                path = self.write_rows("claude-cut.jsonl", rows)
                self.assertEqual(delegate_sessions.whole_claude_answer(path, " of a sentence.\n"), expected)
        path.write_text(json.dumps(end[0]) + '\n{"type": "user", "mess', encoding="utf-8")
        with self.assertRaises(ValueError):
            delegate_sessions.whole_claude_answer(path, "x")

    def test_settable_session_ids_resolve_exact_transcript_paths(self):
        session_id = "12345678-1234-1234-1234-123456789abc"
        claude_path = self.root / "claude" / f"{session_id}.jsonl"
        copilot_path = self.root / "copilot" / session_id / "events.jsonl"
        claude_path.parent.mkdir()
        copilot_path.parent.mkdir(parents=True)
        claude_path.write_text("", encoding="utf-8")
        copilot_path.write_text("", encoding="utf-8")
        repo = self.root / "repo"
        repo.mkdir()

        with mock.patch.object(delegate_sessions, "claude_project_root", return_value=claude_path.parent):
            resolved_claude = delegate_sessions.resolve_launch_session(
                {
                    "tool": "claude",
                    "command": ["claude", "-p", "prompt", "--session-id", session_id, "--add-dir", str(repo)],
                }
            )
        with mock.patch.object(delegate_sessions, "copilot_session_root", return_value=self.root / "copilot"):
            resolved_copilot = delegate_sessions.resolve_launch_session(
                {
                    "tool": "copilot",
                    "command": ["copilot", "-p", "prompt", "--session-id", session_id, "--add-dir", str(repo)],
                }
            )

        self.assertEqual(resolved_claude, (session_id, claude_path))
        self.assertEqual(resolved_copilot, (session_id, copilot_path))

    def test_codex_resolution_rejects_newer_unrelated_prompt(self):
        repo = self.root / "repo"
        repo.mkdir()
        matching_id = "12345678-1234-1234-1234-123456789abc"
        unrelated_id = "87654321-4321-4321-4321-cba987654321"
        matching = self.write_rows(
            f"rollout-{matching_id}.jsonl",
            [
                {"type": "session_meta", "payload": {"cwd": str(repo)}},
                {"type": "event_msg", "payload": {"type": "user_message", "message": "owned prompt"}},
            ],
        )
        unrelated = self.write_rows(
            f"rollout-{unrelated_id}.jsonl",
            [
                {"type": "session_meta", "payload": {"cwd": str(repo)}},
                {"type": "event_msg", "payload": {"type": "user_message", "message": "other prompt"}},
            ],
        )
        unrelated.touch()
        started_at = datetime.fromtimestamp(time.time() - 1, timezone.utc).isoformat()
        entry = {
            "tool": "codex",
            "command": ["codex", "exec", "owned prompt", "-C", str(repo)],
            "outfile": str(self.root / "empty-output.txt"),
            "started_at": started_at,
        }

        with mock.patch.object(delegate_sessions, "codex_session_root", return_value=self.root):
            session_id, session_path = delegate_sessions.resolve_launch_session(entry)

        self.assertEqual(session_id, matching_id)
        self.assertEqual(session_path, matching)

    def test_codex_session_id_is_read_from_the_stderr_banner(self):
        # `codex exec` prints its start-up banner, session id included, on stderr.
        session_id = "01a2932a-3981-7fb0-a2a6-6c25db223140"
        errfile = self.root / "err.txt"
        errfile.write_text(f"OpenAI Codex v0.179.0\n--------\nsession id: {session_id}\n--------\nuser\n", encoding="utf-8")
        entry = {
            "tool": "codex",
            "command": ["codex", "exec", "prompt", "-C", str(self.root)],
            "outfile": str(self.root / "empty-output.txt"),
            "errfile": str(errfile),
            "started_at": datetime.fromtimestamp(time.time() - 1, timezone.utc).isoformat(),
        }
        # The answer on stdout may quote another id; the stderr banner wins.
        Path(entry["outfile"]).write_text("session id: 87654321-4321-4321-4321-cba987654321\n", encoding="utf-8")
        with mock.patch.object(delegate_sessions, "codex_session_root", return_value=self.root):
            self.assertEqual(delegate_sessions.resolve_launch_session(entry), (session_id, None))
            # A known id never falls back to a correlating rollout of another session.
            self.write_rows(
                "rollout-87654321-4321-4321-4321-cba987654321.jsonl",
                [
                    {"type": "session_meta", "payload": {"cwd": str(self.root)}},
                    {"type": "event_msg", "payload": {"type": "user_message", "message": "prompt"}},
                ],
            )
            self.assertIsNone(delegate_sessions.resolve_session_path(entry))
            transcript = self.write_rows(f"rollout-{session_id}.jsonl", [{"type": "session_meta", "payload": {}}])
            self.assertEqual(delegate_sessions.resolve_launch_session(entry), (session_id, transcript))

    def test_codex_ambiguous_identical_sessions_are_null(self):
        repo = self.root / "repo"
        repo.mkdir()
        for session_id in (
            "12345678-1234-1234-1234-123456789abc",
            "87654321-4321-4321-4321-cba987654321",
        ):
            self.write_rows(
                f"rollout-{session_id}.jsonl",
                [
                    {"type": "session_meta", "payload": {"cwd": str(repo)}},
                    {"type": "event_msg", "payload": {"type": "user_message", "message": "same prompt"}},
                ],
            )
        entry = {
            "tool": "codex",
            "command": ["codex", "exec", "same prompt", "-C", str(repo)],
            "outfile": str(self.root / "empty-output.txt"),
            "started_at": datetime.fromtimestamp(time.time() - 1, timezone.utc).isoformat(),
        }

        with mock.patch.object(delegate_sessions, "codex_session_root", return_value=self.root):
            self.assertEqual(delegate_sessions.resolve_launch_session(entry), (None, None))

    def test_opencode_session_is_launch_bound_by_its_session_flag(self):
        """A first launch names its own session (`--session ses_…`), so the id
        is known without correlation and the store path is bound only once the
        store holds that session's prompt."""
        database = self.root / "opencode.db"
        entry = {"tool": "opencode", "command": ["opencode", "run", "prompt", "--session", "ses_owned"]}
        with mock.patch.object(delegate_sessions, "opencode_session_db", return_value=database):
            self.assertEqual(delegate_sessions.resolve_launch_session(entry), ("ses_owned", None))
            make_opencode_store(database, "ses_other", 0)
            self.assertEqual(delegate_sessions.resolve_launch_session(entry), ("ses_owned", None))
            make_opencode_store(database, "ses_owned", 0)
            self.assertEqual(delegate_sessions.resolve_launch_session(entry), ("ses_owned", database))

    def test_qwen_resolution_rejects_newer_unrelated_session(self):
        repo = self.root / "repo"
        chats = self.root / "qwen-project" / "chats"
        repo.mkdir()
        repo = repo.resolve()
        chats.mkdir(parents=True)
        matching_id = "12345678-1234-1234-1234-123456789abc"
        unrelated_id = "87654321-4321-4321-4321-cba987654321"
        matching = chats / f"{matching_id}.jsonl"
        unrelated = chats / f"{unrelated_id}.jsonl"
        started_epoch = time.time() - 1
        matching.write_text(
            json.dumps(
                {
                    "sessionId": matching_id,
                    "timestamp": datetime.fromtimestamp(started_epoch + 0.1, timezone.utc).isoformat(),
                    "type": "user",
                    "cwd": str(repo),
                    "message": {"parts": [{"text": "owned prompt"}]},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        unrelated.write_text(
            json.dumps(
                {
                    "sessionId": unrelated_id,
                    "timestamp": datetime.fromtimestamp(started_epoch + 20, timezone.utc).isoformat(),
                    "type": "user",
                    "cwd": str(repo),
                    "message": {"parts": [{"text": "owned prompt"}]},
                }
            )
            + "\n",
            encoding="utf-8",
        )
        entry = {
            "tool": "qwen",
            "command": ["qwen", "--prompt", "owned prompt"],
            "cwd": str(repo),
            "started_at": datetime.fromtimestamp(started_epoch, timezone.utc).isoformat(),
        }

        with mock.patch.object(delegate_sessions, "qwen_project_root", return_value=chats.parent):
            session_id, session_path = delegate_sessions.resolve_launch_session(entry)

        self.assertEqual(session_id, matching_id)
        self.assertEqual(session_path, matching)

    def test_qwen_ambiguous_identical_sessions_are_null(self):
        repo = (self.root / "repo").resolve()
        chats = self.root / "qwen-project" / "chats"
        repo.mkdir()
        chats.mkdir(parents=True)
        started_epoch = time.time() - 1
        for index, session_id in enumerate(
            (
                "12345678-1234-1234-1234-123456789abc",
                "87654321-4321-4321-4321-cba987654321",
            ),
            start=1,
        ):
            (chats / f"{session_id}.jsonl").write_text(
                json.dumps(
                    {
                        "sessionId": session_id,
                        "timestamp": datetime.fromtimestamp(started_epoch + index, timezone.utc).isoformat(),
                        "type": "user",
                        "cwd": str(repo),
                        "message": {"parts": [{"text": "same prompt"}]},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
        entry = {
            "tool": "qwen",
            "command": ["qwen", "--prompt", "same prompt"],
            "cwd": str(repo),
            "started_at": datetime.fromtimestamp(started_epoch, timezone.utc).isoformat(),
        }

        with mock.patch.object(delegate_sessions, "qwen_project_root", return_value=chats.parent):
            self.assertEqual(delegate_sessions.resolve_launch_session(entry), (None, None))

    def test_unprovable_post_launch_session_is_null(self):
        repo = self.root / "repo"
        repo.mkdir()
        entry = {
            "tool": "qwen",
            "command": ["qwen", "--prompt", "missing prompt"],
            "cwd": str(repo),
            "started_at": "2026-07-23T00:00:00Z",
        }

        with mock.patch.object(delegate_sessions, "qwen_project_root", return_value=self.root / "missing"):
            self.assertEqual(delegate_sessions.resolve_launch_session(entry), (None, None))

    def test_continuation_preserves_verified_parent_session_without_recorrelation(self):
        session_id = "12345678-1234-1234-1234-123456789abc"
        for tool in ("claude", "codex", "copilot", "opencode", "qwen"):
            with self.subTest(tool=tool), mock.patch.object(
                delegate_sessions, "resolve_session_path", return_value=None
            ) as resolve_path:
                entry = {
                    "tool": tool,
                    "command": [tool],
                    "session_id": session_id,
                    "parent_session_id": session_id,
                }
                self.assertEqual(delegate_sessions.resolve_launch_session(entry), (session_id, None))
                resolve_path.assert_called_once_with(entry, wait_seconds=0.0)




class JsonlHeadRowsTests(unittest.TestCase):
    """`jsonl_head_rows` replaced four hand-written read-N-lines loops, and a
    behaviour mutation in it survived the whole suite. These pin the edges the
    four callers actually depend on."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write(self, body: str) -> Path:
        path = self.root / "session.jsonl"
        path.write_text(body, encoding="utf-8")
        return path

    def test_yields_non_object_rows_so_callers_still_raise_on_them(self):
        """Deliberately unfiltered: the loops this replaced passed whatever
        decoded straight to `row.get(...)`. Filtering non-objects here would
        turn a caller's AttributeError into a silent no-match."""
        path = self.write('{"type": "user"}\nnull\n[1, 2]\n')
        self.assertEqual(list(delegate_sessions.jsonl_head_rows(path, 40)), [{"type": "user"}, None, [1, 2]])

    def test_undecodable_line_is_skipped_but_still_counts_against_max_lines(self):
        path = self.write('not json\n{"a": 1}\n{"b": 2}\n')
        self.assertEqual(list(delegate_sessions.jsonl_head_rows(path, 2)), [{"a": 1}])

    def test_stops_at_eof_before_max_lines(self):
        path = self.write('{"a": 1}\n')
        self.assertEqual(list(delegate_sessions.jsonl_head_rows(path, 40)), [{"a": 1}])

    def test_unreadable_file_yields_nothing_rather_than_raising(self):
        self.assertEqual(list(delegate_sessions.jsonl_head_rows(self.root / "missing.jsonl", 40)), [])

    def test_mid_read_oserror_ends_iteration_without_raising(self):
        path = self.write('{"a": 1}\n{"b": 2}\n')
        real_open = Path.open

        def failing_open(self_path, *args, **kwargs):
            handle = real_open(self_path, *args, **kwargs)
            first = handle.readline()
            handle.close()
            return mock.MagicMock(
                __enter__=lambda _s: mock.MagicMock(side_effect=None, readline=mock.Mock(side_effect=[first, OSError("io")])),
                __exit__=lambda *_a: False,
            )

        with mock.patch.object(Path, "open", failing_open):
            self.assertEqual(list(delegate_sessions.jsonl_head_rows(path, 40)), [{"a": 1}])

    def test_codex_cwd_matcher_returns_on_the_first_session_meta_row(self):
        """The early return is load-bearing: a later session_meta row must not
        get a second chance to match."""
        path = self.write(
            '{"type": "session_meta", "payload": {"cwd": "/wrong"}}\n'
            '{"type": "session_meta", "payload": {"cwd": "/right"}}\n'
        )
        self.assertFalse(delegate_sessions.codex_candidate_cwd_matches(path, Path("/right")))


if __name__ == "__main__":
    unittest.main()
